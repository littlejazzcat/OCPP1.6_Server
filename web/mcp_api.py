"""把测试端暴露成 MCP 工具，供 agent（Claude 等）调用。

挂载在 /mcp（Streamable HTTP），与 Web 服务同进程——执行器必须活在这个进程里，
它依赖 ocpp_server.server.connections 与 ocpp_server.test_session 两个进程内单例。

工具粒度按业务动作划分，不按 REST 路由一一映射：agent 只需要
「有哪些用例 / 一条用例的计划 / 跑一条 / 查结果 / 看 trace」。
"""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from mcp.server.mcpserver import MCPServer

from .app import app
from config import settings
from models.database import async_session
from ocpp_server import test_session
from ocpp_server.server import get_connection, get_online_charge_points
from services import cp_service, step_schema, test_service
from services.test_executor import SessionIO, execute_plan, run_cleanup

SERVER_OWNER = "mcp-executor"          # 服务端执行器的租约持有者
_ACTIVE_IO: dict[int, SessionIO] = {}  # run_id -> io，供 stop_run 打断

mcp = MCPServer(
    "ocpp-test-mode",
    instructions=(
        "OCPP CSMS（1.6 / 2.0.1）测试端。用例来自已导入的测试用例库；"
        "run_case 会真的往充电桩下发报文并等待应答，结果是服务端复核后的判定。"
        "同一时刻只允许一个测试在跑（浏览器端与 agent 互斥）。\n"
        "调用习惯：用 run_case / run_suite 跑用例，不要用 send_frame 自己拼报文序列"
        "（那是调试口，拼出来的流程没有判定）；用例失败或结论可疑时，"
        "先调 get_trace(run_id) 看每步事件与原始报文，再下结论。"
    ),
)


# ==================== 只读 ====================

@mcp.tool()
async def list_cases(module: str = "", q: str = "") -> dict:
    """列出已导入的测试用例。module 留空返回全部模块，q 按编号/名称模糊匹配。"""
    async with async_session() as db:
        cases = await test_service.list_cases(db, module, q)
        modules = await test_service.case_modules(db)
    return {"modules": modules, "cases": [
        {"case_id": c.case_id, "module": c.module, "priority": c.priority,
         "core": bool(c.core), "name": c.name, "wait_seconds": c.wait_seconds}
        for c in cases]}


@mcp.tool()
async def get_plan(case_id: str) -> dict:
    """读取用例编译后的执行计划：每步要发什么（do）、要等什么（wait）、超时策略。"""
    async with async_session() as db:
        case = await test_service.get_case(db, case_id)
    if case is None:
        return {"error": f"用例不存在：{case_id}"}
    try:
        return step_schema.compile_case(case, settings.test_hard_cap_seconds)
    except step_schema.StepDefError as e:
        return {"error": f"步骤定义不合法：{e}"}


@mcp.tool()
async def list_charge_points() -> dict:
    """列出全部充电桩及在线状态。只有 online=true 的桩才能跑用例。"""
    online = set(get_online_charge_points())
    async with async_session() as db:
        cps = await cp_service.list_all(db)
    known = {c.charge_box_id for c in cps}
    out = [{"charge_box_id": c.charge_box_id, "vendor": c.vendor, "model": c.model,
            "online": c.charge_box_id in online} for c in cps]
    # 没发过 BootNotification 的桩不会进库，但照样能跑用例
    out += [{"charge_box_id": cid, "vendor": "", "model": "", "online": True}
            for cid in sorted(online - known)]
    return {"charge_points": out}


@mcp.tool()
async def get_run(run_id: int) -> dict:
    """查询一次测试的状态、判定来源与备注。"""
    async with async_session() as db:
        await test_service.expire_leases(db)
        run = await test_service.get_run(db, run_id)
        if run is None:
            return {"error": f"测试记录不存在：{run_id}"}
        count = await test_service.count_messages(db, run_id)
    return {"run_id": run.id, "case_id": run.case_id, "case_name": run.case_name,
            "charge_box_id": run.charge_box_id, "status": run.status, "note": run.note,
            "verdict_source": run.verdict_source, "last_acked_step": run.last_acked_step,
            "profile": run.profile or "",
            "message_count": count,
            # 本次执行里被设备档案收窄过的断言（谁改的、从什么改到什么、依据是什么）
            "deviations": step_schema.plan_deviations(run.plan_json),
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "ended_at": run.ended_at.isoformat() if run.ended_at else None}


@mcp.tool()
async def get_trace(run_id: int, message_limit: int = 200) -> dict:
    """读取执行事件与报文（排查失败原因用）。事件含每步的起止与超时记录。"""
    async with async_session() as db:
        run = await test_service.get_run(db, run_id)
        if run is None:
            return {"error": f"测试记录不存在：{run_id}"}
        events = await test_service.list_events(db, run_id, 2000)
        msgs = await test_service.all_run_messages(db, run_id)
    messages = [{"seq": m.seq, "ts_iso": m.ts_iso, "direction": m.direction,
                 "msg_type": m.msg_type, "action": m.action,
                 "payload": m.payload, "raw": m.raw} for m in msgs]
    return {"run_id": run.id, "case_id": run.case_id, "status": run.status, "note": run.note,
            "profile": run.profile or "",
            "deviations": step_schema.plan_deviations(run.plan_json),
            "events": [{"seq": e.seq, "step_no": e.step_no, "event_type": e.event_type,
                        "payload": e.payload, "ts_iso": e.ts_iso} for e in events],
            "messages": messages[-max(1, message_limit):]}


# ==================== 执行 ====================

@mcp.tool()
async def run_case(case_id: str, charge_box_id: str, timeout_s: float = 60) -> dict:
    """在指定充电桩上执行一条用例，跑到结束并返回服务端判定。

    同步等待最多 timeout_s 秒；仍未结束时返回 run_id（status=running），
    之后用 get_run / get_trace 查询。返回的 status 是服务端复核结果。
    """
    return await _run_one(case_id, charge_box_id, timeout_s)


@mcp.tool()
async def run_suite(case_ids: list[str], charge_box_id: str, timeout_s: float = 60,
                    stop_on_fail: bool = False) -> dict:
    """按顺序执行多条用例，返回每条的结果汇总（失败即停可设 stop_on_fail）。"""
    if get_connection(charge_box_id) is None:
        return {"error": f"充电桩不在线：{charge_box_id}"}
    results = []
    for cid in case_ids:
        one = await _run_one(cid, charge_box_id, timeout_s)
        results.append(one)
        if one.get("error"):
            break
        if stop_on_fail and one.get("status") in ("failed", "interrupted"):
            break
    passed = sum(1 for r in results if r.get("status") == "passed")
    return {"total": len(results), "passed": passed,
            "failed": sum(1 for r in results if r.get("status") == "failed"),
            "results": results}


@mcp.tool()
async def stop_run(run_id: int) -> dict:
    """停止服务端执行器启动的测试。浏览器里跑的测试只能到页面上停。"""
    io = _ACTIVE_IO.get(run_id)
    if io is None:
        return {"error": f"run {run_id} 不由服务端执行器运行（没有可打断的执行器）"}
    io.stop()
    for _ in range(50):                      # 等执行器收尾，最多 5s
        if run_id not in _ACTIVE_IO:
            break
        await asyncio.sleep(0.1)
    return await get_run(run_id)


@mcp.tool()
async def send_frame(charge_box_id: str, raw: str) -> dict:
    """裸发一帧（调试用，形如 [2,"id","Action",{...}]）。测试进行中会被拒绝。"""
    active = test_session.get_active()
    if active is not None:
        return {"error": f"测试进行中（{active.case_id}），已阻止裸发帧"}
    handler = get_connection(charge_box_id)
    if handler is None:
        return {"error": f"充电桩不在线：{charge_box_id}"}
    await handler.send_raw(raw)
    return {"status": "sent"}


# ==================== 执行器 ====================

async def _run_one(case_id: str, charge_box_id: str, timeout_s: float) -> dict:
    if get_connection(charge_box_id) is None:
        return {"error": f"充电桩不在线：{charge_box_id}"}
    active = test_session.get_active()
    if active is not None:
        return {"error": f"已有进行中的测试：{active.case_id}（run_id={active.run_id}）"}

    async with async_session() as db:
        await test_service.expire_leases(db)
        case = await test_service.get_case(db, case_id)
        if case is None:
            return {"error": f"用例不存在：{case_id}"}
        try:
            plan = step_schema.compile_case(case, settings.test_hard_cap_seconds)
        except step_schema.StepDefError as e:
            return {"error": f"步骤定义不合法：{e}"}

        name = datetime.now().strftime("%Y%m%d%H%M%S")
        run = await test_service.create_run(
            db, case, charge_box_id, name,
            plan_json=json.dumps(plan, ensure_ascii=False),
            lease_owner=SERVER_OWNER, lease_seconds=settings.test_lease_seconds,
            profile=str(plan.get("profile") or ""))
        run_id, case_name = run.id, case.name

    session = test_session.start(run_id, name, case_id, charge_box_id, executor="server")
    if session is None:
        # 竞态：前面的空闲检查通过后，另一个请求先占用了会话槽
        active = test_session.get_active()
        async with async_session() as db:
            await test_service.conclude_run(db, run_id, note="并发冲突：已有测试在跑",
                                            forced_status="interrupted")
        other = f"{active.case_id}（run_id={active.run_id}）" if active else "未知"
        return {"error": f"已有进行中的测试：{other}"}
    io = SessionIO(charge_box_id, session)
    reporter = _Reporter(run_id, session)
    _ACTIVE_IO[run_id] = io
    task = asyncio.create_task(_execute(run_id, plan, io, reporter, session))
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout_s)
    except asyncio.TimeoutError:
        return {"run_id": run_id, "case_id": case_id, "case_name": case_name,
                "status": "running",
                "note": f"超过 {timeout_s:g}s 未结束，仍在执行；用 get_run 查询"}


async def _await_requirement(run_id: int, session, plan: dict, io=None) -> str:
    """前置条件门禁：返回空串表示满足，否则返回异常原因。

    require.wait_seconds > 0 时进入等待窗口（给测试者插枪/拔枪的时间），
    期间把提示写进 session.live，页面据此弹出操作指引。
    """
    req = (plan or {}).get("require")
    if not req:
        return ""
    wait_s = float(req.get("wait_seconds") or 0)
    deadline = time.time() + wait_s
    while True:
        if io is not None and not io.running:      # stop_run 打断门禁等待
            session.live = {}
            return "已停止（测试者在门禁等待中终止）"
        async with async_session() as db:
            cp = await cp_service.get_by_charge_box_id(db, session.charge_box_id)
            connectors = await cp_service.get_connectors(db, cp.id) if cp else []
        problem = step_schema.precondition_problem(plan, connectors)
        if not problem:
            session.live = {}
            return ""
        if test_session.is_skip_requested(run_id):
            session.live = {}
            return "人工跳过：测试条件不允许"
        remaining = deadline - time.time()
        if remaining <= 0:
            session.live = {}
            return f"前置条件不满足（等待 {wait_s:g}s 超时）：{problem}"
        session.live = {"step_no": 0, "state": "gate",
                        "hint": req.get("hint") or problem,
                        "remaining": int(remaining), "since": time.time()}
        await asyncio.sleep(min(2.0, max(0.2, remaining)))


async def _cleanup_open_transaction(io: SessionIO, session) -> None:
    """用例结束后若仍有交易在跑，自动 RemoteStop，避免下一条用例被上一笔交易卡住。"""
    tid = None
    anchor = 0
    for m in list(session.messages):
        action = str(m.get("action") or "")
        payload = m.get("payload") or {}
        # StartTransaction 的应答被记为 action="[CALLRESULT]"，用 transactionId + idTagInfo 识别
        if (m.get("msg_type") == 3 and payload.get("transactionId") is not None
                and "idTagInfo" in payload):
            tid, anchor = payload.get("transactionId"), int(m.get("seq") or 0)
        elif action.startswith("StopTransaction"):
            value = payload.get("transactionId", payload.get("transaction_id"))
            if tid is not None and value == tid:
                tid = None
    if tid is None:
        return
    frame = json.dumps([2, "CLEANUP-STOP", "RemoteStopTransaction",
                        {"transactionId": tid}], ensure_ascii=False)
    await io.send_frame(frame)
    await io.wait_request({"action": "StopTransaction",
                           "match": {"transactionId": tid}}, 10000, "continue", anchor)


async def _execute(run_id: int, plan: dict, io: SessionIO, reporter: "_Reporter",
                   session) -> dict:
    beat = asyncio.create_task(reporter.heartbeat())
    veto = ""                                  # 非空 = 不走判定
    veto_status = None                         # skipped = 起跑前门禁拦下；abnormal = 运行中人工中止
    try:
        gate = await _await_requirement(run_id, session, plan, io)
        if gate:
            veto, veto_status = gate, "skipped"
            res = {"aborted": True, "reason": gate, "failedCount": 0,
                   "audit": [], "observations": [], "states": {}}
            reporter.on_result(res)
        else:
            res = await execute_plan(plan, io, reporter.hooks)
    except Exception as e:                    # 执行器自身异常也要落到判定里
        res = {"aborted": True, "reason": f"执行器异常：{e}", "failedCount": 0,
               "audit": [], "observations": [], "states": {}}
        reporter.on_result(res)
        try:                                  # 异常路径同样要恢复现场
            await run_cleanup(plan, io, reporter.hooks)
        except Exception:
            pass
    finally:
        # 用例结束前收尾：若本次运行启动过交易且尚未结束，先远程停止，避免污染下一条用例
        try:
            await _cleanup_open_transaction(io, session)
        except Exception as e:
            reporter.on_audit({"type": "cleanup_error", "detail": str(e)})
        io.stop()
        if test_session.is_skip_requested(run_id):
            test_session.clear_skip(run_id)
            if not veto_status:                # 门禁阶段已判跳过的，保持 skipped
                veto, veto_status = "人工跳过：测试条件不允许", "abnormal"
        if test_session.get_active() is session:
            test_session.stop()
        beat.cancel()
        await reporter.flush()
        _ACTIVE_IO.pop(run_id, None)

    async with async_session() as db:
        run, verdict = await test_service.conclude_run(
            db, run_id, messages=list(session.messages),
            note=veto or (res.get("reason") or ""), forced_status=veto_status)
    if run is None:
        return {"run_id": run_id, "status": "unknown", "error": "测试记录不存在"}
    return {"run_id": run_id, "case_id": run.case_id, "case_name": run.case_name,
            "status": run.status, "note": run.note, "verdict_source": run.verdict_source,
            "failures": (verdict or {}).get("failures", []),
            "aborted": res.get("aborted"), "reason": res.get("reason"),
            "steps": {str(k): v for k, v in (res.get("states") or {}).items()}}


class _Reporter:
    """把执行器回调转成 SQLite 事件（浏览器版是 POST /progress）。

    事件带自己的时间戳：等待类步骤的时长校验依赖 step_start/step_result 的时间差，
    所以不能等跑完再统一落库。
    """

    def __init__(self, run_id: int, session):
        self.run_id = run_id
        self.session = session
        self.buffer: list[dict] = []
        self.started: set[int] = set()
        self.acked = 0
        self.hooks = {
            "on_step_state": self.on_step_state,
            "on_result": self.on_result,
            "on_audit": self.on_audit,
            "on_timeout": self.on_timeout,
            "on_state_persist": lambda snapshot: None,
            "on_event": self.on_event,
        }

    def _event(self, step_no, event_type, payload):
        self.buffer.append({"step_no": step_no, "event_type": event_type, "payload": payload,
                            "ts_iso": datetime.now(timezone.utc).isoformat()})

    def on_step_state(self, no, state, detail=None):
        detail = detail or {}
        if state in ("sending", "waiting"):
            # 供 /live 展示：当前步骤、等待类型、人工操作提示
            self.session.live = {"step_no": no, "state": state,
                                 "wait": detail.get("wait") or detail.get("phase") or "",
                                 "hint": detail.get("manual") or "",
                                 "timeout_ms": detail.get("timeout_ms"),
                                 "since": time.time()}
            if no not in self.started:
                self.started.add(no)
                # 锚点必须是“本步开始前”的报文条数
                self._event(no, "step_start", {"msg_seq_before": len(self.session.messages)})
        elif state in ("done", "failed", "skipped"):
            self.session.live = {}
            self.acked = max(self.acked, int(no))
            payload = {"state": state, "ok": state == "done"}
            if detail and detail.get("reason"):
                payload["reason"] = detail["reason"]
            self._event(no, "step_result", payload)

    def on_timeout(self, no, source, policy, elapsed_ms):
        self._event(no, "timeout", {"source": source, "policy": policy,
                                    "elapsed_ms": elapsed_ms})

    def on_audit(self, ev):
        self._event(ev.get("step") or 0, "audit", ev)

    def on_event(self, step_no, event_type, payload):
        self._event(step_no, event_type, payload)

    def on_result(self, result):
        self._event(0, "run_result", {"aborted": result.get("aborted"),
                                      "reason": result.get("reason"),
                                      "failedCount": result.get("failedCount")})

    async def flush(self):
        events, self.buffer = self.buffer, []
        if not events:
            return
        async with async_session() as db:
            await test_service.add_events(db, self.run_id, events)

    async def heartbeat(self):
        """续租 + 落事件 + 推进 last_acked_step；租约被别人拿走就中止执行器"""
        while True:
            await asyncio.sleep(5)
            await self.flush()
            async with async_session() as db:
                run = await test_service.get_run(db, self.run_id)
                if run is None or run.status != "running":
                    return
                if self.acked > run.last_acked_step:
                    run.last_acked_step = self.acked
                if not await test_service.acquire_lease(
                        db, run, SERVER_OWNER, settings.test_lease_seconds):
                    return


# ==================== 挂载 ====================

# 非 local 模式下要允许局域网 Host：MCP 自带的 DNS 重绑定防护默认只认回环，
# 否则远程请求会先被它判成 421，走不到我们自己的 token 校验。
# 放行之后由 web/access.py 的中间件负责鉴权；local 模式保持防护开启。
_ACCESS_MODE = (getattr(settings, "mcp_access", "local") or "local").lower()
_TRANSPORT_SECURITY = None
if _ACCESS_MODE != "local":
    try:
        from mcp.server.transport_security import TransportSecuritySettings
        _TRANSPORT_SECURITY = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    except Exception:                     # 旧版 SDK 没有这个类时忽略
        _TRANSPORT_SECURITY = None

mcp_app = mcp.streamable_http_app(streamable_http_path="/",
                                  transport_security=_TRANSPORT_SECURITY)


@asynccontextmanager
async def _lifespan(_app):
    # 挂载的子应用不会自动跑自己的 lifespan，session manager 必须在这里起
    async with mcp.session_manager.run():
        yield


app.mount("/mcp", mcp_app)
app.router.lifespan_context = _lifespan

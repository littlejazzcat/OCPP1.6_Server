"""测试执行器（服务端版）——逐行对应 static/js/test_mode/runner.js 的 executePlan。

只解释 plan，不做判定；判定始终由 services/test_verdict.py 复核。
两边的推进语义必须一致，contract 由 tests/test_executor.py 与
tests/js/runner.test.js 共用 tests/fixtures/plans.json 保证。

io 契约（与浏览器版同名同语义）：
    send_frame(frame, step)                                   -> None（失败抛异常）
    message_total()                                           -> int
    wait_conf(matcher, timeout_ms, policy, since_seq)         -> {ok, stopped?, ts, seq}
    wait_request(matcher, timeout_ms, policy, since_seq)      -> {ok, stopped?, ts, seq}
    sleep(ms) / now() -> ms / is_running() -> bool

hooks（对应 JS 的 onStepState/onResult/onAudit/onTimeout/onStatePersist）：
    on_step_state(no, state, detail) / on_result(result) / on_audit(ev)
    on_timeout(no, source, policy, elapsed_ms) / on_state_persist(snapshot)
"""

import asyncio
import re
import time
from datetime import datetime

from services import test_verdict
from services.step_schema import substitute_placeholders  # noqa: F401  （旧导入路径）

# 与 runner.js 的 DEFAULT_HOOKS 对应
DEFAULT_HOOKS = {
    "on_step_state": lambda no, state, detail=None: None,
    "on_result": lambda result: None,
    "on_audit": lambda ev: None,
    "on_timeout": lambda no, source, policy, elapsed_ms: None,
    "on_state_persist": lambda snapshot: None,
    "on_event": lambda step_no, event_type, payload: None,   # 收尾等非步骤事件
}

CLEANUP_TIMEOUT_MS = 5000          # 单条收尾报文等应答的上限
_FRAME_ACTION = re.compile(r'^\s*\[\s*2\s*,\s*"[^"]*"\s*,\s*"([^"]+)"')

OBSERVE_WAIT = re.compile(r"等待|观察|等\s*\d+")


async def _default_sleep(ms):
    await asyncio.sleep(max(0.0, ms) / 1000)


def effective_timeout(t, hard_cap_ms):
    """t 为 None 表示用例未声明超时 -> 用硬上限，并且要记一条审计事件"""
    if t is None:
        return {"ms": hard_cap_ms, "cap": True}
    return {"ms": max(0.0, float(t) * 1000), "cap": False}


def _frame_action(frame: str) -> str:
    m = _FRAME_ACTION.match(str(frame or ""))
    return m.group(1) if m else ""


async def run_cleanup(plan, io, hooks=None):
    """执行 plan.cleanup：主流程结束后按顺序下发，用于把现场恢复原状。

    - 成功、失败、中止都会执行（由调用方放在 finally 语义里）
    - 结果不参与判定，只通过 on_event 记录
    - 单条最多等 CLEANUP_TIMEOUT_MS，超时继续下一条
    """
    frames = (plan or {}).get("cleanup") or []
    if not frames:
        return
    h = dict(DEFAULT_HOOKS)
    h.update(hooks or {})
    for i, frame in enumerate(frames, 1):
        action = _frame_action(frame)
        ok = False
        try:
            before = await io.message_total()
            await io.send_frame(frame, {"no": 0, "kind": "A", "advance_on": "conf",
                                        "action": action, "manual": ""})
            r = await io.wait_conf({"action": action, "match": {}},
                                   CLEANUP_TIMEOUT_MS, "continue", before)
            ok = bool(r and r.get("ok"))
        except Exception:
            ok = False
        h["on_event"](0, "cleanup", {"index": i, "action": action, "ok": ok})


async def execute_plan(plan, io, hooks=None):
    h = dict(DEFAULT_HOOKS)
    h.update(hooks or {})
    plan = plan or {}
    steps = plan.get("steps") or []
    # 与浏览器版一致：io 不提供时用默认实现
    now = getattr(io, "now", None) or (lambda: time.time() * 1000)
    sleep = getattr(io, "sleep", None) or _default_sleep
    is_running = getattr(io, "is_running", None) or (lambda: True)
    hard_cap_ms = max(1, float(plan.get("hard_cap_seconds") or 300)) * 1000
    budget_ms = None
    if plan.get("budget_seconds") is not None:
        budget_ms = float(plan["budget_seconds"]) * 1000
    started_at = now()

    audit, observations, states = [], [], {}
    last_anchor_at = None
    cursor_seq = 0          # 上一条已匹配报文序号：C 类等待从这里往后找
    failed_count = 0
    aborted = False
    abort_reason = ""

    def budget_left():
        return None if budget_ms is None else budget_ms - (now() - started_at)

    def cap_by_budget(ms):
        left = budget_left()
        return ms if left is None else max(0.0, min(ms, left))

    def budget_out():
        left = budget_left()
        return left is not None and left <= 0

    def emit(no, state, detail=None):
        states[no] = state
        h["on_step_state"](no, state, detail)
        h["on_state_persist"]({"step_no": no, "state": state})

    for i, s in enumerate(steps):
        if not is_running():
            aborted, abort_reason = True, "已停止"
            break
        left = budget_left()
        if left is not None and left <= 0:
            aborted, abort_reason = True, "用例全局预算超时"
            break

        no = s.get("no") or i + 1

        # 间隔：只作用于平台主动报文；静态=发送前延时，动态=上一条 conf 后延时
        interval = s.get("interval") or {}
        if s.get("frame") and float(interval.get("seconds") or 0) > 0:
            wait_ms = float(interval["seconds"]) * 1000
            if interval.get("mode") == "dynamic" and last_anchor_at is not None:
                wait_ms = max(0.0, last_anchor_at + wait_ms - now())
            emit(no, "sending", {"phase": "interval", "wait_ms": wait_ms, "interval": interval})
            await sleep(cap_by_budget(wait_ms))
            if not is_running():
                aborted, abort_reason = True, "已停止"
                break

        ok, reason, policy = True, "", "fail"
        out_of_budget = False
        stopped = False
        before = await io.message_total()

        if s.get("frame"):
            emit(no, "sending", {"phase": "send"})
            try:
                await io.send_frame(s["frame"], s)
            except Exception as e:                      # 发送失败不抛，按步骤失败处理
                ok = False
                reason = "发送失败：" + str(e)

        # A/B：等待本条请求的应答（A 且 advance_on=interval 时不等）
        if ok and s.get("frame") and s.get("kind") in ("A", "B"):
            if s.get("advance_on") == "conf" or s.get("kind") == "B":
                declared = s.get("conf_timeout")
                t = effective_timeout(
                    declared if declared is not None else plan.get("conf_timeout"), hard_cap_ms)
                emit(no, "waiting", {"wait": "conf", "timeout_ms": t["ms"],
                                     "manual": s.get("manual") or ""})
                since_seq = max(cursor_seq, before)
                r = await io.wait_conf({"action": s.get("action") or "",
                                        "match": s.get("match") or {}},
                                       cap_by_budget(t["ms"]),
                                       s.get("on_timeout") or "fail", since_seq)
                if r and r.get("ok"):
                    last_anchor_at = float(r["ts"]) if r.get("ts") is not None else now()
                    if r.get("seq") is not None:
                        cursor_seq = max(cursor_seq, int(r["seq"]))
                else:
                    stopped = bool(r and r.get("stopped"))
                    ok = False
                    policy = s.get("on_timeout") or "fail"
                    reason = "应答内容不符" if (r and r.get("mismatch")) else "等待应答超时"
                    h["on_timeout"](no, "conf", policy, t["ms"])
                    if t["cap"] and not stopped:
                        ev = {"type": "hard_cap", "step": no, "source": "conf"}
                        audit.append(ev)
                        h["on_audit"](ev)
                    out_of_budget = budget_out()
            else:
                last_anchor_at = now()

        # B/C：等待桩主动请求（action + match 均由用例声明）
        await_spec = s.get("await")
        if ok and await_spec:
            t = effective_timeout(await_spec.get("timeout"), hard_cap_ms)
            emit(no, "waiting", {"wait": await_spec.get("action"), "timeout_ms": t["ms"],
                                 "manual": s.get("manual") or ""})
            # C 类应从上一条已匹配报文之后找，早到的触发报文也算数
            r = await io.wait_request(
                {"action": await_spec.get("action"), "match": await_spec.get("match") or {}},
                cap_by_budget(t["ms"]),
                await_spec.get("on_timeout") or "fail", cursor_seq)
            if r and r.get("ok"):
                last_anchor_at = float(r["ts"]) if r.get("ts") is not None else now()
                if r.get("seq") is not None:
                    cursor_seq = max(cursor_seq, int(r["seq"]))
            else:
                stopped = bool(r and r.get("stopped"))
                ok = False
                policy = await_spec.get("on_timeout") or "fail"
                reason = "等待 " + str(await_spec.get("action")) + " 超时"
                h["on_timeout"](no, "request:" + str(await_spec.get("action")), policy, t["ms"])
                if t["cap"] and not stopped:
                    ev = {"type": "hard_cap", "step": no, "source": "request",
                          "action": await_spec.get("action")}
                    audit.append(ev)
                    h["on_audit"](ev)
                out_of_budget = budget_out()

        # 无报文、无等待：观察/等待类按用例时长
        if ok and not s.get("frame") and not await_spec:
            # 先发一个 waiting 事件：服务端据此校验等待时长（也会落 step_start 审计）
            emit(no, "waiting", {"phase": "observe", "manual": s.get("manual") or "",
                                 "timeout_ms": 0})
            if OBSERVE_WAIT.search(s.get("text") or ""):
                need_ms = max(1.0, float(plan.get("wait_seconds") or 3)) * 1000
            else:
                need_ms = 300
            await sleep(cap_by_budget(need_ms))
            last_anchor_at = now()

        observations.append({"step": no, "ok": ok, "reason": reason,
                             "stage": s.get("stage"), "kind": s.get("kind")})

        if stopped:
            aborted, abort_reason = True, "已停止"
            break
        if ok:
            emit(no, "done")
        elif out_of_budget:
            emit(no, "failed", {"reason": reason})
            failed_count += 1
            aborted, abort_reason = True, reason + "（用例全局预算用尽）"
            break
        elif s.get("stage") == "setup":
            if (plan.get("setup_on_fail") or "abort") == "skip":
                emit(no, "skipped", {"reason": reason})
                continue
            emit(no, "failed", {"reason": reason})
            failed_count += 1
            aborted, abort_reason = True, f"准备步骤 {no} {reason}（setup_on_fail=abort）"
            break
        elif policy == "continue":
            emit(no, "done", {"reason": reason, "continued": True})
        else:
            emit(no, "failed", {"reason": reason})
            failed_count += 1
            if policy == "abort":
                aborted, abort_reason = True, f"步骤 {no} {reason}（on_timeout=abort）"
                break

    # 无论成功、失败还是中止，都把现场恢复回去，避免污染下一条用例
    await run_cleanup(plan, io, h)

    result = {"aborted": aborted, "reason": abort_reason, "failedCount": failed_count,
              "audit": audit, "observations": observations, "states": states}
    h["on_result"](result)
    return result


# ==================== 占位符 ====================
# 实现在 step_schema（导入期校验帧格式也要用同一套替换），这里只是保持旧导入路径可用


# ==================== 接到真实连接与内存报文流 ====================

POLL_SECONDS = 0.05          # 浏览器版靠 300ms 轮询 HTTP 查库；这里直接扫内存


class SessionIO:
    """io 实现：必须在 app 进程内使用（依赖 ocpp_server.server.connections 与 test_session）"""

    def __init__(self, charge_box_id, active):
        self.charge_box_id = charge_box_id
        self.active = active
        self.running = True

    # --- 控制 ---
    def stop(self):
        self.running = False

    def is_running(self):
        return self.running

    # --- 时钟 ---
    def now(self):
        return time.time() * 1000

    async def sleep(self, ms):
        await asyncio.sleep(max(0.0, ms) / 1000)

    # --- 报文 ---
    async def message_total(self):
        return len(self.active.messages)

    async def send_frame(self, frame, step=None):
        # 延迟导入：services 被 ocpp_server 反向依赖，模块级导入会成环
        from ocpp_server.server import get_connection
        handler = get_connection(self.charge_box_id)
        if handler is None:
            raise RuntimeError("充电桩已断开")
        text = substitute_placeholders(frame)
        text = text.replace("<RUN_TRANSACTION_ID>", self._run_transaction_id())
        await handler.send_test_frame(text)

    def _run_transaction_id(self) -> str:
        """本用例内桩上报过的最新 transactionId，供收尾的 RemoteStopTransaction /
        RequestStopTransaction 使用。

        2.0.1 的交易号在 TransactionEvent 的 transactionInfo.transactionId 里，
        顶层没有 transactionId，所以两种位置都要看。
        """
        for m in reversed(self.active.messages):
            payload = m.get("payload") or {}
            if not isinstance(payload, dict):
                continue
            if payload.get("transactionId") is not None:
                return str(payload["transactionId"])
            info = payload.get("transactionInfo")
            if isinstance(info, dict) and info.get("transactionId") is not None:
                return str(info["transactionId"])
        return "0"

    @staticmethod
    def _ts(m):
        try:
            return datetime.fromisoformat(str(m.get("ts_iso") or "")).timestamp() * 1000
        except Exception:
            return time.time() * 1000

    async def _wait(self, find, timeout_ms, reject=None):
        """reject：同 action 的应答到了但内容不匹配 —— 立即失败，不等满超时"""
        deadline = self.now() + max(0.0, float(timeout_ms))
        while True:
            if not self.running:            # stop_run / 租约丢失：立即退出，不等满超时
                return {"ok": False, "stopped": True}
            from ocpp_server import test_session as _ts
            if _ts.is_skip_requested(self.active.run_id):
                return {"ok": False, "stopped": True, "skipped": True}
            hit = find(self.active.messages)
            if hit:
                return {"ok": True, "ts": self._ts(hit), "seq": hit.get("seq")}
            if reject is not None and reject(self.active.messages) is not None:
                return {"ok": False, "mismatch": True}
            if self.now() >= deadline:
                return {"ok": False, "stopped": not self.running}
            await asyncio.sleep(min(POLL_SECONDS, max(0.005, (deadline - self.now()) / 1000)))

    async def wait_conf(self, matcher, timeout_ms, policy, since_seq):
        matcher = matcher or {}
        action = matcher.get("action") or ""
        match = matcher.get("match") or None
        reject = None
        if match:
            # 同 action 的应答已到但不满足 match -> 立刻判失败（省掉整段 conf_timeout）
            reject = lambda msgs: test_verdict._find_conf(msgs, since_seq, action)
        return await self._wait(
            lambda msgs: test_verdict._find_conf(msgs, since_seq, action, match),
            timeout_ms, reject)

    async def wait_request(self, matcher, timeout_ms, policy, since_seq):
        return await self._wait(
            lambda msgs: test_verdict._find_request(msgs, since_seq, matcher or {}), timeout_ms)

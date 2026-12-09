"""测试执行器（服务端版）——逐行对应 static/js/test_mode/runner.js 的 executePlan。

只解释 plan，不做判定；判定始终由 services/test_verdict.py 复核。
两边的推进语义必须一致，contract 由 tests/test_executor.py 与
tests/js/runner.test.js 共用 tests/fixtures/plans.json 保证。

v3 的一步 = do[] + wait[]：
    do[]   要发什么（source / frame / interval）
    wait[] 要等什么（reply_to 等应答 / action 等主动上报 / expect 缺席 / count 次数）

io 契约（与浏览器版同名同语义）：
    send_frame(frame, step)                                   -> None（失败抛异常）
    message_total()                                           -> int
    wait_conf(matcher, timeout_ms, policy, since_seq)         -> {ok, stopped?, ts, seq}
    wait_request(matcher, timeout_ms, policy, since_seq)      -> {ok, stopped?, ts, seq}
    find_conf(matcher, since_seq)                             -> {seq, ts} | None（非阻塞）
    find_request(matcher, since_seq)                          -> {seq, ts} | None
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
ABSENT_POLL_MS = 200               # 缺席断言轮询间隔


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
            await io.send_frame(frame, {"no": 0, "do": [{"source": "ocpp", "frame": frame}],
                                        "wait": [], "action": action, "manual": ""})
            r = await io.wait_conf({"action": action, "match": {}},
                                   CLEANUP_TIMEOUT_MS, "continue", before)
            ok = bool(r and r.get("ok"))
        except Exception:
            ok = False
        h["on_event"](0, "cleanup", {"index": i, "action": action, "ok": ok})


async def _run_wait(no, wi, w, actions, anchors, step_anchor, plan,
                    io, hard_cap_ms, cap_by_budget, start_ms, now, sleep, is_running):
    """执行一条 wait，返回 {ok, stopped, mismatch, seq, ts, cap, label, elapsed_ms, reason}"""
    source = w.get("source") or "ocpp"
    reply_to = w.get("reply_to")
    timeout = w.get("timeout")
    if timeout is None and reply_to is not None:
        timeout = plan.get("conf_timeout")
    t = effective_timeout(timeout, hard_cap_ms)
    timeout_ms = cap_by_budget(t["ms"])
    deadline = start_ms + timeout_ms
    policy = w.get("on_timeout") or "fail"
    expect = w.get("expect") or "present"
    count = int(w.get("count") or 1)

    if reply_to is not None:
        idx = int(reply_to)
        action = _frame_action((actions[idx] or {}).get("frame"))
        anchor = max(step_anchor, anchors[idx] if idx < len(anchors) else 0)
        matcher = {"action": action, "match": w.get("match") or {}}
        label = f"应答 {action}" if action else "应答"
        wait_fn, find_fn = io.wait_conf, getattr(io, "find_conf", None)
    else:
        action = w.get("action") or ""
        anchor = step_anchor
        matcher = {"action": action, "match": w.get("match") or {}}
        label = action or "上报"
        wait_fn, find_fn = io.wait_request, getattr(io, "find_request", None)

    base = {"policy": policy, "cap": t["cap"], "label": label, "elapsed_ms": timeout_ms}

    # 缺席断言：窗口内出现即失败，窗口走完才算通过
    if expect == "absent":
        while True:
            if not is_running():
                return {**base, "ok": False, "stopped": True, "reason": "已停止"}
            hit = find_fn(matcher, anchor) if find_fn else None
            if hit:
                return {**base, "ok": False, "mismatch": False,
                        "reason": f"不应出现 {label}，但窗口内收到了",
                        "seq": hit.get("seq"), "ts": hit.get("ts")}
            remaining = deadline - now()
            if remaining <= 0:
                return {**base, "ok": True, "absent": True, "seq": None, "ts": None}
            await sleep(min(ABSENT_POLL_MS, remaining))

    seq, ts = anchor, None
    for _ in range(count):
        remaining = deadline - now()
        if remaining <= 0:
            return {**base, "ok": False, "reason": f"等待 {label} 超时", "seq": seq, "ts": ts}
        r = await wait_fn(matcher, remaining, policy, seq)
        if not (r and r.get("ok")):
            stopped = bool(r and r.get("stopped"))
            reason = "应答内容不符" if (r and r.get("mismatch")) else f"等待 {label} 超时"
            return {**base, "ok": False, "stopped": stopped,
                    "mismatch": bool(r and r.get("mismatch")), "reason": reason,
                    "seq": seq, "ts": ts}
        if r.get("seq") is not None:
            seq = max(seq, int(r["seq"]))
        if r.get("ts") is not None:
            ts = float(r["ts"])
    return {**base, "ok": True, "seq": seq, "ts": ts, "reason": ""}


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
    cursor_seq = 0          # 上一条已匹配报文序号：wait 从这里往后找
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
        actions = s.get("do") or []
        waits = s.get("wait") or []
        step_anchor = cursor_seq

        # 无报文、无等待：观察/等待类按用例时长
        if not actions and not waits:
            emit(no, "waiting", {"phase": "observe", "manual": s.get("manual") or "",
                                 "timeout_ms": 0})
            if OBSERVE_WAIT.search(s.get("text") or ""):
                need_ms = max(1.0, float(plan.get("wait_seconds") or 3)) * 1000
            else:
                need_ms = 300
            await sleep(cap_by_budget(need_ms))
            last_anchor_at = now()
            observations.append({"step": no, "ok": True, "reason": "",
                                 "stage": s.get("stage"), "kind": "observe"})
            emit(no, "done")
            continue

        ok, reason, policy = True, "", "fail"
        out_of_budget = False
        stopped = False
        anchors = []

        # ---------- do ----------
        for ai, act in enumerate(actions):
            interval = act.get("interval") or {}
            if float(interval.get("seconds") or 0) > 0:
                wait_ms = float(interval["seconds"]) * 1000
                if interval.get("mode") == "dynamic" and last_anchor_at is not None:
                    wait_ms = max(0.0, last_anchor_at + wait_ms - now())
                emit(no, "sending", {"phase": "interval", "wait_ms": wait_ms,
                                     "interval": interval, "index": ai})
                await sleep(cap_by_budget(wait_ms))
                if not is_running():
                    aborted, abort_reason = True, "已停止"
                    break
            anchors.append(await io.message_total())
            emit(no, "sending", {"phase": "send", "index": ai})
            try:
                await io.send_frame(act.get("frame") or "", s)
            except Exception as e:                      # 发送失败不抛，按步骤失败处理
                ok = False
                reason = "发送失败：" + str(e)
                break
        if not is_running():
            aborted, abort_reason = True, "已停止"
            break

        # ---------- wait ----------
        wait_start = now()
        hits = {}
        if ok:
            for wi, w in enumerate(waits):
                t_ms = w.get("timeout")
                if t_ms is None and w.get("reply_to") is not None:
                    t_ms = plan.get("conf_timeout")
                emit(no, "waiting", {"wait": w.get("action") or (
                    "应答" if w.get("reply_to") is not None else ""),
                    "timeout_ms": cap_by_budget(effective_timeout(t_ms, hard_cap_ms)["ms"]),
                    "manual": s.get("manual") or "", "index": wi})
                r = await _run_wait(no, wi, w, actions, anchors, step_anchor, plan,
                                    io, hard_cap_ms, cap_by_budget, wait_start,
                                    now, sleep, is_running)
                hits[wi] = r
                if not r.get("ok"):
                    ok = False
                    policy = r.get("policy") or "fail"
                    reason = r.get("reason") or "等待失败"
                    stopped = bool(r.get("stopped"))
                    h["on_timeout"](no, r.get("label") or "", policy, r.get("elapsed_ms") or 0)
                    if r.get("cap") and not stopped:
                        ev = {"type": "hard_cap", "step": no,
                              "source": r.get("label"), "wait": wi}
                        audit.append(ev)
                        h["on_audit"](ev)
                    out_of_budget = budget_out()
                    break

        # ---------- 顺序约束 ----------
        order = s.get("order")
        if ok and order:
            seqs = []
            for pos in order:
                seq = (hits.get(int(pos)) or {}).get("seq")
                if seq is None:
                    ok, reason = False, f"order 引用的 wait[{pos}] 没有命中报文"
                    break
                seqs.append(int(seq))
            if ok and any(b <= a for a, b in zip(seqs, seqs[1:])):
                ok, reason = False, "报文顺序与 order 不符"

        if ok:
            matched = [r.get("seq") for r in hits.values() if r.get("seq") is not None]
            if matched:
                cursor_seq = max(cursor_seq, max(int(x) for x in matched))
                ts = [r.get("ts") for r in hits.values() if r.get("ts") is not None]
                last_anchor_at = max(ts) if ts else now()
            elif actions:
                last_anchor_at = now()

        observations.append({"step": no, "ok": ok, "reason": reason,
                             "stage": s.get("stage"), "kind": "do" if actions else "wait"})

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
            return datetime.fromisoformat(str(m.get("ts_iso"))).timestamp() * 1000
        except Exception:
            return time.time() * 1000

    @staticmethod
    def _hit(m):
        return {"seq": m.get("seq"), "ts": SessionIO._ts(m)}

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
            # 同 action 的应答已到但不满足 match -> 立刻判失败（省掉整段超时）
            reject = lambda msgs: test_verdict._find_conf(msgs, since_seq, action)
        return await self._wait(
            lambda msgs: test_verdict._find_conf(msgs, since_seq, action, match),
            timeout_ms, reject)

    async def wait_request(self, matcher, timeout_ms, policy, since_seq):
        return await self._wait(
            lambda msgs: test_verdict._find_request(msgs, since_seq, matcher or {}), timeout_ms)

    # --- 非阻塞查询（缺席断言用） ---
    def find_conf(self, matcher, since_seq):
        matcher = matcher or {}
        hit = test_verdict._find_conf(self.active.messages, since_seq,
                                      matcher.get("action") or "", matcher.get("match") or None)
        return self._hit(hit) if hit else None

    def find_request(self, matcher, since_seq):
        hit = test_verdict._find_request(self.active.messages, since_seq, matcher or {})
        return self._hit(hit) if hit else None

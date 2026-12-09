"""测试结果的服务端复核：按 plan 快照 + 报文 + 执行事件重放判定。

客户端只上报观测，最终 passed/failed 以这里的结果为准。

v3 的步骤语义见 services/step_schema.py：一步 = do[] + wait[]。
"""

from __future__ import annotations

import json
import re
from datetime import datetime

from .step_schema import payload_matches

_WAIT_RE = re.compile(r"等待|观察|等\s*\d+")


def _event_dt(e: dict):
    try:
        return datetime.fromisoformat(str(e.get("ts_iso") or "").replace("Z", "+00:00"))
    except Exception:
        return None

_ACTION_SUFFIX = re.compile(r"\s*\((CALLRESULT|CALLERROR|CALL)\)(\s*\[raw\])?.*$", re.I)


def _action_name(m: dict) -> str:
    return _ACTION_SUFFIX.sub("", str(m.get("action") or "")).strip()


def _is_call(m: dict) -> bool:
    if m.get("direction") != "IN":
        return False
    if m.get("msg_type") == 2:
        return True
    if re.search(r"\(CALL\)", m.get("action") or "", re.I):
        return True
    return bool(re.match(r"^\[\s*2\s*,", str(m.get("raw") or "").strip()))


def _is_result(m: dict) -> bool:
    if m.get("direction") != "IN":
        return False
    if m.get("msg_type") in (3, 4):
        return True
    if re.search(r"\(CALL(RESULT|ERROR)\)", m.get("action") or "", re.I):
        return True
    return bool(re.match(r"^\[\s*[34]\s*,", str(m.get("raw") or "").strip()))


def _find_conf(messages, after_seq: int, action: str, match: dict | None = None):
    for m in messages:
        if m.get("seq", 0) <= after_seq or not _is_result(m):
            continue
        if action and _action_name(m) != action:
            continue
        if not payload_matches(m.get("payload"), match):
            continue
        return m
    return None


def _find_request(messages, after_seq: int, await_spec: dict):
    action = await_spec.get("action") or ""
    match = await_spec.get("match") or {}
    for m in messages:
        if m.get("seq", 0) <= after_seq or not _is_call(m):
            continue
        if _action_name(m) != action:
            continue
        if payload_matches(m.get("payload"), match):
            return m
    return None


_FRAME_ACTION = re.compile(r'^\s*\[\s*2\s*,\s*"[^"]*"\s*,\s*"([^"]+)"')


def _frame_action(frame: str) -> str:
    m = _FRAME_ACTION.match(str(frame or ""))
    return m.group(1) if m else ""


def _timeout_hint(events: list[dict]) -> str:
    """本步有 timeout 事件时，给失败原因补上等待时长（报告里能看出是超时而非未执行）"""
    for e in events:
        if e.get("event_type") != "timeout":
            continue
        payload = e.get("payload") or {}
        ms = payload.get("elapsed_ms")
        try:
            return f"（等待 {int(float(ms))}ms 超时）"
        except (TypeError, ValueError):
            return "（等待超时）"
    return ""


def _event_anchor(events: list[dict]):
    """客户端上报的锚点：本步开始前已记录的报文条数"""
    for e in events:
        payload = e.get("payload") or {}
        if payload.get("msg_seq_before") is not None:
            return int(payload["msg_seq_before"])
    return None


def _step_anchors(steps, by_step) -> list[int | None]:
    out = []
    for s in steps:
        evs = by_step.get(int(s.get("no") or 0), [])
        out.append(_event_anchor(evs))
    return out


def _run_step_waits(s, anchor, messages, bound):
    """重放一步的 wait[]，返回 (ok, reason, hits, policy)"""
    actions = s.get("do") or []
    hits: dict[int, dict] = {}
    for wi, w in enumerate(s.get("wait") or []):
        reply_to = w.get("reply_to")
        expect = w.get("expect") or "present"
        count = int(w.get("count") or 1)
        match = w.get("match") or {}

        if reply_to is not None:
            idx = int(reply_to)
            frame = (actions[idx] or {}).get("frame") if idx < len(actions) else ""
            action = _frame_action(frame)
            start = anchor
            if expect == "absent":
                hit = _find_conf(messages, start, action, match)
                if hit is not None:
                    return False, f"不应出现应答 {action}，但收到了", hits, (w.get("on_timeout") or "fail")
                hits[wi] = {"seq": None, "ts": None, "absent": True}
                continue
            seq, last = start, None
            for _ in range(count):
                last = _find_conf(messages, seq, action, match)
                if last is None:
                    loose = _find_conf(messages, seq, action)
                    if loose is not None:
                        return False, (
                            "应答内容不符：收到 "
                            + json.dumps(loose.get("payload"), ensure_ascii=False)
                            + "，期望满足 "
                            + json.dumps(match, ensure_ascii=False)), hits, (w.get("on_timeout") or "fail")
                    return False, f"没有收到该请求的应答（CALLRESULT/CALLERROR）", hits, (w.get("on_timeout") or "fail")
                seq = last.get("seq", seq)
            hits[wi] = last
            continue

        action = w.get("action") or ""
        if expect == "absent":
            hit = _find_request_between(messages, anchor, bound, action, match)
            if hit is not None:
                return False, f"不应出现 {action}，但收到了", hits, (w.get("on_timeout") or "fail")
            hits[wi] = {"seq": None, "ts": None, "absent": True}
            continue

        seq, last = anchor, None
        for _ in range(count):
            last = _find_request(messages, seq, {"action": action, "match": match})
            if last is None:
                return False, f"没有收到桩主动报文 {action}", hits, (w.get("on_timeout") or "fail")
            seq = last.get("seq", seq)
        hits[wi] = last

    order = s.get("order")
    if order:
        seqs = []
        for pos in order:
            seq = (hits.get(int(pos)) or {}).get("seq")
            if seq is None:
                return False, f"order 引用的 wait[{pos}] 没有命中报文", hits, "fail"
            seqs.append(int(seq))
        if any(b <= a for a, b in zip(seqs, seqs[1:])):
            return False, "报文顺序与 order 不符", hits, "fail"
    return True, "", hits, "fail"


def _find_request_between(messages, start: int, bound: int, action: str, match: dict):
    for m in messages:
        seq = m.get("seq", 0)
        if seq <= start or seq >= bound or not _is_call(m):
            continue
        if action and _action_name(m) != action:
            continue
        if payload_matches(m.get("payload"), match):
            return m
    return None


def compute_verdict(plan: dict, messages: list[dict], events: list[dict]) -> dict:
    steps = (plan or {}).get("steps") or []
    messages = sorted(messages, key=lambda m: m.get("seq", 0))
    by_step: dict[int, list[dict]] = {}
    for e in events:
        by_step.setdefault(int(e.get("step_no") or 0), []).append(e)

    run_result = next((e for e in events if e.get("event_type") == "run_result"), None)
    failures: list[dict] = []
    notes: list[str] = []
    aborted = False
    if run_result:
        payload = run_result.get("payload") or {}
        if payload.get("aborted"):
            aborted = True
            if payload.get("reason"):
                notes.append(f"执行中止：{payload['reason']}")

    anchors = _step_anchors(steps, by_step)
    max_seq = max([int(m.get("seq") or 0) for m in messages], default=0) + 1

    cursor = 0
    for i, s in enumerate(steps):
        no = int(s.get("no") or 0)
        evs = by_step.get(no, [])
        actions = s.get("do") or []
        waits = s.get("wait") or []

        # 有发送：锚点取客户端上报的 msg_seq_before，拿不到退回 cursor
        anchor = anchors[i] if actions and anchors[i] is not None else cursor
        # 缺席断言的窗口：到下一个有锚点的步骤为止
        bound = next((a for a in anchors[i + 1:] if a is not None), max_seq)
        bound = max(bound, anchor + 1)

        ok, reason = True, ""
        hits: dict = {}
        wait_policy = "fail"

        if not actions and not waits:
            # 观察类步骤没有报文证据，必须由客户端明确上报执行结果；
            # 没有事件说明该步未执行，不能默认通过。
            ev = next((e for e in evs if e.get("event_type") == "step_result"), None)
            if ev is None:
                ok = False
                reason = "步骤未执行（缺少执行事件）"
            elif (ev.get("payload") or {}).get("ok") is False:
                ok = False
                reason = (ev.get("payload") or {}).get("reason") or "步骤未完成"
            elif _WAIT_RE.search(str(s.get("text") or "")):
                expected = max(1, int(plan.get("wait_seconds") or 3))
                start_ev = next((e for e in evs if e.get("event_type") == "step_start"), None)
                t0, t1 = _event_dt(start_ev or {}), _event_dt(ev)
                if t0 and t1:
                    elapsed = (t1 - t0).total_seconds()
                    if elapsed + 0.5 < expected:
                        ok = False
                        reason = f"等待时长不足（{elapsed:.1f}s < {expected}s）"
        else:
            ok, reason, hits, wait_policy = _run_step_waits(s, anchor, messages, bound)
            if ok:
                matched = [h.get("seq") for h in hits.values() if h.get("seq") is not None]
                if matched:
                    anchor = max(int(x) for x in matched)
                elif actions:
                    anchor = cursor

        cursor = max(cursor, anchor)

        if ok:
            continue

        hint = _timeout_hint(evs)
        if hint and hint not in reason:
            reason += hint

        policy = wait_policy if not ok else (s.get("on_timeout") or "fail")

        if s.get("stage") == "setup":
            if (plan or {}).get("setup_on_fail") == "skip":
                notes.append(f"准备步骤 {no} 跳过：{reason}")
                continue
            failures.append({"step": no, "reason": reason, "stage": "setup"})
            aborted = True
            notes.append(f"准备步骤 {no} 失败并中止：{reason}")
            break

        if policy == "continue":
            notes.append(f"步骤 {no} 超时已跳过：{reason}")
            continue
        failures.append({"step": no, "reason": reason, "stage": "assert"})
        if policy == "abort":
            aborted = True
            notes.append(f"步骤 {no} 失败并中止：{reason}")
            break

    status = "failed" if failures or aborted else "passed"

    if run_result:
        client_status = (run_result.get("payload") or {}).get("client_status")
        if client_status and client_status != status:
            notes.append(f"客户端判定 {client_status} 与服务端复核 {status} 不一致，已采用服务端结果")

    return {
        "status": status,
        "aborted": aborted,
        "failures": failures,
        "notes": notes,
        "source": "server",
    }


def verdict_from_plan_json(plan_json: str, messages: list[dict], events: list[dict]) -> dict | None:
    try:
        plan = json.loads(plan_json)
    except Exception:
        return None
    if not isinstance(plan, dict) or not plan.get("steps"):
        return None
    return compute_verdict(plan, messages, events)

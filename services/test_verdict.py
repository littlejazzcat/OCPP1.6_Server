"""测试结果的服务端复核：按 plan 快照 + 报文 + 执行事件重放判定。

客户端只上报观测，最终 passed/failed 以这里的结果为准。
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

    cursor = 0
    for s in steps:
        no = int(s.get("no") or 0)
        evs = by_step.get(no, [])
        frame = str(s.get("frame") or "")
        if frame:
            # 平台主动：从本步发送点之后找应答
            anchor = _event_anchor(evs)
            if anchor is None:
                anchor = cursor
        else:
            # 桩主动/观察：从上一处已匹配报文之后找，早到的触发报文也算数
            anchor = cursor

        ok, reason = True, ""

        if frame:
            need_conf = (s.get("kind") in ("A", "B")) and (
                s.get("advance_on") == "conf" or s.get("kind") == "B")
            if need_conf:
                action = s.get("action") or ""
                conf = _find_conf(messages, anchor, action, s.get("match"))
                if conf is None:
                    loose = _find_conf(messages, anchor, action)
                    if loose is not None:
                        ok, reason = False, (
                            "应答内容不符：收到 "
                            + json.dumps(loose.get("payload"), ensure_ascii=False)
                            + "，期望满足 "
                            + json.dumps(s.get("match"), ensure_ascii=False))
                    else:
                        ok, reason = False, "没有收到该请求的应答（CALLRESULT/CALLERROR）"
                else:
                    anchor = conf.get("seq", anchor)

        if ok and s.get("await"):
            req = _find_request(messages, anchor, s["await"])
            if req is None:
                ok = False
                reason = f"没有收到桩主动报文 {s['await'].get('action')}"
            else:
                anchor = req.get("seq", anchor)

        if ok and not frame and not s.get("await"):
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

        cursor = max(cursor, anchor)
        if ok:
            continue

        hint = _timeout_hint(evs)
        if hint and hint not in reason:
            reason += hint

        policy = s.get("on_timeout") or "fail"
        if s.get("await"):
            policy = s["await"].get("on_timeout") or policy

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

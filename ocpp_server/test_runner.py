"""结构化测试用例执行器

用例数据：ocpp_server/testcases/*.json（内置，随包分发）
- 每个文件一个模块：{"module": "...", "order": n, "cases": [...]}
- 用例字段：id / title / priority / core / precondition / setup / steps / expectNote / basis / cleanup
- 报文 payload 直接使用线上格式（camelCase）

执行约定：
- setup / cleanup 由前端在选中用例与结束用例时自动调用
- steps 逐步执行（前端逐条触发）
- 所有报文 uniqueId = 用例编号，前端按 uid 过滤报文区
- 占位符：<NOW> / <NOW-10m> / <NOW+2h> / <NOW-15d> / <TXID>（当前进行中交易号）
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ocpp.messages import Call, CallError, CallResult

logger = logging.getLogger(__name__)

CASE_DIR = Path(__file__).parent / "testcases"

_modules_cache: list[dict] | None = None
_cases_cache: dict[str, dict] = {}

_TIME_TOKEN = re.compile(r"<NOW(?:(?P<sign>[+-])(?P<num>\d+)(?P<unit>[mhd]))?>")


# ==================== 用例加载 ====================

def load_cases(force: bool = False) -> list[dict]:
    """加载内置用例，返回按 order 排序的模块列表"""
    global _modules_cache
    if _modules_cache is not None and not force:
        return _modules_cache

    _cases_cache.clear()
    modules = []
    if CASE_DIR.exists():
        for path in sorted(CASE_DIR.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception as e:
                logger.error(f"加载用例文件失败 {path.name}: {e}")
                continue
            module = {
                "module": data.get("module") or path.stem,
                "order": data.get("order", 999),
                "cases": data.get("cases", []),
            }
            for case in module["cases"]:
                case.setdefault("module", module["module"])
                _cases_cache[case["id"]] = case
            modules.append(module)
    modules.sort(key=lambda m: m["order"])
    _modules_cache = modules
    logger.info(f"已加载测试用例：{len(modules)} 个模块，{len(_cases_cache)} 条")
    return modules


def list_modules() -> list[dict]:
    """给前端用的精简列表"""
    modules = load_cases()
    out = []
    for m in modules:
        out.append({
            "module": m["module"],
            "cases": [
                {
                    "id": c["id"],
                    "title": c.get("title", ""),
                    "priority": c.get("priority", "P1"),
                    "core": bool(c.get("core")),
                    "precondition": c.get("precondition", ""),
                    "stepCount": len(c.get("steps", [])),
                }
                for c in m["cases"]
            ],
        })
    return out


def get_case(case_id: str) -> dict | None:
    if not _cases_cache:
        load_cases()
    return _cases_cache.get(case_id)


# ==================== 占位符 ====================

def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_time(text: str) -> str:
    def repl(m: re.Match) -> str:
        if not m.group("sign"):
            return _now_iso()
        num = int(m.group("num"))
        unit = m.group("unit")
        delta = {"m": timedelta(minutes=num), "h": timedelta(hours=num), "d": timedelta(days=num)}[unit]
        if m.group("sign") == "-":
            delta = -delta
        return (datetime.now(timezone.utc) + delta).strftime("%Y-%m-%dT%H:%M:%SZ")

    return _TIME_TOKEN.sub(repl, text)


async def _latest_tx_id(charge_box_id: str) -> int | None:
    """查该桩当前进行中的交易号（<TXID> 占位符）"""
    try:
        from sqlalchemy import select
        from models.database import async_session
        from models.schema import ChargePoint, Transaction

        async with async_session() as db:
            q = (
                select(Transaction.transaction_id)
                .join(ChargePoint, Transaction.charge_point_id == ChargePoint.id)
                .where(ChargePoint.charge_box_id == charge_box_id,
                       Transaction.end_timestamp.is_(None))
                .order_by(Transaction.start_timestamp.desc())
                .limit(1)
            )
            return (await db.execute(q)).scalar_one_or_none()
    except Exception as e:
        logger.warning(f"查询进行中交易失败: {e}")
        return None


async def resolve_payload(payload, charge_box_id: str) -> tuple[object, str | None]:
    """递归解析占位符，返回 (payload, 错误信息)"""
    tx_id: int | None = None
    tx_resolved = False
    need_tx = "<TXID>" in json.dumps(payload)

    if need_tx:
        tx_id = await _latest_tx_id(charge_box_id)
        tx_resolved = True
        if tx_id is None:
            return payload, "占位符 <TXID> 无法解析：当前没有进行中的交易"

    def walk(obj):
        if isinstance(obj, str):
            s = _resolve_time(obj)
            if "<TXID>" in s and tx_resolved:
                s = s.replace("<TXID>", str(tx_id))
            return s
        if isinstance(obj, list):
            return [walk(x) for x in obj]
        if isinstance(obj, dict):
            return {k: walk(v) for k, v in obj.items()}
        return obj

    return walk(payload), None


# ==================== 执行 ====================

def _dotted_get(data: dict, key: str):
    cur = data
    for part in key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _check_expect(spec: dict, resp) -> tuple[bool, str]:
    """比对期望：expect 键值对 / expectCallError"""
    is_error = isinstance(resp, CallError)
    if "expectCallError" in spec:
        want = bool(spec["expectCallError"])
        ok = is_error == want
        if is_error:
            detail = f"CALLERROR {resp.error_code}: {resp.error_description}"
        else:
            detail = "CALLRESULT"
        return ok, detail if ok else f"期望{'CALLERROR' if want else 'CALLRESULT'}，实际{detail}"

    expect = spec.get("expect") or {}
    if is_error:
        if not expect:
            return True, f"CALLERROR {resp.error_code}"
        return False, f"期望 {expect}，实际 CALLERROR {resp.error_code}: {resp.error_description}"

    actual = resp.payload or {}
    if not expect:
        return True, "收到应答"
    for key, want in expect.items():
        got = _dotted_get(actual, key)
        if got != want:
            return False, f"{key} 期望 {want!r}，实际 {got!r}"
    return True, "应答匹配"


async def _exec_action(handler, case_id: str, spec: dict) -> dict:
    """执行单个动作：发 CALL 并等待应答"""
    action = spec["action"]
    timeout = float(spec.get("timeout", 10))
    payload, err = await resolve_payload(spec.get("payload", {}), handler.id)
    if err:
        return {"action": action, "ok": False, "error": err}

    msg = Call(unique_id=case_id, action=action, payload=payload)
    started = datetime.now(timezone.utc)
    try:
        async with handler._call_lock:
            await handler._send(msg.to_json())
            resp = await handler._get_specific_response(case_id, timeout)
    except asyncio.TimeoutError:
        return {"action": action, "ok": False, "error": f"等待应答超时（{timeout}s）",
                "payload": payload}
    except Exception as e:
        logger.exception(f"[{handler.id}] 测试动作执行异常")
        return {"action": action, "ok": False, "error": f"发送失败: {e}", "payload": payload}

    elapsed = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
    ok, detail = _check_expect(spec, resp)
    if isinstance(resp, CallError):
        actual = {"callError": resp.error_code, "description": resp.error_description}
    else:
        actual = resp.payload if isinstance(resp, CallResult) else {}
    return {
        "action": action,
        "ok": ok,
        "detail": detail,
        "payload": payload,
        "actual": actual,
        "expect": spec.get("expect"),
        "expectCallError": spec.get("expectCallError"),
        "elapsedMs": elapsed,
    }


async def _run_steps(handler, case_id: str, steps: list[dict]) -> list[dict]:
    results = []
    for i, spec in enumerate(steps):
        r = await _exec_action(handler, case_id, spec)
        r["index"] = i
        r["title"] = spec.get("title", "")
        results.append(r)
        # 前置/清理任一失败即中止（步骤列表则全部执行，由前端决定是否继续）
        if steps is not None and spec.get("stopOnFail", True) and not r["ok"]:
            break
    return results


async def run_setup(handler, case_id: str) -> dict:
    case = get_case(case_id)
    if not case:
        return {"ok": False, "error": f"用例不存在: {case_id}"}
    results = await _run_steps(handler, case_id, case.get("setup", []))
    ok = all(r["ok"] for r in results)
    return {"ok": ok, "results": results}


async def run_step(handler, case_id: str, index: int) -> dict:
    case = get_case(case_id)
    if not case:
        return {"ok": False, "error": f"用例不存在: {case_id}"}
    steps = case.get("steps", [])
    if not (0 <= index < len(steps)):
        return {"ok": False, "error": f"步骤序号越界: {index}"}
    return await _exec_action(handler, case_id, steps[index])


async def run_cleanup(handler, case_id: str) -> dict:
    case = get_case(case_id)
    if not case:
        return {"ok": False, "error": f"用例不存在: {case_id}"}
    results = await _run_steps(handler, case_id, case.get("cleanup", []))
    ok = all(r["ok"] for r in results)
    return {"ok": ok, "results": results}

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
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from ocpp.messages import Call, CallError, CallResult

from . import message_bus
from . import test_lock

logger = logging.getLogger(__name__)


def conn_alive(handler) -> bool:
    """桩的 WebSocket 连接是否仍可用"""
    conn = getattr(handler, "_connection", None)
    if conn is None:
        return False
    try:
        from websockets.protocol import State
        return getattr(conn, "state", State.CLOSED) == State.OPEN
    except Exception:
        return True


def conn_error_text(exc: BaseException) -> str:
    """把 websockets 断链异常翻译成可读提示"""
    code = getattr(exc, "code", None)
    if code == 1006:
        return "连接已断开（1006，无关闭帧）— 桩可能重启/断电/网络中断"
    if code:
        return f"连接已断开（{code}）"
    text = str(exc) or exc.__class__.__name__
    return f"连接已断开：{text}"

PATH_TOKEN = re.compile(r"[^.\[\]]+|\[\d+\]")
_PATH_TOKEN = PATH_TOKEN

CASE_DIR = Path(__file__).parent / "testcases"

# 步骤间最小间隔：避免连续发帧导致桩处理不过来而掉线
STEP_GAP_SECONDS = 0.1

# 最近一次发送动作的报文序号：Wait 步骤用它作扫描基线（捕获动作触发后立即到达的报文）
_last_send_seq: dict[tuple, int] = {}

_modules_cache: list[dict] | None = None
_cases_cache: dict[str, dict] = {}

# 用例录入值缓存：{(cp, case_id): {field: value}}（供 <UNIT_NOT_ALLOWED> 等动态占位符使用）
_case_inputs: dict[tuple, dict] = {}

_TIME_TOKEN = re.compile(r"<NOW(?:(?P<sign>[+-])(?P<num>\d+)(?P<unit>[smhd]))?>")


# ==================== 用例加载 ====================

def load_cases(force: bool = False) -> list[dict]:
    """加载内置用例，返回按 order 排序的模块列表

    支持多个文件共用一个模块：文件里声明 "group"，同模块下按 group 分组。
    返回结构：[{module, groups: [{group, cases}]}]
    """
    global _modules_cache
    if _modules_cache is not None and not force:
        return _modules_cache

    _cases_cache.clear()
    merged: dict[str, dict] = {}
    if CASE_DIR.exists():
        for path in sorted(CASE_DIR.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception as e:
                logger.error(f"加载用例文件失败 {path.name}: {e}")
                continue
            module_name = data.get("module") or path.stem
            group_name = data.get("group", "")
            file_order = data.get("order", 999)
            module = merged.setdefault(module_name, {"module": module_name, "order": file_order, "groups": {}})
            module["order"] = min(module["order"], file_order)
            bucket = module["groups"].setdefault(group_name, {"order": file_order, "cases": []})
            for case in data["cases"]:
                case.setdefault("module", module_name)
                if group_name:
                    case["group"] = group_name
                _cases_cache[case["id"]] = case
                bucket["cases"].append(case)

    modules = []
    for module in merged.values():
        groups = [
            {"group": name, "cases": bucket["cases"]}
            for name, bucket in sorted(module["groups"].items(), key=lambda kv: kv[1]["order"])
        ]
        modules.append({"module": module["module"], "order": module["order"], "groups": groups})
    modules.sort(key=lambda m: m["order"])
    _modules_cache = modules
    logger.info(f"已加载测试用例：{len(modules)} 个模块，{len(_cases_cache)} 条")
    return modules


def list_modules() -> list[dict]:
    """给前端用的精简列表：模块 → 子分组 → 用例"""
    modules = load_cases()
    out = []
    for m in modules:
        groups = []
        for g in m["groups"]:
            groups.append({
                "group": g["group"],
                "cases": [
                    {
                        "id": c["id"],
                        "title": c.get("title", ""),
                        "priority": c.get("priority", "P1"),
                        "core": bool(c.get("core")),
                        "precondition": c.get("precondition", ""),
                        "desc": c.get("desc", ""),
                        "confirm": bool(c.get("confirmPrecondition")),
                        "stepCount": len(c.get("steps", [])),
                    }
                    for c in g["cases"]
                ],
            })
        out.append({"module": m["module"], "groups": groups})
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
        delta = {"s": timedelta(seconds=num), "m": timedelta(minutes=num),
                 "h": timedelta(hours=num), "d": timedelta(days=num)}[unit]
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
            # 独占的 <TXID> 直接解析为整数（避免 transactionId 变成字符串）
            if tx_resolved and obj.strip() == "<TXID>":
                return tx_id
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

def resolve_path(data, path: str):
    """按路径取值，支持 a.b[0].c 形式"""
    cur = data
    for token in _PATH_TOKEN.findall(path):
        if token.startswith("["):
            try:
                idx = int(token[1:-1])
            except ValueError:
                return None
            if not isinstance(cur, list) or not (-len(cur) <= idx < len(cur)):
                return None
            cur = cur[idx]
        else:
            if not isinstance(cur, dict) or token not in cur:
                return None
            cur = cur[token]
    return cur


def _current_seq() -> int:
    try:
        return message_bus._seq_counter
    except Exception:
        return 0


def _scan_inbound(charge_box_id: str, start_seq: int, action: str = "") -> list:
    """扫描指定序号之后、该桩的入站报文"""
    out = []
    try:
        history = list(message_bus._message_history)
    except Exception:
        return out
    for m in history:
        if m.seq <= start_seq:
            continue
        if m.charge_box_id != charge_box_id:
            continue
        if m.direction != "IN":
            continue
        if action and not str(m.action).startswith(action):
            continue
        out.append(m)
    return out


def _match_payload(payload, match: dict) -> bool:
    for key, want in (match or {}).items():
        if resolve_path(payload, key) != want:
            return False
    return True


_A2W_RE = re.compile(r"^<A2W:([0-9]+(?:\.[0-9]+)?)>$")
_SKIP = object()
_MISSING = object()


def _resolve_expected(want, spec: dict, handler, case_id: str):
    """解析 expect 中的动态期望值

    支持 <A2W:100>：把 100A 按录入的 AC 相数/额定电压换算成 W。
    - DC 侧：直接跳过该断言（不换算）
    - AC 侧：单相 U×I，三相 √3×U×I；缺参数时判定失败
    """
    if not isinstance(want, str):
        return want
    m = _A2W_RE.fullmatch(want)
    if not m:
        return want
    inputs = _case_inputs.get((handler.id, case_id), {}) if handler is not None else {}
    side = str(inputs.get("a_limit_side", "")).strip().upper()
    if side != "AC":
        return _SKIP
    try:
        phases = int(float(inputs.get("ac_phases")))
        voltage = float(inputs.get("ac_voltage"))
        amps = float(m.group(1))
    except (TypeError, ValueError):
        return _MISSING
    if phases == 1:
        return amps * voltage
    if phases == 3:
        return math.sqrt(3) * amps * voltage
    return _MISSING


def _suggested_code(spec: dict) -> str:
    code = str((spec or {}).get("suggestedErrorCode") or "").strip()
    return f"；建议错误码：{code}" if code else ""


def _check_expect(spec: dict, resp, handler=None, case_id: str = "") -> tuple[bool, str]:
    """比对期望：expect 键值对 / expectCallError"""
    is_error = isinstance(resp, CallError)
    if "expectCallError" in spec:
        want = bool(spec["expectCallError"])
        ok = is_error == want
        if is_error:
            detail = f"CALLERROR {resp.error_code}: {resp.error_description}"
        else:
            detail = "CALLRESULT"
        detail += _suggested_code(spec)
        return ok, detail if ok else f"期望{'CALLERROR' if want else 'CALLRESULT'}，实际{detail}"

    expect = spec.get("expect") or {}
    if spec.get("expectAny"):
        # 收到应答即通过（CALLRESULT/CALLERROR 均可）
        if is_error:
            return True, f"收到应答（CALLERROR {resp.error_code}）"
        return True, "收到应答"
    if is_error:
        if spec.get("allowCallError"):
            # 允许桩用 CALLERROR 拒绝；不校验具体错误码，只记录实际值并给出建议
            return True, f"CALLERROR {resp.error_code}: {resp.error_description}{_suggested_code(spec)}"
        if not expect:
            return True, f"CALLERROR {resp.error_code}{_suggested_code(spec)}"
        return False, (f"期望 {expect}，实际 CALLERROR {resp.error_code}: "
                       f"{resp.error_description}{_suggested_code(spec)}")

    actual = resp.payload or {}
    if not expect:
        return True, "收到应答"
    notes = []
    for key, want in expect.items():
        got = resolve_path(actual, key)
        resolved = _resolve_expected(want, spec, handler, case_id)
        if resolved is _SKIP:
            notes.append(f"{key} 为 DC 侧，不做 AC 换算")
            continue
        if resolved is _MISSING:
            return False, f"{key} 需要 AC 相数与额定电压，当前未录入"
        if isinstance(resolved, float) and isinstance(got, (int, float)):
            tol = float(spec.get("expectTolerance", 0) or 0)
            if abs(float(got) - resolved) > abs(resolved) * tol:
                return False, f"{key} 期望 {resolved:.2f}±{tol * 100:g}%，实际 {got!r}"
            continue
        if isinstance(want, list):
            # 列表 = 任一匹配（如清空曲线：Accepted 或 Unknown 均合法）
            if got not in want:
                return False, f"{key} 期望 {'/'.join(map(str, want))} 之一，实际 {got!r}"
        elif got != resolved:
            return False, f"{key} 期望 {resolved!r}，实际 {got!r}"
    return True, "应答匹配" + (f"（{'；'.join(notes)}）" if notes else "")


async def _eval_window_assertions(handler, spec: dict, start_seq: int) -> list[dict]:
    """窗口型断言：expectFind / expectAbsent / expectMeter

    以步骤发送时刻为锚点，扫描窗口期内的入站报文
    ok=True 通过 / False 不通过 / None 无法自动判定（需人工）
    """
    find_cfg = spec.get("expectFind")
    absent_cfg = spec.get("expectAbsent")
    meter_cfg = spec.get("expectMeter")
    if not (find_cfg or absent_cfg or meter_cfg):
        return []

    windows = []
    for cfg, default in ((find_cfg, 20), (absent_cfg, 20), (meter_cfg, 60)):
        if cfg:
            windows.append(float(cfg.get("window", default)))
    total = max(windows)

    # 只做“出现即通过”（find）时提前结束：命中就停，不傻等满窗口
    if find_cfg and not (absent_cfg or meter_cfg):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + total
        while True:
            msgs = _scan_inbound(handler.id, start_seq, find_cfg.get("action", ""))
            if any(_match_payload(m.payload, find_cfg.get("match") or {}) for m in msgs):
                break
            if loop.time() >= deadline:
                break
            await asyncio.sleep(1.0)
    else:
        await asyncio.sleep(total)

    results = []
    if find_cfg:
        action = find_cfg.get("action", "")
        msgs = _scan_inbound(handler.id, start_seq, action)
        hits = [m for m in msgs if _match_payload(m.payload, find_cfg.get("match") or {})]
        ok = bool(hits)
        if hits:
            detail = f"命中 {len(hits)} 条（首条 {hits[0].timestamp}）"
        elif msgs:
            # 有同类报文但字段不匹配：直接给出每个字段的期望/实际值
            p = msgs[0].payload if isinstance(msgs[0].payload, dict) else {}
            diffs = []
            for k, want in (find_cfg.get("match") or {}).items():
                got = resolve_path(p, k)
                if got != want:
                    diffs.append(f"{k} 期望 {want!r}，实际 {got!r}")
            detail = (f"收到 {len(msgs)} 条 {action}，字段不符：" + "；".join(diffs[:4]))\
                if diffs else f"收到 {len(msgs)} 条 {action}，但字段不匹配（期望 {find_cfg.get('match')}）"
        else:
            detail = f"{int(find_cfg.get('window', 20))}s 内无 {action} 报文"
        results.append({"type": "find", "ok": ok, "detail": detail})

    if absent_cfg:
        msgs = _scan_inbound(handler.id, start_seq, absent_cfg.get("action", ""))
        hits = [m for m in msgs if _match_payload(m.payload, absent_cfg.get("match") or {})]
        ok = not hits
        results.append({"type": "absent", "ok": ok,
                        "detail": "未出现（符合预期）" if ok else f"不应出现但命中 {len(hits)} 条"})

    if meter_cfg:
        measurand = meter_cfg.get("measurand") or "Power.Active.Import"
        values = []
        for m in _scan_inbound(handler.id, start_seq, "MeterValues"):
            for sample in (m.payload.get("meter_value") or []):
                if not isinstance(sample, dict):
                    continue
                # ocpp 库会对入站 payload 递归转 snake_case：sampledValue -> sampled_value
                for sv in (sample.get("sampledValue") or sample.get("sampled_value") or []):
                    if not isinstance(sv, dict):
                        continue
                    if (sv.get("measurand") or "Energy.Active.Import.Register") != measurand:
                        continue
                    try:
                        values.append(float(sv.get("value")))
                    except (TypeError, ValueError):
                        continue
        if not values:
            results.append({"type": "meter", "ok": False,
                            "detail": f"窗口内无 {measurand} 采样（检查桩是否上报该测点/是否在充电）"})
        else:
            agg = meter_cfg.get("agg", "max")
            v = {"max": max(values), "min": min(values),
                 "last": values[-1], "avg": sum(values) / len(values)}.get(agg, max(values))
            checks, ok = [], True
            if "le" in meter_cfg:
                checks.append(f"≤{meter_cfg['le']}")
                if v > float(meter_cfg["le"]):
                    ok = False
            if "ge" in meter_cfg:
                checks.append(f"≥{meter_cfg['ge']}")
                if v < float(meter_cfg["ge"]):
                    ok = False
            results.append({"type": "meter", "ok": ok,
                            "detail": f"{measurand} {agg}={v:.1f}（{'/'.join(checks) or '无阈值'}，{len(values)} 个采样）"})
    return results


_pending_inputs: dict[tuple, asyncio.Future] = {}
_pending_specs: dict[tuple, dict] = {}


def pending_input_info(charge_box_id: str) -> dict | None:
    """当前等待用户录入的步骤（批量模式）"""
    for key, info in list(_pending_specs.items()):
        if key[0] != charge_box_id:
            continue
        fut = _pending_inputs.get(key)
        if fut and not fut.done():
            return info
    return None


def submit_input(charge_box_id: str, case_id: str, step_index: int, values: dict) -> dict:
    """提交实桩录入数据：批量模式下唤醒等待中的步骤，手动模式直接返回结果"""
    key = (charge_box_id, case_id, step_index)
    pretty = ", ".join(f"{k}={v}" for k, v in (values or {}).items())
    fut = _pending_inputs.get(key)
    if fut and not fut.done():
        fut.set_result(values or {})
        return {"ok": True, "mode": "batch"}

    # 手动模式：根据用例定义评估录入值
    case_key = (charge_box_id, case_id)
    merged = dict(_case_inputs.get(case_key, {}))
    merged.update(values or {})
    _case_inputs[case_key] = merged
    spec = {}
    case = get_case(case_id)
    if case:
        steps = case.get("steps", [])
        if 0 <= step_index < len(steps):
            spec = steps[step_index]
    judged = _eval_prompt(spec, values or {})
    if judged:
        result = {"action": "Prompt", "ok": judged["ok"], "detail": judged["detail"],
                  "inputs": values or {},
                  "assertions": [{"type": "input", "ok": judged["ok"], "detail": judged["detail"]}]}
    else:
        result = {"action": "Prompt", "ok": None,
                  "detail": f"已录入: {pretty}", "inputs": values or {}, "assertions": []}
    return {"ok": True, "mode": "manual", "result": result}


def _eval_prompt(spec: dict, values: dict) -> dict | None:
    """录入值判定：expectInput = {field, eq/le/ge}

    返回 None 表示该步骤不判定（仅记录）
    """
    exp = (spec or {}).get("expectInput")
    if not exp:
        return None
    field = exp.get("field") or "value"
    raw = (values or {}).get(field)
    checks, ok = [], True
    try:
        num = float(raw)
    except (TypeError, ValueError):
        num = None
    if "eq" in exp:
        want = exp["eq"]
        checks.append(f"={want}")
        if num is not None and isinstance(want, (int, float)):
            if abs(num - float(want)) > 1e-9:
                ok = False
        elif str(raw).strip() != str(want).strip():
            ok = False
    if "le" in exp:
        checks.append(f"≤{exp['le']}")
        if num is None or num > float(exp["le"]):
            ok = False
    if "ge" in exp:
        checks.append(f"≥{exp['ge']}")
        if num is None or num < float(exp["ge"]):
            ok = False
    return {"ok": ok, "detail": f"录入 {field}={raw}（{'/'.join(checks) or '无判定'}）"}


async def _exec_action(handler, case_id: str, spec: dict, step_index: int = 0, wait_input: bool = True) -> dict:
    """执行单个动作：发 CALL 并等待应答，可选评估窗口型断言

    judge 语义：
    - 无任何期望且无窗口断言 → 仅记录（ok=None，不参与判定）
    - judge="record" 强制仅记录
    Prompt 动作：实桩观察录入，不发送报文；批量模式下等待用户提交
    """
    action = spec["action"]

    # Prompt：实桩数据录入 / 操作提示
    if action == "Prompt":
        # 条件录入：showIf.field 的值不满足 equals 时，本步骤不适用，直接跳过
        cond = spec.get("showIf") or {}
        if cond:
            prev = _case_inputs.get((handler.id, case_id), {})
            field = cond.get("field", "")
            actual = str(prev.get(field, "")).strip()
            allowed = cond.get("equals")
            if not isinstance(allowed, list):
                allowed = [allowed]
            allowed = [str(x) for x in allowed]
            if actual not in allowed:
                return {"action": "Prompt", "ok": None, "neutral": True, "skipped": True,
                        "detail": f"不适用（{field}={actual or '未录入'}），跳过"}

        icfg = spec.get("input") or {}
        if "fields" in icfg:
            fields = icfg.get("fields") or []   # 显式空列表 = 纯提示，无需录入
        else:
            fields = [{"name": "value", "label": "实测值"}]
        info = {
            "caseId": case_id,
            "stepIndex": step_index,
            "title": spec.get("title", ""),
            "message": icfg.get("message", "请根据桩上实际显示录入数据"),
            "fields": fields,
        }
        if not wait_input:
            return {"action": "Prompt", "ok": None, "needsInput": info, "detail": "等待录入"}
        key = (handler.id, case_id, step_index)
        fut = asyncio.get_running_loop().create_future()
        _pending_inputs[key] = fut
        _pending_specs[key] = info
        try:
            while True:
                try:
                    values = await asyncio.wait_for(asyncio.shield(fut), timeout=1.0)
                    break
                except asyncio.TimeoutError:
                    # 等录入期间检查连接：桩断线则不再傻等用户
                    if not conn_alive(handler):
                        return {"action": "Prompt", "ok": False, "connLost": True,
                                "error": "桩已离线，录入步骤中止"}
        finally:
            _pending_inputs.pop(key, None)
            _pending_specs.pop(key, None)
        pretty = ", ".join(f"{k}={v}" for k, v in values.items())
        case_key = (handler.id, case_id)
        merged = dict(_case_inputs.get(case_key, {}))
        merged.update(values)
        _case_inputs[case_key] = merged
        judged = _eval_prompt(spec, values)
        if judged:
            res = {"action": "Prompt", "ok": judged["ok"], "detail": judged["detail"],
                   "inputs": values,
                   "assertions": [{"type": "input", "ok": judged["ok"], "detail": judged["detail"]}]}
        else:
            res = {"action": "Prompt", "ok": None, "detail": (f"已录入: {pretty}" if pretty else "已确认"),
                   "inputs": values, "assertions": []}
        if spec.get("neutral"):
            res["neutral"] = True
        return res

    timeout = float(spec.get("timeout", 10))
    if spec.get("allowTimeout"):
        timeout = 30.0   # 允许无应答的步骤统一等 30 秒再判定
    start_seq = _current_seq()
    prev_send_seq = _last_send_seq.get((handler.id, case_id))
    has_window = any(spec.get(k) for k in ("expectFind", "expectAbsent", "expectMeter"))
    has_expect = bool(spec.get("expect")) or "expectCallError" in spec or bool(spec.get("expectAny"))
    record_only = spec.get("judge") == "record" or (not has_expect and not has_window)

    # Wait 伪动作：纯等待（seconds）或等待并评估窗口断言
    if action == "Wait":
        wait_seconds = spec.get("seconds")
        if wait_seconds:
            total_s = float(wait_seconds)
            remaining = total_s
            while remaining > 0:
                await asyncio.sleep(min(1.0, remaining))
                remaining -= 1.0
                if not conn_alive(handler):
                    return {"action": "Wait", "ok": False, "connLost": True,
                            "error": "桩已离线，等待中止"}
            return {"action": "Wait", "ok": None, "neutral": True, "detail": f"等待 {int(total_s)}s 完成",
                    "assertions": [], "elapsedMs": int(total_s * 1000)}
        # 扫描基线：优先从上一次发送动作的时刻算起，
        # 否则桩对上一步的主动上报（如 StatusNotification）会落在本步基线之前被漏掉
        wait_base = start_seq
        if spec.get("expectFind") and not (spec.get("expectAbsent") or spec.get("expectMeter")) and prev_send_seq is not None:
            wait_base = prev_send_seq
        assertions = await _eval_window_assertions(handler, spec, wait_base)
        if record_only or not assertions:
            ok = None
        elif any(a["ok"] is None for a in assertions):
            ok = None
        else:
            ok = all(a["ok"] is not False for a in assertions)
        return {"action": "Wait", "ok": ok, "detail": "等待完成",
                "assertions": assertions, "elapsedMs": 0}

    # <UNIT_NOT_ALLOWED>：根据录入的允许单位，自动选一个不在列表中的单位
    if "<UNIT_NOT_ALLOWED>" in json.dumps(spec.get("payload") or {}, ensure_ascii=False):
        allowed_raw = (_case_inputs.get((handler.id, case_id)) or {}).get("allowed_units", "")
        allowed = {t.upper() for t in re.split(r"[,\s]+", str(allowed_raw)) if t}
        candidates = [u for u in ("A", "W") if u not in allowed]
        if not candidates:
            return {"action": action, "ok": None, "neutral": True,
                    "detail": "允许单位已包含 A 和 W，无非法单位可下发（用例不适用）"}
        spec = dict(spec)
        spec["payload"] = json.loads(json.dumps(spec["payload"], ensure_ascii=False)
                                     .replace("<UNIT_NOT_ALLOWED>", candidates[0]))

    payload, err = await resolve_payload(spec.get("payload", {}), handler.id)
    if err:
        return {"action": action, "ok": False, "error": err}
    # 发送前确认连接还在，避免对着死连接空转刷错
    if not conn_alive(handler):
        return {"action": action, "ok": False, "payload": payload, "connLost": True,
                "error": "桩已离线，报文未发送（连接已断开）"}

    msg = Call(unique_id=case_id, action=action, payload=payload)
    started = datetime.now(timezone.utc)
    _last_send_seq[(handler.id, case_id)] = start_seq
    try:
        async with handler._call_lock:
            await handler._send(msg.to_json())
            resp = await handler._get_specific_response(case_id, timeout)
    except asyncio.TimeoutError:
        if spec.get("allowTimeout"):
            # 允许无应答（如超限/非法报文桩直接丢弃的场景）
            return {"action": action, "ok": True, "detail": "无应答（符合预期）",
                    "payload": payload,
                    "assertions": [{"type": "timeout", "ok": True, "detail": "无应答，已在允许范围"}],
                    "elapsedMs": int((datetime.now(timezone.utc) - started).total_seconds() * 1000)}
        return {"action": action, "ok": False, "error": f"等待应答超时（{timeout}s）",
                "payload": payload}
    except Exception as e:
        from websockets.exceptions import ConnectionClosed
        if isinstance(e, ConnectionClosed):
            # 断链单独处理：一条可读错误，不打包栈
            logger.warning(f"[{handler.id}] 用例 {case_id} 步骤失败：{conn_error_text(e)}")
            return {"action": action, "ok": False, "payload": payload, "connLost": True,
                    "error": conn_error_text(e)}
        logger.exception(f"[{handler.id}] 测试动作执行异常")
        return {"action": action, "ok": False, "error": f"发送失败: {e}", "payload": payload}

    elapsed = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
    expect_ok, detail = _check_expect(spec, resp, handler, case_id)
    if isinstance(resp, CallError):
        actual = {"callError": resp.error_code, "description": resp.error_description}
    else:
        actual = resp.payload if isinstance(resp, CallResult) else {}

    # 应答本身就不符预期时不再等窗口（如 RemoteStart 回 Rejected），直接判失败
    if expect_ok:
        assertions = await _eval_window_assertions(handler, spec, start_seq)
    else:
        assertions = []
    if record_only:
        ok = None
    elif not expect_ok:
        ok = False
    elif any(a["ok"] is None for a in assertions):
        ok = None   # 存在无法自动判定的断言（如无采样），整体转待定
    else:
        ok = all(a["ok"] is not False for a in assertions)
    return {
        "action": action,
        "ok": ok,
        "detail": detail,
        "payload": payload,
        "actual": actual,
        "expect": spec.get("expect"),
        "expectCallError": spec.get("expectCallError"),
        "suggestedErrorCode": spec.get("suggestedErrorCode"),
        "assertions": assertions,
        "elapsedMs": elapsed,
    }


async def _run_steps(handler, case_id: str, steps: list[dict]) -> list[dict]:
    results = []
    for i, spec in enumerate(steps):
        r = await _exec_action(handler, case_id, spec, step_index=i, wait_input=True)
        r["index"] = i
        r["title"] = spec.get("title", "")
        results.append(r)
        # 前置/清理仅在明确失败时中止（ok=None 为仅记录，不阻塞）
        if spec.get("stopOnFail", True) and r["ok"] is False:
            break
        if not r.get("connLost"):
            await asyncio.sleep(max(STEP_GAP_SECONDS, float(spec.get("delay", 0) or 0)))
    return results


async def run_setup(handler, case_id: str) -> dict:
    case = get_case(case_id)
    if not case:
        return {"ok": False, "error": f"用例不存在: {case_id}"}
    results = await _run_steps(handler, case_id, case.get("setup", []))
    ok = all(r["ok"] is not False for r in results)
    return {"ok": ok, "results": results}


async def run_step(handler, case_id: str, index: int) -> dict:
    case = get_case(case_id)
    if not case:
        return {"ok": False, "error": f"用例不存在: {case_id}"}
    steps = case.get("steps", [])
    if not (0 <= index < len(steps)):
        return {"ok": False, "error": f"步骤序号越界: {index}"}
    return await _exec_action(handler, case_id, steps[index], step_index=index, wait_input=False)


# ---- 异步步骤任务（避免浏览器长请求超时，如 60s 功率窗口）----
_step_jobs: dict[tuple, dict] = {}


def start_step_job(handler, case_id: str, index: int) -> dict:
    """后台执行单个步骤，前端轮询 get_step_job 取结果"""
    case = get_case(case_id)
    if not case:
        return {"ok": False, "error": f"用例不存在: {case_id}"}
    steps = case.get("steps", [])
    if not (0 <= index < len(steps)):
        return {"ok": False, "error": f"步骤序号越界: {index}"}

    # 简单清理：控制任务表规模
    if len(_step_jobs) > 300:
        for k in list(_step_jobs.keys())[:100]:
            _step_jobs.pop(k, None)

    job_id = str(uuid4())
    key = (handler.id, job_id)
    st = {"running": True, "result": None, "error": None}
    _step_jobs[key] = st
    spec = steps[index]

    async def _run():
        try:
            r = await _exec_action(handler, case_id, spec, step_index=index, wait_input=False)
            r["index"] = index
            r["title"] = spec.get("title", "")
            st["result"] = r
        except Exception as e:
            logger.exception(f"[{handler.id}] 异步步骤执行异常")
            st["error"] = str(e)
        finally:
            st["running"] = False

    asyncio.create_task(_run())
    return {"ok": True, "jobId": job_id}


def get_step_job(charge_box_id: str, job_id: str) -> dict:
    st = _step_jobs.get((charge_box_id, job_id))
    if not st:
        return {"error": "任务不存在或已过期"}
    return {"running": st["running"], "result": st["result"], "error": st["error"]}


def get_case_result(charge_box_id: str, case_id: str) -> dict | None:
    """取已执行用例的结果（常驻内存，直到清除；不随新批跑重置）"""
    return (_case_results.get(charge_box_id) or {}).get(case_id)


async def run_cleanup(handler, case_id: str) -> dict:
    case = get_case(case_id)
    if not case:
        return {"ok": False, "error": f"用例不存在: {case_id}"}
    results = await _run_steps(handler, case_id, case.get("cleanup", []))
    ok = all(r["ok"] is not False for r in results)
    return {"ok": ok, "results": results}


# ==================== 批量执行 ====================

_batch_states: dict[str, dict] = {}
_batch_tasks: dict[str, asyncio.Task] = {}
# 用例结果常驻存储：{charge_box_id: {case_id: result}}（与批跑任务解耦，只有清除才删）
_case_results: dict[str, dict[str, dict]] = {}


def _store_case_result(charge_box_id: str, case_id: str, result: dict) -> None:
    _case_results.setdefault(charge_box_id, {})[case_id] = result


def get_batch_state(charge_box_id: str) -> dict:
    return _batch_states.get(charge_box_id) or {}


def batch_status(charge_box_id: str) -> dict:
    """给前端的批量状态摘要（不含报文正文）"""
    st = _batch_states.get(charge_box_id)
    summary = {
        cid: {
            "status": r["status"],
            "failed": len(r.get("failedSteps", [])),
            "title": r.get("title", ""),
        }
        for cid, r in (_case_results.get(charge_box_id) or {}).items()
    }
    if not st:
        return {"running": False, "total": 0, "done": 0, "current": "",
                "aborted": False, "abortReason": None, "results": summary}
    return {
        "running": st["running"],
        "paused": st.get("paused", False),
        "aborted": st.get("aborted", False),
        "abortReason": st.get("abortReason"),
        "total": st["total"],
        "done": st["done"],
        "current": st.get("current", ""),
        "startedAt": st.get("startedAt"),
        "finishedAt": st.get("finishedAt"),
        "awaitInput": pending_input_info(charge_box_id),
        "awaitConfirm": st.get("awaitConfirm"),
        "live": st.get("live"),
        "results": summary,
    }


async def start_batch(handler, case_ids: list[str]) -> dict:
    st = _batch_states.get(handler.id)
    if st and st.get("running"):
        return {"ok": False, "error": "已有批量测试在运行"}
    valid = [c for c in case_ids if get_case(c)]
    if not valid:
        return {"ok": False, "error": "没有可执行的用例"}
    conflict = test_lock.acquire(handler.id, "v1")
    if conflict:
        return {"ok": False, "error": f"该桩正在被 {conflict} 测试占用，请先停止"}
    state = {"running": True, "paused": False, "aborted": False, "total": len(valid), "done": 0,
             "current": "", "startedAt": _now_iso(), "finishedAt": None}
    _batch_states[handler.id] = state
    _batch_tasks[handler.id] = asyncio.create_task(_run_batch(handler, valid, state))
    logger.info(f"[{handler.id}] 批量测试启动：{len(valid)} 条")
    return {"ok": True, "total": len(valid)}


def pause_batch(charge_box_id: str) -> dict:
    """强制终止当前批量测试：取消后台任务，当前未完成的用例结果丢弃"""
    st = _batch_states.get(charge_box_id)
    if not st or not st.get("running"):
        return {"ok": False, "error": "当前没有运行的批量测试"}
    st["paused"] = True
    st["aborted"] = True
    st["abortReason"] = "用户手动终止"
    task = _batch_tasks.get(charge_box_id)
    if task and not task.done():
        task.cancel()
    return {"ok": True, "message": "已终止当前测试"}


def clear_batch(charge_box_id: str) -> dict:
    st = _batch_states.get(charge_box_id)
    if st and st.get("running"):
        return {"ok": False, "error": "运行中不能清除结果"}
    _batch_states.pop(charge_box_id, None)
    _case_results.pop(charge_box_id, None)
    return {"ok": True}


def mark_offline(charge_box_id: str, reason: str = "桩已离线（连接断开），测试中止") -> None:
    """桩断开时通知正在运行的批跑，尽快停止（不等下一个发送失败）"""
    st = _batch_states.get(charge_box_id)
    if st and st.get("running"):
        st["aborted"] = True
        st["abortReason"] = reason
        # 正在等确认？直接按“跳过”结束等待，避免挂死
        fut = st.get("confirmFuture")
        if fut and not fut.done():
            fut.set_result(False)


def batch_confirm(charge_box_id: str, case_id: str, ok: bool) -> dict:
    """批跑运行到需确认用例时，用户确认/跳过"""
    st = _batch_states.get(charge_box_id)
    if not st or not st.get("running"):
        return {"ok": False, "error": "当前没有运行的批量测试"}
    info = st.get("awaitConfirm")
    fut = st.get("confirmFuture")
    if not info or not fut or fut.done() or info.get("caseId") != case_id:
        return {"ok": False, "error": "没有等待确认的用例"}
    fut.set_result(bool(ok))
    return {"ok": True, "continue": bool(ok)}


async def _run_batch(handler, case_ids: list[str], state: dict):
    try:
        for cid in case_ids:
            if state.get("paused"):
                break
            # 连接已断：中止批跑，不再对死连接空转
            if not conn_alive(handler):
                state["aborted"] = True
                state["abortReason"] = "桩已离线（连接断开），测试中止"
                logger.warning(f"[{handler.id}] 批量测试中止：桩已离线")
                break
            case = get_case(cid)
            if not case:
                continue

            # 需要实桩前置条件的用例：运行到这里暂停，等前端确认
            if case.get("confirmPrecondition"):
                state["awaitConfirm"] = {
                    "caseId": cid,
                    "title": case.get("title", ""),
                    "precondition": case.get("precondition", ""),
                }
                state["current"] = cid
                fut = asyncio.get_running_loop().create_future()
                state["confirmFuture"] = fut
                try:
                    confirmed = await fut
                finally:
                    state["awaitConfirm"] = None
                    state["confirmFuture"] = None
                if not confirmed:
                    _store_case_result(handler.id, cid, {
                        "caseId": cid, "title": case.get("title", ""),
                        "module": case.get("module", ""), "group": case.get("group", ""),
                        "priority": case.get("priority", ""), "status": "skipped",
                        "startedAt": _now_iso(), "finishedAt": _now_iso(),
                        "setup": [], "steps": [], "cleanup": [],
                        "failedSteps": [], "messages": [],
                    })
                    state["done"] += 1
                    logger.info(f"[{handler.id}] 用例 {cid}: 已跳过（前置条件未确认）")
                    continue

            if state.get("aborted"):
                break
            state["current"] = cid
            try:
                result = await _run_case(handler, case, state)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.exception(f"[{handler.id}] 用例 {cid} 执行异常")
                result = {"caseId": cid, "title": case.get("title", ""),
                          "status": "error", "failedSteps": [{"title": "执行异常", "detail": str(e)}],
                          "setup": [], "steps": [], "cleanup": [], "messages": []}
            _store_case_result(handler.id, cid, result)
            state["done"] += 1
            logger.info(f"[{handler.id}] 用例 {cid}: {result['status']}")
            # 用例执行中连接断开：中止后续用例
            if not conn_alive(handler):
                state["aborted"] = True
                state["abortReason"] = "桩已离线（连接断开），测试中止"
                logger.warning(f"[{handler.id}] 批量测试中止：桩已离线")
                break
    except asyncio.CancelledError:
        # 暂停 = 强制终止，当前未完成用例的结果不保留
        state["aborted"] = True
        logger.info(f"[{handler.id}] 批量测试已终止（完成 {state['done']}/{state['total']}）")
    finally:
        state["running"] = False
        state["finishedAt"] = _now_iso()
        _batch_tasks.pop(handler.id, None)
        test_lock.release(handler.id, "v1")


async def _run_case(handler, case: dict, state: dict | None = None) -> dict:
    """执行单条用例：setup → steps → cleanup，并归集 uid 对应的报文

    state 传入时维护 live 快照，供前端面板实时显示前置/步骤进度
    """
    cid = case["id"]
    _case_inputs.pop((handler.id, cid), None)   # 每次执行重新采集录入值，避免上一轮残留影响 showIf
    started = _now_iso()
    start_seq = _current_seq()

    def _brief(r: dict) -> dict:
        return {"index": r.get("index"), "action": r.get("action"), "title": r.get("title"),
                "ok": r.get("ok"), "detail": r.get("detail"), "error": r.get("error"),
                "assertions": r.get("assertions") or [], "elapsedMs": r.get("elapsedMs")}

    live = {"caseId": cid, "setup": [], "steps": [], "currentSetup": None, "currentStep": None}
    if state is not None:
        state["live"] = live

    setup_results: list[dict] = []
    blocked = False
    for i, spec in enumerate(case.get("setup", [])):
        live["currentSetup"] = i
        r = await _exec_action(handler, cid, spec, step_index=i, wait_input=True)
        r["index"] = i
        r["title"] = spec.get("title", "")
        setup_results.append(r)
        live["setup"].append(_brief(r))
        if r.get("connLost"):
            blocked = True
            break
        if r["ok"] is False and spec.get("stopOnFail", True):
            blocked = True
            break
        await asyncio.sleep(max(STEP_GAP_SECONDS, float(spec.get("delay", 0) or 0)))
    live["currentSetup"] = None

    step_results: list[dict] = []
    if not blocked:
        for i, spec in enumerate(case.get("steps", [])):
            live["currentStep"] = i
            r = await _exec_action(handler, cid, spec, step_index=i, wait_input=True)
            r["index"] = i
            r["title"] = spec.get("title", "")
            step_results.append(r)
            live["steps"].append(_brief(r))
            if r.get("connLost"):
                break
            await asyncio.sleep(max(STEP_GAP_SECONDS, float(spec.get("delay", 0) or 0)))
    live["currentStep"] = None

    cleanup_results = await _run_steps(handler, cid, case.get("cleanup", []))
    end_seq = _current_seq()

    messages = []
    try:
        for m in list(message_bus._message_history):
            if not (start_seq < m.seq <= end_seq):
                continue
            # 测试相关的报文：本次用例的 CALL/应答，以及桩主动上报的 CALL（如 StatusNotification）
            if m.uid != cid and not (m.direction == "IN" and str(m.action).endswith("(CALL)")):
                continue
            messages.append({
                "timestamp": m.timestamp, "direction": m.direction,
                "action": m.action, "payload": m.payload,
            })
    except Exception:
        pass

    if blocked:
        status = "blocked"
    else:
        # 纯等待步骤（neutral）不参与结论判定
        vals = [r.get("ok") for r in step_results if not r.get("neutral")]
        if any(v is False for v in vals):
            status = "fail"
        elif vals and all(v is not None for v in vals) and any(v is True for v in vals):
            status = "pass"
        else:
            status = "manual"

    failed = [
        {"index": r.get("index"), "title": r.get("title") or r.get("action"),
         "action": r.get("action"),
         "detail": r.get("error") or r.get("detail") or "",
         "assertions": r.get("assertions") or []}
        for r in step_results if r.get("ok") is False
    ]
    if blocked:
        for r in setup_results:
            if r.get("ok") is False:
                failed.append({"index": f"前置{r.get('index')}", "title": r.get("title") or r.get("action"),
                               "action": r.get("action"),
                               "detail": r.get("error") or r.get("detail") or "",
                               "assertions": r.get("assertions") or []})

    return {
        "caseId": cid,
        "title": case.get("title", ""),
        "module": case.get("module", ""),
        "group": case.get("group", ""),
        "priority": case.get("priority", ""),
        "status": status,
        "startedAt": started,
        "finishedAt": _now_iso(),
        "setup": setup_results,
        "steps": step_results,
        "cleanup": cleanup_results,
        "failedSteps": failed,
        "messages": messages,
    }


# ==================== 结果导出 ====================

_STATUS_TEXT = {"pass": "通过", "fail": "不通过", "manual": "需人工确认", "blocked": "前置失败",
                "error": "执行异常", "skipped": "已跳过"}


def build_export(charge_box_id: str) -> tuple[bytes, str] | None:
    """生成导出 Excel：每个用例一个 sheet，包含步骤/未通过步骤/报文"""
    results = _case_results.get(charge_box_id) or {}
    if not results:
        return None

    import io
    from datetime import datetime as _dt

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    head_font = Font(bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="1A73E8")
    section_font = Font(bold=True, size=12)
    wrap = Alignment(wrap_text=True, vertical="top")

    def _write_rows(ws, start_row, headers, rows):
        for col, h in enumerate(headers, 1):
            c = ws.cell(row=start_row, column=col, value=h)
            c.font = head_font
            c.fill = head_fill
        r = start_row + 1
        for row in rows:
            for col, val in enumerate(row, 1):
                cell = ws.cell(row=r, column=col, value=val)
                cell.alignment = wrap
            r += 1
        return r

    wb = Workbook()
    wb.remove(wb.active)

    for cid, res in results.items():
        ws = wb.create_sheet(title=cid[:31])
        ws.column_dimensions["A"].width = 8
        ws.column_dimensions["B"].width = 34
        ws.column_dimensions["C"] .width = 20
        ws.column_dimensions["D"].width = 60
        ws.column_dimensions["E"].width = 44
        ws.column_dimensions["F"].width = 10
        ws.column_dimensions["G"].width = 46

        ws.cell(row=1, column=1, value=f"{cid}  {res.get('title', '')}").font = Font(bold=True, size=14)
        ws.cell(row=2, column=1, value=f"优先级: {res.get('priority', '')}    结论: {_STATUS_TEXT.get(res.get('status'), res.get('status'))}    时间: {res.get('startedAt', '')} ~ {res.get('finishedAt', '')}")

        # 1. 测试步骤
        row = 4
        ws.cell(row=row, column=1, value="1、测试步骤").font = section_font
        row += 1
        step_rows = []
        for r in res.get("setup", []):
            step_rows.append([f"前置{int(r.get('index', 0)) + 1}", r.get("title") or r.get("action"),
                              r.get("action"), json.dumps(r.get("payload"), ensure_ascii=False) if r.get("payload") else "",
                              r.get("error") or r.get("detail", ""),
                              "✓" if r.get("ok") is True else "✗" if r.get("ok") is False else "•",
                              "；".join(a.get("detail", "") for a in r.get("assertions", []))])
        for r in res.get("steps", []):
            step_rows.append([str(int(r.get("index", 0)) + 1), r.get("title") or r.get("action"),
                              r.get("action"), json.dumps(r.get("payload"), ensure_ascii=False) if r.get("payload") else "",
                              (r.get("error") or r.get("detail", "")) + (f"（{r['elapsedMs']}ms）" if r.get("elapsedMs") is not None else ""),
                              "✓" if r.get("ok") is True else "✗" if r.get("ok") is False else "•",
                              "；".join(a.get("detail", "") for a in r.get("assertions", []))])
        for r in res.get("cleanup", []):
            step_rows.append(["清理", r.get("title") or r.get("action"), r.get("action"),
                              json.dumps(r.get("payload"), ensure_ascii=False) if r.get("payload") else "",
                              r.get("error") or r.get("detail", ""),
                              "✓" if r.get("ok") is True else "✗" if r.get("ok") is False else "•", ""])
        row = _write_rows(ws, row, ["序号", "步骤", "动作", "下发报文", "应答/结果", "判定", "断言明细"], step_rows)

        # 2. 测试结果（未通过步骤）
        row += 1
        ws.cell(row=row, column=1, value="2、测试结果（未通过步骤）").font = section_font
        row += 1
        if res.get("failedSteps"):
            def _fmt_idx(f):
                i = f.get("index")
                return str(i + 1) if isinstance(i, int) else str(i)

            fail_rows = [[_fmt_idx(f), f.get("title") or f.get("action", ""), f.get("detail", "")]
                         for f in res["failedSteps"]]
            row = _write_rows(ws, row, ["序号", "步骤", "失败原因"], fail_rows)
        else:
            ws.cell(row=row, column=1, value="全部通过" if res.get("status") == "pass" else f"无失败步骤（结论: {_STATUS_TEXT.get(res.get('status'), res.get('status'))}）")
            row += 1

        # 3. 测试报文
        row += 1
        ws.cell(row=row, column=1, value="3、测试报文").font = section_font
        row += 1
        msg_rows = []
        for m in res.get("messages", []):
            payload = json.dumps(m.get("payload"), ensure_ascii=False) if isinstance(m.get("payload"), (dict, list)) else str(m.get("payload") or "")
            if len(payload) > 5000:
                payload = payload[:5000] + "…(截断)"
            msg_rows.append([m.get("timestamp", ""), "收到" if m.get("direction") == "IN" else "发送",
                             m.get("action", ""), payload])
        if msg_rows:
            row = _write_rows(ws, row, ["时间", "方向", "动作", "报文"], msg_rows)
        else:
            ws.cell(row=row, column=1, value="无报文记录")

    buf = io.BytesIO()
    wb.save(buf)
    fname = f"OCPP测试结果_{charge_box_id}_{_dt.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    return buf.getvalue(), fname

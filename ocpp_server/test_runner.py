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
from uuid import uuid4

from ocpp.messages import Call, CallError, CallResult

from . import message_bus

logger = logging.getLogger(__name__)

PATH_TOKEN = re.compile(r"[^.\[\]]+|\[\d+\]")
_PATH_TOKEN = PATH_TOKEN

CASE_DIR = Path(__file__).parent / "testcases"

_modules_cache: list[dict] | None = None
_cases_cache: dict[str, dict] = {}

_TIME_TOKEN = re.compile(r"<NOW(?:(?P<sign>[+-])(?P<num>\d+)(?P<unit>[mhd]))?>")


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
        got = resolve_path(actual, key)
        if isinstance(want, list):
            # 列表 = 任一匹配（如清空曲线：Accepted 或 Unknown 均合法）
            if got not in want:
                return False, f"{key} 期望 {'/'.join(map(str, want))} 之一，实际 {got!r}"
        elif got != want:
            return False, f"{key} 期望 {want!r}，实际 {got!r}"
    return True, "应答匹配"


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
    await asyncio.sleep(max(windows))

    results = []
    if find_cfg:
        msgs = _scan_inbound(handler.id, start_seq, find_cfg.get("action", ""))
        hits = [m for m in msgs if _match_payload(m.payload, find_cfg.get("match") or {})]
        ok = bool(hits)
        detail = f"命中 {len(hits)} 条" + (f"（首条 {hits[0].timestamp}）" if hits else
                                            f"，{int(find_cfg.get('window', 20))}s 内未出现匹配报文")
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
            results.append({"type": "meter", "ok": None,
                            "detail": f"窗口内无 {measurand} 采样，需人工确认"})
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
    return {
        "ok": True,
        "mode": "manual",
        "result": {"action": "Prompt", "ok": None,
                   "detail": f"已录入: {pretty}", "inputs": values or {}, "assertions": []},
    }


async def _exec_action(handler, case_id: str, spec: dict, step_index: int = 0, wait_input: bool = True) -> dict:
    """执行单个动作：发 CALL 并等待应答，可选评估窗口型断言

    judge 语义：
    - 无任何期望且无窗口断言 → 仅记录（ok=None，不参与判定）
    - judge="record" 强制仅记录
    Prompt 动作：实桩观察录入，不发送报文；批量模式下等待用户提交
    """
    action = spec["action"]

    # Prompt：实桩数据录入
    if action == "Prompt":
        icfg = spec.get("input") or {}
        fields = icfg.get("fields") or [{"name": "value", "label": "实测值"}]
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
            values = await fut
        finally:
            _pending_inputs.pop(key, None)
            _pending_specs.pop(key, None)
        pretty = ", ".join(f"{k}={v}" for k, v in values.items())
        return {"action": "Prompt", "ok": None, "detail": f"已录入: {pretty}",
                "inputs": values, "assertions": []}

    timeout = float(spec.get("timeout", 10))
    start_seq = _current_seq()
    has_window = any(spec.get(k) for k in ("expectFind", "expectAbsent", "expectMeter"))
    has_expect = bool(spec.get("expect")) or "expectCallError" in spec
    record_only = spec.get("judge") == "record" or (not has_expect and not has_window)

    # Wait 伪动作：只等待并评估窗口断言
    if action == "Wait":
        assertions = await _eval_window_assertions(handler, spec, start_seq)
        if record_only or not assertions:
            ok = None
        elif any(a["ok"] is None for a in assertions):
            ok = None
        else:
            ok = all(a["ok"] is not False for a in assertions)
        return {"action": "Wait", "ok": ok, "detail": "等待完成",
                "assertions": assertions, "elapsedMs": 0}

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
    expect_ok, detail = _check_expect(spec, resp)
    if isinstance(resp, CallError):
        actual = {"callError": resp.error_code, "description": resp.error_description}
    else:
        actual = resp.payload if isinstance(resp, CallResult) else {}

    assertions = await _eval_window_assertions(handler, spec, start_seq)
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


def get_batch_state(charge_box_id: str) -> dict:
    return _batch_states.get(charge_box_id) or {}


def batch_status(charge_box_id: str) -> dict:
    """给前端的批量状态摘要（不含报文正文）"""
    st = _batch_states.get(charge_box_id)
    if not st:
        return {"running": False, "total": 0, "done": 0, "current": "", "results": {}}
    summary = {
        cid: {
            "status": r["status"],
            "failed": len(r.get("failedSteps", [])),
            "title": r.get("title", ""),
        }
        for cid, r in st["results"].items()
    }
    return {
        "running": st["running"],
        "paused": st.get("paused", False),
        "aborted": st.get("aborted", False),
        "total": st["total"],
        "done": st["done"],
        "current": st.get("current", ""),
        "startedAt": st.get("startedAt"),
        "finishedAt": st.get("finishedAt"),
        "awaitInput": pending_input_info(charge_box_id),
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
    state = {"running": True, "paused": False, "aborted": False, "total": len(valid), "done": 0,
             "current": "", "results": {}, "startedAt": _now_iso(), "finishedAt": None}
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
    task = _batch_tasks.get(charge_box_id)
    if task and not task.done():
        task.cancel()
    return {"ok": True, "message": "已终止当前测试"}


def clear_batch(charge_box_id: str) -> dict:
    st = _batch_states.get(charge_box_id)
    if st and st.get("running"):
        return {"ok": False, "error": "运行中不能清除结果"}
    _batch_states.pop(charge_box_id, None)
    return {"ok": True}


async def _run_batch(handler, case_ids: list[str], state: dict):
    try:
        for cid in case_ids:
            if state.get("paused"):
                break
            case = get_case(cid)
            if not case:
                continue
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
            state["results"][cid] = result
            state["done"] += 1
            logger.info(f"[{handler.id}] 用例 {cid}: {result['status']}")
    except asyncio.CancelledError:
        # 暂停 = 强制终止，当前未完成用例的结果不保留
        state["aborted"] = True
        logger.info(f"[{handler.id}] 批量测试已终止（完成 {state['done']}/{state['total']}）")
    finally:
        state["running"] = False
        state["finishedAt"] = _now_iso()
        _batch_tasks.pop(handler.id, None)


async def _run_case(handler, case: dict, state: dict | None = None) -> dict:
    """执行单条用例：setup → steps → cleanup，并归集 uid 对应的报文

    state 传入时维护 live 快照，供前端面板实时显示前置/步骤进度
    """
    cid = case["id"]
    started = _now_iso()
    start_seq = _current_seq()

    def _brief(r: dict) -> dict:
        return {"index": r.get("index"), "action": r.get("action"), "title": r.get("title"),
                "ok": r.get("ok"), "detail": r.get("detail"), "error": r.get("error"),
                "assertions": r.get("assertions") or [], "elapsedMs": r.get("elapsedMs")}

    live = {"caseId": cid, "setup": [], "steps": []}
    if state is not None:
        state["live"] = live

    setup_results: list[dict] = []
    blocked = False
    for i, spec in enumerate(case.get("setup", [])):
        r = await _exec_action(handler, cid, spec, step_index=i, wait_input=True)
        r["index"] = i
        r["title"] = spec.get("title", "")
        setup_results.append(r)
        live["setup"].append(_brief(r))
        if r["ok"] is False and spec.get("stopOnFail", True):
            blocked = True
            break

    step_results: list[dict] = []
    if not blocked:
        for i, spec in enumerate(case.get("steps", [])):
            r = await _exec_action(handler, cid, spec, step_index=i, wait_input=True)
            r["index"] = i
            r["title"] = spec.get("title", "")
            step_results.append(r)
            live["steps"].append(_brief(r))

    cleanup_results = await _run_steps(handler, cid, case.get("cleanup", []))
    end_seq = _current_seq()

    messages = []
    try:
        for m in list(message_bus._message_history):
            if m.uid != cid or not (start_seq < m.seq <= end_seq):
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
        vals = [r.get("ok") for r in step_results]
        if any(v is False for v in vals):
            status = "fail"
        elif step_results and all(v is not None for v in vals) and any(v is True for v in vals):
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

_STATUS_TEXT = {"pass": "通过", "fail": "不通过", "manual": "需人工确认", "blocked": "前置失败", "error": "执行异常"}


def build_export(charge_box_id: str) -> tuple[bytes, str] | None:
    """生成导出 Excel：每个用例一个 sheet，包含步骤/未通过步骤/报文"""
    st = _batch_states.get(charge_box_id)
    if not st or not st.get("results"):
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

    for cid, res in st["results"].items():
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

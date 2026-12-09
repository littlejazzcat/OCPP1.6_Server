"""测试模式 API —— 用例导入、前置检查、测试会话、记录与导出"""

import csv
import io
import json
from datetime import datetime
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import select

from .app import app
from config import settings
from models.database import async_session
from models.schema import TestCase, TestRun, TestRunMessage, Transaction
from services import cp_service, step_schema, test_service, test_verdict
from services.xlsx_writer import build_xlsx
from ocpp_server import test_session, test_lock
from ocpp_server.server import get_connection

STATUS_CN = {"running": "进行中", "passed": "通过", "failed": "未通过",
             "unfinished": "未完成", "interrupted": "中断",
             "skipped": "跳过", "abnormal": "异常"}
TYPE_CN = {2: "请求", 3: "回复", 4: "错误", 0: "其他"}
TYPE_TAG = {2: "CALL", 3: "CALLRESULT", 4: "CALLERROR"}


async def _json_body(request: Request) -> dict:
    """读 JSON 请求体：非法 JSON 由全局处理器转 400；非对象在这里挡掉"""
    data = await request.json()
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    return data


# ==================== 用例 ====================

def _case_dict(c: TestCase) -> dict:
    return {
        "case_id": c.case_id, "module": c.module, "priority": c.priority, "core": bool(c.core),
        "name": c.name, "precondition": c.precondition, "steps": c.steps,
        "prepare_message": c.prepare_message, "message": c.message,
        "expect": c.expect, "wait_seconds": c.wait_seconds,
        "expected": c.expected, "criteria": c.criteria,
    }


@app.get("/api/test/cases")
async def api_test_cases(module: str = "", q: str = ""):
    async with async_session() as db:
        cases = await test_service.list_cases(db, module, q)
        modules = await test_service.case_modules(db)
    return {"modules": modules, "cases": [_case_dict(c) for c in cases]}


@app.post("/api/test/cases/import")
async def api_test_import(request: Request, filename: str = "cases.xlsx"):
    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail="文件为空")
    from services.import_store import MAX_IMPORT_BYTES
    if len(data) > MAX_IMPORT_BYTES:
        raise HTTPException(status_code=400,
                            detail=f"文件超过 {MAX_IMPORT_BYTES // 1024 // 1024} MB 上限")
    try:
        cases = test_service.parse_case_file(filename, data)
        templates = test_service.parse_template_file(filename, data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"解析失败：{e}")
    if not cases:
        raise HTTPException(status_code=400, detail="未解析到任何用例")
    problems = test_service.step_defs_problems(cases)
    if problems:
        shown = "\n".join(problems[:20])
        more = "" if len(problems) <= 20 else f"\n…另有 {len(problems) - 20} 条问题"
        raise HTTPException(
            status_code=400,
            detail="步骤定义校验未通过，整份文件未导入，请修正后重试：\n" + shown + more)
    warnings = test_service.prepare_warnings(cases)
    async with async_session() as db:
        result = await test_service.import_cases(db, cases)
        tpl = await test_service.import_templates(db, templates) if templates else {"added": 0, "updated": 0}
        try:
            saved = await test_service.save_import(db, filename, data, len(cases), len(templates))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    result["templates_added"] = tpl["added"]
    result["templates_updated"] = tpl["updated"]
    result["import_id"] = saved.id
    result["warnings"] = warnings[:8]
    return result


@app.get("/api/test/imports")
async def api_test_imports():
    async with async_session() as db:
        rows = await test_service.list_imports(db)
    return {"imports": [{"id": r.id, "filename": r.filename, "size": r.size,
                         "case_count": r.case_count, "template_count": r.template_count,
                         "imported_at": r.imported_at.isoformat() if r.imported_at else None}
                        for r in rows]}


@app.get("/api/test/imports/{import_id}/download")
async def api_test_import_download(import_id: int):
    async with async_session() as db:
        record = await test_service.get_import(db, import_id)
        data = await test_service.read_import_bytes(db, import_id) if record else None
    if record is None or data is None:
        raise HTTPException(status_code=404, detail="导入文件不存在")
    return Response(content=data, media_type="application/octet-stream",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(record.filename)}"})


@app.get("/api/test/cases/{case_id}/plan")
async def api_test_case_plan(case_id: str):
    """编译后的执行计划（A/B/C、间隔、超时策略的唯一来源）"""
    async with async_session() as db:
        case = await test_service.get_case(db, case_id)
    if case is None:
        raise HTTPException(status_code=404, detail="用例不存在")
    try:
        return step_schema.compile_case(case, settings.test_hard_cap_seconds)
    except step_schema.StepDefError as e:
        raise HTTPException(status_code=400, detail=f"步骤定义不合法：{e}")


@app.get("/api/test/templates")
async def api_test_templates():
    async with async_session() as db:
        rows = await test_service.list_templates(db)
    return {"templates": [{"name": t.name, "message": t.message} for t in rows]}


# ==================== 前置条件 ====================

@app.get("/api/test/cases/{case_id}/preconditions")
async def api_test_preconditions(case_id: str, charge_box_id: str = ""):
    async with async_session() as db:
        case = await test_service.get_case(db, case_id)
        if case is None:
            raise HTTPException(status_code=404, detail="用例不存在")
        cp = await cp_service.get_by_charge_box_id(db, charge_box_id) if charge_box_id else None
        connectors = await cp_service.get_connectors(db, cp.id) if cp else []
        active_tx = []
        if cp:
            active_tx = list((await db.execute(
                select(Transaction).where(Transaction.charge_point_id == cp.id,
                                          Transaction.end_timestamp.is_(None)))).scalars())

    checks = [{"name": "用例已导入", "ok": True, "detail": f"{case.case_id} {case.name}"},
              {"name": "已选择充电桩", "ok": bool(charge_box_id), "detail": charge_box_id or "未选择"}]
    online = bool(charge_box_id) and get_connection(charge_box_id) is not None
    checks.append({"name": "充电桩在线", "ok": online,
                   "detail": "WebSocket 已连接" if online else "充电桩未连接，无法下发报文"})
    active = test_session.get_active()
    checks.append({"name": "无其他进行中的测试", "ok": active is None,
                   "detail": f"正在测试 {active.case_id}（{active.name}）" if active else "空闲"})

    info = []
    for conn in connectors:
        if conn.connector_id > 0:
            info.append(f"枪 {conn.connector_id}：{conn.status}")
    info.append("进行中的交易：" + (", ".join(str(t.transaction_id) for t in active_tx) if active_tx else "无"))
    return {
        "case_id": case_id,
        "all_ok": all(c["ok"] for c in checks),
        "checks": checks,
        "precondition": case.precondition,
        "info": info,
    }


# ==================== 测试会话 ====================

TERMINAL = ("passed", "failed", "unfinished", "interrupted", "skipped", "abnormal")


def _run_dict(run, message_count: int = 0) -> dict:
    return {"id": run.id, "name": run.name, "case_id": run.case_id, "case_name": run.case_name,
            "charge_box_id": run.charge_box_id, "status": run.status,
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "ended_at": run.ended_at.isoformat() if run.ended_at else None,
            "note": run.note, "message_count": message_count,
            "last_acked_step": run.last_acked_step,
            "verdict_source": run.verdict_source,
            "profile": getattr(run, "profile", "") or "",
            "lease_owner": run.lease_owner,
            "lease_expire_at": run.lease_expire_at.isoformat() if run.lease_expire_at else None}


@app.get("/api/test/active")
async def api_test_active():
    active = test_session.get_active()
    if active is None:
        return {"active": None}
    return {"active": {"run_id": active.run_id, "name": active.name, "case_id": active.case_id,
                       "charge_box_id": active.charge_box_id, "message_count": len(active.messages),
                       "executor": active.executor}}


@app.post("/api/test/runs")
async def api_test_start(request: Request):
    body = await _json_body(request)
    case_id = str(body.get("case_id") or "").strip()
    cp = str(body.get("charge_box_id") or "").strip()
    owner = str(body.get("owner") or "").strip()
    if not case_id or not cp:
        raise HTTPException(status_code=400, detail="请选择测试用例和充电桩")
    if get_connection(cp) is None:
        raise HTTPException(status_code=400, detail="充电桩不在线")
    if test_session.get_active() is not None:
        active = test_session.get_active()
        raise HTTPException(status_code=409, detail=f"已有进行中的测试：{active.case_id} {active.name}")
    busy = test_lock.owner(cp)
    if busy:
        raise HTTPException(status_code=409, detail=f"该桩正在被 {busy} 测试占用，请先停止")

    async with async_session() as db:
        await test_service.expire_leases(db)
        case = await test_service.get_case(db, case_id)
        if case is None:
            raise HTTPException(status_code=404, detail="用例不存在")
        try:
            plan = step_schema.compile_case(case, settings.test_hard_cap_seconds)
        except step_schema.StepDefError as e:
            raise HTTPException(status_code=400, detail=f"步骤定义不合法：{e}")
        name = datetime.now().strftime("%Y%m%d%H%M%S")
        profile = str(plan.get("profile") or "")
        run = await test_service.create_run(
            db, case, cp, name, plan_json=json.dumps(plan, ensure_ascii=False),
            lease_owner=owner, lease_seconds=settings.test_lease_seconds,
            profile=profile)

    if test_session.start(run.id, name, case.case_id, cp) is None:
        # 竞态：空闲检查之后、占用之前被另一路（页面或 agent）抢先
        async with async_session() as db:
            await test_service.conclude_run(db, run.id, note="并发冲突：已有测试在跑",
                                            forced_status="interrupted")
        raise HTTPException(status_code=409, detail="已有进行中的测试，请稍后再试")
    conflict = test_lock.acquire(cp, "v2")
    if conflict:
        test_session.stop()
        async with async_session() as db:
            await test_service.conclude_run(db, run.id, note=f"并发冲突：{conflict} 测试占用",
                                            forced_status="interrupted")
        raise HTTPException(status_code=409, detail=f"该桩正在被 {conflict} 测试占用，请先停止")
    return {"run_id": run.id, "name": name, "case_id": run.case_id,
            "case_name": run.case_name, "charge_box_id": cp, "status": "running",
            "profile": profile,
            "last_acked_step": 0, "plan_version": plan.get("schema_version")}


@app.post("/api/test/runs/{run_id}/progress")
async def api_test_progress(run_id: int, request: Request):
    """执行进度回写 + 租约续期 + 事件落库（执行状态的权威在服务端）"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    owner = str(body.get("owner") or "").strip()
    try:
        step_no = int(body.get("step_no") or 0)
    except (TypeError, ValueError):
        step_no = 0
    events = body.get("events") or []
    if not isinstance(events, list):
        events = []

    async with async_session() as db:
        await test_service.expire_leases(db)
        run = await test_service.get_run(db, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="测试记录不存在")
        if run.status != "running":
            return {"run_id": run.id, "status": run.status, "lease": False,
                    "last_acked_step": run.last_acked_step}
        if not await test_service.acquire_lease(db, run, owner, settings.test_lease_seconds):
            raise HTTPException(status_code=409, detail=f"另一页面正在执行该测试（{run.lease_owner}）")
        if step_no > run.last_acked_step:
            run.last_acked_step = step_no
            await db.commit()
        await test_service.add_events(db, run.id, events)
    return {"run_id": run.id, "status": "running", "lease": True,
            "last_acked_step": run.last_acked_step}


@app.get("/api/test/runs/{run_id}")
async def api_test_run_detail(run_id: int):
    async with async_session() as db:
        await test_service.expire_leases(db)
        run = await test_service.get_run(db, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="测试记录不存在")
        count = await test_service.count_messages(db, run_id)
    active = test_session.get_active()
    in_memory = active is not None and active.run_id == run_id
    if in_memory:
        count = len(active.messages)
    data = _run_dict(run, count)
    data["in_memory"] = in_memory
    data["deviations"] = step_schema.plan_deviations(run.plan_json)
    return data


@app.get("/api/test/runs/{run_id}/events")
async def api_test_run_events(run_id: int, limit: int = 2000):
    async with async_session() as db:
        rows = await test_service.list_events(db, run_id, min(limit, 5000))
    return {"events": [{"seq": e.seq, "step_no": e.step_no, "event_type": e.event_type,
                        "payload": e.payload, "ts_iso": e.ts_iso} for e in rows]}


@app.post("/api/test/runs/{run_id}/stop")
async def api_test_stop(run_id: int, request: Request):
    """结束测试。override=false 时由服务端按 plan + 报文 + 事件复核判定；
    override=true 时按 status 人工改判。已结束记录：同状态幂等，不同状态需 override。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    requested = body.get("status")
    override = bool(body.get("override"))
    client_note = body.get("note") or ""
    owner = str(body.get("owner") or "").strip()
    if requested is not None and requested not in TERMINAL:
        raise HTTPException(status_code=400, detail="status 只能是 passed/failed/unfinished/interrupted")
    if override and not requested:
        raise HTTPException(status_code=400, detail="override=true 时必须给出 status")

    # 持有者校验：必须在取走内存会话之前做，否则未授权的调用已经先把会话清掉了
    async with async_session() as db:
        run = await test_service.get_run(db, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="测试记录不存在")
    if run.status == "running" and run.lease_owner and owner != run.lease_owner:
        raise HTTPException(status_code=409,
                            detail=f"该测试由另一执行方持有（{run.lease_owner}），无法结束")

    # 结束时先取出内存报文
    messages = None
    active = test_session.get_active()
    if active is not None and active.run_id == run_id:
        stopped = test_session.stop()
        messages = stopped.messages if stopped else None
        test_lock.release(active.charge_box_id, "v2")

    async with async_session() as db:
        await test_service.expire_leases(db)
        run = await test_service.get_run(db, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="测试记录不存在")

        if run.status in TERMINAL and not override:
            if requested and requested != run.status:
                raise HTTPException(status_code=409,
                                    detail=f"记录已结束（{run.status}），改判需 override=true")
            count = await test_service.count_messages(db, run_id)
            return _run_dict(run, count)

        if messages:
            for m in messages:
                db.add(TestRunMessage(run_id=run_id, **m))

        verdict = None
        note = client_note
        source = "manual" if override else ""
        if not override:
            if run.plan_json and run.status in ("running", "interrupted"):
                msgs = [{"seq": m.seq, "direction": m.direction, "msg_type": m.msg_type,
                         "action": m.action, "payload": m.payload, "raw": m.raw}
                        for m in await test_service.all_run_messages(db, run_id)]
                events = [{"step_no": e.step_no, "event_type": e.event_type, "payload": e.payload}
                          for e in await test_service.list_events(db, run_id)]
                verdict = test_verdict.verdict_from_plan_json(run.plan_json, msgs, events)
        if override:
            status = requested
            source = "manual"
        elif verdict:
            status = verdict["status"]
            source = "server"
            bits = [f"服务端复核：{status}"]
            if verdict["failures"]:
                bits.append("失败步骤 " + "、".join(
                    f"{f['step']}({f['reason']})" for f in verdict["failures"]))
            bits.extend(verdict["notes"])
            note = "；".join(bits)
            if client_note:
                note += f"；客户端备注：{client_note}"
        else:
            status = requested or "unfinished"
            source = "client"

        from sqlalchemy import update as sa_update
        values = dict(status=status, ended_at=datetime.now(), note=note,
                      verdict_source=source, lease_owner="", lease_expire_at=None)
        if run.status in TERMINAL:
            # 人工改判：记录已结束，直接覆盖状态并保留原判定备注
            await db.execute(sa_update(TestRun).where(TestRun.id == run_id).values(**values))
        else:
            res = await db.execute(
                sa_update(TestRun)
                .where(TestRun.id == run_id, TestRun.status.in_(("running", "interrupted")))
                .values(**values))
            if res.rowcount == 0:
                await db.rollback()
                run = await test_service.get_run(db, run_id)
                if run and (run.status == status or (not override and run.status in TERMINAL)):
                    return _run_dict(run, await test_service.count_messages(db, run_id))
                raise HTTPException(status_code=409, detail="记录状态已被其他页面改变，请刷新")
        await db.commit()
        if verdict:
            await test_service.add_events(db, run_id, [{
                "event_type": "server_verdict", "step_no": 0,
                "payload": {"status": status, "failures": verdict["failures"],
                            "notes": verdict["notes"]}}])
        run = await test_service.get_run(db, run_id)
        count = await test_service.count_messages(db, run_id)
    return _run_dict(run, count)


@app.get("/api/test/runs/{run_id}/live")
async def api_test_live(run_id: int):
    """服务端执行器的实时进度：当前步骤、等待类型、人工操作提示（页面据此弹提示）"""
    active = test_session.get_active()
    if active is None or active.run_id != run_id:
        return {"run_id": run_id, "active": False}
    return {"run_id": run_id, "active": True, "executor": active.executor,
            "case_id": active.case_id, "name": active.name,
            "charge_box_id": active.charge_box_id,
            "message_count": len(active.messages), "live": active.live or {}}


@app.post("/api/test/runs/{run_id}/skip")
async def api_test_skip(run_id: int):
    """测试者跳过当前用例（测试条件不允许）：记为异常，不算通过也不算设备失败"""
    active = test_session.get_active()
    if active is None or active.run_id != run_id:
        raise HTTPException(status_code=404, detail="该测试不在执行中")
    if active.executor != "server":
        raise HTTPException(status_code=400, detail="页面执行的测试请直接点“停止测试”")
    test_session.request_skip(run_id)
    return {"run_id": run_id, "skip": True}


@app.get("/api/test/runs")
async def api_test_runs(case_id: str = "", charge_box_id: str = "", status: str = "", limit: int = 200):
    async with async_session() as db:
        await test_service.expire_leases(db)
        runs = await test_service.list_runs(db, case_id, charge_box_id, min(limit, 2000))
    if status:
        runs = [r for r in runs if r.status == status]
    return {"runs": [_run_dict(r, r.message_count) for r in runs]}


@app.delete("/api/test/runs/{run_id}")
async def api_test_delete_run(run_id: int):
    active = test_session.get_active()
    if active is not None and active.run_id == run_id:
        raise HTTPException(status_code=409, detail="测试进行中，先停止再删除")
    async with async_session() as db:
        run = await test_service.get_run(db, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="测试记录不存在")
        if run.status == "running":
            raise HTTPException(status_code=409, detail="测试进行中，先停止再删除")
        ok = await test_service.delete_run(db, run_id)
    if not ok:
        raise HTTPException(status_code=404, detail="测试记录不存在")
    return {"deleted": True}


def _msg_dict(m) -> dict:
    if isinstance(m, dict):
        return m
    return {"seq": m.seq, "ts_iso": m.ts_iso, "direction": m.direction, "msg_type": m.msg_type,
            "action": m.action, "payload": m.payload, "raw": m.raw}


@app.get("/api/test/runs/{run_id}/messages")
async def api_test_run_messages(run_id: int, page: int = 1, page_size: int = 20):
    page = max(1, page)
    page_size = max(1, min(page_size, 500))
    active = test_session.get_active()
    if active is not None and active.run_id == run_id:
        start = (page - 1) * page_size
        return {"messages": active.messages[start:start + page_size], "total": len(active.messages),
                "running": True, "truncated": active.truncated}
    async with async_session() as db:
        data = await test_service.run_messages_page(db, run_id, page, page_size)
    return {"messages": [_msg_dict(m) for m in data["messages"]], "total": data["total"], "running": False}


# ==================== 导出 ====================

def _local_ts(m: dict) -> str:
    ts = m.get("ts_iso") or ""
    try:
        return datetime.fromisoformat(ts).astimezone().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    except Exception:
        return ts


def _raw_text(m: dict) -> str:
    """导出内容用标准 JSON：优先原始帧原文，缺失时用解析后的字段"""
    raw = m.get("raw") or ""
    if not raw:
        try:
            raw = json.dumps(m.get("payload"), ensure_ascii=False)
        except Exception:
            raw = str(m.get("payload"))
    return raw


def _content_text(m: dict, style: str) -> str:
    """导出内容：raw=原始帧原文；summary=类型标签 + 应答/请求字段"""
    if style == "summary":
        try:
            body = json.dumps(m.get("payload"), ensure_ascii=False)
        except Exception:
            body = str(m.get("payload"))
        return f"[{TYPE_TAG.get(m.get('msg_type'), 'OTHER')}] {body}"
    return _raw_text(m)


def _msg_lines(m: dict, idx: int, style: str, cp: str) -> list[str]:
    arrow = "▶" if m.get("direction") == "OUT" else "◀"
    return [f"[{idx:03d}] {_local_ts(m)}  [{cp}]  {arrow}  {_content_text(m, style)}"]


def _run_block(run: dict, messages: list[dict], show_case: bool, style: str) -> list[str]:
    lines = []
    if show_case:
        lines.append(f"■ 用例 {run['case_id']}  {run.get('case_name') or ''}")
    lines.append(f"记录 {run['name']}  状态：{STATUS_CN.get(run['status'], run['status'])}"
                 f"  充电桩：{run.get('charge_box_id') or '-'}  报文：{len(messages)} 条")
    if run.get("started_at"):
        lines.append(f"开始：{run['started_at']}")
    if run.get("ended_at"):
        lines.append(f"结束：{run['ended_at']}")
    if run.get("note"):
        lines.append(f"备注：{run['note']}")
    lines.append("-" * 64)
    cp = run.get("charge_box_id") or "-"
    for i, m in enumerate(messages, 1):
        lines.extend(_msg_lines(m, i, style, cp))
    lines.append("")
    return lines


@app.get("/api/test/runs/{run_id}/export")
async def api_test_export_run(run_id: int, format: str = "txt", style: str = "raw"):
    async with async_session() as db:
        run = await test_service.get_run(db, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="测试记录不存在")
        messages = [_msg_dict(m) for m in await test_service.all_run_messages(db, run_id)]
        run_dict = {"id": run.id, "name": run.name, "case_id": run.case_id, "case_name": run.case_name,
                    "charge_box_id": run.charge_box_id, "status": run.status,
                    "started_at": run.started_at.isoformat() if run.started_at else None,
                    "ended_at": run.ended_at.isoformat() if run.ended_at else None, "note": run.note}
    partial = run.status == "running"
    base = f"test_{run.case_id}_{run.name}" + ("_partial" if partial else "")
    if format == "csv":
        return _csv_response([(run_dict, messages)], f"{base}.csv", style, partial)
    if format == "xlsx":
        return _xlsx_response(_export_rows([(run_dict, messages)], style), f"{base}.xlsx", partial)
    text = "\n".join(["测试记录", "=" * 64] + _run_block(run_dict, messages, True, style))
    return _txt_response(text, f"{base}.txt", partial)


@app.get("/api/test/export-all")
async def api_test_export_all(format: str = "txt", style: str = "raw"):
    async with async_session() as db:
        runs = await test_service.list_runs(db, limit=5000)
        grouped: dict[str, list[dict]] = {}
        payloads: list[tuple[dict, list[dict]]] = []
        for r in runs:
            msgs = [_msg_dict(m) for m in await test_service.all_run_messages(db, r.id)]
            d = {"id": r.id, "name": r.name, "case_id": r.case_id, "case_name": r.case_name,
                 "charge_box_id": r.charge_box_id, "status": r.status,
                 "started_at": r.started_at.isoformat() if r.started_at else None,
                 "ended_at": r.ended_at.isoformat() if r.ended_at else None, "note": r.note}
            payloads.append((d, msgs))
            grouped.setdefault(r.case_id, []).append({"run": d, "messages": msgs})

    partial = any(d["status"] == "running" for d, _ in payloads)
    stamp = datetime.now().strftime("%Y%m%d%H%M%S") + ("_partial" if partial else "")
    if format == "csv":
        return _csv_response(payloads, f"test_all_{stamp}.csv", style, partial)
    if format == "xlsx":
        return _xlsx_response(_export_rows(payloads, style), f"test_all_{stamp}.xlsx", partial)

    lines = ["OCPP 测试报文汇总", f"导出时间：{datetime.now():%Y-%m-%d %H:%M:%S}",
             f"用例数：{len(grouped)}  记录数：{len(payloads)}", "=" * 64]
    for case_id in sorted(grouped):
        runs = grouped[case_id]
        lines.append("")
        lines.append(f"◆ 用例 {case_id}  {runs[0]['run'].get('case_name') or ''}   记录 {len(runs)} 条")
        lines.append("")
        for item in sorted(runs, key=lambda x: x["run"]["name"], reverse=True):
            lines.extend(_run_block(item["run"], item["messages"], False, style))
    if not payloads:
        lines.append("（暂无测试记录）")
    return _txt_response("\n".join(lines), f"test_all_{stamp}.txt", partial)


def _response_headers(filename: str, partial: bool) -> dict:
    headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"}
    if partial:
        headers["X-Partial"] = "1"
    return headers


def _txt_response(text: str, filename: str, partial: bool = False) -> Response:
    if partial:
        text = "（测试进行中，导出内容为部分数据）\n" + text
    return Response(content="﻿" + text, media_type="text/plain; charset=utf-8",
                    headers=_response_headers(filename, partial))


EXPORT_HEADER = ["用例编号", "用例名称", "记录", "状态", "开始时间", "结束时间",
                 "充电桩", "序号", "时间", "方向", "类型", "动作", "报文内容"]


def _export_rows(payloads: list[tuple[dict, list[dict]]], style: str = "raw") -> list[list]:
    rows = [EXPORT_HEADER]
    for run, messages in payloads:
        base = [run["case_id"], run.get("case_name", ""), run["name"],
                STATUS_CN.get(run["status"], run["status"]), run.get("started_at", "") or "",
                run.get("ended_at", "") or "", run.get("charge_box_id", "")]
        if not messages:
            rows.append(base + ["", "", "", "", "", ""])
        for m in messages:
            rows.append(base + [m.get("seq", ""), _local_ts(m),
                                "发送" if m.get("direction") == "OUT" else "接收",
                                TYPE_CN.get(m.get("msg_type", 0), "其他"),
                                m.get("action", ""), _content_text(m, style)])
    return rows


def _csv_response(payloads: list[tuple[dict, list[dict]]], filename: str,
                  style: str = "raw", partial: bool = False) -> Response:
    buf = io.StringIO()
    csv.writer(buf).writerows(_export_rows(payloads, style))
    content = "﻿" + buf.getvalue()
    if partial:
        content = "﻿（测试进行中，导出内容为部分数据）\r\n" + content.lstrip("﻿")
    return Response(content=content, media_type="text/csv; charset=utf-8",
                    headers=_response_headers(filename, partial))


def _xlsx_response(rows: list[list], filename: str, partial: bool = False) -> Response:
    body = build_xlsx([{"name": "报文", "rows": rows,
                        "widths": [12, 22, 16, 8, 20, 20, 14, 6, 22, 6, 6, 22, 90]}])
    return Response(content=body,
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers=_response_headers(filename, partial))


@app.get("/api/test/runs/{run_id}/trace")
async def api_test_trace(run_id: int, format: str = "xlsx"):
    """执行 trace：事件 + 报文（只读）。format=txt/xlsx"""
    if format not in ("txt", "xlsx"):
        raise HTTPException(status_code=400, detail="trace 仅支持 txt/xlsx")
    async with async_session() as db:
        run = await test_service.get_run(db, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="测试记录不存在")
        events = await test_service.list_events(db, run_id)
        messages = [_msg_dict(m) for m in await test_service.all_run_messages(db, run_id)]
        run_dict = {"id": run.id, "name": run.name, "case_id": run.case_id, "case_name": run.case_name,
                    "charge_box_id": run.charge_box_id, "status": run.status,
                    "started_at": run.started_at.isoformat() if run.started_at else None,
                    "ended_at": run.ended_at.isoformat() if run.ended_at else None, "note": run.note}
    partial = run.status == "running"
    base = f"trace_{run.case_id}_{run.name}" + ("_partial" if partial else "")

    event_rows = [["序号", "步骤", "事件", "内容(JSON)", "时间"]]
    for e in events:
        event_rows.append([e.seq, e.step_no, e.event_type,
                           json.dumps(e.payload or {}, ensure_ascii=False), e.ts_iso])
    msg_rows = _export_rows([(run_dict, messages)], "raw")

    if format == "xlsx":
        body = build_xlsx([
            {"name": "执行事件", "rows": event_rows, "widths": [8, 8, 18, 80, 28]},
            {"name": "报文", "rows": msg_rows,
             "widths": [12, 22, 16, 8, 20, 20, 14, 6, 22, 6, 6, 22, 90]},
        ])
        return Response(content=body,
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers=_response_headers(f"{base}.xlsx", partial))

    lines = [f"■ 执行 trace  {run.case_id} {run.case_name}",
             f"记录 {run.name}  状态：{STATUS_CN.get(run.status, run.status)}",
             f"判定来源：{run.verdict_source or '-'}  已完成步骤：{run.last_acked_step}",
             "", "== 执行事件 =="]
    for e in events:
        lines.append(f"[{e.seq:03d}] step {e.step_no}  {e.event_type}  "
                     f"{json.dumps(e.payload or {}, ensure_ascii=False)}  {e.ts_iso}")
    lines += ["", "== 报文 ==", ""]
    lines += _run_block(run_dict, messages, False, "raw")
    return _txt_response("\n".join(lines), f"{base}.txt", partial)

"""测试模式：用例导入（xlsx/csv）与测试记录存储"""

import csv
import html
import io
import json
import re
import zipfile
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select

from models.schema import (TestCase, TestImport, TestRun, TestRunEvent,
                           TestRunMessage, TestTemplate)
from . import import_store, step_schema, test_verdict

# 表头 → 字段
HEADERS = {
    "编号": "case_id", "用例编号": "case_id",
    "模块": "module",
    "优先级": "priority",
    "核心": "core",
    "用例名称": "name",
    "前置条件": "precondition",
    "操作步骤": "steps",
    "步骤定义": "step_defs", "步骤定义(JSON)": "step_defs", "步骤定义（JSON）": "step_defs",
    "准备报文": "prepare_message",
    "下发报文": "message",
    "预期应答": "expect", "预期回复": "expect",
    "等待(秒)": "wait_seconds", "等待（秒）": "wait_seconds", "等待时长(秒)": "wait_seconds",
    "预期结果": "expected",
    "判定依据/观察点": "criteria", "判定依据": "criteria",
}


# ==================== 文件解析 ====================

def _decode(raw: bytes) -> str:
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode("utf-8", errors="replace")


def _col_index(ref: str) -> int:
    letters = re.match(r"([A-Z]+)", ref).group(1)
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


def _cell_text(body: str, shared: list[str], ctype: str) -> str:
    if ctype == "inlineStr":
        return "".join(re.findall(r"<t[^>]*>(.*?)</t>", body, re.S))
    m = re.search(r"<v>(.*?)</v>", body, re.S)
    if not m:
        return ""
    if ctype == "s":
        try:
            return shared[int(m.group(1))]
        except (ValueError, IndexError):
            return ""
    return m.group(1)


def _xlsx_rows(data: bytes, preferred=("测试用例", "用例"), strict: bool = False) -> list[list[str]]:
    """极简 xlsx 读取：只用标准库，支持共享字符串与内联字符串

    strict=True 时找不到指定工作表就返回空（用于“报文模板”这类可选页）
    """
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            sx = _decode(z.read("xl/sharedStrings.xml"))
            for si in re.findall(r"<si>(.*?)</si>", sx, re.S):
                shared.append(html.unescape("".join(re.findall(r"<t[^>]*>(.*?)</t>", si, re.S))))

        wb = _decode(z.read("xl/workbook.xml"))
        rels = _decode(z.read("xl/_rels/workbook.xml.rels"))
        # 属性顺序不固定，逐个标签取 Id / Target
        relmap = {}
        for tag in re.findall(r"<Relationship[^>]*>", rels):
            rid = re.search(r'Id="([^"]+)"', tag)
            tgt = re.search(r'Target="([^"]+)"', tag)
            if rid and tgt:
                relmap[rid.group(1)] = tgt.group(1)
        sheets = []
        for tag in re.findall(r"<sheet[^>]*>", wb):
            name = re.search(r'name="([^"]+)"', tag)
            rid = re.search(r'r:id="([^"]+)"', tag)
            if name and rid:
                sheets.append((name.group(1), rid.group(1)))
        if not sheets:
            return []
        match = next((s for s in sheets if s[0] in preferred), None)
        if match is None:
            if strict:
                return []
            match = sheets[0]
        name, rid = match
        target = relmap[rid].lstrip("/")
        if not target.startswith("xl/"):
            target = "xl/" + target
        xml = _decode(z.read(target))

    rows = []
    for row in re.findall(r"<row[^>]*>(.*?)</row>", xml, re.S):
        cells = {}
        # 同时匹配 <c ...>…</c> 与自闭合 <c .../>
        for ref, attrs, body in re.findall(r'<c r="([A-Z]+\d+)"([^>]*?)(?:/>|>(.*?)</c>)', row, re.S):
            if not body:
                continue
            m = re.search(r't="(\w+)"', attrs)
            cells[_col_index(ref)] = html.unescape(_cell_text(body, shared, m.group(1) if m else "n"))
        if cells:
            rows.append([cells.get(i, "") for i in range(max(cells) + 1)])
    return rows


def _csv_rows(data: bytes) -> list[list[str]]:
    text = _decode(data).lstrip("﻿")
    return [row for row in csv.reader(io.StringIO(text))]


def parse_case_file(filename: str, data: bytes) -> list[dict]:
    """解析用例文件 → [{case_id, module, ...}]，表头按中文列名匹配"""
    if filename.lower().endswith((".xlsx", ".xlsm")):
        rows = _xlsx_rows(data)
    elif filename.lower().endswith(".csv"):
        rows = _csv_rows(data)
    else:
        raise ValueError("仅支持 .xlsx / .csv 文件")

    header_idx, colmap = None, {}
    for i, row in enumerate(rows[:10]):
        found = {HEADERS[c.strip()]: j for j, c in enumerate(row) if c.strip() in HEADERS}
        if "case_id" in found:
            header_idx, colmap = i, found
            break
    if header_idx is None:
        raise ValueError("未找到“编号”列，请确认表头包含：编号/模块/优先级/核心/用例名称/前置条件/操作步骤/下发报文/预期结果")

    cases = []
    for row in rows[header_idx + 1:]:
        item = {k: (row[j].strip() if j < len(row) else "") for k, j in colmap.items()}
        cid = item.get("case_id", "")
        if not cid or cid in ("编号", "用例编号"):
            continue
        item["case_id"] = cid
        item["core"] = "★" in item.get("core", "")
        for key in ("module", "priority", "name", "precondition", "steps", "step_defs",
                    "prepare_message", "message", "expect", "expected", "criteria"):
            item.setdefault(key, "")
        raw_wait = (item.get("wait_seconds") or "").strip()
        if raw_wait == "":
            item["wait_seconds"] = 0
        elif raw_wait.isdigit():
            item["wait_seconds"] = int(raw_wait)
        else:
            # 严格整数：1.5 / 45s / -5 都直接拒绝，避免被静默改成 15 / 45 / 5
            raise ValueError(f"{cid}: 等待(秒) 必须是整数（当前值：{raw_wait}）")

        raw_defs = (item.get("step_defs") or "").strip()
        if raw_defs:
            try:
                data = json.loads(raw_defs)
                if not isinstance(data, dict) or not isinstance(data.get("steps"), list):
                    raise ValueError("需为 {\"steps\": [...]} 结构")
                item["step_defs"] = json.dumps(data, ensure_ascii=False)
                errs = step_schema.validate_step_defs(data)
                if errs:
                    item["_defs_errors"] = errs
            except Exception as e:
                item["step_defs"] = ""
                item["_defs_error"] = str(e)
        else:
            item["step_defs"] = ""
        cases.append(item)
    return cases


def parse_template_file(filename: str, data: bytes) -> list[dict]:
    """解析“报文模板”页 → [{name, message}]；没有该页时返回空"""
    if filename.lower().endswith((".xlsx", ".xlsm")):
        rows = _xlsx_rows(data, ("报文模板", "模板"), strict=True)
    elif filename.lower().endswith(".csv"):
        rows = _csv_rows(data)
    else:
        return []

    for i, row in enumerate(rows[:10]):
        header = [c.strip() for c in row]
        if "用途" in header and "报文" in header:
            ni, mi = header.index("用途"), header.index("报文")
            out = []
            for r in rows[i + 1:]:
                name = r[ni].strip() if ni < len(r) else ""
                msg = r[mi].strip() if mi < len(r) else ""
                if name and msg:
                    out.append({"name": name, "message": msg})
            return out
    return []


# ==================== 用例 CRUD ====================

async def import_cases(db, cases: list[dict]) -> dict:
    added = updated = 0
    for item in cases:
        item.pop("_defs_error", None)
        item.pop("_defs_errors", None)
        existing = (await db.execute(
            select(TestCase).where(TestCase.case_id == item["case_id"]))).scalar_one_or_none()
        if existing is None:
            db.add(TestCase(**item))
            added += 1
        else:
            for k, v in item.items():
                setattr(existing, k, v)
            updated += 1
    await db.commit()
    return {"added": added, "updated": updated, "total": len(cases)}


async def import_templates(db, templates: list[dict]) -> dict:
    added = updated = 0
    for item in templates:
        existing = (await db.execute(
            select(TestTemplate).where(TestTemplate.name == item["name"]))).scalar_one_or_none()
        if existing is None:
            db.add(TestTemplate(**item))
            added += 1
        else:
            existing.message = item["message"]
            updated += 1
    await db.commit()
    return {"added": added, "updated": updated}


async def list_templates(db) -> list[TestTemplate]:
    return list((await db.execute(select(TestTemplate).order_by(TestTemplate.id))).scalars())


async def save_import(db, filename: str, data: bytes, case_count: int,
                      template_count: int) -> TestImport:
    sha, path, size = import_store.save_bytes(filename, data)
    # data 列在老库上是 NOT NULL，新记录统一写空 bytes 以兼容
    record = TestImport(filename=filename, size=size, sha256=sha, path=path, data=b"",
                        case_count=case_count, template_count=template_count,
                        imported_at=datetime.now())
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return record


async def read_import_bytes(db, import_id: int) -> bytes | None:
    record = await get_import(db, import_id)
    if record is None:
        return None
    data = import_store.read_path(record.path)
    if data is not None:
        return data
    return record.data or None  # 旧库兜底


async def migrate_import_files(db) -> int:
    """把旧库里的大字段文件搬到磁盘（启动时执行，幂等）。

    老库的 data 列是 NOT NULL，迁移后写空 bytes 而不是 NULL。
    """
    rows = list((await db.execute(
        select(TestImport).where(func.length(TestImport.data) > 0))).scalars())
    moved = 0
    for r in rows:
        if not r.data:
            continue
        try:
            sha, path, size = import_store.save_bytes(r.filename, r.data)
        except Exception:
            continue
        r.sha256, r.path, r.size = sha, path, size
        r.data = b""
        moved += 1
    if moved:
        await db.commit()
    return moved


async def list_imports(db, limit: int = 50) -> list[TestImport]:
    # 只取元数据列，避免把文件内容读进内存
    stmt = (select(TestImport.id, TestImport.filename, TestImport.size, TestImport.case_count,
                   TestImport.template_count, TestImport.imported_at)
            .order_by(TestImport.imported_at.desc(), TestImport.id.desc()).limit(limit))
    return list((await db.execute(stmt)).all())


async def get_import(db, import_id: int) -> TestImport | None:
    return (await db.execute(select(TestImport).where(TestImport.id == import_id))).scalar_one_or_none()


STATE_WORDS = ("已存在", "已下发", "已有", "已预约", "已配置", "已充电", "已保存")


def step_defs_problems(cases: list[dict]) -> list[str]:
    """导入前的步骤定义问题清单（非空则整份文件拒绝导入）"""
    out = []
    for c in cases:
        err = c.get("_defs_error")
        if err:
            out.append(f"{c['case_id']}: 步骤定义 JSON 无效（{err}）")
            continue
        if not str(c.get("step_defs") or "").strip():
            out.append(f"{c['case_id']}: 缺少步骤定义（v3 必填），请用新版模板生成")
            continue
        for e in c.get("_defs_errors") or []:
            out.append(f"{c['case_id']}: {e}")
    return out


def prepare_warnings(cases: list[dict]) -> list[str]:
    """前置条件要求设备上已有数据，却没有写准备报文"""
    out = []
    for c in cases:
        pre = c.get("precondition", "") or ""
        if not c.get("prepare_message") and any(w in pre for w in STATE_WORDS):
            out.append(f"{c['case_id']}: 前置条件涉及设备已有状态，但没写准备报文")
    return out


async def list_cases(db, module: str = "", q: str = "") -> list[TestCase]:
    stmt = select(TestCase).order_by(TestCase.case_id)
    if module:
        stmt = stmt.where(TestCase.module == module)
    if q:
        like = f"%{q}%"
        stmt = stmt.where((TestCase.case_id.like(like)) | (TestCase.name.like(like)))
    return list((await db.execute(stmt)).scalars())


async def get_case(db, case_id: str) -> TestCase | None:
    return (await db.execute(select(TestCase).where(TestCase.case_id == case_id))).scalar_one_or_none()


async def case_modules(db) -> list[str]:
    rows = (await db.execute(select(TestCase.module).distinct().order_by(TestCase.module))).scalars()
    return [m for m in rows if m]


# ==================== 测试记录 ====================

async def create_run(db, case: TestCase, charge_box_id: str, name: str,
                     plan_json: str = "", lease_owner: str = "",
                     lease_seconds: int = 10, profile: str = "") -> TestRun:
    now = datetime.now()
    run = TestRun(name=name, case_id=case.case_id, case_name=case.name,
                  charge_box_id=charge_box_id, status="running",
                  started_at=now, plan_json=plan_json, profile=profile or "",
                  lease_owner=lease_owner,
                  # 即使调用方没给 owner 也设租约，避免异常退出后永远占着 running
                  lease_expire_at=now + timedelta(seconds=lease_seconds),
                  last_acked_step=0, verdict_source="")
    db.add(run)
    await db.commit()
    await db.refresh(run)
    return run


async def get_run(db, run_id: int) -> TestRun | None:
    return (await db.execute(select(TestRun).where(TestRun.id == run_id))).scalar_one_or_none()


async def list_runs(db, case_id: str = "", charge_box_id: str = "", limit: int = 200) -> list[TestRun]:
    counts = (select(TestRunMessage.run_id, func.count().label("cnt"))
              .group_by(TestRunMessage.run_id).subquery())
    stmt = (select(TestRun, func.coalesce(counts.c.cnt, 0))
            .outerjoin(counts, counts.c.run_id == TestRun.id)
            .order_by(TestRun.started_at.desc(), TestRun.id.desc()).limit(limit))
    if case_id:
        stmt = stmt.where(TestRun.case_id == case_id)
    if charge_box_id:
        stmt = stmt.where(TestRun.charge_box_id == charge_box_id)
    out = []
    for run, cnt in (await db.execute(stmt)).all():
        run.message_count = int(cnt or 0)
        out.append(run)
    return out


async def count_messages(db, run_id: int) -> int:
    return int((await db.execute(
        select(func.count()).select_from(TestRunMessage)
        .where(TestRunMessage.run_id == run_id))).scalar() or 0)


async def run_messages_page(db, run_id: int, page: int = 1, page_size: int = 20) -> dict:
    total = (await db.execute(
        select(func.count()).select_from(TestRunMessage).where(TestRunMessage.run_id == run_id))).scalar() or 0
    rows = (await db.execute(
        select(TestRunMessage).where(TestRunMessage.run_id == run_id)
        .order_by(TestRunMessage.seq)
        .offset(max(0, (page - 1) * page_size)).limit(page_size))).scalars()
    return {"messages": list(rows), "total": total}


async def all_run_messages(db, run_id: int) -> list[TestRunMessage]:
    return list((await db.execute(
        select(TestRunMessage).where(TestRunMessage.run_id == run_id)
        .order_by(TestRunMessage.seq))).scalars())


async def delete_run(db, run_id: int) -> bool:
    run = await get_run(db, run_id)
    if run is None:
        return False
    await db.execute(delete(TestRunMessage).where(TestRunMessage.run_id == run_id))
    await db.execute(delete(TestRunEvent).where(TestRunEvent.run_id == run_id))
    await db.delete(run)
    await db.commit()
    return True


async def mark_stale_runs(db) -> int:
    """启动时把上次异常退出遗留的 running 记录标记为中断"""
    runs = list((await db.execute(select(TestRun).where(TestRun.status == "running"))).scalars())
    for run in runs:
        run.status = "interrupted"
        run.ended_at = datetime.now()
        run.lease_owner = ""
        run.lease_expire_at = None
        run.note = "服务重启，测试中断"
    if runs:
        await db.commit()
    return len(runs)


# ==================== 执行事件 / 租约 ====================

def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def add_events(db, run_id: int, events: list[dict]) -> int:
    """写入执行事件，返回写入条数"""
    if not events:
        return 0
    current = int((await db.execute(
        select(func.max(TestRunEvent.seq)).where(TestRunEvent.run_id == run_id))).scalar() or 0)
    for e in events:
        if not isinstance(e, dict) or not e.get("event_type"):
            continue
        current += 1
        db.add(TestRunEvent(run_id=run_id, seq=current,
                            step_no=int(e.get("step_no") or 0),
                            event_type=str(e["event_type"])[:32],
                            payload=e.get("payload") or {},
                            ts_iso=str(e.get("ts_iso") or _utc_now_iso())))
    await db.commit()
    return current


async def list_events(db, run_id: int, limit: int = 2000) -> list[TestRunEvent]:
    return list((await db.execute(
        select(TestRunEvent).where(TestRunEvent.run_id == run_id)
        .order_by(TestRunEvent.seq).limit(limit))).scalars())


async def acquire_lease(db, run: TestRun, owner: str, lease_seconds: int = 10) -> bool:
    """获取/续租；被其他未过期租约占用时返回 False"""
    now = datetime.now()
    if run.lease_owner and run.lease_owner != owner and run.lease_expire_at \
            and run.lease_expire_at > now:
        return False
    run.lease_owner = owner
    run.lease_expire_at = now + timedelta(seconds=lease_seconds)
    await db.commit()
    return True


async def release_lease(db, run: TestRun):
    run.lease_owner = ""
    run.lease_expire_at = None
    await db.commit()


async def conclude_run(db, run_id: int, messages: list[dict] | None = None,
                       note: str = "", forced_status: str | None = None) -> tuple[TestRun | None, dict | None]:
    """执行器跑完后收尾：落报文 + 服务端复核判定 + 写终态。

    与 /api/test/runs/{id}/stop 的非 override 分支语义一致；判定仍只有
    test_verdict 一处权威。已是终态的记录不再改写（可能已被 stop 接口结束）。
    """
    run = await get_run(db, run_id)
    if run is None:
        return None, None
    if run.status not in ("running", "interrupted"):
        return run, None

    if messages:
        for m in messages:
            db.add(TestRunMessage(run_id=run_id, **m))
        await db.flush()

    verdict = None
    if run.plan_json:
        msgs = [{"seq": m.seq, "direction": m.direction, "msg_type": m.msg_type,
                 "action": m.action, "payload": m.payload, "raw": m.raw}
                for m in await all_run_messages(db, run_id)]
        events = [{"step_no": e.step_no, "event_type": e.event_type, "payload": e.payload}
                  for e in await list_events(db, run_id)]
        verdict = test_verdict.verdict_from_plan_json(run.plan_json, msgs, events)

    if forced_status:
        # 人工跳过：测试条件不允许，既不算通过也不算设备失败
        status = forced_status
        run.note = note or "人工跳过"
        run.verdict_source = "manual"
    elif verdict:
        status = verdict["status"]
        bits = [f"服务端复核：{status}"]
        if verdict["failures"]:
            bits.append("失败步骤 " + "、".join(
                f"{f['step']}({f['reason']})" for f in verdict["failures"]))
        bits.extend(verdict["notes"])
        run.note = "；".join(bits)
        run.verdict_source = "server"
    else:
        status = "unfinished"
        run.note = "执行结束但无可复核的 plan"
        run.verdict_source = "client"
    if note and not forced_status:
        run.note += f"；{note}"

    run.status = status
    run.ended_at = datetime.now()
    run.lease_owner = ""
    run.lease_expire_at = None
    await db.commit()
    if verdict and not forced_status:
        await add_events(db, run_id, [{
            "event_type": "server_verdict", "step_no": 0,
            "payload": {"status": status, "failures": verdict["failures"],
                        "notes": verdict["notes"]}}])
    await db.refresh(run)
    return run, verdict


async def expire_leases(db) -> int:
    """租约过期 → interrupted，并记录审计事件（附中断时的复核快照）"""
    now = datetime.now()
    runs = list((await db.execute(
        select(TestRun).where(TestRun.status == "running",
                              TestRun.lease_expire_at.is_not(None),
                              TestRun.lease_expire_at < now))).scalars())
    for run in runs:
        verdict = None
        if run.plan_json:
            msgs = [{"seq": m.seq, "direction": m.direction, "msg_type": m.msg_type,
                     "action": m.action, "payload": m.payload, "raw": m.raw}
                    for m in await all_run_messages(db, run.id)]
            events = [{"step_no": e.step_no, "event_type": e.event_type, "payload": e.payload}
                      for e in await list_events(db, run.id)]
            verdict = test_verdict.verdict_from_plan_json(run.plan_json, msgs, events)

        run.status = "interrupted"
        run.ended_at = now
        run.lease_owner = ""
        run.lease_expire_at = None
        run.verdict_source = "server"
        run.note = "执行租约过期，测试中断"
        payload = {"reason": "租约过期"}
        if verdict:
            run.note += f"；中断时复核：{verdict['status']}"
            payload["verdict"] = {"status": verdict["status"], "failures": verdict["failures"],
                                  "notes": verdict["notes"], "partial": True}
        await add_events(db, run.id, [{
            "event_type": "lease_expired", "step_no": run.last_acked_step,
            "payload": payload}])
    if runs:
        await db.commit()
    return len(runs)

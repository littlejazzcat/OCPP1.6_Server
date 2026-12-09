"""按《测试用例模板》结构生成 xlsx，并校验 spec。

用法（在项目根目录、激活虚拟环境后）：
    python .claude/skills/ocpp-test-case/scripts/build_cases_xlsx.py spec.json

步骤定义的语义校验来自服务端 services/step_schema.py（单一来源）。
有 error 时不写文件，退出码 1。
"""

from __future__ import annotations

import json
import os
import re
import sys
import zipfile
from datetime import datetime, timedelta
from html import escape
from pathlib import Path

# 步骤定义校验以服务端 services/step_schema.py 为单一来源（本脚本必须在本项目内运行）
_PROJECT_ROOT = Path(__file__).resolve().parents[4]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))
try:
    from services.step_schema import validate_step_defs  # noqa: E402
except ImportError as _e:  # pragma: no cover - 明确提示而不是静默降级
    raise SystemExit(
        f"找不到服务端校验模块 services/step_schema.py（{_e}）。\n"
        "请在项目根目录运行本脚本：python .claude/skills/ocpp-test-case/scripts/build_cases_xlsx.py spec.json"
    )

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

CASE_HEADER = ["编号", "模块", "优先级", "核心", "用例名称", "前置条件", "操作步骤",
               "准备报文", "下发报文", "预期应答", "等待(秒)", "预期结果", "判定依据/观察点",
               "步骤定义(JSON)"]
CASE_WIDTHS = [("A", 10), ("B", 20), ("C", 8), ("D", 6), ("E", 30), ("F", 40),
               ("G", 40), ("H", 55), ("I", 70), ("J", 24), ("K", 9), ("L", 40), ("M", 30),
               ("N", 90)]

DEFAULT_HELP = [
    ["用途", "OCPP 1.6 测试用例（测试模式页面 → 「导入测试用例」）"],
    ["支持格式", "本文件（.xlsx），或另存为 .csv；两种都能直接导入"],
    ["导入规则", "按“编号”覆盖更新；文件中没有的旧用例不会被删除；步骤定义语义错误会拒绝整份文件"],
    ["文件上限", "导入文件不超过 100 MB（OCPP_TEST_IMPORT_MAX_MB 可调）"],
    ["准备报文", "旧格式：测试前清场/造数据的报文（可多行）。新格式请写进“步骤定义”的 setup 步骤"],
    ["下发报文", "正式测试报文；一行一条，旧格式用例按“步骤”启发式匹配"],
    ["预期应答", "关键返回值（Accepted / Rejected / Unknown）"],
    ["等待(秒)", "观察/等待类步骤的等待时长，必须是整数；1.5 / 45s 等写法会被导入拒绝"],
    ["步骤定义(JSON)", "可选。声明式步骤状态机：stage / kind(A/B/C) / advance_on / interval / await / 超时"],
    ["A 类", "平台主动独立型：发完按 advance_on=conf 等应答，或 advance_on=interval 按间隔推进"],
    ["B 类", "平台主动触发等待型：先发 frame 并等 conf，再等待桩主动请求（await.action + match）"],
    ["C 类", "桩主动被动等待型：不带 frame，等待桩主动请求后推进"],
    ["advance_on", "推进语义唯一来源，只能是 conf / interval / request，框架不自行推断"],
    ["interval", "仅 A/B：{mode: static|dynamic, seconds}；static=发送前延时，dynamic=上一条 conf 后延时"],
    ["await", "B/C 必填：{action, match, timeout, on_timeout}；timeout 为 null 表示不限（受运行时硬上限）"],
    ["超时行为", "on_timeout / await.on_timeout：fail 记失败继续 / continue 忽略继续 / abort 中止用例"],
    ["setup_on_fail", "准备步骤失败策略：abort 中止整个用例 / skip 跳过继续"],
    ["budget_seconds", "用例全局预算（秒），null 或不填表示不限（仍受硬上限约束）"],
    ["cleanup", "收尾报文：主流程结束后（成功/失败/中止）无条件按顺序下发，用于恢复现场，不参与判定；脚本按用例能力自动生成（清曲线 / 取消预约 / 远程停止）"],
    ["profile", "设备档案标签：OCPP-1.6J（严格规范）/ OCPP-1.6J-<设备>（带厂商白名单）。通常由生成脚本写入；随测试记录落库，页面可按档案筛记录"],
    ["deviations", "差异白名单：{field, action, from, to, basis, device}。断言按设备档案收窄时写入；缺 basis 导入即拒绝；运行结果区会列出本次收窄"],
    ["require", "起跑门禁：{connector_id, status:[...], wait_seconds, hint}。现场不满足时给恢复窗口，仍不满足记跳过"],
    ["manual", "步骤的人工操作提示：等待期间在页面显示“请插枪 / 刷卡”等指引"],
    ["时间占位符", "<NOW> / <NOW-10m> / <NOW+2h> / <NOW+30d>，单位 s/m/h/d，输出 UTC 带 Z"],
    ["字段占位符", "<CONNECTOR_ID> <ID_TAG> <PARENT_ID_TAG> <RESERVATION_ID> <TRANSACTION_ID>，数字型不要加引号"],
    ["报文模板页", "两列：用途、报文；测试页可下拉“带入”，适合文字描述型用例"],
    ["结果记录", "不要在表格里写实测结果；测试模式自动记录报文与状态，并可导出 TXT/CSV/Excel"],
]

BASE = datetime(2026, 1, 1, 12, 0, 0)
UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}
FIELD_VALUES = {"<CONNECTOR_ID>": "1", "<ID_TAG>": "TAG0001", "<PARENT_ID_TAG>": "GROUP01",
                "<RESERVATION_ID>": "1001", "<TRANSACTION_ID>": "12345",
                "<RUN_TRANSACTION_ID>": "0"}
PLACEHOLDER = re.compile(r"<NOW([+-]\d+)?([smhd])?>|<CONNECTOR_ID>|<ID_TAG>|<PARENT_ID_TAG>"
                         r"|<RESERVATION_ID>|<TRANSACTION_ID>|<RUN_TRANSACTION_ID>")


def substitute(text: str) -> str:
    def rep(m):
        s = m.group(0)
        if s.startswith("<NOW"):
            n = int(m.group(1) or 0)
            u = m.group(2) or "s"
            return (BASE + timedelta(**{UNITS[u]: n})).strftime("%Y-%m-%dT%H:%M:%SZ")
        return FIELD_VALUES[s]
    return PLACEHOLDER.sub(rep, text)


def frame_problem(text: str) -> str | None:
    t = substitute(text).strip()
    try:
        frame = json.loads(t)
    except Exception as e:
        return f"JSON 不合法：{e}"
    if not isinstance(frame, list) or len(frame) < 3:
        return "不是 OCPP 数组帧（应为 [2,\"id\",\"Action\",{...}]）"
    if frame[0] != 2:
        return f"首元素应为 2（CALL），实际为 {frame[0]}"
    if not isinstance(frame[1], str) or not frame[1].strip():
        return "messageId 必须是非空字符串"
    if not isinstance(frame[2], str) or not frame[2].strip():
        return "action 必须是非空字符串"
    return None


STATE_WORDS = ("已存在", "已下发", "已有", "已预约", "已配置", "已充电", "已保存")


def _actions(case: dict) -> set[str]:
    out = set()
    for m in (case.get("messages") or []) + (case.get("prepare") or []):
        if isinstance(m, str) and m.strip().startswith("["):
            try:
                frame = json.loads(substitute(m))
                if isinstance(frame, list) and len(frame) > 2 and isinstance(frame[2], str):
                    out.add(frame[2])
            except Exception:
                pass
    return out


def merge_prepare_into_steps(case: dict) -> int:
    """把“准备报文”并成 stage=setup 的步骤，返回并入条数。

    执行器只跑 step_defs：用例一旦填了步骤定义，“准备报文”列就不会被执行。
    不并入的话前置条件等于没建立（实测踩过：CLR-02/04/07 的基线曲线从未下发）。
    """
    defs = case.get("step_defs")
    prepare = [p.strip() for p in (case.get("prepare") or [])
               if isinstance(p, str) and p.strip()]
    if not isinstance(defs, dict) or not isinstance(defs.get("steps"), list) or not defs["steps"]:
        return 0
    if not prepare:
        return 0
    existing = {str(s.get("frame") or "").strip() for s in defs["steps"] if isinstance(s, dict)}
    conf_timeout = defs.get("conf_timeout", 10)
    setup = []
    for frame in prepare:
        if frame in existing:
            continue
        setup.append({"stage": "setup", "kind": "A", "advance_on": "conf", "frame": frame,
                      "conf_timeout": conf_timeout, "on_timeout": "continue",
                      "interval": {"mode": "static", "seconds": 1}})
    if not setup:
        return 0
    steps = setup + list(defs["steps"])
    for i, s in enumerate(steps, 1):
        s["no"] = i
    defs["steps"] = steps
    return len(setup)


_PROTOCOL = "1.6"


def is_v2() -> bool:
    return str(_PROTOCOL).startswith("2.")


def derive_require(case: dict) -> bool:
    """前置条件写“枪空闲/未插枪”时自动加 require。

    注意：ReserveNow/RemoteStartTransaction 依赖枪状态是**本项目固件的经验**，
    不是 OCPP 协议规定；换机型/平台请把 spec 的 auto_require 设为 false 并逐条手写。
    """
    defs = case.get("step_defs")
    if not isinstance(defs, dict) or not isinstance(defs.get("steps"), list) or not defs["steps"]:
        return False
    if defs.get("require"):
        return False
    pre = str(case.get("precondition") or "")
    if not any(w in pre for w in ("空闲", "未插枪", "Available")):
        return False
    # 只有预约/远程启动的结果依赖枪的状态，其余（曲线类）不因枪忙而失效，不设门禁免得误拦
    frames = "\n".join(str(s.get("frame") or "") for s in defs["steps"])
    start_actions = ("RequestStartTransaction",) if is_v2() else ("RemoteStartTransaction",)
    if "ReserveNow" not in frames and not any(a in frames for a in start_actions):
        return False
    cid = None
    # 2.0.1 用 evseId 定位枪
    pattern = r'"(?:connectorId|evseId)":\s*(\d+)'
    for s in defs["steps"]:
        m = re.search(pattern, str(s.get("frame") or ""))
        if m:
            cid = int(m.group(1))
            break
    req = {"status": ["Available"], "wait_seconds": 120,
           "hint": (f"请将 {cid} 号枪恢复到空闲（拔枪 / 结束充电 / 取消预约）" if cid
                    else "请将充电枪恢复到空闲状态")}
    if cid:                      # 0 = 整桩，不限定连接器
        req["connector_id"] = cid
    defs["require"] = req
    return True


MANUAL_HINTS = {
    ("StartTransaction", None): "请插入 {cid} 号枪并启动充电（桩会主动上报 StartTransaction）",
    ("StatusNotification", "Charging"): "请插入 {cid} 号枪，桩上报 Charging 后自动继续",
    ("StatusNotification", "Preparing"): "请插入 {cid} 号枪",
    ("StatusNotification", "Available"): "请拔出 {cid} 号枪，让枪恢复空闲",
    ("StatusNotification", "Finishing"): "请结束充电并拔出 {cid} 号枪",
    ("StatusNotification", "Reserved"): "请在 {cid} 号枪上刷卡或插枪，触发状态变化",
    ("MeterValues", None): "请保持充电十几秒，等待桩上报电表数据",
}
# 2.0.1：字段与状态名都不同（connectorStatus / Occupied），单独一张表
MANUAL_HINTS_V2 = {
    ("TransactionEvent", "Started"): "请在 {cid} 号枪上启动充电（桩会主动上报 TransactionEvent Started）",
    ("StatusNotification", "Occupied"): "请插入 {cid} 号枪，桩上报 Occupied 后自动继续",
    ("StatusNotification", "Available"): "请拔出 {cid} 号枪，让枪恢复空闲",
    ("StatusNotification", "Reserved"): "请在 {cid} 号枪上刷卡或插枪，触发状态变化",
    ("MeterValues", None): "请保持充电十几秒，等待桩上报电表数据",
}
MANUAL_TIMEOUT = 300.0   # 等人工操作时给到 5 分钟


def derive_manual(case: dict) -> int:
    """给需要桩主动上报的步骤补人工操作提示，并把超时放宽到人来得及操作。"""
    defs = case.get("step_defs")
    if not isinstance(defs, dict):
        return 0
    added = 0
    for st in defs.get("steps") or []:
        aw = st.get("await")
        if not isinstance(aw, dict):
            continue
        action = aw.get("action")
        match = aw.get("match") or {}
        cid = match.get("connectorId", match.get("connector_id", match.get("evseId", 1)))
        if is_v2():
            state = match.get("connectorStatus") or match.get("eventType")
            hint = MANUAL_HINTS_V2.get((action, state)) or MANUAL_HINTS_V2.get((action, None))
        else:
            hint = MANUAL_HINTS.get((action, match.get("status"))) or MANUAL_HINTS.get((action, None))
        if not hint:
            continue
        if not st.get("manual"):
            st["manual"] = hint.format(cid=cid)
            added += 1
        t = aw.get("timeout")
        if t is None or float(t) < 60:
            aw["timeout"] = MANUAL_TIMEOUT
    return added


def derive_cleanup(case: dict) -> int:
    """按用例用到的能力自动生成收尾报文，保证用例结束后现场恢复原状。

    充电的启动/结束分两种来源，收尾规则不同：

    | 启动方式 | 用例特征 | 收尾 |
    |---|---|---|
    | 平台远程启动 | 报文里有 `RemoteStartTransaction` | `RemoteStopTransaction` + 本用例内桩上报的交易号 |
    | 桩本地启动（插枪/刷卡） | 步骤里 `await StartTransaction` | 同上——平台侧唯一能停的手段 |
    | 只观察已有充电 | 只 await `MeterValues` / `StatusNotification` | **不加** RemoteStop（不是本用例启动的，别停别人的交易） |
    | 用例本身验证「本地停止」 | 步骤里 await `StopTransaction` | **不加** RemoteStop（会让被测的停止动作失效） |

    另外：下发过曲线 -> `ClearChargingProfile {}`；建过预约 -> `CancelReservation`。
    收尾由执行器在主流程结束后无条件执行（成功/失败/中止都跑），不参与判定。
    """
    defs = case.get("step_defs")
    if not isinstance(defs, dict):
        return 0
    steps = defs.get("steps") or []
    blob = "\n".join(str(st.get("frame") or "") for st in steps)
    await_actions = {str((st.get("await") or {}).get("action") or "") for st in steps}

    cleanup = list(defs.get("cleanup") or [])

    def add(action: str, frame: str):
        if any(action in f for f in cleanup):
            return
        cleanup.append(frame)

    if is_v2():
        # 2.0.1 的交易是 TransactionEvent（Started/Ended），远程控制是 Request*Transaction
        starts_charging = "RequestStartTransaction" in blob or "TransactionEvent" in await_actions
        verifies_local_stop = any(
            str((st.get("await") or {}).get("action") or "") == "TransactionEvent"
            and str(((st.get("await") or {}).get("match") or {}).get("eventType")) == "Ended"
            for st in steps)
        if starts_charging and not verifies_local_stop:
            # 2.0.1 的 transactionId 是字符串，占位符要加引号
            add("RequestStopTransaction",
                '[2,"CLN-TX","RequestStopTransaction",{"transactionId":"<RUN_TRANSACTION_ID>"}]')
    else:
        # 只有"本用例启动的充电"才收尾；只观察已有充电、或正在验证本地停止的，不插手
        starts_charging = "RemoteStartTransaction" in blob or "StartTransaction" in await_actions
        verifies_local_stop = "StopTransaction" in await_actions
        if starts_charging and not verifies_local_stop:
            add("RemoteStopTransaction",
                '[2,"CLN-TX","RemoteStopTransaction",{"transactionId":<RUN_TRANSACTION_ID>}]')
    if "SetChargingProfile" in blob:
        add("ClearChargingProfile", '[2,"CLN-PROF","ClearChargingProfile",{}]')
    if "ReserveNow" in blob:          # 用例自己取消过也再加一道，防止中途失败留下预约
        # 预约号可能是数字，也可能是 <RESERVATION_ID> 占位符——收尾要用同一个号
        m = re.search(r'"reservationId"\s*:\s*(\d+|<RESERVATION_ID>)', blob)
        if m:
            add("CancelReservation",
                f'[2,"CLN-RSV","CancelReservation",{{"reservationId":{m.group(1)}}}]')

    before = len(defs.get("cleanup") or [])
    if len(cleanup) == before:
        return 0
    defs["cleanup"] = cleanup
    return len(cleanup) - before


def step_defs_errors(case: dict) -> list[str]:
    """步骤定义校验：语义规则来自 services.step_schema（单一来源）"""
    defs = case.get("step_defs")
    if not defs:
        return []
    out = [f"步骤定义 {e}" for e in validate_step_defs(defs)]
    for i, st in enumerate((defs.get("steps") or []) if isinstance(defs, dict) else [], 1):
        if isinstance(st, dict) and str(st.get("frame") or "").strip():
            problem = frame_problem(str(st["frame"]))
            if problem:
                out.append(f"步骤定义第 {i} 条 frame: {problem}")
    return out


STATS = {"merged": 0, "require": 0, "manual": 0, "cleanup": 0}

STATUS_WORDS = ("Accepted", "Rejected", "NotSupported", "Invalid", "Unknown",
                "Occupied", "Faulted", "Unavailable", "Blocked", "Pending")


def _conf_match_declared(case: dict) -> bool:
    """步骤定义里是否对某条应答声明了 match 断言"""
    defs = case.get("step_defs")
    if not isinstance(defs, dict):
        return False
    return any(isinstance(s, dict) and s.get("match") for s in (defs.get("steps") or []))


def _step_gaps(case: dict) -> list[str]:
    """步骤里提到的服务端动作，是否都准备了对应报文"""
    steps = str(case.get("steps", ""))
    acts = _actions(case)
    out = []
    query_action = "GetVariables" if is_v2() else "GetCompositeSchedule"
    if any(w in steps for w in ("查询", "复核", "对比")) and query_action not in acts \
            and "GetLocalListVersion" not in acts:
        out.append(f"步骤要求查询/复核，但报文里没有 {query_action}")
    if "清除" in steps and "ClearChargingProfile" not in acts:
        out.append("步骤要求清除，但报文里没有 ClearChargingProfile")
    return out



# ==================== 一致性矩阵与设备档案（profile） ====================
# 矩阵定义"协议允许哪些取值"；profile 只能在其中收窄，不能放宽。
# 这条约束让"按固件定制"不会变成"把断言改绿"。

MATRIX_PATH = Path(__file__).resolve().parent.parent / "references" / "conformance-matrix.json"


def load_matrix() -> dict:
    try:
        return json.loads(MATRIX_PATH.read_text("utf-8"))
    except Exception:
        return {}


MATRIX = load_matrix()


def _frame_action(frame: str) -> str:
    try:
        parsed = json.loads(substitute(str(frame)))
        if isinstance(parsed, list) and len(parsed) > 2 and isinstance(parsed[2], str):
            return parsed[2]
    except Exception:
        pass
    return ""


def _iter_matches(case: dict):
    """(action, match, where)：本次用例所有 match 与 await.match"""
    defs = case.get("step_defs") or {}
    for step in defs.get("steps") or []:
        if not isinstance(step, dict):
            continue
        no = step.get("no")
        if isinstance(step.get("match"), dict):
            yield _frame_action(step.get("frame") or ""), step["match"], f"步骤 {no}"
        aw = step.get("await")
        if isinstance(aw, dict) and isinstance(aw.get("match"), dict):
            yield str(aw.get("action") or ""), aw["match"], f"步骤 {no} 的 await"


def _as_str(value) -> str:
    return str(value)


def matrix_problems(case: dict) -> tuple[list[str], list[str]]:
    """按矩阵校验用例里断言的取值：不许出现协议外的值"""
    tag = str(case.get("case_id") or "?")
    errors, warnings = [], []
    if is_v2():
        # 一致性矩阵目前只覆盖 1.6；2.0.1 的断言依据写在各用例的“判定依据”列
        return errors, warnings
    actions = MATRIX.get("actions") or {}
    for action, match, where in _iter_matches(case):
        fields = actions.get(action)
        for field, want in match.items():
            if field.startswith("$"):
                continue
            entry = (fields or {}).get(field)
            if entry is None:
                if fields is not None:
                    warnings.append(
                        f"{tag} {where}: {action}.{field} 不在一致性矩阵里"
                        f"（自定义或实现相关断言，请在“判定依据”写明来源）")
                continue
            if entry.get("kind") == "may":
                warnings.append(
                    f"{tag} {where}: {action}.{field} 是实现相关字段（矩阵标 may），"
                    f"断言范围请写进“判定依据”")
                continue
            allowed = entry.get("values")
            if not allowed:                     # 结构类 must（只要求存在/类型）
                continue
            if isinstance(want, dict) and "$in" in want:
                values = want.get("$in")
                if not isinstance(values, list) or not values:
                    errors.append(f"{tag} {where}: {action}.{field} 的 $in 需要非空数组")
                    continue
                bad = [v for v in values if _as_str(v) not in [_as_str(a) for a in allowed]]
                if bad:
                    errors.append(
                        f"{tag} {where}: {action}.{field} 断言了协议外的取值 {bad}"
                        f"（协议允许 {allowed}）")
            elif isinstance(want, dict):
                continue                        # $exists / 嵌套对象由引擎处理
            elif _as_str(want) not in [_as_str(a) for a in allowed]:
                errors.append(
                    f"{tag} {where}: {action}.{field}={want!r} 不在协议允许的 {allowed} 内")
    return errors, warnings


def _narrow(value, allowed_set: list[str]):
    """把 {"$in": [...]} 收窄到 profile 声明的集合（保持 profile 的顺序）"""
    if isinstance(value, dict) and "$in" in value:
        current = [_as_str(v) for v in value.get("$in") or []]
        keep = [v for v in allowed_set if _as_str(v) in current]
        return {"$in": keep}
    return value


def profile_tag(profile: dict) -> str:
    """设备档案标签：OCPP-1.6J（严格规范）或 OCPP-1.6J-<设备>（带厂商白名单）"""
    name = str((profile or {}).get("name") or "").strip()
    if name:
        return name
    base = "OCPP-2.0.1" if is_v2() else "OCPP-1.6J"
    device = str((profile or {}).get("device") or "").strip()
    return f"{base}-{device}" if device else base


def apply_profile(spec: dict) -> tuple[list[str], list[str]]:
    """把 spec.profile 应用到用例的 match 上（只收窄），并做合法性校验"""
    profile = spec.get("profile") or {}
    errors, warnings = [], []
    # 每条用例都写明断言对照的是哪个档案：严格规范 = OCPP-1.6J，收窄过 = 带设备后缀
    tag = profile_tag(profile)
    for case in spec.get("cases") or []:
        defs = case.get("step_defs")
        if isinstance(defs, dict):
            defs.setdefault("profile", tag)
    if not profile:
        return errors, warnings
    if not str(profile.get("basis") or "").strip():
        errors.append("profile 缺少 basis：每条放宽都要能说出依据来源")

    actions = MATRIX.get("actions") or {}
    frozen = set(MATRIX.get("must_not_relax") or [])
    sets = profile.get("status_sets") or {}
    if not isinstance(sets, dict):
        errors.append("profile.status_sets 必须是对象")
        sets = {}
    for key, values in sets.items():
        action, _, field = str(key).partition(".")
        if not field:
            errors.append(f"profile.status_sets 的键要写成 'Action.field'：{key}")
            continue
        if field in frozen:
            errors.append(f"profile 不能收窄 {key}（矩阵标为不可放宽）")
            continue
        entry = (actions.get(action) or {}).get(field)
        if entry is None or entry.get("kind") != "must":
            errors.append(f"profile 不能收窄 {key}（矩阵里不是协议 must 字段）")
            continue
        allowed = list(entry.get("values") or [])
        if not allowed:
            errors.append(f"profile.{key}：矩阵没有给出可枚举的允许值")
            continue
        if not isinstance(values, list) or not values:
            errors.append(f"profile.{key} 需要非空数组")
            continue
        bad = [v for v in values if _as_str(v) not in [_as_str(a) for a in allowed]]
        if bad:
            errors.append(f"profile.{key} 含协议外的取值 {bad}（协议允许 {allowed}）")

    basis = str(profile.get("basis") or "").strip()
    device = str(profile.get("device") or "").strip()
    unsupported = [str(a) for a in (profile.get("unsupported") or [])]
    for action in unsupported:
        if action not in actions:
            warnings.append(f"profile.unsupported 里的 {action} 不在矩阵里")
    if errors:
        return errors, warnings

    # 语法都合法，开始应用
    for case in spec.get("cases") or []:
        tag = str(case.get("case_id") or "?")
        if unsupported:
            used = {_frame_action(m) for m in (case.get("messages") or [])
                    if isinstance(m, str)}
            used |= {a for a, _, _ in _iter_matches(case) if a}
            hit = used & set(unsupported)
            if hit:
                errors.append(
                    f"{tag}: profile 声明 {sorted(hit)} 不支持，但用例仍在测它；"
                    f"请删掉该用例，或改为断言 NotSupported/NotImplemented")
                continue
        defs = case.get("step_defs") or {}
        for step in defs.get("steps") or []:
            if not isinstance(step, dict):
                continue
            action = _frame_action(step.get("frame") or "")
            if isinstance(step.get("match"), dict):
                for field in list(step["match"]):
                    key = f"{action}.{field}"
                    if key in sets:
                        before = step["match"][field]
                        after = _narrow(before, sets[key])
                        step["match"][field] = after
                        if after != before:
                            # 白名单条目：谁、从什么收窄到什么、依据是什么
                            step.setdefault("deviations", []).append({
                                "field": field,
                                "action": action,
                                "from": (before or {}).get("$in"),
                                "to": (after or {}).get("$in"),
                                "basis": basis,
                                "device": device,
                            })
            aw = step.get("await")
            if isinstance(aw, dict) and isinstance(aw.get("match"), dict):
                a_action = str(aw.get("action") or "")
                if a_action not in (actions or {}) and "." not in a_action:
                    # 等待桩主动上报的报文没有矩阵条目，不做收窄
                    continue
                for field in list(aw["match"]):
                    key = f"{a_action}.{field}"
                    if key in sets:
                        before = aw["match"][field]
                        after = _narrow(before, sets[key])
                        aw["match"][field] = after
                        if after != before:
                            step.setdefault("deviations", []).append({
                                "field": field,
                                "action": a_action,
                                "from": (before or {}).get("$in"),
                                "to": (after or {}).get("$in"),
                                "basis": basis,
                                "device": device,
                            })
    return errors, warnings


def validate(spec: dict) -> tuple[list[str], list[str], list[dict], list[dict]]:
    global _PROTOCOL
    _PROTOCOL = str((spec or {}).get("protocol") or "1.6") if isinstance(spec, dict) else "1.6"
    if _PROTOCOL not in ("1.6", "2.0.1"):
        return [f"protocol 只能是 1.6 或 2.0.1（当前 {_PROTOCOL}）"], [], [], []
    errors, warnings = [], []
    prof_errors, prof_warnings = apply_profile(spec)
    errors.extend(prof_errors)
    warnings.extend(prof_warnings)
    STATS["merged"] = 0
    STATS["require"] = 0
    STATS["manual"] = 0
    STATS["cleanup"] = 0
    if not isinstance(spec, dict):
        return ["spec 顶层必须是对象"], [], [], []
    cases = spec.get("cases")
    if not isinstance(cases, list) or not cases:
        errors.append("cases 不能为空")
        return errors, warnings, [], []

    auto_require = spec.get("auto_require", True)
    auto_manual = spec.get("auto_manual", True)
    auto_cleanup = spec.get("auto_cleanup", True)
    seen = set()
    for i, c in enumerate(cases, 1):
        tag = c.get("case_id") or f"第 {i} 条"
        if not isinstance(c, dict):
            errors.append(f"第 {i} 条不是对象")
            continue
        for key in ("case_id", "name"):
            if not str(c.get(key, "")).strip():
                errors.append(f"{tag}: 缺少 {key}")
        cid = str(c.get("case_id", "")).strip()
        if cid:
            if cid in seen:
                errors.append(f"{tag}: 编号重复")
            seen.add(cid)
        prio = str(c.get("priority", "")).strip()
        if prio not in ("P0", "P1", "P2"):
            errors.append(f"{tag}: priority 只能是 P0/P1/P2（当前 {prio or '空'}）")
        elif prio != "P0" and c.get("core"):
            warnings.append(f"{tag}: 标为核心但优先级不是 P0")

        wait = c.get("wait_seconds", 0)
        if not isinstance(wait, int) or wait < 0:
            errors.append(f"{tag}: wait_seconds 必须是非负整数")
        elif wait > 120:
            warnings.append(f"{tag}: 等待 {wait} 秒偏长（建议 ≤120，改用观察点描述）")

        msgs = c.get("messages")
        if not isinstance(msgs, list) or not msgs:
            errors.append(f"{tag}: messages 至少要有一条报文")
            msgs = []
        prose = 0
        for j, m in enumerate(msgs, 1):
            if not isinstance(m, str) or not m.strip():
                errors.append(f"{tag}: messages 第 {j} 条为空")
                continue
            if m.strip().startswith("["):
                p = frame_problem(m)
                if p:
                    errors.append(f"{tag} 第 {j} 条报文：{p}")
            else:
                prose += 1
                warnings.append(f"{tag} 第 {j} 条是文字描述，需配合“报文模板”页使用")
        prep = c.get("prepare") or []
        if not isinstance(prep, list):
            errors.append(f"{tag}: prepare 必须是数组")
            prep = []
        for j, m in enumerate(prep, 1):
            if not isinstance(m, str) or not m.strip():
                errors.append(f"{tag}: prepare 第 {j} 条为空")
            elif frame_problem(m):
                errors.append(f"{tag} 准备报文第 {j} 条：{frame_problem(m)}")

        STATS["merged"] += merge_prepare_into_steps(c)
        if auto_require and derive_require(c):
            STATS["require"] += 1
        if auto_manual:
            STATS["manual"] += derive_manual(c)
        if auto_cleanup:
            STATS["cleanup"] += derive_cleanup(c)
        for err in step_defs_errors(c):
            errors.append(f"{tag}: {err}")
        m_errors, m_warnings = matrix_problems(c)
        errors.extend(m_errors)
        warnings.extend(m_warnings)

        # 前置条件要求设备已有状态 → 必须有准备报文
        pre = str(c.get("precondition", ""))
        if not prep and any(w in pre for w in STATE_WORDS):
            warnings.append(f"{tag}: 前置条件涉及设备已有状态，但没写准备报文")
        # 步骤里的服务端动作要有对应报文
        for gap in _step_gaps(c):
            warnings.append(f"{tag}: {gap}")
        if not str(c.get("expect", "")).strip():
            warnings.append(f"{tag}: 没写预期应答（Accepted/Rejected），发送时不方便对照")
        else:
            words = [w for w in STATUS_WORDS if w in str(c.get("expect"))]
            if words and not _conf_match_declared(c):
                warnings.append(
                    f"{tag}: 预期应答是 {words[0]}，但步骤定义里没有 match，"
                    f'运行时不校验应答内容（建议给对应步骤加 "match": {{"status": "{words[0]}"}}）')
        if not str(c.get("module", "")).strip():
            warnings.append(f"{tag}: 没写模块，列表无法按模块筛选")
        if not str(c.get("precondition", "")).strip():
            warnings.append(f"{tag}: 没写前置条件")
        if not str(c.get("steps", "")).strip():
            warnings.append(f"{tag}: 没写操作步骤")

    templates = spec.get("templates") or []
    if not isinstance(templates, list):
        errors.append("templates 必须是数组")
        templates = []
    names = set()
    for i, t in enumerate(templates, 1):
        if not isinstance(t, dict) or not str(t.get("name", "")).strip() or not str(t.get("message", "")).strip():
            errors.append(f"模板第 {i} 条缺少 name / message")
            continue
        if t["name"] in names:
            errors.append(f"模板名重复：{t['name']}")
        names.add(t["name"])
        p = frame_problem(t["message"])
        if p:
            errors.append(f"模板 {t['name']}：{p}")
    return errors, warnings, cases, templates


def col_letter(i: int) -> str:
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def sheet_xml(rows, widths, validations="", freeze=True):
    cols = "".join(f'<col min="{i + 1}" max="{i + 1}" width="{w}" customWidth="1"/>'
                   for i, (_, w) in enumerate(widths))
    body = []
    for r, row in enumerate(rows, 1):
        cells = []
        for c, val in enumerate(row):
            style = 1 if r == 1 else 2
            cells.append(f'<c r="{col_letter(c)}{r}" s="{style}" t="inlineStr"><is>'
                         f'<t xml:space="preserve">{escape(str(val))}</t></is></c>')
        body.append(f'<row r="{r}">{"".join(cells)}</row>')
    pane = ('<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
            if freeze else "")
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetViews><sheetView workbookViewId="0">{pane}</sheetView></sheetViews>'
            '<sheetFormatPr defaultRowHeight="15"/>'
            f'<cols>{cols}</cols><sheetData>{"".join(body)}</sheetData>{validations}</worksheet>')


VALIDATIONS = ('<dataValidations count="2">'
               '<dataValidation type="list" allowBlank="1" showErrorMessage="1" sqref="C2:C1000">'
               '<formula1>"P0,P1,P2"</formula1></dataValidation>'
               '<dataValidation type="list" allowBlank="1" showErrorMessage="1" sqref="D2:D1000">'
               '<formula1>"★"</formula1></dataValidation>'
               '</dataValidations>')

CT = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
      '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
      '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
      '<Default Extension="xml" ContentType="application/xml"/>'
      '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
      + "".join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                for i in (1, 2, 3))
      + '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
      '</Types>')

ROOT_RELS = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
             '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
             '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
             'Target="xl/workbook.xml"/></Relationships>')

WORKBOOK = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<bookViews><workbookView activeTab="1"/></bookViews><sheets>'
            '<sheet name="说明" sheetId="1" r:id="rId1"/>'
            '<sheet name="测试用例" sheetId="2" r:id="rId2"/>'
            '<sheet name="报文模板" sheetId="3" r:id="rId3"/>'
            '</sheets></workbook>')

WB_RELS = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
           '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
           '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
           '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>'
           '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet3.xml"/>'
           '<Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
           '</Relationships>')

STYLES = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
          '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
          '<fonts count="2"><font><sz val="11"/><name val="Microsoft YaHei"/></font>'
          '<font><b/><sz val="11"/><name val="Microsoft YaHei"/></font></fonts>'
          '<fills count="3"><fill><patternFill patternType="none"/></fill>'
          '<fill><patternFill patternType="gray125"/></fill>'
          '<fill><patternFill patternType="solid"><fgColor rgb="FFDCE6F1"/><bgColor indexed="64"/></patternFill></fill></fills>'
          '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
          '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
          '<cellXfs count="3">'
          '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
          '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1">'
          '<alignment vertical="center" wrapText="1"/></xf>'
          '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1">'
          '<alignment vertical="top" wrapText="1"/></xf>'
          '</cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')


def case_row(c: dict) -> list:
    defs = c.get("step_defs")
    return [
        c.get("case_id", ""), c.get("module", ""), c.get("priority", ""),
        "★" if c.get("core") else "", c.get("name", ""), c.get("precondition", ""),
        c.get("steps", ""),
        "\n".join(c.get("prepare") or []),
        "\n".join(c.get("messages") or []),
        c.get("expect", ""), c.get("wait_seconds", 0) or "",
        c.get("expected", ""), c.get("criteria", ""),
        json.dumps(defs, ensure_ascii=False) if defs else "",
    ]


def write_xlsx(path: str, cases: list[dict], templates: list[dict], help_rows: list[list]):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", CT)
        z.writestr("_rels/.rels", ROOT_RELS)
        z.writestr("xl/workbook.xml", WORKBOOK)
        z.writestr("xl/_rels/workbook.xml.rels", WB_RELS)
        z.writestr("xl/styles.xml", STYLES)
        z.writestr("xl/worksheets/sheet1.xml", sheet_xml(help_rows, [("A", 16), ("B", 110)], freeze=False))
        z.writestr("xl/worksheets/sheet2.xml",
                   sheet_xml([CASE_HEADER] + [case_row(c) for c in cases], CASE_WIDTHS, VALIDATIONS))
        z.writestr("xl/worksheets/sheet3.xml",
                   sheet_xml([["用途", "报文"]] + [[t["name"], t["message"]] for t in templates],
                             [("A", 40), ("B", 100)]))


def main():
    if len(sys.argv) < 2:
        print("用法: python build_cases_xlsx.py spec.json")
        return 2
    with open(sys.argv[1], "r", encoding="utf-8") as f:
        spec = json.load(f)
    errors, warnings, cases, templates = validate(spec)
    for w in warnings:
        print(f"[warn] {w}")
    for e in errors:
        print(f"[error] {e}")
    if errors:
        print(f"\n校验未通过：{len(errors)} 个错误，未生成文件")
        return 1

    out = os.path.abspath(spec.get("output") or "测试用例_生成.xlsx")
    help_rows = spec.get("help") or DEFAULT_HELP
    write_xlsx(out, cases, templates, help_rows)
    print(f"\n已生成：{out}")
    note = f"，准备报文并入 setup {STATS['merged']} 条" if STATS["merged"] else ""
    note += f"，前置条件门禁 {STATS['require']} 条" if STATS["require"] else ""
    note += f"，人工操作提示 {STATS['manual']} 处" if STATS["manual"] else ""
    note += f"，自动收尾 {STATS['cleanup']} 条" if STATS["cleanup"] else ""
    if not spec.get("auto_require", True) or not spec.get("auto_manual", True):
        note += "（已关闭自动推导）"
    print(f"用例 {len(cases)} 条，模板 {len(templates)} 条，提醒 {len(warnings)} 条{note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

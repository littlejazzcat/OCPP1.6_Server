"""测试用例步骤定义 schema（v2）——推进语义的唯一来源。

- `compile_case()`：把 TestCase（或等价的 dict）编译成下发给前端的 plan；
  旧格式（无 step_defs）也在这里编译，前端不再做任何推断。
- `validate_step_defs()`：导入/skill 生成时共用同一套校验。
- `payload_matches()`：桩主动报文的匹配条件，服务端复核与前端解释共用语义。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

SCHEMA_VERSION = 2
DEFAULT_CONF_TIMEOUT = 10.0

FRAME_RE = re.compile(r'\[\s*2\s*,\s*"([^"]*)"\s*,\s*"([^"]+)"')


class StepDefError(ValueError):
    """步骤定义不合法（对外展示中文原因）"""


# ==================== 模型 ====================

class Interval(BaseModel):
    mode: Literal["static", "dynamic"] = "static"
    seconds: float = Field(ge=0)


class AwaitDef(BaseModel):
    action: str
    match: dict[str, Any]
    timeout: float | None = Field(default=None, ge=0)
    on_timeout: Literal["fail", "continue", "abort"] = "fail"

    @model_validator(mode="after")
    def _check(self):
        if not self.action.strip():
            raise ValueError("await.action 不能为空")
        if not self.match:
            raise ValueError("await.match 不能为空（不能只写 action 名）")
        return self


class StepDef(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    no: int = 0
    stage: Literal["setup", "assert"] = "assert"
    text: str = ""
    kind: Literal["A", "B", "C"]
    advance_on: Literal["conf", "interval", "request"]
    frame: str = ""
    interval: Interval | None = None
    conf_timeout: float | None = Field(default=None, ge=0)
    on_timeout: Literal["fail", "continue", "abort"] = "fail"
    # 应答内容断言：CALLRESULT/CALLERROR 的 payload 必须满足这些字段
    # 例：{"status": "Accepted"}；不写则只校验「收到了应答」
    match: dict[str, Any] | None = None
    # 该步需要人工操作时的提示（插枪 / 刷卡 / 拔枪），等待期间展示给测试者
    manual: str = ""
    await_: AwaitDef | None = Field(default=None, alias="await")

    # 编译期计算，供前端/复核直接使用
    action: str = ""
    message_id: str = ""

    # 差异白名单：生成期按设备档案收窄断言时写入（field/from/to/basis），随 plan 落库、随结果可查
    deviations: list[dict[str, Any]] | None = None


# 1.6 的 StatusNotification.status 加上 2.0.1 的 connectorStatus（Occupied 只在 2.0.1 有）
CONNECTOR_STATUSES = ("Available", "Preparing", "Charging", "SuspendedEVSE",
                      "SuspendedEV", "Finishing", "Reserved", "Unavailable", "Faulted",
                      "Occupied")


class Requirement(BaseModel):
    """起跑前的前置条件门禁：连接器必须处于这些状态之一，否则等待/拒绝执行"""
    connector_id: int | None = None
    status: list[str] = Field(default_factory=list)
    # 不满足时最多等多久（秒）：0 = 立即拒绝；>0 = 等人把枪恢复到位
    wait_seconds: float = Field(default=0, ge=0)
    # 等待期间给测试者的指引，如“请拔下 1 号枪，让枪回到空闲”
    hint: str = ""

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data):
        if isinstance(data, str):
            data = {"status": data}
        if isinstance(data, dict):
            st = data.get("status")
            if isinstance(st, str):
                data = dict(data, status=[st])
        return data

    @model_validator(mode="after")
    def _check(self):
        if not self.status:
            raise ValueError("require.status 不能为空")
        bad = [s for s in self.status if s not in CONNECTOR_STATUSES]
        if bad:
            raise ValueError(f"require.status 含非法状态：{', '.join(bad)}")
        return self


class CasePlan(BaseModel):
    schema_version: int = SCHEMA_VERSION
    case_id: str
    case_name: str = ""
    hard_cap_seconds: float = 300
    budget_seconds: float | None = None
    setup_on_fail: Literal["abort", "skip"] = "abort"
    conf_timeout: float = DEFAULT_CONF_TIMEOUT
    wait_seconds: int = 0
    # 设备档案标签：断言是照着哪个设备档案生成的（OCPP-1.6J / OCPP-1.6J-VENDOR-X）
    profile: str = ""
    require: Requirement | None = None
    steps: list[StepDef]
    # 收尾报文：主流程结束后（成功/失败/中止都会执行）按顺序下发，用于恢复现场，
    # 不参与判定。用例之间因此互不影响。
    cleanup: list[str] = Field(default_factory=list)


# ==================== 工具 ====================

# ==================== 占位符 ====================
# 步骤里的报文可以写 <NOW±n[smhd]> / <CONNECTOR_ID> / <ID_TAG> 等，发送时才替换。
# 校验帧格式前必须先替换，否则带占位符的合法帧会被当成坏 JSON。

_PLACEHOLDER_UNIT = {"s": 1000, "m": 60000, "h": 3600000, "d": 86400000}


def substitute_placeholders(text: str) -> str:
    """对应 test_mode.html 的 substPlaceholders（浏览器端调接口前也是这么做的）"""
    if not text:
        return ""

    def iso(ms):
        return (datetime.now(timezone.utc) + timedelta(milliseconds=ms)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")

    text = re.sub(r"<NOW([+-]\d+)([smhd])?>",
                  lambda m: iso(int(m.group(1)) * _PLACEHOLDER_UNIT[m.group(2) or "s"]), text)
    for key, value in (("<NOW>", iso(0)), ("<CONNECTOR_ID>", "1"), ("<ID_TAG>", "TAG0001"),
                       ("<PARENT_ID_TAG>", "GROUP01"), ("<RESERVATION_ID>", "1001"),
                       ("<TRANSACTION_ID>", "12345")):
        text = text.replace(key, value)
    return text


def frame_problem(frame: str) -> str | None:
    """检查一帧是否是完整、可解析的 CALL；返回中文原因或 None"""
    probe = substitute_placeholders(frame).replace("<RUN_TRANSACTION_ID>", "0")
    try:
        parsed = json.loads(probe)
    except Exception:
        return '不是合法 JSON（需形如 [2,"id","Action",{}]，占位符会在发送前替换）'
    if not (isinstance(parsed, list) and len(parsed) >= 3 and parsed[0] == 2
            and isinstance(parsed[1], str) and parsed[1].strip()
            and isinstance(parsed[2], str) and parsed[2].strip()
            and isinstance(parsed[3] if len(parsed) > 3 else {}, dict)):
        return '不是 OCPP CALL 帧（需形如 [2,"id","Action",{}]）'
    return None


def _get(case, key: str, default=""):
    if isinstance(case, dict):
        return case.get(key, default)
    return getattr(case, key, default)


def _frame_meta(frame: str) -> tuple[str, str]:
    m = FRAME_RE.search(frame or "")
    return (m.group(1), m.group(2)) if m else ("", "")


def frame_lines(text: str) -> list[str]:
    return [ln.strip() for ln in (text or "").splitlines() if ln.strip().startswith("[")]


def _key_variants(key: str) -> list[str]:
    snake = re.sub(r"([A-Z])", lambda m: "_" + m.group(1).lower(), key)
    camel = re.sub(r"_([a-z])", lambda m: m.group(1).upper(), key)
    return list(dict.fromkeys([key, snake, camel]))


def payload_matches(payload: Any, match: dict[str, Any] | None) -> bool:
    """match 的匹配语义。

    - 标量：按字符串比较（"1" 与 1 视为相同）
    - 对象/数组：按 JSON 相等比较
    - `{"$in": [...]}`：取值必须是其中之一。协议允许多种合法应答时用它
      （例：Reset 的应答只能是 Accepted/Rejected，两者都合规，断言集合而不是某一个）

    用例写 connectorId，服务端 payload 可能是 connector_id，两种都认。
    """
    if not match:
        return True
    if not isinstance(payload, dict):
        return False
    if match == {"$any": True}:
        # 只要求“收到该消息”，不约束内容（例：Heartbeat 的 payload 按协议就是空的）
        return True
    return _object_matches(payload, match)


def _object_matches(got: dict, want: dict) -> bool:
    """对象按“子集”匹配：want 里写的字段都要在 got 里出现且匹配，got 可以多字段。

    顶层一直是这个语义；嵌套对象现在也一致（之前按 JSON 全等，想让设备
    少返回一个可选字段就会假失败）。
    """
    for key, want_value in want.items():
        found, got_value = False, None
        for candidate in _key_variants(key):
            if candidate in got:
                found, got_value = True, got[candidate]
                break
        if not found:
            return False
        if not _value_matches(got_value, want_value):
            return False
    return True


def _value_matches(got: Any, want: Any) -> bool:
    if isinstance(want, dict) and set(want) == {"$in"}:
        options = want["$in"]
        if not isinstance(options, list) or not options:
            return False
        for option in options:
            if isinstance(option, (dict, list)):
                if got == option:
                    return True
            elif str(got) == str(option):
                return True
        return False
    if isinstance(want, dict) and set(want) == {"$exists"}:
        # 必填字段是否存在（协议规定必须有、但取值由设备决定时用）
        return (got is not None) == bool(want["$exists"])
    if isinstance(want, dict) and set(want) == {"$elem"}:
        # 数组里至少有一个元素满足该子集（2.0.1 的 getVariableResult / setVariableResult 这类
        # 由设备逐条填的元素，整体相等没法断）
        if not isinstance(got, list):
            return False
        return any(isinstance(el, dict) and _object_matches(el, want["$elem"]) for el in got)
    if isinstance(want, dict):
        return isinstance(got, dict) and _object_matches(got, want)
    if isinstance(want, list):
        return got == want
    return str(got) == str(want)


def precondition_problem(plan: dict, connectors) -> str | None:
    """连接器状态是否满足 plan.require；满足或无法判定时返回 None。

    connectors 里的每项可以是 ORM 对象或 dict（需有 connector_id / status）。
    状态未知（没收到 StatusNotification）时不拦，避免误伤。
    """
    req = (plan or {}).get("require")
    if not req:
        return None
    allowed = req.get("status") or []
    want_cid = req.get("connector_id")

    def field(c, name, default=None):
        return c.get(name, default) if isinstance(c, dict) else getattr(c, name, default)

    targets = [c for c in connectors
               if want_cid is None or field(c, "connector_id") == want_cid]
    known = [c for c in targets if field(c, "status")]
    if not known:
        return None
    if any(field(c, "status") in allowed for c in known):
        return None
    actual = "、".join(f"{field(c, 'connector_id')} 号枪 {field(c, 'status')}" for c in known)
    return f"前置条件不满足：{actual}，用例要求 {'/'.join(allowed)}"


# ==================== 结构化步骤编译 ====================

def _compile_step(raw: dict, index: int) -> StepDef:
    if not isinstance(raw, dict):
        raise StepDefError(f"步骤 {index}: 不是对象")
    s = dict(raw)
    no = s.get("no") or index
    tag = f"步骤 {no}"
    frame = str(s.get("frame") or "").strip()
    s["frame"] = frame

    if frame:
        # 步骤里写的是完整 CALL 帧；不是的话执行时会把垃圾字节直接发给充电桩，
        # 导入期就拦下来（skill 生成、xlsx 导入共用这一处校验）
        problem = frame_problem(frame)
        if problem:
            raise StepDefError(f"{tag}: frame {problem}")

    kind = str(s.get("kind") or "").upper()
    if kind not in ("A", "B", "C"):
        raise StepDefError(f"{tag}: kind 必须显式声明为 A/B/C")
    s["kind"] = kind

    adv = s.get("advance_on")
    if adv not in ("conf", "interval", "request"):
        raise StepDefError(f"{tag}: advance_on 必须是 conf/interval/request")
    if kind in ("B", "C") and adv != "request":
        raise StepDefError(f"{tag}: {kind} 类的 advance_on 必须是 request")
    if kind == "A" and adv == "request":
        raise StepDefError(f"{tag}: A 类不能使用 advance_on=request（请用 B/C）")

    interval = s.get("interval")
    if interval is not None:
        if not isinstance(interval, dict):
            raise StepDefError(f"{tag}: interval 需为对象")
        if kind == "C":
            raise StepDefError(f"{tag}: C 类不受间隔控制，请去掉 interval")

    await_raw = s.get("await")
    if kind == "B" and not frame:
        raise StepDefError(f"{tag}: B 类必须先发送 frame")
    if kind in ("B", "C") and not await_raw:
        raise StepDefError(f"{tag}: {kind} 类必须声明 await（action + match）")
    if kind == "C" and frame:
        raise StepDefError(f"{tag}: C 类由桩主动发起，不能带 frame")
    if kind == "A" and await_raw:
        raise StepDefError(f"{tag}: A 类不能声明 await（需要等待请用 B/C）")

    match = s.get("match")
    if match is not None:
        if not isinstance(match, dict) or not match:
            raise StepDefError(f'{tag}: match 需为非空对象，如 {{"status": "Accepted"}}')
        if not frame or not (kind == "B" or adv == "conf"):
            raise StepDefError(f"{tag}: 只有等待应答的步骤（B 类或 advance_on=conf）才能声明 match")
        for field, want in match.items():
            if isinstance(want, dict) and set(want) == {"$in"}:
                options = want["$in"]
                if not isinstance(options, list) or not options:
                    raise StepDefError(
                        f'{tag}: match.{field} 的 $in 需要非空数组，如 {{"$in": ["Accepted", "Rejected"]}}')
        s["match"] = dict(match)

    if s.get("deviations") is not None:
        if not isinstance(s["deviations"], list):
            raise StepDefError(f"{tag}: deviations 需为数组")
        for i, dev in enumerate(s["deviations"], 1):
            if not isinstance(dev, dict) or not str(dev.get("field") or "").strip():
                raise StepDefError(f"{tag}: deviations 第 {i} 项缺少 field")
            if not str(dev.get("basis") or "").strip():
                # 没有依据的放宽等于把缺陷洗白，直接拒绝
                raise StepDefError(f"{tag}: deviations 第 {i} 项缺少 basis（规范条款或实测依据）")

    try:
        step = StepDef.model_validate(s)
    except ValidationError as e:
        first = e.errors()[0]
        loc = ".".join(str(x) for x in first.get("loc", ()))
        raise StepDefError(f"{tag}: {loc} {first.get('msg')}") from e

    if not step.stage:
        step.stage = "assert"
    if step.no == 0:
        step.no = index
    mid, action = _frame_meta(step.frame)
    step.message_id, step.action = mid, action
    if not step.text:
        step.text = f"发送 {action}" if action else f"步骤 {index}"
    return step


def _compile_structured(data: dict, case_id: str) -> tuple[list[StepDef], dict]:
    if not isinstance(data, dict) or not isinstance(data.get("steps"), list) or not data["steps"]:
        raise StepDefError('步骤定义需为 {"steps": [...]} 且非空')
    setup_on_fail = data.get("setup_on_fail")
    if setup_on_fail not in (None, "abort", "skip"):
        raise StepDefError("setup_on_fail 只能是 abort/skip")
    budget = data.get("budget_seconds")
    if budget is not None and (not isinstance(budget, (int, float)) or budget <= 0):
        raise StepDefError("budget_seconds 需为正数或 null")
    conf_timeout = data.get("conf_timeout")
    if conf_timeout is not None and (not isinstance(conf_timeout, (int, float)) or conf_timeout < 0):
        raise StepDefError("conf_timeout 需为非负数或 null")

    profile = data.get("profile")
    if profile is not None and not isinstance(profile, str):
        raise StepDefError("profile 需为字符串（设备档案标签）")
    profile = (profile or "").strip()
    if len(profile) > 64:
        raise StepDefError("profile 不能超过 64 个字符")

    cleanup = data.get("cleanup") or []
    if not isinstance(cleanup, list):
        raise StepDefError("cleanup 需为数组（每项一条 CALL 报文）")
    for i, frame in enumerate(cleanup, 1):
        if not isinstance(frame, str) or not frame.strip():
            raise StepDefError(f"cleanup 第 {i} 条为空")
        problem = frame_problem(frame)
        if problem:
            raise StepDefError(f"cleanup 第 {i} 条 frame {problem}：{frame[:40]}")

    require = data.get("require")
    if require is not None:
        try:
            require = Requirement.model_validate(require).model_dump()
        except ValidationError as e:
            first = e.errors()[0]
            raise StepDefError(f"require {first.get('msg')}") from e

    steps = [_compile_step(raw, i) for i, raw in enumerate(data["steps"], 1)]
    return steps, {
        "budget_seconds": budget,
        "setup_on_fail": setup_on_fail or "abort",
        "conf_timeout": float(conf_timeout) if conf_timeout is not None else DEFAULT_CONF_TIMEOUT,
        **({"profile": profile} if profile else {}),
        **({"require": require} if require else {}),
        **({"cleanup": [f.strip() for f in cleanup]} if cleanup else {}),
    }


# ==================== 旧格式编译（v1 → v2） ====================

STEP_RULES = [
    (re.compile(r"准备报文"), None, True),
    (re.compile(r"查询|复核|核对|确认|对比|读取|查看|观察"), re.compile(r"^(Get|Read|Diagnostics)"), False),
    (re.compile(r"清除|取消|删除"), re.compile(r"^(Clear|Cancel|Delete)"), False),
    (re.compile(r"下发|发送|设置|设定|重发|再发|更新|预约|解锁|重置|重启"),
     re.compile(r"^(Set|Change|Remote|Reserve|Unlock|Reset|Trigger)"), False),
]
ACTION_HINT = re.compile(r"下发|发送|查询|清除|复核|获取|读取|重发|再发|再次下发|更新")


def parse_step_text(text: str) -> list[str]:
    t = (text or "").strip()
    if not t:
        return []
    parts, last_end = [], None
    for m in re.finditer(r"(\d{1,2})\s*[)）.、]", t):
        if last_end is not None:
            parts.append(t[last_end:m.start()])
        last_end = m.end()
    if last_end is not None:
        parts.append(t[last_end:])
    raw = parts if last_end is not None else t.splitlines()
    out = [p.strip(" ；;。\t") for p in raw if p.strip(" ；;。\t")]
    return out or [t]


def _legacy_steps(case) -> list[StepDef]:
    steps: list[StepDef] = []
    no = 0

    # 准备报文 → setup 阶段（与正式步骤共用同一状态机）
    for i, frame in enumerate(frame_lines(_get(case, "prepare_message", "")), 1):
        no += 1
        _, action = _frame_meta(frame)
        steps.append(StepDef(no=no, stage="setup", text=f"准备报文 {i}" + (f"（{action}）" if action else ""),
                             kind="A", advance_on="conf", frame=frame,
                             conf_timeout=DEFAULT_CONF_TIMEOUT, on_timeout="fail",
                             action=action, message_id=_frame_meta(frame)[0]))

    frames = [(f, _frame_meta(f)) for f in frame_lines(_get(case, "message", ""))]
    used = [False] * len(frames)

    def take(pattern):
        for idx, (f, (_, act)) in enumerate(frames):
            if not used[idx] and (pattern is None or pattern.search(act)):
                used[idx] = True
                return f
        return ""

    for text in parse_step_text(_get(case, "steps", "")):
        no += 1
        rule = next((r for r in STEP_RULES if r[0].search(text)), None)
        frame = ""
        if rule and rule[2]:
            frame = ""
        elif rule:
            frame = take(rule[1])
        elif ACTION_HINT.search(text):
            frame = take(None)
        mid, action = _frame_meta(frame)
        steps.append(StepDef(no=no, stage="assert", text=text, kind="A", advance_on="conf",
                             frame=frame, conf_timeout=DEFAULT_CONF_TIMEOUT, on_timeout="fail",
                             action=action, message_id=mid))

    for idx, (f, (mid, action)) in enumerate(frames):
        if not used[idx]:
            no += 1
            steps.append(StepDef(no=no, stage="assert", text=f"发送报文 {idx + 1}", kind="A",
                                 advance_on="conf", frame=f, conf_timeout=DEFAULT_CONF_TIMEOUT,
                                 on_timeout="fail", action=action, message_id=mid))
    return steps


# ==================== 对外接口 ====================

def compile_case(case, hard_cap_seconds: float = 300) -> dict:
    """TestCase/dict → 编译后的 plan（下发给前端，也用于服务端复核）"""
    case_id = str(_get(case, "case_id", "") or "")
    case_name = str(_get(case, "case_name", "") or _get(case, "name", "") or "")
    wait_seconds = int(_get(case, "wait_seconds", 0) or 0)
    raw_defs = str(_get(case, "step_defs", "") or "").strip()

    if raw_defs:
        try:
            data = json.loads(raw_defs)
        except Exception as e:
            raise StepDefError(f"步骤定义 JSON 无效：{e}")
        ver = data.get("schema_version") if isinstance(data, dict) else None
        if ver is not None:
            try:
                ver = int(ver)
            except (TypeError, ValueError):
                raise StepDefError(f"schema_version 非法：{ver}")
            if ver > SCHEMA_VERSION:
                raise StepDefError(
                    f"步骤定义版本 {ver} 高于当前支持的 {SCHEMA_VERSION}，请升级服务端")
        steps, cfg = _compile_structured(data, case_id)
    else:
        steps = _legacy_steps(case)
        if not steps:
            raise StepDefError("用例既没有步骤定义，也没有可解析的报文/步骤")
        cfg = {"budget_seconds": None, "setup_on_fail": "abort", "conf_timeout": DEFAULT_CONF_TIMEOUT}

    plan = CasePlan(case_id=case_id, case_name=case_name,
                    hard_cap_seconds=max(1, float(hard_cap_seconds or 300)),
                    wait_seconds=max(0, wait_seconds), steps=steps, **cfg)
    return plan.model_dump(by_alias=True)


def plan_deviations(plan_json: str) -> list[dict]:
    """从 plan 快照里取出差异白名单（供运行结果与页面审计）"""
    try:
        plan = json.loads(plan_json or "")
    except Exception:
        return []
    out = []
    for step in (plan or {}).get("steps") or []:
        for dev in step.get("deviations") or []:
            if isinstance(dev, dict):
                out.append({"step": step.get("no"),
                            "action": step.get("action") or "", **dev})
    return out


def validate_step_defs(raw) -> list[str]:
    """导入/生成时的校验，返回中文错误列表（空表示通过）"""
    if raw in (None, ""):
        return []
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except Exception as e:
            return [f"JSON 无效：{e}"]
    if not isinstance(data, dict) or not isinstance(data.get("steps"), list) or not data["steps"]:
        return ['需为 {"steps": [...]} 且非空']
    errors: list[str] = []
    ver = data.get("schema_version")
    if ver is not None:
        try:
            if int(ver) > SCHEMA_VERSION:
                errors.append(f"schema_version {ver} 高于当前支持的 {SCHEMA_VERSION}")
        except (TypeError, ValueError):
            errors.append(f"schema_version 非法：{ver}")
    if data.get("setup_on_fail") not in (None, "abort", "skip"):
        errors.append("setup_on_fail 只能是 abort/skip")
    budget = data.get("budget_seconds")
    if budget is not None and (not isinstance(budget, (int, float)) or budget <= 0):
        errors.append("budget_seconds 需为正数或 null")
    profile = data.get("profile")
    if profile is not None:
        if not isinstance(profile, str):
            errors.append("profile 需为字符串（设备档案标签）")
        elif len(profile.strip()) > 64:
            errors.append("profile 不能超过 64 个字符")
    cleanup = data.get("cleanup")
    if cleanup is not None:
        if not isinstance(cleanup, list):
            errors.append("cleanup 需为数组（每项一条 CALL 报文）")
        else:
            for i, frame in enumerate(cleanup, 1):
                if not isinstance(frame, str) or frame_problem(frame):
                    errors.append(f"cleanup 第 {i} 条不是合法 CALL 帧")
    if data.get("require") is not None:
        try:
            Requirement.model_validate(data["require"])
        except ValidationError as e:
            errors.append(f"require {e.errors()[0].get('msg')}")
    for i, step in enumerate(data["steps"], 1):
        try:
            _compile_step(step, i)
        except StepDefError as e:
            errors.append(str(e))
    return errors

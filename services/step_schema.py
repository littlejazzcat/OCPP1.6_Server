"""测试用例步骤定义 schema（v3）——推进语义的唯一来源。

v3 把一步拆成两件事：

- `do[]`：要发什么（source / frame / interval）
- `wait[]`：要等什么（reply_to 等应答、action 等主动上报、expect 缺席、count 次数）

不再有 A/B/C 与 advance_on。旧版（kind/advance_on）只能经 `upgrade_v2()`
一次性迁移成 v3，运行时不认旧格式。

- `compile_case()`：把 TestCase（或等价的 dict）编译成下发给前端/复核的 plan。
- `validate_step_defs()`：导入/skill 生成时共用同一套校验。
- `payload_matches()`：报文匹配语义，服务端复核与前端解释共用。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

SCHEMA_VERSION = 3
DEFAULT_CONF_TIMEOUT = 10.0
# 当前只接入了 OCPP 数据源；CAN / JLink 适配器接入时在这里放开
SUPPORTED_SOURCES = ("ocpp",)

FRAME_RE = re.compile(r'\[\s*2\s*,\s*"([^"]*)"\s*,\s*"([^"]+)"')


class StepDefError(ValueError):
    """步骤定义不合法（对外展示中文原因）"""


# ==================== 模型 ====================

class Interval(BaseModel):
    mode: Literal["static", "dynamic"] = "static"
    seconds: float = Field(ge=0)


class StepAction(BaseModel):
    """要发出去的东西。OCPP 是一条完整 CALL 帧；CAN 将来是 params。"""
    model_config = ConfigDict(populate_by_name=True)

    source: str = "ocpp"
    frame: str = ""
    params: dict[str, Any] | None = None
    interval: Interval | None = None


class StepWait(BaseModel):
    """要等的东西。

    - `reply_to=i`：等 `do[i]` 那条请求的应答（CALLRESULT/CALLERROR）
    - 否则按 `action` + `match` 等对方主动上报
    - `expect=absent`：在 `timeout` 窗口内**不应**出现匹配报文
    - `count=N`：按顺序等到 N 条匹配报文
    """
    model_config = ConfigDict(populate_by_name=True)

    source: str = "ocpp"
    reply_to: int | None = None
    action: str = ""
    match: dict[str, Any] = Field(default_factory=dict)
    timeout: float | None = Field(default=None, ge=0)
    on_timeout: Literal["fail", "continue", "abort"] = "fail"
    expect: Literal["present", "absent"] = "present"
    count: int = Field(default=1, ge=1)


class StepDef(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    no: int = 0
    stage: Literal["setup", "assert"] = "assert"
    text: str = ""
    # 该步需要人工操作时的提示（插枪 / 刷卡 / 拔枪），等待期间展示给测试者
    manual: str = ""
    # do 是 Python 关键字，字段用 do_，对外 JSON 仍是 "do"
    do_: list[StepAction] = Field(default_factory=list, alias="do")
    wait: list[StepWait] = Field(default_factory=list)
    # wait 索引必须按此顺序命中（不写则不约束顺序）
    order: list[int] | None = None
    # 差异白名单：生成期按设备档案收窄断言时写入（field/from/to/basis）
    deviations: list[dict[str, Any]] | None = None

    # 编译期计算，供前端/复核直接使用（取 do[0] 的帧）
    action: str = ""
    message_id: str = ""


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
    # reply_to 未声明 timeout 时的默认应答超时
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


# ==================== 结构化步骤编译（v3） ====================

def _check_match(tag: str, match: Any) -> dict[str, Any]:
    if match in (None, {}):
        return {}
    if not isinstance(match, dict):
        raise StepDefError(f"{tag}: match 需为对象，如 {{\"status\": \"Accepted\"}}")
    for key, want in match.items():
        if isinstance(want, dict) and set(want) == {"$in"}:
            options = want["$in"]
            if not isinstance(options, list) or not options:
                raise StepDefError(
                    f'{tag}: match.{key} 的 $in 需要非空数组，如 {{"$in": ["Accepted", "Rejected"]}}')
    return dict(match)


def _compile_action(raw: Any, tag: str, index: int) -> StepAction:
    if not isinstance(raw, dict):
        raise StepDefError(f"{tag}: do 第 {index} 项不是对象")
    item = dict(raw)
    source = str(item.get("source") or "ocpp").strip()
    if source not in SUPPORTED_SOURCES:
        raise StepDefError(f"{tag}: 数据源 {source} 尚未接入（当前只支持 {'/'.join(SUPPORTED_SOURCES)}）")
    item["source"] = source

    frame = str(item.get("frame") or "").strip()
    item["frame"] = frame
    if source == "ocpp":
        if not frame:
            raise StepDefError(f"{tag}: do 第 {index} 项缺少 frame")
        problem = frame_problem(frame)
        if problem:
            raise StepDefError(f"{tag}: do 第 {index} 项 frame {problem}")

    interval = item.get("interval")
    if interval is not None and not isinstance(interval, dict):
        raise StepDefError(f"{tag}: do 第 {index} 项 interval 需为对象")

    try:
        return StepAction.model_validate(item)
    except ValidationError as e:
        first = e.errors()[0]
        loc = ".".join(str(x) for x in first.get("loc", ()))
        raise StepDefError(f"{tag}: do 第 {index} 项 {loc} {first.get('msg')}") from e


def _compile_wait(raw: Any, tag: str, index: int, do_count: int,
                  do_actions: list[StepAction]) -> StepWait:
    if not isinstance(raw, dict):
        raise StepDefError(f"{tag}: wait 第 {index} 项不是对象")
    item = dict(raw)
    source = str(item.get("source") or "ocpp").strip()
    if source not in SUPPORTED_SOURCES:
        raise StepDefError(f"{tag}: 数据源 {source} 尚未接入（当前只支持 {'/'.join(SUPPORTED_SOURCES)}）")
    item["source"] = source

    reply_to = item.get("reply_to")
    if reply_to is not None:
        try:
            reply_to = int(reply_to)
        except (TypeError, ValueError):
            raise StepDefError(f"{tag}: wait 第 {index} 项 reply_to 需为整数")
        if not 0 <= reply_to < do_count:
            raise StepDefError(
                f"{tag}: wait 第 {index} 项 reply_to={reply_to} 超出 do 范围（共 {do_count} 项）")
        if not do_actions[reply_to].frame:
            raise StepDefError(f"{tag}: wait 第 {index} 项 reply_to 指向的发送项没有 frame")
        item["reply_to"] = reply_to
    else:
        action = str(item.get("action") or "").strip()
        if source == "ocpp" and not action:
            raise StepDefError(f"{tag}: wait 第 {index} 项需要 reply_to 或 action")
        item["action"] = action

    item["match"] = _check_match(tag, item.get("match"))

    expect = str(item.get("expect") or "present").strip().lower()
    if expect not in ("present", "absent"):
        raise StepDefError(f"{tag}: wait 第 {index} 项 expect 只能是 present/absent")
    item["expect"] = expect

    try:
        count = int(item.get("count") or 1)
    except (TypeError, ValueError):
        raise StepDefError(f"{tag}: wait 第 {index} 项 count 需为整数")
    if count < 1:
        raise StepDefError(f"{tag}: wait 第 {index} 项 count 至少为 1")
    if expect == "absent" and count != 1:
        raise StepDefError(f"{tag}: wait 第 {index} 项 expect=absent 时 count 只能为 1")
    item["count"] = count

    timeout = item.get("timeout")
    if timeout is not None:
        try:
            timeout = float(timeout)
        except (TypeError, ValueError):
            raise StepDefError(f"{tag}: wait 第 {index} 项 timeout 需为数字")
        if timeout < 0:
            raise StepDefError(f"{tag}: wait 第 {index} 项 timeout 不能为负")
        item["timeout"] = timeout

    try:
        return StepWait.model_validate(item)
    except ValidationError as e:
        first = e.errors()[0]
        loc = ".".join(str(x) for x in first.get("loc", ()))
        raise StepDefError(f"{tag}: wait 第 {index} 项 {loc} {first.get('msg')}") from e


def _compile_step(raw: dict, index: int) -> StepDef:
    if not isinstance(raw, dict):
        raise StepDefError(f"步骤 {index}: 不是对象")
    s = dict(raw)
    no = s.get("no") or index
    tag = f"步骤 {no}"

    do_raw = s.pop("do", None) or []
    if not isinstance(do_raw, list):
        raise StepDefError(f"{tag}: do 需为数组")
    wait_raw = s.get("wait") or []
    if not isinstance(wait_raw, list):
        raise StepDefError(f"{tag}: wait 需为数组")

    actions = [_compile_action(a, tag, i) for i, a in enumerate(do_raw, 1)]
    waits = [_compile_wait(w, tag, i, len(actions), actions)
             for i, w in enumerate(wait_raw, 1)]

    order = s.get("order")
    if order is not None:
        if not isinstance(order, list) or not order:
            raise StepDefError(f"{tag}: order 需为非空数组（wait 下标）")
        seen = set()
        for pos in order:
            try:
                pos = int(pos)
            except (TypeError, ValueError):
                raise StepDefError(f"{tag}: order 含非整数")
            if not 0 <= pos < len(waits):
                raise StepDefError(f"{tag}: order 下标 {pos} 超出 wait 范围（共 {len(waits)} 项）")
            if pos in seen:
                raise StepDefError(f"{tag}: order 下标 {pos} 重复")
            seen.add(pos)

    if s.get("deviations") is not None:
        if not isinstance(s["deviations"], list):
            raise StepDefError(f"{tag}: deviations 需为数组")
        for i, dev in enumerate(s["deviations"], 1):
            if not isinstance(dev, dict) or not str(dev.get("field") or "").strip():
                raise StepDefError(f"{tag}: deviations 第 {i} 项缺少 field")
            if not str(dev.get("basis") or "").strip():
                # 没有依据的放宽等于把缺陷洗白，直接拒绝
                raise StepDefError(f"{tag}: deviations 第 {i} 项缺少 basis（规范条款或实测依据）")

    s["do"] = [a.model_dump(by_alias=True) for a in actions]
    s["wait"] = [w.model_dump(by_alias=True) for w in waits]

    try:
        step = StepDef.model_validate(s)
    except ValidationError as e:
        first = e.errors()[0]
        loc = ".".join(str(x) for x in first.get("loc", ()))
        raise StepDefError(f"{tag}: {loc} {first.get('msg')}") from e

    step.no = step.no or index
    if step.do_:
        mid, action = _frame_meta(step.do_[0].frame)
        step.message_id, step.action = mid, action
    if not step.text:
        step.text = f"发送 {step.action}" if step.action else f"步骤 {index}"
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


# ==================== 旧格式（v2：A/B/C）一次性迁移 ====================
# 只给数据库迁移和 spec 转换脚本用；运行时永远不调用。
# 迁移完成后这一段可以整体删除。

def upgrade_v2(data: dict) -> dict:
    """把 schema v2（kind/advance_on）的步骤定义改写成 v3（do/wait）。"""
    if not isinstance(data, dict) or not isinstance(data.get("steps"), list):
        return data
    out = {k: v for k, v in data.items() if k != "steps"}
    out["schema_version"] = SCHEMA_VERSION

    def upgraded_step(s: dict) -> dict:
        if not isinstance(s, dict):
            return s
        # 已经是 v3 的步骤原样返回（防止对已迁移数据重复套用、把 do/wait 清空）
        if "kind" not in s and "advance_on" not in s:
            return s
        kind = str(s.get("kind") or "").upper()
        adv = str(s.get("advance_on") or "")
        frame = str(s.get("frame") or "").strip()
        interval = s.get("interval")
        await_spec = s.get("await") if isinstance(s.get("await"), dict) else None

        result = {k: v for k, v in s.items()
                  if k not in ("kind", "advance_on", "frame", "interval", "conf_timeout",
                               "on_timeout", "match", "await")}
        result["no"] = s.get("no")
        result["stage"] = s.get("stage") or "assert"
        result["text"] = s.get("text") or ""
        if s.get("manual"):
            result["manual"] = s["manual"]
        if s.get("deviations"):
            result["deviations"] = s["deviations"]

        do = []
        if frame:
            item = {"source": "ocpp", "frame": frame}
            if interval:
                item["interval"] = interval
            do.append(item)

        wait = []
        need_conf = bool(frame) and kind in ("A", "B") and (adv == "conf" or kind == "B")
        if need_conf:
            w = {"source": "ocpp", "reply_to": 0}
            if s.get("match"):
                w["match"] = s["match"]
            if s.get("conf_timeout") is not None:
                w["timeout"] = s["conf_timeout"]
            w["on_timeout"] = s.get("on_timeout") or "fail"
            wait.append(w)
        if await_spec:
            w = {"source": "ocpp", "action": await_spec.get("action") or "",
                 "match": await_spec.get("match") or {},
                 "on_timeout": await_spec.get("on_timeout") or "fail"}
            if await_spec.get("timeout") is not None:
                w["timeout"] = await_spec["timeout"]
            wait.append(w)

        result["do"] = do
        result["wait"] = wait
        return result

    out["steps"] = [upgraded_step(s) for s in data["steps"]]
    return out


# ==================== 对外接口 ====================

def _is_v2(data: dict) -> bool:
    if not isinstance(data, dict):
        return False
    try:
        ver = data.get("schema_version")
        if ver is not None and int(ver) <= 2:
            return True
    except (TypeError, ValueError):
        return True
    for step in data.get("steps") or []:
        if isinstance(step, dict) and ("kind" in step or "advance_on" in step):
            return True
    return False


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
        if _is_v2(data):
            raise StepDefError(
                "步骤定义是旧版（A/B/C），本版本只支持 v3（do/wait），请用新版模板重新生成")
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
        raise StepDefError(
            "用例缺少步骤定义（v3 必填）：请在「步骤定义(JSON)」列声明 do/wait；"
            "只有下发报文和文字描述不再被推断执行")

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
    if _is_v2(data):
        return ["步骤定义是旧版（A/B/C），本版本只支持 v3（do/wait），请用新版模板重新生成"]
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

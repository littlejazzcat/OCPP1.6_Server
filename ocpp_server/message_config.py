"""下行报文构成配置 —— Messages 标签页运行时修改

配置结构：{action: {field: {"present": bool, "value": Any, "value_present": bool}}}
- present:       字段是否出现在报文中（false = 整体省略）
- value:         字段值（枚举存 label 字符串，JSON 类型存 JSON 字符串）
- value_present: 值是否输出（false = 输出 null，ocpp 库会剥 None，因此走裸发）

与 handler_config 一致：内存级，重启还原默认。
"""

import json
import re
from typing import Any, Optional

from ocpp.charge_point import snake_to_camel_case
from ocpp.v16.enums import (
    AuthorizationStatus,
    AvailabilityType,
    ChargingProfilePurposeType,
    ChargingRateUnitType,
    MessageTrigger,
    RegistrationStatus,
    ResetType,
    UpdateType,
)

# ==================== 字段定义表 ====================
# type: string / integer / enum / datetime / json
# options: 枚举 label → ocpp 枚举实例

FIELD_DEFS: dict[str, dict[str, dict]] = {
    "Reset": {
        "type": {"type": "enum", "required": True,
                 "options": {"Hard": ResetType.hard, "Soft": ResetType.soft}},
    },
    "RemoteStartTransaction": {
        "id_tag": {"type": "string", "required": True},
        "connector_id": {"type": "integer", "required": False},
        "charging_profile": {"type": "json", "required": False},
    },
    "RemoteStopTransaction": {
        "transaction_id": {"type": "integer", "required": True},
    },
    "ChangeConfiguration": {
        "key": {"type": "string", "required": True},
        "value": {"type": "string", "required": True},
    },
    "GetConfiguration": {
        "key": {"type": "json", "required": False},
    },
    "ClearCache": {},
    "UnlockConnector": {
        "connector_id": {"type": "integer", "required": True},
    },
    "ChangeAvailability": {
        "connector_id": {"type": "integer", "required": True},
        "type": {"type": "enum", "required": True,
                 "options": {"Inoperative": AvailabilityType.inoperative,
                             "Operative": AvailabilityType.operative}},
    },
    "TriggerMessage": {
        "requested_message": {"type": "enum", "required": True,
                             "options": {
                                 "BootNotification": MessageTrigger.boot_notification,
                                 "DiagnosticsStatusNotification": MessageTrigger.diagnostics_status_notification,
                                 "FirmwareStatusNotification": MessageTrigger.firmware_status_notification,
                                 "Heartbeat": MessageTrigger.heartbeat,
                                 "MeterValues": MessageTrigger.meter_values,
                                 "StatusNotification": MessageTrigger.status_notification,
                                 # 1.6J 的 MessageTrigger 还有这两个（设备不支持时回 NotImplemented，
                                 # 但协议层面允许下发，下拉里不能缺）
                                 "LogStatusNotification": MessageTrigger.log_status_notification,
                                 "SignChargePointCertificate": MessageTrigger.sign_charge_point_certificate,
                             }},
        "connector_id": {"type": "integer", "required": False},
    },
    "UpdateFirmware": {
        "location": {"type": "string", "required": True},
        "retrieve_date": {"type": "datetime", "required": True},
        "retries": {"type": "integer", "required": False},
        "retry_interval": {"type": "integer", "required": False},
    },
    "GetDiagnostics": {
        "location": {"type": "string", "required": True},
        "retries": {"type": "integer", "required": False},
        "retry_interval": {"type": "integer", "required": False},
        "start_time": {"type": "datetime", "required": False},
        "stop_time": {"type": "datetime", "required": False},
    },
    "SetChargingProfile": {
        "connector_id": {"type": "integer", "required": True},
        "cs_charging_profiles": {"type": "json", "required": True},
    },
    "ClearChargingProfile": {
        "id": {"type": "integer", "required": False},
        "connector_id": {"type": "integer", "required": False},
        "charging_profile_purpose": {"type": "enum", "required": False,
                                     "options": {
                                         "ChargePointMaxProfile": ChargingProfilePurposeType.charge_point_max_profile,
                                         "TxDefaultProfile": ChargingProfilePurposeType.tx_default_profile,
                                         "TxProfile": ChargingProfilePurposeType.tx_profile,
                                     }},
        "stack_level": {"type": "integer", "required": False},
    },
    "GetCompositeSchedule": {
        "connector_id": {"type": "integer", "required": True},
        "duration": {"type": "integer", "required": True},
        "charging_rate_unit": {"type": "enum", "required": False,
                               "options": {"A": ChargingRateUnitType.amps, "W": ChargingRateUnitType.watts}},
    },
    "GetLocalListVersion": {},
    "SendLocalList": {
        "list_version": {"type": "integer", "required": True},
        "update_type": {"type": "enum", "required": True,
                        "options": {"Full": UpdateType.full, "Differential": UpdateType.differential}},
        "local_authorization_list": {"type": "json", "required": False},
    },
    "CancelReservation": {
        "reservation_id": {"type": "integer", "required": True},
    },
    "ReserveNow": {
        "connector_id": {"type": "integer", "required": True},
        "expiry_date": {"type": "datetime", "required": True},
        "id_tag": {"type": "string", "required": True},
        "reservation_id": {"type": "integer", "required": False},
        "parent_id_tag": {"type": "string", "required": False},
    },
    "DataTransfer": {
        "vendor_id": {"type": "string", "required": True},
        "message_id": {"type": "string", "required": False},
        "data": {"type": "string", "required": False},
    },
}

# ==================== 默认值（与现有 send 方法行为对齐） ====================
_DEFAULTS: dict[str, dict[str, Any]] = {
    "Reset": {"type": "Soft"},
    "RemoteStartTransaction": {"id_tag": "TEST001", "connector_id": 1},
    "RemoteStopTransaction": {"transaction_id": 0},
    "ChangeConfiguration": {"key": "HeartbeatInterval", "value": "120"},
    "UnlockConnector": {"connector_id": 1},
    "ChangeAvailability": {"connector_id": 1, "type": "Operative"},
    "TriggerMessage": {"requested_message": "Heartbeat"},
    "UpdateFirmware": {"location": "", "retrieve_date": "", "retries": 1, "retry_interval": 60},
    "GetDiagnostics": {"location": "", "retries": 1, "retry_interval": 60},
    "SetChargingProfile": {"connector_id": 1, "cs_charging_profiles": "{}"},
    "GetCompositeSchedule": {"connector_id": 1, "duration": 3600, "charging_rate_unit": "A"},
    "SendLocalList": {"list_version": 1, "update_type": "Full"},
    "CancelReservation": {"reservation_id": 0},
    "ReserveNow": {"connector_id": 1, "expiry_date": "", "id_tag": "TEST001"},
    "DataTransfer": {"vendor_id": "SINO"},
}


def _f(value, present=True, value_present=True) -> dict:
    return {"present": present, "value": value, "value_present": value_present}


def _build_default_configs() -> dict:
    """按字段定义表 + 默认值生成初始配置"""
    configs: dict[str, dict[str, dict]] = {}
    for action, fields in FIELD_DEFS.items():
        cfg: dict[str, dict] = {}
        for name, fdef in fields.items():
            if name in _DEFAULTS.get(action, {}):
                cfg[name] = _f(_DEFAULTS[action][name])
            elif fdef.get("required"):
                cfg[name] = _f("")
            else:
                # 可选字段默认不出现
                cfg[name] = _f("", present=False)
        configs[action] = cfg
    return configs


# 运行时配置（内存级）
_configs: dict[str, dict[str, dict]] = _build_default_configs()

# 自定义字段（按添加顺序保存，键名原样发送）
_custom_fields: dict[str, list[dict]] = {}
_custom_reply_fields: dict[str, list[dict]] = {}

# violation_check 开关：{action: True} = 跳过该入站 CALL 的 schema 校验，直接应答
_reply_skip_validation: dict[str, bool] = {}


def get_skip_validation(action: str) -> bool:
    """该应答对应入站 CALL 是否跳过 schema 校验"""
    return _reply_skip_validation.get(action, False)


def set_skip_validation(action: str, enabled: bool):
    if enabled:
        _reply_skip_validation[action] = True
    else:
        _reply_skip_validation.pop(action, None)


def parse_custom_value(value):
    """自定义字段值：JSON 优先解析（数字/布尔/null/对象），失败按字符串"""
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return value


def _normalize_custom(items) -> list[dict]:
    """过滤空字段名，保留顺序"""
    result = []
    for it in items or []:
        name = str(it.get("name") or "").strip()
        if not name:
            continue
        result.append({"name": name, "value": it.get("value")})
    return result


def get_custom_fields(action: str) -> list[dict]:
    """命令报文的自定义字段（原始输入，供 UI 回显）"""
    return _custom_fields.get(action, [])


def set_custom_fields(action: str, items):
    norm = _normalize_custom(items)
    if norm:
        _custom_fields[action] = norm
    else:
        _custom_fields.pop(action, None)


def get_custom_payload(action: str) -> dict:
    """命令报文自定义字段 → {name: parsed_value}（键原样，顺序保留）"""
    result: dict[str, Any] = {}
    for it in _custom_fields.get(action, []):
        result[it["name"]] = parse_custom_value(it.get("value"))
    return result


def get_reply_custom_fields(action: str) -> list[dict]:
    return _custom_reply_fields.get(action, [])


def set_reply_custom_fields(action: str, items):
    norm = _normalize_custom(items)
    if norm:
        _custom_reply_fields[action] = norm
    else:
        _custom_reply_fields.pop(action, None)


def get_reply_custom_payload(action: str) -> dict:
    result: dict[str, Any] = {}
    for it in _custom_reply_fields.get(action, []):
        result[it["name"]] = parse_custom_value(it.get("value"))
    return result


# ==================== 查询 / 修改 ====================

def get_config(action: str) -> Optional[dict]:
    return _configs.get(action)


def get_all() -> dict:
    return _configs


def get_defaults() -> dict:
    """获取默认配置（前端对比用）"""
    return _build_default_configs()


def set_config(action: str, fields: dict):
    """更新单条报文的字段配置（只接受已定义字段）"""
    if action not in _configs:
        return
    for name, fcfg in fields.items():
        if name in _configs[action]:
            _configs[action][name] = {
                "present": bool(fcfg.get("present", True)),
                "value": fcfg.get("value"),
                "value_present": bool(fcfg.get("value_present", True)),
            }


def reset_defaults():
    global _configs
    _configs = _build_default_configs()
    _custom_fields.clear()


# ==================== payload 构建 ====================

def _convert(action: str, field: str, value):
    """按字段类型转换值（枚举 label → 枚举实例，integer 转 int，json 解析）"""
    fdef = FIELD_DEFS.get(action, {}).get(field, {})
    ftype = fdef.get("type")
    if ftype == "enum":
        return fdef.get("options", {}).get(value, value)
    if ftype == "integer":
        if isinstance(value, str) and value.strip():
            try:
                return int(value.strip())
            except ValueError:
                return value
        return value
    if ftype == "json":
        if isinstance(value, str):
            try:
                return json.loads(value)
            except (ValueError, TypeError):
                return value
        return value
    return value


def build_payload(action: str, params: dict) -> dict:
    """按配置 + 调用参数构建 payload（snake_case 字段名）

    params 中的字段值覆盖配置默认值；字段 present / value_present 仍由配置控制。
    """
    cfg = _configs.get(action, {})
    payload: dict[str, Any] = {}
    for field, fcfg in cfg.items():
        # 调用方显式给了值 → 优先，不受"该字段默认不出现"影响
        # （否则 GetConfiguration 的可选 key 过滤会被静默丢掉，变成"取全部"）
        if field in params and params[field] is not None:
            payload[field] = _convert(action, field, params[field])
            continue
        if not fcfg.get("present", True):
            continue
        if fcfg.get("value_present", True):
            payload[field] = _convert(action, field, fcfg.get("value"))
        else:
            payload[field] = None
    return payload


def has_null_value(payload: dict) -> bool:
    """递归检查是否含 None（ocpp 库 remove_nones 会剥掉 None，需裸发）"""
    for v in payload.values():
        if v is None:
            return True
        if isinstance(v, dict) and has_null_value(v):
            return True
        if isinstance(v, list):
            for item in v:
                if item is None or (isinstance(item, dict) and has_null_value(item)):
                    return True
    return False


# ==================== 自动应答报文（CALLRESULT） ====================
# 字段值留空（""）= auto：跟随运行时值；填固定值则覆盖运行时

REPLY_FIELD_DEFS: dict[str, dict[str, dict]] = {
    "BootNotification": {
        "current_time": {"type": "datetime", "required": True, "runtime": True},
        "interval": {"type": "integer", "required": True, "runtime": True},
        "status": {"type": "enum", "required": True, "runtime": True,
                   "options": {"Accepted": RegistrationStatus.accepted,
                               "Pending": RegistrationStatus.pending,
                               "Rejected": RegistrationStatus.rejected}},
    },
    "Heartbeat": {
        "current_time": {"type": "datetime", "required": True, "runtime": True},
    },
    "Authorize": {
        "id_tag_info.status": {"type": "enum", "required": True, "runtime": True,
                               "options": {"Accepted": AuthorizationStatus.accepted,
                                           "Blocked": AuthorizationStatus.blocked,
                                           "Expired": AuthorizationStatus.expired,
                                           "Invalid": AuthorizationStatus.invalid,
                                           "ConcurrentTx": AuthorizationStatus.concurrent_tx}},
        "id_tag_info.expiry_date": {"type": "datetime", "required": False, "runtime": True},
        "id_tag_info.parent_id_tag": {"type": "string", "required": False, "runtime": True},
    },
    "StartTransaction": {
        "transaction_id": {"type": "integer", "required": True, "runtime": True},
        "id_tag_info.status": {"type": "enum", "required": True, "runtime": True,
                               "options": {"Accepted": AuthorizationStatus.accepted,
                                           "Blocked": AuthorizationStatus.blocked,
                                           "Expired": AuthorizationStatus.expired,
                                           "Invalid": AuthorizationStatus.invalid,
                                           "ConcurrentTx": AuthorizationStatus.concurrent_tx}},
    },
    "StopTransaction": {
        "id_tag_info.status": {"type": "enum", "required": False, "runtime": True,
                               "options": {"Accepted": AuthorizationStatus.accepted,
                                           "Blocked": AuthorizationStatus.blocked,
                                           "Expired": AuthorizationStatus.expired,
                                           "Invalid": AuthorizationStatus.invalid,
                                           "ConcurrentTx": AuthorizationStatus.concurrent_tx}},
    },
    "MeterValues": {},
    "StatusNotification": {},
    "DataTransfer": {
        "status": {"type": "enum", "required": True, "runtime": True,
                   "options": {"Accepted": "Accepted", "Rejected": "Rejected",
                               "UnknownMessageId": "UnknownMessageId",
                               "UnknownVendorId": "UnknownVendorId"}},
        "data": {"type": "string", "required": False, "runtime": False},
    },
    "DiagnosticsStatusNotification": {},
    "FirmwareStatusNotification": {},
}

# 应答默认配置：值留空 = auto
_REPLY_DEFAULTS: dict[str, dict[str, Any]] = {
    "BootNotification": {"current_time": "", "interval": "", "status": ""},
    "Heartbeat": {"current_time": ""},
    "Authorize": {"id_tag_info.status": "", "id_tag_info.expiry_date": "", "id_tag_info.parent_id_tag": ""},
    "StartTransaction": {"transaction_id": "", "id_tag_info.status": ""},
    "StopTransaction": {"id_tag_info.status": ""},
    "MeterValues": {},
    "StatusNotification": {},
    "DataTransfer": {"status": "", "data": ""},
    "DiagnosticsStatusNotification": {},
    "FirmwareStatusNotification": {},
}

# 应答默认不出现的可选字段
_REPLY_PRESENT_OFF = {
    "Authorize": {"id_tag_info.expiry_date", "id_tag_info.parent_id_tag"},
    "StopTransaction": {"id_tag_info.status"},
    "DataTransfer": {"data"},
}


def _build_default_reply_configs() -> dict:
    configs: dict[str, dict[str, dict]] = {}
    for action, fields in REPLY_FIELD_DEFS.items():
        cfg: dict[str, dict] = {}
        off = _REPLY_PRESENT_OFF.get(action, set())
        for name in fields:
            cfg[name] = _f(_REPLY_DEFAULTS.get(action, {}).get(name, ""), present=(name not in off))
        configs[action] = cfg
    return configs


_reply_configs: dict[str, dict[str, dict]] = _build_default_reply_configs()


def get_reply_config(action: str) -> Optional[dict]:
    return _reply_configs.get(action)


def get_reply_all() -> dict:
    return _reply_configs


def get_reply_defaults() -> dict:
    return _build_default_reply_configs()


def set_reply_config(action: str, fields: dict):
    if action not in _reply_configs:
        return
    for name, fcfg in fields.items():
        if name in _reply_configs[action]:
            _reply_configs[action][name] = {
                "present": bool(fcfg.get("present", True)),
                "value": fcfg.get("value"),
                "value_present": bool(fcfg.get("value_present", True)),
            }


def reset_reply_defaults():
    global _reply_configs
    _reply_configs = _build_default_reply_configs()
    _custom_reply_fields.clear()
    _reply_skip_validation.clear()


def _convert_reply(action: str, field: str, value):
    """应答字段值转换（枚举 label → 实例）"""
    fdef = REPLY_FIELD_DEFS.get(action, {}).get(field, {})
    if fdef.get("type") == "enum":
        return fdef.get("options", {}).get(value, value)
    if fdef.get("type") == "integer":
        if isinstance(value, str) and value.strip():
            try:
                return int(value.strip())
            except ValueError:
                return value
        return value
    return value


def build_reply_payload(action: str, params: dict) -> dict:
    """按应答配置 + 运行时值构建 payload（字段名 snake_case，点分嵌套）

    - 值为空字符串 → auto：用 params 里的运行时值；无运行时值则省略字段
    - 值为非空 → 固定值，覆盖运行时
    - present=False → 省略；value_present=False → null（需裸发）
    """
    cfg = _reply_configs.get(action, {})
    payload: dict[str, Any] = {}
    for field, fcfg in cfg.items():
        # 配置优先、运行时兜底：之前运行时值排在最前面，导致 Messages 页上
        # 设置的 present=false / 固定值对 status、currentTime 这类有运行时值的
        # 字段完全无效（改了跟没改一样）。
        if not fcfg.get("present", True):
            continue
        if not fcfg.get("value_present", True):
            payload[field] = None
            continue
        raw_value = fcfg.get("value")
        if raw_value is None or raw_value == "":
            # auto：用运行时值；没有运行时值则省略字段
            if field in params and params[field] is not None:
                payload[field] = _convert_reply(action, field, params[field])
            continue
        payload[field] = _convert_reply(action, field, raw_value)
    return payload


def expand_dotted(payload: dict) -> dict:
    """{'id_tag_info.status': v} → {'id_tag_info': {'status': v}}（单层展开）"""
    result: dict[str, Any] = {}
    for k, v in payload.items():
        if "." in k:
            head, rest = k.split(".", 1)
            result.setdefault(head, {})[rest] = v
        else:
            result[k] = v
    return result


# ==================== 自定义报文：归一化 + 校验 ====================
# 用户可粘贴 payload 对象，或完整的 [2, messageId, action, payload] CALL 报文。
# 校验前会先自动调整：snake_case 键名 → camelCase、数字/布尔字符串转类型、
# 时间补全、枚举大小写、浮点整数值转 int。

class MessageFormatError(ValueError):
    """自定义报文不符合 OCPP 1.6 格式"""

    def __init__(self, action: str, errors: list[dict]):
        self.action = action
        self.errors = errors
        detail = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in errors)
        super().__init__(f"{action} 报文格式不符：{detail}")


_DATETIME_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(:\d{2})?(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?$")
_FLOAT_ACTIONS = ("SetChargingProfile", "RemoteStartTransaction")


def _short(value, limit: int = 80) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "…"


def _fix_datetime(value):
    """datetime-local / 缺秒 / 缺时区 → 标准 OCPP date-time"""
    if not isinstance(value, str):
        return value
    match = _DATETIME_RE.match(value.strip())
    if not match:
        return value
    date, hm, sec, tz = match.groups()
    return f"{date}T{hm}{sec or ':00'}{tz or 'Z'}"


def _parse_custom(raw) -> tuple[Optional[str], Any, list[dict]]:
    """解析用户输入 → (报文中的 action 或 None, payload, 错误列表)"""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None, None, [{"field": "报文", "value": "", "message": "内容为空"}]
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            lines = text.splitlines()
            line = lines[exc.lineno - 1].strip() if 0 < exc.lineno <= len(lines) else ""
            return None, None, [{
                "field": f"第 {exc.lineno} 行第 {exc.colno} 列",
                "value": _short(line),
                "message": f"JSON 语法错误：{exc.msg}",
                "rule": "json",
            }]
    if isinstance(raw, list):
        if not raw:
            return None, None, [{"field": "[0]", "value": "[]", "message": "报文为空数组"}]
        if raw[0] != 2:
            return None, None, [{"field": "[0] MessageTypeId", "value": _short(raw[0]),
                                 "message": "请求报文首项应为 2 (CALL)"}]
        if len(raw) < 4:
            return None, None, [{"field": "报文结构", "value": _short(raw),
                                 "message": "CALL 应为 [2, messageId, action, payload]，缺少元素"}]
        if not isinstance(raw[3], dict):
            return None, None, [{"field": "[3] payload", "value": _short(raw[3]),
                                 "message": "payload 应为 JSON 对象"}]
        return str(raw[2]), raw[3], []
    if isinstance(raw, dict):
        return None, raw, []
    return None, None, [{"field": "报文", "value": _short(raw),
                         "message": "应为 JSON 对象或 [2, messageId, action, payload] 数组"}]


def _camel_key(key: str) -> str:
    """复用一个只含该键的字典，取库函数的转换结果"""
    return next(iter(snake_to_camel_case({key: None})))


def _camelize(value, path: str = "", warnings: Optional[list] = None):
    """递归 snake_case → camelCase，并记录改动"""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            new_key = _camel_key(key) if isinstance(key, str) else key
            new_path = f"{path}.{new_key}" if path else str(new_key)
            if new_key != key:
                warnings.append({"field": new_path, "message": f"字段名 {key!r} 已自动改为 {new_key!r}"})
            result[new_key] = _camelize(item, new_path, warnings)
        return result
    if isinstance(value, list):
        return [_camelize(item, f"{path}[{i}]", warnings) for i, item in enumerate(value)]
    return value


def _coerce(schema, value, path: str, warnings: list, fix_values: bool = True):
    """按 schema 自动调整值类型；只处理明确声明的类型，其余交给校验器报错"""
    if not isinstance(schema, dict) or "$ref" in schema:
        return value
    expected = schema.get("type")
    enum = schema.get("enum")
    if fix_values and enum and isinstance(value, str):
        match = next((e for e in enum if isinstance(e, str) and e.lower() == value.strip().lower()), None)
        if match is not None and match != value:
            warnings.append({"field": path, "message": f"取值 {value!r} 已自动改为 {match!r}"})
            return match
    if expected == "integer":
        if isinstance(value, bool):
            return value
        if isinstance(value, float) and value.is_integer():
            warnings.append({"field": path, "message": f"{value} 已自动改为整数 {int(value)}"})
            return int(value)
        if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
            warnings.append({"field": path, "message": f"字符串 {value!r} 已自动改为整数"})
            return int(value.strip())
    elif expected == "number":
        if isinstance(value, str):
            try:
                number = float(value.strip())
            except ValueError:
                return value
            warnings.append({"field": path, "message": f"字符串 {value!r} 已自动改为数字"})
            return number
    elif expected == "boolean":
        if isinstance(value, str) and value.strip().lower() in ("true", "false"):
            warnings.append({"field": path, "message": f"字符串 {value!r} 已自动改为布尔值"})
            return value.strip().lower() == "true"
    elif expected == "string":
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            warnings.append({"field": path, "message": f"{value} 已自动改为字符串"})
            return str(value)
        if fix_values and schema.get("format") == "date-time":
            fixed = _fix_datetime(value)
            if fixed != value:
                warnings.append({"field": path, "message": f"时间 {value!r} 已自动补全为 {fixed!r}"})
                return fixed
    elif expected == "object" and isinstance(value, dict):
        props = schema.get("properties") or {}
        for key in list(value):
            if key in props:
                value[key] = _coerce(props[key], value[key], f"{path}.{key}" if path else key,
                                     warnings, fix_values)
    elif expected == "array" and isinstance(value, list):
        item_schema = schema.get("items") or {}
        for i, item in enumerate(value):
            value[i] = _coerce(item_schema, item, f"{path}[{i}]", warnings, fix_values)
    return value


def _expected_text(error) -> str:
    if error.validator == "type":
        expected = error.validator_value
        return "类型应为 " + (" / ".join(expected) if isinstance(expected, list) else str(expected))
    if error.validator == "enum":
        return "可选值：" + " / ".join(str(v) for v in error.validator_value)
    if error.validator == "maxLength":
        return f"长度不能超过 {error.validator_value}"
    if error.validator == "minLength":
        return f"长度不能少于 {error.validator_value}"
    if error.validator == "multipleOf":
        return f"必须是 {error.validator_value} 的倍数"
    if error.validator == "format":
        return f"格式应为 {error.validator_value}"
    return str(error.validator or "不符合 schema")


def _collect_errors(error, check_payload) -> dict:
    path = ".".join(str(p) for p in error.absolute_path)
    if error.validator == "required":
        match = re.search(r"'([^']+)' is a required property", error.message)
        name = match.group(1) if match else ""
        return {"field": f"{path}.{name}" if path and name else (name or path or "(根)"),
                "value": None, "message": "缺少必填字段", "expected": "必填字段",
                "rule": "required"}
    if error.validator == "additionalProperties":
        match = re.search(r"'([^']+)' was unexpected", error.message)
        name = match.group(1) if match else ""
        value = None
        parts = [p for p in error.absolute_path]
        node = check_payload
        for part in parts:
            if isinstance(node, dict) and part in node:
                node = node[part]
            elif isinstance(node, list) and isinstance(part, int) and part < len(node):
                node = node[part]
            else:
                node = None
                break
        if isinstance(node, dict) and name in node:
            value = _short(node[name])
        return {"field": f"{path}.{name}" if path and name else (name or path or "(根)"),
                "value": value, "message": "协议中不存在该字段（不允许额外字段）",
                "expected": "删除该字段", "rule": "additionalProperties"}
    return {"field": path or "(根)", "value": _short(error.instance),
            "message": error.message, "expected": _expected_text(error),
            "rule": error.validator}


# 取值类错误的 jsonschema 规则名：只有这些才允许被 allow_invalid_value 放行。
# 不在这张表里的规则一律保持为错误（fail-closed）：放宽必须是显式枚举的，
# 否则 schema 升级带来的新规则会被静默吞掉。
_VALUE_RULES = frozenset({
    "enum", "const", "pattern", "format",
    "maxLength", "minLength",
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "minItems", "maxItems", "uniqueItems",
})


def _apply_allow_flags(collected: list, warnings: list,
                       allow_extra: bool = False, allow_missing: bool = False,
                       allow_type_change: bool = False,
                       allow_invalid_value: bool = False) -> list:
    """按放行开关过滤错误，被放行的项转成警告。

    判据一律用 err["rule"]（jsonschema 的 validator 名），不看 expected 里的中文文案：
    文案是给人看的，改一句话不该改变放行行为。
    """
    def relax(pred, message):
        nonlocal collected
        kept = []
        for err in collected:
            if pred(err):
                warnings.append({"field": err["field"], "message": message})
            else:
                kept.append(err)
        collected = kept

    if allow_extra:
        relax(lambda e: e.get("rule") == "additionalProperties",
              "已忽略未知字段（允许自定义字段）")
    if allow_missing:
        relax(lambda e: e.get("rule") == "required",
              "已忽略缺失的必填字段（允许缺字段）")
    if allow_type_change:
        relax(lambda e: e.get("rule") == "type",
              "已忽略类型不符（允许更改字段类型）")
    if allow_invalid_value:
        relax(lambda e: e.get("rule") in _VALUE_RULES,
              "已忽略取值不符（允许内容与协议不符）")
    return collected


def validate_custom_message(action: str, raw, allow_extra: bool = False,
                            allow_missing: bool = False,
                            allow_type_change: bool = False,
                            allow_invalid_value: bool = False,
                            version: str = "1.6") -> dict:
    """解析、自动调整并校验自定义报文。

    allow_extra=True         放行协议外的额外字段（部分充电桩支持厂商自定义字段）
    allow_missing=True       放行缺失的必填字段（用于测试桩对缺字段指令的处理）
    allow_type_change=True   保留填写的 JSON 类型（不自动转换）并放行类型不符
    allow_invalid_value=True 放行枚举 / 格式 / 长度 / 范围等取值不符

    返回 {ok, action, payload, errors, warnings}
    - payload: 规范化后的 wire 格式 payload（camelCase）
    - errors: [{field, value, message, expected}] 每项指向一个不符格式的位置
    - warnings: 自动调整过的内容
    """
    result = {"ok": False, "action": action, "payload": None, "errors": [], "warnings": []}
    frame_action, payload, parse_errors = _parse_custom(raw)
    if parse_errors:
        result["errors"] = parse_errors
        return result
    if frame_action is not None and frame_action != action:
        result["errors"].append({"field": "action", "value": frame_action,
                                 "message": f"报文的 action 应为 {action}"})
        return result

    warnings: list = []
    payload = _camelize(payload, "", warnings)
    result["payload"] = payload
    result["warnings"] = warnings

    try:
        from jsonschema import Draft4Validator, FormatChecker
        from ocpp.messages import get_validator
    except Exception as exc:  # 依赖缺失时按“无法校验”处理，不影响发送
        result["warnings"].append({"field": "校验", "message": f"校验组件不可用：{exc}"})
        result["ok"] = True
        return result

    try:
        if action in _FLOAT_ACTIONS:
            # 与 ocpp 库一致：ChargingProfile 的 multipleOf 0.1 需用 Decimal 避免浮点误差
            import decimal
            schema = get_validator(2, action, version, parse_float=decimal.Decimal).schema
            check_payload = json.loads(json.dumps(payload), parse_float=decimal.Decimal)
        else:
            schema = get_validator(2, action, version).schema
            check_payload = payload
    except Exception:
        result["errors"].append({"field": "action", "value": action,
                                 "message": f"未知的 OCPP {version} 请求报文类型"})
        return result

    if not allow_type_change:
        payload = _coerce(schema, payload, "", warnings,
                          fix_values=not allow_invalid_value)
        result["payload"] = payload
        if action in _FLOAT_ACTIONS:
            import decimal
            check_payload = json.loads(json.dumps(payload), parse_float=decimal.Decimal)

    validator = Draft4Validator(schema, format_checker=FormatChecker())
    errors = sorted(validator.iter_errors(check_payload), key=lambda e: [str(p) for p in e.absolute_path])
    collected = [_collect_errors(e, check_payload) for e in errors]

    collected = _apply_allow_flags(collected, warnings, allow_extra, allow_missing,
                                   allow_type_change, allow_invalid_value)

    result["errors"] = collected
    result["ok"] = not collected
    return result

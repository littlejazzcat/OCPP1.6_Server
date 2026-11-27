"""下行报文构成配置 —— Messages 标签页运行时修改

配置结构：{action: {field: {"present": bool, "value": Any, "value_present": bool}}}
- present:       字段是否出现在报文中（false = 整体省略）
- value:         字段值（枚举存 label 字符串，JSON 类型存 JSON 字符串）
- value_present: 值是否输出（false = 输出 null，ocpp 库会剥 None，因此走裸发）

与 handler_config 一致：内存级，重启还原默认。
"""

import json
from typing import Any, Optional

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
        # 运行时显式传入的参数优先：即使字段被配置为 absent 也发出去（如 GetConfiguration.key）
        if field in params and params[field] is not None:
            payload[field] = _convert(action, field, params[field])
            continue
        if not fcfg.get("present", True):
            continue
        if fcfg.get("value_present", True):
            value = fcfg.get("value")
        else:
            payload[field] = None
            continue
        payload[field] = _convert(action, field, value)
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
        if not fcfg.get("present", True):
            continue
        if not fcfg.get("value_present", True):
            payload[field] = None
            continue
        raw_value = fcfg.get("value")
        is_auto = raw_value is None or raw_value == ""
        if is_auto:
            if field in params and params[field] is not None:
                payload[field] = _convert_reply(action, field, params[field])
            # auto 且无运行时值 → 省略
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

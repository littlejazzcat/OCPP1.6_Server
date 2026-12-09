"""协议版本：子协议 ↔ 版本号，以及各版本可下发的 CALL 动作清单

动作清单直接从 ocpp 库的 schema 目录取，不手工维护——库升级时自动跟着变。
"""

import os

import ocpp.v16 as _v16
import ocpp.v201 as _v201

# 支持协商的子协议（顺序即服务端优先给出的顺序）
SUBPROTOCOLS = ["ocpp1.6", "ocpp1.6J", "ocpp1.6j", "ocpp2.0.1"]

_VERSION_BY_SUBPROTOCOL = {"ocpp1.6": "1.6", "ocpp2.0.1": "2.0.1"}
_SUBPROTOCOL_BY_VERSION = {v: k for k, v in _VERSION_BY_SUBPROTOCOL.items()}
DEFAULT_VERSION = "1.6"


def version_of(subprotocol: str | None) -> str:
    """协商到的子协议 → 版本号；不认识的按 1.6 处理"""
    return _VERSION_BY_SUBPROTOCOL.get(subprotocol or "", DEFAULT_VERSION)


def subprotocol_of(version: str) -> str:
    return _SUBPROTOCOL_BY_VERSION.get(version, "ocpp1.6")


def is_v2(version: str) -> bool:
    return str(version).startswith("2.")


def _schemas_dir(version: str) -> str:
    pkg = _v201 if is_v2(version) else _v16
    return os.path.join(os.path.dirname(pkg.__file__), "schemas")


def request_actions(version: str) -> list[str]:
    """该版本全部“平台→桩”的 CALL 动作（有 Request schema 的）"""
    suffix = "Request.json" if is_v2(version) else ".json"
    actions = []
    for name in os.listdir(_schemas_dir(version)):
        if not name.endswith(suffix) or name.endswith("Response.json"):
            continue
        actions.append(name[: -len(suffix)])
    return sorted(actions)


def has_action(version: str, action: str) -> bool:
    try:
        return action in set(request_actions(version))
    except OSError:
        return False


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _deref(node, defs, depth: int = 0):
    while isinstance(node, dict) and "$ref" in node and depth < 12:
        node = defs.get(node["$ref"].split("/")[-1], {})
        depth += 1
    return node if isinstance(node, dict) else {}


def _example_string(name: str) -> str:
    key = name.lower()
    if "url" in key or key in ("location", "remotelocation"):
        return "https://example.com/file.bin"
    if "time" in key or "date" in key:
        return _now_iso()
    if "token" in key or "tag" in key:
        return "TAG-0001"
    return ""


def _example_value(name: str, node, defs, depth: int):
    node = _deref(node, defs)
    for key in ("anyOf", "oneOf"):
        options = [o for o in node.get(key, []) if _deref(o, defs).get("type") != "null"]
        if options:
            return _example_value(name, options[0], defs, depth)
    if "enum" in node:
        values = node["enum"]
        # 挑一个"看起来就是正常值"的枚举，别让界面一打开就是个异常分支
        for pref in ("Accepted", "Available", "Operative", "FullInventory", "NormalCycle", "A"):
            if pref in values:
                return pref
        return values[0]
    kind = node.get("type")
    if kind == "object" or "properties" in node:
        return _example_object(node, defs, depth + 1)
    if kind == "array":
        item = _deref(node.get("items", {}), defs)
        if item.get("type") == "object" or "properties" in item:
            return [_example_object(item, defs, depth + 1)]
        # 必填数组大多带 minItems:1，给一个元素比给空数组更容易直接发出去
        return [_example_value(name, node.get("items", {}), defs, depth + 1)]
    if kind == "boolean":
        return False
    if kind in ("integer", "number"):
        return 1
    return _example_string(name)


def _example_object(schema, defs, depth: int) -> dict:
    """必填字段 + 所有简单标量字段：只给必填的话，很多命令的示例是空对象，没法用"""
    if depth > 6:
        return {}
    schema = _deref(schema, defs)
    props = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    out = {}
    for name, raw in props.items():
        node = _deref(raw, defs)
        simple = node.get("type") in ("string", "integer", "number", "boolean") or "enum" in node
        if name in required or simple:
            out[name] = _example_value(name, raw, defs, depth)
    return out


def _validates(version: str, action: str, payload: dict) -> bool:
    from jsonschema import Draft4Validator, FormatChecker
    from ocpp.messages import get_validator
    try:
        schema = get_validator(2, action, version).schema
    except Exception:
        return False
    return not list(Draft4Validator(schema, format_checker=FormatChecker()).iter_errors(payload))


def action_sample(version: str, action: str) -> dict:
    """该动作的一个能直接通过校验的示例 payload（界面按钮点开时预填）。

    先按"必填 + 简单标量"生成；校验不过就只留必填；还不过就给空对象，
    让用户自己填——总比预填一个发不出去的报文强。
    """
    from ocpp.messages import get_validator
    try:
        schema = get_validator(2, action, version).schema
    except Exception:
        return {}
    defs = schema.get("definitions", {})
    sample = _example_object(schema, defs, 0)
    if _validates(version, action, sample):
        return sample
    required_only = {}
    for name in schema.get("required") or []:
        required_only[name] = _example_value(name, (schema.get("properties") or {}).get(name, {}), defs, 0)
    if _validates(version, action, required_only):
        return required_only
    return {}


def action_groups(version: str) -> list[dict]:
    """按 2.0.1 规范的功能块给动作分组，未知的归到 Other"""
    groups = [
        ("Core", ["BootNotification", "Heartbeat", "StatusNotification", "Authorize",
                  "TransactionEvent", "MeterValues", "DataTransfer", "NotifyEvent"]),
        ("Provisioning", ["GetVariables", "SetVariables", "GetBaseReport", "NotifyReport",
                          "GetReport", "GetMonitoringReport", "NotifyMonitoringReport",
                          "SetVariableMonitoring", "ClearVariableMonitoring",
                          "SetNetworkProfile"]),
        ("Smart Charging", ["SetChargingProfile", "ClearChargingProfile", "GetChargingProfiles",
                            "GetCompositeSchedule", "NotifyChargingLimit", "ClearedChargingLimit",
                            "NotifyEVChargingNeeds", "NotifyEVChargingSchedule",
                            "ReportChargingProfiles"]),
        ("Remote Control", ["Reset", "UnlockConnector", "RequestStartTransaction",
                            "RequestStopTransaction", "TriggerMessage", "ChangeAvailability"]),
        ("Availability", ["ReserveNow", "CancelReservation", "ReservationStatusUpdate",
                          "SendLocalList", "GetLocalListVersion", "ClearCache"]),
        ("Firmware", ["UpdateFirmware", "FirmwareStatusNotification", "PublishFirmware",
                      "UnpublishFirmware", "PublishFirmwareStatusNotification",
                      "GetLog", "LogStatusNotification"]),
        ("Certificates", ["Get15118EVCertificate", "GetCertificateStatus", "SignCertificate",
                          "CertificateSigned", "GetInstalledCertificateIds",
                          "InstallCertificate", "DeleteCertificate"]),
        ("Display", ["SetDisplayMessage", "GetDisplayMessages", "ClearDisplayMessage",
                     "NotifyDisplayMessages"]),
    ]
    known = {a for _, items in groups for a in items}
    out = []
    for name, items in groups:
        actions = [a for a in items if has_action(version, a)]
        if actions:
            out.append({"name": name, "actions": actions})
    rest = [a for a in request_actions(version) if a not in known]
    if rest:
        out.append({"name": "Other", "actions": rest})
    return out

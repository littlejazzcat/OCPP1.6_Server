"""REST API 端点"""

import asyncio
import json
import logging
import os
import random
import re
import shutil
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import Body, Depends, HTTPException, Request
from fastapi.responses import Response
from packaging.version import Version
from sqlalchemy.ext.asyncio import AsyncSession

from .app import app
from config import VERSION, settings
from models.database import async_session, get_session
from models.schema import ChargePoint, Transaction, OcppTag, Connector, MeterValue
from services import cp_service, auth_service, transaction_service
from ocpp_server.server import get_connection, get_online_charge_points, get_version
from ocpp_server.message_bus import get_history_page
from ocpp_server import handler_config, message_config, netcheck, test_runner
from ocpp_server import protocol as ocpp_protocol

REPO = "littlejazzcat/OCPP1.6_Server"
GITEE_REPO = "littlejazzcat/OCPP1.6_Server"

SOURCES = [
    {"name": "GitHub", "api": f"https://api.github.com/repos/{REPO}/releases/latest",
     "headers": {"Accept": "application/vnd.github+json"}},
    {"name": "Gitee", "api": f"https://gitee.com/api/v5/repos/{GITEE_REPO}/releases/latest", "headers": {}},
]
_current_version = None
_latest_info = None
_download_path = None
_download_progress = 0

logger = logging.getLogger("web")

# ---- 更新完成提示（重启后读取标记文件） ----
UPDATE_NOTICE = None
_update_flag = os.path.join(os.path.dirname(sys.executable), "updated_flag.txt")
if os.path.exists(_update_flag):
    try:
        with open(_update_flag, "r", encoding="utf-8") as f:
            UPDATE_NOTICE = f.read().strip()
        os.remove(_update_flag)
        if UPDATE_NOTICE:
            logger.info(f"检测到更新完成标记: {UPDATE_NOTICE}")
    except Exception:
        UPDATE_NOTICE = None


# ==================== 充电桩 API ====================

@app.get("/api/charge-points")
async def api_list_charge_points():
    async with async_session() as db:
        cps = await cp_service.list_all(db)
    return [{"id": cp.id, "charge_box_id": cp.charge_box_id, "vendor": cp.vendor, "model": cp.model,
             "online": cp.online, "last_heartbeat": cp.last_heartbeat.isoformat() if cp.last_heartbeat else None} for cp in cps]


@app.get("/api/charge-points/online")
async def api_online_charge_points():
    return {"online": get_online_charge_points()}


# ==================== 远程操作 API ====================


def _version_of(charge_box_id: str) -> str:
    """该桩协商到的协议版本；从未连过按默认 1.6"""
    return get_version(charge_box_id) or ocpp_protocol.DEFAULT_VERSION


@app.get("/api/charge-points/{charge_box_id}/protocol")
async def api_cp_protocol(charge_box_id: str):
    """该桩协商到的版本，以及这个版本可下发的动作（按功能块分组）"""
    version = _version_of(charge_box_id)
    actions = ocpp_protocol.request_actions(version)
    return {"version": version, "online": get_connection(charge_box_id) is not None,
            "groups": ocpp_protocol.action_groups(version),
            "actions": actions,
            "samples": {a: ocpp_protocol.action_sample(version, a) for a in actions}}

@app.post("/api/charge-points/{charge_box_id}/reset")
async def api_reset(charge_box_id: str, reset_type: str = "Soft"):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    return {"status": await handler.send_reset(reset_type)}


@app.post("/api/charge-points/{charge_box_id}/remote-start")
async def api_remote_start(charge_box_id: str, id_tag: str, connector_id: int = 1):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    return {"status": await handler.send_remote_start(id_tag, connector_id)}


@app.post("/api/charge-points/{charge_box_id}/remote-stop")
async def api_remote_stop(charge_box_id: str, transaction_id: int):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    return {"status": await handler.send_remote_stop(transaction_id)}


@app.post("/api/charge-points/{charge_box_id}/change-config")
async def api_change_config(charge_box_id: str, key: str, value: str):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    return {"status": await handler.send_change_configuration(key, value)}


@app.post("/api/charge-points/{charge_box_id}/get-config")
async def api_get_config(charge_box_id: str, key: str = ""):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    keys = [k.strip() for k in key.split(",") if k.strip()] if key else []
    keys = keys or None
    try:
        result = await handler.send_get_configuration(keys)
    except Exception as e:
        raise HTTPException(status_code=504, detail=f"GetConfiguration failed: {e}")
    if result is None:
        return {"configuration_key": None, "unknown_key": None, "note": "raw sent"}
    return {
        "configuration_key": result.configuration_key,
        "unknown_key": result.unknown_key,
    }


@app.post("/api/charge-points/{charge_box_id}/clear-cache")
async def api_clear_cache(charge_box_id: str):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    return {"status": await handler.send_clear_cache()}


@app.post("/api/charge-points/{charge_box_id}/unlock")
async def api_unlock(charge_box_id: str, connector_id: int):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    return {"status": await handler.send_unlock_connector(connector_id)}


@app.post("/api/charge-points/{charge_box_id}/change-availability")
async def api_change_availability(charge_box_id: str, connector_id: int, type: str = "Operative"):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    return {"status": await handler.send_change_availability(connector_id, type)}


@app.post("/api/charge-points/{charge_box_id}/update-firmware")
async def api_update_firmware(charge_box_id: str, location: str, retrieve_date: str, retries: int = 1, retry_interval: int = 60):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    return {"status": await handler.send_update_firmware(location, retrieve_date, retries, retry_interval)}


@app.post("/api/charge-points/{charge_box_id}/get-diagnostics")
async def api_get_diagnostics(charge_box_id: str, location: str, retries: int = 1, retry_interval: int = 60, start_time: str = None, stop_time: str = None):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    result = await handler.send_get_diagnostics(location, retries, retry_interval, start_time, stop_time)
    if result is None:
        return {"file_name": None, "note": "raw sent"}
    return {"file_name": result.file_name}


@app.post("/api/charge-points/{charge_box_id}/set-charging-profile")
async def api_set_charging_profile(charge_box_id: str, connector_id: int, charging_profile_id: int, stack_level: int,
    charging_profile_purpose: str = "TxProfile", charging_profile_kind: str = "Absolute", charging_rate_unit: str = "A",
    limit: float = 16.0, start_period: int = 0, transaction_id: int = None, start_schedule: str = None, duration: int = None, number_phases: int = None):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    schedule_period = {"start_period": start_period, "limit": limit}
    if number_phases is not None: schedule_period["number_phases"] = number_phases
    # datetime-local 输入格式: YYYY-MM-DDTHH:MM，补全为 ISO 8601
    if start_schedule:
        if re.match(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$', start_schedule):
            start_schedule = start_schedule + ':00Z'
        elif not start_schedule.endswith('Z'):
            start_schedule = start_schedule + 'Z'
    # OCPP 1.6 ChargingSchedule 字段顺序：duration → startSchedule → chargingRateUnit → chargingSchedulePeriod → minChargingRate
    charging_schedule = {
        "duration": duration,
        "start_schedule": start_schedule or None,
        "charging_rate_unit": charging_rate_unit,
        "charging_schedule_period": [schedule_period],
    }
    charging_schedule = {k: v for k, v in charging_schedule.items() if v is not None}
    cs_charging_profiles = {"charging_profile_id": charging_profile_id, "stack_level": stack_level,
        "charging_profile_purpose": charging_profile_purpose, "charging_profile_kind": charging_profile_kind,
        "charging_schedule": charging_schedule}
    if transaction_id is not None:
        cs_charging_profiles = {"charging_profile_id": charging_profile_id, "transaction_id": transaction_id,
            "stack_level": stack_level, "charging_profile_purpose": charging_profile_purpose,
            "charging_profile_kind": charging_profile_kind, "charging_schedule": charging_schedule}
    return {"status": await handler.send_set_charging_profile(connector_id, cs_charging_profiles)}


@app.post("/api/charge-points/{charge_box_id}/clear-charging-profile")
async def api_clear_charging_profile(charge_box_id: str, connector_id: int = None, charging_profile_purpose: str = None, stack_level: int = None, id: int = None):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    return {"status": await handler.send_clear_charging_profile(connector_id, charging_profile_purpose, stack_level, id)}


@app.post("/api/charge-points/{charge_box_id}/get-composite-schedule")
async def api_get_composite_schedule(charge_box_id: str, connector_id: int, duration: int, charging_rate_unit: str = "A"):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    result = await handler.send_get_composite_schedule(connector_id, duration, charging_rate_unit)
    if result is None:
        return {"status": None, "note": "raw sent"}
    return {"status": result.status, "connector_id": result.connector_id, "schedule_start": result.schedule_start, "charging_schedule": result.charging_schedule}


@app.post("/api/charge-points/{charge_box_id}/get-local-list")
async def api_get_local_list(charge_box_id: str):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    result = await handler.send_get_local_list_version()
    if result is None:
        return {"list_version": None, "note": "raw sent"}
    return {"list_version": result.list_version}


@app.post("/api/charge-points/{charge_box_id}/send-local-list")
async def api_send_local_list(charge_box_id: str, list_version: int, update_type: str):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    result = await handler.send_send_local_list(list_version, update_type)
    if result is None:
        return {"status": None, "note": "raw sent"}
    return {"status": result.status}


@app.post("/api/charge-points/{charge_box_id}/trigger")
async def api_trigger(charge_box_id: str, requested_message: str, connector_id: int = None):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    try:
        await handler.send_trigger_message(requested_message, connector_id)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="TriggerMessage timeout")
    return {"status": "Accepted"}


@app.post("/api/charge-points/{charge_box_id}/cancel-reservation")
async def api_cancel_reservation(charge_box_id: str, reservation_id: int):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    return {"status": await handler.send_cancel_reservation(reservation_id)}


@app.post("/api/charge-points/{charge_box_id}/reserve-now")
async def api_reserve_now(charge_box_id: str, connector_id: int, expiry_date: str, id_tag: str, reservation_id: int = None, parent_id_tag: str = None):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    return {"status": await handler.send_reserve_now(connector_id, expiry_date, id_tag, reservation_id, parent_id_tag)}


@app.post("/api/charge-points/{charge_box_id}/raw-send")
async def api_raw_send(charge_box_id: str, data: str):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    await handler.send_raw(data)
    return {"status": "sent"}


@app.post("/api/charge-points/{charge_box_id}/data-transfer")
async def api_data_transfer(charge_box_id: str, vendor_id: str, message_id: str = None, data: str = None):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    result = await handler.send_data_transfer(vendor_id, message_id, data)
    if result is None:
        return {"status": None, "data": None, "note": "raw sent"}
    return {"status": result.status, "data": result.data}


# ==================== 交易 / 标签 API ====================

@app.get("/api/transactions")
async def api_list_transactions(limit: int = 10, offset: int = 0):
    async with async_session() as db:
        txs = await transaction_service.list_transactions(db, limit=limit, offset=offset)
        total = await transaction_service.count_transactions(db)
    return {
        "transactions": [{"transaction_id": tx.transaction_id, "charge_point_id": tx.charge_point_id,
                         "connector_id": tx.connector_id, "id_tag": tx.id_tag,
                         "start_timestamp": tx.start_timestamp.isoformat(),
                         "end_timestamp": tx.end_timestamp.isoformat() if tx.end_timestamp else None,
                         "meter_start": tx.meter_start, "meter_stop": tx.meter_stop, "stop_reason": tx.stop_reason,
                         "violations": tx.violations}
                        for tx in txs],
        "total": total,
    }


@app.get("/api/tags")
async def api_list_tags():
    async with async_session() as db:
        tags = await auth_service.list_tags(db)
    return [{"id_tag": tag.id_tag, "parent_id_tag": tag.parent_id_tag,
             "expiry_date": tag.expiry_date.isoformat() if tag.expiry_date else None, "blocked": tag.blocked} for tag in tags]


@app.post("/api/tags")
async def api_create_tag(id_tag: str, parent_id_tag: str = None):
    async with async_session() as db:
        tag = await auth_service.create_tag(db, id_tag, parent_id_tag)
        await db.commit()
    return {"id_tag": tag.id_tag}


@app.delete("/api/tags/{id_tag}")
async def api_delete_tag(id_tag: str):
    async with async_session() as db:
        ok = await auth_service.delete_tag(db, id_tag)
        await db.commit()
    if not ok: raise HTTPException(status_code=404, detail="Tag not found")
    return {"deleted": True}


@app.post("/api/tags/{id_tag}/block")
async def api_block_tag(id_tag: str, blocked: bool = True):
    async with async_session() as db:
        await auth_service.set_blocked(db, id_tag, blocked)
        await db.commit()
    return {"blocked": blocked}


# ==================== 报文 API ====================

@app.get("/api/messages")
async def api_messages(offset: int = 0, limit: int = 10):
    page = get_history_page(offset=offset, limit=limit)
    return {"messages": [{"seq": m.seq, "charge_box_id": m.charge_box_id, "direction": m.direction,
             "action": m.action, "payload": m.payload, "timestamp": m.timestamp, "msg_type": m.msg_type,
             "uid": m.uid, "raw": m.raw}
            for m in page["messages"]], "total": page["total"], "has_newer": page["has_newer"], "has_older": page["has_older"]}


@app.delete("/api/messages")
async def api_clear_messages():
    from ocpp_server.message_bus import clear_history
    clear_history()
    return {"cleared": True}


@app.get("/api/raw-messages")
async def api_raw_messages():
    from ocpp_server.message_bus import get_raw_history
    raw = get_raw_history()
    return {"messages": raw, "total": len(raw)}


@app.delete("/api/raw-messages")
async def api_clear_raw_messages():
    from ocpp_server.message_bus import clear_raw_history
    clear_raw_history()
    return {"cleared": True}


@app.delete("/api/transactions")
async def api_clear_transactions():
    from sqlalchemy import delete
    async with async_session() as db:
        await db.execute(delete(MeterValue))
        await db.execute(delete(Transaction))
        await db.commit()
    return {"cleared": True}


@app.delete("/api/charge-points")
async def api_clear_charge_points():
    from sqlalchemy import delete
    async with async_session() as db:
        await db.execute(delete(MeterValue))
        await db.execute(delete(Transaction))
        await db.execute(delete(Connector))
        await db.execute(delete(ChargePoint))
        await db.commit()
    return {"cleared": True}


# ==================== Handler 配置 API ====================

@app.get("/api/handler-config")
async def api_get_handler_config():
    return handler_config.get_all_configs()


@app.post("/api/handler-config/{action}")
async def api_set_handler_config(action: str, status: str = None, behavior: str = None, delay: int = 0, interval: int = None, cert_status: str = None):
    config = {}
    if status is not None: config["status"] = status
    if behavior is not None: config["behavior"] = behavior; config["delay"] = delay
    if interval is not None: config["interval"] = interval
    if cert_status is not None: config["cert_status"] = cert_status
    handler_config.set_config(action, config)
    return handler_config.get_all_configs()


# ==================== 报文构成配置 API（Messages 页） ====================

MSG_GROUPS = [
    {"name": "Transaction Control", "actions": ["RemoteStartTransaction", "RemoteStopTransaction"]},
    {"name": "Device Control", "actions": ["Reset", "UnlockConnector", "ChangeAvailability"]},
    {"name": "Configuration", "actions": ["ChangeConfiguration", "GetConfiguration", "ClearCache"]},
    {"name": "Firmware Management", "actions": ["UpdateFirmware", "GetDiagnostics"]},
    {"name": "Local Auth List", "actions": ["GetLocalListVersion", "SendLocalList"]},
    {"name": "Smart Charging", "actions": ["SetChargingProfile", "ClearChargingProfile", "GetCompositeSchedule"]},
    {"name": "Remote Trigger", "actions": ["TriggerMessage"]},
    {"name": "Reservation", "actions": ["ReserveNow", "CancelReservation"]},
    {"name": "Custom", "actions": ["DataTransfer"]},
]

# 自动应答分组（前端 key 带 .conf 后缀区分同名命令）
REPLY_GROUPS = [
    {"name": "Auto Replies (CALLRESULT)", "reply": True,
     "actions": ["BootNotification.conf", "Heartbeat.conf", "Authorize.conf", "StartTransaction.conf",
                 "StopTransaction.conf", "MeterValues.conf", "StatusNotification.conf", "DataTransfer.conf",
                 "DiagnosticsStatusNotification.conf", "FirmwareStatusNotification.conf"]},
]


def _reply_key(action: str) -> str:
    """BootNotification → BootNotification.conf"""
    return f"{action}.conf"


def _reply_action(key: str) -> str:
    """BootNotification.conf → BootNotification"""
    return key[:-5] if key.endswith(".conf") else key


@app.get("/api/message-config")
async def api_get_message_config():
    defaults = message_config.get_defaults()
    reply_defaults = message_config.get_reply_defaults()
    messages = {}
    for action, fields in message_config.FIELD_DEFS.items():
        cfg = message_config.get_config(action) or {}
        field_list = []
        for name, fdef in fields.items():
            fcfg = cfg.get(name, {})
            dcfg = defaults.get(action, {}).get(name, {})
            field_list.append({
                "name": name,
                "type": fdef.get("type", "string"),
                "required": fdef.get("required", False),
                "runtime": fdef.get("runtime", False),
                "options": list(fdef.get("options", {}).keys()),
                "present": fcfg.get("present", True),
                "value": fcfg.get("value"),
                "value_present": fcfg.get("value_present", True),
                "default": {
                    "present": dcfg.get("present", True),
                    "value": dcfg.get("value"),
                    "value_present": dcfg.get("value_present", True),
                },
            })
        messages[action] = {"fields": field_list, "reply": False,
                            "custom_fields": message_config.get_custom_fields(action)}
    for action, fields in message_config.REPLY_FIELD_DEFS.items():
        cfg = message_config.get_reply_config(action) or {}
        field_list = []
        for name, fdef in fields.items():
            fcfg = cfg.get(name, {})
            dcfg = reply_defaults.get(action, {}).get(name, {})
            field_list.append({
                "name": name,
                "type": fdef.get("type", "string"),
                "required": fdef.get("required", False),
                "runtime": fdef.get("runtime", False),
                "options": list(fdef.get("options", {}).keys()),
                "present": fcfg.get("present", True),
                "value": fcfg.get("value"),
                "value_present": fcfg.get("value_present", True),
                "default": {
                    "present": dcfg.get("present", True),
                    "value": dcfg.get("value"),
                    "value_present": dcfg.get("value_present", True),
                },
            })
        messages[_reply_key(action)] = {"fields": field_list, "reply": True,
                                        "skip_validation": message_config.get_skip_validation(action),
                                        "custom_fields": message_config.get_reply_custom_fields(action)}
    return {"groups": MSG_GROUPS + REPLY_GROUPS, "messages": messages}


@app.post("/api/message-config/reset")
async def api_reset_message_config():
    message_config.reset_defaults()
    message_config.reset_reply_defaults()
    return {"ok": True}


@app.post("/api/message-config/{action}")
async def api_set_message_config(action: str, request: Request):
    body = await request.json()
    if not isinstance(body, dict):
        body = {}
    fields = body.get("fields", {})
    custom = body.get("custom_fields")
    skip_validation = body.get("skip_validation")
    if action in message_config.get_all():
        message_config.set_config(action, fields)
        if custom is not None:
            message_config.set_custom_fields(action, custom)
        return {"ok": True}
    bare = _reply_action(action)
    if bare in message_config.get_reply_all():
        message_config.set_reply_config(bare, fields)
        if custom is not None:
            message_config.set_reply_custom_fields(bare, custom)
        if skip_validation is not None:
            message_config.set_skip_validation(bare, bool(skip_validation))
        return {"ok": True}
    raise HTTPException(status_code=404, detail="Unknown message action")


@app.post("/api/charge-points/{charge_box_id}/send-configured")
async def api_send_configured(charge_box_id: str, action: str):
    handler = get_connection(charge_box_id)
    if handler is None: raise HTTPException(status_code=404, detail="Charge point not online")
    if action not in message_config.get_all():
        raise HTTPException(status_code=400, detail="Unknown message action")
    resp = await handler.send_from_config(action)
    return {"status": getattr(resp, "status", None) or "sent"}


@app.post("/api/message-config/{action}/validate")
async def api_validate_custom_message(action: str, request: Request, version: str = ""):
    """校验自定义报文：自动调整格式并返回每处不符的字段与原因"""
    body = await request.json()
    ver = version or (body.get("version") if isinstance(body, dict) else "") or "1.6"
    if not ocpp_protocol.has_action(ver, action):
        raise HTTPException(status_code=404,
                            detail=f"OCPP {ver} 没有 {action} 这个请求报文")
    raw = body.get("payload") if isinstance(body, dict) else body
    allow_extra = bool(body.get("allow_extra")) if isinstance(body, dict) else False
    allow_missing = bool(body.get("allow_missing")) if isinstance(body, dict) else False
    allow_type_change = bool(body.get("allow_type_change")) if isinstance(body, dict) else False
    allow_invalid_value = bool(body.get("allow_invalid_value")) if isinstance(body, dict) else False
    return message_config.validate_custom_message(
        action, raw, allow_extra=allow_extra, allow_missing=allow_missing,
        allow_type_change=allow_type_change, allow_invalid_value=allow_invalid_value,
        version=ver)


@app.post("/api/charge-points/{charge_box_id}/send-custom")
async def api_send_custom(charge_box_id: str, action: str, request: Request):
    """校验通过后发送自定义 CALL 报文"""
    handler = get_connection(charge_box_id)
    if handler is None:
        raise HTTPException(status_code=404, detail="Charge point not online")
    version = getattr(handler, "version", "1.6")
    if not ocpp_protocol.has_action(version, action):
        raise HTTPException(status_code=400,
                            detail=f"OCPP {version} 没有 {action} 这个请求报文")
    body = await request.json()
    raw = body.get("payload") if isinstance(body, dict) else body
    allow_extra = bool(body.get("allow_extra")) if isinstance(body, dict) else False
    allow_missing = bool(body.get("allow_missing")) if isinstance(body, dict) else False
    allow_type_change = bool(body.get("allow_type_change")) if isinstance(body, dict) else False
    allow_invalid_value = bool(body.get("allow_invalid_value")) if isinstance(body, dict) else False
    allow_json_error = bool(body.get("allow_json_error")) if isinstance(body, dict) else False
    result = message_config.validate_custom_message(
        action, raw, allow_extra=allow_extra, allow_missing=allow_missing,
        allow_type_change=allow_type_change, allow_invalid_value=allow_invalid_value,
        version=version)
    if not result["ok"]:
        if allow_json_error and any(e.get("rule") == "json" for e in result["errors"]):
            text = raw.strip() if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
            await handler.send_raw(text)
            return {"status": "sent-raw", "raw": text,
                    "note": "JSON 语法错误，已原样发送；未校验字段，无法配对充电桩应答"}
        raise HTTPException(status_code=422, detail={"errors": result["errors"],
                                                    "warnings": result["warnings"]})
    await handler.send_custom_message(action, result["payload"])
    return {"status": "sent", "action": action, "payload": result["payload"],
            "warnings": result["warnings"]}


# ==================== 更新检测 API ====================

@app.get("/api/update-notice")
async def api_update_notice():
    """更新完成提示（前端页面加载时轮询一次）"""
    return {"updated": UPDATE_NOTICE is not None, "version": UPDATE_NOTICE}


@app.get("/api/check-update")
async def api_check_update(source: str = "github"):
    global _current_version, _latest_info, _download_path
    current = VERSION
    _current_version = current
    _download_path = Path(tempfile.gettempdir()) / f"ocpp_update_{current}.zip"
    selected = next((s for s in SOURCES if s["name"].lower() == source.lower()), SOURCES[0])
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(selected["api"], headers=selected.get("headers", {}))
            if resp.status_code != 200:
                return {"current": current, "latest": None, "update_available": False, "error": f"{selected['name']} API unavailable", "source": selected["name"]}
            data = resp.json()
            latest_tag = data["tag_name"]
            body, html_url = data.get("body", ""), data.get("html_url", "")
            asset_url = next((a.get("browser_download_url", "") for a in data.get("assets", []) if a["name"].endswith(".zip")), None)
            try:
                update_available = Version(latest_tag.lstrip("v")) > Version(current.lstrip("v"))
            except Exception:
                update_available = latest_tag != current
            _latest_info = {"tag": latest_tag, "body": body, "url": html_url, "download_url": asset_url, "source": selected["name"]}
            return {"current": current, "latest": latest_tag, "update_available": update_available and asset_url is not None,
                    "body": body, "url": html_url, "source": selected["name"]}
    except Exception as e:
        return {"current": current, "latest": None, "update_available": False, "error": str(e), "source": selected["name"]}


@app.post("/api/do-update")
async def api_do_update():
    global _latest_info, _download_path, _download_progress
    _download_progress = 0
    if not _latest_info or not _latest_info["download_url"]:
        return {"ok": False, "error": "No update info available"}
    try:
        async with httpx.AsyncClient(timeout=300, follow_redirects=True) as client:
            async with client.stream("GET", _latest_info["download_url"]) as resp:
                if resp.status_code != 200:
                    _download_progress = 0
                    return {"ok": False, "error": f"Download failed: HTTP {resp.status_code}"}
                total = int(resp.headers.get("content-length", 0))
                downloaded = 0
                with open(_download_path, "wb") as f:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        f.write(chunk)
                        downloaded += len(chunk)
                        if total > 0:
                            _download_progress = int(downloaded / total * 100)
                _download_progress = 100
        return {"ok": True, "message": "Download complete"}
    except Exception as e:
        _download_progress = 0
        return {"ok": False, "error": str(e)}


@app.get("/api/download-progress")
async def api_download_progress():
    return {"progress": _download_progress}


@app.post("/api/apply-update")
async def api_apply_update():
    global _download_path
    if not _download_path or not _download_path.exists():
        return {"ok": False, "error": "No download available"}
    # 开发模式保护：python 解释器运行时拒绝自更新
    if "python" in os.path.basename(sys.executable).lower():
        return {"ok": False, "error": "开发模式不支持自更新，请使用打包后的 exe"}
    try:
        if getattr(sys, "frozen", False):
            # 打包后：exe 所在目录即安装目录，就地替换
            base_dir = Path(os.path.dirname(sys.executable))
            target_dir = base_dir
            dist_new = base_dir / "dist_new"
        else:
            base_dir = Path(__file__).parent.parent
            target_dir = base_dir / "dist" / "ocppv16_server"
            dist_new = base_dir / "dist_new"
        if dist_new.exists():
            shutil.rmtree(dist_new, ignore_errors=True)
        with zipfile.ZipFile(_download_path, 'r') as zf:
            zf.extractall(dist_new)
        # 找到 ocppv16_server 目录
        extracted_dir = dist_new
        for item in dist_new.iterdir():
            if item.is_dir() and 'ocppv16_server' in item.name:
                extracted_dir = item
                break
        exe_name = "ocpp_server.exe"
        bat = dist_new / "update.bat"
        bat.write_text(f"""@echo off
chcp 65001 >nul
title Updating OCPP Server...
timeout /t 2 /nobreak >nul
taskkill /f /im {exe_name} >nul 2>&1
timeout /t 1 /nobreak >nul
xcopy /e /y "{extracted_dir}\\*" "{target_dir}\\" >nul
start "" "{target_dir / exe_name}"
timeout /t 1 /nobreak >nul
rmdir /s /q "{dist_new}" >nul
del "{_download_path}" >nul 2>&1
del "%~f0" >nul 2>&1
""")
        # 写更新完成标记，重启后前端弹窗提示
        new_version = (_latest_info or {}).get("tag", "") or VERSION
        flag_path = os.path.join(os.path.dirname(sys.executable), "updated_flag.txt")
        try:
            with open(flag_path, "w", encoding="utf-8") as f:
                f.write(new_version)
        except Exception:
            pass
        import subprocess
        subprocess.Popen(str(bat), shell=True, creationflags=subprocess.CREATE_NEW_CONSOLE if hasattr(subprocess, "CREATE_NEW_CONSOLE") else 0)
        return {"ok": True, "message": "Update started"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ---------- 防火墙检测与放行 ----------

_tls_enabled = lambda: (settings.tls_mode or "auto").strip().lower() not in (  # noqa: E731
    "0", "off", "false", "no", "disable", "disabled")

_checked_ports = lambda: ([settings.web_port, settings.ws_port] +  # noqa: E731
                           ([settings.ws_tls_port] if _tls_enabled() and settings.ws_tls_port
                            and settings.ws_tls_port != settings.ws_port else []))


@app.get("/api/netcheck")
async def api_netcheck():
    """防火墙状态与端口放行检查（免管理员，子进程读 COM）"""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: netcheck.check(_checked_ports()))


@app.post("/api/firewall/allow")
async def api_firewall_allow():
    """UAC 提权添加入站放行规则（阻塞直到用户确认或取消）"""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: netcheck.add_allow_rule(_checked_ports()))


# ---------- 测试用例执行 ----------

def _require_online_cp(charge_box_id: str):
    cp = get_connection(charge_box_id)
    if not cp:
        raise HTTPException(status_code=400, detail="充电桩不在线")
    return cp


@app.get("/api/testcases")
async def api_testcases():
    """内置测试用例列表（按模块分组）"""
    return test_runner.list_modules()


@app.get("/api/testcases/{case_id}")
async def api_testcase_detail(case_id: str):
    """单条用例详情（含 setup/steps/cleanup）"""
    case = test_runner.get_case(case_id)
    if not case:
        raise HTTPException(status_code=404, detail="用例不存在")
    return case


@app.post("/api/charge-points/{charge_box_id}/test/setup")
async def api_test_setup(charge_box_id: str, body: dict = Body(...)):
    """执行用例前置步骤（按顺序，任一失败即中止）"""
    cp = _require_online_cp(charge_box_id)
    case_id = body.get("caseId", "")
    return await test_runner.run_setup(cp, case_id)


@app.post("/api/charge-points/{charge_box_id}/test/step")
async def api_test_step(charge_box_id: str, body: dict = Body(...)):
    """执行单个测试步骤；body.async=true 时后台执行，返回 jobId"""
    cp = _require_online_cp(charge_box_id)
    case_id = body.get("caseId", "")
    index = int(body.get("index", 0))
    if body.get("async"):
        return test_runner.start_step_job(cp, case_id, index)
    return await test_runner.run_step(cp, case_id, index)


@app.get("/api/charge-points/{charge_box_id}/test/job/{job_id}")
async def api_test_job(charge_box_id: str, job_id: str):
    """查询异步步骤任务结果"""
    return test_runner.get_step_job(charge_box_id, job_id)


@app.get("/api/charge-points/{charge_box_id}/test/result/{case_id}")
async def api_test_case_result(charge_box_id: str, case_id: str):
    """已执行用例的结果（用于切换用例后回显，直到清除测试结果）"""
    result = test_runner.get_case_result(charge_box_id, case_id)
    if not result:
        raise HTTPException(status_code=404, detail="该用例暂无执行结果")
    return result


@app.post("/api/charge-points/{charge_box_id}/test/cleanup")
async def api_test_cleanup(charge_box_id: str, body: dict = Body(...)):
    """执行用例清理步骤，恢复现场"""
    cp = _require_online_cp(charge_box_id)
    case_id = body.get("caseId", "")
    return await test_runner.run_cleanup(cp, case_id)


@app.post("/api/charge-points/{charge_box_id}/test/batch-start")
async def api_test_batch_start(charge_box_id: str, body: dict = Body(...)):
    """启动批量执行（选中的用例逐条跑 setup → steps → cleanup）"""
    cp = _require_online_cp(charge_box_id)
    case_ids = body.get("caseIds") or []
    return await test_runner.start_batch(cp, case_ids)


@app.post("/api/charge-points/{charge_box_id}/test/batch-pause")
async def api_test_batch_pause(charge_box_id: str):
    """暂停批量执行（当前用例完成后停止）"""
    return test_runner.pause_batch(charge_box_id)


@app.get("/api/charge-points/{charge_box_id}/test/batch-status")
async def api_test_batch_status(charge_box_id: str):
    """批量执行进度与各用例判定摘要"""
    return test_runner.batch_status(charge_box_id)


@app.post("/api/charge-points/{charge_box_id}/test/batch-clear")
async def api_test_batch_clear(charge_box_id: str):
    """清除批量结果"""
    return test_runner.clear_batch(charge_box_id)


@app.post("/api/charge-points/{charge_box_id}/test/input")
async def api_test_input(charge_box_id: str, body: dict = Body(...)):
    """提交实桩录入数据（Prompt 步骤）"""
    return test_runner.submit_input(
        charge_box_id,
        body.get("caseId", ""),
        int(body.get("stepIndex", 0)),
        body.get("values") or {},
    )


@app.post("/api/charge-points/{charge_box_id}/test/batch-confirm")
async def api_test_batch_confirm(charge_box_id: str, body: dict = Body(...)):
    """批跑运行到需确认用例时：确认继续 / 取消跳过"""
    return test_runner.batch_confirm(
        charge_box_id,
        body.get("caseId", ""),
        bool(body.get("ok")),
    )


@app.get("/api/charge-points/{charge_box_id}/test/export")
async def api_test_export(charge_box_id: str):
    """导出执行结果 Excel（每个用例一个 sheet）"""
    data = test_runner.build_export(charge_box_id)
    if not data:
        raise HTTPException(status_code=400, detail="暂无可导出的测试结果")
    content, filename = data
    from urllib.parse import quote
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=ocpp_test_results.xlsx; filename*=UTF-8''{quote(filename)}"},
    )

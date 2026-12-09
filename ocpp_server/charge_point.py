"""
OCPP 1.6 ChargePoint 消息处理器
每个充电桩连接对应一个此类的实例
"""

import asyncio
import json
import logging
import random
import re
from datetime import datetime, timezone

from ocpp.routing import on
from ocpp.v16 import ChargePoint as BaseChargePoint
from ocpp.v16 import call, call_result
from ocpp.v16.enums import (
    Action,
    AuthorizationStatus,
    RegistrationStatus,
)
from ocpp.exceptions import ValidationError
from ocpp.charge_point import snake_to_camel_case
from ocpp.messages import CallResult as OcppCallResult, validate_payload
from uuid import uuid4

from models.database import async_session
from services import cp_service, auth_service, transaction_service
from .message_bus import publish, publish_raw, OcppMessage
from . import handler_config, message_config
from .message_config import expand_dotted

logger = logging.getLogger("ocpp_server")


def _safe_iso(value) -> datetime:
    """容错解析 ISO 8601（violation_check 开启时可能收到脏值，回退到当前时间）"""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return datetime.now(tz=timezone.utc)


class ChargePointHandler(BaseChargePoint):
    """处理单个充电桩的 OCPP 消息"""

    def __init__(self, charge_box_id: str, connection):
        super().__init__(charge_box_id, connection, response_timeout=10)
        self._charge_point_db_id: int | None = None
        self._pending_actions: dict[str, str] = {}
        self._last_violations: list[dict] = []

    @property
    def version(self) -> str:
        """协商到的 OCPP 版本："1.6" 或 "2.0.1"""
        return self._ocpp_version

    async def route_message(self, raw_msg):
        """覆写 route_message，捕获所有入站消息（包括 CALLRESULT）"""
        msg = json.loads(raw_msg) if isinstance(raw_msg, str) else raw_msg
        raw_str = raw_msg if isinstance(raw_msg, str) else json.dumps(raw_msg)
        publish_raw(self.id, "IN", raw_str)
        msg_type, msg_id = msg[0], msg[1]
        if msg_type in (3, 4):
            action = self._pending_actions.pop(msg_id, None)
            payload = msg[2] if len(msg) > 2 else {}
            type_name = "CALLRESULT" if msg_type == 3 else "CALLERROR"
            display_payload = payload if payload else {"raw": raw_msg if isinstance(raw_msg, str) else json.dumps(raw_msg)}
            publish(OcppMessage(charge_box_id=self.id, direction="IN",
                                action=f"{action} ({type_name})" if action else f"[{type_name}]",
                                payload=display_payload, msg_type=msg_type, uid=str(msg_id)))
        await super().route_message(raw_msg)

    def _soft_validate_payload(self, msg) -> list[dict]:
        """非阻断式 schema 诊断：返回违规字段列表（不抛异常）"""
        try:
            from ocpp.messages import get_validator
            validator = get_validator(2, msg.action, self._ocpp_version)
            errors = sorted(validator.iter_errors(msg.payload),
                            key=lambda e: [str(p) for p in e.absolute_path])
        except Exception as e:
            logger.warning(f"[{self.id}] 软校验无法执行: {e}")
            return []
        result = []
        for err in errors:
            path = ".".join(str(p) for p in err.absolute_path) or "(root)"
            val = err.instance
            if isinstance(val, (dict, list)):
                val = str(val)[:80]
            result.append({"field": path, "value": str(val)[:80], "message": err.message[:160]})
        return result

    async def _handle_call(self, msg):
        """覆写 _handle_call：
        1. violation_check 开关打开时不校验入站报文，直接进入处理器
        2. handler 返回 None（Drop / 已裸发）时库会崩，这里拦截
        """
        handlers = self.route_map.get(msg.action)
        skip_set = False
        self._last_violations = []
        if handlers is not None and message_config.get_skip_validation(msg.action):
            # 软校验：放行但仍诊断违规字段
            self._last_violations = self._soft_validate_payload(msg)
            if self._last_violations:
                desc = "; ".join(f"{v['field']}={v['value']}" for v in self._last_violations)
                logger.warning(f"[{self.id}] {msg.action} 违规字段（已放行）: {desc}")
                publish(OcppMessage(charge_box_id=self.id, direction="IN",
                                    action=f"{msg.action} ⚠违规放行",
                                    payload={"violations": self._last_violations}))
            else:
                logger.info(f"[{self.id}] {msg.action}: violation_check 开启，入站报文无违规")
            if not handlers.get("_skip_schema_validation"):
                handlers["_skip_schema_validation"] = True
                skip_set = True
                logger.info(f"[{self.id}] {msg.action}: violation_check 开启，跳过入站校验")
        try:
            return await super()._handle_call(msg)
        except TypeError as e:
            # ocpp 库 serialize_as_dict(None) 抛出的 TypeError → 视为“不发送响应”
            if "asdict" in str(e):
                logger.info(f"[{self.id}] {msg.action}: 应答被丢弃（Drop / 裸发）")
                return None
            raise
        finally:
            if skip_set:
                handlers["_skip_schema_validation"] = False

    async def _send(self, message):
        """覆写 _send，捕获所有发出的消息"""
        publish_raw(self.id, "OUT", message)
        parsed = json.loads(message)
        msg_type, msg_id = parsed[0], parsed[1]
        action = parsed[2] if len(parsed) > 2 and isinstance(parsed[2], str) else None
        payload = parsed[3] if len(parsed) > 3 else parsed[2] if len(parsed) > 2 and isinstance(parsed[2], dict) else {}
        if msg_type == 2 and action:
            self._pending_actions[msg_id] = action
        if msg_type in (3, 4) and not action:
            action = self._pending_actions.pop(msg_id, None)
        msg_type_name = {2: "CALL", 3: "CALLRESULT", 4: "CALLERROR"}.get(msg_type, str(msg_type))
        publish(OcppMessage(
            charge_box_id=self.id, direction="OUT",
            action=f"{action} ({msg_type_name})" if action else f"[{msg_type_name}]",
            payload=payload if isinstance(payload, dict) else {"raw": str(payload)}, msg_type=msg_type,
            uid=str(msg_id),
        ))
        await super()._send(message)

    # ==================== Core Profile 上行消息 ====================

    @on(Action.boot_notification)
    async def on_boot_notification(self, charge_point_vendor: str, charge_point_model: str, call_unique_id: str = None, **kwargs):
        logger.info(f"[{self.id}] BootNotification: vendor={charge_point_vendor}, model={charge_point_model}")
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="BootNotification (CALL)",
                            payload={"charge_point_vendor": charge_point_vendor, "charge_point_model": charge_point_model, **kwargs}))
        cfg = handler_config.get_config("boot")
        status = RegistrationStatus.accepted
        interval = 60
        if cfg:
            status = RegistrationStatus.accepted if cfg.status == "Accepted" else RegistrationStatus.pending if cfg.status == "Pending" else RegistrationStatus.rejected
            interval = cfg.interval
            if cfg.behavior == "Delay" and cfg.delay > 0:
                await asyncio.sleep(cfg.delay)
            if cfg.behavior == "Drop":
                return None
        async with async_session() as db:
            cp = await cp_service.register_or_update(
                db=db, charge_box_id=self.id,
                vendor=charge_point_vendor, model=charge_point_model,
                serial_number=kwargs.get("charge_point_serial_number"),
                firmware_version=kwargs.get("firmware_version"),
                iccid=kwargs.get("iccid"), imsi=kwargs.get("imsi"),
                meter_type=kwargs.get("meter_type"),
            )
            self._charge_point_db_id = cp.id
            await db.commit()
        params = {"current_time": datetime.now(tz=timezone.utc).isoformat(),
                  "interval": interval, "status": status}
        return await self._reply_configured("BootNotification", call_result.BootNotification, params, call_unique_id)

    @on(Action.heartbeat)
    async def on_heartbeat(self, call_unique_id: str = None, **kwargs):
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="Heartbeat (CALL)", payload={}))
        if not await self._apply_handler_behavior("heartbeat"):
            return None
        async with async_session() as db:
            await cp_service.update_heartbeat(db, self.id)
            await db.commit()
        params = {"current_time": datetime.now(tz=timezone.utc).isoformat()}
        return await self._reply_configured("Heartbeat", call_result.Heartbeat, params, call_unique_id)

    @on(Action.authorize)
    async def on_authorize(self, id_tag: str, call_unique_id: str = None, **kwargs):
        logger.info(f"[{self.id}] Authorize: id_tag={id_tag}")
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="Authorize (CALL)", payload={"id_tag": id_tag, **kwargs}))
        cfg = handler_config.get_config("authorize")
        if cfg:
            if cfg.behavior == "Delay" and cfg.delay > 0:
                await asyncio.sleep(cfg.delay)
            if cfg.behavior == "Drop":
                return None
        if cfg and cfg.status != "Accepted":
            logger.info(f"[{self.id}] Authorize overridden: {cfg.status}")
            final_status = cfg.status
        else:
            async with async_session() as db:
                final_status = await auth_service.authorize(db, id_tag)
                await db.commit()
        params = {"id_tag_info.status": final_status}
        if cfg and cfg.cert_status and cfg.cert_status != "None":
            params["id_tag_info.certificate_status"] = cfg.cert_status
        return await self._reply_configured("Authorize", call_result.Authorize, params, call_unique_id)

    @on(Action.start_transaction)
    async def on_start_transaction(self, connector_id: int, id_tag: str, meter_start: int, timestamp: str, call_unique_id: str = None, **kwargs):
        logger.info(f"[{self.id}] StartTransaction: connector={connector_id}, id_tag={id_tag}, meter_start={meter_start}")
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="StartTransaction (CALL)",
                            payload={"connector_id": connector_id, "id_tag": id_tag, "meter_start": meter_start, "timestamp": timestamp, **kwargs}))
        cfg = handler_config.get_config("start_tx")
        auth_status = AuthorizationStatus.accepted
        if cfg:
            auth_map = {"Accepted": AuthorizationStatus.accepted, "Blocked": AuthorizationStatus.blocked,
                         "Expired": AuthorizationStatus.expired, "Invalid": AuthorizationStatus.invalid,
                         "ConcurrentTx": AuthorizationStatus.concurrent_tx}
            auth_status = auth_map.get(cfg.status, AuthorizationStatus.accepted)
            if cfg.behavior == "Delay" and cfg.delay > 0:
                await asyncio.sleep(cfg.delay)
            if cfg.behavior == "Drop":
                return None
        async with async_session() as db:
            if self._charge_point_db_id is None:
                cp = await cp_service.get_by_charge_box_id(db, self.id)
                if cp: self._charge_point_db_id = cp.id
            tx_id = await transaction_service.start_transaction(
                db=db, charge_point_id=self._charge_point_db_id or 0,
                connector_id=connector_id, id_tag=id_tag, meter_start=meter_start,
                start_timestamp=_safe_iso(timestamp))
            await cp_service.update_connector_status(db, self._charge_point_db_id or 0, connector_id, "Charging")
            await db.commit()
        params = {"transaction_id": tx_id, "id_tag_info.status": auth_status}
        return await self._reply_configured("StartTransaction", call_result.StartTransaction, params, call_unique_id)

    @on(Action.stop_transaction)
    async def on_stop_transaction(self, transaction_id: int, timestamp: str, meter_stop: int, call_unique_id: str = None, **kwargs):
        reason = kwargs.get("reason", "Local")
        logger.info(f"[{self.id}] StopTransaction: tx={transaction_id}, meter_stop={meter_stop}, reason={reason}")
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="StopTransaction (CALL)",
                            payload={"transaction_id": transaction_id, "meter_stop": meter_stop, "reason": reason, "timestamp": timestamp, **kwargs}))
        cfg = handler_config.get_config("stop_tx")
        if cfg:
            if cfg.behavior == "Delay" and cfg.delay > 0:
                await asyncio.sleep(cfg.delay)
            if cfg.behavior == "Drop":
                return None
        async with async_session() as db:
            outcome = await transaction_service.stop_transaction(
                db=db, transaction_id=transaction_id, meter_stop=meter_stop,
                end_timestamp=_safe_iso(timestamp), stop_reason=reason,
                violations=self._last_violations or None)
            if outcome != "stopped":
                # 乱序/重试：不报错给桩（协议只要求受理），但要在报文流里留下可观测记录
                publish(OcppMessage(charge_box_id=self.id, direction="IN",
                                    action=f"StopTransaction ⚠{outcome}",
                                    payload={"transaction_id": transaction_id,
                                             "meter_stop": meter_stop}))
                logger.warning(f"[{self.id}] StopTransaction 未能落库：{outcome} "
                               f"(transactionId={transaction_id})")
            tx = await transaction_service.get_by_transaction_id(db, transaction_id)
            if outcome == "stopped" and tx and self._charge_point_db_id:
                await cp_service.update_connector_status(db, self._charge_point_db_id, tx.connector_id, "Available")
            await db.commit()
        params = {}
        if cfg and cfg.status and cfg.status != "Accepted":
            params["id_tag_info.status"] = cfg.status
        return await self._reply_configured("StopTransaction", call_result.StopTransaction, params, call_unique_id)

    @on(Action.meter_values)
    async def on_meter_values(self, connector_id: int, meter_value: list, call_unique_id: str = None, **kwargs):
        transaction_id = kwargs.get("transaction_id")
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="MeterValues (CALL)",
                            payload={"connector_id": connector_id, **kwargs, "meter_value": meter_value}))
        if not await self._apply_handler_behavior("meter"):
            return None
        skipped = 0
        async with async_session() as db:
            for sample in meter_value or []:
                if not isinstance(sample, dict):
                    continue
                stored = await transaction_service.add_meter_value(
                    db=db, transaction_id=transaction_id or 0, connector_id=connector_id,
                    timestamp=_safe_iso(sample.get("timestamp")), value=sample)
                if not stored:
                    skipped += 1
            await db.commit()
        if skipped:
            publish(OcppMessage(charge_box_id=self.id, direction="IN",
                                action=f"MeterValues ⚠{skipped} 条采样未入库",
                                payload={"transaction_id": transaction_id,
                                         "connector_id": connector_id}))
            logger.warning(f"[{self.id}] MeterValues: {skipped} 条采样指向未知交易 "
                           f"transactionId={transaction_id}，未入库")
        return await self._reply_configured("MeterValues", call_result.MeterValues, {}, call_unique_id)

    @on(Action.status_notification)
    async def on_status_notification(self, connector_id: int, error_code: str, status: str, call_unique_id: str = None, **kwargs):
        logger.info(f"[{self.id}] StatusNotification: connector={connector_id}, status={status}, error={error_code}")
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="StatusNotification (CALL)",
                            payload={"connector_id": connector_id, "error_code": error_code, "status": status, **kwargs}))
        if not await self._apply_handler_behavior("status"):
            return None
        async with async_session() as db:
            if self._charge_point_db_id is None:
                cp = await cp_service.get_by_charge_box_id(db, self.id)
                if cp: self._charge_point_db_id = cp.id
            if self._charge_point_db_id:
                await cp_service.update_connector_status(db, self._charge_point_db_id, connector_id, status, error_code)
            await db.commit()
        return await self._reply_configured("StatusNotification", call_result.StatusNotification, {}, call_unique_id)

    @on(Action.data_transfer)
    async def on_data_transfer(self, vendor_id: str, call_unique_id: str = None, **kwargs):
        logger.info(f"[{self.id}] DataTransfer: vendor={vendor_id}")
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="DataTransfer (CALL)",
                            payload={"vendor_id": vendor_id, **kwargs}))
        cfg = handler_config.get_config("data_transfer")
        status = cfg.status if cfg and cfg.status else "Accepted"
        if not await self._apply_handler_behavior("data_transfer"):
            return None
        params = {"status": status}
        return await self._reply_configured("DataTransfer", call_result.DataTransfer, params, call_unique_id)

    @on(Action.diagnostics_status_notification)
    async def on_diagnostics_status_notification(self, status: str, call_unique_id: str = None):
        logger.info(f"[{self.id}] DiagnosticsStatusNotification: status={status}")
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="DiagnosticsStatusNotification (CALL)", payload={"status": status}))
        if not await self._apply_handler_behavior("diagnostics"):
            return None
        return await self._reply_configured("DiagnosticsStatusNotification", call_result.DiagnosticsStatusNotification, {}, call_unique_id)

    @on(Action.firmware_status_notification)
    async def on_firmware_status_notification(self, status: str, call_unique_id: str = None):
        logger.info(f"[{self.id}] FirmwareStatusNotification: status={status}")
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="FirmwareStatusNotification (CALL)", payload={"status": status}))
        if not await self._apply_handler_behavior("firmware"):
            return None
        return await self._reply_configured("FirmwareStatusNotification", call_result.FirmwareStatusNotification, {}, call_unique_id)

    @on(Action.log_status_notification)
    async def on_log_status_notification(self, status: str, call_unique_id: str = None, **kwargs):
        logger.info(f"[{self.id}] LogStatusNotification: status={status}")
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="LogStatusNotification (CALL)",
                            payload={"status": status, **kwargs}))
        if not await self._apply_handler_behavior("log_status"):
            return None
        return await self._reply_configured("LogStatusNotification", call_result.LogStatusNotification, {}, call_unique_id)

    # ==================== 远程命令 ====================

    async def _send_configured(self, action: str, call_cls, params: dict):
        """按 Messages 页配置构建 payload：合法走 ocpp 库，非法裸发"""
        payload = message_config.build_payload(action, params)
        custom = message_config.get_custom_payload(action)
        if custom:
            logger.info(f"[{self.id}] {action} 含 {len(custom)} 个自定义字段，直接裸发")
            return await self._raw_call(action, payload, extra=custom)
        if message_config.has_null_value(payload):
            logger.warning(f"[{self.id}] {action} 含 null 值（库会剥除），改裸发")
            return await self._raw_call(action, payload)
        try:
            return await self.call(call_cls(**payload))
        except (TypeError, ValidationError) as e:
            logger.warning(f"[{self.id}] {action} 校验失败，改裸发: {e}")
            return await self._raw_call(action, payload)

    async def _raw_call(self, action: str, payload: dict, extra: dict = None):
        """裸发 CALL 报文（绕过 schema 校验，camelCase 键），不等待响应

        extra：自定义字段，键名原样、按顺序追加在默认字段之后
        """
        msg_id = str(uuid4())
        camel = snake_to_camel_case(payload)
        if extra:
            camel.update(extra)
        raw = json.dumps([2, msg_id, action, camel], separators=(",", ":"))
        logger.info(f"[{self.id}] Raw send [{action}]: {raw[:300]}")
        publish(OcppMessage(charge_box_id=self.id, direction="OUT",
                            action=f"{action} (CALL) [raw]",
                            payload=camel, msg_type=2))
        self._pending_actions[msg_id] = action
        await self._connection.send(raw)
        return None

    async def _raw_result(self, action: str, payload: dict, msg_id: str = None, extra: dict = None):
        """裸发 CALLRESULT（绕过 schema 校验，camelCase 嵌套键）"""
        reply_id = msg_id or str(uuid4())
        camel = snake_to_camel_case(expand_dotted(payload))
        if extra:
            camel.update(extra)
        raw = json.dumps([3, reply_id, camel], separators=(",", ":"))
        logger.info(f"[{self.id}] Raw result [{action}]: {raw[:300]}")
        publish(OcppMessage(charge_box_id=self.id, direction="OUT",
                            action=f"{action} (CALLRESULT) [raw]",
                            payload=camel, msg_type=3))
        await self._connection.send(raw)
        return None

    async def _reply_configured(self, action: str, result_cls, params: dict, call_unique_id: str = None):
        """按应答配置构建 CALLRESULT：合法返回对象（库发送），非法裸发并返回 None"""
        payload = message_config.build_reply_payload(action, params)
        custom = message_config.get_reply_custom_payload(action)
        if custom:
            logger.info(f"[{self.id}] {action}.conf 含 {len(custom)} 个自定义字段，直接裸发")
            return await self._raw_result(action, payload, call_unique_id, extra=custom)
        if message_config.has_null_value(payload):
            logger.warning(f"[{self.id}] {action}.conf 含 null 值，改裸发")
            return await self._raw_result(action, payload, call_unique_id)
        kwargs = expand_dotted(payload)
        try:
            obj = result_cls(**kwargs)
        except TypeError as e:
            logger.warning(f"[{self.id}] {action}.conf 构造失败，改裸发: {e}")
            return await self._raw_result(action, payload, call_unique_id)
        # 预校验：库发送前会再验一次，失败会转 CALLERROR，所以这里提前判断
        try:
            stub = OcppCallResult(unique_id="precheck", payload=snake_to_camel_case(kwargs), action=action)
            await validate_payload(stub, "1.6")
        except Exception as e:
            logger.warning(f"[{self.id}] {action}.conf 校验失败，改裸发: {e}")
            return await self._raw_result(action, payload, call_unique_id)
        return obj

    async def _apply_handler_behavior(self, action: str) -> bool:
        """应用 Handler 页的 Delay / Drop；返回 False 表示不应继续应答"""
        cfg = handler_config.get_config(action)
        if not cfg:
            return True
        if cfg.behavior == "Delay" and cfg.delay > 0:
            await asyncio.sleep(cfg.delay)
        return cfg.behavior != "Drop"

    async def send_from_config(self, action: str):
        """纯配置发送（Messages 页用，不带调用参数覆盖）"""
        call_cls = getattr(call, action)
        return await self._send_configured(action, call_cls, {})

    async def send_reset(self, reset_type: str = "Soft"):
        resp = await self._send_configured("Reset", call.Reset, {"type": reset_type})
        return getattr(resp, "status", None)

    async def send_remote_start(self, id_tag: str, connector_id: int = 1):
        resp = await self._send_configured("RemoteStartTransaction", call.RemoteStartTransaction,
                                           {"id_tag": id_tag, "connector_id": connector_id})
        return getattr(resp, "status", None)

    async def send_remote_stop(self, transaction_id: int):
        resp = await self._send_configured("RemoteStopTransaction", call.RemoteStopTransaction,
                                           {"transaction_id": transaction_id})
        return getattr(resp, "status", None)

    async def send_change_configuration(self, key: str, value: str):
        resp = await self._send_configured("ChangeConfiguration", call.ChangeConfiguration,
                                           {"key": key, "value": value})
        return getattr(resp, "status", None)

    async def send_get_configuration(self, key=None):
        return await self._send_configured("GetConfiguration", call.GetConfiguration, {"key": key})

    async def send_clear_cache(self):
        resp = await self._send_configured("ClearCache", call.ClearCache, {})
        return getattr(resp, "status", None)

    async def send_unlock_connector(self, connector_id: int):
        resp = await self._send_configured("UnlockConnector", call.UnlockConnector,
                                           {"connector_id": connector_id})
        return getattr(resp, "status", None)

    async def send_change_availability(self, connector_id: int, availability_type: str = "Operative"):
        resp = await self._send_configured("ChangeAvailability", call.ChangeAvailability,
                                           {"connector_id": connector_id, "type": availability_type})
        return getattr(resp, "status", None)

    async def send_trigger_message(self, requested_message: str, connector_id: int = None):
        params = {"requested_message": requested_message}
        if connector_id is not None:
            params["connector_id"] = connector_id
        try:
            await asyncio.wait_for(
                self._send_configured("TriggerMessage", call.TriggerMessage, params), timeout=10)
        except asyncio.TimeoutError:
            logger.warning(f"[{self.id}] TriggerMessage timeout")
            return None
        return "Accepted"

    async def send_update_firmware(self, location: str, retrieve_date: str, retries: int = 1, retry_interval: int = 60):
        resp = await self._send_configured("UpdateFirmware", call.UpdateFirmware, {
            "location": location, "retrieve_date": retrieve_date,
            "retries": retries, "retry_interval": retry_interval})
        return "Accepted" if resp is not None else None

    async def send_get_diagnostics(self, location: str, retries: int = 1, retry_interval: int = 60, start_time: str = None, stop_time: str = None):
        return await self._send_configured("GetDiagnostics", call.GetDiagnostics, {
            "location": location, "retries": retries, "retry_interval": retry_interval,
            "start_time": start_time, "stop_time": stop_time})

    async def send_set_charging_profile(self, connector_id: int, cs_charging_profiles: dict):
        resp = await self._send_configured("SetChargingProfile", call.SetChargingProfile, {
            "connector_id": connector_id, "cs_charging_profiles": cs_charging_profiles})
        return getattr(resp, "status", None)

    async def send_clear_charging_profile(self, connector_id: int = None, charging_profile_purpose: str = None, stack_level: int = None, id_: int = None):
        params = {}
        if id_ is not None: params["id"] = id_
        if connector_id is not None: params["connector_id"] = connector_id
        if charging_profile_purpose is not None: params["charging_profile_purpose"] = charging_profile_purpose
        if stack_level is not None: params["stack_level"] = stack_level
        resp = await self._send_configured("ClearChargingProfile", call.ClearChargingProfile, params)
        return getattr(resp, "status", None)

    async def send_get_composite_schedule(self, connector_id: int, duration: int, charging_rate_unit: str = "A"):
        return await self._send_configured("GetCompositeSchedule", call.GetCompositeSchedule, {
            "connector_id": connector_id, "duration": duration, "charging_rate_unit": charging_rate_unit})

    async def send_get_local_list_version(self):
        return await self._send_configured("GetLocalListVersion", call.GetLocalListVersion, {})

    async def send_send_local_list(self, list_version: int, update_type: str, local_authorization_list: list = None):
        return await self._send_configured("SendLocalList", call.SendLocalList, {
            "list_version": list_version, "update_type": update_type,
            "local_authorization_list": local_authorization_list})

    async def send_cancel_reservation(self, reservation_id: int):
        resp = await self._send_configured("CancelReservation", call.CancelReservation,
                                           {"reservation_id": reservation_id})
        return getattr(resp, "status", None)

    async def send_reserve_now(self, connector_id: int, expiry_date: str, id_tag: str, reservation_id: int = None, parent_id_tag: str = None):
        if expiry_date and not expiry_date.endswith('Z'):
            if re.match(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$', expiry_date):
                expiry_date = expiry_date + ':00Z'
            elif not expiry_date.endswith('Z'):
                expiry_date = expiry_date + 'Z'
        params: dict = {"connector_id": connector_id, "expiry_date": expiry_date, "id_tag": id_tag}
        if reservation_id is not None:
            params["reservation_id"] = reservation_id
        else:
            # OCPP 1.6 reservationId 必填，未传时自动生成
            params["reservation_id"] = random.randint(10000, 99999)
        if parent_id_tag is not None:
            params["parent_id_tag"] = parent_id_tag
        resp = await self._send_configured("ReserveNow", call.ReserveNow, params)
        return getattr(resp, "status", None)

    # ==================== 连接管理 ====================

    async def send_raw(self, raw_data: str):
        """原样下发自定义报文"""
        logger.info(f"[{self.id}] Raw send: {raw_data[:200]}")
        publish(OcppMessage(charge_box_id=self.id, direction="OUT", action="Raw Send", payload={"data": raw_data[:500]}))
        await self._connection.send(raw_data)

    async def send_custom_message(self, action: str, payload: dict):
        """下发经格式校验的自定义 CALL（payload 为 wire camelCase）"""
        return await self._raw_call(action, payload)

    async def send_data_transfer(self, vendor_id: str, message_id: str = None, data: str = None):
        """下发 DataTransfer 消息"""
        return await self._send_configured("DataTransfer", call.DataTransfer, {
            "vendor_id": vendor_id, "message_id": message_id, "data": data})

    async def on_disconnect(self):
        logger.info(f"[{self.id}] Disconnected")
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="断开连接", payload={}))
        async with async_session() as db:
            await cp_service.set_online(db, self.id, online=False)
            await db.commit()

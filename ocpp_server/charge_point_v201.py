"""OCPP 2.0.1 ChargePoint 消息处理器

薄层：能收发、能校验、能记录、能配对。业务落库仍以 1.6 的
connector / transaction 模型为准，2.0.1 的设备模型与智能充电
（GetVariables / NotifyReport / NotifyChargingLimit 等）只进报文流，
不做状态机。
"""

import asyncio
import logging
from datetime import datetime, timezone

from ocpp.v201 import ChargePoint as BaseChargePointV201
from ocpp.v201 import call, call_result
from ocpp.routing import on
from ocpp.v201.enums import Action
from ocpp.charge_point import snake_to_camel_case

from models.database import async_session
from services import cp_service
from . import handler_config
from .charge_point import ChargePointHandler
from .message_bus import publish, OcppMessage

logger = logging.getLogger("ocpp_server")


def _wire(payload: dict) -> dict:
    """handler 拿到的键已被库转成 snake_case；报文流里按 wire 格式展示"""
    return snake_to_camel_case(payload)


def _now() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


class ChargePointV201Handler(ChargePointHandler, BaseChargePointV201):
    """2.0.1 处理器：复用 1.6 那套收发/裸发/配对机制，只替换版本敏感的入口"""

    # 覆盖 MRO 里 v16.ChargePoint 的取值
    _ocpp_version = "2.0.1"
    _call = call
    _call_result = call_result

    # ==================== 核心上行 ====================

    @on(Action.boot_notification)
    async def on_boot_notification(self, charging_station: dict, reason: str = None,
                                   call_unique_id: str = None, **kwargs):
        # 2.0.1 把机型信息收进 chargingStation 对象（键已被库转成 snake_case）
        station = charging_station or {}
        vendor = station.get("vendor_name") or station.get("vendorName") or ""
        model = station.get("model") or ""
        logger.info(f"[{self.id}] BootNotification(2.0.1): vendor={vendor}, model={model}, reason={reason}")
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="BootNotification (CALL)",
                            payload=_wire({"chargingStation": charging_station, "reason": reason, **kwargs})))
        cfg = handler_config.get_config("boot")
        status, interval = "Accepted", 60
        if cfg:
            status = cfg.status or "Accepted"
            interval = cfg.interval or 60
            if cfg.behavior == "Delay" and cfg.delay > 0:
                await asyncio.sleep(cfg.delay)
            if cfg.behavior == "Drop":
                return None
        async with async_session() as db:
            cp = await cp_service.register_or_update(
                db=db, charge_box_id=self.id, vendor=vendor, model=model,
                serial_number=station.get("serial_number") or station.get("serialNumber"),
                firmware_version=station.get("firmware_version") or station.get("firmwareVersion"))
            self._charge_point_db_id = cp.id
            await db.commit()
        return call_result.BootNotification(current_time=_now(), interval=interval, status=status)

    @on(Action.heartbeat)
    async def on_heartbeat(self, call_unique_id: str = None, **kwargs):
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="Heartbeat (CALL)", payload={}))
        if not await self._apply_handler_behavior("heartbeat"):
            return None
        async with async_session() as db:
            await cp_service.update_heartbeat(db, self.id)
            await db.commit()
        return call_result.Heartbeat(current_time=_now())

    @on(Action.authorize)
    async def on_authorize(self, id_token: dict, call_unique_id: str = None, **kwargs):
        # idToken 对象的键同样被库转成 snake_case
        value = (id_token or {}).get("id_token") or (id_token or {}).get("idToken") or ""
        logger.info(f"[{self.id}] Authorize(2.0.1): idToken={value}")
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="Authorize (CALL)",
                            payload=_wire({"idToken": id_token, **kwargs})))
        cfg = handler_config.get_config("authorize")
        status = "Accepted"
        if cfg:
            if cfg.behavior == "Delay" and cfg.delay > 0:
                await asyncio.sleep(cfg.delay)
            if cfg.behavior == "Drop":
                return None
            status = cfg.status or "Accepted"
        return call_result.Authorize(id_token_info={"status": status})

    @on(Action.status_notification)
    async def on_status_notification(self, timestamp: str, connector_status: str,
                                     evse_id: int = None, connector_id: int = None,
                                     call_unique_id: str = None, **kwargs):
        logger.info(f"[{self.id}] StatusNotification(2.0.1): evse={evse_id}, "
                    f"connector={connector_id}, status={connector_status}")
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="StatusNotification (CALL)",
                            payload=_wire({"evseId": evse_id, "connectorId": connector_id,
                                     "connectorStatus": connector_status, **kwargs})))
        if not await self._apply_handler_behavior("status"):
            return None
        # 2.0.1 用 evseId + connectorId 定位枪；库里只有 connectorId，单枪桩两者相同
        port = connector_id if connector_id is not None else evse_id
        if port is not None:
            async with async_session() as db:
                if self._charge_point_db_id is None:
                    cp = await cp_service.get_by_charge_box_id(db, self.id)
                    self._charge_point_db_id = cp.id if cp else None
                if self._charge_point_db_id:
                    await cp_service.update_connector_status(
                        db, self._charge_point_db_id, int(port), connector_status,
                        kwargs.get("error_code") or "NoError")
                await db.commit()
        return call_result.StatusNotification()

    @on(Action.transaction_event)
    async def on_transaction_event(self, event_type: str, timestamp: str, trigger_reason: str,
                                   seq_no: int, transaction_info: dict = None,
                                   call_unique_id: str = None, **kwargs):
        info = transaction_info or {}
        tx_id = info.get("transaction_id") or info.get("transactionId")
        logger.info(f"[{self.id}] TransactionEvent(2.0.1): {event_type}/{trigger_reason} tx={tx_id}")
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="TransactionEvent (CALL)",
                            payload=_wire({"eventType": event_type, "triggerReason": trigger_reason,
                                     "seqNo": seq_no, "transactionInfo": transaction_info, **kwargs})))
        status = {"Started": "Charging", "Ended": "Available"}.get(event_type)
        if status and self._charge_point_db_id:
            port = info.get("connector_id") or info.get("connectorId") or 1
            async with async_session() as db:
                await cp_service.update_connector_status(db, self._charge_point_db_id, int(port), status)
                await db.commit()
        return call_result.TransactionEvent()

    @on(Action.meter_values)
    async def on_meter_values(self, evse_id: int, meter_value: list, call_unique_id: str = None, **kwargs):
        # 薄层：只进报文流，不落 meter_value 表（那张表按 1.6 的 transactionId 关联）
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="MeterValues (CALL)",
                            payload=_wire({"evseId": evse_id, "meterValue": meter_value, **kwargs})))
        if not await self._apply_handler_behavior("meter"):
            return None
        return call_result.MeterValues()

    @on(Action.data_transfer)
    async def on_data_transfer(self, vendor_id: str, call_unique_id: str = None, **kwargs):
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="DataTransfer (CALL)",
                            payload=_wire({"vendorId": vendor_id, **kwargs})))
        cfg = handler_config.get_config("data_transfer")
        status = cfg.status if cfg and cfg.status else "Accepted"
        if not await self._apply_handler_behavior("data_transfer"):
            return None
        return call_result.DataTransfer(status=status)

    # ==================== 未注册动作：能空应答就空应答 ====================

    async def _on_unknown_action(self, msg_id: str, action: str, payload: dict) -> bool:
        """2.0.1 大多数 Response 没有必填字段，空对象就是合法应答。
        有必填字段的（如 BootNotification）交给显式 handler，这里返回 False 走 NotImplemented。
        """
        if _response_allows_empty(action):
            publish(OcppMessage(charge_box_id=self.id, direction="IN",
                                action=f"{action} (CALL)", payload=payload, msg_type=2))
            await self._raw_result(action, {}, msg_id)
            return True
        return False


def _response_allows_empty(action: str) -> bool:
    from ocpp.messages import get_validator
    try:
        return not get_validator(3, action, "2.0.1").schema.get("required")
    except Exception:
        return False

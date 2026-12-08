"""
OCPP 1.6 ChargePoint 消息处理器
每个充电桩连接对应一个此类的实例
"""

import asyncio
import json
import logging
from collections import OrderedDict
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
from ocpp.charge_point import remove_nones, serialize_as_dict, snake_to_camel_case
from ocpp.exceptions import FormatViolationError, PropertyConstraintViolationError
from ocpp.messages import (Call as OcppCall, CallError as OcppCallError,
                           CallResult as OcppCallResult, validate_payload)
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

    # 幂等缓存条目上限：只保留最近这么多个请求的应答（断线重连补传通常只重发最后几条）
    IDEMPOTENCY_CACHE = 500

    def __init__(self, charge_box_id: str, connection):
        super().__init__(charge_box_id, connection, response_timeout=10)
        self._charge_point_db_id: int | None = None
        self._pending_actions: dict[str, str] = {}
        self._last_violations: list[dict] = []
        # messageId -> 已发出的应答原文；重试/补传同一个 messageId 时直接回放，不重复执行业务
        self._processed: "OrderedDict[str, str]" = OrderedDict()
        self._inflight_mid: str | None = None
        # 同桩号已有新连接接管：旧连接只等关闭握手，不再处理/应答任何报文
        self._superseded = False

    @property
    def version(self) -> str:
        """协商到的 OCPP 版本："1.6" 或 "2.0.1"（由子类/库的 _ocpp_version 决定）"""
        return self._ocpp_version

    async def start(self):
        """覆写 start：单条报文处理失败不能拖垮整个连接

        库原实现是 recv → route_message 无限循环，任何未捕获异常都会让
        连接以 1011 关闭，桩侧表现为周期性掉线重连。
        """
        while True:
            message = await self._connection.recv()   # 连接关闭时在这里抛出，正常退出
            try:
                await self.route_message(message)
            except Exception as e:
                logger.exception(f"[{self.id}] 报文处理异常（连接保留）: {e}")

    async def route_message(self, raw_msg):
        """覆写 route_message，捕获所有入站消息（包括 CALLRESULT）"""
        if self._superseded:
            return
        if isinstance(raw_msg, bytes):
            # 少数桩用二进制帧发 OCPP JSON：按文本处理，不能当异常抛
            try:
                raw_msg = raw_msg.decode("utf-8")
            except UnicodeDecodeError:
                logger.warning(f"[{self.id}] 二进制帧不是 UTF-8（已丢弃）: {raw_msg[:80]!r}")
                return
        raw_str = raw_msg if isinstance(raw_msg, str) else json.dumps(raw_msg)
        publish_raw(self.id, "IN", raw_str)
        try:
            msg = json.loads(raw_msg) if isinstance(raw_msg, str) else raw_msg
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            # 桩发来无法解析的报文：没有 messageId 可以回复，记录后丢弃
            logger.warning(f"[{self.id}] 无法解析的报文（已丢弃）: {exc} | {raw_str[:200]}")
            publish(OcppMessage(charge_box_id=self.id, direction="IN",
                                action="无法解析 (非 JSON)",
                                payload={"raw": raw_str[:500]}, msg_type=0))
            return
        if not isinstance(msg, list) or len(msg) < 2 or not isinstance(msg[0], int):
            logger.warning(f"[{self.id}] 报文结构不符合 OCPP（已丢弃）: {raw_str[:200]}")
            publish(OcppMessage(charge_box_id=self.id, direction="IN",
                                action="格式错误 (非 OCPP 数组)",
                                payload={"raw": raw_str[:500]}, msg_type=0))
            return
        msg_type, msg_id = msg[0], msg[1]
        # messageId 必须是字符串：它同时是待应答表的键，非字符串既无法回填也无法哈希安全
        if not isinstance(msg_id, str) or not msg_id:
            logger.warning(f"[{self.id}] messageId 不是非空字符串（已丢弃）: {raw_str[:200]}")
            publish(OcppMessage(charge_box_id=self.id, direction="IN",
                                action="格式错误 (messageId 非字符串)",
                                payload={"raw": raw_str[:500]}, msg_type=0))
            return
        if msg_type == 2 and (len(msg) < 3 or not isinstance(msg[2], str) or not msg[2].strip()):
            # CALL 缺 Action：messageId 可用，按协议回 CALLERROR 而不是静默丢弃
            logger.warning(f"[{self.id}] CALL 缺少 Action（已回 FormationViolation）: {raw_str[:200]}")
            publish(OcppMessage(charge_box_id=self.id, direction="IN",
                                action="格式错误 (CALL 缺 Action)",
                                payload={"raw": raw_str[:500]}, msg_type=0))
            await self._reject_frame(msg_id, "FormationViolation", "CALL 缺少合法的 Action")
            return
        if msg_type == 2 and msg[2] not in self.route_map:
            # 非标准 / 平台定制 Action：库只会回 NotSupported 且不 publish。
            # 这里补发一条（否则测试端含 C 类 await 完全看不到），并按 1.6 语义
            # 回 NotImplemented（接收方不认识该 Action）。
            payload = msg[3] if len(msg) > 3 and isinstance(msg[3], dict) else {}
            if not await self._on_unknown_action(msg_id, msg[2], payload):
                publish(OcppMessage(charge_box_id=self.id, direction="IN",
                                    action=f"{msg[2]} (CALL)", payload=payload, msg_type=2))
                await self._reject_frame(msg_id, "NotImplemented", f"不支持的 Action：{msg[2]}")
            return
        if msg_type not in (2, 3, 4):
            logger.warning(f"[{self.id}] 未知 MessageTypeId={msg_type}（已丢弃）: {raw_str[:200]}")
            publish(OcppMessage(charge_box_id=self.id, direction="IN",
                                action=f"格式错误 (MessageTypeId={msg_type})",
                                payload={"raw": raw_str[:500]}, msg_type=0))
            return
        if msg_type in (3, 4):
            action = self._pending_actions.pop(msg_id, None)
            if msg_type == 4:
                # [4,id,code,description,details]：payload 要保留 code，否则判定无法断言错误码
                payload = {"code": msg[2] if len(msg) > 2 else "",
                           "description": msg[3] if len(msg) > 3 else "",
                           "details": msg[4] if len(msg) > 4 else {}}
            else:
                payload = msg[2] if len(msg) > 2 else {}
            type_name = "CALLRESULT" if msg_type == 3 else "CALLERROR"
            display_payload = payload if payload else {"raw": raw_msg if isinstance(raw_msg, str) else json.dumps(raw_msg)}
            publish(OcppMessage(charge_box_id=self.id, direction="IN",
                                action=f"{action} ({type_name})" if action else f"[{type_name}]",
                                payload=display_payload, msg_type=msg_type))
        if msg_type == 2:
            cached = self._processed.get(msg_id)
            if cached is not None:
                # 断线补传/重试：同一个 messageId 再发一次，只回放上次的应答
                action = msg[2] if len(msg) > 2 and isinstance(msg[2], str) else ""
                logger.info(f"[{self.id}] 重复投递 {action}（messageId={msg_id}），回放应答")
                publish(OcppMessage(charge_box_id=self.id, direction="IN",
                                    action=f"{action} (CALL) 重复投递", payload={}, msg_type=2))
                publish_raw(self.id, "OUT", cached)
                await self._connection.send(cached)
                return
            self._inflight_mid = msg_id
        try:
            await super().route_message(raw_msg)
        finally:
            self._inflight_mid = None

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
        except FormatViolationError as e:
            # ocpp 库把 enum / additionalProperties 等校验失败映射成 OCPP 2.0 的
            # "FormatViolation"；1.6 没有这个错误码，改成 PropertyConstraintViolation，
            # 否则充电桩按 1.6 解析时拿到一个不存在的错误码（一致性套件会判红）。
            # 2.0.1 本来就有 FormatViolation，原样往上抛。
            if self.version.startswith("2."):
                raise
            raise PropertyConstraintViolationError(
                description=f"{msg.action} 的 payload 不符合协议约束",
                details=getattr(e, "details", {}) or {}) from e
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
        if msg_type in (3, 4) and self._inflight_mid and msg_id == self._inflight_mid:
            # 本次入站 CALL 的应答（正常结果或 CALLERROR 都一样要能被回放）
            self._processed[msg_id] = message
            while len(self._processed) > self.IDEMPOTENCY_CACHE:
                self._processed.popitem(last=False)
        msg_type_name = {2: "CALL", 3: "CALLRESULT", 4: "CALLERROR"}.get(msg_type, str(msg_type))
        publish(OcppMessage(
            charge_box_id=self.id, direction="OUT",
            action=f"{action} ({msg_type_name})" if action else f"[{msg_type_name}]",
            payload=payload if isinstance(payload, dict) else {"raw": str(payload)}, msg_type=msg_type,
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
        return await self._reply_configured("StopTransaction", call_result.StopTransaction, {}, call_unique_id)

    @on(Action.meter_values)
    async def on_meter_values(self, connector_id: int, meter_value: list, call_unique_id: str = None, **kwargs):
        transaction_id = kwargs.get("transaction_id")
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="MeterValues (CALL)",
                            payload={"connector_id": connector_id, **kwargs, "meter_value": meter_value}))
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
        params = {"status": "Accepted"}
        return await self._reply_configured("DataTransfer", call_result.DataTransfer, params, call_unique_id)

    @on(Action.diagnostics_status_notification)
    async def on_diagnostics_status_notification(self, status: str, call_unique_id: str = None):
        logger.info(f"[{self.id}] DiagnosticsStatusNotification: status={status}")
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="DiagnosticsStatusNotification (CALL)", payload={"status": status}))
        return await self._reply_configured("DiagnosticsStatusNotification", call_result.DiagnosticsStatusNotification, {}, call_unique_id)

    @on(Action.firmware_status_notification)
    async def on_firmware_status_notification(self, status: str, call_unique_id: str = None):
        logger.info(f"[{self.id}] FirmwareStatusNotification: status={status}")
        publish(OcppMessage(charge_box_id=self.id, direction="IN", action="FirmwareStatusNotification (CALL)", payload={"status": status}))
        return await self._reply_configured("FirmwareStatusNotification", call_result.FirmwareStatusNotification, {}, call_unique_id)

    # ==================== 远程命令 ====================

    async def _on_unknown_action(self, msg_id: str, action: str, payload: dict) -> bool:
        """未注册的 CALL：返回 True 表示已经自行应答（2.0.1 子类用它做空对象应答）"""
        return False

    async def _reject_frame(self, msg_id: str, code: str, description: str):
        """协议层拒绝：按原 messageId 回 CALLERROR，不进入库的 handler/待应答表"""
        raw = OcppCallError(unique_id=msg_id, error_code=code,
                            error_description=description,
                            error_details={}).to_json()
        publish_raw(self.id, "OUT", raw)
        publish(OcppMessage(charge_box_id=self.id, direction="OUT",
                            action=f"[CALLERROR] {code}",
                            payload={"code": code, "description": description}, msg_type=4))
        logger.info(f"[{self.id}] Reject [{code}]: {description}")
        await self._connection.send(raw)

    async def _send_configured(self, action: str, call_cls, params: dict):
        """按 Messages 页配置构建 payload：合法走 ocpp 库，非法裸发

        发送前的构造/校验失败才改裸发；已经发出去之后的失败（桩回 CALLERROR、
        应答不符合 schema）一律往上抛，否则会把同一条命令再发一遍。
        """
        payload = message_config.build_payload(action, params)
        custom = message_config.get_custom_payload(action)
        if custom:
            logger.info(f"[{self.id}] {action} 含 {len(custom)} 个自定义字段，直接裸发")
            return await self._raw_call(action, payload, extra=custom)
        if message_config.has_null_value(payload):
            logger.warning(f"[{self.id}] {action} 含 null 值（库会剥除），改裸发")
            return await self._raw_call(action, payload)
        try:
            request = call_cls(**payload)
        except TypeError as e:
            logger.warning(f"[{self.id}] {action} 构造失败，改裸发: {e}")
            return await self._raw_call(action, payload)
        # 发送前按 schema 预校验（此时还没发出去，改裸发不会造成重复下发）
        camel = remove_nones(snake_to_camel_case(serialize_as_dict(request)))
        try:
            await validate_payload(
                OcppCall(unique_id="precheck", action=action, payload=camel), self._ocpp_version)
        except Exception as e:
            logger.warning(f"[{self.id}] {action} 校验失败，改裸发: {e}")
            return await self._raw_call(action, payload)
        # suppress=False：桩回 CALLERROR 时抛出，由 Web 层转成结构化错误
        return await self.call(request, suppress=False)

    async def _raw_call(self, action: str, payload: dict, extra: dict = None):
        """裸发 CALL 报文（绕过 schema 校验，camelCase 键），不等待响应

        extra：自定义字段，键名原样、按顺序追加在默认字段之后
        """
        msg_id = str(uuid4())
        camel = snake_to_camel_case(payload)
        if extra:
            camel.update(extra)
        raw = json.dumps([2, msg_id, action, camel], separators=(",", ":"))
        publish_raw(self.id, "OUT", raw)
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
        publish_raw(self.id, "OUT", raw)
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
            await validate_payload(stub, self._ocpp_version)
        except Exception as e:
            logger.warning(f"[{self.id}] {action}.conf 校验失败，改裸发: {e}")
            return await self._raw_result(action, payload, call_unique_id)
        return obj

    async def send_from_config(self, action: str):
        """纯配置发送（Messages 页用，不带调用参数覆盖）"""
        call_cls = getattr(self._call, action)   # v16 / v201 各自的 call 模块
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
        publish_raw(self.id, "OUT", raw_data)
        logger.info(f"[{self.id}] Raw send: {raw_data[:200]}")
        publish(OcppMessage(charge_box_id=self.id, direction="OUT", action="Raw Send", payload={"data": raw_data[:500]}))
        await self._connection.send(raw_data)

    async def send_test_frame(self, raw_data: str):
        """测试模式：按原始字节下发 CALL，并登记待应答（否则桩的 CALLRESULT 无法归属）

        与 send_raw 的区别：不额外发一条 "Raw Send" 污染报文流，且 msg_id → action
        会进 _pending_actions，route_message 才能把应答标成 "Action (CALLRESULT)"。
        """
        try:
            parsed = json.loads(raw_data)
        except Exception:
            parsed = None
        publish_raw(self.id, "OUT", raw_data)
        if isinstance(parsed, list) and len(parsed) >= 3 and parsed[0] == 2:
            msg_id, action = str(parsed[1]), str(parsed[2])
            payload = parsed[3] if len(parsed) > 3 else {}
            self._pending_actions[msg_id] = action
            publish(OcppMessage(charge_box_id=self.id, direction="OUT",
                                action=f"{action} (CALL)",
                                payload=payload if isinstance(payload, dict) else {"raw": str(payload)},
                                msg_type=2))
        await self._connection.send(raw_data)

    async def send_custom_message(self, action: str, payload: dict):
        """下发经格式校验的自定义 CALL（payload 为 wire 格式 camelCase）"""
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

"""OCPP 1.6 协议包。"""

from .base import ProtocolPack, load_matrix

MANUAL_HINTS = {
    ("StartTransaction", None): "请插入 {cid} 号枪并启动充电（桩会主动上报 StartTransaction）",
    ("StatusNotification", "Charging"): "请插入 {cid} 号枪，桩上报 Charging 后自动继续",
    ("StatusNotification", "Preparing"): "请插入 {cid} 号枪",
    ("StatusNotification", "Available"): "请拔出 {cid} 号枪，让枪恢复空闲",
    ("StatusNotification", "Finishing"): "请结束充电并拔出 {cid} 号枪",
    ("StatusNotification", "Reserved"): "请在 {cid} 号枪上刷卡或插枪，触发状态变化",
    ("MeterValues", None): "请保持充电十几秒，等待桩上报电表数据",
}

# 2.0.1 才有的动作：出现在 1.6 套件里说明写错了协议
FORBIDDEN = (
    "TransactionEvent", "RequestStartTransaction", "RequestStopTransaction",
    "GetVariables", "SetVariables", "NotifyEvent", "SecurityEventNotification",
    "GetBaseReport", "GetReport", "GetChargingProfiles", "GetLog",
    "GetTransactionStatus", "LogStatusNotification", "SignCertificate",
)


def _local_stop(steps: list[dict]) -> bool:
    return any(str(w.get("action") or "") == "StopTransaction"
               for st in steps for w in (st.get("wait") or []))


PACK = ProtocolPack(
    id="1.6",
    label="OCPP 1.6",
    profile_base="OCPP-1.6J",
    matrix=load_matrix("ocpp16"),
    start_actions=("RemoteStartTransaction",),
    connector_field="connectorId",
    query_action="GetCompositeSchedule",
    manual_hints=MANUAL_HINTS,
    manual_key_fields=("status",),
    manual_timeout=300.0,
    start_in_blob=("RemoteStartTransaction",),
    start_waits=("StartTransaction",),
    local_stop=_local_stop,
    stop_cleanup=(
        "RemoteStopTransaction",
        '[2,"CLN-TX","RemoteStopTransaction",{"transactionId":<RUN_TRANSACTION_ID>}]',
    ),
    forbidden_actions=FORBIDDEN,
    normative="OCPP 1.6 Part 2 对应章节与附录 JSON schema",
)

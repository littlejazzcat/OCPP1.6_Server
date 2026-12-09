"""OCPP 2.0.1 协议包。与 1.6 平级：自己的矩阵、规则、骨架。"""

from .base import ProtocolPack, load_matrix

MANUAL_HINTS = {
    ("TransactionEvent", "Started"): "请在 {cid} 号枪上启动充电（桩会主动上报 TransactionEvent Started）",
    ("StatusNotification", "Occupied"): "请插入 {cid} 号枪，桩上报 Occupied 后自动继续",
    ("StatusNotification", "Available"): "请拔出 {cid} 号枪，让枪恢复空闲",
    ("StatusNotification", "Reserved"): "请在 {cid} 号枪上刷卡或插枪，触发状态变化",
    ("MeterValues", None): "请保持充电十几秒，等待桩上报电表数据",
}

# 1.6 才有的动作：出现在 2.0.1 套件里说明写错了协议
FORBIDDEN = (
    "StartTransaction", "StopTransaction", "ChangeConfiguration",
    "DiagnosticsStatusNotification", "RemoteStartTransaction", "RemoteStopTransaction",
    "GetConfiguration", "GetDiagnostics",
)


def _local_stop(steps: list[dict]) -> bool:
    return any(
        str(w.get("action") or "") == "TransactionEvent"
        and str((w.get("match") or {}).get("eventType")) == "Ended"
        for st in steps for w in (st.get("wait") or [])
    )


PACK = ProtocolPack(
    id="2.0.1",
    label="OCPP 2.0.1",
    profile_base="OCPP-2.0.1",
    matrix=load_matrix("ocpp201"),
    start_actions=("RequestStartTransaction",),
    connector_field="evseId",
    query_action="GetVariables",
    manual_hints=MANUAL_HINTS,
    manual_key_fields=("connectorStatus", "eventType"),
    manual_timeout=300.0,
    start_in_blob=("RequestStartTransaction",),
    start_waits=("TransactionEvent",),
    local_stop=_local_stop,
    stop_cleanup=(
        "RequestStopTransaction",
        '[2,"CLN-TX","RequestStopTransaction",{"transactionId":"<RUN_TRANSACTION_ID>"}]',
    ),
    forbidden_actions=FORBIDDEN,
    normative="OCPP 2.0.1 Part 2 对应章节与附录 JSON schema",
)

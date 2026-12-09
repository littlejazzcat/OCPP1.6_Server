# OCPP 1.6 协议规则

**规范依据**：OCPP 1.6 Part 2 对应章节 + 附录 JSON schema。断言依据必须写到章节/条款；
1.6 的结论不能套到 2.0.1。

## 帧

- CALL `[2,"id","Action",{...}]` / CALLRESULT `[3,"id",{...}]` / CALLERROR `[4,"id","code","desc",{...}]`
- 应答按 messageId 配对；同一连接不要用重复 id 发并发报文。

## 上行动作（桩 → 平台）

BootNotification、Heartbeat、StatusNotification、Authorize、DataTransfer、StartTransaction、
MeterValues、StopTransaction、DiagnosticsStatusNotification、FirmwareStatusNotification。

- `StatusNotification.status`：Available / Preparing / Charging / SuspendedEVSE / SuspendedEV /
  Finishing / Reserved / Unavailable / Faulted
- `Authorize` / `StartTransaction` 用 `idTag`（字符串），`idTagInfo.status` 是应答结论
- 交易号由平台在 `StartTransaction.conf.transactionId` 下发（整数）

## 下行动作（平台 → 桩）

Reset（Soft/Hard）、RemoteStartTransaction、RemoteStopTransaction、ChangeConfiguration、
GetConfiguration、ClearCache、UnlockConnector、TriggerMessage、UpdateFirmware、GetDiagnostics、
SetChargingProfile、ClearChargingProfile、GetCompositeSchedule、GetLocalListVersion、
SendLocalList、CancelReservation、ReserveNow、DataTransfer。

- 配置走 `ChangeConfiguration`（key/value）
- 充电曲线用 `connectorId`；组合曲线是 `GetCompositeSchedule`

## 自动推导（生成脚本）

| 项 | 规则 |
|---|---|
| 门禁 | 报文含 `ReserveNow` / `RemoteStartTransaction` 且前置条件写“枪空闲”时，自动加 `Available` 门禁 |
| 人工提示 | `StartTransaction`、`StatusNotification.status` ∈ {Charging, Preparing, Available, Finishing, Reserved}、`MeterValues` |
| 收尾 | 报文含 `RemoteStartTransaction` 或等待 `StartTransaction` → `RemoteStopTransaction` + `<RUN_TRANSACTION_ID>`（不加引号） |
| 查询动作 | 步骤写“查询/复核/对比”但报文里没有 `GetCompositeSchedule` → 提醒 |
| 档案标签 | `OCPP-1.6J`（严格规范）/ `OCPP-1.6J-<设备>` |

## 负向与边界

- 验证 CALLERROR 时只断言 `code`，不断言 `description`（厂商措辞不同）
- 1.6 规范把 Occurrence 拼成 `OccurenceConstraintViolation`，断言前先实测确认
- 1.6 套件里出现 2.0.1 动作（TransactionEvent / RequestStartTransaction / GetVariables…）会被拒绝；
  确实要测平台拒绝跨协议报文时，用 `allow_foreign_actions: true`

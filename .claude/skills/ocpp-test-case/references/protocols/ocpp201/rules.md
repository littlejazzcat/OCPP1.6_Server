# OCPP 2.0.1 协议规则

**规范依据**：OCPP 2.0.1 Part 2 对应章节 + 附录 JSON schema。
2.0.1 与 1.6 是两套独立语义：字段名、枚举、交易模型都不同，**1.6 的结论不能平移**。

## 帧

同 OCPP-J：`[2,"id","Action",{...}]` / `[3,"id",{...}]` / `[4,"id","code","desc",{...}]`。

## 与 1.6 的关键差异（写用例时必须换掉）

| 项目 | 1.6 | 2.0.1 |
|---|---|---|
| 交易 | StartTransaction / StopTransaction | `TransactionEvent`（Started / Updated / Ended） |
| 交易号 | 平台下发整数 | 桩本地生成的字符串，在 `transactionInfo.transactionId` |
| 标签 | `idTag` | `idToken` 对象 `{idToken, type}` |
| 枪号 | `connectorId` | `evseId`（StatusNotification 另有必填 `connectorId`） |
| 配置 | ChangeConfiguration | `GetVariables` / `SetVariables`（component + variable） |
| 远程启停 | RemoteStart/StopTransaction | `RequestStartTransaction` / `RequestStopTransaction` |
| Reset | `type`: Soft / Hard | `type`: Immediate / OnIdle |
| 状态 | `status` | `connectorStatus`：Available / Occupied / Reserved / Unavailable / Faulted |
| 本地列表版本 | `listVersion` | `versionNumber` |
| 自动收尾交易号 | 数字，占位符不加引号 | 字符串，占位符要加引号 `"<RUN_TRANSACTION_ID>"` |

## 矩阵

`matrix.json` 由 `tools/gen_matrix.py 2.0.1` 从 `ocpp` 包自带的官方 JSON Schema 生成：

- `actions`：响应字段，required → must，可选 → may，enum → values
- `requests`：上行请求字段，同一规则
- 用例断言协议外的枚举值时，生成脚本直接报错

## 薄层边界（本项目）

服务端与 CP Studio 只做 2.0.1 的报文层（收发、校验、记录、配对）；
设备模型 / 智能充电 / 证书 / ISO 15118 的状态机不做。写用例时不要断言
`NotifyReport`、`NotifyChargingLimit`、`SignCertificate` 这些状态推进的结果——它们只透传。

## 结果依赖现场

- 连接器状态：Available / Occupied / Reserved / Unavailable / Faulted，`require.status` 可直接用 `Occupied`
- `SetVariables` 会改桩上的变量并跨用例保留：断言具体取值的用例必须在 `cleanup` 里写回原值

## 自动推导（生成脚本）

| 项 | 规则 |
|---|---|
| 门禁 | 报文含 `ReserveNow` / `RequestStartTransaction` 且前置条件写“枪空闲”时，自动加 `Available` 门禁（用 `evseId` 定位枪） |
| 人工提示 | `TransactionEvent.eventType=Started`、`StatusNotification.connectorStatus` ∈ {Occupied, Available, Reserved}、`MeterValues` |
| 收尾 | 报文含 `RequestStartTransaction` 或等待 `TransactionEvent` → `RequestStopTransaction` + 带引号的 `<RUN_TRANSACTION_ID>` |
| 查询动作 | 步骤写“查询/复核/对比”但报文里没有 `GetVariables` → 提醒 |
| 档案标签 | `OCPP-2.0.1` / `OCPP-2.0.1-<设备>` |

## 负向与协议边界

- 2.0.1 套件里出现 1.6 动作（StartTransaction / StopTransaction / ChangeConfiguration /
  RemoteStartTransaction…）会被拒绝
- 确实要验证“平台收到 1.6 报文应回 NotImplemented”时，用例加 `allow_foreign_actions: true`，
  生成脚本放行并在 warnings 里标注“故意使用跨协议动作”
- CALLERROR 只断言 `code`

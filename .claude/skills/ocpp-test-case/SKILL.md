---
name: ocpp-test-case
description: 按本项目的《测试用例模板》生成 OCPP 1.6 CSMS 测试用例并导出可直接导入测试模式的 xlsx。当用户要求“生成/补充/编写测试用例”“按模板出用例”“造一批 OCPP 用例”时使用。
---

# OCPP 测试用例生成

目标：产出**能被测试模式直接导入、且每条都能真正执行**的用例文件。不要只写文档。

## 一、流程

1. **先看已有用例**：读 `资料/测试模式开发/测试用例.xlsx`（或用户指定的文件），列出已覆盖的编号与场景，避免重复。导入按编号覆盖，重复编号会顶掉原用例。
   项目里另有一套按规范写的 `资料/测试模式开发/OCPP1.6_协议一致性用例.xlsx`（39 条，源文件是同名 `.spec.json`），覆盖 Core / Firmware / LocalAuthList / RemoteTrigger / Reservation / SmartCharging 与连接器占用策略；补用例时先跑它，别重复造。
2.0.1 另有一套 `资料/测试模式开发/OCPP2.0.1_薄层用例.xlsx`（32 条，源文件同名 `.spec.json`，`"protocol": "2.0.1"`），覆盖 RemoteControl / Provisioning / SmartCharging / Reservation / Firmware / 协议边界；被测桩必须用 `ocpp2.0.1` 子协议连上。
2. **确定范围**：本次补哪一块（模块 / 优先级 / 缺口类型），缺什么先说明。
3. **写 spec.json**（结构见下），一次写全，不要边写边跑。
4. **生成**：
   ```bash
   python .claude/skills/ocpp-test-case/scripts/build_cases_xlsx.py spec.json
   ```
   脚本会校验；有 error 会列出并以非零码退出，**必须修到通过再交付**。
5. **自查**：脚本输出的 warnings 逐条判断（预期应答空、core 与优先级不匹配、文字报文没有对应模板等）。
6. 告诉用户文件路径、用例数、覆盖点；提醒在测试模式页「导入测试用例」。
7. **交付后按标准流程跑一轮**（导入 → 执行 → 导出）：
   ```bash
   python tools/run_suite.py --xlsx <生成的 xlsx> --cp <充电桩ID>
   ```
   产出 `资料/测试结果/<文件名>_<时间>/`：汇总.xlsx、未通过用例的 trace、manifest.json。
   不要用零散命令拼流程，也不要只跑不导出。

## 一之二、以 OCPP 1.6 规范为基准，定制偏离必须写明

用例的判定默认按 **OCPP 1.6 规范**来写。遇到平台/机型的定制时，不是改规则，而是**显式标注偏离**：

- **自定义 Action、非标准字段、放宽或收紧的校验**都可能存在。执行器不对下发的报文做协议 schema 校验（原样发送），
  所以定制报文可以直接测；页面端的自定义报文也能用 `allow_*` 开关绕开标准校验。
- 这类用例必须在「判定依据/观察点」列写明依据来源：厂商文档哪一条、还是实测观测，并标注「定制」。
  没有依据的定制断言，下一个人无法判断它是不是 bug。
- 反过来，**不要把某台设备/某个平台的行为当成标准**写进通用规则：例如"Heartbeat 一定被应答"、
  "带时区偏移的时间串一定被拒"，都要先确认依据（见规则 13）。
- 需要放宽标准校验时，把放宽写在**用例**里（`match` 断言什么、`require` 要求什么状态），
  不要改判定引擎——判定引擎是共用的，改一处会影响所有用例。

## 一之三、OCPP 2.0.1 套件

spec 顶层写 `"protocol": "2.0.1"`（缺省 `1.6`）。它只影响**生成器的自动推导**，不影响报文本身：

| 项目 | 1.6 | 2.0.1 |
|---|---|---|
| 档案标签默认值 | `OCPP-1.6J` | `OCPP-2.0.1` |
| 启动交易的报文 | `RemoteStartTransaction` / `await StartTransaction` | `RequestStartTransaction` / `await TransactionEvent` |
| 自动收尾停止 | `RemoteStopTransaction {"transactionId":<RUN_TRANSACTION_ID>}` | `RequestStopTransaction {"transactionId":"<RUN_TRANSACTION_ID>"}`（字符串，占位符要加引号） |
| 自动门禁识别的启动命令 | `RemoteStartTransaction` | `RequestStartTransaction` |
| 门禁连接器号 | `connectorId` | `evseId` |
| 人工提示 | `StartTransaction` / `status` | `TransactionEvent` / `connectorStatus` |
| 一致性矩阵 | `references/conformance-matrix.json` 生效 | **暂不校验**（矩阵只覆盖 1.6），断言依据写进「判定依据」列 |

2.0.1 与 1.6 的语义差异（写用例时必须换掉，否则报文根本对不上）：

- 交易没有 Start/StopTransaction，统一是 `TransactionEvent`（`eventType` = Started/Updated/Ended），
  **交易号是桩本地生成的字符串**，在 `transactionInfo.transactionId`；执行器已能从这里取 `<RUN_TRANSACTION_ID>`
- `idTag` → `idToken` 对象（`{idToken, type}`）；`connectorId` → `evseId`
- `Reset.type` 是 `Immediate` / `OnIdle`（不是 Soft/Hard）；`ChangeAvailability` 用 `operationalStatus` + `evse` 对象
- 配置不再走 `ChangeConfiguration`，而是 `GetVariables` / `SetVariables`（`component` + `variable` 寻址）
- 远程启动/停止是 `RequestStartTransaction` / `RequestStopTransaction`；本地名单版本字段是 `versionNumber`

**薄层边界**：本项目的服务端与 CP Studio 只做 2.0.1 的报文层（收发、校验、记录、配对），
设备模型 / 智能充电 / 证书的状态机不做。写用例时不要断言 `NotifyReport`、`NotifyChargingLimit`、
`SignCertificate` 这些状态推进的结果——它们只透传。

**结果依赖现场**：2.0.1 的连接器状态是 `Available / Occupied / Reserved / Unavailable / Faulted`，
`require.status` 可以用 `Occupied`（`services/step_schema.py:CONNECTOR_STATUSES` 已含）。

**用例自清场**：`SetVariables` 会改桩上的变量并跨用例保留。断言具体取值的用例必须在
`cleanup` 里把它写回原值，否则第二次跑就红（实测踩过）。

## 二、文件结构（脚本负责生成，不要手写 xlsx）

工作表固定三页：`说明` / `测试用例` / `报文模板`。测试用例页 14 列：

| 列 | 字段 | 必填 | 要求 |
|---|---|---|---|
| 编号 | case_id | 是 | 唯一，`模块前缀-序号`（SCP-01 / EFF-03 / RSV-15） |
| 模块 | module | 建议 | 如 SetChargingProfile、有效期、回归 |
| 优先级 | priority | 是 | 只能是 P0 / P1 / P2 |
| 核心 | core | 否 | true 时填 ★，且优先级应为 P0 |
| 用例名称 | name | 是 | 一句话说清测什么，不要"测试一下 X" |
| 前置条件 | precondition | 是 | 现场条件（枪状态、已有曲线、是否充电中），测试页要人工确认 |
| 操作步骤 | steps | 是 | 含清理→下发→记录→复核；非报文动作（插枪、看 HMI、等 N 秒）写这里 |
| 准备报文 | prepare | 否 | 旧格式的测试前报文。新格式请写进“步骤定义”的 setup 步骤 |
| 下发报文 | messages | 是 | 正式步骤帧，**一条一个元素**（脚本按行拼接） |
| 预期应答 | expect | 建议 | 关键返回值：Accepted / Rejected / Unknown。**这是给人看的摘要**；要让运行时不比对该值，需在步骤定义的 `match` 上断言 |
| 等待(秒) | wait_seconds | 否 | 观察/等待类步骤的等待秒数，**必须是整数**；1.5 / 45s 这类写法会被导入拒绝 |
| 预期结果 | expected | 是 | 判定标准，可含实测功率、HMI 等非报文观察点 |
| 判定依据/观察点 | criteria | 建议 | 复核方法 / 为什么这样判 |
| 步骤定义(JSON) | step_defs | 有桩主动/等待/超时则必填 | 声明式推进状态机，见第四节 |

`资料/测试模式开发/测试用例模板.xlsx` 是现成的骨架，可直接导入测试模式：
CASE-001..005 是严格规范基线（对应步骤带 `match` 应答断言、`profile` 为 `OCPP-1.6J`，
并带 `cleanup` 收尾——清曲线 / 取消预约 / 远程停止），
CASE-006 演示按设备档案收窄断言——`profile` 为 `OCPP-1.6J-<设备>`，步骤上带 `deviations`
（field/from/to/basis/device）。给新设备写用例时照 CASE-006 的结构改，不要把收窄写进基线。

## 三、硬性规则

1. **报文必须是完整 OCPP 帧**：`[2,"唯一ID","Action",{...}]`，一行一条。需要多条按顺序放进 `messages` 数组。
   只校验**帧外壳**（占位符替换后 JSON 合法、首元素 2、id/action 是非空字符串、payload 是对象），
   不校验 payload 是否符合 OCPP schema——**自定义 Action 和非标准字段是允许的**（平台定制的场景），
   但要在「判定依据」列注明来源。**导入端（xlsx/CSV）与服务端编译用的是同一条规则**：
   步骤定义或 `cleanup` 里有一帧不合法，整份文件会被拒绝导入（不再只是警告）。
   文字描述（"同 SCP-01，改为…"）只允许在同时提供对应"报文模板"时使用。
2. **占位符**（脚本会代入占位符做 JSON 校验）：
   - 时间：`<NOW>` `<NOW-10m>` `<NOW+2h>` `<NOW+30d>`，单位 s/m/h/d，输出 UTC 带 Z
   - 字段：`<CONNECTOR_ID>` `<ID_TAG>` `<PARENT_ID_TAG>` `<RESERVATION_ID>` `<TRANSACTION_ID>`
   - **数字型占位符不要加引号**：`"connectorId":<CONNECTOR_ID>` ✓，`"connectorId":"<CONNECTOR_ID>"` ✗
3. **不要写死会过期的时间**（如 2026-11-13T01:36:50Z），一律用 `<NOW±…>`；`validTo` 用 `<NOW+30d>` 这类未来值。
   例外：验证「非法时间格式 / 非法时区偏移」时本来就需要一个固定的非法字面量（如 `2099-01-01T00:00:00+25:00`），此时写死是对的。
4. **准备报文只放清场/造数据**，不放被测动作；被测动作必须在 `messages` 里，这样报文记录才完整。
   **注意**：用例一旦填了“步骤定义(JSON)”，执行器只跑 step_defs——脚本会把 `prepare` 自动并成 `stage: setup` 的步骤（并在生成摘要里报出条数），所以两边都要写全；只写 prepare 而不写 step_defs 时按旧格式执行。
5. **步骤里出现的每一条服务端报文都要准备好**：操作步骤写到“查询组合曲线”“复核”“再清除一次”，就必须在 `messages` 里配上对应的 `GetCompositeSchedule` / `ClearChargingProfile` 帧（而不是只写在步骤文字里让人手工拼）。
   前置条件若要求设备上“已存在/已下发/已预约/已充电”，必须在 `prepare` 里给出造出该状态的报文。
   脚本会对上述两种情况给出 `[warn]`，出现就补报文，不要忽略。
6. **等待时长分两种口径**：
   - 平台应答类（`advance_on: conf`）：`conf_timeout` 建议 ≤120s，不要卡住测试；
   - 等人工操作的（`await` + `manual`）：按"人走到桩前"留时间，插拔枪 60~300s、刷卡 10~30s，这类是必要的等待。
   只有纯人工观察（HMI、实际功率）才用"观察点 + 人工复核"描述。
7. 每条用例的 `precondition` 与 `prepare` 必须自洽：负向用例若要求"已存在曲线"，就用准备报文造出来，别指望上一条用例留下的现场。

## 四、步骤定义(JSON)：推进语义的单一来源

用例需要**桩主动报文、等待、超时或发送间隔**时，必须填写“步骤定义(JSON)”列。

> 原则：每一步“什么时候推进”只看该步的 `advance_on`，测试端不自行推断“平台主动所以发完就推进”。

### 结构

```json
{
  "budget_seconds": 180,
  "setup_on_fail": "abort",
  "conf_timeout": 10,
  "steps": [
    {
      "no": 1,
      "stage": "setup",
      "text": "造基线：下发 limit=15000 的曲线",
      "kind": "A",
      "advance_on": "conf",
      "frame": "[2,\"P-002\",\"SetChargingProfile\",{...}]",
      "interval": {"mode": "static", "seconds": 1},
      "conf_timeout": 10,
      "on_timeout": "abort"
    },
    {
      "no": 2,
      "stage": "assert",
      "text": "远程启动后等待桩上报 StartTransaction",
      "kind": "B",
      "advance_on": "request",
      "frame": "[2,\"CASE-005-1\",\"RemoteStartTransaction\",{\"connectorId\":1}]",
      "interval": {"mode": "dynamic", "seconds": 1},
      "conf_timeout": 10,
      "on_timeout": "fail",
      "match": {"status": "Accepted"},
      "await": {
        "action": "StartTransaction",
        "match": {"connectorId": 1},
        "timeout": 60,
        "on_timeout": "fail"
      }
    },
    {
      "no": 3,
      "stage": "assert",
      "text": "等待状态通知变为 Charging",
      "kind": "C",
      "advance_on": "request",
      "await": {
        "action": "StatusNotification",
        "match": {"connectorId": 1, "status": "Charging"},
        "timeout": null,
        "on_timeout": "continue"
      }
    }
  ]
}
```

### 字段

| 字段 | 必填 | 说明 |
|---|---|---|
| schema_version | 否 | 留空即可（服务端编译时打版本号）；手写高于 2 的值会被拒绝执行 |
| profile | 否 | 设备档案标签，标明断言对照的是哪个档案。生成脚本自动写入：无 `spec.profile` 写 `OCPP-1.6J`（严格规范），有则写 `OCPP-1.6J-<设备>`（可用 `profile.name` 覆盖）。随测试记录落库，页面可按它筛记录 |
| budget_seconds | 否 | 用例全局预算；超时中止。null/不填=不限（仍受运行时硬上限） |
| setup_on_fail | 否 | 准备步骤失败策略：`abort`（默认，中止用例）/ `skip`（跳过继续） |
| conf_timeout | 否 | 全用例默认的“等待平台请求应答”超时秒数，默认 10 |
| cleanup | 否 | **收尾报文**（用例级，字符串数组，每项一条 CALL 帧）：主流程结束后**无条件执行**（成功、失败、中止都跑），用于把现场恢复原状，不参与判定。脚本会按用例用到的能力自动生成：下发过曲线→`ClearChargingProfile {}`、启动过充电→`RemoteStopTransaction {transactionId:<RUN_TRANSACTION_ID>}`、建过预约→`CancelReservation`。`<RUN_TRANSACTION_ID>` 由执行器代入本用例内桩上报的真实交易号 |
| require | 否 | **起跑前门禁**：`{connector_id, status: [...], wait_seconds, hint}`。连接器不在这些状态时不立即失败，而是按 `wait_seconds` 给测试者留时间恢复（`hint` 是页面上的操作指引；0 表示立即拒绝）。状态枚举取自 OCPP 1.6：Available / Preparing / Charging / SuspendedEVSE / SuspendedEV / Finishing / Reserved / Unavailable / Faulted。本项目固件下，预约/远程启动用例会被脚本自动加上 Available 门禁（见规则 16，可用 `auto_require: false` 关闭） |
| steps[].no / text | 是 | 序号 / 与“操作步骤”一致的人读描述 |
| steps[].stage | 否 | `setup`（准备/造数据，不计入判定）/ `assert`（默认，验证步骤） |
| steps[].kind | 是 | `A` 平台主动独立 / `B` 平台主动+触发等待 / `C` 桩主动等待 |
| steps[].frame | A/B 必填 | 平台发送的完整 OCPP 帧；**C 类必须为空** |
| steps[].advance_on | 是 | `conf` 等本条应答 / `interval` 发完按间隔推进 / `request` 等桩主动请求 |
| steps[].interval | 否 | 仅 A/B：`{mode: static\|dynamic, seconds}`；static=发送前延时，dynamic=上一条 conf 后延时 |
| steps[].conf_timeout | 否 | 本条等待应答的秒数；null=不限（受硬上限） |
| steps[].on_timeout | 否 | conf 超时行为：`fail`（默认，记失败继续）/ `continue` / `abort` |
| steps[].manual | 否 | 该步需要人工操作时的提示，如「请插入 1 号枪」「请刷卡」。等待期间显示在测试页的进度条上 |
| steps[].match | 否 | **应答内容断言**：CALLRESULT/CALLERROR 的 payload 必须满足这些字段，如 `{"status":"Accepted"}`。只能用于等应答的步骤（B 类或 `advance_on=conf`）；不写则只校验"收到了应答"。四种取值写法见下方「match 的取值写法」 |
| steps[].await | B/C 必填 | `{action, match, timeout, on_timeout}`：`action` 与 `match` 均为必填（匹配条件不能为空），timeout null=不限，on_timeout 默认 fail |

### match 的取值写法

| 写法 | 含义 | 典型场景 |
|---|---|---|
| `{"status": "Accepted"}` | 精确相等（对象/数组按 JSON 相等，标量按字符串比较） | 只有一种合法应答、或被测实现唯一确定 |
| `{"status": {"$in": ["Accepted", "Rejected"]}}` | 取值必须属于该集合 | **协议允许多种合法应答**（如 Reset、ChangeConfiguration、ReserveNow）；一致性用例应当断言集合，而不是断言某一个 |
| `{"listVersion": {"$exists": true}}` | 必填字段存在（且不为 null） | 协议规定必有、但取值由设备决定（`chargePointVendor`、`meterValue`、`listVersion`） |
| `{"$any": true}` | 只要求该消息到达，不约束内容 | `UpdateFirmware.conf`（应答体为空对象）、`Heartbeat`（payload 按协议就是空） |
| `{"getVariableResult": {"$elem": {"attributeStatus": "Accepted"}}}` | **数组里至少有一个元素**满足该子集 | 2.0.1 的 `getVariableResult` / `setVariableResult` 由设备逐条填，整体相等没法断 |

嵌套对象按**子集**匹配（`{"idTagInfo":{"status":"Accepted"}}` 允许应答多带 `expiryDate` 等可选字段）；
数组默认仍按整体相等，需要"元素里有一条满足"时用 `$elem`（外壳仍须是数组）。

不要用 `$in` 去"放宽一个已经明确的断言"——它只用来表达**规范本身允许的多种结果**。
一致性用例（`资料/测试模式开发/OCPP1.6_协议一致性用例.xlsx`）就是按这个口径写的：
断言枚举集合与必填字段，不断言厂商特定的拒绝时机或具体数值。

### 按固件定制：一致性矩阵与 profile

用例默认按**协议全集**断言。某台设备有已知差异时，不要改用例去迁就它，而是写 `profile`：

```json
"profile": {
  "name": "OCPP-1.6J-PEVC3107E",
  "device": "PEVC3107E",
  "basis": "厂商文档 v2.3 §4；枪忙拒绝预约（2026-11-12 实测）",
  "status_sets": {
    "ReserveNow.status": ["Accepted", "Occupied", "Rejected"]
  },
  "unsupported": []
}
```

`name` 是写进每条用例 `step_defs.profile` 的档案标签（不填则用 `OCPP-1.6J-<device>`；
无 profile 时为 `OCPP-1.6J`）。测试记录按它落库，页面可按档案筛记录，结果区按它
汇总被收窄的断言。

生成脚本按 `references/conformance-matrix.json` 强制以下规则：

| 允许 | 结果 |
|---|---|
| `status_sets` 收窄到协议枚举的子集 | 写进用例的 `match`（如 `{"$in": ["Accepted","Occupied"]}`），并在报告里保留 `basis` |
| 用例断言 `may` 字段（实现相关） | 生成成功，但给出提醒——必须在“判定依据”写明为什么断言它 |
| `unsupported` 列出设备不做的动作 | 若用例仍在测该动作，**拒绝生成**（"不支持"本身也要有依据，不能静默跳过） |
| `status_sets` 放宽到协议外 / 缺 `basis` / 动 `must_not_relax`（messageId、action、errorCode、transactionId） | **拒绝生成** |

每次收窄都会在步骤里写成 `deviations`（field/from/to/basis/device），随结果可查；
没有 `basis` 的收窄会被生成脚本拒绝。

矩阵只回答"协议允许什么"，不回答"这台设备应该怎么做"：`must` 是枚举，`may` 是实现相关。
改矩阵等于改契约，需要同时更新 `tests/test_case_generator.py`。

### 规则

1. **B 类**：先发 `frame`，等 conf 后再等 `await`；`interval`（send_after）与 `await.timeout` 是两个独立参数，间隔不能替代等待。
2. **C 类**：没有 `frame`，只等 `await`；间隔不适用于 C，由 `await.timeout` 单独控制。
3. **准备报文**写成 `stage: setup` 的步骤，与正式步骤共用同一状态机、间隔与超时配置；准备序列里某步是 B 类时，后续步骤必须等它的 await 结束/超时才会推进。
4. **超时声明必须绑定 action + match**，不能只写 action 名（例如 `StatusNotification` 要带 `connectorId`/`status`）。match 按协议字段名写（camelCase），服务端内部记录是 snake_case，运行时会自动对应两种写法。
5. **预期应答必须断言**：用例表里的“预期应答”（Accepted/Rejected…）要落到某一步的 `match` 上，否则运行时不比对应答内容——Accepted 和 Rejected 都算通过。
   `match` 断言的是**平台收到的应答**，`await.match` 断言的是**桩主动上报的报文**，B 类步骤上两者可以同时出现（见上面示例）。
6. `timeout: null` 表示不限，运行时受硬上限（默认 300s，`OCPP_TEST_HARD_CAP_SECONDS` 可配）约束，触发时记录审计事件。
7. 纯平台主动、无需等待的用例可以省略步骤定义（旧格式按 A 类执行）；一旦出现“桩主动/等待/间隔/超时”，必须声明。
8. A/B/C 可以任意交错，测试端按每步声明独立推进。
9. **本 skill 的生成脚本直接引用 `services/step_schema.py`**（语义唯一来源），必须在项目根目录运行；改字段时只改这一个模块，测试端与生成脚本同时生效。导入端使用同一套校验：步骤定义语义不通过会**拒绝整份文件**（不再只是警告）。
10. 契约测试：`python tests/test_step_schema.py`、`python tests/test_verdict.py` 与 `node --test tests/js/runner.test.js` 使用同一批 fixture，任一侧改语义都会被发现。
    改完生成脚本或步骤语义后跑 `python tests/run_all.py`（全量回归：单元 + MCP + 与 CP Studio 的交叉验证）。
11. **用例必须在结束前把现场恢复原状**（这是用例互不影响的根本）：
    用例启动了充电、下发了曲线、建立了预约，都要在 `cleanup` 里恢复——**不要指望下一条用例帮你兜底**。
    - 与 `prepare` 的分工：`prepare` 是**开始前**造数据/清旧；`cleanup` 是**结束后**恢复，两者都要有
    - 执行器对 `cleanup` 是 finally 语义：成功、失败、中止都会执行；结果不参与判定
    - 生成脚本会按用例动作自动生成 `cleanup`（`auto_cleanup: false` 可关闭）
    - 停充电用 `<RUN_TRANSACTION_ID>` 占位符，执行时会代入本用例内桩上报的交易号，不要写死
    - 在用例**中间**就用它（RemoteStart → 等 StartTransaction → 再 RemoteStop）时，该步必须加 `interval`（建议 1s）：交易号在平台对 StartTransaction 的应答里，应答还没落库时占位符会解析成 0，RemoteStop 会被 Rejected——这是一次真实的假失败
12. **用例之间必须自己清场**：套件是顺序执行的，前一条留下的预约/曲线会污染后一条（实测：一条 2 小时有效期的预约让其后 6 条 RSV 用例全部 `Occupied`）。
    - 预约类：`expiryDate` 用 `<NOW+120s>` 这类短值；开头加一步 `CancelReservation`（用本条要用的 reservationId，`advance_on: interval` 不校验结果）
    - 曲线类：开头加一步 `ClearChargingProfile {}`（同上，不校验结果）
    - 断言"已经被占用/已经存在"的用例，必须自己先用 setup 制造该状态，不要依赖前一条用例的残留
13. **验证"设备不应答"时**：该步用 `on_timeout: "continue"`（不是 fail），后面再跟一步正常报文验证设备仍存活。否则用例必然红，判定语义是反的。
14. **任何设备行为断言都要有依据**（不限正负）。写预期之前先给出依据，三选一：
    - **规范条款**：OCPP 1.6 哪一章、哪条约束（首选）；
    - **固件实现**：能在源码里找到对应分支，注明 `文件:行`；
    - **实测探针**：没有源码或文档时，手发一帧看设备实际怎么回，把观测结果写进「判定依据」列。
    两个实例（都是"想当然"翻车的）：
    - 假设「带时区偏移的时间串应被拒」→ 固件 `StringToUtcSec` 明确解析 `±HH:MM`，设备接受才是对的，用例成了伪失败；
    - 假设「Heartbeat 一定会被应答」→ 实测某固件对平台下发的 Heartbeat 完全不回，而同一连接上 GetConfiguration 正常。
    **换设备、换固件、换平台，依据必须重新验证**，不能沿用上一台的结论。
15. **CallError 也能断言**：CALLERROR 的 payload 是 `{code, description}`，用 `match: {"code": "FormationViolation"}`；只断言 `code`，不要断言 `description`（各厂商措辞不同）。
    注意 OCPP 1.6 规范本身把 Occurrence 拼成 `OccurenceConstraintViolation`，部分协议栈发的是正确拼写，断言前先用一次实测确认。
16. **非法 JSON 帧**生成脚本会拒绝（`frame` 必须是合法帧），这类用例不要用生成器硬造，或改为验证 CallError。
17. **结果依赖现场状态的用例，用 `require` 声明前置**，不要在文字里假设。
    判断哪些用例属于这一类：看目标固件里该 handler 有没有状态分支，或实测一次"状态不同时应答会不会变"。
    典型：预约/远程启动在枪忙时被拒、TxProfile 需要充电中、Faulted/Unavailable 才出现的分支。
    **不要照抄别的设备/别的项目的结论**——"枪忙时返回 Occupied"是某台固件的行为，不是协议规定。
    机制（通用，与设备无关）：不满足 → 进入等待窗口，页面显示 `hint` 与倒计时，恢复到位后自动开跑；
    窗口结束仍不满足 → 记为**跳过**（`skipped`）；测试者在窗口内点跳过 → 同样记为**跳过**；
    连接器状态未知（桩没上报 StatusNotification）时放行，避免误拦。
    写法：`require: {connector_id: 1, status: ["Charging"], wait_seconds: 180, hint: "请插入 1 号枪并启动充电"}`
    （本项目固件的便利规则：前置条件写"枪空闲/未插枪"且报文含 `ReserveNow`/`RemoteStartTransaction` 时，
    脚本自动生成 `Available` 门禁；这是**本固件的经验**，换项目请关掉 `auto_require` 或手写。）

### 测试类型（决定要不要人工介入）

| 类型 | 特征 | 怎么写 |
|---|---|---|
| **被动型（全自动）** | 只靠平台下发报文 + 等 CALLRESULT 就能判定 | 默认形态，`advance_on: conf` + `match` |
| **主动型（需人工配合）** | 要等桩**主动**上报（插枪→StatusNotification、刷卡→StartTransaction、插枪→Preparing…） | C 类 `await` + `manual` 提示 + 放宽 `await.timeout`（建议 300s） |

主动型用例的执行语义（脚本对 `StartTransaction` / `StatusNotification` 的 await 会自动补 `manual` 提示，并把 `<60s` 的超时放宽到 300s）：
- 等待期间页面会显示「第 N 步 · 等待 StatusNotification · 请插入 1 号枪」，测试者照着做；
- 页面会自动接上正在跑的测试、一条结束自动切到下一条，**不需要刷新**；横幅上的「跳过本用例」随时可点；点下后按钮立即变为「已请求跳过，等待执行器收尾…」，通常 1~2 秒内横幅会收起，不需要重复点击；
- 桩一上报就**立刻推进**到下一步，不会白等到超时；
- 超时则判失败，并在备注里写明等的是哪个报文；
- 测试者点「跳过本用例」时按所处阶段区分：
  - 还在**起跑前的门禁等待**里 → 记为 **跳过**（`skipped`）：前置条件不满足，用例根本没开跑；
  - 已经开跑、在**等桩上报** → 记为 **异常**（`abnormal`，人工中止）：用例跑了一半。
  两种都不算通过，也不算设备失败。

因此主动型用例的 `await.timeout` 要按"人走到桩前操作"来留时间（插拔枪 30~120s，刷卡 10~30s），不要沿用平台消息的 10s。

### 充电的启动与结束（写用例时必须分清来源）

充电有两种启动来源，收尾规则不同，混着写会导致"停不掉"或"停错别人的交易"。

| 场景 | 用例特征 | 怎么结束 | cleanup |
|---|---|---|---|
| **平台远程启动** | 报文含 `RemoteStartTransaction` | 平台发 `RemoteStopTransaction`（需要交易号） | 自动生成，交易号用 `<RUN_TRANSACTION_ID>` |
| **桩本地启动**（插枪/刷卡） | 步骤里 `await StartTransaction`，配 `manual` 操作提示 | 同样用 `RemoteStopTransaction`——本地结束需要人去桩上操作，测试里不用 | 自动生成，交易号同上 |
| **只观察已有充电** | 只 `await MeterValues` / `StatusNotification` | 不停（不是本用例启动的） | 不加 |
| **验证本地停止** | 步骤里 `await StopTransaction` | 由操作者在桩上结束 | 不加（加了会把被测动作顶掉） |

四条规则：

1. **谁启动谁结束**：用例启动了充电，`cleanup` 里就必须停掉，否则下一条用例会看到 `Occupied` / `Charging`。
2. **交易号永远用 `<RUN_TRANSACTION_ID>`**，不要写死。本地启动时平台事前并不知道交易号，执行器会在收尾时代入本用例内桩上报的真实值。
3. **远程启动只看 `Accepted` 不够**：它只代表桩受理，不代表真的开始充电（实测有设备回 Accepted 后停在 `Preparing` 迟迟不发 `StartTransaction`）。要判定"充电已启动"，必须**再跟一步等待 `StartTransaction`**。
4. **只观察 / 验证本地停止的用例不要加 `RemoteStop`**，生成器已按上表自动判断，手写 `cleanup` 时别搞反。

## 五、质量要求（脚本查不出来，自己把关）

- **可执行**：给定报文和现场，另一个人照着能跑完，不需要猜字段。
- **可判定**：预期结果里有明确的 Accepted/Rejected、曲线取值、状态变化；"观察是否正常"不算。
  判定的落地方式是步骤上的 `match`：只写进"预期应答"列不会被执行器校验。
- **负向用例必须复核原状**：拒绝后原曲线/预约是否保持，要有一步核查，否则测不出"先校验后清旧"这类问题。
- **观察类步骤要可验证**：能由桩侧报文佐证的（状态变化、上报）写成 C 类 `await`；只能人工观察的（HMI、实际功率）必须写明确判定标准，运行时会校验其等待时长，不要写"观察是否正常"这类不可判定描述。
- **时序类用例留余量**：验证「到期 / 超时 / 自动清除」时，等待时长要比时限长出一截（例：有效期 `<NOW+60s>`、等待 120s），不要卡在边界那一秒——设备多半按秒级定时器清理，边界上必然出现竞态（实测 RSV-16 就是这么假失败的）。
- **边界成对**：同一规则的合法值与非法值尽量同时覆盖（limit=10000 / -1 / 0 / 4.15）。
- **判定值避开默认值**：限值、功率类用例的预期数值不能等于**该机型**的默认值，否则"曲线未生效、回落到默认值"与"曲线生效、数值恰好相同"无法区分。默认值写在「前置条件」里（来自设备铭牌或厂商文档，不是猜的），判定值取一个与默认值和基线值都不同的数。
- **不重复**：与已有编号场景相同就换角度（换 connectorId、换 stackLevel、换状态），不要只改编号。
- **设备策略类断言不是协议断言**：`OC-OCC-01..05`（枪忙拒绝远程启动、充电中返回 Scheduled / UnlockFailed、无交易拒 TxProfile 等）断言的是 CP Studio 这套参考实现的策略，协议只规定枚举范围。给真实设备生成用例时，必须换成该设备文档给出的取值，并用 `profile.status_sets` 收窄、在「判定依据」写明来源。
- 新用例沿用已有前缀，编号顺延，避免与旧用例撞号：按固件写的旧套件用 SCP/EFF/CLR/GCS/RSV/REG，按规范写的一致性套件用 `OC-<模块>-NN`（CORE / TRG / FW / LAL / RSV / SCH / ST / OCC / ERR）。

## 六、spec.json 结构

```json
{
  "output": "资料/测试模式开发/测试用例_xxx.xlsx",
  "protocol": "1.6",
  "cases": [
    {
      "case_id": "SCP-40",
      "module": "SetChargingProfile",
      "priority": "P1",
      "core": false,
      "name": "connectorId 越界（枪号 3）",
      "precondition": "A 枪空闲；已清空历史曲线",
      "steps": "1) 下发 connectorId=3 的曲线；2) 记录应答；3) 复核 1 号组合曲线未变化",
      "prepare": [],
      "messages": [
        "[2,\"SCP-40\",\"SetChargingProfile\",{\"connectorId\":3,\"csChargingProfiles\":{...}}]"
      ],
      "expect": "Rejected",
      "wait_seconds": 0,
      "expected": "拒绝写入；1/2 号枪曲线保持原状",
      "criteria": "枪号超出物理连接器数应拒绝，且不能误写",
      "step_defs": {
        "budget_seconds": 120,
        "setup_on_fail": "abort",
        "steps": [
          {"no": 1, "stage": "assert", "text": "下发 connectorId=3 的曲线", "kind": "A",
           "advance_on": "conf", "frame": "[2,\"SCP-40\",\"SetChargingProfile\",{...}]",
           "interval": {"mode": "static", "seconds": 1}, "conf_timeout": 10, "on_timeout": "fail"},
          {"no": 2, "stage": "assert", "text": "查询 1 号组合曲线", "kind": "A",
           "advance_on": "conf", "frame": "[2,\"SCP-40-Q1\",\"GetCompositeSchedule\",{...}]",
           "interval": {"mode": "dynamic", "seconds": 1}, "conf_timeout": 10, "on_timeout": "fail"}
        ]
      }
    }
  ],
  "templates": [
    {"name": "TxDefaultProfile（Absolute，按枪）", "message": "[2,\"TPL-01\",...]"}
  ]
}
```

`protocol`（默认 `"1.6"`）：`"2.0.1"` 时换用 2.0.1 的自动推导（见「一之三」），档案标签也变成 `OCPP-2.0.1`。

`auto_require` / `auto_manual` / `auto_cleanup`（默认 true）：是否按本项目固件的经验自动推导门禁与人工提示。
换到别的机型/平台时应设为 `false`，改为逐条手写，避免把上一台设备的结论当标准。

`help` 可省略（脚本带默认说明页）。`templates` 会写进“报文模板”页，测试页可下拉带入。
`step_defs` 可省略（纯平台主动用例）；出现桩主动/等待/间隔/超时时按第四节填写，脚本会校验结构。

### 维护本 skill 自身

改了 `scripts/build_cases_xlsx.py`（说明页默认内容、校验规则、自动推导）或用例字段后：

1. 更新本文件：字段表、规则、下面的检查清单。
2. 重新生成两个产物：`资料/测试模式开发/测试用例模板.xlsx` 与 `测试用例_示例.xlsx`。
   示例直接跑 `references/spec-example.json`；模板从现有内容反推 spec 生成
   （`auto_require` / `auto_manual` 关掉，`auto_cleanup` 开着，保证收尾齐全），
   除新增项外逐字段保持不变（含说明页）。
3. 模板结构保持「严格基线用例 + 一条设备差异示例（CASE-006 这种）」；厂商取值只放示例，不写进基线。
4. 跑 `tests/test_case_generator.py`、`tests/test_step_schema.py`、`tests/test_mcp_e2e.py`。

## 七、交付前检查清单

- [ ] 脚本退出码为 0，无 error
- [ ] 编号不与已有用例重复
- [ ] 每条 messages 都是完整帧（或在 templates 里有对应模板）；`cleanup` 里的帧同样是完整 CALL 帧
- [ ] 时间字段全部用 `<NOW…>`，没有写死的过去时间
- [ ] 负向用例有“原状态保持”的复核步骤，且复核用的查询报文已写进 `messages`
- [ ] 前置条件要求的已有状态，能在 `prepare`（或 setup 步骤）里找到对应报文
- [ ] 步骤里提到的每个服务端动作（查询/清除/下发）都有对应帧，脚本无 `[warn]` 遗漏提示
- [ ] 判定值/预期数值与设备默认值（额定功率、默认限值）及基线值都不同，不会与"未生效回默认"混淆
- [ ] 有桩主动/等待的用例填写了步骤定义：A/B/C 与 advance_on 明确，B/C 的 await 绑定 action + match 与 timeout
- [ ] 预期应答是 Accepted/Rejected 等状态值的步骤，写了 `match` 断言（脚本会给出 warn）
- [ ] 预约/曲线类用例在开头有清场步骤，预约有效期用的是短时间（`<NOW+120s>` 量级）
- [ ] 用例结束前能恢复现场：启动过充电/下发过曲线/建立过预约的，`cleanup` 里都有对应报文（脚本自动生成，需核对）
- [ ] 启动充电的用例：远程启动后跟了一步 `StartTransaction` 等待；`cleanup` 用的是 `RemoteStopTransaction` + `<RUN_TRANSACTION_ID>`（不要写死交易号）
- [ ] 预约/远程启动用例声明了 `require`（前置条件写"枪空闲"时脚本会自动加）
- [ ] 要等桩主动上报纸文的步骤写了 `manual` 操作提示，且 `await.timeout` 足够人操作（≥60s）
- [ ] 验证"无应答"的步骤用了 `on_timeout: continue`，且有后续步骤证明设备仍存活
- [ ] C 类步骤不带 frame、不带 interval；准备步骤用 stage=setup 并声明 setup_on_fail
- [ ] **2.0.1 套件**：`protocol` 写 `2.0.1`；交易用 `TransactionEvent`、远程启停用 `Request*Transaction`、
      枪口号用 `evseId`；`cleanup` 里的停止报文是 `RequestStopTransaction` 且交易号带引号
- [ ] 改过桩上变量（`SetVariables`）的用例，`cleanup` 里把它写回原值，否则第二次跑会红
- [ ] 前后连跑两遍全绿（第二次跑才是"用例自清场"的真正验收）
- [ ] 文件已生成，路径已告知用户，并提示在测试模式页面导入

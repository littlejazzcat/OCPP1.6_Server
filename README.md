# OCPP CSMS 使用说明（1.6 / 2.0.1）

## 简介

基于 Python 的 OCPP 1.6 / 2.0.1 中央管理系统（CSMS），支持充电桩 WebSocket 接入、实时报文监控、远程命令下发。

同一端口同时接受 **OCPP 1.6** 与 **OCPP 2.0.1** 的桩：握手时按 `Sec-WebSocket-Protocol`
协商，1.6 的用户走原有的一整套处理器，2.0.1 的桩走薄层处理器（能收发、能按 2.0.1 schema
校验、能进报文流、能按 messageId 配对应答）。详情页右栏的命令按钮跟着协商版本切换：
2.0.1 的桩列出全部 64 个报文类型（按 Core / Provisioning / Smart Charging / … 分组），
点开即带一份**能直接通过校验的示例 payload**，五个格式放行开关对 2.0.1 同样有效。

## 启动

双击 `dist/ocppv16_server/ocpp_server.exe`。

## 访问

| 地址                           | 用途              |
| ---------------------------- | --------------- |
| `http://localhost:8000`      | Web 管理界面        |
| `http://localhost:8000/docs` | API 文档（Swagger） |
| `ws://localhost:9000/{id}`   | 充电桩连接地址         |
| `<电脑本地以太网IP>:9000/{id}`      | 充电桩连接地址         |

## 充电桩连接

充电桩端配置 OCPP 端点地址为 `ws://{服务器IP}:9000/{充电桩ID}`。桩网关和本地ip正常按照以太网联PC方式设置。例如本机测试：

```
ws://localhost:9000/CP_001
<电脑本地以太网IP>:9000/{id} #上面的不行就尝试用下面这个域名
```

连接后充电桩发送 BootNotification 即可自动注册。

## 主要功能

### 仪表盘

- 充电桩在线/离线统计
- 实时 OCPP 报文日志（支持分页、导出、清除、深/浅色主题切换）
- 最近交易记录

### 充电桩详情

点击充电桩进入详情页，四个标签页：

**Logs** — 实时报文监控。每页条数可调（10/25/40/50/100），支持暂停、导出、清除、深/浅色主题（默认深色）。

**Handlers** — 消息处理器配置。可设置每种消息的响应状态、Response behavior（Normal / Delay / Drop）、Certificate status 等。点 Apply 后实时生效。

**Configuration** — 充电桩基本信息和连接器状态。

**Testing** — 测试工具（预留）。

### 右侧命令栏

向充电桩下发 OCPP 命令，共 7 个分组 19 个命令：

| 分组 | 命令 |
|------|------|
| Transaction Control | Remote Start / Remote Stop |
| Device Control | Reset (Soft/Hard) / Unlock Connector |
| Configuration | Change / Get Configuration / Clear Cache |
| Firmware Management | Update Firmware / Get Diagnostics |
| Local Auth List | Get Local List Version / Send Local List |
| Smart Charging | Set / Clear Charging Profile / Get Composite Schedule |
| Remote Trigger | Trigger Message |
| Reservation | Reserve Now / Cancel Reservation |

点击命令弹出参数表单，点 Send 发送。桩回复后结果追加到报文日志并弹窗提示。

### 标签管理

管理 RFID 卡 / 用户 ID 授权白名单。未知标签首次刷卡自动注册。

### 交易记录

查看所有充电事务：开始/结束时间、电量、停止原因等。

## 测试与自检

```powershell
python tests\run_all.py           # 全量回归（单元 + 端到端，约 1 分钟）
python tests\run_all.py --fast    # 只跑单元测试（几秒）
```

端到端用例会自己起一个隔离的服务端（随机端口 + 临时库），不会碰 `data/ocpp_server.db`。
两组端到端里有一个直接驱动同仓库外的充电桩模拟器 `ocpp_client`（CP Studio），
路径默认取同级目录，可用 `OCPP_CLIENT_DIR` 指定。

各项测试覆盖什么，见 `readme/架构文档.md`「自检」一节。

发布包核对结论、覆盖矩阵、差异白名单与遗留风险，见 `readme/验证报告.md`（每次重打发布包后更新）。

## 协议一致性用例（39 条）

`资料\测试模式开发\OCPP1.6_协议一致性用例.xlsx` 按 **OCPP 1.6 规范**断言，不绑定任何机型：
只检查协议规定的应答枚举集合、必填字段、触发上报是否到达；厂商允许的差异（拒绝时机、
曲线内容、可选字段）不作为失败点。覆盖 Core / Firmware / LocalAuthList / RemoteTrigger /
Reservation / SmartCharging 六个 profile、六条状态一致性用例（配置回读、曲线生效、预约生命周期、远程启停、本地名单版本）、五条连接器占用策略用例（OC-OCC-01..05），外加 CALLERROR 的 NotImplemented。

设备与协议有已知差异时，不要改用例去迁就，而是在 spec 里写 `profile`（示例见 `资料\测试模式开发\profiles\example-profile.json`）：
`profile` 只能把 `status` 断言收窄到协议枚举的子集，不能放宽；`messageId/action/errorCode/transactionId` 不允许任何放宽，越权时生成脚本直接报错。

每条测试记录会写入本次用的档案标签（`test_runs.profile`），历史记录可按档案筛选；
被收窄的断言以 `deviations` 随计划快照落库，运行结果区直接列出「字段、收窄前后集合、依据」。
`资料\测试模式开发\测试用例模板.xlsx` 的 CASE-006 是一条可直接对照的收窄示例。

用例来源是同目录的 `OCPP1.6_协议一致性用例.spec.json`（改完重新生成即可）：

```powershell
python .claude\skills\ocpp-test-case\scripts\build_cases_xlsx.py "资料\测试模式开发\OCPP1.6_协议一致性用例.spec.json"
```

跑一轮（导入 → 执行 → 导出）：

```powershell
python tools\run_suite.py --xlsx "资料\测试模式开发\OCPP1.6_协议一致性用例.xlsx" --cp <充电桩ID>
```

## OCPP 2.0.1 薄层用例（32 条）

`资料\测试模式开发\OCPP2.0.1_薄层用例.xlsx`（源文件 `OCPP2.0.1_薄层用例.spec.json`，`"protocol": "2.0.1"`）
覆盖平台→桩的 2.0.1 下行命令与应答：RemoteControl（Reset / TriggerMessage / ChangeAvailability /
UnlockConnector / RequestStartTransaction / RequestStopTransaction）、Provisioning（GetVariables /
SetVariables / GetBaseReport / GetReport / SendLocalList）、SmartCharging、Reservation、Firmware，
以及协议边界（1.6 才有的动作必须回 NotImplemented、schema 内未配置的命令要回合法应答、messageId 配对）。

被测桩必须用 `ocpp2.0.1` 子协议连上来：

```powershell
python tools\run_suite.py --xlsx "资料\测试模式开发\OCPP2.0.1_薄层用例.xlsx" --cp <充电桩ID>
```

生成器对 2.0.1 的自动推导与 1.6 不同（交易走 `TransactionEvent`、收尾用 `RequestStopTransaction`、
门禁认 `evseId`），细节见 `.claude\skills\ocpp-test-case\SKILL.md` 的「一之三」。

## 充电桩模拟器（CP Studio）

`ocpp_client` 是配套的充电桩侧模拟器：连上本服务端、按需发送任意报文、按规则应答下行命令，
用来验证协议边界。它自己的检查：

```powershell
cd ocpp_client
python tests\selftest.py            # 目录/默认报文/应答 schema
python tests\test_api_boundary.py   # 接口边界
```



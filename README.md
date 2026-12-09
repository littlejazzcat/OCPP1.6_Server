# OCPP CSMS 使用说明

## 简介

基于 Python 的 OCPP 中央管理系统，支持 **OCPP 1.6** 和 **OCPP 2.0.1** 充电桩接入，提供实时报文监控、远程命令、两套测试体系、Excel 导出和 MCP 接入。

当前版本：**v1.2.0**

## 启动

源码运行：

```powershell
python main.py
```

打包版本：

```text
dist/ocppv16_server/ocpp_server.exe
```

首次启动会自动生成 `certs/` 下的 CA 和服务端证书。TLS 默认启用，不需要额外配置。

## 访问地址

| 地址 | 用途 |
|------|------|
| `http://localhost:8000` | Web 管理界面 |
| `http://localhost:8000/docs` | API 文档（Swagger） |
| `ws://localhost:9000/{充电桩ID}` | OCPP 明文接入 |
| `wss://localhost:9001/{充电桩ID}` | OCPP 加密接入 |
| `http://localhost:8000/test-mode` | v2 Test Mode 独立页面 |
| `http://localhost:8000/mcp` | MCP 接入端点（默认仅本机） |

WS 和 WSS 是两个端口，同一个进程、同一份连接池。

## 充电桩连接

OCPP 1.6 标准子协议：

```
ocpp1.6
```

OCPP 2.0.1：

```
ocpp2.0.1
```

服务端也兼容 `ocpp1.6J` / `ocpp1.6j`，但会在终端提示：

```
[!] xxx 当前子协议为：ocpp1.6J，不符合规范要求（OCPP 1.6 子协议应为 ocpp1.6）
```

建议桩端使用标准 `ocpp1.6`。

### 明文与加密

```text
ws://{服务器IP}:9000/{充电桩ID}
wss://{服务器IP}:9001/{充电桩ID}
```

当前 PEVC3106/3107 固件不校验证书，自签证书可以直接用。以后开启校验时，把 `certs/ca.crt` 导入桩的信任列表。

关闭 wss：

```powershell
$env:OCPP_TLS_MODE="off"
```

调整 wss 端口：

```powershell
$env:OCPP_WS_TLS_PORT="9443"
```

## 主要页面

### 仪表盘

- 在线/注册充电桩、最近交易统计
- 实时报文日志
- 报文筛选：连接器、类型（请求/回复/错误/告警）、idTag
- raw / 处理后报文切换
- 分页、暂停、导出、清除、黑白主题

### 充电桩详情

标签页：

| 标签页 | 说明 |
|--------|------|
| Logs | 实时报文，支持筛选、raw 切换、导出 |
| Handlers | 配置各类消息的应答状态、Normal/Delay/Drop |
| Configuration | 桩信息、连接器状态 |
| Testing | 当前 1.6 测试体系，内置 97 条用例 |
| Test Mode | v2 测试体系，iframe 内嵌 |
| Messages | 下行报文模板与字段配置 |

右侧命令栏会按桩实际协商的协议切换：

- OCPP 1.6：原有 1.6 命令组
- OCPP 2.0.1：按 `/protocol` 返回的动作列表动态渲染，弹窗支持 sample payload 和逐字段格式校验

### Testing（当前 1.6 测试）

- 内置 6 个模块、97 条用例
- 支持单步执行、批跑、前置条件确认、录入弹窗
- 支持 A 单位曲线的 DC/AC 侧确认和 A↔W 换算断言
- 结果保存在内存，支持 Excel 导出

### Test Mode（v2 测试）

- 独立页面 `/test-mode`，同时在桩详情页以 `Test Mode` tab 嵌入
- 用例通过 xlsx/csv 导入，存数据库
- 支持浏览器 runner 和服务端 executor
- 每条测试记录包含报文、事件和 trace，可导出
- 与当前 Testing 按桩互斥，避免两套测试同时操作同一台桩

### 测试数据

- 1.6 Testing：用例在 `ocpp_server/testcases/*.json`，结果在内存
- v2 Test Mode：用例、运行记录、报文和事件存放在 `ocpp_server.db` 的 `test_*` 表
- 导入的原始文件存放在 `data/test_imports/`

## MCP 接入

服务端挂载 `/mcp`，默认只允许本机访问。

访问模式：

```powershell
# 默认：仅本机
python main.py

# 远程需要 Bearer token
$env:OCPP_MCP_ACCESS="token"
$env:OCPP_MCP_TOKEN="your-token"
python main.py

# 内网调试，不限制
$env:OCPP_MCP_ACCESS="open"
python main.py
```

主要工具：

```
list_cases
get_plan
list_charge_points
get_run
get_trace
run_case
run_suite
stop_run
send_frame
```

批量执行脚本：

```powershell
python tools/run_suite.py --base http://127.0.0.1:8000/mcp --cp 629745028883
```

详细说明见 `readme/MCP接入说明.md`。

## 模拟测试

```powershell
# 交互式
python tests/test_simulator.py

# 自动化回归
python tests/test_simulator.py --auto

# 批量自动化
python tests/test_simulator.py --auto --count 5
```

主要命令：`start` 开始充电、`stop` 停止、`status` 状态、`meter` 上报电表、`fault` 模拟故障、`quit` 退出。

## 配置项

| 环境变量 | 默认值 | 说明 |
|----------|--------|------|
| `OCPP_WS_HOST` | `0.0.0.0` | WS 监听地址 |
| `OCPP_WS_PORT` | `9000` | 明文 WS 端口 |
| `OCPP_WS_TLS_PORT` | `9001` | WSS 端口 |
| `OCPP_WEB_HOST` | `0.0.0.0` | HTTP 监听地址 |
| `OCPP_WEB_PORT` | `8000` | HTTP 端口 |
| `OCPP_TLS_MODE` | `auto` | `off` 关闭 wss |
| `OCPP_TLS_CERT` | `certs/server.crt` | 服务端证书 |
| `OCPP_TLS_KEY` | `certs/server.key` | 服务端私钥 |
| `OCPP_WS_BASIC_AUTH` | 空 | `CP001:pwd,CP002:pwd` |
| `OCPP_MCP_ACCESS` | `local` | `local` / `token` / `open` |
| `OCPP_MCP_TOKEN` | 空 | token 模式下的 Bearer token |
| `OCPP_DATABASE_URL` | `sqlite+aiosqlite:///ocpp_server.db` | 数据库 |

## 打包

```powershell
python -m PyInstaller ocpp_server.spec --clean --noconfirm
```

产物：

```text
dist/ocppv16_server/ocpp_server.exe
```

`ocpp_server.spec` 已包含模板、测试用例、测试模式静态资源和 TLS 证书生成逻辑。

## 相关文档

- `CONTRIBUTING.md`（提交规范与改动记录模板）
- `readme/使用说明.md`
- `readme/架构文档.md`
- `readme/测试端介绍.md`
- `readme/MCP接入说明.md`
- `readme/服务端开发与修改流程.md`
- `readme/验证报告.md`

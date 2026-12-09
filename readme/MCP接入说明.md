# 把测试端接入 agent（MCP）

本文档说明如何把本项目的测试端作为 MCP 服务器接入 Claude Code、WorkBuddy、Trae 等任意 MCP 客户端。
原理与实现见《架构文档.md》第十一节。

## 占位符

| 占位符 | 含义 | 默认值 |
|---|---|---|
| `<安装目录>` | 本程序的根目录（源码目录，或 exe 所在目录） | — |
| `<主机>` | agent 访问服务用的地址 | 同机 `127.0.0.1`；跨机填服务机的内网 IP，见第八节 |
| `<端口>` | Web 服务端口 | `8000` |
| `<token>` | 远程接入时的访问令牌 | 自行生成的长随机串 |

## 客户端配置速查

已实测可用的三个客户端，关键差异只在配置文件与字段名：

| 客户端 | 配置位置 | 关键字段 |
|---|---|---|
| Claude Code | `claude mcp add -s user --transport http <名称> <URL>` | URL |
| WorkBuddy | `%USERPROFILE%\.workbuddy\mcp.json`（或项目下 `.workbuddy\mcp.json`） | `type: "streamable-http"` + `url` |
| Trae | `%APPDATA%\Trae\User\mcp.json`（全局）；项目级 `.trae\mcp.json`（实验特性） | `url`（**不需要** `type`） |

服务端只认一个东西：**能被访问到的 `/mcp/` 端点**。客户端谁来连都一样，工具集合由服务端统一下发。

---

## 一、前提

| 项 | 要求 |
|---|---|
| 程序版本 | 含 MCP 支持的版本（`web/mcp_api.py` 存在） |
| 充电桩 | 至少一台在线（测试模式页能看到连接状态） |
| 测试用例 | 已导入（页面导入，或 `POST /api/test/cases/import`） |
| 端口 | Web 默认 8000、WebSocket 默认 9000，可用环境变量修改 |

MCP 与 Web 服务是**同一个进程、同一个端口**，不需要额外启动 MCP 服务。

---

## 二、启动服务

**先起服务，再开/重开客户端**——多数客户端只在启动或刷新配置时读取 MCP 列表。

### 方式 A：用打包产物（推荐用于交付）

```powershell
# <安装目录> = exe 所在目录
Start-Process "<安装目录>\ocpp_server.exe" -WorkingDirectory "<安装目录>"
```

onedir 与 onefile 两种打包都能用；数据库与导入文件位于 `<安装目录>\data\`，重新打包不会清空。

### 方式 B：用源码

```powershell
cd <安装目录>
.\.venv\Scripts\python main.py
# 或（已激活虚拟环境时）：python main.py
```

### 自检

```powershell
curl.exe -s -o NUL -w "%{http_code}`n" http://<主机>:<端口>/docs
```

返回 `200` 表示服务正常，此时 MCP 端点 `http://<主机>:<端口>/mcp/` 已就绪。

> 端口被占用或启动失败时程序会直接退出；若提示已有实例在运行，先结束旧的 `ocpp_server.exe`。

---

## 三、接入 Claude Code

```powershell
claude mcp add -s user --transport http ocpp-test-mode http://<主机>:<端口>/mcp/
```

验证配置：

```powershell
claude mcp list
# ocpp-test-mode: http://<主机>:<端口>/mcp/ (HTTP) - ✔ Connected
```

要点：

- **注册后需新开一个对话**，工具才会出现在工具列表里（工具在会话启动时加载）
- `-s user` 写入用户级配置（所有项目可用）；`-s project` 仅当前目录生效
- 远程接入需带认证头，见第八节

---

## 四、接入 WorkBuddy

配置文件 `%USERPROFILE%\.workbuddy\mcp.json`（也可放项目下的 `.workbuddy\mcp.json`，仅该项目生效）。没有该文件时新建：

```json
{
  "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
  "mcpServers": {
    "ocpp-test-mode": {
      "type": "streamable-http",
      "url": "http://<主机>:<端口>/mcp/"
    }
  }
}
```

也可以走界面：「连接器 → 自定义 → 配置 MCP」，类型选 **Streamable HTTP**，URL 填上面的地址。

改完**重启 WorkBuddy**，连接器列表中出现 `ocpp-test-mode` 且状态为绿色即成功。

---

## 五、接入 Trae

配置文件 `%APPDATA%\Trae\User\mcp.json`（Windows 全局配置；没有就新建）：

```json
{
  "mcpServers": {
    "ocpp-test-mode": {
      "url": "http://<主机>:<端口>/mcp/"
    }
  }
}
```

要点：

- Trae 的 HTTP 类型 MCP **只认 `url` 和可选 `headers`，不需要 `type` 字段**（与 WorkBuddy 不同）
- 路径以「设置 → MCP → 打开配置文件」实际指向的为准，不同发行版可能不同：
  - Windows：`%APPDATA%\Trae\User\mcp.json`
  - macOS：`~/Library/Application Support/Trae/User/mcp.json`
  - Linux：`~/.config/Trae/User/mcp.json`
  - 国内版 Trae CN：`~/.trae-cn/mcp.json`
- 项目级 `.trae\mcp.json` 属实验特性（需在设置里开启），官方论坛有"agent 读不到"的反馈，建议用全局配置
- Trae 已知问题：**服务若在 Trae 启动之后才起来**，连接可能不刷新——先起服务再开 Trae，或重开窗口

---

## 六、其他 MCP 客户端

Cursor、Cherry Studio、自研 agent 等，只要能配置 **Streamable HTTP + URL**（必要时加 `Authorization` 头）即可接入。填写方式：

| 字段 | 值 |
|---|---|
| 传输类型 | Streamable HTTP / HTTP（不同客户端叫法不同；若只提供 SSE，则本服务不适用，改用兼容层） |
| URL | `http://<主机>:<端口>/mcp/` |
| Header（远程时） | `Authorization: Bearer <token>` |

工具名与参数由服务端统一下发，客户端无需适配。

---

## 七、验证

在 agent 中对它说「列出充电桩」，应调用 `list_charge_points` 并返回桩列表。

也可以直接用脚本确认端点可用：

```powershell
cd <安装目录>
.\.venv\Scripts\python -c "
import asyncio
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
async def m():
    async with streamable_http_client('http://<主机>:<端口>/mcp/') as s:
        async with ClientSession(s[0], s[1]) as c:
            await c.initialize()
            print([t.name for t in (await c.list_tools()).tools])
asyncio.run(m())
"
```

正常应输出 9 个工具：

```
list_cases, get_plan, list_charge_points, get_run, get_trace,
run_case, run_suite, stop_run, send_frame
```

多客户端可同时连接（各自独立会话），但**测试执行是单飞的**，见第九节。

### 验证「MCP 自动化测试真的能发现问题」

不要只看"能跑通"，跑下面这组脚本——它会故意制造失败、并发、超时和坏输入，
断言 MCP 这层能如实发现并定位：

```powershell
python tests\test_mcp_contract.py     # MCP 工具契约（约 15s）
python tests\test_mcp_e2e.py          # 端到端冒烟（约 30s）
python tests\run_all.py               # 全量回归
```

`test_mcp_contract.py` 断言的内容：

| 检查 | 期望 |
|---|---|
| 工具与参数 schema | 9 个工具齐全；`run_case` 声明了 `case_id` / `charge_box_id` 必填 |
| 参数错误 | 缺参、类型错误被 MCP 层拒绝；不存在的 run/case/桩返回 `error` |
| 真实失败 | 桩回 `Accepted`、用例断言 `Rejected` → `failed`，`failures[0].step=1`，备注带上真实应答与期望 |
| 定位到步骤 | 第 2 步失败时 `failures[0].step=2` |
| 超时 | 等不到的桩上报 → `failed`，备注写明超时，trace 有 `timeout` 事件 |
| 并发 | 5 个独立会话同时 `run_case`，只放行 1 个，落败方不留 `running` 记录 |
| 停止 | `stop_run` 后落终态，且能立即再跑；重复停止不崩 |
| 跳过 | 门禁阶段跳过 → `skipped`；已开跑后跳过 → `abnormal`（人工中止） |
| 报告 | 单条/全量导出 txt/csv/xlsx 与 trace 都有内容，`message_count` 与 trace 一致 |

### 管理界面开了 HTTPS 时

MCP 跟着走 https，客户端要信任那张证书：

```powershell
python toolsun_suite.py --base https://<主机>:8000 --ca data	ls\server.crt ...
```

agent 侧把同一张证书导入其信任库（或客户端支持的 CA 配置项），否则握手阶段就会失败。
**自签证书只适合内网**；对外请用正式 CA 签发。

### 工具失败时的返回形态

| 情况 | 返回 |
|---|---|
| 桩不在线 / 用例不存在 / 已有测试在跑 | `{"error": "…"}`（`isError=false`，agent 可读文本自行处理） |
| 用例跑完但未通过 | `status=failed` + `failures[]`（哪一步、为什么）+ `note`（真实应答与期望）+ `run_id` |
| 超过 `timeout_s` 未结束 | `status=running` + `run_id`，之后用 `get_run` / `get_trace` |
| 参数缺失 / 类型不符 | MCP 协议层 `isError=true`，调用不会到达服务端 |
| HTTP 层（页面/接口）桩回 CALLERROR | `502` + `{"code": "InternalError", …}`；请求体不是 JSON → `400` |

---

## 八、访问控制

### 先定 `<主机>` 填什么

`<主机>` 不是服务端配置项，而是**agent 从哪个地址能访问到服务**，由 agent 所在位置决定：

| agent 在哪 | `<主机>` 填 | 服务端 `OCPP_MCP_ACCESS` | 客户端是否带 token |
|---|---|---|---|
| 与服务同机 | `127.0.0.1`（或 `localhost`） | `local`（默认，不用设） | 不带 |
| 同局域网另一台机器 | 服务机的内网 IP，如 `192.168.1.23` | `token` | 带 |
| 公网 / 云端 agent | 反代或内网穿透后的公网地址 | `token`（**不要用 `open`**） | 带 |

跨机接入的四个条件，缺一不可：

| # | 条件 | 说明 |
|---|---|---|
| 1 | 服务监听对外网卡 | 默认 `0.0.0.0`，不用改 |
| 2 | agent 到服务网络可达 | 同网段直连；跨网段需路由；公网需反代/穿透 |
| 3 | 防火墙放行 Web 端口 | 默认 8000（`OCPP_WEB_PORT` 可改） |
| 4 | 访问控制放行 | `local` 档对非回环地址一律 403，必须改 `token` 或 `open` |

> 云端 agent（claude.ai、云端 WorkBuddy 任务等）看不到 `192.168.x.x` 这类内网地址，第 2 条只能靠穿透解决。

### 三档模式

`/mcp` 默认只允许本机访问，由 `OCPP_MCP_ACCESS` 控制。**Web 页面与其他 API 不受影响。**

| 取值 | 行为 | 适用场景 |
|---|---|---|
| `local`（默认） | 仅 127.0.0.1 / ::1 可访问 | agent 与本服务同机 |
| `token` | 本机直通；远程需 `Authorization: Bearer <OCPP_MCP_TOKEN>` | agent 在另一台机器 |
| `open` | 不限制 | 内网临时调试，用完即关 |

token 模式启动示例：

```powershell
$env:OCPP_MCP_ACCESS = "token"
$env:OCPP_MCP_TOKEN  = "<token>"
Start-Process "<安装目录>\ocpp_server.exe" -WorkingDirectory "<安装目录>"
```

对应客户端配置：

```powershell
# Claude Code
claude mcp add -s user --transport http --header "Authorization: Bearer <token>" `
  ocpp-test-mode http://<主机>:<端口>/mcp/
```

```json
// WorkBuddy / Trae 的 mcp.json 中对应条目（Trae 不需要 type 字段）
{
  "type": "streamable-http",
  "url": "http://<主机>:<端口>/mcp/",
  "headers": { "Authorization": "Bearer <token>" }
}
```

**网络可达性**：云端 agent（例如在云端执行的 WorkBuddy 任务）访问不到内网地址，需要用反向代理或内网穿透把 `<端口>` 暴露为可访问地址；仅局域网内使用时直接填内网 IP 即可。

---

## 九、常见问题

本节是**人工排障表**，服务端与 agent 都不读它。三类条目性质不同：

- **代码固化**（`403` / `401` / `已有进行中的测试`）：文案与行为写死在 `web/app.py`、`web/mcp_api.py`，换任何一台机器都一致
- **按环境重填**（地址、端口、token、防火墙、客户端配置路径与版本）：诊断链条不变，只有具体值按新机器填
- **需现场判断**（用例无法执行）：看 `list_charge_points` 与 `get_trace`，没有固定答案

> 连接层的错（403 / 401 / 421）发生在 MCP 握手之前，agent 看不到原因，只能由人判断；工具返回的错误文本（`已有进行中的测试`、`skipped` 原因、`应答内容不符`）agent 能读到并自行处理。

| 现象 | 原因 | 处理 |
|---|---|---|
| `403 MCP 仅允许本机访问` | 服务为 `local` 档，请求来自非回环地址 | 改 `OCPP_MCP_ACCESS=token`（并带 token），或临时 `open` |
| `401 MCP 需要 Authorization: Bearer` | `token` 档但未带或令牌不匹配 | 检查 header 是否为 `Bearer <token>` |
| `421 Misdirected Request` | 服务端未放开 MCP 自带的 Host 校验 | 使用支持该配置的新版本；`local` 模式下远程本就不允许，属正常 |
| 连接成功但工具调用超时 | `run_case` 默认同步等待 60 秒 | 调大客户端超时；或让 agent 传较小的 `timeout_s`，超时后轮询 `get_run` |
| 返回「已有进行中的测试」 | 单飞约束：同一时刻只允许一条测试 | 等前一条结束；避免多个 agent/页面同时发起 |
| 工具列表为空 | 注册后未新开会话 / 客户端未重载配置 | Claude 新开对话；WorkBuddy、Trae 重启应用 |
| Trae 里连不上但服务正常 | Trae 在服务之前启动，未刷新连接 | 先起服务再开 Trae，或重开窗口 |
| 用例无法执行 | 桩不在线、用例未导入或前置条件不满足 | 先 `list_charge_points` 确认在线；门禁不满足会返回 `skipped` 并说明原因 |

---

## 十、给 agent 的调用建议

- **不要自己编排报文序列**：用 `run_case` / `run_suite`，步骤推进与判定由服务端执行器负责
- **失败先取 trace**：`get_trace(run_id)` 返回每步事件与完整原始报文，比让模型猜测更可靠
- **需要现场配合的用例**：用例可声明 `require`（连接器状态门禁）与 `manual`（操作提示）；
  测试页会显示指引与倒计时，报文一到立即推进；测试者可随时「跳过本用例」，
  未开跑记 `skipped`、跑了一半记 `abnormal`，两者都不算通过也不算设备失败
- **同一台桩不要并行**：单飞约束是设计使然，并行只会让报文互相污染

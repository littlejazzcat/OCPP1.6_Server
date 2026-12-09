# OCPP 1.6 Server 实现方案

> 基于 `ocppv16_server/需求/20260703.md` | 2026-06-30

---

## 一、需求确认

| # | 需求 | 关键约束 |
|---|------|----------|
| 1 | OCPP 1.6 Server 端 | 即 CSMS（中央管理系统）角色 |
| 2 | 基于 `mobilityhouse/ocpp` 开源库 + Python | Python 生态，不引入 Java/其他语言 |
| 3 | Web 管理界面（类似 Monta 平台） | 需要可视化操作充电桩、查看交易 |
| 4 | 以太网实时通信 | WebSocket，充电桩主动连接服务器 |

---

## 二、总体架构

```
                        充电桩（WebSocket 客户端）
                    CP_1          CP_2          CP_N
                     │             │             │
                     └──────┬──────┴──────┬──────┘
                            │  ws://host:9000/{charge_point_id}
                            │  subprotocol: ocpp1.6
                            ▼
              ┌─────────────────────────────┐
              │     WebSocket Server        │
              │     (websockets 库)          │
              │     端口: 9000              │
              └─────────────┬───────────────┘
                            │  每连接创建一个 ChargePoint 实例
                            ▼
              ┌─────────────────────────────┐
              │     OCPP 协议层              │
              │     (mobilityhouse/ocpp)     │
              │  · 消息序列化/反序列化        │
              │  · message_type 路由         │
              │  · Payload 格式校验           │
              │  · @on() 装饰器分发           │
              └─────────────┬───────────────┘
                            │
              ┌─────────────▼───────────────┐
              │      业务逻辑层              │
              │  · 充电桩注册/认证           │
              │  · 事务(Transaction)管理     │
              │  · 电表数据存储              │
              │  · 远程命令下发              │
              │  · 状态追踪与心跳            │
              └─────────────┬───────────────┘
                            │
              ┌─────────────▼───────────────┐
              │       数据层                 │
              │  SQLAlchemy ORM             │
              │  SQLite（开发）/ PostgreSQL  │
              └─────────────┬───────────────┘
                            │
              ┌─────────────▼───────────────┐
              │    Web 层 (FastAPI)          │
              │  端口: 8000                  │
              │  ┌─────────────────────┐    │
              │  │  REST API           │    │
              │  │  GET/POST/DELETE    │    │
              │  ├─────────────────────┤    │
              │  │  Web UI (Jinja2)    │    │
              │  │  · Dashboard        │    │
              │  │  · 充电桩管理        │    │
              │  │  · 交易记录          │    │
              │  │  · 远程操作          │    │
              │  ├─────────────────────┤    │
              │  │  SSE 实时推送        │    │
              │  │  (状态/交易/电表)     │    │
              │  └─────────────────────┘    │
              └─────────────────────────────┘
```

**两个进程，一个系统**：WebSocket Server 和 FastAPI Web Server 可以合并为一个 `asyncio` 进程，共享同一个事件循环和数据库连接池。

---

## 三、技术选型

| 层次 | 选型 | 理由 |
|------|------|------|
| OCPP 协议 | `mobilityhouse/ocpp` | 需求指定，MIT 许可证，成熟稳定 |
| WebSocket | `websockets` | ocpp 库的推荐搭配，asyncio 原生 |
| Web 框架 | **FastAPI** | Python 异步框架，自带 WebSocket/SSE 支持，自动生成 API 文档 |
| 模板引擎 | Jinja2 | FastAPI 内置支持，渲染服务端页面 |
| ORM | SQLAlchemy（异步） | 成熟的 Python ORM，支持 SQLite/PostgreSQL |
| 数据库 | SQLite → PostgreSQL | 开发用 SQLite 零配置起步，生产迁 PostgreSQL |
| 前端（可选升级） | htmx 或 Alpine.js | 轻量方案，无需引入 React/Vue 构建工具链 |

---

## 四、项目目录结构

```
ocppv16_server/
├── main.py                 # 统一入口，启动 WebSocket + FastAPI
├── config.py               # 配置文件（端口、数据库URL等）
├── requirements.txt        # 依赖清单
│
├── ocpp_server/            # OCPP 协议 + WebSocket 层
│   ├── __init__.py
│   ├── server.py           # WebSocket 服务器启动逻辑
│   └── charge_point.py     # ChargePoint 子类，所有 @on() 消息处理器
│
├── services/               # 业务逻辑层
│   ├── __init__.py
│   ├── cp_service.py       # 充电桩管理（注册、状态、心跳）
│   ├── auth_service.py     # 授权管理（RFID、白名单）
│   ├── transaction_service.py  # 事务管理（开始/停止/电表）
│   └── remote_service.py   # 远程命令下发（Reset/ChangeConfig等）
│
├── models/                 # 数据模型
│   ├── __init__.py
│   ├── database.py         # SQLAlchemy 引擎 + Session 工厂
│   └── schema.py           # 表定义（ORM Model）
│
├── web/                    # Web 层
│   ├── __init__.py
│   ├── app.py              # FastAPI 应用实例
│   ├── routes.py           # 页面路由
│   ├── api.py              # REST API 端点
│   ├── sse.py              # SSE 实时推送
│   └── templates/          # Jinja2 模板
│       ├── base.html       # 基础布局
│       ├── dashboard.html  # 仪表盘首页
│       ├── charge_points.html  # 充电桩列表/详情
│       ├── transactions.html   # 交易记录
│       └── operations.html     # 远程操作面板
│
├── static/                 # 静态资源
│   └── style.css
│
└── tests/                  # 测试
    ├── test_server.py      # WebSocket 服务测试
    └── test_simulator.py   # 充电桩模拟器（测试用）
```

---

## 五、核心数据模型

参考 SteVe 的设计，精简为核心 5 张表：

```
charge_points                          transactions
┌──────────────────────┐              ┌──────────────────────┐
│ id (PK)              │              │ id (PK)              │
│ charge_box_id (UNIQUE)│◄────────────│ charge_point_id (FK) │
│ vendor               │              │ connector_id         │
│ model                │              │ id_tag               │
│ serial_number        │              │ start_timestamp      │
│ firmware_version     │              │ end_timestamp        │
│ iccid                │              │ meter_start (Wh)     │
│ imsi                 │              │ meter_stop (Wh)      │
│ last_heartbeat       │              │ stop_reason          │
│ online (bool)        │              │ created_at           │
│ created_at           │              └──────────────────────┘
└──────────────────────┘                       │
                                               │ 1:N
connectors                                     ▼
┌──────────────────────┐              meter_values
│ id (PK)              │              ┌──────────────────────┐
│ charge_point_id (FK) │◄─────────────│ id (PK)              │
│ connector_id (1,2..) │              │ transaction_id (FK)  │
│ status               │              │ connector_id         │
│ error_code           │              │ timestamp            │
│ updated_at           │              │ value (JSON)         │
└──────────────────────┘              └──────────────────────┘

ocpp_tags
┌──────────────────────┐
│ id (PK)              │
│ id_tag (UNIQUE)      │
│ parent_id_tag        │
│ expiry_date          │
│ blocked (bool)       │
└──────────────────────┘
```

---

## 六、OCPP 消息处理清单

### 6.1 第一阶段必实现（Core Profile 核心）

| 消息 | 方向 | 处理器逻辑 |
|------|------|-----------|
| **BootNotification** | CP→CS | 验证 chargeBoxId，记录 vendor/model，更新 online=true，下发 heartbeat 间隔 |
| **Heartbeat** | CP→CS | 更新 last_heartbeat 时间戳 |
| **Authorize** | CP→CS | 查 ocpp_tags 表，返回 Accepted / Blocked / Expired |
| **StartTransaction** | CP→CS | 创建 transaction 记录，返回 transactionId |
| **StopTransaction** | CP→CS | 更新 transaction 记录（end_time, meter_stop, reason） |
| **MeterValues** | CP→CS | 存入 meter_values 表（JSON 格式存 sampledValue） |
| **StatusNotification** | CP→CS | 更新 connectors 表的 status / error_code |

### 6.2 第二阶段扩展（远程控制 + 管理）

| 消息 | 方向 | 说明 |
|------|------|------|
| **RemoteStartTransaction** | CS→CP | Web UI 触发，向指定充电桩下发开始充电命令 |
| **RemoteStopTransaction** | CS→CP | Web UI 触发，停止指定事务 |
| **Reset** | CS→CP | 软复位/硬复位 |
| **ChangeConfiguration** | CS→CP | 远程修改充电桩配置参数 |
| **GetConfiguration** | CS→CP | 读取充电桩配置 |
| **ClearCache** | CS→CP | 清除本地授权缓存 |
| **UnlockConnector** | CS→CP | 解锁连接器 |
| **TriggerMessage** | CS→CP | 触发充电桩主动上报指定消息 |

### 6.3 第三阶段（按需）

- Smart Charging：`SetChargingProfile` / `ClearChargingProfile` / `GetCompositeSchedule`
- Firmware Management：`UpdateFirmware` / `GetDiagnostics`
- Reservation：`ReserveNow` / `CancelReservation`

---

## 七、Web UI 页面规划

参考 Monta 和 SteVe 的布局：

| 页面 | 路由 | 功能 |
|------|------|------|
| **仪表盘** | `/` | 充电桩在线/离线统计，最近交易，实时事件流 |
| **充电桩列表** | `/charge-points` | 表格：ID、厂商、型号、状态、最后心跳、操作按钮 |
| **充电桩详情** | `/charge-points/{id}` | 基本信息 + 连接器状态 + 远程操作面板 + 历史交易 |
| **交易记录** | `/transactions` | 分页表格：桩ID、标签、开始/结束时间、电量、费用 |
| **OCPP 标签** | `/tags` | RFID 卡管理：添加、禁用、过期管理 |
| **远程操作** | `/operations` | 选择充电桩 → 选择命令 → 填写参数 → 下发 → 查看响应 |
| **API 文档** | `/docs` | FastAPI 自动生成的 Swagger UI |

### 实时推送（SSE）

- `/sse/status`：充电桩上下线事件
- `/sse/transactions`：新交易开始/结束
- `/sse/meters/{cp_id}`：指定充电桩的实时电表数据

---

## 八、进程模型

```python
# main.py —— 统一入口，一个 asyncio 事件循环
import asyncio
import uvicorn
from ocpp_server.server import start_ws_server
from web.app import app

async def main():
    # 初始化数据库
    await init_db()
    
    # 启动 WebSocket 服务器（后台任务）
    ws_task = asyncio.create_task(start_ws_server())
    
    # 启动 FastAPI（阻塞主线程）
    config = uvicorn.Config(app, host="0.0.0.0", port=8000)
    server = uvicorn.Server(config)
    await server.serve()

if __name__ == "__main__":
    asyncio.run(main())
```

- **WebSocket Server**：端口 9000，接收充电桩连接
- **FastAPI Web**：端口 8000，浏览器访问 `http://localhost:8000`
- 两者共享同一个 `asyncio` 事件循环和同一个数据库 Session 工厂

---

## 九、充电桩连接流程

```
充电桩                            CSMS (本系统)
  │                                    │
  │── WebSocket connect ──────────────►│ ws://host:9000/CP_001
  │   subprotocol: ocpp1.6             │ 从 URL path 提取 charge_point_id
  │                                    │ 创建 ChargePoint 实例
  │                                    │
  │── BootNotification ───────────────►│ @on(Action.boot_notification)
  │   {vendor, model, serial...}      │ 验证/记录 charge_point → online=true
  │◄─ BootNotification.conf ──────────│ 返回 Accepted + heartbeat_interval
  │                                    │
  │── StatusNotification ────────────►│ 更新 connectors 表
  │                                    │ SSE 推送状态变更到 Web UI
  │                                    │
  │── Heartbeat ◄─────────────────────►│ 更新 last_heartbeat
  │   (每 interval 秒)                  │
  │                                    │
  │── Authorize ──────────────────────►│ 查 ocpp_tags 表
  │◄─ Authorize.conf ─────────────────│ Accepted / Blocked
  │                                    │
  │── StartTransaction ───────────────►│ 创建 transaction 记录
  │◄─ StartTransaction.conf ──────────│ 返回 transactionId
  │                                    │
  │── MeterValues ────────────────────►│ 存入 meter_values
  │   (充电过程中持续上报)               │ SSE 推送到 Web UI
  │                                    │
  │── StopTransaction ────────────────►│ 更新 transaction 记录
  │◄─ StopTransaction.conf ───────────│
```

---

## 十、依赖清单

```
# requirements.txt
ocpp>=1.0.0           # OCPP 1.6 / 2.0.1 协议库
websockets>=12.0       # WebSocket 服务端/客户端
fastapi>=0.110.0       # Web 框架
uvicorn[standard]      # ASGI 服务器
jinja2                 # 模板引擎（FastAPI 内置）
sqlalchemy[asyncio]    # ORM
aiosqlite              # SQLite 异步驱动
sse-starlette          # SSE 实时推送
pydantic               # 数据校验（FastAPI 内置）
pydantic-settings      # 配置管理
```

---

## 十一、实施步骤

| 阶段 | 内容 | 预计时间 |
|------|------|----------|
| **Phase 1** | 搭骨架：`main.py` + WebSocket Server + 空 FastAPI，`pip install` 跑通 | 0.5h |
| **Phase 2** | 实现 Core Profile 7 条上行消息处理器 + SQLite 数据模型 | 1天 |
| **Phase 3** | Web UI 基础页面（仪表盘 + 充电桩列表 + 交易记录） | 1天 |
| **Phase 4** | 远程命令下发（Reset / RemoteStart / RemoteStop / ChangeConfig） | 0.5天 |
| **Phase 5** | SSE 实时推送 + 充电桩模拟器完善 | 0.5天 |
| **Phase 6** | 联调测试 + 文档 | 0.5天 |

---



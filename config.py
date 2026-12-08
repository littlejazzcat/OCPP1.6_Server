"""全局配置"""

from pydantic_settings import BaseSettings

# 当前版本号（发布时手动更新）
VERSION = "v1.1.0"


class Settings(BaseSettings):
    # WebSocket Server（充电桩连接）
    ws_host: str = "0.0.0.0"
    ws_port: int = 9000

    # Web Server（管理界面 + API）
    web_host: str = "0.0.0.0"
    web_port: int = 8000

    # 数据库：放在 data/ 下，打包不会清空（build.bat 会保留 data 目录）
    # 老版本在 exe 同级目录，启动时会自动搬过来
    database_url: str = "sqlite+aiosqlite:///data/ocpp_server.db"

    # OCPP 协议版本：连接时按子协议协商，同一端口可同时接 1.6 与 2.0.1 的桩
    ocpp_subprotocols: list[str] = ["ocpp1.6", "ocpp2.0.1"]
    # 单条 WebSocket 报文上限（MB）：批量 MeterValues 可能远超 websockets 默认的 1 MiB
    ws_max_mb: int = 16
    # 服务端 WebSocket 心跳（秒）：0 = 不发 ping。
    # 部分桩是手写的 WS 客户端，收到 ping 帧会直接断链，遇到这种桩就设 0
    ws_ping_interval: int = 30

    # TLS（wss）：证书与私钥都给了才启用；再给 CA 则要求充电桩出示客户端证书（双向 TLS）
    tls_cert: str = ""
    tls_key: str = ""
    tls_client_ca: str = ""

    # 管理界面 / REST / MCP 的 HTTPS：证书与私钥都给了才启用（与上面的 wss 证书可以不同）
    web_ssl_cert: str = ""
    web_ssl_key: str = ""

    # 默认心跳间隔（秒）
    default_heartbeat_interval: int = 60

    # 测试模式：用例声明“不限制”时，单次等待的运行时硬上限（秒）
    test_hard_cap_seconds: int = 300
    # 测试模式：导入的用例文件存放目录（不再存进数据库）
    test_import_dir: str = "data/test_imports"
    # 测试模式：导入文件大小上限（MB），覆盖全部 OCPP 协议用例时文件可能较大
    test_import_max_mb: int = 100
    # 测试模式：执行租约时长（秒）；后台标签页心跳会被浏览器节流，留足余量
    test_lease_seconds: int = 30

    # MCP 端点（/mcp）访问控制：local=仅本机 / token=本机直通+远程凭 token / open=不限制
    # Web 页面与其他 API 不受影响；未知取值按 local 处理
    mcp_access: str = "local"
    # token 模式下，远程客户端需携带 Authorization: Bearer <该值>
    mcp_token: str = ""

    model_config = {"env_prefix": "OCPP_", "env_file": ".env"}


settings = Settings()

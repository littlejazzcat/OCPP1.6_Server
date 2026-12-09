"""全局配置"""

from pydantic_settings import BaseSettings

# 当前版本号（发布时手动更新）
VERSION = "v1.2.0"


class Settings(BaseSettings):
    # WebSocket Server（充电桩连接）
    ws_host: str = "0.0.0.0"
    ws_port: int = 9000
    # 加密 wss 端口（与 ws 同进程共存；OCPP_TLS_MODE=off 时不监听）
    ws_tls_port: int = 9001

    # Web Server（管理界面 + API）
    web_host: str = "0.0.0.0"
    web_port: int = 8000

    # 数据库
    database_url: str = "sqlite+aiosqlite:///ocpp_server.db"

    # OCPP 协议版本（ocpp1.6J / ocpp1.6j 为兼容别名，服务端会记录不规范告警）
    ocpp_subprotocols: list[str] = ["ocpp1.6", "ocpp1.6J", "ocpp1.6j", "ocpp2.0.1"]

    # TLS（默认自动启用：证书不存在时自动生成，SAN 缺本机地址时自动重签）
    # OCPP_TLS_MODE=off 可强制回到明文 ws
    tls_mode: str = "auto"
    tls_cert: str = "certs/server.crt"
    tls_key: str = "certs/server.key"

    # 可选：WS Basic Auth，格式 "CP001:pwd,CP002:pwd"（为空不校验）
    ws_basic_auth: str = ""

    # 测试模式（v2）：用例导入、执行租约、等待上限
    test_hard_cap_seconds: int = 300
    test_import_dir: str = "data/test_imports"
    test_import_max_mb: int = 100
    test_lease_seconds: int = 30

    # MCP 端点（/mcp）访问控制：local=仅本机 / token=本机直通+远程凭 token / open=不限制
    mcp_access: str = "local"
    mcp_token: str = ""

    # 默认心跳间隔（秒）
    default_heartbeat_interval: int = 60

    model_config = {"env_prefix": "OCPP_", "env_file": ".env"}


settings = Settings()

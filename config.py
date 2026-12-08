"""全局配置"""

from pydantic_settings import BaseSettings

# 当前版本号（发布时手动更新）
VERSION = "v1.1.2"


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

    # OCPP 协议版本
    ocpp_subprotocols: list[str] = ["ocpp1.6"]

    # TLS（默认自动启用：证书不存在时自动生成，SAN 缺本机地址时自动重签）
    # OCPP_TLS_MODE=off 可强制回到明文 ws
    tls_mode: str = "auto"
    tls_cert: str = "certs/server.crt"
    tls_key: str = "certs/server.key"

    # 可选：WS Basic Auth，格式 "CP001:pwd,CP002:pwd"（为空不校验）
    ws_basic_auth: str = ""

    # 默认心跳间隔（秒）
    default_heartbeat_interval: int = 60

    model_config = {"env_prefix": "OCPP_", "env_file": ".env"}


settings = Settings()

"""WebSocket 服务器：接受充电桩连接"""

import asyncio
import base64
import http
import logging
import ssl
import sys
import time
from pathlib import Path

import websockets

from config import settings
from .charge_point import ChargePointHandler
from .charge_point_v201 import ChargePointV201Handler
from .protocol import version_of

logger = logging.getLogger("ocpp_server")

# 全局连接池：{charge_box_id: ChargePointHandler}
connections: dict[str, ChargePointHandler] = {}
# 连接序号，用于竞态判断
_conn_seq: dict[str, int] = {}
# 最后一次协商到的协议版本（断开后保留，页面按版本显示命令）
_last_version: dict[str, str] = {}


def _app_root() -> Path:
    """证书相对路径的基准目录：打包后取 exe 所在目录，源码运行取项目根目录"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _resolve_path(value: str) -> Path:
    p = Path(value)
    return p if p.is_absolute() else _app_root() / p


def _ws_credentials() -> dict[str, str]:
    """OCPP_WS_BASIC_AUTH="CP001:pwd,CP002:pwd" 解析；为空则不启用鉴权"""
    raw = (settings.ws_basic_auth or "").strip()
    creds: dict[str, str] = {}
    if raw:
        for part in raw.split(","):
            if ":" in part:
                user, _, pwd = part.partition(":")
                creds[user.strip()] = pwd.strip()
    return creds


async def _ws_process_request(connection, request):
    """握手前校验：子协议必须在允许列表内；配置了鉴权时校验 Basic Auth"""
    protos = [p.strip() for p in (request.headers.get("Sec-WebSocket-Protocol") or "").split(",") if p.strip()]
    allowed = settings.ocpp_subprotocols or ["ocpp1.6"]
    if not any(p in allowed for p in protos):
        logger.warning("[WS] 拒绝握手：子协议不合法（%s），允许 %s", protos or "未提供", allowed)
        return connection.respond(http.HTTPStatus.BAD_REQUEST,
                                  f"WebSocket subprotocol must include one of {', '.join(allowed)}\n")

    creds = _ws_credentials()
    if creds:
        identity = request.path.strip("/")
        auth = request.headers.get("Authorization", "")
        ok = False
        if auth.startswith("Basic "):
            try:
                user, _, pwd = base64.b64decode(auth[6:]).decode("utf-8").partition(":")
                ok = creds.get(user) == pwd
            except Exception:
                ok = False
        if not ok:
            logger.warning("[WS] 拒绝握手：%s 认证失败", identity)
            return connection.respond(http.HTTPStatus.UNAUTHORIZED, "Unauthorized\n")
    return None


def _disconnect_context(charge_point_id: str) -> tuple[str, str]:
    """断链时采集上下文：最后一条下发报文 / 正在跑的用例"""
    last_out = "-"
    try:
        from . import message_bus
        for m in reversed(list(message_bus._message_history)):
            if m.charge_box_id == charge_point_id and m.direction == "OUT":
                last_out = f"{m.action} @ {m.timestamp}"
                break
    except Exception:
        pass

    active_case = ""
    try:
        from . import test_runner
        st = test_runner.get_batch_state(charge_point_id)
        if st.get("running") and st.get("current"):
            active_case = st["current"]
    except Exception:
        pass
    return last_out, active_case


async def on_connect(connection: websockets.ServerConnection):
    """每个充电桩连接的处理入口"""
    charge_point_id = connection.request.path.strip("/")

    # 分配连接序号
    seq = _conn_seq.get(charge_point_id, 0) + 1
    _conn_seq[charge_point_id] = seq

    # 同一 identity 只保留最新连接（Monta 的 session 替换语义）
    stale = connections.get(charge_point_id)
    if stale is not None:
        try:
            await stale._connection.close(code=1000, reason="replaced by new connection")
            logger.info("[~] 旧连接被新连接替换: %s", charge_point_id)
        except Exception:
            pass

    logger.info(f"[+] Charge point connected: {charge_point_id} (#{seq})")

    # 连接建立即标记在线
    from models.database import async_session
    from services.cp_service import set_online as cp_set_online
    async with async_session() as db:
        await cp_set_online(db, charge_point_id, True)
        await db.commit()

    version = version_of(connection.subprotocol)
    _last_version[charge_point_id] = version
    if version == "1.6" and connection.subprotocol != "ocpp1.6":
        logger.warning(
            f"[!] {charge_point_id} 当前子协议为：{connection.subprotocol}，不符合规范要求"
            f"（OCPP 1.6 子协议应为 ocpp1.6）"
        )

    handler_cls = ChargePointV201Handler if version.startswith("2.") else ChargePointHandler
    handler = handler_cls(charge_point_id, connection)
    handler._conn_seq = seq
    connections[charge_point_id] = handler
    connected_at = time.monotonic()
    logger.info(f"[+] {charge_point_id} 协议版本 {version}（子协议 {connection.subprotocol}）")

    try:
        await handler.start()
    except websockets.exceptions.ConnectionClosed as e:
        seq_code = getattr(e, "code", None)
        uptime = int(time.monotonic() - connected_at)
        last_out, active_case = _disconnect_context(charge_point_id)
        if seq_code == 1006:
            # 无关闭帧 = 对端异常断开（设备重启/固件复位/断电/网络中断）
            logger.warning(
                f"[!] 桩异常断开 {charge_point_id} (#{seq}, code=1006 无关闭帧, 连接时长 {uptime}s)"
                f" | 最后下发: {last_out} | 运行中用例: {active_case or '-'}"
                f" — 常见原因：设备重启/固件崩溃复位/断电/网络中断"
            )
        else:
            logger.info(
                f"[-] Charge point disconnected: {charge_point_id} (#{seq}, code={seq_code}, 连接时长 {uptime}s)"
                f" | 最后下发: {last_out} | 运行中用例: {active_case or '-'}"
            )
    finally:
        if handler._conn_seq == _conn_seq.get(charge_point_id):
            # 通知测试：桩已离线，批跑尽快停止
            try:
                from . import test_runner
                test_runner.mark_offline(charge_point_id)
            except Exception:
                pass
            await handler.on_disconnect()
            connections.pop(charge_point_id, None)
        else:
            logger.info(f"[~] Charge point {charge_point_id} (#{seq}) already superseded, skip cleanup")


async def _serve(host: str, port: int, ssl_ctx):
    return await websockets.serve(
        on_connect,
        host,
        port,
        subprotocols=settings.ocpp_subprotocols,
        process_request=_ws_process_request,
        ping_interval=15,     # 对齐 Monta：15s 发一次 ping
        ping_timeout=15,      # 对齐 Monta：15s 未收到 pong 断开
        compression="deflate",  # permessage-deflate
        max_size=None,        # 不限制帧大小
        close_timeout=5,
        ssl=ssl_ctx,
    )


async def start_ws_server():
    """启动 WebSocket 服务器：明文 ws(主端口) + 加密 wss(独立端口) 同进程共存"""
    ssl_ctx = None
    tls_mode = (settings.tls_mode or "auto").strip().lower()
    tls_enabled = tls_mode not in ("0", "off", "false", "no", "disable", "disabled")
    if tls_enabled:
        try:
            from .tls_cert import ensure_server_cert
            cert_path = _resolve_path(settings.tls_cert)
            key_path = _resolve_path(settings.tls_key)
            sans = ensure_server_cert(cert_path, key_path)
            logger.info("TLS SAN: %s", ", ".join(sans))
            ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ssl_ctx.load_cert_chain(str(cert_path), str(key_path))
            # OCPP 1.6 Profile 2 的加密部分：只加密，不要求客户端证书
            ssl_ctx.verify_mode = ssl.CERT_NONE
        except Exception as e:
            logger.error("TLS 初始化失败，仅提供明文 ws：%s", e)
            ssl_ctx = None

    servers = []
    endpoints = []

    # 明文主端口
    servers.append(await _serve(settings.ws_host, settings.ws_port, None))
    endpoints.append(f"ws://{settings.ws_host}:{settings.ws_port}")

    # 加密端口：同一个进程、同一份连接池，方便新旧桩同时接入
    tls_port = int(settings.ws_tls_port or 0)
    if ssl_ctx is not None:
        if tls_port and tls_port != settings.ws_port:
            try:
                servers.append(await _serve(settings.ws_host, tls_port, ssl_ctx))
                endpoints.append(f"wss://{settings.ws_host}:{tls_port}")
            except OSError as e:
                logger.error(f"wss 端口 {tls_port} 启动失败（不影响明文 ws）：{e}")
        else:
            logger.warning("wss 端口未配置或与 ws 端口相同，仅提供明文 ws")

    logger.info(f"WebSocket server started ✓ ({' + '.join(endpoints)})")
    await asyncio.gather(*(s.wait_closed() for s in servers))


def get_connection(charge_box_id: str) -> ChargePointHandler | None:
    """获取充电桩连接（供 Web 层调用）"""
    return connections.get(charge_box_id)


def get_version(charge_box_id: str) -> str | None:
    """该桩最后一次协商到的协议版本；从未连接过返回 None"""
    return _last_version.get(charge_box_id)


def get_online_charge_points() -> list[str]:
    """获取当前在线的充电桩列表"""
    return list(connections.keys())

"""WebSocket 服务器：接受充电桩连接"""

import asyncio
import logging
import ssl
from urllib.parse import unquote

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
# 最后一次协商到的协议版本（断开后仍保留，界面/后台还能按对的版本列命令）
_last_version: dict[str, str] = {}

MAX_ID_LEN = 128


def charge_point_id_problem(charge_point_id: str) -> str | None:
    """桩号合法性：作为连接表的主键，不能为空、不能带路径分隔符/控制字符"""
    if not charge_point_id:
        return "充电桩编号为空（URL 路径应为 /{charge_box_id}）"
    if len(charge_point_id) > MAX_ID_LEN:
        return f"充电桩编号超过 {MAX_ID_LEN} 字符"
    if any(c in charge_point_id for c in "/\\") or any(ord(c) < 32 for c in charge_point_id):
        return "充电桩编号含非法字符"
    return None


async def _close_superseded(old: ChargePointHandler):
    """后台关闭被接管的旧连接（半死连接要等满 close_timeout，不能占着前台）"""
    try:
        await old._connection.close(code=1012, reason="superseded by new connection")
    except Exception:
        pass


async def on_connect(connection: websockets.ServerConnection):
    """每个充电桩连接的处理入口"""
    charge_point_id = unquote(connection.request.path).strip("/")

    problem = charge_point_id_problem(charge_point_id)
    if problem:
        logger.warning(f"[-] 拒绝连接：{problem}")
        await connection.close(code=1008, reason=problem[:120])
        return
    allowed = settings.ocpp_subprotocols or ["ocpp1.6"]
    if connection.subprotocol not in allowed:
        reason = (f"缺少 WebSocket 子协议，需要 {' 或 '.join(allowed)}"
                  if connection.subprotocol is None
                  else f"子协议 {connection.subprotocol} 不受支持（支持：{', '.join(allowed)}）")
        logger.warning(f"[-] 拒绝连接 [{charge_point_id}]：{reason}")
        await connection.close(code=1002, reason=reason[:120])
        return

    # 分配连接序号
    seq = _conn_seq.get(charge_point_id, 0) + 1
    _conn_seq[charge_point_id] = seq

    logger.info(f"[+] Charge point connected: {charge_point_id} (#{seq})")

    # 连接建立即标记在线
    from models.database import async_session
    from services.cp_service import set_online as cp_set_online
    async with async_session() as db:
        await cp_set_online(db, charge_point_id, True)
        await db.commit()

    version = version_of(connection.subprotocol)
    _last_version[charge_point_id] = version
    handler_cls = ChargePointV201Handler if version.startswith("2.") else ChargePointHandler
    handler = handler_cls(charge_point_id, connection)
    handler._conn_seq = seq
    logger.info(f"[+] {charge_point_id} 协议版本 {version}（子协议 {connection.subprotocol}）")

    # 同桩号重连：立刻由新连接接管。旧连接打上 superseded 标记后不再处理/应答报文，
    # 关闭握手放到后台做——旧连接如果是半死的（4G 掉线、对端没回 close 帧），
    # 前台 await close() 会卡满 close_timeout(5s)，新连接这 5 秒收不到任何应答，
    # 桩超时后又重连，形成"连上就断"的循环。
    old = connections.get(charge_point_id)
    connections[charge_point_id] = handler
    if old is not None:
        logger.info(f"[~] Charge point {charge_point_id} reconnected (#{seq})，关闭旧连接")
        old._superseded = True
        asyncio.create_task(_close_superseded(old))

    try:
        await handler.start()
    except websockets.exceptions.ConnectionClosed as e:
        reason = f"code={e.code}" if hasattr(e, 'code') else str(e)
        logger.info(f"[-] Charge point disconnected: {charge_point_id} (#{seq}, {reason})")
    finally:
        if handler._conn_seq == _conn_seq.get(charge_point_id):
            await handler.on_disconnect()
            connections.pop(charge_point_id, None)
        else:
            logger.info(f"[~] Charge point {charge_point_id} (#{seq}) already superseded, skip cleanup")


def tls_enabled() -> bool:
    return bool(settings.tls_cert and settings.tls_key)


def build_ssl_context() -> ssl.SSLContext | None:
    """按配置构建服务端 TLS 上下文；没配证书就返回 None（明文 ws）"""
    if not tls_enabled():
        return None
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(settings.tls_cert, settings.tls_key)
    if settings.tls_client_ca:
        # 双向 TLS：充电桩也必须出示由该 CA 签发的证书
        ctx.load_verify_locations(settings.tls_client_ca)
        ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


async def start_ws_server():
    """启动 WebSocket 服务器（配了证书就是 wss）"""
    scheme = "wss" if tls_enabled() else "ws"
    logger.info(
        f"WebSocket server starting on {settings.ws_host}:{settings.ws_port} "
        f"({scheme}{', 双向 TLS' if settings.tls_client_ca else ''})"
    )
    server = await websockets.serve(
        on_connect,
        settings.ws_host,
        settings.ws_port,
        ssl=build_ssl_context(),
        subprotocols=settings.ocpp_subprotocols,
        # 0 = 不发 ping：手写的桩客户端可能把 ping 帧当成非法数据直接断链
        ping_interval=(settings.ws_ping_interval or None),
        ping_timeout=None,    # pong 超时不关连接
        close_timeout=5,
        # 默认 1 MiB 会把合法的 MeterValues 批量上报打成 1009 断连
        max_size=max(1, int(getattr(settings, "ws_max_mb", 16))) * 1024 * 1024,
        max_queue=32,
    )
    logger.info("WebSocket server started ✓")
    await server.wait_closed()


def get_connection(charge_box_id: str) -> ChargePointHandler | None:
    """获取充电桩连接（供 Web 层调用）"""
    return connections.get(charge_box_id)


def get_version(charge_box_id: str) -> str | None:
    """最后一次协商到的版本；离线也返回历史值"""
    handler = connections.get(charge_box_id)
    return handler.version if handler else _last_version.get(charge_box_id)


def get_online_charge_points() -> list[str]:
    """获取当前在线的充电桩列表"""
    return list(connections.keys())

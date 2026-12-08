"""共享消息通道 —— 用于在 OCPP 层和 Web 层之间传递实时报文"""

import asyncio
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal


@dataclass
class OcppMessage:
    """一条 OCPP 报文记录"""
    charge_box_id: str
    direction: Literal["IN", "OUT"]  # IN=收到充电桩消息, OUT=发给充电桩
    action: str                      # 消息类型
    payload: dict = field(default_factory=dict)
    seq: int = 0                     # 全局递增序号
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).strftime("%H:%M:%S.%f")[:-3])
    msg_type: int = 0                # 2=CALL, 3=CALLRESULT, 4=CALLERROR, 0=其他
    raw: str = ""                    # 完整原始报文，如 [2,"id","Action",{...}]


# 全局消息队列（SSE 端轮询 drain）
_message_queue: asyncio.Queue[OcppMessage] = asyncio.Queue(maxsize=500)

# 历史消息缓存（不设上限，持久到重启清空）
_message_history: list[OcppMessage] = []
_seq_counter: int = 0

# 原始报文缓存（终端显示的完整 JSON 数组）
_raw_history: list[dict] = []
_raw_seq_counter: int = 0

# 等待与下一条“处理后报文”配对的原始报文：{(cp, direction): (monotonic时间, raw)}
_pending_raw: dict[tuple[str, str], tuple[float, str]] = {}


def publish(msg: OcppMessage):
    """发布一条报文（OCPP 层调用）"""
    global _seq_counter
    _seq_counter += 1
    msg.seq = _seq_counter
    if not msg.raw:
        entry = _pending_raw.pop((msg.charge_box_id, msg.direction), None)
        if entry and time.monotonic() - entry[0] < 2.0:
            msg.raw = entry[1]
    _message_history.append(msg)
    # 测试模式旁路采集（不影响常规日志）
    try:
        from . import test_session
        test_session.observe(msg)
    except Exception:
        pass

    # 放队列（非阻塞，满了丢弃最旧的）
    try:
        _message_queue.put_nowait(msg)
    except asyncio.QueueFull:
        try:
            _message_queue.get_nowait()
            _message_queue.put_nowait(msg)
        except (asyncio.QueueEmpty, asyncio.QueueFull):
            pass


def get_history_page(offset: int = 0, limit: int = 10) -> dict:
    """分页获取历史消息（从旧到新排序）"""
    total = len(_message_history)
    start = max(0, total - offset - limit)
    end = total - offset
    page = _message_history[start:end]
    return {
        "messages": page,
        "total": total,
        "has_newer": offset > 0,
        "has_older": end < total,
    }


def clear_history():
    """清除所有历史消息"""
    global _seq_counter, _raw_seq_counter
    _message_history.clear()
    _raw_history.clear()
    _pending_raw.clear()
    _seq_counter = 0
    _raw_seq_counter = 0
    # 同时清空队列
    while not _message_queue.empty():
        try:
            _message_queue.get_nowait()
        except asyncio.QueueEmpty:
            break


def publish_raw(charge_box_id: str, direction: str, raw_json: str):
    """存储原始报文（终端显示格式）"""
    global _raw_seq_counter
    _raw_seq_counter += 1
    now = datetime.now(timezone.utc)
    _raw_history.append({
        "seq": _raw_seq_counter,
        "charge_box_id": charge_box_id,
        "direction": direction,
        "raw": raw_json,
        "timestamp": now.strftime("%H:%M:%S.%f")[:-3],
        "ts_iso": now.isoformat(),
    })
    _pending_raw[(charge_box_id, direction)] = (time.monotonic(), raw_json)


def get_all_history() -> list[OcppMessage]:
    return list(_message_history)


def get_raw_history() -> list[dict]:
    """获取所有原始报文"""
    return _raw_history


def clear_raw_history():
    """清除原始报文缓存"""
    global _raw_seq_counter
    _raw_history.clear()
    _raw_seq_counter = 0

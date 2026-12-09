"""测试模式：当前测试会话的报文采集（内存暂存，停止时落库）

与常规报文日志完全独立：只是在 publish() 时旁路复制一份，不改动 _message_history。
同一时刻只允许一个测试会话（ponytail: 全局单会话；需要并行测试时改为按 run_id 分组）。
"""

from datetime import datetime, timezone

MAX_MESSAGES = 5000           # 单次测试最多记录条数，超出后停止追加
MAX_RAW = 64 * 1024           # 单条报文原文上限，超出截断


class ActiveRun:
    def __init__(self, run_id: int, name: str, case_id: str, charge_box_id: str,
                 executor: str = "browser"):
        self.run_id = run_id
        self.name = name
        self.case_id = case_id
        self.charge_box_id = charge_box_id
        # browser = 页面里的 runner.js；server = services/test_executor.py（agent/MCP 调用）
        self.executor = executor
        self.messages: list[dict] = []
        self.truncated = False
        # 当前等待中的步骤（供 /live 展示给测试者：步骤、提示、开始时间）
        self.live: dict = {}

    def observe(self, msg):
        if msg.charge_box_id != self.charge_box_id:
            return
        if len(self.messages) >= MAX_MESSAGES:
            self.truncated = True
            return
        self.messages.append({
            "seq": len(self.messages) + 1,
            "ts_iso": datetime.now(timezone.utc).isoformat(),
            "direction": msg.direction,
            "msg_type": msg.msg_type,
            "action": msg.action,
            "payload": msg.payload,
            "raw": (msg.raw or "")[:MAX_RAW],
        })


_active: ActiveRun | None = None

# 测试者点“跳过本用例”时置位，执行器在等待循环里消费
_skips: set[int] = set()


def request_skip(run_id: int):
    _skips.add(int(run_id))


def is_skip_requested(run_id: int) -> bool:
    return int(run_id) in _skips


def clear_skip(run_id: int):
    _skips.discard(int(run_id))


def start(run_id: int, name: str, case_id: str, charge_box_id: str,
          executor: str = "browser") -> ActiveRun | None:
    """占用单飞会话槽；已有会话时返回 None。

    单飞语义只在这里判定：调用方在「检查空闲」和「占用」之间有 await（查库、编译用例），
    先 check 再 start 会让两个并发请求同时通过。调用方拿到 None 时负责回滚刚建的记录。
    """
    global _active
    if _active is not None:
        return None
    _active = ActiveRun(run_id, name, case_id, charge_box_id, executor)
    return _active


def stop() -> ActiveRun | None:
    global _active
    run, _active = _active, None
    if run is not None:
        try:
            from . import test_lock
            test_lock.release(run.charge_box_id, "v2")
        except Exception:
            pass
    return run


def get_active() -> ActiveRun | None:
    return _active


def observe(msg):
    """message_bus.publish() 的旁路回调"""
    if _active is not None:
        _active.observe(msg)

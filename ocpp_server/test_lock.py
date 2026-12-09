# -*- coding: utf-8 -*-
"""按充电桩的测试占用锁

1.6 Testing（test_runner）和 v2 Test Mode（test_session）共用同一
WebSocket 连接。两套测试同时跑会让 CALL/CALLRESULT 串流，结果互相污染，
所以启动测试前按桩号抢占，同一台桩同一时刻只允许一套测试。
"""

from __future__ import annotations

_owner: dict[str, str] = {}


def owner(charge_box_id: str) -> str | None:
    return _owner.get(charge_box_id)


def acquire(charge_box_id: str, owner_name: str) -> str | None:
    """抢占成功返回 None；已被占用时返回当前占用者"""
    current = _owner.get(charge_box_id)
    if current and current != owner_name:
        return current
    _owner[charge_box_id] = owner_name
    return None


def release(charge_box_id: str, owner_name: str) -> None:
    if _owner.get(charge_box_id) == owner_name:
        _owner.pop(charge_box_id, None)

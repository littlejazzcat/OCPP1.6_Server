"""协议包接口：1.6 与 2.0.1 是同级实现，共享层不认识任何一个协议。

每个包只提供数据与少量协议特有的判定：
- 一致性矩阵（matrix.json，1.6 为人工维护、2.0.1 由官方 schema 生成）
- 自动推导：启动动作、查询动作、人工提示、收尾报文
- 本协议不合法的动作清单（防止 2.0.1 用例误用 1.6 报文）
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent


def load_matrix(folder: str) -> dict:
    path = HERE.parent.parent / "references" / "protocols" / folder / "matrix.json"
    try:
        return json.loads(path.read_text("utf-8"))
    except Exception:
        return {}


@dataclass(frozen=True)
class ProtocolPack:
    id: str
    label: str
    profile_base: str
    matrix: dict
    # 自动门禁：这些动作出现在报文里时，结果依赖枪状态
    start_actions: tuple[str, ...]
    connector_field: str
    # 查询类步骤的默认动作（_step_gaps 用）
    query_action: str
    # 人工提示：(动作, 状态字段取值) -> 提示文案
    manual_hints: dict
    manual_key_fields: tuple[str, ...]
    manual_timeout: float
    # 自动收尾
    start_in_blob: tuple[str, ...]
    start_waits: tuple[str, ...]
    local_stop: Callable[[list[dict]], bool]
    stop_cleanup: tuple[str, str] | None   # (动作名, 帧)
    # 本协议不存在的动作（用例误用时直接报错）
    forbidden_actions: tuple[str, ...]
    # 规范出处，写进规则的依据说明
    normative: str

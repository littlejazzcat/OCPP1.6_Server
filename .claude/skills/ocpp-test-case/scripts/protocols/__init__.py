"""协议包注册表。新增协议 = 新增一个同级模块。"""

from .ocpp16 import PACK as OCPP16
from .ocpp201 import PACK as OCPP201

PACKS = {p.id: p for p in (OCPP16, OCPP201)}


def load_pack(protocol: str):
    pid = str(protocol or "1.6").strip()
    if pid not in PACKS:
        raise KeyError(f"protocol 只能是 {' / '.join(PACKS)}（当前 {pid}）")
    return PACKS[pid]

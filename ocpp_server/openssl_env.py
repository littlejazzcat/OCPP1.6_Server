"""Windows OpenSSL provider 路径修正。

cryptography 的 Rust OpenSSL 绑定在格式化 OpenSSL 错误信息时按 UTF-8
解码；如果程序位于中文路径，OpenSSL 错误里的路径是本地编码，会触发
Rust panic，导致 TLS/WebSocket 服务无法启动。

把随包的 legacy provider 复制到纯 ASCII 目录，并在导入 cryptography
之前设置 OPENSSL_MODULES，可以绕开这个问题。
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
from pathlib import Path

logger = logging.getLogger("ocpp_server")


def _find_legacy_dll() -> Path | None:
    roots: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
    if getattr(sys, "frozen", False):
        roots.append(Path(sys.executable).resolve().parent)

    for root in roots:
        for candidate in (root / "ossl-modules", root / "_internal" / "ossl-modules"):
            dll = candidate / "legacy.dll"
            if dll.is_file():
                return dll
    return None


def _ascii_targets() -> list[Path]:
    return [
        Path(r"C:\ProgramData\OCPP\ossl-modules"),
        Path(r"C:\Windows\Temp\OCPP\ossl-modules"),
    ]


def prepare_openssl_modules() -> None:
    """在 cryptography 首次导入前准备 ASCII 的 OpenSSL modules 目录。"""
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return

    current = os.environ.get("OPENSSL_MODULES", "")
    if current and current.isascii() and (Path(current) / "legacy.dll").is_file():
        return

    source = _find_legacy_dll()
    if source is None:
        logger.warning("未找到 OpenSSL legacy provider，TLS 可能不可用")
        return

    for target_dir in _ascii_targets():
        if not str(target_dir).isascii():
            continue
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / "legacy.dll"
            if not target.is_file() or target.stat().st_size != source.stat().st_size:
                shutil.copy2(source, target)
            os.environ["OPENSSL_MODULES"] = str(target_dir)
            logger.info("OpenSSL modules 使用 ASCII 目录: %s", target_dir)
            return
        except Exception as e:
            logger.warning("准备 OpenSSL modules 失败（%s）: %s", target_dir, e)

    logger.warning("无法创建 ASCII OpenSSL modules 目录，TLS 可能不可用")

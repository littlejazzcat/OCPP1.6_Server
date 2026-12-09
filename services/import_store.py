"""测试用例导入文件的落盘存储（数据库只保存哈希与路径）"""

import hashlib
from pathlib import Path

from config import settings

MAX_IMPORT_BYTES = max(1, int(getattr(settings, "test_import_max_mb", 100))) * 1024 * 1024


def save_bytes(filename: str, data: bytes) -> tuple[str, str, int]:
    """写入 data/test_imports/<sha前两位>/<sha>.<ext>，返回 (sha256, path, size)"""
    if not data:
        raise ValueError("文件为空")
    if len(data) > MAX_IMPORT_BYTES:
        raise ValueError(f"文件超过 {MAX_IMPORT_BYTES // 1024 // 1024} MB 上限")
    sha = hashlib.sha256(data).hexdigest()
    ext = Path(filename or "").suffix.lower() or ".bin"
    folder = Path(settings.test_import_dir) / sha[:2]
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{sha}{ext}"
    if not path.exists():
        path.write_bytes(data)
    return sha, str(path), len(data)


def read_path(path: str) -> bytes | None:
    if not path:
        return None
    p = Path(path)
    return p.read_bytes() if p.exists() else None


def delete_path(path: str):
    if not path:
        return
    p = Path(path)
    try:
        p.unlink(missing_ok=True)
    except Exception:
        pass

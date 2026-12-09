"""数据库引擎与会话工厂"""

import shutil
from pathlib import Path

from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase

from config import settings

_LEGACY_DB = "ocpp_server.db"


def _prepare_data_dir(url: str):
    """默认库放在 data/ 下：建目录 + 把老布局的库搬进来。

    老版本的库在 exe 同级目录，重新打包会随 dist 一起被清掉；搬到 data/ 后
    build.bat 会整目录保留。只在用默认库路径时迁移，自定义 OCPP_DATABASE_URL 不动。
    """
    if not url.endswith(":///data/ocpp_server.db"):
        return
    Path("data").mkdir(exist_ok=True)
    legacy, target = Path(_LEGACY_DB), Path("data") / _LEGACY_DB
    if not legacy.exists() or target.exists():
        return
    for suffix in ("", "-wal", "-shm"):
        src = Path(f"{_LEGACY_DB}{suffix}")
        if src.exists():
            shutil.move(str(src), str(Path("data") / f"{_LEGACY_DB}{suffix}"))


_prepare_data_dir(settings.database_url)

engine = create_async_engine(settings.database_url, echo=False)
async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def _add_column(sync_conn, table: str, column: str, ddl: str):
    rows = sync_conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()
    cols = {r[1] for r in rows}
    if cols and column not in cols:
        sync_conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {ddl}")


def _migrate_columns(sync_conn):
    """轻量迁移：给老库补新列（create_all 不会改已存在的表）"""
    try:
        _add_column(sync_conn, "transactions", "violations", "violations TEXT")
        _add_column(sync_conn, "test_cases", "step_defs", "step_defs TEXT DEFAULT ''")
        # 测试执行状态权威
        _add_column(sync_conn, "test_runs", "lease_owner", "lease_owner TEXT DEFAULT ''")
        _add_column(sync_conn, "test_runs", "lease_expire_at", "lease_expire_at DATETIME")
        _add_column(sync_conn, "test_runs", "last_acked_step", "last_acked_step INTEGER DEFAULT 0")
        _add_column(sync_conn, "test_runs", "verdict_source", "verdict_source TEXT DEFAULT ''")
        _add_column(sync_conn, "test_runs", "plan_json", "plan_json TEXT DEFAULT ''")
        _add_column(sync_conn, "test_runs", "profile", "profile TEXT DEFAULT ''")
        # 导入文件改为落盘
        _add_column(sync_conn, "test_imports", "sha256", "sha256 TEXT DEFAULT ''")
        _add_column(sync_conn, "test_imports", "path", "path TEXT DEFAULT ''")
        # 去掉会漂移的冗余列（SQLite 3.35+）
        rows = sync_conn.exec_driver_sql("PRAGMA table_info(test_runs)").fetchall()
        if rows and "message_count" in {r[1] for r in rows}:
            try:
                sync_conn.exec_driver_sql("ALTER TABLE test_runs DROP COLUMN message_count")
            except Exception:
                pass
        # 复合索引
        sync_conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS idx_trm_run_seq ON test_run_messages(run_id, seq)")
        sync_conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS idx_tr_cp_time ON test_runs(charge_box_id, started_at)")
        sync_conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS idx_tr_status_time ON test_runs(status, started_at)")
    except Exception:
        pass


async def init_db():
    """创建所有表 + 轻量列迁移"""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_migrate_columns)


async def get_session() -> AsyncSession:
    """获取数据库会话（依赖注入用）"""
    async with async_session() as session:
        yield session

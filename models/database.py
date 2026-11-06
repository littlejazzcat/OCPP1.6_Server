"""数据库引擎与会话工厂"""

from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase

from config import settings

engine = create_async_engine(settings.database_url, echo=False)
async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def _migrate_columns(sync_conn):
    """轻量迁移：给老库补新列（create_all 不会改已存在的表）"""
    try:
        rows = sync_conn.exec_driver_sql("PRAGMA table_info(transactions)").fetchall()
        cols = {r[1] for r in rows}
        if cols and "violations" not in cols:
            sync_conn.exec_driver_sql("ALTER TABLE transactions ADD COLUMN violations TEXT")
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

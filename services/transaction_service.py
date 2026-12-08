"""事务管理服务"""

import asyncio
import json
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.schema import Transaction, MeterValue


# 全局事务 ID 计数器：首次使用时按库里的最大 id 播种。
# 以前是 random 起点，进程重启后可能撞上已有 transaction_id（唯一约束），
# StartTransaction 会变成 CALLERROR。播种 + 进程内自增不会重复。
_tx_counter: int | None = None
_tx_lock = asyncio.Lock()


async def start_transaction(
    db: AsyncSession,
    charge_point_id: int,
    connector_id: int,
    id_tag: str,
    meter_start: int,
    start_timestamp: datetime,
) -> int:
    """创建新事务，返回 transaction_id"""
    global _tx_counter
    async with _tx_lock:
        if _tx_counter is None:
            _tx_counter = int((await db.execute(
                select(func.max(Transaction.transaction_id)))).scalar() or 0)
        _tx_counter += 1
        tx_id = _tx_counter

    tx = Transaction(
        transaction_id=tx_id,
        charge_point_id=charge_point_id,
        connector_id=connector_id,
        id_tag=id_tag,
        start_timestamp=start_timestamp,
        meter_start=meter_start,
    )
    db.add(tx)
    await db.flush()
    return tx_id


async def stop_transaction(
    db: AsyncSession,
    transaction_id: int,
    meter_stop: int,
    end_timestamp: datetime,
    stop_reason: str = None,
    violations: list = None,
) -> str:
    """终止事务，返回 "stopped" / "already_stopped" / "unknown"

    乱序与重试的约定：
    - 同一个 transactionId 重复 StopTransaction：只认第一次，后到的不得改写结束读数与时间
    - 未知 transactionId（平台没收到过 Start，或库被换过）：不改任何记录，由调用方记录审计

    violations: 软校验违规字段列表（放行时记录，便于排查）
    """
    result = await db.execute(
        select(Transaction).where(Transaction.transaction_id == transaction_id)
    )
    tx = result.scalar_one_or_none()
    if tx is None:
        return "unknown"
    if tx.end_timestamp is not None:
        return "already_stopped"

    tx.meter_stop = meter_stop
    tx.end_timestamp = end_timestamp
    tx.stop_reason = stop_reason
    if violations:
        tx.violations = json.dumps(violations, ensure_ascii=False)
    await db.flush()
    return "stopped"


async def add_meter_value(
    db: AsyncSession,
    transaction_id: int,
    connector_id: int,
    timestamp: datetime,
    value: dict,
) -> bool:
    """存储电表采样数据；返回是否落库

    带 transactionId 但库里没有这笔交易（平台没收到 Start / 乱序）时不挂空引用，
    返回 False 由调用方记一条审计，避免把采样挂到不存在的交易上。
    transaction_id 为空或 0 表示与交易无关的采样（如枪口空闲时的读数），照常存。
    """
    if transaction_id:
        tx = await get_by_transaction_id(db, transaction_id)
        if tx is None:
            return False
    mv = MeterValue(
        transaction_id=transaction_id,
        connector_id=connector_id,
        timestamp=timestamp,
        value=value,
    )
    db.add(mv)
    await db.flush()
    return True


async def list_transactions(
    db: AsyncSession,
    limit: int = 50,
    offset: int = 0,
    charge_point_id: int = None,
) -> list[Transaction]:
    """查询交易列表（支持分页）"""
    stmt = select(Transaction).order_by(Transaction.start_timestamp.desc())
    if charge_point_id:
        stmt = stmt.where(Transaction.charge_point_id == charge_point_id)
    stmt = stmt.offset(offset).limit(limit)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def count_transactions(db: AsyncSession, charge_point_id: int = None) -> int:
    """统计交易总数"""
    from sqlalchemy import func as sql_func
    stmt = select(sql_func.count()).select_from(Transaction)
    if charge_point_id:
        stmt = stmt.where(Transaction.charge_point_id == charge_point_id)
    result = await db.execute(stmt)
    return result.scalar_one()


async def get_by_transaction_id(db: AsyncSession, transaction_id: int) -> Transaction | None:
    result = await db.execute(
        select(Transaction).where(Transaction.transaction_id == transaction_id)
    )
    return result.scalar_one_or_none()


async def get_meter_values(db: AsyncSession, transaction_id: int) -> list[MeterValue]:
    result = await db.execute(
        select(MeterValue)
        .where(MeterValue.transaction_id == transaction_id)
        .order_by(MeterValue.timestamp.asc())
    )
    return list(result.scalars().all())

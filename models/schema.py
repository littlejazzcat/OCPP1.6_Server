"""数据表定义"""

from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Integer, String, Boolean, Float, DateTime, ForeignKey, Index, JSON, Text, LargeBinary, func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


class ChargePoint(Base):
    __tablename__ = "charge_points"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    charge_box_id: Mapped[str] = mapped_column(String(128), unique=True, index=True, comment="充电桩唯一标识")
    vendor: Mapped[Optional[str]] = mapped_column(String(128), comment="厂商")
    model: Mapped[Optional[str]] = mapped_column(String(128), comment="型号")
    serial_number: Mapped[Optional[str]] = mapped_column(String(64), comment="序列号")
    firmware_version: Mapped[Optional[str]] = mapped_column(String(64), comment="固件版本")
    iccid: Mapped[Optional[str]] = mapped_column(String(32), comment="SIM 卡 ICCID")
    imsi: Mapped[Optional[str]] = mapped_column(String(32), comment="SIM 卡 IMSI")
    meter_type: Mapped[Optional[str]] = mapped_column(String(64), comment="电表类型")
    online: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否在线")
    last_heartbeat: Mapped[Optional[datetime]] = mapped_column(DateTime, comment="最后心跳时间")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    connectors: Mapped[list["Connector"]] = relationship(back_populates="charge_point", cascade="all, delete-orphan")


class Connector(Base):
    __tablename__ = "connectors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    charge_point_id: Mapped[int] = mapped_column(Integer, ForeignKey("charge_points.id"))
    connector_id: Mapped[int] = mapped_column(Integer, comment="连接器编号（0=整桩, 1/2/3...=枪号）")
    status: Mapped[str] = mapped_column(String(32), default="Unavailable", comment="状态：Available/Preparing/Charging/...")
    error_code: Mapped[str] = mapped_column(String(32), default="NoError")
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    charge_point: Mapped["ChargePoint"] = relationship(back_populates="connectors")


class OcppTag(Base):
    __tablename__ = "ocpp_tags"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    id_tag: Mapped[str] = mapped_column(String(64), unique=True, index=True, comment="RFID 标签/用户 ID")
    parent_id_tag: Mapped[Optional[str]] = mapped_column(String(64), comment="父标签（集团卡场景）")
    expiry_date: Mapped[Optional[datetime]] = mapped_column(DateTime, comment="过期时间")
    blocked: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否禁用")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class Transaction(Base):
    __tablename__ = "transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    transaction_id: Mapped[int] = mapped_column(Integer, unique=True, index=True, comment="OCPP 事务 ID")
    charge_point_id: Mapped[int] = mapped_column(Integer, ForeignKey("charge_points.id"))
    connector_id: Mapped[int] = mapped_column(Integer, comment="连接器编号")
    id_tag: Mapped[str] = mapped_column(String(64), comment="启动事务的标签")
    start_timestamp: Mapped[datetime] = mapped_column(DateTime, comment="启动时间")
    end_timestamp: Mapped[Optional[datetime]] = mapped_column(DateTime, comment="结束时间")
    meter_start: Mapped[int] = mapped_column(Integer, default=0, comment="起始电表读数(Wh)")
    meter_stop: Mapped[Optional[int]] = mapped_column(Integer, comment="结束电表读数(Wh)")
    stop_reason: Mapped[Optional[str]] = mapped_column(String(64), comment="停止原因")
    violations: Mapped[Optional[str]] = mapped_column(Text, comment="软校验违规字段（放行时记录）")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    meter_values: Mapped[list["MeterValue"]] = relationship(back_populates="transaction", cascade="all, delete-orphan")


class TestCase(Base):
    __tablename__ = "test_cases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[str] = mapped_column(String(32), unique=True, index=True, comment="用例编号，如 SCP-01")
    module: Mapped[str] = mapped_column(String(64), default="", comment="模块")
    priority: Mapped[str] = mapped_column(String(8), default="", comment="P0/P1/P2")
    core: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否核心用例")
    name: Mapped[str] = mapped_column(String(255), default="", comment="用例名称")
    precondition: Mapped[str] = mapped_column(Text, default="", comment="前置条件")
    steps: Mapped[str] = mapped_column(Text, default="", comment="操作步骤")
    step_defs: Mapped[str] = mapped_column(Text, default="", comment="结构化步骤定义（JSON：stage/kind/advance_on/await/超时）")
    prepare_message: Mapped[str] = mapped_column(Text, default="", comment="准备报文（测试前下发的报文）")
    message: Mapped[str] = mapped_column(Text, default="", comment="下发报文，多帧按行分隔")
    expect: Mapped[str] = mapped_column(Text, default="", comment="预期应答（关键返回值）")
    wait_seconds: Mapped[int] = mapped_column(Integer, default=0, comment="建议等待时长（秒）")
    expected: Mapped[str] = mapped_column(Text, default="", comment="预期结果")
    criteria: Mapped[str] = mapped_column(Text, default="", comment="判定依据/观察点")
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class TestImport(Base):
    __tablename__ = "test_imports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    filename: Mapped[str] = mapped_column(String(255), comment="上传时的文件名")
    size: Mapped[int] = mapped_column(Integer, default=0)
    case_count: Mapped[int] = mapped_column(Integer, default=0)
    template_count: Mapped[int] = mapped_column(Integer, default=0)
    imported_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    # 新导入：文件落盘，只保存哈希与路径；data 仅为旧库兼容保留
    sha256: Mapped[str] = mapped_column(String(64), default="")
    path: Mapped[str] = mapped_column(String(512), default="")
    data: Mapped[Optional[bytes]] = mapped_column(LargeBinary, comment="旧版原始文件（迁移后清空）")


class TestTemplate(Base):
    __tablename__ = "test_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True, comment="模板用途")
    message: Mapped[str] = mapped_column(Text, default="", comment="示例报文")


class TestRun(Base):
    __tablename__ = "test_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(14), index=True, comment="开始测试时间 YYYYMMDDHHmmss")
    case_id: Mapped[str] = mapped_column(String(32), index=True)
    case_name: Mapped[str] = mapped_column(String(255), default="")
    charge_box_id: Mapped[str] = mapped_column(String(128), default="")
    status: Mapped[str] = mapped_column(
        String(16), default="running",
        comment="running/passed/failed/unfinished/interrupted")
    started_at: Mapped[datetime] = mapped_column(DateTime)
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    note: Mapped[Optional[str]] = mapped_column(Text, comment="判定备注")
    # 执行状态权威：租约 + 已完成步 + 判定来源 + 运行时 plan 快照
    lease_owner: Mapped[str] = mapped_column(String(64), default="")
    lease_expire_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    last_acked_step: Mapped[int] = mapped_column(Integer, default=0)
    verdict_source: Mapped[str] = mapped_column(String(16), default="")
    plan_json: Mapped[str] = mapped_column(Text, default="")
    # 本次执行用的设备档案标签（OCPP-1.6J / OCPP-1.6J-VENDOR-X），随 plan 编译时带入
    profile: Mapped[str] = mapped_column(String(64), default="")


class TestRunEvent(Base):
    __tablename__ = "test_run_events"
    __table_args__ = (Index("idx_tre_run_seq", "run_id", "seq"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(Integer, ForeignKey("test_runs.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer, comment="记录内事件序号，从 1 开始")
    step_no: Mapped[int] = mapped_column(Integer, default=0)
    event_type: Mapped[str] = mapped_column(String(32), default="")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    ts_iso: Mapped[str] = mapped_column(String(40), default="")


class TestRunMessage(Base):
    __tablename__ = "test_run_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(Integer, ForeignKey("test_runs.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer, comment="记录内序号，从 1 开始")
    ts_iso: Mapped[str] = mapped_column(String(40), comment="UTC 时间戳")
    direction: Mapped[str] = mapped_column(String(8), comment="IN/OUT")
    msg_type: Mapped[int] = mapped_column(Integer, default=0)
    action: Mapped[str] = mapped_column(String(128), default="")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    raw: Mapped[str] = mapped_column(Text, default="")


class MeterValue(Base):
    __tablename__ = "meter_values"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    transaction_id: Mapped[int] = mapped_column(Integer, ForeignKey("transactions.transaction_id"))
    connector_id: Mapped[int] = mapped_column(Integer, comment="连接器编号")
    timestamp: Mapped[datetime] = mapped_column(DateTime, comment="采样时间")
    value: Mapped[dict] = mapped_column(JSON, comment="sampledValue JSON 原文")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    transaction: Mapped["Transaction"] = relationship(back_populates="meter_values")

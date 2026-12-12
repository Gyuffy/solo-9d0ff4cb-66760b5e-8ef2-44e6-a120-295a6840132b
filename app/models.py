"""ORM 模型：一份进炉计划（炉位 + 面团盘）、炉次、炉次-盘关联。"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Column, ForeignKey, Integer, String, Table, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# 炉次 <-> 面团盘 多对多关联（一炉包含多盘，一盘只属于一个已确认炉次；
# 关联表同时作为“该盘已进炉”的持久证据）。
batch_trays = Table(
    "batch_trays",
    Base.metadata,
    Column("batch_id", Integer, ForeignKey("batches.id", ondelete="CASCADE"), primary_key=True),
    Column("tray_id", Integer, ForeignKey("trays.id", ondelete="CASCADE"), primary_key=True),
)


class Plan(Base):
    """一次核对任务：一个单炉、固定炉位数与至多 10 盘面团。"""

    __tablename__ = "plans"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    capacity: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(default=_utcnow_naive, nullable=False)

    trays: Mapped[list["Tray"]] = relationship(
        back_populates="plan",
        cascade="all, delete-orphan",
        order_by="Tray.tray_no",
    )
    batches: Mapped[list["Batch"]] = relationship(
        back_populates="plan",
        cascade="all, delete-orphan",
        order_by="Batch.seq",
    )


class Tray(Base):
    """一盘面团的窗口与烤制参数；``status`` 为 pending/loaded。"""

    __tablename__ = "trays"
    __table_args__ = (UniqueConstraint("plan_id", "tray_no", name="uq_tray_plan_no"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    plan_id: Mapped[int] = mapped_column(
        ForeignKey("plans.id", ondelete="CASCADE"), nullable=False, index=True
    )
    tray_no: Mapped[int] = mapped_column(Integer, nullable=False)  # 盘号，计划内唯一
    earliest_minute: Mapped[int] = mapped_column(Integer, nullable=False)
    latest_minute: Mapped[int] = mapped_column(Integer, nullable=False)
    duration_minute: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)

    plan: Mapped[Plan] = relationship(back_populates="trays")


class Batch(Base):
    """一次已确认的进炉（一炉），记录盘号与占用截止分钟。"""

    __tablename__ = "batches"
    __table_args__ = (UniqueConstraint("plan_id", "seq", name="uq_batch_plan_seq"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    plan_id: Mapped[int] = mapped_column(
        ForeignKey("plans.id", ondelete="CASCADE"), nullable=False, index=True
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)  # 计划内炉次序号 1..
    entry_minute: Mapped[int] = mapped_column(Integer, nullable=False)  # 实际进炉分钟
    duration_minute: Mapped[int] = mapped_column(Integer, nullable=False)
    occupied_until: Mapped[int] = mapped_column(Integer, nullable=False)  # = entry + duration
    created_at: Mapped[datetime] = mapped_column(default=_utcnow_naive, nullable=False)

    plan: Mapped[Plan] = relationship(back_populates="batches")
    trays: Mapped[list[Tray]] = relationship(secondary=batch_trays)

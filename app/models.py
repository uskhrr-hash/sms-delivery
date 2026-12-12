from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class MessageStatus(str, enum.Enum):
    QUEUED = 'queued'
    SENDING = 'sending'
    SENT = 'sent'
    FAILED = 'failed'


class DeliveryStatus(str, enum.Enum):
    PENDING = 'pending'
    SENT_TO_CARRIER = 'sent_to_carrier'
    DELIVERED = 'delivered'
    FAILED = 'failed'


class Device(Base):
    __tablename__ = 'devices'

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    gateway_device_id: Mapped[str] = mapped_column(String(128), index=True)
    gateway_username: Mapped[str] = mapped_column(String(64), default='')
    gateway_password: Mapped[str] = mapped_column(String(128), default='')
    phone_label: Mapped[str] = mapped_column(String(32), default='')
    # 1 или 2 — явная SIM в SMSGate; None — как настроено в приложении на телефоне.
    sim_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # ID центра/магазина на стороне клиента (Booking service_center.id). Пусто — общий пул.
    bind_center_id: Mapped[str] = mapped_column(String(32), default='', index=True)
    bind_center_label: Mapped[str] = mapped_column(String(200), default='')
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OutboundMessage(Base):
    __tablename__ = 'outbound_messages'
    __table_args__ = (UniqueConstraint('idempotency_key', name='uq_idempotency_key'),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    phone: Mapped[str] = mapped_column(String(20), index=True)
    text: Mapped[str] = mapped_column(Text)
    status: Mapped[MessageStatus] = mapped_column(
        Enum(MessageStatus, native_enum=False), default=MessageStatus.QUEUED, index=True
    )
    source: Mapped[str] = mapped_column(String(50), default='')
    ref_id: Mapped[str] = mapped_column(String(100), default='')
    center_id: Mapped[str] = mapped_column(String(32), default='', index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    device_id: Mapped[int | None] = mapped_column(Integer)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    gateway_message_id: Mapped[str | None] = mapped_column(String(128))
    delivery_status: Mapped[DeliveryStatus] = mapped_column(
        Enum(DeliveryStatus, native_enum=False), default=DeliveryStatus.PENDING, index=True
    )
    delivery_error: Mapped[str | None] = mapped_column(Text)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    callback_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class IncomingMessage(Base):
    __tablename__ = 'incoming_messages'

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    gateway_event_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    device_gateway_id: Mapped[str] = mapped_column(String(128), default='', index=True)
    sender: Mapped[str] = mapped_column(String(32), index=True)
    recipient: Mapped[str] = mapped_column(String(32), default='')
    text: Mapped[str] = mapped_column(Text)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    processed: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    raw_payload: Mapped[str] = mapped_column(Text, default='')
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class BookingCenter(Base):
    """Кэш service_center из booking; gate_enabled — разрешение маршрута для клиента."""

    __tablename__ = 'booking_centers'

    center_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), default='')
    address: Mapped[str] = mapped_column(String(300), default='')
    gate_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ApiClient(Base):
    """Сайт / магазин с API-ключом для отправки СМС."""

    __tablename__ = 'api_clients'

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(50), unique=True)
    api_key: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    callback_url: Mapped[str] = mapped_column(String(500), default='')
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

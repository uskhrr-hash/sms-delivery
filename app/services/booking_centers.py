"""Синхронизация каталога service_center из booking (только чтение)."""
from __future__ import annotations

import logging
from datetime import UTC, datetime

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import BookingCenter, Device

logger = logging.getLogger(__name__)


def fetch_centers_from_booking() -> list[dict]:
    settings = get_settings()
    url = (settings.booking_centers_url or '').strip()
    if not url:
        return []
    try:
        with httpx.Client(timeout=20.0) as client:
            resp = client.get(url)
        if resp.status_code >= 400:
            logger.warning('booking centers fetch HTTP %s: %s', resp.status_code, resp.text[:200])
            return []
        data = resp.json()
    except Exception as exc:
        logger.warning('booking centers fetch error: %s', exc)
        return []
    if not isinstance(data, list):
        return []
    return data


def _upsert_center_row(
    db: Session,
    center_id: str,
    *,
    name: str = '',
    address: str = '',
    gate_enabled_if_new: bool | None = None,
) -> BookingCenter:
    row = db.get(BookingCenter, center_id)
    now = datetime.now(UTC)
    if row is None:
        row = BookingCenter(
            center_id=center_id,
            name=name,
            address=address,
            gate_enabled=gate_enabled_if_new if gate_enabled_if_new is not None else False,
            synced_at=now,
        )
        db.add(row)
        return row
    if name:
        row.name = name
    if address:
        row.address = address
    row.synced_at = now
    return row


def bootstrap_centers_from_devices(db: Session) -> int:
    """Сохранить привязки: для каждого bind_center_id устройства — строка центра, gate вкл."""
    created = 0
    devices = db.scalars(select(Device).where(Device.bind_center_id != '')).all()
    seen: set[str] = set()
    for device in devices:
        cid = (device.bind_center_id or '').strip()
        if not cid or cid in seen:
            continue
        seen.add(cid)
        row = db.get(BookingCenter, cid)
        if row is None:
            _upsert_center_row(
                db,
                cid,
                name=(device.bind_center_label or '').strip(),
                gate_enabled_if_new=True,
            )
            created += 1
        elif not row.name and device.bind_center_label:
            row.name = device.bind_center_label.strip()
    if created:
        db.commit()
    return created


def sync_booking_centers(db: Session) -> tuple[int, int]:
    """
    Обновить имя/адрес из booking. gate_enabled существующих строк не сбрасываем.
    Новые центры без устройства — gate_enabled=false.
    """
    bootstrap_centers_from_devices(db)
    remote = fetch_centers_from_booking()
    if not remote:
        return 0, 0
    updated = 0
    new_rows = 0
    for item in remote:
        if not isinstance(item, dict):
            continue
        cid = str(item.get('id', '')).strip()
        if not cid:
            continue
        name = str(item.get('name') or '').strip()
        address = str(item.get('display_address') or item.get('address') or '').strip()
        before = db.get(BookingCenter, cid)
        _upsert_center_row(
            db,
            cid,
            name=name,
            address=address,
            gate_enabled_if_new=False,
        )
        if before is None:
            dev = db.scalar(
                select(Device.id)
                .where(Device.bind_center_id == cid, Device.enabled.is_(True))
                .limit(1)
            )
            if dev is not None:
                row = db.get(BookingCenter, cid)
                if row is not None:
                    row.gate_enabled = True
            new_rows += 1
        else:
            updated += 1
    db.commit()
    return updated, new_rows


def list_booking_centers(db: Session) -> list[BookingCenter]:
    return list(db.scalars(select(BookingCenter).order_by(BookingCenter.center_id)).all())
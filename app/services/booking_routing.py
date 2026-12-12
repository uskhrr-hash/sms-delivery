"""Снимок gate-маршрутизации для booking: push и GET API."""
from __future__ import annotations

import logging
import time
from datetime import UTC, datetime

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import BookingCenter, Device
from app.services.send_routing import normalize_center_id

logger = logging.getLogger(__name__)


def center_has_active_device(db: Session, center_id: str) -> bool:
    cid = normalize_center_id(center_id)
    if not cid:
        return False
    found = db.scalar(
        select(Device.id)
        .where(Device.enabled.is_(True), Device.bind_center_id == cid)
        .limit(1)
    )
    return found is not None


def gate_eligible_for_center(db: Session, center_id: str) -> bool:
    cid = normalize_center_id(center_id)
    if not cid:
        return False
    row = db.get(BookingCenter, cid)
    if row is None:
        return center_has_active_device(db, cid)
    if not row.gate_enabled:
        return False
    return center_has_active_device(db, cid)


def build_routing_snapshot(db: Session) -> dict:
    rows: list[dict] = []
    centers = db.scalars(select(BookingCenter).order_by(BookingCenter.center_id)).all()
    seen: set[str] = set()
    for center in centers:
        cid = center.center_id
        seen.add(cid)
        rows.append(
            {
                'center_id': int(cid) if cid.isdigit() else cid,
                'gate_enabled': bool(center.gate_enabled),
                'has_device': center_has_active_device(db, cid),
                'gate_eligible': gate_eligible_for_center(db, cid),
            }
        )
    for device in db.scalars(select(Device).where(Device.bind_center_id != '')).all():
        cid = normalize_center_id(device.bind_center_id) or ''
        if not cid or cid in seen:
            continue
        seen.add(cid)
        rows.append(
            {
                'center_id': int(cid) if cid.isdigit() else cid,
                'gate_enabled': True,
                'has_device': center_has_active_device(db, cid),
                'gate_eligible': gate_eligible_for_center(db, cid),
            }
        )
    rows.sort(key=lambda r: str(r['center_id']))
    return {
        'event': 'routing.snapshot',
        'version': str(int(time.time())),
        'sent_at': datetime.now(UTC).isoformat(),
        'centers': rows,
    }


def resolve_booking_routing_callback_url() -> str | None:
    settings = get_settings()
    url = (settings.booking_routing_callback_url or '').strip()
    return url or None


def push_routing_snapshot_to_booking(db: Session) -> bool:
    url = resolve_booking_routing_callback_url()
    if not url:
        logger.debug('booking routing push skipped: no booking_routing_callback_url')
        return False
    body = build_routing_snapshot(db)
    settings = get_settings()
    headers = {'Content-Type': 'application/json'}
    secret = (settings.callback_secret or '').strip()
    if secret:
        headers['X-SMS-Delivery-Secret'] = secret
    try:
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(url, json=body, headers=headers)
        if resp.status_code >= 400:
            logger.warning(
                'booking routing push failed HTTP %s: %s',
                resp.status_code,
                resp.text[:300],
            )
            return False
        logger.info(
            'booking routing push ok centers=%s url=%s',
            len(body.get('centers') or []),
            url,
        )
        return True
    except Exception as exc:
        logger.warning('booking routing push error url=%s: %s', url, exc)
        return False


def after_routing_changed(db: Session) -> None:
    """Вызывать после commit изменений устройств / центров."""
    push_routing_snapshot_to_booking(db)
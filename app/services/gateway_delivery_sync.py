from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select

from app.database import SessionLocal
from app.gateway.client import SmsGateClient, SmsGateError
from app.models import DeliveryStatus, Device, MessageStatus, OutboundMessage
from app.services.delivery_callbacks import mark_delivery_delivered, mark_delivery_failed

logger = logging.getLogger(__name__)


def _batch(db, cursor, limit):
    m = OutboundMessage
    now = datetime.now(UTC)
    # Rotate through UUIDs so unconfirmed messages cannot starve the next batch.
    return db.execute(
        select(m.id, Device.gateway_username, Device.gateway_password)
        .join(Device, m.device_id == Device.id)
        .where(
            m.id > cursor,
            m.status == MessageStatus.SENT,
            m.delivery_status.in_([DeliveryStatus.PENDING, DeliveryStatus.SENT_TO_CARRIER]),
            m.delivered_at.is_(None),
            m.sent_at.between(now - timedelta(hours=72), now - timedelta(minutes=2)),
            Device.gateway_username != '',
            Device.gateway_password != '',
        ).order_by(m.id).limit(limit)
    ).all()


async def sync_pending_from_gateway(stop, cursor='', limit=100):
    with SessionLocal() as db:
        rows = _batch(db, cursor, limit)
    for mid, username, password in rows:
        if stop.is_set():
            return cursor
        cursor = mid
        try:
            client = SmsGateClient(username=username, password=password)
            data = await asyncio.wait_for(client.get_message(mid), timeout=5)
        except (SmsGateError, httpx.HTTPError, TimeoutError, ValueError):
            logger.warning('Gateway status unavailable for %s', mid)
            continue
        state = data.get('state') if isinstance(data, dict) else None
        if state not in ('Delivered', 'Failed'):
            continue
        with SessionLocal() as db:
            msg = db.get(OutboundMessage, mid)
            if msg is None:
                continue
            if state == 'Delivered':
                mark_delivery_delivered(db, msg)
            else:
                mark_delivery_failed(db, msg, error='Gateway: Failed')
    return cursor if len(rows) == limit else ''


async def delivery_sync_loop(stop):
    cursor = ''
    while not stop.is_set():
        try:
            # Synchronous DB and callback work must not block the HTTP server.
            cursor = await asyncio.to_thread(asyncio.run, sync_pending_from_gateway(stop, cursor))
        except Exception:
            logger.exception('Gateway delivery sync failed')
        try:
            await asyncio.wait_for(stop.wait(), timeout=300)
        except TimeoutError:
            pass

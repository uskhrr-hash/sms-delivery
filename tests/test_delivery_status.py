import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import DeliveryStatus as D, Device, MessageStatus as M, OutboundMessage
from app.services import gateway_delivery_sync as sync
from app.services.delivery_events import handle_gateway_delivery_event


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine('sqlite://')
        Base.metadata.create_all(engine)
        self.sessions = sessionmaker(engine)
        self.db = self.sessions()
        self.addCleanup(self.db.close)
        self.db.add(Device(id=1, name='test', gateway_device_id='test',
                           gateway_username='test', gateway_password='test'))
        self.msg = OutboundMessage(id='test', phone='0', text='test', device_id=1,
                                   status=M.SENT, sent_at=datetime.now(UTC)-timedelta(minutes=10))
        self.db.add(self.msg)
        self.db.commit()

    def event(self, kind):
        return handle_gateway_delivery_event(self.db, {
            'event': 'sms:' + kind, 'payload': {'messageId': 'test'}
        })['delivery_status']

    @patch('app.services.delivery_callbacks.notify_client_if_needed')
    def test_late_events(self, notify):
        self.event('delivered')
        ts = self.msg.delivered_at
        for kind in ['sent', 'failed', 'delivered']:
            self.assertEqual(self.event(kind), 'delivered')
        self.assertEqual(self.msg.delivered_at, ts)
        notify.assert_called_once()

    def test_failure_then_proof(self):
        self.event('failed')
        self.assertEqual(self.event('sent'), 'failed')
        self.assertEqual(self.event('delivered'), 'delivered')
        self.assertEqual(self.msg.status, M.SENT)

    @patch.object(sync.SmsGateClient, 'get_message', return_value={'state': 'Delivered'})
    def test_poll(self, get):
        self.event('sent')
        with patch.object(sync, 'SessionLocal', self.sessions):
            for _ in range(2):
                asyncio.run(sync.sync_pending_from_gateway(asyncio.Event()))
        self.db.refresh(self.msg)
        self.assertEqual(self.msg.delivery_status, D.DELIVERED)
        get.assert_awaited_once_with('test')

    @patch.object(sync.SmsGateClient, 'get_message', return_value={'state': 'Failed'})
    def test_stale_poll(self, get):
        async def late(mid):
            self.event('delivered')
            return {'state': 'Failed'}
        get.side_effect = late
        with patch.object(sync, 'SessionLocal', self.sessions):
            asyncio.run(sync.sync_pending_from_gateway(asyncio.Event()))
        self.db.refresh(self.msg)
        self.assertEqual(self.msg.delivery_status, D.DELIVERED)

    def test_history_excluded(self):
        self.msg.sent_at = datetime.now(UTC)-timedelta(days=5)
        self.db.commit()
        self.assertFalse(sync._batch(self.db, '', 100))

import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.database import Base
from app.models import BookingCenter, Device
from app.services.booking_centers import center_select_label, resolve_device_center_bind
from app.services.booking_routing import build_routing_snapshot, gate_eligible_for_center


class BookingRoutingTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite:///:memory:')
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

    def test_existing_device_preserved_eligible(self):
        with self.Session() as db:
            db.add(
                Device(
                    name='sim-shosse',
                    gateway_device_id='gw1',
                    gateway_username='u',
                    gateway_password='p',
                    enabled=True,
                    bind_center_id='3',
                    bind_center_label='Шоссе',
                )
            )
            db.add(BookingCenter(center_id='3', name='Шоссе', gate_enabled=True))
            db.commit()
            snap = build_routing_snapshot(db)
            self.assertTrue(gate_eligible_for_center(db, '3'))
            elig = [c for c in snap['centers'] if c['center_id'] == 3][0]
            self.assertTrue(elig['gate_eligible'])

    def test_resolve_device_center_bind_from_catalog(self):
        with self.Session() as db:
            db.add(
                BookingCenter(
                    center_id='5',
                    name='Пугачёва',
                    address='ул. Пугачёва, 135',
                )
            )
            db.commit()
            cid, lbl = resolve_device_center_bind(db, '5')
            self.assertEqual(cid, '5')
            self.assertEqual(lbl, 'Пугачёва, ул. Пугачёва, 135')
            self.assertEqual(center_select_label(db.get(BookingCenter, '5')), '#5 — Пугачёва, ул. Пугачёва, 135')


if __name__ == '__main__':
    unittest.main()
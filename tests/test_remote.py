import os
import sys
import time
import unittest

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import create_app, db, socketio
from app.core.config import Config
from app.websockets import events


class RemoteControlSignalingTestCase(unittest.TestCase):
    def setUp(self):
        self.orig_db_uri = Config.SQLALCHEMY_DATABASE_URI
        self.orig_redis_url = Config.REDIS_URL
        Config.SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
        Config.REDIS_URL = None

        self.app = create_app()
        self.app.config['TESTING'] = True
        self.app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'

        with self.app.app_context():
            db.create_all()

        events.remote_rooms.clear()
        events.remote_sids.clear()

    def tearDown(self):
        events.remote_rooms.clear()
        events.remote_sids.clear()
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
        Config.SQLALCHEMY_DATABASE_URI = self.orig_db_uri
        Config.REDIS_URL = self.orig_redis_url

    def test_remote_pairing_approval_signal_and_revoke(self):
        host = socketio.test_client(self.app)
        mobile = socketio.test_client(self.app)
        intruder = socketio.test_client(self.app)

        host.emit('remote_join', {
            'token': '774411',
            'role': 'host',
            'device_name': 'Himanshu Laptop',
            'bridge_ready': True,
            'pair_ttl_seconds': 120,
        })
        host_events = host.get_received()
        state_evt = next((e for e in host_events if e['name'] == 'remote_room_state'), None)
        self.assertIsNotNone(state_evt)
        self.assertTrue(state_evt['args'][0]['bridge_ready'])
        host_sid = state_evt['args'][0]['self_sid']

        # Mobile scans QR and joins room
        mobile.emit('remote_join', {
            'token': '774411',
            'role': 'controller',
            'device_name': 'Pixel Phone',
        })
        mobile_events = mobile.get_received()
        wait_evt = next((e for e in mobile_events if e['name'] == 'remote_waiting_approval'), None)
        self.assertIsNotNone(wait_evt)
        mobile_sid = wait_evt['args'][0]['self_sid']

        host_req_evt = next((e for e in host.get_received() if e['name'] == 'remote_controller_request'), None)
        self.assertIsNotNone(host_req_evt)
        self.assertEqual(host_req_evt['args'][0]['controller_sid'], mobile_sid)

        # Signal BEFORE host approval must be dropped
        mobile.emit('remote_signal', {
            'token': '774411',
            'target_sid': host_sid,
            'signal': {'type': 'offer', 'sdp': 'fake'},
        })
        self.assertFalse(any(e['name'] == 'remote_signal' for e in host.get_received()))

        # Second device blocked while pending/active
        intruder.emit('remote_join', {'token': '774411', 'role': 'controller', 'device_name': 'Tablet'})
        intruder_err = next((e for e in intruder.get_received() if e['name'] == 'remote_error'), None)
        self.assertIsNotNone(intruder_err)
        self.assertTrue(intruder_err['args'][0]['room_busy'])

        # Host approves mobile with full control
        ack = host.emit('remote_control_decision', {
            'token': '774411',
            'target_sid': mobile_sid,
            'decision': 'control',
        }, callback=True)
        self.assertTrue(ack['ok'])
        self.assertEqual(ack['permission'], 'control')

        approved_evt = next((e for e in mobile.get_received() if e['name'] == 'remote_approved'), None)
        self.assertIsNotNone(approved_evt)
        self.assertEqual(approved_evt['args'][0]['permission'], 'control')

        ready_evt = next((e for e in host.get_received() if e['name'] == 'remote_controller_ready'), None)
        self.assertIsNotNone(ready_evt)
        self.assertEqual(ready_evt['args'][0]['controller_sid'], mobile_sid)

        # Approved WebRTC signal forwards cleanly
        host.emit('remote_signal', {
            'token': '774411',
            'target_sid': mobile_sid,
            'signal': {'type': 'offer', 'sdp': 'v=0...'},
        })
        sig_evt = next((e for e in mobile.get_received() if e['name'] == 'remote_signal'), None)
        self.assertIsNotNone(sig_evt)
        self.assertEqual(sig_evt['args'][0]['signal']['type'], 'offer')

        # Host revokes access
        host.emit('remote_revoke', {'token': '774411'})
        revoked_evt = next((e for e in mobile.get_received() if e['name'] == 'remote_revoked'), None)
        self.assertIsNotNone(revoked_evt)

        host.disconnect()
        mobile.disconnect()
        intruder.disconnect()

    def test_remote_expired_pair_ttl_and_deny(self):
        host = socketio.test_client(self.app)
        mobile = socketio.test_client(self.app)

        host.emit('remote_join', {'token': '998822', 'role': 'host', 'pair_ttl_seconds': 30})
        # Force expiration
        events.remote_rooms['998822']['pair_expires_at'] = time.monotonic() - 5

        mobile.emit('remote_join', {'token': '998822', 'role': 'controller'})
        err_evt = next((e for e in mobile.get_received() if e['name'] == 'remote_error'), None)
        self.assertIsNotNone(err_evt)
        self.assertTrue(err_evt['args'][0]['pair_expired'])

        # Host refreshes QR TTL, then denies controller
        ack = host.emit('remote_refresh_pair', {'token': '998822', 'pair_ttl_seconds': 90}, callback=True)
        self.assertTrue(ack['ok'])

        mobile.emit('remote_join', {'token': '998822', 'role': 'controller'})
        wait_evt = next((e for e in mobile.get_received() if e['name'] == 'remote_waiting_approval'), None)
        self.assertIsNotNone(wait_evt)
        mobile_sid = wait_evt['args'][0]['self_sid']

        host.emit('remote_control_decision', {
            'token': '998822',
            'target_sid': mobile_sid,
            'decision': 'deny',
        })
        denied_evt = next((e for e in mobile.get_received() if e['name'] == 'remote_denied'), None)
        self.assertIsNotNone(denied_evt)

        # Host disconnect cleans up room completely
        host.disconnect()
        self.assertNotIn('998822', events.remote_rooms)
        mobile.disconnect()


if __name__ == '__main__':
    unittest.main()

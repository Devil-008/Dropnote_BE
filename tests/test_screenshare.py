import os
import sys
import unittest

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import create_app, socketio
from app.core.config import Config


class ScreenShareSignalingTestCase(unittest.TestCase):
    def setUp(self):
        self.orig_db_uri = Config.SQLALCHEMY_DATABASE_URI
        self.orig_redis_url = Config.REDIS_URL
        Config.SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
        Config.REDIS_URL = None
        self.app = create_app()
        self.app.config['TESTING'] = True
        self.presenter = socketio.test_client(self.app)
        self.viewer = socketio.test_client(self.app)

    def tearDown(self):
        if self.viewer.is_connected():
            self.viewer.disconnect()
        if self.presenter.is_connected():
            self.presenter.disconnect()
        Config.SQLALCHEMY_DATABASE_URI = self.orig_db_uri
        Config.REDIS_URL = self.orig_redis_url

    def test_room_signaling_annotations_and_stop(self):
        token = '777888'
        self.presenter.emit('screen_join', {'token': token, 'role': 'presenter'})
        p_msgs = self.presenter.get_received()
        self.assertTrue(any(m['name'] == 'screen_room_state' for m in p_msgs))

        self.viewer.emit('screen_join', {'token': token, 'role': 'viewer'})
        p_msgs = self.presenter.get_received()
        v_msgs = self.viewer.get_received()

        joined_evt = next((m for m in p_msgs if m['name'] == 'screen_viewer_joined'), None)
        self.assertIsNotNone(joined_evt)
        viewer_sid = joined_evt['args'][0]['viewer_sid']
        self.assertTrue(any(m['name'] == 'screen_room_state' for m in v_msgs))

        # Relay WebRTC offer from presenter to viewer
        self.presenter.emit('screen_signal', {
            'token': token,
            'target_sid': viewer_sid,
            'signal': {'type': 'offer', 'sdp': {'type': 'offer', 'sdp': 'dummy'}},
        })
        v_signals = self.viewer.get_received()
        self.assertTrue(any(m['name'] == 'screen_signal' for m in v_signals))

        # Presenter adds annotation -> viewer receives broadcast
        self.presenter.emit('screen_annotation', {
            'token': token,
            'op': 'add',
            'item': {'id': 'stroke1', 'type': 'pencil', 'color': '#f43f5e', 'size': 4, 'points': [{'x': 0.1, 'y': 0.2}]},
        })
        v_ann = self.viewer.get_received()
        self.assertTrue(any(m['name'] == 'screen_annotation_broadcast' and m['args'][0]['op'] == 'add' for m in v_ann))

        # Viewer draw blocked when allow_viewer_draw is False
        self.viewer.emit('screen_annotation', {
            'token': token,
            'op': 'add',
            'item': {'id': 'blocked', 'type': 'pencil', 'color': '#ffffff', 'size': 4, 'points': [{'x': 0.2, 'y': 0.2}]},
        })
        p_blocked = self.presenter.get_received()
        self.assertFalse(any(m['name'] == 'screen_annotation_broadcast' for m in p_blocked))

        # Presenter enables allow_viewer_draw -> viewer can draw
        self.presenter.emit('screen_annotation', {'token': token, 'op': 'toggle_viewer_draw', 'allow': True})
        self.viewer.get_received()
        self.viewer.emit('screen_annotation', {
            'token': token,
            'op': 'add',
            'item': {'id': 'allowed', 'type': 'text', 'color': '#ffffff', 'size': 4, 'pos': {'x': 0.5, 'y': 0.5}, 'text': 'Hi'},
        })
        p_allowed = self.presenter.get_received()
        self.assertTrue(any(m['name'] == 'screen_annotation_broadcast' and m['args'][0]['op'] == 'add' for m in p_allowed))

        # Presenter sends ephemeral chat -> viewer receives broadcast
        self.presenter.emit('screen_chat', {'token': token, 'text': 'Check line 42', 'sender_name': 'Host'})
        v_chat = self.viewer.get_received()
        self.assertTrue(
            any(
                m['name'] == 'screen_chat_message'
                and m['args'][0]['text'] == 'Check line 42'
                and m['args'][0]['sender_name'] == 'Host'
                for m in v_chat
            )
        )

        # ICE config endpoint returns STUN/TURN config
        http_client = self.app.test_client()
        ice_res = http_client.get('/api/health/ice')
        self.assertEqual(ice_res.status_code, 200)
        self.assertTrue(len(ice_res.get_json()['iceServers']) >= 1)

        # Stop sharing notifies viewer
        self.presenter.emit('screen_stop', {'token': token})
        v_end = self.viewer.get_received()
        self.assertTrue(any(m['name'] == 'screen_ended' for m in v_end))


if __name__ == '__main__':
    unittest.main()

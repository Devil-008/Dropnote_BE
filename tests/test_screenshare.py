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
        self.orig_max_participants = Config.MAX_SCREEN_PARTICIPANTS
        Config.SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
        Config.REDIS_URL = None
        self.app = create_app()
        self.app.config['TESTING'] = True
        self.presenter = socketio.test_client(self.app)
        self.viewer = socketio.test_client(self.app)
        self.extra_clients = []

    def tearDown(self):
        for client in self.extra_clients:
            if client.is_connected():
                client.disconnect()
        if self.viewer.is_connected():
            self.viewer.disconnect()
        if self.presenter.is_connected():
            self.presenter.disconnect()
        Config.MAX_SCREEN_PARTICIPANTS = self.orig_max_participants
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

        # ICE config endpoint returns STUN/TURN config and maxParticipants
        http_client = self.app.test_client()
        ice_res = http_client.get('/api/health/ice')
        self.assertEqual(ice_res.status_code, 200)
        ice_json = ice_res.get_json()
        self.assertTrue(len(ice_json['iceServers']) >= 1)
        self.assertEqual(ice_json['maxParticipants'], Config.MAX_SCREEN_PARTICIPANTS)

        # Stop sharing notifies viewer
        self.presenter.emit('screen_stop', {'token': token})
        v_end = self.viewer.get_received()
        self.assertTrue(any(m['name'] == 'screen_ended' for m in v_end))

    def test_room_participant_cap_and_host_voice_moderation(self):
        Config.MAX_SCREEN_PARTICIPANTS = 3
        token = '654321'

        self.presenter.emit('screen_join', {'token': token, 'role': 'presenter', 'name': 'Host'})
        p_init = self.presenter.get_received()
        room_state = next(m['args'][0] for m in p_init if m['name'] == 'screen_room_state')
        self.assertEqual(room_state['max_participants'], 3)
        presenter_sid = room_state['self_sid']

        # Viewer 1 joins (2/3)
        self.viewer.emit('screen_join', {'token': token, 'role': 'viewer', 'name': 'Alice'})
        v1_init = self.viewer.get_received()
        v1_state = next(m['args'][0] for m in v1_init if m['name'] == 'screen_room_state')
        viewer1_sid = v1_state['self_sid']

        # Viewer 2 joins (3/3 -> succeeds)
        viewer2 = socketio.test_client(self.app)
        self.extra_clients.append(viewer2)
        viewer2.emit('screen_join', {'token': token, 'role': 'viewer', 'name': 'Bob'})
        v2_init = viewer2.get_received()
        self.assertTrue(any(m['name'] == 'screen_room_state' for m in v2_init))

        # Viewer 3 tries to join (4th participant -> blocked by cap=3)
        viewer3 = socketio.test_client(self.app)
        self.extra_clients.append(viewer3)
        viewer3.emit('screen_join', {'token': token, 'role': 'viewer', 'name': 'BlockedUser'})
        v3_init = viewer3.get_received()
        err_evt = next((m for m in v3_init if m['name'] == 'screen_error'), None)
        self.assertIsNotNone(err_evt)
        self.assertTrue(err_evt['args'][0].get('room_full'))

        # Clear queues before testing voice moderation
        self.presenter.get_received()
        self.viewer.get_received()
        viewer2.get_received()

        # Viewer 1 enables mic -> participant list updates
        self.viewer.emit('screen_voice_state', {'token': token, 'mic_enabled': True, 'muted': False})
        p_voice = self.presenter.get_received()
        vp_evt = next(m['args'][0] for m in reversed(p_voice) if m['name'] == 'screen_voice_participants')
        v1_entry = next(p for p in vp_evt['participants'] if p['sid'] == viewer1_sid)
        self.assertTrue(v1_entry['mic_enabled'])
        self.assertFalse(v1_entry['muted'])

        # Viewer cannot run host moderation controls
        non_host_ack = self.viewer.emit(
            'screen_voice_host_control',
            {'token': token, 'action': 'mute', 'target_sid': presenter_sid},
            callback=True,
        )
        self.assertFalse(non_host_ack['ok'])

        # Host mutes Viewer 1 -> host_muted=True & muted=True, and viewer cannot self-unmute
        host_ack = self.presenter.emit(
            'screen_voice_host_control',
            {'token': token, 'action': 'mute', 'target_sid': viewer1_sid},
            callback=True,
        )
        self.assertTrue(host_ack['ok'])
        v1_msgs = self.viewer.get_received()
        self.assertTrue(any(m['name'] == 'screen_voice_host_action' and m['args'][0]['host_muted'] for m in v1_msgs))

        self.presenter.get_received()
        self.viewer.emit('screen_voice_state', {'token': token, 'mic_enabled': True, 'muted': False})
        p_after = self.presenter.get_received()
        vp_after = next(m['args'][0] for m in reversed(p_after) if m['name'] == 'screen_voice_participants')
        v1_locked = next(p for p in vp_after['participants'] if p['sid'] == viewer1_sid)
        self.assertTrue(v1_locked['host_muted'])
        self.assertTrue(v1_locked['muted'])

        # Host allows Viewer 1 to unmute -> host_muted becomes False
        allow_ack = self.presenter.emit(
            'screen_voice_host_control',
            {'token': token, 'action': 'allow_unmute', 'target_sid': viewer1_sid},
            callback=True,
        )
        self.assertTrue(allow_ack['ok'])
        v1_allow = self.viewer.get_received()
        self.assertTrue(any(m['name'] == 'screen_voice_host_action' and not m['args'][0]['host_muted'] for m in v1_allow))


if __name__ == '__main__':
    unittest.main()

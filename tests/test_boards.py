import os
import sys
import unittest
from datetime import datetime, timedelta

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import create_app, db, socketio
from app.core.config import Config
from app.models import Note
from app.services.note_service import NoteService
from app.websockets import events


class WhiteboardTestCase(unittest.TestCase):
    def setUp(self):
        self.orig_db_uri = Config.SQLALCHEMY_DATABASE_URI
        self.orig_redis_url = Config.REDIS_URL
        Config.SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
        Config.REDIS_URL = None

        self.app = create_app()
        self.app.config['TESTING'] = True
        self.app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
        self.client = self.app.test_client()

        with self.app.app_context():
            db.create_all()

        events.board_users.clear()
        events.board_sessions.clear()

    def tearDown(self):
        events.board_users.clear()
        events.board_sessions.clear()
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
        Config.SQLALCHEMY_DATABASE_URI = self.orig_db_uri
        Config.REDIS_URL = self.orig_redis_url

    def test_board_create_unlock_isolation_and_ops_persist(self):
        res = self.client.post('/api/boards/', json={'password': 'pass123'})
        self.assertEqual(res.status_code, 201)
        data = res.get_json()
        token = data['token']
        self.assertTrue(data['requires_password'])

        # Should not leak into /api/notes
        note_res = self.client.get(f'/api/notes/{token}')
        self.assertEqual(note_res.status_code, 404)

        # Locked without token
        locked_res = self.client.get(f'/api/boards/{token}')
        self.assertEqual(locked_res.status_code, 401)
        self.assertTrue(locked_res.get_json()['locked'])

        # Unlock
        unlock_res = self.client.post(f'/api/boards/{token}/unlock', json={'password': 'pass123'})
        self.assertEqual(unlock_res.status_code, 200)
        access_token = unlock_res.get_json()['access_token']

        c1 = socketio.test_client(self.app)
        c2 = socketio.test_client(self.app)

        try:
            c1.emit('join_board', {
                'token': token,
                'user_id': 'u1',
                'initials': 'AA',
                'access_token': access_token,
            })
            c1_state = [m for m in c1.get_received() if m['name'] == 'board_state']
            self.assertEqual(len(c1_state), 1)
            self.assertEqual(c1_state[0]['args'][0]['elements'], [])

            c2.emit('join_board', {
                'token': token,
                'user_id': 'u2',
                'initials': 'BB',
                'access_token': access_token,
            })
            c2.get_received()
            c1.get_received()

            # Follow-user viewport sync: c1 broadcasts viewport -> c2 receives & board_users stores it
            c1.emit('board_viewport', {
                'token': token,
                'center_x': 420.5,
                'center_y': -180.0,
                'zoom': 1.4,
            })
            c2_vp = [m for m in c2.get_received() if m['name'] == 'board_viewport_broadcast']
            self.assertEqual(len(c2_vp), 1)
            self.assertEqual(c2_vp[0]['args'][0]['user_id'], 'u1')
            self.assertEqual(c2_vp[0]['args'][0]['center_x'], 420.5)
            self.assertEqual(c2_vp[0]['args'][0]['zoom'], 1.4)

            c3 = socketio.test_client(self.app)
            try:
                c3.emit('join_board', {
                    'token': token,
                    'user_id': 'u3',
                    'initials': 'CC',
                    'access_token': access_token,
                })
                c3_state = [m for m in c3.get_received() if m['name'] == 'board_state'][0]['args'][0]
                u1_entry = next(u for u in c3_state['users'] if u['user_id'] == 'u1')
                self.assertEqual(u1_entry['viewport']['center_x'], 420.5)
                self.assertEqual(u1_entry['viewport']['center_y'], -180.0)
            finally:
                if c3.is_connected():
                    c3.disconnect()

            c1.get_received()
            c2.get_received()

            el = {
                'id': 'rect1',
                'type': 'rect',
                'x': 120,
                'y': 140,
                'width': 180,
                'height': 90,
                'color': '#6366f1',
                'strokeWidth': 3,
            }
            c1.emit('board_op', {
                'token': token,
                'op': 'upsert',
                'element': el,
                'access_token': access_token,
            })

            c2_msgs = [m for m in c2.get_received() if m['name'] == 'board_op_broadcast']
            self.assertEqual(len(c2_msgs), 1)
            self.assertEqual(c2_msgs[0]['args'][0]['element']['id'], 'rect1')

            # Refresh / reconnect check via REST
            get_res = self.client.get(f'/api/boards/{token}', headers={'X-Board-Access': access_token})
            self.assertEqual(get_res.status_code, 200)
            self.assertEqual(len(get_res.get_json()['elements']), 1)
            self.assertEqual(get_res.get_json()['elements'][0]['id'], 'rect1')
        finally:
            if c2.is_connected():
                c2.disconnect()
            if c1.is_connected():
                c1.disconnect()

    def test_board_stays_alive_while_open_and_expires_30m_after_close(self):
        res = self.client.post('/api/boards/', json={})
        self.assertEqual(res.status_code, 201)
        token = res.get_json()['token']

        client = socketio.test_client(self.app)
        client.emit('join_board', {'token': token, 'user_id': 'u1', 'initials': 'AA'})

        with self.app.app_context():
            board = Note.query.filter_by(share_token=token).first()
            self.assertIsNone(board.expires_at)

            # Even if updated_at was older, stays alive while user connected
            board.updated_at = datetime.utcnow() - timedelta(hours=2)
            db.session.commit()
            self.assertIsNotNone(NoteService.get_board_by_token(token))

        client.disconnect()

        with self.app.app_context():
            board = Note.query.filter_by(share_token=token).first()
            self.assertIsNotNone(board.expires_at)
            board.expires_at = datetime.utcnow() - timedelta(seconds=1)
            db.session.commit()
            self.assertIsNone(NoteService.get_board_by_token(token))


if __name__ == '__main__':
    unittest.main()

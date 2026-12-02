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


class NoteCloseExpiryTestCase(unittest.TestCase):
    def setUp(self):
        self.orig_db_uri = Config.SQLALCHEMY_DATABASE_URI
        self.orig_redis_url = Config.REDIS_URL
        Config.SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
        Config.REDIS_URL = None

        self.app = create_app()
        self.app.config['TESTING'] = True
        self.client = self.app.test_client()

        with self.app.app_context():
            db.create_all()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
        Config.SQLALCHEMY_DATABASE_URI = self.orig_db_uri
        Config.REDIS_URL = self.orig_redis_url

    def test_stays_alive_while_open_then_expires_30m_after_close(self):
        create_res = self.client.post('/api/notes/')
        self.assertEqual(create_res.status_code, 201)
        token = create_res.get_json()['token']

        # User joins room -> note stays active (expires_at cleared)
        sio_client = socketio.test_client(self.app)
        sio_client.emit('join_note', {'token': token, 'user_id': 'u1', 'initials': 'AB'})
        sio_client.get_received()

        with self.app.app_context():
            active_note = Note.query.filter_by(share_token=token).first()
            self.assertIsNotNone(active_note)
            self.assertIsNone(active_note.expires_at)

            # Even if updated_at is 2 hours old, connected room must NOT expire
            active_note.updated_at = datetime.utcnow() - timedelta(hours=2)
            db.session.commit()
            self.assertEqual(NoteService.purge_expired_notes(), [])
            self.assertIsNotNone(Note.query.filter_by(share_token=token).first())

        # User closes/disconnects without deleting -> starts 30-min countdown
        sio_client.disconnect()

        with self.app.app_context():
            closed_note = Note.query.filter_by(share_token=token).first()
            self.assertIsNotNone(closed_note)
            self.assertIsNotNone(closed_note.expires_at)
            self.assertGreater(closed_note.expires_at, datetime.utcnow() + timedelta(minutes=25))

            # Simulate 30+ min passing after closing
            closed_note.expires_at = datetime.utcnow() - timedelta(minutes=1)
            db.session.commit()

        # Fetching after expiry deletes it and returns 404
        get_res = self.client.get(f'/api/notes/{token}')
        self.assertEqual(get_res.status_code, 404)

        with self.app.app_context():
            self.assertIsNone(Note.query.filter_by(share_token=token).first())

    def test_second_user_keeps_room_alive_until_last_user_closes(self):
        create_res = self.client.post('/api/notes/')
        self.assertEqual(create_res.status_code, 201)
        token = create_res.get_json()['token']

        c1 = socketio.test_client(self.app)
        c2 = socketio.test_client(self.app)
        c1.emit('join_note', {'token': token, 'user_id': 'u1', 'initials': 'AA'})
        c2.emit('join_note', {'token': token, 'user_id': 'u2', 'initials': 'BB'})

        # First user leaves -> room still occupied -> no expiry scheduled
        c1.disconnect()
        with self.app.app_context():
            note = Note.query.filter_by(share_token=token).first()
            self.assertIsNone(note.expires_at)

        # Last user leaves -> 30-min expiry countdown starts
        c2.disconnect()
        with self.app.app_context():
            note = Note.query.filter_by(share_token=token).first()
            self.assertIsNotNone(note.expires_at)
            self.assertGreater(note.expires_at, datetime.utcnow() + timedelta(minutes=25))

    def test_locked_note_requires_passcode_and_unlocks(self):
        create_res = self.client.post('/api/notes/', json={'password': 'secret-pin'})
        self.assertEqual(create_res.status_code, 201)
        data = create_res.get_json()
        token = data['token']
        self.assertTrue(data['requires_password'])
        self.assertTrue(bool(data.get('access_token')))

        # Without access token -> 401 locked
        unauth = self.client.get(f'/api/notes/{token}')
        self.assertEqual(unauth.status_code, 401)
        self.assertTrue(unauth.get_json().get('locked'))

        # Wrong passcode -> 401
        bad_unlock = self.client.post(f'/api/notes/{token}/unlock', json={'password': 'wrong'})
        self.assertEqual(bad_unlock.status_code, 401)

        # Correct passcode -> 200 + access_token
        good_unlock = self.client.post(f'/api/notes/{token}/unlock', json={'password': 'secret-pin'})
        self.assertEqual(good_unlock.status_code, 200)
        access = good_unlock.get_json()['access_token']

        # Unauthorized socket join rejected
        sio_bad = socketio.test_client(self.app)
        sio_bad.emit('join_note', {'token': token, 'user_id': 'u_bad', 'initials': 'XX'})
        bad_msgs = sio_bad.get_received()
        self.assertTrue(any(m['name'] == 'note_error' and m['args'][0].get('locked') for m in bad_msgs))
        sio_bad.disconnect()

        # Authorized socket join + update succeeds
        sio_ok = socketio.test_client(self.app)
        sio_ok.emit('join_note', {'token': token, 'user_id': 'u_ok', 'initials': 'OK', 'access_token': access})
        sio_ok.emit('note_update', {'token': token, 'content': {'html': '<p>Unlocked</p>'}})
        sio_ok.disconnect()

        get_ok = self.client.get(f'/api/notes/{token}', headers={'X-Note-Access': access})
        self.assertEqual(get_ok.status_code, 200)
        self.assertEqual(get_ok.get_json()['content']['html'], '<p>Unlocked</p>')


if __name__ == '__main__':
    unittest.main()

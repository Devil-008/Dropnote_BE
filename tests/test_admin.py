import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import create_app, db
from app.core.config import Config
from app.models import File, FileShare, Note


class AdminApiTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.orig_db_uri = Config.SQLALCHEMY_DATABASE_URI
        self.orig_upload_folder = Config.UPLOAD_FOLDER
        self.orig_redis_url = Config.REDIS_URL

        Config.SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
        Config.UPLOAD_FOLDER = self.temp_dir.name
        Config.REDIS_URL = None

        self.app = create_app()
        self.app.config['TESTING'] = True
        self.app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
        self.app.config['UPLOAD_FOLDER'] = self.temp_dir.name
        self.client = self.app.test_client()

        with self.app.app_context():
            db.create_all()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
        Config.SQLALCHEMY_DATABASE_URI = self.orig_db_uri
        Config.UPLOAD_FOLDER = self.orig_upload_folder
        Config.REDIS_URL = self.orig_redis_url
        self.temp_dir.cleanup()

    def _login(self):
        res = self.client.post(
            '/api/admin/auth',
            json={'email': 'admin@rupak.co.in', 'password': 'Rupak@123456'},
        )
        self.assertEqual(res.status_code, 200)
        return res.get_json()['token']

    def test_auth_rejects_invalid_and_protects_routes(self):
        bad = self.client.post(
            '/api/admin/auth',
            json={'email': 'admin@rupak.co.in', 'password': 'wrong'},
        )
        self.assertEqual(bad.status_code, 401)

        unauth = self.client.get('/api/admin/dashboard')
        self.assertEqual(unauth.status_code, 401)

    def test_dashboard_shares_notes_and_storage_clean(self):
        token = self._login()
        headers = {'Authorization': f'Bearer {token}'}

        with self.app.app_context():
            # Create one active file share and one expired file share on disk
            active_rel = os.path.join('2026', '12', '01', 'active-file')
            expired_rel = os.path.join('2026', '12', '01', 'expired-file')
            orphan_rel = os.path.join('2026', '12', '01', 'orphan-folder')
            for rel in (active_rel, expired_rel, orphan_rel):
                os.makedirs(os.path.join(self.temp_dir.name, rel), exist_ok=True)
            os.makedirs(os.path.join(self.temp_dir.name, 'qrcodes'), exist_ok=True)

            with open(os.path.join(self.temp_dir.name, active_rel, 'original_file'), 'wb') as f:
                f.write(b'A' * 1024)
            with open(os.path.join(self.temp_dir.name, expired_rel, 'original_file'), 'wb') as f:
                f.write(b'B' * 2048)
            with open(os.path.join(self.temp_dir.name, orphan_rel, 'chunk_0'), 'wb') as f:
                f.write(b'C' * 512)

            f1 = File(
                id='active-file',
                original_name='report.pdf',
                storage_path=active_rel,
                mime_type='application/pdf',
                size_bytes=1024,
            )
            f2 = File(
                id='expired-file',
                original_name='photo.png',
                storage_path=expired_rel,
                mime_type='image/png',
                size_bytes=2048,
            )
            db.session.add_all([f1, f2])
            db.session.flush()

            s1 = FileShare(
                file_id='active-file',
                share_token='111111',
                expires_at=datetime.utcnow() + timedelta(minutes=10),
                is_active=True,
            )
            s2 = FileShare(
                file_id='expired-file',
                share_token='222222',
                expires_at=datetime.utcnow() - timedelta(minutes=5),
                is_active=True,
            )
            n1 = Note(share_token='333333', content={'html': '<p>Hello</p>'})
            db.session.add_all([s1, s2, n1])
            db.session.commit()

        # Track anonymous site visits (including ignored /admin route)
        v1 = self.client.post('/api/health/visit', json={'visitor_id': 'v1', 'path': '/'})
        v2 = self.client.post('/api/health/visit', json={'visitor_id': 'v1', 'path': '/note'})
        v3 = self.client.post('/api/health/visit', json={'visitor_id': 'v2', 'path': '/screen'})
        v_admin = self.client.post('/api/health/visit', json={'visitor_id': 'v3', 'path': '/admin'})
        self.assertEqual(v1.status_code, 200)
        self.assertEqual(v2.status_code, 200)
        self.assertEqual(v3.status_code, 200)
        self.assertEqual(v_admin.status_code, 200)

        # Dashboard
        dash = self.client.get('/api/admin/dashboard', headers=headers)
        self.assertEqual(dash.status_code, 200)
        data = dash.get_json()
        self.assertEqual(data['traffic']['active_shares'], 1)
        self.assertEqual(data['traffic']['expired_shares'], 1)
        self.assertEqual(data['traffic']['total_notes'], 1)
        self.assertEqual(data['traffic']['total_visits'], 3)
        self.assertEqual(data['traffic']['unique_visitors'], 2)
        self.assertEqual(data['traffic']['visits_24h'], 3)
        self.assertGreater(data['storage']['total_disk_bytes'], 0)

        # Clean expired
        clean_exp = self.client.post('/api/admin/storage/clean', json={'mode': 'expired'}, headers=headers)
        self.assertEqual(clean_exp.status_code, 200)
        self.assertEqual(clean_exp.get_json()['items_processed'], 1)

        # Clean orphans
        clean_orp = self.client.post('/api/admin/storage/clean', json={'mode': 'orphans'}, headers=headers)
        self.assertEqual(clean_orp.status_code, 200)
        self.assertGreaterEqual(clean_orp.get_json()['items_processed'], 1)

        # Delete note
        del_note = self.client.delete('/api/admin/notes/333333', headers=headers)
        self.assertEqual(del_note.status_code, 200)

        # Wipe all storage
        clean_all = self.client.post('/api/admin/storage/clean', json={'mode': 'all'}, headers=headers)
        self.assertEqual(clean_all.status_code, 200)
        self.assertEqual(clean_all.get_json()['items_processed'], 1)

        # Verify logs (ensure SITE_VISIT entries stay out of admin audit log feed)
        logs = self.client.get('/api/admin/logs', headers=headers)
        self.assertEqual(logs.status_code, 200)
        logs_data = logs.get_json()
        self.assertGreaterEqual(len(logs_data['cleanup_jobs']), 3)
        audit_actions = [a.get('action') for a in logs_data.get('audits', [])]
        self.assertNotIn('SITE_VISIT', audit_actions)

    def test_active_screen_shares_telemetry_and_stop(self):
        from app import socketio
        from app.websockets.events import screen_rooms, screen_sids

        screen_rooms.clear()
        screen_sids.clear()

        token = self._login()
        headers = {'Authorization': f'Bearer {token}'}

        presenter = socketio.test_client(self.app)
        viewer1 = socketio.test_client(self.app)
        viewer2 = socketio.test_client(self.app)

        try:
            presenter.emit('screen_join', {'token': '778899', 'role': 'presenter'})
            viewer1.emit('screen_join', {'token': '778899', 'role': 'viewer'})
            viewer2.emit('screen_join', {'token': '778899', 'role': 'viewer'})

            dash = self.client.get('/api/admin/dashboard', headers=headers)
            self.assertEqual(dash.status_code, 200)
            dash_data = dash.get_json()
            self.assertEqual(dash_data['traffic']['active_screen_rooms'], 1)
            self.assertEqual(dash_data['traffic']['active_screen_viewers'], 2)
            self.assertEqual(dash_data['traffic']['active_screen_participants'], 3)
            self.assertEqual(dash_data['health']['active_screen_rooms'], 1)
            self.assertEqual(dash_data['health']['active_screen_participants'], 3)

            screens_res = self.client.get('/api/admin/screens', headers=headers)
            self.assertEqual(screens_res.status_code, 200)
            screens = screens_res.get_json()['screens']
            self.assertEqual(len(screens), 1)
            self.assertEqual(screens[0]['token'], '778899')
            self.assertEqual(screens[0]['viewer_count'], 2)
            self.assertEqual(screens[0]['participant_count'], 3)
            self.assertTrue(screens[0]['started_at'])

            stop_res = self.client.delete('/api/admin/screens/778899', headers=headers)
            self.assertEqual(stop_res.status_code, 200)

            screens_after = self.client.get('/api/admin/screens', headers=headers).get_json()['screens']
            self.assertEqual(screens_after, [])
        finally:
            for client in (viewer2, viewer1, presenter):
                if client.is_connected():
                    client.disconnect()
            screen_rooms.clear()
            screen_sids.clear()

    def test_r2_bucket_cleanup_modes(self):
        from app.services.r2_service import R2Service

        orig_r2 = (
            Config.R2_ENABLED,
            Config.R2_ENDPOINT_URL,
            Config.R2_ACCESS_KEY_ID,
            Config.R2_SECRET_ACCESS_KEY,
            Config.R2_BUCKET_NAME,
        )
        Config.R2_ENABLED = True
        Config.R2_ENDPOINT_URL = 'https://test.r2.cloudflarestorage.com'
        Config.R2_ACCESS_KEY_ID = 'k'
        Config.R2_SECRET_ACCESS_KEY = 's'
        Config.R2_BUCKET_NAME = 'dropnote-test'

        try:
            token = self._login()
            headers = {'Authorization': f'Bearer {token}'}

            with self.app.app_context():
                f_active = File(
                    id='r2-active-1',
                    original_name='keep.bin',
                    storage_path='r2:2026/12/05/active/keep.bin',
                    mime_type='application/octet-stream',
                    size_bytes=2 * 1024 * 1024 * 1024,
                )
                db.session.add(f_active)
                db.session.flush()
                db.session.add(
                    FileShare(
                        file_id=f_active.id,
                        share_token='888111',
                        expires_at=datetime.utcnow() + timedelta(minutes=10),
                        is_active=True,
                    )
                )
                db.session.commit()

            mock_client = MagicMock()
            mock_client.list_objects_v2.return_value = {
                'Contents': [
                    {'Key': '2026/12/05/active/keep.bin'},
                    {'Key': '2026/12/01/stray/orphan.bin'},
                ],
                'IsTruncated': False,
            }
            mock_client.list_multipart_uploads.return_value = {
                'Uploads': [
                    {
                        'Key': '2026/12/01/stalled/part.bin',
                        'UploadId': 'up-old',
                        'Initiated': datetime.now(timezone.utc) - timedelta(hours=2),
                    }
                ],
                'IsTruncated': False,
            }

            with patch.object(R2Service, '_client', return_value=mock_client):
                res_orph = self.client.post(
                    '/api/admin/storage/clean',
                    json={'mode': 'r2_orphans'},
                    headers=headers,
                )
                self.assertEqual(res_orph.status_code, 200)
                self.assertEqual(res_orph.get_json()['items_processed'], 2)
                mock_client.delete_objects.assert_called_once_with(
                    Bucket='dropnote-test',
                    Delete={'Objects': [{'Key': '2026/12/01/stray/orphan.bin'}], 'Quiet': True},
                )
                mock_client.abort_multipart_upload.assert_called_once_with(
                    Bucket='dropnote-test',
                    Key='2026/12/01/stalled/part.bin',
                    UploadId='up-old',
                )

                mock_client.reset_mock()
                mock_client.list_objects_v2.return_value = {
                    'Contents': [{'Key': '2026/12/05/active/keep.bin'}],
                    'IsTruncated': False,
                }
                mock_client.list_multipart_uploads.return_value = {
                    'Uploads': [],
                    'IsTruncated': False,
                }
                res_all = self.client.post(
                    '/api/admin/storage/clean',
                    json={'mode': 'r2_all'},
                    headers=headers,
                )
                self.assertEqual(res_all.status_code, 200)
                self.assertEqual(res_all.get_json()['items_processed'], 1)
                mock_client.delete_objects.assert_called_once_with(
                    Bucket='dropnote-test',
                    Delete={'Objects': [{'Key': '2026/12/05/active/keep.bin'}], 'Quiet': True},
                )

            with self.app.app_context():
                self.assertIsNone(db.session.get(File, 'r2-active-1'))
        finally:
            (
                Config.R2_ENABLED,
                Config.R2_ENDPOINT_URL,
                Config.R2_ACCESS_KEY_ID,
                Config.R2_SECRET_ACCESS_KEY,
                Config.R2_BUCKET_NAME,
            ) = orig_r2


if __name__ == '__main__':
    unittest.main()

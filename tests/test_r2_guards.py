import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import create_app, db
from app.core.config import Config
from app.models import AuditLog, File, FileShare
from app.services.file_service import FileService
from app.services.r2_service import R2Service


class R2GuardrailsTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.orig = {
            'SQLALCHEMY_DATABASE_URI': Config.SQLALCHEMY_DATABASE_URI,
            'UPLOAD_FOLDER': Config.UPLOAD_FOLDER,
            'REDIS_URL': Config.REDIS_URL,
            'R2_ENABLED': Config.R2_ENABLED,
            'R2_ENDPOINT_URL': Config.R2_ENDPOINT_URL,
            'R2_ACCESS_KEY_ID': Config.R2_ACCESS_KEY_ID,
            'R2_SECRET_ACCESS_KEY': Config.R2_SECRET_ACCESS_KEY,
            'R2_BUCKET_NAME': Config.R2_BUCKET_NAME,
            'R2_MAX_FILE_BYTES': Config.R2_MAX_FILE_BYTES,
            'R2_MAX_ACTIVE_BYTES': Config.R2_MAX_ACTIVE_BYTES,
            'R2_MAX_MONTHLY_CLASS_A_OPS': Config.R2_MAX_MONTHLY_CLASS_A_OPS,
            'R2_MULTIPART_CHUNK_BYTES': Config.R2_MULTIPART_CHUNK_BYTES,
        }
        Config.SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
        Config.UPLOAD_FOLDER = self.temp_dir.name
        Config.REDIS_URL = None
        Config.R2_ENABLED = True
        Config.R2_ENDPOINT_URL = 'https://test-account.r2.cloudflarestorage.com'
        Config.R2_ACCESS_KEY_ID = 'test-key'
        Config.R2_SECRET_ACCESS_KEY = 'test-secret'
        Config.R2_BUCKET_NAME = 'dropnote-test'
        Config.R2_MAX_FILE_BYTES = 5 * 1024 * 1024 * 1024
        Config.R2_MAX_ACTIVE_BYTES = 7 * 1024 * 1024 * 1024
        Config.R2_MAX_MONTHLY_CLASS_A_OPS = 800_000
        Config.R2_MULTIPART_CHUNK_BYTES = 16 * 1024 * 1024

        self.app = create_app()
        self.app.config['TESTING'] = True
        self.app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
        self.app.config['UPLOAD_FOLDER'] = self.temp_dir.name
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()
        self.temp_dir.cleanup()
        for k, v in self.orig.items():
            setattr(Config, k, v)

    def test_r2_config_and_guard_limits(self):
        cfg_res = self.client.get('/api/files/r2/config')
        self.assertEqual(cfg_res.status_code, 200)
        cfg = cfg_res.get_json()
        self.assertTrue(cfg['enabled'])
        self.assertEqual(cfg['max_file_bytes'], 5 * 1024 * 1024 * 1024)
        self.assertEqual(cfg['max_active_bytes'], 7 * 1024 * 1024 * 1024)
        self.assertEqual(cfg['max_monthly_class_a_ops'], 800_000)

        # Rejects file exceeding 5 GB limit
        too_big = self.client.post(
            '/api/files/r2/init',
            json={'name': 'huge.iso', 'size': 5 * 1024 * 1024 * 1024 + 1},
        )
        self.assertEqual(too_big.status_code, 400)

        # Active R2 ceiling guard (7 GB) rejects uploads that would push active bytes > 7 GB
        f = File(
            original_name='existing.bin',
            mime_type='application/octet-stream',
            size_bytes=6 * 1024 * 1024 * 1024,
            storage_path='r2:2026/12/05/existing/existing.bin',
        )
        db.session.add(f)
        db.session.flush()
        db.session.add(
            FileShare(
                file_id=f.id,
                share_token='999111',
                expires_at=datetime.utcnow() + timedelta(minutes=10),
                is_active=True,
            )
        )
        db.session.commit()

        over_ceiling = self.client.post(
            '/api/files/r2/init',
            json={'name': 'second.bin', 'size': 2 * 1024 * 1024 * 1024},
        )
        self.assertEqual(over_ceiling.status_code, 503)

    def test_monthly_class_a_ops_budget_guard(self):
        month = datetime.utcnow().strftime('%Y-%m')
        db.session.add(
            AuditLog(
                action='R2_CLASS_A_OP',
                resource_type='r2_quota',
                resource_id=month,
                details={'count': 799_990},
            )
        )
        db.session.commit()

        # 1.5 GB requires ~96 parts -> 799,990 + ~100 > 800,000 => blocked
        res = self.client.post(
            '/api/files/r2/init',
            json={'name': 'movie.mkv', 'size': 1536 * 1024 * 1024},
        )
        self.assertEqual(res.status_code, 503)

    def test_r2_presigned_multipart_flow_download_and_delete(self):
        mock_client = MagicMock()
        mock_client.create_multipart_upload.return_value = {'UploadId': 'up_test_123'}
        mock_client.generate_presigned_url.side_effect = (
            lambda op, Params=None, ExpiresIn=900: f"https://r2.signed/{op}/{Params.get('PartNumber', 'dl')}"
        )

        with patch.object(R2Service, '_client', return_value=mock_client), patch(
            'app.tasks.cleanup.delete_share_task.apply_async'
        ) as mock_del_task:
            init_res = self.client.post(
                '/api/files/r2/init',
                json={'name': 'archive.tar.gz', 'size': 1600 * 1024 * 1024, 'mime': 'application/gzip'},
            )
            self.assertEqual(init_res.status_code, 201)
            init_data = init_res.get_json()
            self.assertEqual(init_data['upload_id'], 'up_test_123')

            sign_res = self.client.post(
                '/api/files/r2/sign-parts',
                json={
                    'object_key': init_data['object_key'],
                    'upload_id': init_data['upload_id'],
                    'part_numbers': [1, 2],
                },
            )
            self.assertEqual(sign_res.status_code, 200)
            parts_signed = sign_res.get_json()['parts']
            self.assertEqual(len(parts_signed), 2)

            complete_res = self.client.post(
                '/api/files/r2/complete',
                json={
                    'object_key': init_data['object_key'],
                    'upload_id': init_data['upload_id'],
                    'parts': [
                        {'part_number': 1, 'etag': '"etag1"'},
                        {'part_number': 2, 'etag': '"etag2"'},
                    ],
                    'name': 'archive.tar.gz',
                    'size': 1600 * 1024 * 1024,
                    'mime': 'application/gzip',
                    'is_e2ee': True,
                },
            )
            self.assertEqual(complete_res.status_code, 200)
            complete_data = complete_res.get_json()
            self.assertTrue(complete_data['is_e2ee'])
            token = complete_data['share_token']

            info_res = self.client.get(f'/api/files/info/{token}')
            self.assertEqual(info_res.status_code, 200)
            info_data = info_res.get_json()
            self.assertEqual(info_data['storage_provider'], 'r2')
            self.assertTrue(info_data['is_e2ee'])

            dl_res = self.client.post(f'/api/files/download/{token}', json={})
            self.assertEqual(dl_res.status_code, 200)
            dl_data = dl_res.get_json()
            self.assertTrue(dl_data['direct_r2'])
            self.assertIn('https://r2.signed/get_object', dl_data['download_url'])
            self.assertEqual(mock_del_task.call_count, 2)
            self.assertEqual(mock_del_task.call_args.kwargs.get('countdown'), 900)

            # Starting download should have extended expires_at into the future (>10m grace)
            share_after_dl = FileShare.query.filter_by(share_token=token).first()
            self.assertGreater(
                share_after_dl.expires_at,
                datetime.utcnow() + timedelta(minutes=11),
            )

            # Old initial expiry task (force=False) must NOT delete while grace window is still active
            from app.tasks.cleanup import delete_share_task
            res_msg = delete_share_task(share_after_dl.id, force=False)
            self.assertIn('extended until', res_msg)
            self.assertIsNotNone(FileShare.query.filter_by(share_token=token).first())

            share = FileShare.query.filter_by(share_token=token).first()
            FileService.delete_physical_for_file(share.file)
            mock_client.delete_object.assert_called_once_with(
                Bucket='dropnote-test',
                Key=init_data['object_key'],
            )


if __name__ == '__main__':
    unittest.main()

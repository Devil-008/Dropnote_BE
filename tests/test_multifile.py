import io
import os
import sys
import tempfile
import unittest
import zipfile

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import create_app, db
from app.core.config import Config


class MultiFileShareTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.orig_db_uri = Config.SQLALCHEMY_DATABASE_URI
        self.orig_upload_folder = Config.UPLOAD_FOLDER

        Config.SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
        Config.UPLOAD_FOLDER = self.temp_dir.name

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
        self.temp_dir.cleanup()

    def _upload_single_raw(self, name: str, payload: bytes, mime: str):
        init_res = self.client.post(
            '/api/files/upload/init',
            json={'name': name, 'size': len(payload), 'mime': mime},
        )
        self.assertEqual(init_res.status_code, 201)
        file_id = init_res.get_json()['file_id']

        chunk_res = self.client.post(
            f'/api/files/upload/chunk/{file_id}?index=0',
            data=payload,
            content_type='application/octet-stream',
        )
        self.assertEqual(chunk_res.status_code, 200)
        return file_id

    def test_bundle_upload_info_individual_and_zip_download(self):
        f1 = self._upload_single_raw('notes.txt', b'First file content', 'text/plain')
        f2 = self._upload_single_raw('notes.txt', b'Second duplicate name content', 'text/plain')

        bundle_res = self.client.post(
            '/api/files/upload/finalize-bundle',
            json={
                'items': [
                    {'file_id': f1, 'total_chunks': 1},
                    {'file_id': f2, 'total_chunks': 1},
                ],
                'expires_in': 10,
            },
        )
        self.assertEqual(bundle_res.status_code, 200)
        token = bundle_res.get_json()['share_token']

        info_res = self.client.get(f'/api/files/info/{token}')
        self.assertEqual(info_res.status_code, 200)
        info = info_res.get_json()
        self.assertTrue(info['is_bundle'])
        self.assertEqual(info['file_count'], 2)
        self.assertEqual([item['name'] for item in info['files']], ['notes.txt', 'notes (1).txt'])

        # Individual file download
        with self.client.post(f'/api/files/download/{token}', json={'file_index': 1}) as single_dl:
            self.assertEqual(single_dl.status_code, 200)
            self.assertEqual(single_dl.data, b'Second duplicate name content')

        # Full ZIP bundle download
        with self.client.post(f'/api/files/download/{token}', json={}) as zip_dl:
            self.assertEqual(zip_dl.status_code, 200)
            with zipfile.ZipFile(io.BytesIO(zip_dl.data), 'r') as zf:
                self.assertEqual(sorted(zf.namelist()), ['notes (1).txt', 'notes.txt'])
                self.assertEqual(zf.read('notes.txt'), b'First file content')
                self.assertEqual(zf.read('notes (1).txt'), b'Second duplicate name content')


if __name__ == '__main__':
    unittest.main()

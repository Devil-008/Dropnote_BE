import os
import uuid
import hashlib
import json
import shutil
import zipfile
import bcrypt
import qrcode
import io
import random
from datetime import datetime, timedelta
from flask import current_app
from .. import db
from ..models import File, FileShare, QRCode
from .r2_service import R2Service

class FileService:
    @staticmethod
    def initialize_upload(original_name, size_bytes, mime_type=None):
        file_id = str(uuid.uuid4())
        now = datetime.utcnow()
        relative_dir = os.path.join(
            now.strftime('%Y'),
            now.strftime('%m'),
            now.strftime('%d'),
            file_id
        )
        storage_path = os.path.join(current_app.config['UPLOAD_FOLDER'], relative_dir)
        os.makedirs(storage_path, exist_ok=True)
        
        new_file = File(
            id=file_id,
            original_name=original_name,
            storage_path=relative_dir,
            size_bytes=size_bytes,
            mime_type=mime_type
        )
        db.session.add(new_file)
        db.session.commit()
        return new_file

    @staticmethod
    def save_chunk(file_id, chunk_index, chunk_data):
        file_record = File.query.get(file_id)
        if not file_record:
            return False, "File not found"
        
        chunk_filename = f"chunk_{chunk_index}"
        chunk_path = os.path.join(current_app.config['UPLOAD_FOLDER'], file_record.storage_path, chunk_filename)
        
        with open(chunk_path, 'wb') as f:
            f.write(chunk_data)
        
        return True, "Chunk saved"

    @staticmethod
    def finalize_upload(file_id, total_chunks):
        file_record = File.query.get(file_id)
        if not file_record:
            return False, "File not found"
        
        base_path = os.path.join(current_app.config['UPLOAD_FOLDER'], file_record.storage_path)
        final_file_path = os.path.join(base_path, "original_file")
        
        with open(final_file_path, 'wb') as final_file:
            for i in range(total_chunks):
                chunk_path = os.path.join(base_path, f"chunk_{i}")
                if not os.path.exists(chunk_path):
                    return False, f"Chunk {i} missing"
                with open(chunk_path, 'rb') as chunk_file:
                    final_file.write(chunk_file.read())
                os.remove(chunk_path) # Clean up chunk
        
        # Calculate hash
        sha256_hash = hashlib.sha256()
        with open(final_file_path, "rb") as f:
            for byte_block in iter(lambda: f.read(4096), b""):
                sha256_hash.update(byte_block)
        
        file_record.checksum_sha256 = sha256_hash.hexdigest()
        db.session.commit()
        
        return True, file_record

    @staticmethod
    def create_share(file_id, expires_in_minutes=10, password=None, max_downloads=None, is_e2ee=False):
        # Enforce max 10 minutes duration
        expires_in_minutes = min(expires_in_minutes, 10)
        
        share_token = None
        while True:
            # Generate a 6-digit numeric code
            potential_token = str(random.randint(100000, 999999))
            # Check if this token already exists
            existing_share = FileShare.query.filter_by(share_token=potential_token).first()
            if not existing_share:
                share_token = potential_token
                break
        expires_at = datetime.utcnow() + timedelta(minutes=expires_in_minutes)
        
        password_hash = None
        if password:
            password_hash = bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
        
        new_share = FileShare(
            file_id=file_id,
            share_token=share_token,
            password_hash=password_hash,
            expires_at=expires_at,
            max_downloads=max_downloads
        )
        db.session.add(new_share)
        db.session.commit()
        
        # Schedule auto-deletion at exact expiry time
        try:
            from ..tasks.cleanup import delete_share_task
            delete_share_task.apply_async((new_share.id,), eta=expires_at)
        except Exception as e:
            print(f"Warning: Could not schedule delete_share_task. Celery/Redis might be down. Error: {e}")
            
        # Generate QR Code pointing to the share page
        # The frontend will handle the "auto-download" logic if no password is set
        base_url = current_app.config.get('FRONTEND_URL', 'http://localhost:5173')
        share_url = f"{base_url}/s/{share_token}"
        qr = qrcode.QRCode(version=1, box_size=10, border=5)
        qr.add_data(share_url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        
        qr_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'qrcodes')
        os.makedirs(qr_dir, exist_ok=True)
        qr_filename = f"{share_token}.png"
        qr_path = os.path.join(qr_dir, qr_filename)
        img.save(qr_path)
        
        new_qr = QRCode(
            share_id=new_share.id,
            qr_data=share_url,
            image_path=os.path.join('qrcodes', qr_filename)
        )
        db.session.add(new_qr)
        db.session.commit()

        if is_e2ee and new_share.file:
            e2ee_flag_path = os.path.join(
                current_app.config['UPLOAD_FOLDER'],
                new_share.file.storage_path,
                'e2ee.flag',
            )
            os.makedirs(os.path.dirname(e2ee_flag_path), exist_ok=True)
            with open(e2ee_flag_path, 'w', encoding='utf-8') as ef:
                ef.write('1')

        return new_share

    @staticmethod
    def is_e2ee_share(share) -> bool:
        if not share or not share.file:
            return False
        if R2Service.is_r2_e2ee(share.file.storage_path):
            return True
        flag_path = os.path.join(
            current_app.config['UPLOAD_FOLDER'],
            share.file.storage_path,
            'e2ee.flag',
        )
        return os.path.exists(flag_path)

    @staticmethod
    def get_share_by_token(token):
        return FileShare.query.filter_by(share_token=token, is_active=True).first()

    @staticmethod
    def validate_password(share, password):
        if not share.password_hash:
            return True
        if not password:
            return False
        return bcrypt.checkpw(password.encode('utf-8'), share.password_hash.encode('utf-8'))

    @staticmethod
    def _unique_arcname(name: str, used: set[str]) -> str:
        safe = os.path.basename(name or 'file').strip() or 'file'
        if safe not in used:
            used.add(safe)
            return safe
        stem, ext = os.path.splitext(safe)
        counter = 1
        while True:
            candidate = f"{stem} ({counter}){ext}"
            if candidate not in used:
                used.add(candidate)
                return candidate
            counter += 1

    @staticmethod
    def create_bundle_share(file_ids, expires_in_minutes=10, password=None, max_downloads=None, is_e2ee=False):
        if not file_ids:
            return False, "No files provided"

        if len(file_ids) == 1:
            share = FileService.create_share(file_ids[0], expires_in_minutes, password, max_downloads, is_e2ee=is_e2ee)
            return True, share

        records = []
        for fid in file_ids:
            rec = db.session.get(File, fid)
            if not rec:
                return False, f"File {fid} not found"
            records.append(rec)

        bundle_id = str(uuid.uuid4())
        now = datetime.utcnow()
        relative_dir = os.path.join(
            now.strftime('%Y'),
            now.strftime('%m'),
            now.strftime('%d'),
            bundle_id,
        )
        bundle_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], relative_dir)
        os.makedirs(bundle_dir, exist_ok=True)
        zip_path = os.path.join(bundle_dir, "original_file")

        used_names: set[str] = set()
        manifest_items = []
        total_raw_bytes = 0

        with zipfile.ZipFile(zip_path, 'w', compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
            for idx, rec in enumerate(records):
                src_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], rec.storage_path)
                src_file = os.path.join(src_dir, "original_file")
                if not os.path.exists(src_file):
                    return False, f"Missing uploaded file for {rec.original_name}"
                arcname = FileService._unique_arcname(rec.original_name, used_names)
                zf.write(src_file, arcname=arcname)
                total_raw_bytes += rec.size_bytes or os.path.getsize(src_file)
                manifest_items.append({
                    'index': idx,
                    'name': arcname,
                    'size': rec.size_bytes or os.path.getsize(src_file),
                    'mime': rec.mime_type or 'application/octet-stream',
                })

        manifest_path = os.path.join(bundle_dir, "manifest.json")
        with open(manifest_path, 'w', encoding='utf-8') as mf:
            json.dump(manifest_items, mf)

        sha256_hash = hashlib.sha256()
        with open(zip_path, "rb") as f:
            for byte_block in iter(lambda: f.read(65536), b""):
                sha256_hash.update(byte_block)

        zip_size = os.path.getsize(zip_path)
        bundle_name = f"DropNote_{len(records)}_Files.zip"
        bundle_file = File(
            id=bundle_id,
            original_name=bundle_name,
            storage_path=relative_dir,
            mime_type='application/zip',
            size_bytes=zip_size,
            checksum_sha256=sha256_hash.hexdigest(),
        )
        db.session.add(bundle_file)

        # Clean up individual temporary file records and directories
        for rec in records:
            old_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], rec.storage_path)
            if os.path.exists(old_dir):
                shutil.rmtree(old_dir, ignore_errors=True)
            db.session.delete(rec)

        db.session.commit()

        share = FileService.create_share(bundle_id, expires_in_minutes, password, max_downloads, is_e2ee=is_e2ee)
        return True, share

    @staticmethod
    def get_bundle_manifest(share):
        if not share or not share.file:
            return None
        manifest_path = os.path.join(
            current_app.config['UPLOAD_FOLDER'],
            share.file.storage_path,
            'manifest.json',
        )
        if not os.path.exists(manifest_path):
            return None
        try:
            with open(manifest_path, 'r', encoding='utf-8') as mf:
                return json.load(mf)
        except Exception:
            return None

    @staticmethod
    def read_bundle_member(share, file_index: int):
        manifest = FileService.get_bundle_manifest(share)
        if not manifest:
            return None, None, None
        item = next((m for m in manifest if m.get('index') == file_index), None)
        if not item:
            return None, None, None
        zip_path = os.path.join(
            current_app.config['UPLOAD_FOLDER'],
            share.file.storage_path,
            'original_file',
        )
        if not os.path.exists(zip_path):
            return None, None, None
        zf = zipfile.ZipFile(zip_path, 'r')
        try:
            data = zf.read(item['name'])
            return data, item['name'], item.get('mime', 'application/octet-stream')
        finally:
            zf.close()

    @staticmethod
    def create_r2_file_record(
        original_name: str,
        size_bytes: int,
        mime_type: str | None,
        object_key: str,
        is_e2ee: bool = False,
        checksum_sha256: str | None = None,
    ):
        new_file = File(
            original_name=original_name,
            storage_path=R2Service.make_storage_path(object_key, is_e2ee=is_e2ee),
            size_bytes=size_bytes,
            mime_type=mime_type,
            checksum_sha256=checksum_sha256,
        )
        db.session.add(new_file)
        db.session.commit()
        return new_file

    @staticmethod
    def delete_physical_for_file(file_record, share_token: str | None = None):
        if not file_record:
            return
        if R2Service.is_r2_storage(file_record.storage_path):
            R2Service.delete_object(file_record.storage_path)
        else:
            base_path = os.path.join(current_app.config['UPLOAD_FOLDER'], file_record.storage_path)
            if os.path.exists(base_path):
                shutil.rmtree(base_path, ignore_errors=True)

        if share_token:
            qr_path = os.path.join(current_app.config['UPLOAD_FOLDER'], 'qrcodes', f"{share_token}.png")
            if os.path.exists(qr_path):
                try:
                    os.remove(qr_path)
                except OSError:
                    pass

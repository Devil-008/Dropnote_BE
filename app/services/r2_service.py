import math
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
import boto3
from botocore.config import Config as BotoConfig
from sqlalchemy import func
from .. import db
from ..core.config import Config
from ..models import AuditLog, File, FileShare


class R2Service:
    R2_PREFIX = 'r2:'
    R2_E2EE_PREFIX = 'r2e:'

    @staticmethod
    def is_r2_storage(storage_path: str | None) -> bool:
        if not storage_path:
            return False
        return storage_path.startswith(R2Service.R2_PREFIX) or storage_path.startswith(
            R2Service.R2_E2EE_PREFIX
        )

    @staticmethod
    def is_r2_e2ee(storage_path: str | None) -> bool:
        return bool(storage_path and storage_path.startswith(R2Service.R2_E2EE_PREFIX))

    @staticmethod
    def make_storage_path(object_key: str, is_e2ee: bool = False) -> str:
        prefix = R2Service.R2_E2EE_PREFIX if is_e2ee else R2Service.R2_PREFIX
        return f"{prefix}{object_key}"

    @staticmethod
    def extract_object_key(storage_path: str | None) -> str:
        if not storage_path:
            return ''
        if storage_path.startswith(R2Service.R2_E2EE_PREFIX):
            return storage_path[len(R2Service.R2_E2EE_PREFIX):]
        if storage_path.startswith(R2Service.R2_PREFIX):
            return storage_path[len(R2Service.R2_PREFIX):]
        return storage_path

    @staticmethod
    def is_configured() -> bool:
        return bool(
            Config.R2_ENABLED
            and Config.R2_ENDPOINT_URL
            and Config.R2_ACCESS_KEY_ID
            and Config.R2_SECRET_ACCESS_KEY
            and Config.R2_BUCKET_NAME
        )

    @staticmethod
    def _client():
        return boto3.client(
            's3',
            endpoint_url=Config.R2_ENDPOINT_URL,
            aws_access_key_id=Config.R2_ACCESS_KEY_ID,
            aws_secret_access_key=Config.R2_SECRET_ACCESS_KEY,
            region_name=Config.R2_REGION or 'auto',
            config=BotoConfig(signature_version='s3v4'),
        )

    @staticmethod
    def _month_key() -> str:
        return datetime.utcnow().strftime('%Y-%m')

    @classmethod
    def get_monthly_class_a_ops(cls) -> int:
        month = cls._month_key()
        if Config.REDIS_URL:
            try:
                import redis
                r = redis.from_url(Config.REDIS_URL, socket_connect_timeout=1)
                val = r.get(f"dropnote:r2:class_a:{month}")
                if val is not None:
                    return int(val)
            except Exception:
                pass

        # Fallback to DB AuditLog summation for current month
        month_start = datetime.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        logs = AuditLog.query.filter(
            AuditLog.action == 'R2_CLASS_A_OP',
            AuditLog.created_at >= month_start,
        ).all()
        total = 0
        for row in logs:
            if isinstance(row.details, dict):
                total += int(row.details.get('count', 1) or 1)
            else:
                total += 1
        return total

    @classmethod
    def increment_class_a_ops(cls, count: int = 1):
        if count <= 0:
            return
        month = cls._month_key()
        if Config.REDIS_URL:
            try:
                import redis
                r = redis.from_url(Config.REDIS_URL, socket_connect_timeout=1)
                key = f"dropnote:r2:class_a:{month}"
                new_val = r.incrby(key, count)
                if new_val == count:
                    r.expire(key, 45 * 86400)
                return
            except Exception:
                pass

        try:
            db.session.add(
                AuditLog(
                    action='R2_CLASS_A_OP',
                    resource_type='r2_quota',
                    resource_id=month,
                    details={'count': count},
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()

    @staticmethod
    def get_active_r2_bytes() -> int:
        now = datetime.utcnow()
        active_shares = (
            db.session.query(File.size_bytes)
            .join(FileShare, FileShare.file_id == File.id)
            .filter(
                FileShare.is_active == True,
                db.or_(FileShare.expires_at.is_(None), FileShare.expires_at >= now),
                db.or_(
                    File.storage_path.like(f"{R2Service.R2_PREFIX}%"),
                    File.storage_path.like(f"{R2Service.R2_E2EE_PREFIX}%"),
                ),
            )
            .all()
        )
        return sum(int(row[0] or 0) for row in active_shares)

    @classmethod
    def can_accept_upload(cls, size_bytes: int) -> tuple[bool, str]:
        if not cls.is_configured():
            return False, 'Cloudflare R2 high-capacity storage is not enabled on this server.'

        if size_bytes <= 0:
            return False, 'Invalid file size.'

        if size_bytes > Config.R2_MAX_FILE_BYTES:
            max_gb = round(Config.R2_MAX_FILE_BYTES / (1024 ** 3), 2)
            return False, f'File exceeds the {max_gb} GB cloud transfer limit.'

        active_bytes = cls.get_active_r2_bytes()
        if active_bytes + size_bytes > Config.R2_MAX_ACTIVE_BYTES:
            return (
                False,
                'High-capacity cloud vault is temporarily at free-tier capacity. Please try again in a few minutes after current 10-minute transfers expire.',
            )

        chunk_size = max(5 * 1024 * 1024, Config.R2_MULTIPART_CHUNK_BYTES)
        est_parts = max(1, math.ceil(size_bytes / chunk_size))
        est_ops = est_parts + 4  # init + sign parts + complete + delete
        monthly_ops = cls.get_monthly_class_a_ops()
        if monthly_ops + est_ops > Config.R2_MAX_MONTHLY_CLASS_A_OPS:
            return (
                False,
                'Monthly free-tier cloud request budget reached to guarantee $0 cost. Transfers under 1 GB remain available.',
            )

        return True, 'ok'

    @classmethod
    def create_multipart_upload(cls, object_key: str, content_type: str = 'application/octet-stream') -> str:
        client = cls._client()
        res = client.create_multipart_upload(
            Bucket=Config.R2_BUCKET_NAME,
            Key=object_key,
            ContentType=content_type or 'application/octet-stream',
        )
        cls.increment_class_a_ops(1)
        return res['UploadId']

    @classmethod
    def sign_upload_parts(cls, object_key: str, upload_id: str, part_numbers: list[int], expires_in: int = 900) -> list[dict]:
        client = cls._client()
        signed = []
        for pn in part_numbers:
            url = client.generate_presigned_url(
                'upload_part',
                Params={
                    'Bucket': Config.R2_BUCKET_NAME,
                    'Key': object_key,
                    'UploadId': upload_id,
                    'PartNumber': int(pn),
                },
                ExpiresIn=expires_in,
            )
            signed.append({'part_number': int(pn), 'url': url})
        cls.increment_class_a_ops(len(signed))
        return signed

    @classmethod
    def complete_multipart_upload(cls, object_key: str, upload_id: str, parts: list[dict]):
        client = cls._client()
        formatted = sorted(
            [{'PartNumber': int(p['part_number']), 'ETag': str(p['etag'])} for p in parts],
            key=lambda x: x['PartNumber'],
        )
        res = client.complete_multipart_upload(
            Bucket=Config.R2_BUCKET_NAME,
            Key=object_key,
            UploadId=upload_id,
            MultipartUpload={'Parts': formatted},
        )
        cls.increment_class_a_ops(1)
        return res

    @classmethod
    def abort_multipart_upload(cls, object_key: str, upload_id: str):
        if not cls.is_configured():
            return
        try:
            client = cls._client()
            client.abort_multipart_upload(
                Bucket=Config.R2_BUCKET_NAME,
                Key=object_key,
                UploadId=upload_id,
            )
            cls.increment_class_a_ops(1)
        except Exception:
            pass

    @classmethod
    def generate_download_url(cls, object_key: str, filename: str, expires_in: int = 300) -> str:
        client = cls._client()
        safe_name = (filename or 'download').replace('"', '')
        disposition = f"attachment; filename*=UTF-8''{quote(safe_name)}"
        return client.generate_presigned_url(
            'get_object',
            Params={
                'Bucket': Config.R2_BUCKET_NAME,
                'Key': object_key,
                'ResponseContentDisposition': disposition,
            },
            ExpiresIn=expires_in,
        )

    @classmethod
    def delete_object(cls, storage_path_or_key: str):
        if not cls.is_configured():
            return False
        key = cls.extract_object_key(storage_path_or_key)
        if not key:
            return False
        try:
            client = cls._client()
            client.delete_object(Bucket=Config.R2_BUCKET_NAME, Key=key)
            cls.increment_class_a_ops(1)
            return True
        except Exception:
            return False

    @classmethod
    def purge_bucket(
        cls,
        active_keys: set[str] | None = None,
        include_active: bool = False,
        multipart_max_age_minutes: int = 30,
    ) -> dict:
        if not cls.is_configured():
            return {'objects_deleted': 0, 'multiparts_aborted': 0, 'total': 0}

        client = cls._client()
        keep_keys = active_keys or set()
        objects_deleted = 0
        multiparts_aborted = 0

        # 1. List and delete objects (batch up to 1000 keys per DeleteObjects call)
        continuation = None
        while True:
            kwargs = {'Bucket': Config.R2_BUCKET_NAME, 'MaxKeys': 1000}
            if continuation:
                kwargs['ContinuationToken'] = continuation
            res = client.list_objects_v2(**kwargs)
            cls.increment_class_a_ops(1)

            to_delete = []
            for obj in res.get('Contents') or []:
                key = obj.get('Key')
                if not key:
                    continue
                if include_active or key not in keep_keys:
                    to_delete.append({'Key': key})

            for i in range(0, len(to_delete), 1000):
                batch = to_delete[i:i + 1000]
                client.delete_objects(
                    Bucket=Config.R2_BUCKET_NAME,
                    Delete={'Objects': batch, 'Quiet': True},
                )
                cls.increment_class_a_ops(1)
                objects_deleted += len(batch)

            if not res.get('IsTruncated'):
                break
            continuation = res.get('NextContinuationToken')

        # 2. Abort incomplete multipart uploads
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=multipart_max_age_minutes)
        key_marker = None
        upload_id_marker = None
        while True:
            mp_kwargs = {'Bucket': Config.R2_BUCKET_NAME, 'MaxUploads': 1000}
            if key_marker:
                mp_kwargs['KeyMarker'] = key_marker
            if upload_id_marker:
                mp_kwargs['UploadIdMarker'] = upload_id_marker
            mp_res = client.list_multipart_uploads(**mp_kwargs)
            cls.increment_class_a_ops(1)

            for up in mp_res.get('Uploads') or []:
                up_key = up.get('Key')
                up_id = up.get('UploadId')
                if not up_key or not up_id:
                    continue
                initiated = up.get('Initiated')
                should_abort = include_active
                if not should_abort:
                    if initiated is None:
                        should_abort = True
                    else:
                        if initiated.tzinfo is None:
                            initiated = initiated.replace(tzinfo=timezone.utc)
                        should_abort = initiated <= cutoff
                if should_abort:
                    try:
                        client.abort_multipart_upload(
                            Bucket=Config.R2_BUCKET_NAME,
                            Key=up_key,
                            UploadId=up_id,
                        )
                        cls.increment_class_a_ops(1)
                        multiparts_aborted += 1
                    except Exception:
                        pass

            if not mp_res.get('IsTruncated'):
                break
            key_marker = mp_res.get('NextKeyMarker')
            upload_id_marker = mp_res.get('NextUploadIdMarker')

        return {
            'objects_deleted': objects_deleted,
            'multiparts_aborted': multiparts_aborted,
            'total': objects_deleted + multiparts_aborted,
        }

    @classmethod
    def get_usage_telemetry(cls) -> dict:
        enabled = cls.is_configured()
        active_bytes = cls.get_active_r2_bytes() if enabled else 0
        monthly_ops = cls.get_monthly_class_a_ops() if enabled else 0
        return {
            'enabled': enabled,
            'bucket_name': Config.R2_BUCKET_NAME if enabled else None,
            'active_bytes': active_bytes,
            'max_active_bytes': Config.R2_MAX_ACTIVE_BYTES,
            'max_file_bytes': Config.R2_MAX_FILE_BYTES,
            'chunk_bytes': Config.R2_MULTIPART_CHUNK_BYTES,
            'monthly_class_a_ops': monthly_ops,
            'max_monthly_class_a_ops': Config.R2_MAX_MONTHLY_CLASS_A_OPS,
        }

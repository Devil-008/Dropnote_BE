import os
import hmac
import shutil
from datetime import datetime, timedelta
from flask import current_app
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from sqlalchemy import func, text
from .. import db, socketio
from ..core.config import Config
from ..models import File, FileShare, Note, DownloadLog, CleanupJob, AuditLog
from ..services.file_service import FileService
from ..services.note_service import NoteService
from ..services.r2_service import R2Service
from ..websockets.events import room_users, socket_sessions, screen_rooms, screen_sids


class AdminService:
    TOKEN_SALT = 'dropnote-admin-auth'
    TOKEN_MAX_AGE = 43200  # 12 hours

    @staticmethod
    def verify_credentials(email: str, password: str) -> bool:
        if not email or not password:
            return False
        expected_email = Config.ADMIN_EMAIL.strip().lower()
        provided_email = email.strip().lower()
        email_ok = hmac.compare_digest(provided_email, expected_email)
        pass_ok = hmac.compare_digest(password, Config.ADMIN_PASSWORD)
        return email_ok and pass_ok

    @staticmethod
    def generate_token(email: str) -> str:
        serializer = URLSafeTimedSerializer(current_app.config['SECRET_KEY'])
        return serializer.dumps({'email': email.strip().lower()}, salt=AdminService.TOKEN_SALT)

    @staticmethod
    def verify_token(token: str):
        if not token:
            return None
        serializer = URLSafeTimedSerializer(current_app.config['SECRET_KEY'])
        try:
            data = serializer.loads(
                token,
                salt=AdminService.TOKEN_SALT,
                max_age=AdminService.TOKEN_MAX_AGE,
            )
            return data
        except (BadSignature, SignatureExpired):
            return None

    @staticmethod
    def categorize_file(mime_type: str | None, filename: str | None) -> str:
        mime = (mime_type or '').lower()
        ext = os.path.splitext((filename or '').lower())[1]

        if mime.startswith('image/') or ext in {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.bmp', '.ico', '.raw'}:
            return 'images'
        if mime.startswith('video/') or mime.startswith('audio/') or ext in {'.mp4', '.mkv', '.mov', '.avi', '.webm', '.mp3', '.wav', '.flac', '.ogg'}:
            return 'video_audio'
        if (
            mime.startswith('text/')
            or 'pdf' in mime
            or 'document' in mime
            or 'word' in mime
            or 'sheet' in mime
            or 'presentation' in mime
            or ext in {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', '.txt', '.md', '.csv', '.json', '.xml'}
        ):
            return 'documents'
        return 'others'

    @staticmethod
    def _dir_size(path: str) -> tuple[int, int]:
        total_bytes = 0
        file_count = 0
        if not os.path.exists(path):
            return 0, 0
        for root, _, files in os.walk(path):
            for fname in files:
                fpath = os.path.join(root, fname)
                try:
                    total_bytes += os.path.getsize(fpath)
                    file_count += 1
                except OSError:
                    pass
        return total_bytes, file_count

    @staticmethod
    def get_storage_breakdown():
        upload_root = current_app.config['UPLOAD_FOLDER']
        os.makedirs(upload_root, exist_ok=True)
        qr_dir = os.path.join(upload_root, 'qrcodes')

        categories = {
            'documents': {'bytes': 0, 'count': 0},
            'images': {'bytes': 0, 'count': 0},
            'video_audio': {'bytes': 0, 'count': 0},
            'others': {'bytes': 0, 'count': 0},
        }

        all_files = File.query.all()
        known_rel_paths = set()
        local_tracked_bytes = 0
        for f in all_files:
            cat = AdminService.categorize_file(f.mime_type, f.original_name)
            if R2Service.is_r2_storage(f.storage_path):
                categories[cat]['bytes'] += int(f.size_bytes or 0)
                categories[cat]['count'] += 1
                continue
            known_rel_paths.add(os.path.normpath(f.storage_path))
            fpath = os.path.join(upload_root, f.storage_path)
            size_on_disk, _ = AdminService._dir_size(fpath)
            used_bytes = size_on_disk if size_on_disk > 0 else int(f.size_bytes or 0)
            categories[cat]['bytes'] += used_bytes
            categories[cat]['count'] += 1
            local_tracked_bytes += used_bytes

        total_disk_bytes, total_disk_files = AdminService._dir_size(upload_root)
        qr_bytes, qr_count = AdminService._dir_size(qr_dir)

        tracked_bytes = sum(c['bytes'] for c in categories.values())
        orphaned_bytes = max(0, total_disk_bytes - local_tracked_bytes - qr_bytes)

        # Disk partition stats
        try:
            usage = shutil.disk_usage(upload_root)
            disk_total = usage.total
            disk_used = usage.used
            disk_free = usage.free
        except OSError:
            disk_total = disk_used = disk_free = 0

        # Count orphan directories or leftover chunk files
        orphan_items = 0
        for root, dirs, files in os.walk(upload_root):
            rel = os.path.relpath(root, upload_root)
            if rel == '.' or rel == 'qrcodes' or rel.startswith('qrcodes' + os.sep):
                continue
            for fname in files:
                if fname.startswith('chunk_'):
                    orphan_items += 1
            # Leaf file UUID folder check (depth 4: YYYY/MM/DD/uuid)
            parts = rel.split(os.sep)
            if len(parts) == 4 and os.path.normpath(rel) not in known_rel_paths:
                orphan_items += 1

        return {
            'total_disk_bytes': total_disk_bytes,
            'total_disk_files': total_disk_files,
            'tracked_bytes': tracked_bytes,
            'qr_bytes': qr_bytes,
            'qr_count': qr_count,
            'orphaned_bytes': orphaned_bytes,
            'orphan_items': orphan_items,
            'categories': categories,
            'r2': R2Service.get_usage_telemetry(),
            'partition': {
                'total': disk_total,
                'used': disk_used,
                'free': disk_free,
            },
        }

    @staticmethod
    def get_system_health():
        db_ok = False
        try:
            db.session.execute(text('SELECT 1'))
            db_ok = True
        except Exception:
            db_ok = False

        redis_ok = False
        try:
            import redis
            r = redis.from_url(Config.REDIS_URL, socket_connect_timeout=1)
            redis_ok = bool(r.ping())
        except Exception:
            redis_ok = False

        active_screens = AdminService.list_screen_rooms()

        return {
            'database': 'online' if db_ok else 'offline',
            'redis': 'online' if redis_ok else 'offline',
            'active_socket_connections': len(socket_sessions),
            'active_note_rooms': len(room_users),
            'active_screen_rooms': len(active_screens),
            'active_screen_participants': sum(s['participant_count'] for s in active_screens),
        }

    @staticmethod
    def get_dashboard_stats():
        NoteService.purge_expired_notes()
        now = datetime.utcnow()
        shares = FileShare.query.all()
        notes = Note.query.filter(
            db.or_(Note.title.is_(None), Note.title != NoteService.BOARD_TITLE_MARKER)
        ).all()
        downloads = DownloadLog.query.all()

        active_shares = [s for s in shares if s.is_active and (not s.expires_at or s.expires_at >= now)]
        expired_shares = [s for s in shares if not s.is_active or (s.expires_at and s.expires_at < now)]

        total_uploaded_bytes = sum((s.file.size_bytes or 0) for s in shares if s.file)
        total_downloaded_bytes = sum(((s.file.size_bytes or 0) * (s.download_count or 0)) for s in shares if s.file)

        total_visits = AuditLog.query.filter_by(action='SITE_VISIT').count()
        unique_visitors = (
            db.session.query(func.count(func.distinct(AuditLog.resource_id)))
            .filter(AuditLog.action == 'SITE_VISIT', AuditLog.resource_id.isnot(None))
            .scalar()
            or 0
        )
        visits_24h = AuditLog.query.filter(
            AuditLog.action == 'SITE_VISIT',
            AuditLog.created_at >= now - timedelta(hours=24),
        ).count()

        # Build 24-hour traffic buckets (hourly)
        hourly_buckets = []
        base_hour = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=23)
        for offset in range(24):
            bucket_start = base_hour + timedelta(hours=offset)
            bucket_end = bucket_start + timedelta(hours=1)
            up_count = sum(
                1 for s in shares if s.created_at and bucket_start <= s.created_at < bucket_end
            )
            dl_count = sum(
                1 for d in downloads if d.downloaded_at and bucket_start <= d.downloaded_at < bucket_end
            )
            note_count = sum(
                1 for n in notes if n.created_at and bucket_start <= n.created_at < bucket_end
            )
            hourly_buckets.append({
                'label': bucket_start.strftime('%H:00'),
                'uploads': up_count,
                'downloads': dl_count,
                'notes': note_count,
            })

        screen_list = AdminService.list_screen_rooms()
        active_screen_rooms = len(screen_list)
        active_screen_viewers = sum(s['viewer_count'] for s in screen_list)
        active_screen_participants = sum(s['participant_count'] for s in screen_list)

        return {
            'traffic': {
                'total_shares': len(shares),
                'active_shares': len(active_shares),
                'expired_shares': len(expired_shares),
                'total_downloads': len(downloads),
                'total_notes': len(notes),
                'active_screen_rooms': active_screen_rooms,
                'active_screen_viewers': active_screen_viewers,
                'active_screen_participants': active_screen_participants,
                'total_visits': total_visits,
                'unique_visitors': unique_visitors,
                'visits_24h': visits_24h,
                'total_uploaded_bytes': total_uploaded_bytes,
                'total_downloaded_bytes': total_downloaded_bytes,
                'hourly_series': hourly_buckets,
            },
            'storage': AdminService.get_storage_breakdown(),
            'health': AdminService.get_system_health(),
        }

    @staticmethod
    def list_shares(search: str = ''):
        now = datetime.utcnow()
        query = FileShare.query.join(File).order_by(FileShare.created_at.desc())
        if search:
            like = f"%{search.strip()}%"
            query = query.filter(
                db.or_(
                    File.original_name.ilike(like),
                    FileShare.share_token.ilike(like),
                )
            )
        rows = query.limit(100).all()
        result = []
        for s in rows:
            is_expired = (not s.is_active) or (s.expires_at is not None and s.expires_at < now)
            result.append({
                'id': s.id,
                'file_id': s.file_id,
                'name': s.file.original_name if s.file else 'Unknown',
                'size_bytes': s.file.size_bytes if s.file else 0,
                'mime_type': s.file.mime_type if s.file else '',
                'category': AdminService.categorize_file(s.file.mime_type if s.file else '', s.file.original_name if s.file else ''),
                'share_token': s.share_token,
                'download_count': s.download_count or 0,
                'max_downloads': s.max_downloads,
                'requires_password': s.password_hash is not None,
                'status': 'expired' if is_expired else 'active',
                'created_at': s.created_at.isoformat() if s.created_at else None,
                'expires_at': s.expires_at.isoformat() if s.expires_at else None,
            })
        return result

    @staticmethod
    def force_delete_share(share_id: str, ip_address: str | None = None):
        share = db.session.get(FileShare, share_id)
        if not share:
            return False, 'Share not found'

        file_record = share.file
        file_name = file_record.original_name if file_record else share.share_token
        upload_root = current_app.config['UPLOAD_FOLDER']

        if file_record:
            FileService.delete_physical_for_file(file_record, share.share_token)
            db.session.delete(file_record)
        else:
            qr_path = os.path.join(upload_root, 'qrcodes', f"{share.share_token}.png")
            if os.path.exists(qr_path):
                try:
                    os.remove(qr_path)
                except OSError:
                    pass
            db.session.delete(share)

        db.session.add(
            AuditLog(
                action='ADMIN_DELETE_SHARE',
                resource_type='file_share',
                resource_id=share_id,
                details={'name': file_name, 'token': share.share_token},
                ip_address=ip_address,
            )
        )
        db.session.commit()
        return True, f'Deleted {file_name}'

    @staticmethod
    def list_notes(search: str = ''):
        NoteService.purge_expired_notes()
        query = Note.query.filter(
            db.or_(Note.title.is_(None), Note.title != NoteService.BOARD_TITLE_MARKER)
        ).order_by(Note.updated_at.desc())
        if search:
            like = f"%{search.strip()}%"
            query = query.filter(Note.share_token.ilike(like))
        rows = query.limit(100).all()
        result = []
        for n in rows:
            online_count = len(room_users.get(n.share_token, {}))
            content_str = ''
            if isinstance(n.content, dict):
                content_str = n.content.get('html', '') or ''
            elif isinstance(n.content, str):
                content_str = n.content
            result.append({
                'id': n.id,
                'token': n.share_token,
                'online_users': online_count,
                'content_length': len(content_str),
                'created_at': NoteService.utc_iso(n.created_at),
                'updated_at': NoteService.utc_iso(n.updated_at),
                'expires_at': NoteService.utc_iso(n.expires_at),
            })
        return result

    @staticmethod
    def force_delete_note(token: str, ip_address: str | None = None):
        success = NoteService.delete_note(token)
        if not success:
            return False, 'Note not found'

        try:
            socketio.emit('note_deleted_broadcast', {'token': token}, room=token)
        except Exception:
            pass

        db.session.add(
            AuditLog(
                action='ADMIN_DELETE_NOTE',
                resource_type='note',
                resource_id=token,
                details={'token': token},
                ip_address=ip_address,
            )
        )
        db.session.commit()
        return True, f'Deleted note {token}'

    @staticmethod
    def list_screen_rooms(search: str = ''):
        needle = search.strip().lower()
        result = []
        for token, room in list(screen_rooms.items()):
            if not room.get('presenter_sid'):
                continue
            if needle and needle not in token.lower():
                continue
            viewers_count = len(room.get('viewers', set()))
            result.append({
                'token': token,
                'has_presenter': True,
                'viewer_count': viewers_count,
                'participant_count': 1 + viewers_count,
                'allow_viewer_draw': bool(room.get('allow_viewer_draw', False)),
                'annotation_count': len(room.get('annotations', [])),
                'chat_count': len(room.get('messages', [])),
                'started_at': room.get('started_at'),
            })
        result.sort(key=lambda item: item.get('started_at') or '', reverse=True)
        return result

    @staticmethod
    def force_stop_screen_room(token: str, ip_address: str | None = None):
        room = screen_rooms.get(token)
        if not room:
            return False, 'Screen share room not found'

        try:
            socketio.emit(
                'screen_ended',
                {'reason': 'Screen share ended by administrator'},
                room=f"screen:{token}",
            )
        except Exception:
            pass

        presenter_sid = room.get('presenter_sid')
        if presenter_sid:
            screen_sids.pop(presenter_sid, None)
        for v_sid in list(room.get('viewers', set())):
            screen_sids.pop(v_sid, None)
        screen_rooms.pop(token, None)

        db.session.add(
            AuditLog(
                action='ADMIN_STOP_SCREEN',
                resource_type='screen_share',
                resource_id=token,
                ip_address=ip_address,
            )
        )
        db.session.commit()
        return True, f'Stopped screen share {token}'

    @staticmethod
    def clean_storage(mode: str, ip_address: str | None = None):
        now = datetime.utcnow()
        upload_root = current_app.config['UPLOAD_FOLDER']
        os.makedirs(upload_root, exist_ok=True)
        qr_dir = os.path.join(upload_root, 'qrcodes')
        os.makedirs(qr_dir, exist_ok=True)

        job = CleanupJob(job_type=f'admin_clean_{mode}', status='RUNNING', started_at=now)
        db.session.add(job)
        db.session.commit()

        items_processed = 0
        try:
            if mode == 'expired':
                expired_shares = FileShare.query.filter(
                    db.or_(FileShare.expires_at < now, FileShare.is_active == False)
                ).all()
                for share in expired_shares:
                    file_record = share.file
                    if file_record:
                        FileService.delete_physical_for_file(file_record, share.share_token)
                        db.session.delete(file_record)
                    else:
                        db.session.delete(share)
                    items_processed += 1

                expired_notes = NoteService.purge_expired_notes()
                items_processed += len(expired_notes)

            elif mode == 'orphans':
                known_rel_paths = {os.path.normpath(f.storage_path) for f in File.query.all()}
                known_tokens = {s.share_token for s in FileShare.query.all()}

                # Remove orphan file directories or leftover chunk files
                for root, dirs, files in os.walk(upload_root, topdown=False):
                    rel = os.path.relpath(root, upload_root)
                    if rel == '.' or rel == 'qrcodes' or rel.startswith('qrcodes' + os.sep):
                        continue
                    parts = rel.split(os.sep)
                    if len(parts) == 4 and os.path.normpath(rel) not in known_rel_paths:
                        shutil.rmtree(root, ignore_errors=True)
                        items_processed += 1
                    else:
                        for fname in files:
                            if fname.startswith('chunk_'):
                                try:
                                    os.remove(os.path.join(root, fname))
                                    items_processed += 1
                                except OSError:
                                    pass
                        # Clean empty date directories
                        if not os.listdir(root):
                            try:
                                os.rmdir(root)
                            except OSError:
                                pass

                # Remove orphan QR PNGs
                for fname in os.listdir(qr_dir):
                    if fname.endswith('.png'):
                        tok = fname[:-4]
                        if tok not in known_tokens:
                            try:
                                os.remove(os.path.join(qr_dir, fname))
                                items_processed += 1
                            except OSError:
                                pass

            elif mode == 'all':
                files = File.query.all()
                items_processed = len(files)
                for f in files:
                    if R2Service.is_r2_storage(f.storage_path):
                        R2Service.delete_object(f.storage_path)
                    db.session.delete(f)
                db.session.flush()

                # Wipe physical storage directories safely
                for entry in os.listdir(upload_root):
                    entry_path = os.path.join(upload_root, entry)
                    if os.path.isdir(entry_path):
                        shutil.rmtree(entry_path, ignore_errors=True)
                    else:
                        try:
                            os.remove(entry_path)
                        except OSError:
                            pass
                os.makedirs(qr_dir, exist_ok=True)
            elif mode == 'r2_orphans':
                if not R2Service.is_configured():
                    raise ValueError('Cloudflare R2 storage is not enabled on this server.')
                active_shares = (
                    FileShare.query.join(File, FileShare.file_id == File.id)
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
                active_keys = {
                    R2Service.extract_object_key(s.file.storage_path)
                    for s in active_shares
                    if s.file
                }
                purge_res = R2Service.purge_bucket(
                    active_keys=active_keys,
                    include_active=False,
                    multipart_max_age_minutes=30,
                )
                items_processed = purge_res['total']

            elif mode == 'r2_all':
                if not R2Service.is_configured():
                    raise ValueError('Cloudflare R2 storage is not enabled on this server.')
                purge_res = R2Service.purge_bucket(active_keys=set(), include_active=True)
                r2_files = File.query.filter(
                    db.or_(
                        File.storage_path.like(f"{R2Service.R2_PREFIX}%"),
                        File.storage_path.like(f"{R2Service.R2_E2EE_PREFIX}%"),
                    )
                ).all()
                for f in r2_files:
                    for s in f.shares:
                        qr_path = os.path.join(qr_dir, f"{s.share_token}.png")
                        if os.path.exists(qr_path):
                            try:
                                os.remove(qr_path)
                            except OSError:
                                pass
                    db.session.delete(f)
                items_processed = purge_res['total']
            else:
                raise ValueError(f'Unsupported cleanup mode: {mode}')

            job.status = 'COMPLETED'
            job.items_processed = items_processed
            job.finished_at = datetime.utcnow()

            db.session.add(
                AuditLog(
                    action=f'ADMIN_STORAGE_CLEAN_{mode.upper()}',
                    resource_type='storage',
                    resource_id=mode,
                    details={'items_processed': items_processed},
                    ip_address=ip_address,
                )
            )
            db.session.commit()
            return True, items_processed
        except Exception as exc:
            job.status = 'FAILED'
            job.error_message = str(exc)
            job.finished_at = datetime.utcnow()
            db.session.commit()
            return False, str(exc)

    @staticmethod
    def get_logs():
        downloads = (
            DownloadLog.query.order_by(DownloadLog.downloaded_at.desc()).limit(40).all()
        )
        jobs = (
            CleanupJob.query.order_by(CleanupJob.started_at.desc()).limit(25).all()
        )
        audits = (
            AuditLog.query.filter(AuditLog.action != 'SITE_VISIT')
            .order_by(AuditLog.created_at.desc())
            .limit(40)
            .all()
        )

        return {
            'downloads': [
                {
                    'id': d.id,
                    'share_id': d.share_id,
                    'share_token': d.share.share_token if d.share else None,
                    'file_name': d.share.file.original_name if d.share and d.share.file else 'Deleted file',
                    'ip_address': d.ip_address,
                    'user_agent': d.user_agent,
                    'downloaded_at': d.downloaded_at.isoformat() if d.downloaded_at else None,
                }
                for d in downloads
            ],
            'cleanup_jobs': [
                {
                    'id': j.id,
                    'job_type': j.job_type,
                    'status': j.status,
                    'items_processed': j.items_processed,
                    'started_at': j.started_at.isoformat() if j.started_at else None,
                    'finished_at': j.finished_at.isoformat() if j.finished_at else None,
                    'error_message': j.error_message,
                }
                for j in jobs
            ],
            'audits': [
                {
                    'id': a.id,
                    'action': a.action,
                    'resource_type': a.resource_type,
                    'resource_id': a.resource_id,
                    'details': a.details,
                    'ip_address': a.ip_address,
                    'created_at': a.created_at.isoformat() if a.created_at else None,
                }
                for a in audits
            ],
        }

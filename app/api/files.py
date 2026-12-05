from flask import Blueprint, request, jsonify, send_from_directory, Response, current_app
from urllib.parse import quote
from ..core.config import Config
from ..services.file_service import FileService
from ..services.r2_service import R2Service
from ..models import DownloadLog
from .. import db, socketio
from datetime import datetime, timedelta
import io
import os
import uuid

files_bp = Blueprint('files', __name__)

@files_bp.route('/upload/init', methods=['POST'])
def init_upload():
    data = request.json
    name = data.get('name')
    size = data.get('size')
    mime = data.get('mime')
    
    if not name or not size:
        return jsonify({"error": "Missing name or size"}), 400
        
    file_record = FileService.initialize_upload(name, size, mime)
    return jsonify({
        "file_id": file_record.id,
        "upload_url": f"/api/files/upload/chunk/{file_record.id}"
    }), 201

@files_bp.route('/upload/chunk/<file_id>', methods=['POST'])
def upload_chunk(file_id):
    chunk_index = request.args.get('index', type=int)
    chunk_data = request.data
    
    if chunk_index is None:
        return jsonify({"error": "Missing chunk index"}), 400
        
    success, message = FileService.save_chunk(file_id, chunk_index, chunk_data)
    if not success:
        return jsonify({"error": message}), 404
        
    return jsonify({"message": message}), 200

@files_bp.route('/upload/finalize/<file_id>', methods=['POST'])
def finalize_upload(file_id):
    data = request.json
    total_chunks = data.get('total_chunks')
    password = data.get('password')
    expires_in = data.get('expires_in', 10) # Default to 10 minutes
    max_downloads = data.get('max_downloads')
    is_e2ee = bool(data.get('is_e2ee', False))
    
    if total_chunks is None:
        return jsonify({"error": "Missing total chunks"}), 400
        
    success, result = FileService.finalize_upload(file_id, total_chunks)
    if not success:
        return jsonify({"error": result}), 400
        
    share = FileService.create_share(file_id, expires_in, password, max_downloads, is_e2ee=is_e2ee)
    
    return jsonify({
        "share_token": share.share_token,
        "share_url": f"/s/{share.share_token}",
        "expires_at": share.expires_at.isoformat(),
        "is_e2ee": is_e2ee,
    }), 200


@files_bp.route('/upload/finalize-bundle', methods=['POST'])
def finalize_bundle():
    data = request.json or {}
    items = data.get('items')
    file_ids = data.get('file_ids') or []
    password = data.get('password')
    expires_in = data.get('expires_in', 10)
    max_downloads = data.get('max_downloads')
    is_e2ee = bool(data.get('is_e2ee', False))

    if isinstance(items, list) and len(items) > 0:
        assembled_ids = []
        for item in items:
            fid = item.get('file_id')
            total_chunks = item.get('total_chunks')
            if not fid or total_chunks is None:
                return jsonify({"error": "Invalid item in bundle"}), 400
            ok, res = FileService.finalize_upload(fid, total_chunks)
            if not ok:
                return jsonify({"error": res}), 400
            assembled_ids.append(fid)
        file_ids = assembled_ids

    if not isinstance(file_ids, list) or len(file_ids) == 0:
        return jsonify({"error": "Missing files for bundle"}), 400

    success, result = FileService.create_bundle_share(
        file_ids, expires_in, password, max_downloads, is_e2ee=is_e2ee
    )
    if not success:
        return jsonify({"error": result}), 400

    share = result
    return jsonify({
        "share_token": share.share_token,
        "share_url": f"/s/{share.share_token}",
        "expires_at": share.expires_at.isoformat(),
        "is_e2ee": is_e2ee,
    }), 200

@files_bp.route('/info/<token>', methods=['GET'])
def get_share_info(token):
    share = FileService.get_share_by_token(token)
    if not share:
        return jsonify({"error": "Share not found"}), 404

    manifest = FileService.get_bundle_manifest(share)
    is_r2 = R2Service.is_r2_storage(share.file.storage_path)
    return jsonify({
        "name": share.file.original_name,
        "size": share.file.size_bytes,
        "expires_at": share.expires_at.isoformat(),
        "requires_password": share.password_hash is not None,
        "is_e2ee": FileService.is_e2ee_share(share),
        "storage_provider": "r2" if is_r2 else "local",
        "download_count": share.download_count,
        "is_bundle": manifest is not None,
        "file_count": len(manifest) if manifest else 1,
        "files": manifest or [],
    }), 200

@files_bp.route('/download/<token>', methods=['POST'])
def download_file(token):
    data = request.json or {}
    password = data.get('password')
    file_index = data.get('file_index')
    
    share = FileService.get_share_by_token(token)
    if not share:
        return jsonify({"error": "Share not found"}), 404
        
    if not FileService.validate_password(share, password):
        return jsonify({"error": "Invalid password"}), 401
        
    # Log download & extend active transfer grace window so a download started near the
    # 10-minute mark is never killed mid-transfer.
    is_r2 = R2Service.is_r2_storage(share.file.storage_path)
    grace_minutes = 15 if is_r2 else 10
    grace_deadline = datetime.utcnow() + timedelta(minutes=grace_minutes)
    if not share.expires_at or share.expires_at < grace_deadline:
        share.expires_at = grace_deadline

    log = DownloadLog(
        share_id=share.id,
        ip_address=request.remote_addr,
        user_agent=request.user_agent.string
    )
    share.download_count += 1
    db.session.add(log)
    db.session.commit()

    def _emit_share_status(
        event_name: str,
        downloaded_name: str,
        is_bundle_item: bool,
        dl_count: int,
        dl_token: str = token,
    ):
        try:
            socketio.emit(
                event_name,
                {
                    'token': dl_token,
                    'file_name': downloaded_name,
                    'download_count': dl_count,
                    'is_bundle_item': is_bundle_item,
                    'downloaded_at': datetime.utcnow().isoformat() + 'Z',
                },
                room=f"share:{dl_token}",
            )
        except Exception as e:
            print(f"Warning: Could not emit {event_name} event: {e}")

    dl_count_snapshot = int(share.download_count or 1)
    dl_share_id = share.id
    dl_original_name = share.file.original_name
    app_obj = current_app._get_current_object()

    # Individual member download from a multi-file bundle
    if file_index is not None:
        try:
            idx = int(file_index)
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid file_index"}), 400

        member_bytes, member_name, member_mime = FileService.read_bundle_member(share, idx)
        if member_bytes is None:
            return jsonify({"error": "File not found in bundle"}), 404

        _emit_share_status('share_download_started', member_name, True, dl_count_snapshot)
        safe_member_name = (member_name or 'download').replace('"', '')
        member_len = len(member_bytes)

        def generate_member():
            completed = False
            try:
                chunk_sz = 256 * 1024
                for off in range(0, member_len, chunk_sz):
                    yield member_bytes[off:off + chunk_sz]
                completed = True
            finally:
                if completed:
                    with app_obj.app_context():
                        _emit_share_status('share_downloaded', member_name, True, dl_count_snapshot)

        return Response(
            generate_member(),
            mimetype=member_mime or 'application/octet-stream',
            headers={
                'Content-Length': str(member_len),
                'Content-Disposition': f"attachment; filename*=UTF-8''{quote(safe_member_name)}",
            },
        )

    _emit_share_status('share_download_started', dl_original_name, False, dl_count_snapshot)

    if is_r2:
        obj_key = R2Service.extract_object_key(share.file.storage_path)
        presigned_url = R2Service.generate_download_url(
            obj_key,
            dl_original_name,
            expires_in=900,
        )
        try:
            from ..tasks.cleanup import delete_share_task
            # Fallback auto-wipe 15 minutes after download starts (deleted in 10s once confirmed complete)
            delete_share_task.apply_async((dl_share_id,), countdown=900)
        except Exception as e:
            print(f"Warning: Could not schedule R2 delete_share_task: {e}")

        return jsonify({
            "direct_r2": True,
            "download_url": presigned_url,
            "file_name": dl_original_name,
            "size": share.file.size_bytes,
            "is_e2ee": FileService.is_e2ee_share(share),
        }), 200

    file_path = os.path.join(
        current_app.config['UPLOAD_FOLDER'], share.file.storage_path, "original_file"
    )
    if not os.path.exists(file_path):
        return jsonify({"error": "File payload missing from storage"}), 404

    file_len = os.path.getsize(file_path)
    safe_dl_name = (dl_original_name or 'download').replace('"', '')
    dl_mime = share.file.mime_type or 'application/octet-stream'

    def generate_local():
        completed = False
        try:
            with open(file_path, 'rb') as f:
                while True:
                    chunk = f.read(256 * 1024)
                    if not chunk:
                        break
                    yield chunk
            completed = True
        finally:
            if completed:
                with app_obj.app_context():
                    _emit_share_status('share_downloaded', dl_original_name, False, dl_count_snapshot)
                    try:
                        from ..tasks.cleanup import delete_share_task
                        delete_share_task.apply_async((dl_share_id,), kwargs={'force': True}, countdown=5)
                    except Exception as e:
                        print(f"Warning: Could not schedule delete_share_task after download. Celery/Redis might be down. Error: {e}")

    return Response(
        generate_local(),
        mimetype=dl_mime,
        headers={
            'Content-Length': str(file_len),
            'Content-Disposition': f"attachment; filename*=UTF-8''{quote(safe_dl_name)}",
        },
    )


@files_bp.route('/r2/download-complete/<token>', methods=['POST'])
def r2_confirm_downloaded(token):
    share = FileService.get_share_by_token(token)
    if not share:
        return jsonify({"ok": True}), 200

    dl_count_snapshot = int(share.download_count or 1)
    dl_original_name = share.file.original_name if share.file else 'file'
    try:
        socketio.emit(
            'share_downloaded',
            {
                'token': token,
                'file_name': dl_original_name,
                'download_count': dl_count_snapshot,
                'is_bundle_item': False,
                'downloaded_at': datetime.utcnow().isoformat() + 'Z',
            },
            room=f"share:{token}",
        )
    except Exception as e:
        print(f"Warning: Could not emit R2 share_downloaded event: {e}")

    try:
        from ..tasks.cleanup import delete_share_task
        delete_share_task.apply_async((share.id,), kwargs={'force': True}, countdown=10)
    except Exception as e:
        print(f"Warning: Could not schedule R2 cleanup after confirm: {e}")

    return jsonify({"ok": True}), 200

@files_bp.route('/qrcodes/<filename>', methods=['GET'])
def get_qrcode(filename):
    qr_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'qrcodes')
    return send_from_directory(qr_dir, filename)


# =========================================================
# Cloudflare R2 Direct >1 GB Multipart Endpoints ($0 Guarded)
# =========================================================

@files_bp.route('/r2/config', methods=['GET'])
def r2_config():
    return jsonify(R2Service.get_usage_telemetry()), 200


@files_bp.route('/r2/init', methods=['POST'])
def r2_init_upload():
    data = request.get_json(silent=True) or {}
    name = str(data.get('name') or '').strip()
    size = data.get('size')
    mime = str(data.get('mime') or 'application/octet-stream').strip()

    try:
        size_bytes = int(size)
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid file size"}), 400

    if not name:
        return jsonify({"error": "Missing file name"}), 400

    ok, reason = R2Service.can_accept_upload(size_bytes)
    if not ok:
        status_code = 400 if size_bytes > Config.R2_MAX_FILE_BYTES else 503
        return jsonify({"error": reason}), status_code

    now = datetime.utcnow()
    safe_name = os.path.basename(name).replace(' ', '_')[:120] or 'file.bin'
    object_key = f"{now.strftime('%Y/%m/%d')}/{uuid.uuid4()}/{safe_name}"

    try:
        upload_id = R2Service.create_multipart_upload(object_key, mime)
    except Exception as exc:
        return jsonify({"error": f"Failed to initialize cloud upload: {str(exc)}"}), 502

    return jsonify({
        "object_key": object_key,
        "upload_id": upload_id,
        "chunk_bytes": max(5 * 1024 * 1024, Config.R2_MULTIPART_CHUNK_BYTES),
    }), 201


@files_bp.route('/r2/sign-parts', methods=['POST'])
def r2_sign_parts():
    data = request.get_json(silent=True) or {}
    object_key = str(data.get('object_key') or '').strip()
    upload_id = str(data.get('upload_id') or '').strip()
    part_numbers = data.get('part_numbers') or []

    if not object_key or not upload_id or not isinstance(part_numbers, list) or len(part_numbers) == 0:
        return jsonify({"error": "Missing object_key, upload_id, or part_numbers"}), 400

    if len(part_numbers) > 100:
        return jsonify({"error": "Sign at most 100 parts per batch"}), 400

    monthly_ops = R2Service.get_monthly_class_a_ops()
    if monthly_ops + len(part_numbers) > Config.R2_MAX_MONTHLY_CLASS_A_OPS:
        return jsonify({"error": "Monthly R2 free-tier request cap reached ($0 protection)."}), 503

    try:
        signed = R2Service.sign_upload_parts(object_key, upload_id, part_numbers)
        return jsonify({"parts": signed}), 200
    except Exception as exc:
        return jsonify({"error": f"Failed to sign upload parts: {str(exc)}"}), 502


@files_bp.route('/r2/complete', methods=['POST'])
def r2_complete_upload():
    data = request.get_json(silent=True) or {}
    object_key = str(data.get('object_key') or '').strip()
    upload_id = str(data.get('upload_id') or '').strip()
    parts = data.get('parts') or []
    name = str(data.get('name') or '').strip()
    mime = str(data.get('mime') or 'application/octet-stream').strip()
    password = data.get('password')
    expires_in = int(data.get('expires_in') or 10)
    max_downloads = data.get('max_downloads')
    is_e2ee = bool(data.get('is_e2ee', False))

    try:
        size_bytes = int(data.get('size') or 0)
    except (TypeError, ValueError):
        size_bytes = 0

    if not object_key or not upload_id or not name or size_bytes <= 0 or not isinstance(parts, list) or len(parts) == 0:
        return jsonify({"error": "Missing completion fields"}), 400

    try:
        R2Service.complete_multipart_upload(object_key, upload_id, parts)
        file_record = FileService.create_r2_file_record(
            original_name=name,
            size_bytes=size_bytes,
            mime_type=mime,
            object_key=object_key,
            is_e2ee=is_e2ee,
        )
        share = FileService.create_share(
            file_record.id,
            expires_in_minutes=expires_in,
            password=password,
            max_downloads=max_downloads,
            is_e2ee=False,  # E2EE encoded via 'r2e:' prefix in storage_path without creating local dir
        )
        return jsonify({
            "share_token": share.share_token,
            "share_url": f"/s/{share.share_token}",
            "expires_at": share.expires_at.isoformat(),
            "is_e2ee": is_e2ee,
            "storage_provider": "r2",
        }), 200
    except Exception as exc:
        R2Service.abort_multipart_upload(object_key, upload_id)
        return jsonify({"error": f"Failed to finalize cloud upload: {str(exc)}"}), 502


@files_bp.route('/r2/abort', methods=['POST'])
def r2_abort_upload():
    data = request.get_json(silent=True) or {}
    object_key = str(data.get('object_key') or '').strip()
    upload_id = str(data.get('upload_id') or '').strip()
    if object_key and upload_id:
        R2Service.abort_multipart_upload(object_key, upload_id)
    return jsonify({"aborted": True}), 200

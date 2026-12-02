from flask import Blueprint, request, jsonify, send_from_directory, send_file, current_app
from ..services.file_service import FileService
from ..models import DownloadLog
from .. import db, socketio
from datetime import datetime
import io
import os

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
    return jsonify({
        "name": share.file.original_name,
        "size": share.file.size_bytes,
        "expires_at": share.expires_at.isoformat(),
        "requires_password": share.password_hash is not None,
        "is_e2ee": FileService.is_e2ee_share(share),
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
        
    # Log download
    log = DownloadLog(
        share_id=share.id,
        ip_address=request.remote_addr,
        user_agent=request.user_agent.string
    )
    share.download_count += 1
    db.session.add(log)
    db.session.commit()

    def _notify_sender(downloaded_name: str, is_bundle_item: bool):
        try:
            socketio.emit(
                'share_downloaded',
                {
                    'token': token,
                    'file_name': downloaded_name,
                    'download_count': share.download_count,
                    'is_bundle_item': is_bundle_item,
                    'downloaded_at': datetime.utcnow().isoformat() + 'Z',
                },
                room=f"share:{token}",
            )
        except Exception as e:
            print(f"Warning: Could not emit share_downloaded event: {e}")

    # Individual member download from a multi-file bundle
    if file_index is not None:
        try:
            idx = int(file_index)
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid file_index"}), 400

        member_bytes, member_name, member_mime = FileService.read_bundle_member(share, idx)
        if member_bytes is None:
            return jsonify({"error": "File not found in bundle"}), 404

        _notify_sender(member_name, True)
        return send_file(
            io.BytesIO(member_bytes),
            mimetype=member_mime,
            as_attachment=True,
            download_name=member_name,
        )

    _notify_sender(share.file.original_name, False)
    
    directory = os.path.join(current_app.config['UPLOAD_FOLDER'], share.file.storage_path)
    response = send_from_directory(
        directory, 
        "original_file", 
        as_attachment=True, 
        download_name=share.file.original_name
    )
    
    @response.call_on_close
    def schedule_deletion():
        try:
            from ..tasks.cleanup import delete_share_task
            # Queue task with a short delay to ensure file locks are released by the OS
            delete_share_task.apply_async((share.id,), countdown=5)
        except Exception as e:
            print(f"Warning: Could not schedule delete_share_task after download. Celery/Redis might be down. Error: {e}")
            
    return response

@files_bp.route('/qrcodes/<filename>', methods=['GET'])
def get_qrcode(filename):
    qr_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'qrcodes')
    return send_from_directory(qr_dir, filename)

from functools import wraps
from flask import Blueprint, request, jsonify
from ..services.admin_service import AdminService

admin_bp = Blueprint('admin', __name__)


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        auth_header = request.headers.get('Authorization', '')
        if not auth_header.startswith('Bearer '):
            return jsonify({'error': 'Unauthorized'}), 401
        token = auth_header.split(' ', 1)[1].strip()
        payload = AdminService.verify_token(token)
        if not payload:
            return jsonify({'error': 'Invalid or expired admin session'}), 401
        return fn(*args, **kwargs)

    return wrapper


@admin_bp.route('/auth', methods=['POST'])
def login():
    data = request.json or {}
    email = data.get('email', '')
    password = data.get('password', '')

    if not AdminService.verify_credentials(email, password):
        return jsonify({'error': 'Invalid email or password'}), 401

    token = AdminService.generate_token(email)
    return jsonify({
        'token': token,
        'email': email.strip().lower(),
    }), 200


@admin_bp.route('/dashboard', methods=['GET'])
@admin_required
def dashboard():
    stats = AdminService.get_dashboard_stats()
    return jsonify(stats), 200


@admin_bp.route('/shares', methods=['GET'])
@admin_required
def list_shares():
    search = request.args.get('search', '')
    return jsonify({'shares': AdminService.list_shares(search)}), 200


@admin_bp.route('/shares/<share_id>', methods=['DELETE'])
@admin_required
def delete_share(share_id):
    ok, msg = AdminService.force_delete_share(share_id, ip_address=request.remote_addr)
    if not ok:
        return jsonify({'error': msg}), 404
    return jsonify({'message': msg}), 200


@admin_bp.route('/notes', methods=['GET'])
@admin_required
def list_notes():
    search = request.args.get('search', '')
    return jsonify({'notes': AdminService.list_notes(search)}), 200


@admin_bp.route('/notes/<token>', methods=['DELETE'])
@admin_required
def delete_note(token):
    ok, msg = AdminService.force_delete_note(token, ip_address=request.remote_addr)
    if not ok:
        return jsonify({'error': msg}), 404
    return jsonify({'message': msg}), 200


@admin_bp.route('/screens', methods=['GET'])
@admin_required
def list_screens():
    search = request.args.get('search', '')
    return jsonify({'screens': AdminService.list_screen_rooms(search)}), 200


@admin_bp.route('/screens/<token>', methods=['DELETE'])
@admin_required
def stop_screen(token):
    ok, msg = AdminService.force_stop_screen_room(token, ip_address=request.remote_addr)
    if not ok:
        return jsonify({'error': msg}), 404
    return jsonify({'message': msg}), 200


@admin_bp.route('/storage/clean', methods=['POST'])
@admin_required
def clean_storage():
    data = request.json or {}
    mode = data.get('mode', 'expired')
    if mode not in ('expired', 'orphans', 'all', 'r2_orphans', 'r2_all'):
        return jsonify({'error': 'Invalid cleanup mode'}), 400

    ok, result = AdminService.clean_storage(mode, ip_address=request.remote_addr)
    if not ok:
        status = 400 if 'not enabled' in str(result).lower() else 500
        return jsonify({'error': result}), status
    return jsonify({
        'mode': mode,
        'items_processed': result,
        'message': f'Cleanup ({mode}) completed: {result} item(s) removed.',
    }), 200


@admin_bp.route('/logs', methods=['GET'])
@admin_required
def get_logs():
    return jsonify(AdminService.get_logs()), 200

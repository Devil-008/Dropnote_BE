import base64
import hashlib
import hmac
import time
from flask import Blueprint, jsonify, request
from .. import db
from ..core.config import Config
from ..models import AuditLog

health_bp = Blueprint('health', __name__)


@health_bp.route('/', methods=['GET'])
def health_check():
    return jsonify({"status": "healthy", "service": "dropnote-api"}), 200


@health_bp.route('/visit', methods=['POST'])
def track_visit():
    """Logs an anonymous site visit for Admin Panel visitor metrics."""
    data = request.get_json(silent=True) or {}
    path = str(data.get('path') or '/')[:120]
    if path.startswith('/admin'):
        return jsonify({"tracked": False}), 200

    visitor_id = str(data.get('visitor_id') or '').strip()[:64] or None
    forwarded = request.headers.get('X-Forwarded-For', '')
    ip_addr = (forwarded.split(',')[0].strip() if forwarded else request.remote_addr) or ''

    try:
        db.session.add(
            AuditLog(
                action='SITE_VISIT',
                resource_type='visitor',
                resource_id=visitor_id,
                details={'path': path},
                ip_address=ip_addr[:45],
            )
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify({"tracked": False}), 200

    return jsonify({"tracked": True}), 200


@health_bp.route('/ice', methods=['GET'])
def get_ice_servers():
    """Returns WebRTC STUN/TURN ICE server configuration for P2P Screen Share."""
    ice_servers = [
        {
            "urls": [
                "stun:stun.l.google.com:19302",
                "stun:stun1.l.google.com:19302",
            ]
        }
    ]

    turn_urls = [u.strip() for u in (Config.TURN_URLS or '').split(',') if u.strip()]
    turn_enabled = False

    if turn_urls:
        if Config.TURN_SHARED_SECRET:
            ttl = 86400
            expiry = int(time.time()) + ttl
            username = f"{expiry}:dropnote"
            digest = hmac.new(
                Config.TURN_SHARED_SECRET.encode('utf-8'),
                username.encode('utf-8'),
                hashlib.sha1,
            ).digest()
            credential = base64.b64encode(digest).decode('utf-8')
            ice_servers.append({
                "urls": turn_urls,
                "username": username,
                "credential": credential,
            })
            turn_enabled = True
        elif Config.TURN_USERNAME and Config.TURN_CREDENTIAL:
            ice_servers.append({
                "urls": turn_urls,
                "username": Config.TURN_USERNAME,
                "credential": Config.TURN_CREDENTIAL,
            })
            turn_enabled = True

    return jsonify({
        "iceServers": ice_servers,
        "turnEnabled": turn_enabled,
        "maxParticipants": Config.MAX_SCREEN_PARTICIPANTS,
    }), 200

import base64
import hashlib
import hmac
import time
from flask import Blueprint, jsonify
from ..core.config import Config

health_bp = Blueprint('health', __name__)


@health_bp.route('/', methods=['GET'])
def health_check():
    return jsonify({"status": "healthy", "service": "dropnote-api"}), 200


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

    return jsonify({"iceServers": ice_servers, "turnEnabled": turn_enabled}), 200

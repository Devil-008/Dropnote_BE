from flask import Blueprint, jsonify, request
from .. import socketio
from ..services.note_service import NoteService

boards_bp = Blueprint('boards', __name__)


def _board_elements(board) -> list:
    if isinstance(board.content, dict):
        els = board.content.get('elements')
        if isinstance(els, list):
            return els
    return []


@boards_bp.route('/', methods=['POST'])
def create_board():
    """Creates a new collaborative whiteboard room, optionally protected by passcode."""
    data = request.get_json(silent=True) or {}
    password = data.get('password')
    try:
        board = NoteService.create_board(password=password)
        requires_password = board.password_hash is not None
        payload = {
            "token": board.share_token,
            "expires_at": NoteService.utc_iso(board.expires_at),
            "requires_password": requires_password,
        }
        if requires_password:
            payload["access_token"] = NoteService.generate_access_token(board.share_token)
        return jsonify(payload), 201
    except Exception as exc:
        return jsonify({"error": f"Failed to create board: {str(exc)}"}), 500


@boards_bp.route('/<token>', methods=['GET'])
def get_board(token):
    """Retrieves the persisted elements of a whiteboard room."""
    board = NoteService.get_board_by_token(token)
    if not board:
        return jsonify({"error": "Whiteboard not found or expired"}), 404

    if board.password_hash:
        access_token = request.headers.get('X-Board-Access') or request.headers.get('X-Note-Access')
        password = request.headers.get('X-Board-Password')
        if not NoteService.verify_note_access(board, access_token=access_token, password=password):
            return jsonify({
                "error": "Passcode required",
                "locked": True,
                "requires_password": True,
                "token": board.share_token,
            }), 401

    return jsonify({
        "token": board.share_token,
        "elements": _board_elements(board),
        "requires_password": board.password_hash is not None,
        "updated_at": NoteService.utc_iso(board.updated_at),
        "expires_at": NoteService.utc_iso(board.expires_at),
    }), 200


@boards_bp.route('/<token>/unlock', methods=['POST'])
def unlock_board(token):
    """Verifies a board passcode and returns access token + board elements."""
    board = NoteService.get_board_by_token(token)
    if not board:
        return jsonify({"error": "Whiteboard not found or expired"}), 404

    data = request.get_json(silent=True) or {}
    password = data.get('password')
    if not NoteService.validate_password(board, password):
        return jsonify({"error": "Invalid passcode"}), 401

    access_token = NoteService.generate_access_token(board.share_token)
    return jsonify({
        "token": board.share_token,
        "access_token": access_token,
        "elements": _board_elements(board),
        "requires_password": board.password_hash is not None,
        "updated_at": NoteService.utc_iso(board.updated_at),
        "expires_at": NoteService.utc_iso(board.expires_at),
    }), 200


@boards_bp.route('/<token>', methods=['DELETE'])
def delete_board(token):
    """Permanently deletes a whiteboard room."""
    board = NoteService.get_board_by_token(token)
    if not board:
        return jsonify({"error": "Whiteboard not found"}), 404

    if board.password_hash:
        access_token = request.headers.get('X-Board-Access') or request.headers.get('X-Note-Access')
        password = request.headers.get('X-Board-Password')
        if not NoteService.verify_note_access(board, access_token=access_token, password=password):
            return jsonify({"error": "Passcode required"}), 401

    success = NoteService.delete_note(token)
    if not success:
        return jsonify({"error": "Whiteboard not found"}), 404

    try:
        socketio.emit('board_deleted_broadcast', {'reason': 'deleted'}, room=f"board:{token}")
    except Exception:
        pass

    return jsonify({"message": "Whiteboard deleted successfully"}), 200

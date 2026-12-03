from flask import Blueprint, jsonify, request
from ..services.note_service import NoteService

notes_bp = Blueprint('notes', __name__)


@notes_bp.route('/', methods=['POST'])
def create_note():
    """Creates a new collaborative note, optionally protected by a passcode."""
    data = request.get_json(silent=True) or {}
    password = data.get('password')
    try:
        note = NoteService.create_note(password=password)
        requires_password = note.password_hash is not None
        payload = {
            "token": note.share_token,
            "expires_at": NoteService.utc_iso(note.expires_at),
            "requires_password": requires_password,
        }
        if requires_password:
            payload["access_token"] = NoteService.generate_access_token(note.share_token)
        return jsonify(payload), 201
    except Exception as exc:
        return jsonify({"error": f"Failed to create note: {str(exc)}"}), 500


@notes_bp.route('/<token>', methods=['GET'])
def get_note(token):
    """Retrieves the content of a specific note (enforcing passcode if locked)."""
    note = NoteService.get_note_by_token(token, expected_kind='note')
    if not note:
        return jsonify({"error": "Note not found or expired"}), 404

    if note.password_hash:
        access_token = request.headers.get('X-Note-Access')
        password = request.headers.get('X-Note-Password')
        if not NoteService.verify_note_access(note, access_token=access_token, password=password):
            return jsonify({
                "error": "Passcode required",
                "locked": True,
                "requires_password": True,
                "token": note.share_token,
            }), 401

    return jsonify({
        "token": note.share_token,
        "content": note.content,
        "requires_password": note.password_hash is not None,
        "updated_at": NoteService.utc_iso(note.updated_at),
        "expires_at": NoteService.utc_iso(note.expires_at),
    }), 200


@notes_bp.route('/<token>/unlock', methods=['POST'])
def unlock_note(token):
    """Verifies a note passcode and returns a short-lived unlock token + note content."""
    note = NoteService.get_note_by_token(token, expected_kind='note')
    if not note:
        return jsonify({"error": "Note not found or expired"}), 404

    data = request.get_json(silent=True) or {}
    password = data.get('password')
    if not NoteService.validate_password(note, password):
        return jsonify({"error": "Invalid passcode"}), 401

    access_token = NoteService.generate_access_token(note.share_token)
    return jsonify({
        "token": note.share_token,
        "access_token": access_token,
        "content": note.content,
        "requires_password": note.password_hash is not None,
        "updated_at": NoteService.utc_iso(note.updated_at),
        "expires_at": NoteService.utc_iso(note.expires_at),
    }), 200


@notes_bp.route('/<token>', methods=['DELETE'])
def delete_note(token):
    """Deletes a specific note (requires passcode/access token if locked)."""
    note = NoteService.get_note_by_token(token, expected_kind='note')
    if not note:
        return jsonify({"error": "Note not found"}), 404

    if note.password_hash:
        access_token = request.headers.get('X-Note-Access')
        password = request.headers.get('X-Note-Password')
        if not NoteService.verify_note_access(note, access_token=access_token, password=password):
            return jsonify({"error": "Passcode required"}), 401

    success = NoteService.delete_note(token)
    if not success:
        return jsonify({"error": "Note not found"}), 404

    return jsonify({"message": "Note deleted successfully"}), 200

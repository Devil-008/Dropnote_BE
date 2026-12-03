from datetime import datetime, timedelta
import random
import bcrypt
from flask import current_app
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from sqlalchemy import or_
from .. import db, socketio
from ..models import Note


class NoteService:
    INACTIVITY_TTL = timedelta(minutes=30)
    ACCESS_SALT = 'dropnote-note-access'
    ACCESS_MAX_AGE = 43200  # 12 hours
    BOARD_TITLE_MARKER = '__whiteboard__'

    @staticmethod
    def utc_iso(dt: datetime | None):
        if not dt:
            return None
        return f"{dt.isoformat()}Z" if dt.tzinfo is None else dt.isoformat()

    @staticmethod
    def _get_active_note_tokens() -> set[str]:
        try:
            from ..websockets import events
            return set(events.room_users.keys()) | set(events.board_users.keys())
        except Exception:
            return set()

    @classmethod
    def is_expired(cls, note: Note, now: datetime | None = None, active_tokens: set[str] | None = None) -> bool:
        if active_tokens is None:
            active_tokens = cls._get_active_note_tokens()
        # A note with at least one connected user never expires while active
        if note.share_token in active_tokens:
            return False

        now = now or datetime.utcnow()
        if note.expires_at is not None:
            return note.expires_at <= now
        last_activity = note.updated_at or note.created_at
        if not last_activity:
            return False
        return (last_activity + cls.INACTIVITY_TTL) <= now

    @classmethod
    def purge_expired_notes(cls) -> list[str]:
        """Deletes all expired notes (only when rooms are empty) and notifies clients."""
        now = datetime.utcnow()
        cutoff = now - cls.INACTIVITY_TTL
        active_tokens = cls._get_active_note_tokens()
        candidates = Note.query.filter(
            or_(
                Note.expires_at <= now,
                db.and_(Note.expires_at.is_(None), Note.updated_at <= cutoff),
            )
        ).all()
        expired_notes = [n for n in candidates if n.share_token not in active_tokens]
        if not expired_notes:
            return []

        board_tokens = [
            n.share_token for n in expired_notes if n.title == cls.BOARD_TITLE_MARKER
        ]
        note_tokens = [
            n.share_token for n in expired_notes if n.title != cls.BOARD_TITLE_MARKER
        ]
        for note in expired_notes:
            db.session.delete(note)
        db.session.commit()

        for tok in note_tokens:
            try:
                socketio.emit('note_deleted_broadcast', {'reason': 'expired'}, room=tok)
            except Exception:
                pass
        for tok in board_tokens:
            try:
                socketio.emit('board_deleted_broadcast', {'reason': 'expired'}, room=f"board:{tok}")
            except Exception:
                pass
        return note_tokens + board_tokens

    @classmethod
    def create_note(cls, password: str | None = None, title: str | None = None, initial_content=None):
        """Creates a new note/board with a unique 6-digit token, optional passcode, and 30-min fallback TTL."""
        cls.purge_expired_notes()

        while True:
            share_token = f"{random.randint(100000, 999999)}"
            if not Note.query.filter_by(share_token=share_token).first():
                break

        password_hash = None
        cleaned_pw = (password or '').strip()
        if cleaned_pw:
            password_hash = bcrypt.hashpw(
                cleaned_pw.encode('utf-8'), bcrypt.gensalt()
            ).decode('utf-8')

        now = datetime.utcnow()
        new_note = Note(
            title=title,
            share_token=share_token,
            content=initial_content if initial_content is not None else {"html": ""},
            password_hash=password_hash,
            created_at=now,
            updated_at=now,
            expires_at=now + cls.INACTIVITY_TTL,
        )
        db.session.add(new_note)
        db.session.commit()
        return new_note

    @classmethod
    def create_board(cls, password: str | None = None):
        """Creates a new collaborative whiteboard room with 30-min post-close TTL."""
        return cls.create_note(
            password=password,
            title=cls.BOARD_TITLE_MARKER,
            initial_content={"kind": "whiteboard", "elements": []},
        )

    @staticmethod
    def validate_password(note: Note, password: str | None) -> bool:
        if not note or not note.password_hash:
            return True
        if not password:
            return False
        try:
            return bcrypt.checkpw(
                password.encode('utf-8'), note.password_hash.encode('utf-8')
            )
        except Exception:
            return False

    @classmethod
    def generate_access_token(cls, share_token: str) -> str:
        serializer = URLSafeTimedSerializer(current_app.config['SECRET_KEY'])
        return serializer.dumps({'token': share_token}, salt=cls.ACCESS_SALT)

    @classmethod
    def verify_access_token(cls, share_token: str, access_token: str | None) -> bool:
        if not access_token:
            return False
        serializer = URLSafeTimedSerializer(current_app.config['SECRET_KEY'])
        try:
            data = serializer.loads(
                access_token, salt=cls.ACCESS_SALT, max_age=cls.ACCESS_MAX_AGE
            )
            return data.get('token') == share_token
        except (BadSignature, SignatureExpired):
            return False

    @classmethod
    def verify_note_access(
        cls, note: Note, access_token: str | None = None, password: str | None = None
    ) -> bool:
        if not note.password_hash:
            return True
        if cls.verify_access_token(note.share_token, access_token):
            return True
        return cls.validate_password(note, password)

    @classmethod
    def get_note_by_token(cls, token, expected_kind: str | None = None):
        """Retrieves an active note or board by its share token, deleting it if expired."""
        note = Note.query.filter_by(share_token=token).first()
        if not note:
            return None
        if cls.is_expired(note):
            db.session.delete(note)
            db.session.commit()
            return None
        if expected_kind == 'board' and note.title != cls.BOARD_TITLE_MARKER:
            return None
        if expected_kind == 'note' and note.title == cls.BOARD_TITLE_MARKER:
            return None
        return note

    @classmethod
    def get_board_by_token(cls, token):
        return cls.get_note_by_token(token, expected_kind='board')

    @classmethod
    def apply_board_op(cls, token: str, op_data: dict):
        """Applies an incremental whiteboard operation and persists elements to DB."""
        board = cls.get_board_by_token(token)
        if not board:
            return None

        op = op_data.get('op')
        current_elements = []
        if isinstance(board.content, dict):
            current_elements = list(board.content.get('elements') or [])

        if op == 'upsert':
            element = op_data.get('element')
            if not isinstance(element, dict) or not element.get('id'):
                return board
            el_id = element['id']
            replaced = False
            for idx, existing in enumerate(current_elements):
                if isinstance(existing, dict) and existing.get('id') == el_id:
                    current_elements[idx] = element
                    replaced = True
                    break
            if not replaced:
                current_elements.append(element)
            if len(current_elements) > 1500:
                current_elements = current_elements[-1500:]
        elif op == 'delete':
            ids = set(op_data.get('ids') or [])
            if ids:
                current_elements = [
                    el for el in current_elements
                    if not (isinstance(el, dict) and el.get('id') in ids)
                ]
        elif op == 'replace_all':
            incoming = op_data.get('elements')
            if isinstance(incoming, list):
                current_elements = list(incoming)[:1500]
        else:
            return board

        return cls.update_note_content(
            token,
            {'kind': 'whiteboard', 'elements': current_elements},
        )

    @classmethod
    def mark_active(cls, token):
        """Clears pending expiry while at least one user is connected in the note room."""
        note = cls.get_note_by_token(token)
        if not note:
            return None
        note.expires_at = None
        note.updated_at = datetime.utcnow()
        db.session.commit()
        return note

    @classmethod
    def schedule_expiry_on_empty(cls, token):
        """Starts the 30-min expiration countdown after all users leave without deleting."""
        note = Note.query.filter_by(share_token=token).first()
        if not note:
            return None
        now = datetime.utcnow()
        note.updated_at = now
        note.expires_at = now + cls.INACTIVITY_TTL
        db.session.commit()
        return note

    @classmethod
    def update_note_content(cls, token, content):
        """Updates note content; stays active while connected or keeps fallback TTL."""
        note = cls.get_note_by_token(token)
        if note:
            now = datetime.utcnow()
            note.content = content
            note.updated_at = now
            if token in cls._get_active_note_tokens():
                note.expires_at = None
            else:
                note.expires_at = now + cls.INACTIVITY_TTL
            db.session.commit()
            return note
        return None

    @staticmethod
    def delete_note(token):
        """Deletes a note by its share token."""
        note = Note.query.filter_by(share_token=token).first()
        if note:
            db.session.delete(note)
            db.session.commit()
            return True
        return False

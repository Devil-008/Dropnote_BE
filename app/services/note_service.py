from datetime import datetime, timedelta
import random
from sqlalchemy import or_
from .. import db, socketio
from ..models import Note


class NoteService:
    INACTIVITY_TTL = timedelta(minutes=30)

    @staticmethod
    def utc_iso(dt: datetime | None):
        if not dt:
            return None
        return f"{dt.isoformat()}Z" if dt.tzinfo is None else dt.isoformat()

    @staticmethod
    def _get_active_note_tokens() -> set[str]:
        try:
            from ..websockets import events
            return set(events.room_users.keys())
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

        tokens = [n.share_token for n in expired_notes]
        for note in expired_notes:
            db.session.delete(note)
        db.session.commit()

        for tok in tokens:
            try:
                socketio.emit('note_deleted_broadcast', {'reason': 'expired'}, room=tok)
            except Exception:
                pass
        return tokens

    @classmethod
    def create_note(cls):
        """Creates a new note with a unique 6-digit token and 30-min fallback TTL."""
        cls.purge_expired_notes()

        while True:
            share_token = f"{random.randint(100000, 999999)}"
            if not Note.query.filter_by(share_token=share_token).first():
                break

        now = datetime.utcnow()
        new_note = Note(
            share_token=share_token,
            content={"html": ""},
            created_at=now,
            updated_at=now,
            expires_at=now + cls.INACTIVITY_TTL,
        )
        db.session.add(new_note)
        db.session.commit()
        return new_note

    @classmethod
    def get_note_by_token(cls, token):
        """Retrieves an active note by its share token, deleting it if expired."""
        note = Note.query.filter_by(share_token=token).first()
        if not note:
            return None
        if cls.is_expired(note):
            db.session.delete(note)
            db.session.commit()
            return None
        return note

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

from datetime import datetime
import random
import time
import uuid
from flask import request
from flask_socketio import emit, join_room, leave_room
from .. import socketio
from ..core.config import Config
from ..services.note_service import NoteService

# Mapping socket_id -> {room, user_id, color}
socket_sessions = {}
# Mapping room -> dictionary of {user_id: {user_id, color}}
room_users = {}

# Collaborative Whiteboard rooms
board_sessions = {}
board_users = {}

# Screen Share rooms: room_token -> {presenter_sid, viewers: set, allow_viewer_draw: bool, annotations: list, messages: list, started_at: str}
screen_rooms = {}
# Mapping socket_id -> {room, role: 'presenter' | 'viewer'}
screen_sids = {}

# Remote Desktop rooms (zero-media-load WebRTC P2P signaling):
# room_token -> {host_sid, controller_sid, pending_sid, permission, device_label, started_at, pair_expires_at}
remote_rooms = {}
# Mapping socket_id -> {room, role: 'host' | 'controller'}
remote_sids = {}

LIGHT_COLORS = [
    '#38bdf8', # Sky blue
    '#f472b6', # Pink
    '#fb7185', # Rose
    '#34d399', # Emerald
    '#fbbf24', # Amber
    '#a78bfa', # Lavender
    '#2dd4bf', # Teal
    '#f87171', # Coral
]

@socketio.on('join_note')
def on_join(data):
    """Handles a client joining a note's room and registers their presence."""
    note_token = data.get('token')
    user_id = data.get('user_id')
    color = data.get('color')
    if not note_token or not user_id:
        return

    sid = request.sid
    note = NoteService.get_note_by_token(note_token)
    if not note:
        emit('note_deleted_broadcast', {'reason': 'expired'})
        return

    if not NoteService.verify_note_access(
        note,
        access_token=data.get('access_token'),
        password=data.get('password'),
    ):
        emit('note_error', {'error': 'Passcode required', 'locked': True})
        return

    note = NoteService.mark_active(note_token) or note
    join_room(note_token)
    
    initials = data.get('initials') or '??'
    
    # Register connection session details
    socket_sessions[sid] = {
        'room': note_token,
        'user_id': user_id,
        'color': color,
        'initials': initials,
        'authorized': True,
    }
    
    if note_token not in room_users:
        room_users[note_token] = {}
        
    room_users[note_token][user_id] = {
        'user_id': user_id,
        'color': color or random.choice(LIGHT_COLORS),
        'initials': initials
    }
    
    print(f"Client {sid} ({user_id}) joined room: {note_token}")
    
    # Broadcast updated user list to everyone in the room
    emit('presence_update', {
        'users': list(room_users[note_token].values())
    }, room=note_token)


@socketio.on('note_update')
def on_note_update(data):
    """Handles an update to the note from a client."""
    note_token = data.get('token')
    content = data.get('content')
    
    if not note_token or content is None:
        return

    session_info = socket_sessions.get(request.sid)
    if not (session_info and session_info.get('room') == note_token and session_info.get('authorized')):
        note = NoteService.get_note_by_token(note_token)
        if not note:
            emit('note_deleted_broadcast', {'reason': 'expired'})
            return
        if not NoteService.verify_note_access(
            note,
            access_token=data.get('access_token'),
            password=data.get('password'),
        ):
            emit('note_error', {'error': 'Passcode required', 'locked': True})
            return

    # Update content in DB
    updated_note = NoteService.update_note_content(note_token, content)
    if not updated_note:
        emit('note_deleted_broadcast', {'reason': 'expired'}, room=note_token)
        return
    
    # Broadcast change to others in the same room (token)
    emit('note_broadcast', {'content': content}, room=note_token, include_self=False)


@socketio.on('leave_note')
def on_leave(data):
    """Handles a client leaving a note's room."""
    note_token = data.get('token')
    user_id = data.get('user_id')
    if not note_token or not user_id:
        return
        
    sid = request.sid
    leave_room(note_token)
    
    if sid in socket_sessions:
        socket_sessions.pop(sid, None)
        
    if note_token in room_users and user_id in room_users[note_token]:
        # Only delete if this user has no other active sessions in the room
        still_present = any(
            info['room'] == note_token and info['user_id'] == user_id
            for info in socket_sessions.values()
        )
        if not still_present:
            del room_users[note_token][user_id]
            if not room_users[note_token]:
                del room_users[note_token]
                NoteService.schedule_expiry_on_empty(note_token)
                
    users = list(room_users[note_token].values()) if note_token in room_users else []
    emit('presence_update', {
        'users': users
    }, room=note_token)
    
    print(f"Client {sid} ({user_id}) left room: {note_token}")


@socketio.on('disconnect')
def on_disconnect():
    """Handles client disconnects automatically."""
    sid = request.sid
    if sid in socket_sessions:
        session_info = socket_sessions.pop(sid)
        room = session_info['room']
        user_id = session_info['user_id']
        
        # Check if the user is still connected on another session/tab
        still_present = any(
            info['room'] == room and info['user_id'] == user_id
            for info in socket_sessions.values()
        )
        
        if not still_present and room in room_users and user_id in room_users[room]:
            del room_users[room][user_id]
            if not room_users[room]:
                del room_users[room]
                NoteService.schedule_expiry_on_empty(room)
                
        # Broadcast presence update to remaining users in the room
        if room in room_users:
            emit('presence_update', {
                'users': list(room_users[room].values())
            }, room=room)
        else:
            # Broadcast empty user list if no one is left
            emit('presence_update', {
                'users': []
            }, room=room)
            
        print(f"Client {sid} ({user_id}) disconnected from room {room}")

    if sid in screen_sids:
        _handle_screen_leave(sid)

    if sid in board_sessions:
        _handle_board_leave(sid)

    if sid in remote_sids:
        _handle_remote_leave(sid)

@socketio.on('delete_note_broadcast')
def on_delete_broadcast(data):
    """Notifies everyone that the note has been deleted."""
    note_token = data.get('token')
    if not note_token:
        return
    emit('note_deleted_broadcast', {}, room=note_token, include_self=False)


# =========================================================
# P2P WebRTC Screen Share Signaling + Live Annotations
# =========================================================

def _screen_room_name(token: str) -> str:
    return f"screen:{token}"


def _serialize_voice_participants(room: dict) -> list[dict]:
    voice_states = room.get('voice_states') or {}
    presenter_sid = room.get('presenter_sid')
    items = list(voice_states.values())
    items.sort(key=lambda item: (0 if item.get('sid') == presenter_sid else 1, item.get('name') or ''))
    return items


def _handle_screen_leave(sid: str):
    info = screen_sids.pop(sid, None)
    if not info:
        return
    token = info['room']
    role = info['role']
    room_name = _screen_room_name(token)
    leave_room(room_name)

    room = screen_rooms.get(token)
    if not room:
        return

    if role == 'presenter' and room.get('presenter_sid') == sid:
        emit('screen_ended', {'reason': 'Presenter stopped sharing'}, room=room_name, include_self=False)
        for v_sid in list(room['viewers']):
            screen_sids.pop(v_sid, None)
        screen_rooms.pop(token, None)
    elif role == 'viewer':
        room['viewers'].discard(sid)
        (room.get('voice_states') or {}).pop(sid, None)
        presenter_sid = room.get('presenter_sid')
        if presenter_sid:
            emit('screen_viewer_left', {'viewer_sid': sid}, room=presenter_sid)
        emit('screen_viewer_count', {'count': len(room['viewers'])}, room=room_name)
        emit('screen_voice_participants', {
            'participants': _serialize_voice_participants(room),
            'max_participants': Config.MAX_SCREEN_PARTICIPANTS,
        }, room=room_name)


@socketio.on('screen_join')
def on_screen_join(data):
    token = str(data.get('token') or '').strip()
    role = data.get('role')
    if not token or role not in ('presenter', 'viewer'):
        return

    sid = request.sid
    room_name = _screen_room_name(token)
    display_name = str(data.get('name') or '').strip()[:32]

    if role == 'presenter':
        existing = screen_rooms.get(token)
        voice_states = dict(existing.get('voice_states') or {}) if existing else {}
        if existing and existing.get('presenter_sid') != sid:
            # Clean up previous presenter session if re-claimed
            old_sid = existing.get('presenter_sid')
            if old_sid:
                screen_sids.pop(old_sid, None)
                voice_states.pop(old_sid, None)

        voice_states[sid] = {
            'sid': sid,
            'role': 'presenter',
            'name': display_name or 'Host (Presenter)',
            'mic_enabled': False,
            'muted': True,
            'host_muted': False,
        }
        screen_rooms[token] = {
            'presenter_sid': sid,
            'viewers': existing['viewers'] if existing else set(),
            'allow_viewer_draw': existing['allow_viewer_draw'] if existing else False,
            'annotations': existing['annotations'] if existing else [],
            'messages': existing['messages'] if existing else [],
            'voice_states': voice_states,
            'started_at': (
                existing.get('started_at')
                if existing and existing.get('started_at')
                else datetime.utcnow().isoformat() + 'Z'
            ),
        }
        screen_sids[sid] = {'room': token, 'role': 'presenter'}
        join_room(room_name)
        room = screen_rooms[token]
        participants = _serialize_voice_participants(room)
        emit('screen_room_state', {
            'viewer_count': len(room['viewers']),
            'allow_viewer_draw': room['allow_viewer_draw'],
            'annotations': room['annotations'],
            'messages': room['messages'],
            'max_participants': Config.MAX_SCREEN_PARTICIPANTS,
            'self_sid': sid,
            'participants': participants,
        })
        emit('screen_voice_participants', {
            'participants': participants,
            'max_participants': Config.MAX_SCREEN_PARTICIPANTS,
        }, room=room_name)
        # Ask presenter to connect any waiting viewers
        for v_sid in list(room['viewers']):
            emit('screen_viewer_joined', {'viewer_sid': v_sid})
        return

    # Viewer joining
    room = screen_rooms.get(token)
    if not room or not room.get('presenter_sid'):
        emit('screen_error', {'error': 'Screen share room not found or presenter is offline.'})
        return

    max_participants = max(2, int(Config.MAX_SCREEN_PARTICIPANTS))
    current_total = 1 + len(room['viewers'])
    if sid not in room['viewers'] and current_total >= max_participants:
        emit('screen_error', {
            'error': f'Room is full (maximum {max_participants} participants allowed).',
            'room_full': True,
        })
        return

    room['viewers'].add(sid)
    room.setdefault('voice_states', {})[sid] = {
        'sid': sid,
        'role': 'viewer',
        'name': display_name or f"Viewer {sid[:4]}",
        'mic_enabled': False,
        'muted': True,
        'host_muted': False,
    }
    screen_sids[sid] = {'room': token, 'role': 'viewer'}
    join_room(room_name)
    participants = _serialize_voice_participants(room)

    emit('screen_room_state', {
        'viewer_count': len(room['viewers']),
        'allow_viewer_draw': room['allow_viewer_draw'],
        'annotations': room['annotations'],
        'messages': room['messages'],
        'max_participants': max_participants,
        'self_sid': sid,
        'participants': participants,
    })
    emit('screen_viewer_count', {'count': len(room['viewers'])}, room=room_name)
    emit('screen_voice_participants', {
        'participants': participants,
        'max_participants': max_participants,
    }, room=room_name)
    emit('screen_viewer_joined', {'viewer_sid': sid}, room=room['presenter_sid'])


@socketio.on('screen_signal')
def on_screen_signal(data):
    target_sid = data.get('target_sid')
    signal = data.get('signal')
    token = str(data.get('token') or '').strip()
    if not target_sid or not signal or not token:
        return
    emit('screen_signal', {
        'from_sid': request.sid,
        'token': token,
        'signal': signal,
    }, room=target_sid)


@socketio.on('screen_annotation')
def on_screen_annotation(data):
    token = str(data.get('token') or '').strip()
    op = data.get('op')
    room = screen_rooms.get(token)
    if not room or not op:
        return

    sid = request.sid
    is_presenter = room.get('presenter_sid') == sid
    can_draw = is_presenter or room.get('allow_viewer_draw', False)
    room_name = _screen_room_name(token)

    if op == 'toggle_viewer_draw':
        if not is_presenter:
            return
        room['allow_viewer_draw'] = bool(data.get('allow', False))
        emit('screen_annotation_broadcast', {
            'op': 'toggle_viewer_draw',
            'allow': room['allow_viewer_draw'],
        }, room=room_name)
        return

    if not can_draw:
        return

    if op == 'laser':
        emit('screen_annotation_broadcast', {
            'op': 'laser',
            'laser': data.get('laser'),
            'sender_sid': sid,
        }, room=room_name, include_self=False)
        return

    if op == 'add':
        item = data.get('item')
        if not item:
            return
        room['annotations'].append(item)
        if len(room['annotations']) > 500:
            room['annotations'] = room['annotations'][-500:]
        emit('screen_annotation_broadcast', {
            'op': 'add',
            'item': item,
        }, room=room_name, include_self=False)
    elif op == 'undo':
        target_id = data.get('id')
        if target_id:
            room['annotations'] = [a for a in room['annotations'] if a.get('id') != target_id]
        elif room['annotations']:
            room['annotations'].pop()
        emit('screen_annotation_broadcast', {
            'op': 'undo',
            'id': target_id,
        }, room=room_name, include_self=False)
    elif op == 'clear':
        room['annotations'] = []
        emit('screen_annotation_broadcast', {'op': 'clear'}, room=room_name, include_self=False)


@socketio.on('screen_stop')
def on_screen_stop(data):
    token = str(data.get('token') or '').strip()
    if not token:
        return
    room = screen_rooms.get(token)
    if room and room.get('presenter_sid') == request.sid:
        _handle_screen_leave(request.sid)


@socketio.on('screen_chat')
def on_screen_chat(data):
    token = str(data.get('token') or '').strip()
    text = str(data.get('text') or '').strip()
    if not token or not text:
        return {'ok': False, 'error': 'Missing token or text'}

    sid = request.sid
    session = screen_sids.get(sid)
    room = screen_rooms.get(token)
    if not session or session.get('room') != token or not room:
        return {'ok': False, 'error': 'Not joined in active screen room'}

    role = session.get('role', 'viewer')
    sender_name = str(data.get('sender_name') or '').strip()[:32]
    if not sender_name:
        sender_name = 'Presenter' if role == 'presenter' else f"Viewer {sid[:4]}"

    msg = {
        'id': str(data.get('client_id') or uuid.uuid4()),
        'sender_sid': sid,
        'sender_name': sender_name,
        'role': role,
        'text': text[:500],
        'timestamp': datetime.utcnow().isoformat() + 'Z',
    }
    room.setdefault('messages', []).append(msg)
    if len(room['messages']) > 100:
        room['messages'] = room['messages'][-100:]

    emit('screen_chat_message', msg, room=_screen_room_name(token))
    return {'ok': True, 'message': msg}


@socketio.on('screen_voice_state')
def on_screen_voice_state(data):
    token = str(data.get('token') or '').strip()
    if not token:
        return
    sid = request.sid
    session = screen_sids.get(sid)
    room = screen_rooms.get(token)
    if not session or session.get('room') != token or not room:
        return

    voice_states = room.setdefault('voice_states', {})
    entry = voice_states.get(sid)
    if not entry:
        role = session.get('role', 'viewer')
        entry = {
            'sid': sid,
            'role': role,
            'name': 'Host (Presenter)' if role == 'presenter' else f"Viewer {sid[:4]}",
            'mic_enabled': False,
            'muted': True,
            'host_muted': False,
        }
        voice_states[sid] = entry

    if data.get('name'):
        entry['name'] = str(data.get('name')).strip()[:32] or entry['name']
    if 'mic_enabled' in data:
        entry['mic_enabled'] = bool(data.get('mic_enabled'))

    requested_muted = bool(data.get('muted', True))
    is_presenter = room.get('presenter_sid') == sid
    # Viewers forced-muted by the presenter cannot unmute themselves until allowed
    if entry.get('host_muted') and not is_presenter:
        entry['muted'] = True
    else:
        entry['muted'] = requested_muted if entry['mic_enabled'] else True

    emit('screen_voice_participants', {
        'participants': _serialize_voice_participants(room),
        'max_participants': Config.MAX_SCREEN_PARTICIPANTS,
    }, room=_screen_room_name(token))


@socketio.on('screen_voice_signal')
def on_screen_voice_signal(data):
    token = str(data.get('token') or '').strip()
    target_sid = data.get('target_sid')
    signal = data.get('signal')
    if not token or not target_sid or not signal:
        return

    sid = request.sid
    sender_session = screen_sids.get(sid)
    target_session = screen_sids.get(target_sid)
    if (
        not sender_session
        or not target_session
        or sender_session.get('room') != token
        or target_session.get('room') != token
    ):
        return

    emit('screen_voice_signal', {
        'from_sid': sid,
        'token': token,
        'signal': signal,
    }, room=target_sid)


@socketio.on('screen_voice_host_control')
def on_screen_voice_host_control(data):
    token = str(data.get('token') or '').strip()
    action = data.get('action')
    target_sid = data.get('target_sid')
    room = screen_rooms.get(token)
    if not room or room.get('presenter_sid') != request.sid:
        return {'ok': False, 'error': 'Only the screen share host can moderate participants'}

    if action not in ('mute', 'allow_unmute', 'mute_all'):
        return {'ok': False, 'error': 'Invalid moderation action'}

    voice_states = room.get('voice_states') or {}
    if action == 'mute_all':
        for v_sid, entry in voice_states.items():
            if v_sid != request.sid:
                entry['host_muted'] = True
                entry['muted'] = True
                emit('screen_voice_host_action', {
                    'action': 'mute',
                    'host_muted': True,
                }, room=v_sid)
    elif target_sid and target_sid in voice_states and target_sid != request.sid:
        entry = voice_states[target_sid]
        if action == 'mute':
            entry['host_muted'] = True
            entry['muted'] = True
            emit('screen_voice_host_action', {
                'action': 'mute',
                'host_muted': True,
            }, room=target_sid)
        elif action == 'allow_unmute':
            entry['host_muted'] = False
            if entry.get('mic_enabled'):
                entry['muted'] = False
            emit('screen_voice_host_action', {
                'action': 'allow_unmute',
                'host_muted': False,
            }, room=target_sid)

    emit('screen_voice_participants', {
        'participants': _serialize_voice_participants(room),
        'max_participants': Config.MAX_SCREEN_PARTICIPANTS,
    }, room=_screen_room_name(token))
    return {'ok': True}


# =========================================================
# File Share Real-time Delivery Confirmation
# =========================================================

@socketio.on('join_share')
def on_join_share(data):
    token = str(data.get('token') or '').strip()
    if token:
        join_room(f"share:{token}")


@socketio.on('leave_share')
def on_leave_share(data):
    token = str(data.get('token') or '').strip()
    if token:
        leave_room(f"share:{token}")


# =========================================================
# Instant Collaborative Whiteboard (/board)
# =========================================================

def _board_room_name(token: str) -> str:
    return f"board:{token}"


def _handle_board_leave(sid: str):
    session_info = board_sessions.pop(sid, None)
    if not session_info:
        return
    token = session_info['room']
    user_id = session_info['user_id']
    room_name = _board_room_name(token)
    leave_room(room_name)

    if token in board_users and user_id in board_users[token]:
        still_present = any(
            info['room'] == token and info['user_id'] == user_id
            for info in board_sessions.values()
        )
        if not still_present:
            del board_users[token][user_id]
            if not board_users[token]:
                del board_users[token]
                NoteService.schedule_expiry_on_empty(token)

    users = list(board_users[token].values()) if token in board_users else []
    emit('board_presence', {'users': users}, room=room_name)


@socketio.on('join_board')
def on_join_board(data):
    board_token = str(data.get('token') or '').strip()
    user_id = str(data.get('user_id') or '').strip()
    if not board_token or not user_id:
        return

    sid = request.sid
    board = NoteService.get_board_by_token(board_token)
    if not board:
        emit('board_deleted_broadcast', {'reason': 'expired'})
        return

    if not NoteService.verify_note_access(
        board,
        access_token=data.get('access_token'),
        password=data.get('password'),
    ):
        emit('board_error', {'error': 'Passcode required', 'locked': True})
        return

    board = NoteService.mark_active(board_token) or board
    room_name = _board_room_name(board_token)
    join_room(room_name)

    color = data.get('color') or random.choice(LIGHT_COLORS)
    initials = data.get('initials') or '??'

    board_sessions[sid] = {
        'room': board_token,
        'user_id': user_id,
        'color': color,
        'initials': initials,
        'authorized': True,
    }
    board_users.setdefault(board_token, {})[user_id] = {
        'user_id': user_id,
        'color': color,
        'initials': initials,
    }

    elements = []
    if isinstance(board.content, dict):
        raw_els = board.content.get('elements')
        if isinstance(raw_els, list):
            elements = raw_els

    users = list(board_users[board_token].values())
    emit('board_state', {'elements': elements, 'users': users})
    emit('board_presence', {'users': users}, room=room_name)


@socketio.on('leave_board')
def on_leave_board(data):
    board_token = str(data.get('token') or '').strip()
    if not board_token:
        return
    if request.sid in board_sessions:
        _handle_board_leave(request.sid)


@socketio.on('board_op')
def on_board_op(data):
    board_token = str(data.get('token') or '').strip()
    op = data.get('op')
    if not board_token or not op:
        return

    session_info = board_sessions.get(request.sid)
    if not (session_info and session_info.get('room') == board_token and session_info.get('authorized')):
        board = NoteService.get_board_by_token(board_token)
        if not board:
            emit('board_deleted_broadcast', {'reason': 'expired'})
            return
        if not NoteService.verify_note_access(
            board,
            access_token=data.get('access_token'),
            password=data.get('password'),
        ):
            emit('board_error', {'error': 'Passcode required', 'locked': True})
            return

    updated_board = NoteService.apply_board_op(board_token, data)
    if not updated_board:
        emit('board_deleted_broadcast', {'reason': 'expired'}, room=_board_room_name(board_token))
        return

    emit('board_op_broadcast', {
        'op': op,
        'element': data.get('element'),
        'ids': data.get('ids'),
        'elements': data.get('elements'),
        'sender_sid': request.sid,
    }, room=_board_room_name(board_token), include_self=False)


@socketio.on('board_cursor')
def on_board_cursor(data):
    board_token = str(data.get('token') or '').strip()
    if not board_token:
        return
    session_info = board_sessions.get(request.sid)
    if not session_info or session_info.get('room') != board_token:
        return
    emit('board_cursor', {
        'user_id': session_info['user_id'],
        'initials': session_info['initials'],
        'color': session_info['color'],
        'x': data.get('x'),
        'y': data.get('y'),
    }, room=_board_room_name(board_token), include_self=False)


@socketio.on('board_viewport')
def on_board_viewport(data):
    board_token = str(data.get('token') or '').strip()
    if not board_token:
        return
    session_info = board_sessions.get(request.sid)
    if not session_info or session_info.get('room') != board_token:
        return

    try:
        center_x = float(data.get('center_x', 0))
        center_y = float(data.get('center_y', 0))
        zoom = float(data.get('zoom', 1))
    except (TypeError, ValueError):
        return

    viewport = {'center_x': center_x, 'center_y': center_y, 'zoom': zoom}
    user_id = session_info['user_id']
    if board_token in board_users and user_id in board_users[board_token]:
        board_users[board_token][user_id]['viewport'] = viewport

    emit('board_viewport_broadcast', {
        'user_id': user_id,
        'initials': session_info['initials'],
        'color': session_info['color'],
        **viewport,
    }, room=_board_room_name(board_token), include_self=False)


@socketio.on('board_delete_broadcast')
def on_board_delete_broadcast(data):
    board_token = str(data.get('token') or '').strip()
    if board_token:
        emit('board_deleted_broadcast', {'reason': 'deleted'}, room=_board_room_name(board_token), include_self=False)


# =========================================================
# P2P Remote Desktop Control Signaling (Zero VPS Media Load)
# =========================================================

def _remote_room_name(token: str) -> str:
    return f"remote:{token}"


def _handle_remote_leave(sid: str):
    info = remote_sids.pop(sid, None)
    if not info:
        return
    token = info['room']
    role = info['role']
    room_name = _remote_room_name(token)
    leave_room(room_name)

    room = remote_rooms.get(token)
    if not room:
        return

    if role == 'host' and room.get('host_sid') == sid:
        emit('remote_ended', {'reason': 'Desktop host disconnected'}, room=room_name, include_self=False)
        for peer_key in ('controller_sid', 'pending_sid'):
            peer_sid = room.get(peer_key)
            if peer_sid:
                remote_sids.pop(peer_sid, None)
        remote_rooms.pop(token, None)
    elif role == 'controller':
        was_active = room.get('controller_sid') == sid
        was_pending = room.get('pending_sid') == sid
        if was_active:
            room['controller_sid'] = None
            room['permission'] = 'pending'
        if was_pending:
            room['pending_sid'] = None
        host_sid = room.get('host_sid')
        if host_sid and (was_active or was_pending):
            emit('remote_controller_left', {'controller_sid': sid}, room=host_sid)


@socketio.on('remote_join')
def on_remote_join(data):
    token = str(data.get('token') or '').strip()
    role = data.get('role')
    if not token or role not in ('host', 'controller'):
        return

    sid = request.sid
    room_name = _remote_room_name(token)
    device_label = str(data.get('device_name') or '').strip()[:48]

    if role == 'host':
        existing = remote_rooms.get(token)
        if existing and existing.get('host_sid') != sid:
            old_host_sid = existing.get('host_sid')
            if old_host_sid:
                remote_sids.pop(old_host_sid, None)
            for peer_key in ('controller_sid', 'pending_sid'):
                peer_sid = existing.get(peer_key)
                if peer_sid:
                    emit('remote_ended', {'reason': 'Host started a new session'}, room=peer_sid)
                    remote_sids.pop(peer_sid, None)

        ttl_raw = data.get('pair_ttl_seconds', 120)
        try:
            pair_ttl = max(30, min(600, int(ttl_raw)))
        except (TypeError, ValueError):
            pair_ttl = 120

        remote_rooms[token] = {
            'host_sid': sid,
            'controller_sid': None,
            'pending_sid': None,
            'permission': 'pending',
            'host_bridge_ready': bool(data.get('bridge_ready')),
            'device_label': device_label or 'Desktop Host',
            'started_at': datetime.utcnow().isoformat() + 'Z',
            'pair_expires_at': time.monotonic() + pair_ttl,
        }
        remote_sids[sid] = {'room': token, 'role': 'host'}
        join_room(room_name)
        emit('remote_room_state', {
            'token': token,
            'self_sid': sid,
            'pair_ttl_seconds': pair_ttl,
            'bridge_ready': remote_rooms[token]['host_bridge_ready'],
        })
        return

    # Controller (Mobile / Tablet) joining
    room = remote_rooms.get(token)
    if not room or not room.get('host_sid'):
        emit('remote_error', {'error': 'Remote host is offline or code is invalid.'})
        return

    active_controller = room.get('controller_sid')
    pending_controller = room.get('pending_sid')
    if (active_controller and active_controller != sid) or (pending_controller and pending_controller != sid):
        emit('remote_error', {
            'error': 'Another device is already paired or awaiting approval on this host.',
            'room_busy': True,
        })
        return

    if not active_controller and time.monotonic() > float(room.get('pair_expires_at') or 0):
        emit('remote_error', {
            'error': 'QR pairing code expired. Refresh the QR code on your laptop to connect.',
            'pair_expired': True,
        })
        return

    room['pending_sid'] = sid
    room['permission'] = 'pending'
    remote_sids[sid] = {'room': token, 'role': 'controller'}
    join_room(room_name)

    emit('remote_waiting_approval', {
        'token': token,
        'self_sid': sid,
        'host_label': room.get('device_label') or 'Desktop Host',
        'host_bridge_ready': bool(room.get('host_bridge_ready')),
    })
    emit('remote_controller_request', {
        'controller_sid': sid,
        'device_name': device_label or 'Mobile / Tablet Controller',
    }, room=room['host_sid'])


@socketio.on('remote_refresh_pair')
def on_remote_refresh_pair(data):
    token = str(data.get('token') or '').strip()
    room = remote_rooms.get(token)
    if not room or room.get('host_sid') != request.sid:
        return {'ok': False, 'error': 'Only the desktop host can refresh the QR code.'}

    try:
        pair_ttl = max(30, min(600, int(data.get('pair_ttl_seconds', 120))))
    except (TypeError, ValueError):
        pair_ttl = 120

    room['pair_expires_at'] = time.monotonic() + pair_ttl
    if 'bridge_ready' in data:
        room['host_bridge_ready'] = bool(data.get('bridge_ready'))
    return {'ok': True, 'pair_ttl_seconds': pair_ttl}


@socketio.on('remote_control_decision')
def on_remote_control_decision(data):
    token = str(data.get('token') or '').strip()
    target_sid = str(data.get('target_sid') or '').strip()
    decision = data.get('decision')
    if not token or not target_sid or decision not in ('control', 'view_only', 'deny'):
        return {'ok': False, 'error': 'Invalid decision payload.'}

    room = remote_rooms.get(token)
    if not room or room.get('host_sid') != request.sid:
        return {'ok': False, 'error': 'Only the desktop host can approve controllers.'}

    target_session = remote_sids.get(target_sid)
    if not target_session or target_session.get('room') != token or target_session.get('role') != 'controller':
        return {'ok': False, 'error': 'Controller is no longer connected.'}

    if decision == 'deny':
        if room.get('controller_sid') == target_sid:
            room['controller_sid'] = None
        if room.get('pending_sid') == target_sid:
            room['pending_sid'] = None
        room['permission'] = 'pending'
        remote_sids.pop(target_sid, None)
        emit('remote_denied', {'reason': 'Access denied by desktop host.'}, room=target_sid)
        return {'ok': True}

    room['controller_sid'] = target_sid
    if room.get('pending_sid') == target_sid:
        room['pending_sid'] = None
    room['permission'] = decision

    emit('remote_approved', {
        'token': token,
        'permission': decision,
        'host_sid': room['host_sid'],
    }, room=target_sid)
    emit('remote_controller_ready', {
        'controller_sid': target_sid,
        'permission': decision,
    }, room=room['host_sid'])
    return {'ok': True, 'permission': decision}


@socketio.on('remote_signal')
def on_remote_signal(data):
    token = str(data.get('token') or '').strip()
    target_sid = str(data.get('target_sid') or '').strip()
    signal = data.get('signal')
    if not token or not target_sid or not signal:
        return

    sid = request.sid
    sender = remote_sids.get(sid)
    target = remote_sids.get(target_sid)
    room = remote_rooms.get(token)
    if (
        not room
        or not sender
        or not target
        or sender.get('room') != token
        or target.get('room') != token
    ):
        return

    # Only allow signaling between host and the approved active controller
    valid_pair = (
        (sid == room.get('host_sid') and target_sid == room.get('controller_sid'))
        or (sid == room.get('controller_sid') and target_sid == room.get('host_sid'))
    )
    if not valid_pair:
        return

    emit('remote_signal', {
        'from_sid': sid,
        'token': token,
        'signal': signal,
    }, room=target_sid)


@socketio.on('remote_revoke')
def on_remote_revoke(data):
    token = str(data.get('token') or '').strip()
    room = remote_rooms.get(token)
    if not room or room.get('host_sid') != request.sid:
        return

    controller_sid = room.get('controller_sid') or room.get('pending_sid')
    if controller_sid:
        remote_sids.pop(controller_sid, None)
        emit('remote_revoked', {'reason': 'Session stopped by desktop host.'}, room=controller_sid)
    room['controller_sid'] = None
    room['pending_sid'] = None
    room['permission'] = 'pending'


@socketio.on('remote_leave')
def on_remote_leave(data):
    token = str(data.get('token') or '').strip()
    if not token:
        return
    if request.sid in remote_sids:
        _handle_remote_leave(request.sid)

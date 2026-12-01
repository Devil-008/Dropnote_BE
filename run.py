import os
from app import create_app, socketio

app = create_app()

if __name__ == '__main__':
    debug_mode = os.environ.get('FLASK_DEBUG', '0').lower() in ('1', 'true', 'yes')
    socketio.run(app, debug=debug_mode, host='0.0.0.0', port=5005, allow_unsafe_werkzeug=True)

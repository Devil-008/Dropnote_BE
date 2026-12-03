import os  # <--- Shurutei import kore nin
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from flask_socketio import SocketIO
from flask_cors import CORS
from celery import Celery
from .core.config import Config

db = SQLAlchemy()

# Strict origins update for extra safety (Apnar main and local dev environment)
allowed_origins = [
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:5173",
    "https://dropnote.tech",
    "https://www.dropnote.tech",
]
socketio = SocketIO(cors_allowed_origins=allowed_origins)

def make_celery(app_name):
    return Celery(
        app_name,
        broker=Config.CELERY_BROKER_URL,
        backend=Config.CELERY_RESULT_BACKEND
    )

celery = make_celery(__name__)

def create_app():
    app = Flask(__name__)
    app.config.from_object(Config)
    
    # CORS setup dynamic specific resources pattern mapping-e safe thake
    CORS(app, resources={r"/api/*": {"origins": allowed_origins}}, supports_credentials=True)
    
    db.init_app(app)
    prev_handlers = dict(socketio.server.handlers) if getattr(socketio, 'server', None) and socketio.server.handlers else None
    if not Config.REDIS_URL:
        socketio.server_options.pop('client_manager', None)
    socketio.init_app(app, message_queue=Config.REDIS_URL, cors_allowed_origins=allowed_origins)

    # Ensure upload directory exists
    if not os.path.exists(Config.UPLOAD_FOLDER):
        os.makedirs(Config.UPLOAD_FOLDER)

    # Register Blueprints
    from .api.files import files_bp
    from .api.notes import notes_bp
    from .api.boards import boards_bp
    from .api.health import health_bp
    from .api.admin import admin_bp
    
    app.register_blueprint(files_bp, url_prefix='/api/files')
    app.register_blueprint(notes_bp, url_prefix='/api/notes')
    app.register_blueprint(boards_bp, url_prefix='/api/boards')
    app.register_blueprint(health_bp, url_prefix='/api/health')
    app.register_blueprint(admin_bp, url_prefix='/api/admin')

    # Register WebSockets (preserve handlers if create_app() is called multiple times in tests)
    from .websockets import events
    if prev_handlers and not socketio.server.handlers:
        socketio.server.handlers.update(prev_handlers)

    return app
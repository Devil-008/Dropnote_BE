import os
from dotenv import load_dotenv
from urllib.parse import quote_plus  # স্পেশাল ক্যারেক্টার (@) এনকোড করার জন্য

basedir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
load_dotenv(os.path.join(basedir, '.env'))
load_dotenv(os.path.join(basedir, '..', '.env'))
load_dotenv()

class Config:
    SECRET_KEY = os.environ.get('SECRET_KEY', 'dev-key-12345')
    
    # Database Configuration
    DB_USER = os.environ.get('DB_USER', 'tazaura_user')
    DB_PASSWORD = os.environ.get('DB_PASSWORD', 'Himanshu@100')
    
    # নোট: আপনার .env ফাইলে DB_HOST যদি ডকার কন্টেইনার হয় তবে 'db' দিন, আর ডকার ছাড়া একই VPS হলে '127.0.0.1' দিন।
    DB_HOST = os.environ.get('DB_HOST', '187.127.139.63')
    DB_PORT = os.environ.get('DB_PORT', '3306')
    DB_NAME = os.environ.get('DB_NAME', 'dropnote')
    
    # পাসওয়ার্ডে থাকা '@' সাইনটি যেন ইউআরএল ব্রেক না করে, তাই এনকোড করা হলো
    SAFE_PASSWORD = quote_plus(DB_PASSWORD)
    
    # কানেকশন স্ট্রিং-এ {DB_PASSWORD} এর জায়গায় {SAFE_PASSWORD} ব্যবহার করা হয়েছে
    SQLALCHEMY_DATABASE_URI = f"mysql+pymysql://{DB_USER}:{SAFE_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # Redis & Celery Configuration
    # নোট: আপনার .env ফাইলে ডকার কন্টেইনারের ক্ষেত্রে REDIS_HOST এর ভ্যালু 'redis' অথবা 'host.docker.internal' দিন, অন্যথায় '127.0.0.1' দিন।
    REDIS_HOST = os.environ.get('REDIS_HOST', '127.0.0.1')
    REDIS_PORT = os.environ.get('REDIS_PORT', '6379')
    REDIS_PASSWORD = os.environ.get('REDIS_PASSWORD', '')
    SAFE_REDIS_PASSWORD = quote_plus(REDIS_PASSWORD) if REDIS_PASSWORD else ''
    _REDIS_AUTH = f":{SAFE_REDIS_PASSWORD}@" if SAFE_REDIS_PASSWORD else ''
    REDIS_URL = os.environ.get('REDIS_URL') or f"redis://{_REDIS_AUTH}{REDIS_HOST}:{REDIS_PORT}/0"
    
    CELERY_BROKER_URL = REDIS_URL
    CELERY_RESULT_BACKEND = REDIS_URL

    # File Storage
    UPLOAD_FOLDER = os.environ.get('UPLOAD_FOLDER', os.path.join(os.getcwd(), 'storage', 'uploads'))
    MAX_CONTENT_LENGTH = 1024 * 1024 * 1024  # 1 GB

    # Security
    RATE_LIMIT_REDIS_URL = REDIS_URL
    BCRYPT_LOG_ROUNDS = 12
    FRONTEND_URL = os.environ.get('FRONTEND_URL', 'https://dropnote.tech')

    # WebRTC TURN Relay Configuration (Optional, for strict mobile 4G/5G NATs)
    TURN_URLS = os.environ.get('TURN_URLS', '')
    TURN_USERNAME = os.environ.get('TURN_USERNAME', '')
    TURN_CREDENTIAL = os.environ.get('TURN_CREDENTIAL', '')
    TURN_SHARED_SECRET = os.environ.get('TURN_SHARED_SECRET', '')

    # Screen Share & Interactive Voice Room Capacity (Adaptive Bitrate P2P)
    MAX_SCREEN_PARTICIPANTS = int(os.environ.get('MAX_SCREEN_PARTICIPANTS', '12'))

    # Cloudflare R2 Object Storage (>1 GB Direct Multipart Transfers with Strict $0 Guardrails)
    R2_ENABLED = os.environ.get('R2_ENABLED', 'false').lower() in ('1', 'true', 'yes')
    R2_ACCOUNT_ID = os.environ.get('R2_ACCOUNT_ID', '').strip()
    R2_ENDPOINT_URL = (
        os.environ.get('R2_ENDPOINT_URL', '').strip()
        or (f"https://{os.environ.get('R2_ACCOUNT_ID', '').strip()}.r2.cloudflarestorage.com" if os.environ.get('R2_ACCOUNT_ID', '').strip() else '')
    )
    R2_ACCESS_KEY_ID = os.environ.get('R2_ACCESS_KEY_ID', '').strip()
    R2_SECRET_ACCESS_KEY = os.environ.get('R2_SECRET_ACCESS_KEY', '').strip()
    R2_BUCKET_NAME = os.environ.get('R2_BUCKET_NAME', '').strip()
    R2_REGION = os.environ.get('R2_REGION', 'auto').strip() or 'auto'
    R2_MAX_FILE_BYTES = int(os.environ.get('R2_MAX_FILE_BYTES', str(5 * 1024 * 1024 * 1024)))
    R2_MAX_ACTIVE_BYTES = int(os.environ.get('R2_MAX_ACTIVE_BYTES', str(7 * 1024 * 1024 * 1024)))
    R2_MAX_MONTHLY_CLASS_A_OPS = int(os.environ.get('R2_MAX_MONTHLY_CLASS_A_OPS', '800000'))
    R2_MULTIPART_CHUNK_BYTES = int(os.environ.get('R2_MULTIPART_CHUNK_BYTES', str(16 * 1024 * 1024)))

    # Admin Panel Credentials (not stored in .env)
    ADMIN_EMAIL = 'admin@rupak.co.in'
    ADMIN_PASSWORD = 'Rupak@123456'
import os
import secrets
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("LEDGER_DATA_DIR", BASE_DIR / "本地数据"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
secret_path = DATA_DIR / "会话密钥"
try:
    with secret_path.open("x", encoding="utf-8") as stream:
        stream.write(secrets.token_urlsafe(48))
except FileExistsError:
    pass
SECRET_KEY = secret_path.read_text(encoding="utf-8").strip()
PRIVATE_HOST = os.environ.get("LEDGER_PRIVATE_HOST", "").strip().lower()
LAN_MODE = os.environ.get("LEDGER_LAN_MODE", "").lower() in ("1", "true", "yes")
LAN_IP = os.environ.get("LEDGER_LAN_IP", "").strip()
DEBUG = False
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "testserver"] + ([PRIVATE_HOST] if PRIVATE_HOST else []) + ([LAN_IP] if LAN_IP else [])
if LAN_MODE:
    ALLOWED_HOSTS.append("*")
CSRF_TRUSTED_ORIGINS = [f"https://{PRIVATE_HOST}"] if PRIVATE_HOST else []
if LAN_MODE and LAN_IP:
    CSRF_TRUSTED_ORIGINS.append(f"http://{LAN_IP}")
if PRIVATE_HOST:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SESSION_COOKIE_SECURE = bool(PRIVATE_HOST)
CSRF_COOKIE_SECURE = bool(PRIVATE_HOST)
CSRF_COOKIE_HTTPONLY = True
SESSION_COOKIE_HTTPONLY = True
X_FRAME_OPTIONS = "DENY"
ROOT_URLCONF = "ledger.urls"
WSGI_APPLICATION = "ledger.wsgi.application"
INSTALLED_APPS = ["django.contrib.auth", "django.contrib.contenttypes",
                  "django.contrib.sessions", "django.contrib.messages", "ledger"]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware", "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware", "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware", "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [BASE_DIR / "界面"],
    "APP_DIRS": False,
    "OPTIONS": {"context_processors": ["django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth", "django.contrib.messages.context_processors.messages"]},
}]
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": DATA_DIR / "车辆往来.sqlite3",
                         "OPTIONS": {"timeout": 15, "transaction_mode": "IMMEDIATE",
                                     "init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;"}}}
LANGUAGE_CODE = "zh-hans"
TIME_ZONE = "Asia/Shanghai"
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "home"
LOGOUT_REDIRECT_URL = "login"
SESSION_COOKIE_AGE = 12 * 60 * 60
DATA_UPLOAD_MAX_NUMBER_FIELDS = 20000
FILE_UPLOAD_MAX_MEMORY_SIZE = 18 * 1024 * 1024
FILE_UPLOAD_TEMP_DIR = str(DATA_DIR)
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 10}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

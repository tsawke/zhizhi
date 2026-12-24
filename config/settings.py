import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("ZHIZHI_DATA", BASE_DIR / "work" / "data"))
DEBUG = os.environ.get("ZHIZHI_PRODUCTION") != "1"
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY") or ("local-development-only-zhizhi-5219" if DEBUG else "")
ALLOWED_HOSTS = os.environ.get("DJANGO_HOSTS", "127.0.0.1,localhost,testserver").split(",")
PUBLIC_APPLICATIONS = os.environ.get("ZHIZHI_APPLICATIONS", "1" if DEBUG else "0") == "1"
PREVIEW = os.environ.get("ZHIZHI_PREVIEW", "1") == "1"
OWNER_IDENTITY_SOCKET = os.environ.get("ZHIZHI_IDENTITY_SOCKET", "")
INSTALLED_APPS = [
    "django.contrib.auth", "django.contrib.contenttypes", "django.contrib.sessions",
    "django.contrib.messages", "django.contrib.staticfiles", "ledger",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware", "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware", "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware", "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware", "ledger.middleware.PrivateResponses",
]
ROOT_URLCONF = "config.urls"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request", "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages", "ledger.middleware.shell_context",
    ]},
}]
WSGI_APPLICATION = "config.wsgi.application"
if os.environ.get("POSTGRES_HOST"):
    DATABASES = {"default": {
        "ENGINE": "django.db.backends.postgresql", "NAME": os.environ["POSTGRES_DB"],
        "USER": os.environ["POSTGRES_USER"], "PASSWORD": os.environ["POSTGRES_PASSWORD"],
        "HOST": os.environ["POSTGRES_HOST"], "CONN_MAX_AGE": 60, "CONN_HEALTH_CHECKS": True,
    }}
else:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": DATA_DIR / "zhizhi.sqlite3"}}
AUTH_USER_MODEL = "ledger.Person"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 12}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
LANGUAGE_CODE = "zh-hans"
TIME_ZONE = "Asia/Shanghai"
USE_I18N = USE_TZ = True
STATIC_URL = "/assets/"
STATIC_ROOT = BASE_DIR / "published-assets"
MEDIA_ROOT = DATA_DIR / "uploads"
LOGIN_URL = "signin"
LOGIN_REDIRECT_URL = "home"
SESSION_COOKIE_NAME = "zhizhi_session"
CSRF_COOKIE_NAME = "zhizhi_csrf"
SESSION_COOKIE_AGE = 43200
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = not DEBUG
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https") if not DEBUG else None
SECURE_SSL_REDIRECT = not DEBUG
SECURE_HSTS_SECONDS = 86400 if not DEBUG else 0
SECURE_REFERRER_POLICY = "same-origin"
X_FRAME_OPTIONS = "DENY"
DATA_UPLOAD_MAX_MEMORY_SIZE = FILE_UPLOAD_MAX_MEMORY_SIZE = 1024 * 1024
DATA_UPLOAD_MAX_NUMBER_FILES = 10
FILE_UPLOAD_PERMISSIONS = 0o600
FILE_UPLOAD_DIRECTORY_PERMISSIONS = 0o700
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

ZHIZHI_OWNER_USERNAME = os.environ.get("ZHIZHI_OWNER_USERNAME", "OWNER").strip().upper() or "OWNER"
ZHIZHI_PUBLIC_HOST = os.environ.get("ZHIZHI_PUBLIC_HOST", "").strip()
OWNER_PASSWORD_URL = os.environ.get("ZHIZHI_OWNER_PASSWORD_URL", "").strip()

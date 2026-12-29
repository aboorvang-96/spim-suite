from pathlib import Path
from decouple import config
import dj_database_url
import os
from corsheaders.defaults import default_headers

BASE_DIR = Path(__file__).resolve().parent.parent

# -------------------------------------------------------------------
# SECURITY
# -------------------------------------------------------------------

SECRET_KEY = config(
    'SECRET_KEY',
    default='django-production-secret-key-spim-suite'
)

DEBUG = config('DEBUG', cast=bool, default=False)

ALLOWED_HOSTS = ['*']

# Required when DEBUG=False
CSRF_TRUSTED_ORIGINS = [
    'https://spim-suite-production.up.railway.app',
    'https://spim-lite.vercel.app',
]

# Security settings for production
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
# -------------------------------------------------------------------
# INSTALLED APPS
# -------------------------------------------------------------------

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    # Project Apps
    'accounts',
    'dashboard',
    'finance',
    'projects',
    'clients',
    'invoices',
    'employees',
    'reports',
    'branches',
    'categories',
    'income',
    'transactions',
    'attendance',
    'material_stock',
    'api',

    # Third Party Apps
    'whitenoise.runserver_nostatic',
    'widget_tweaks',
    'corsheaders',
]

# -------------------------------------------------------------------
# MIDDLEWARE
# -------------------------------------------------------------------

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',

    # Logs requests slower than 2 s (config/middleware.py)
    'config.middleware.SlowRequestMiddleware',

    # WhiteNoise
    'whitenoise.middleware.WhiteNoiseMiddleware',

    # CORS
    'corsheaders.middleware.CorsMiddleware',

    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

# -------------------------------------------------------------------
# CORS
# -------------------------------------------------------------------

CORS_ALLOWED_ORIGINS = [
    'http://localhost:8081',
    'http://127.0.0.1:8081',
    'http://localhost:19006',
    'http://127.0.0.1:19006',
    'https://spim-suite.railway.app',
    'https://spim-lite.vercel.app',
]

CORS_ALLOW_CREDENTIALS = False

CORS_URLS_REGEX = r'^/api/.*$'

# SPIM Lite sends a custom App-Version header on every request (version
# gate). Browsers preflight custom headers, so it must be allowed here or
# every web/PWA request fails CORS and surfaces as "network error".
CORS_ALLOW_HEADERS = (*default_headers, 'app-version')

# -------------------------------------------------------------------
# URLS & AUTH
# -------------------------------------------------------------------

ROOT_URLCONF = 'config.urls'

WSGI_APPLICATION = 'config.wsgi.application'

AUTH_USER_MODEL = 'accounts.User'

LOGIN_URL = '/auth/login/'
LOGIN_REDIRECT_URL = '/dashboard/'
LOGOUT_REDIRECT_URL = '/auth/login/'

# -------------------------------------------------------------------
# TEMPLATES
# -------------------------------------------------------------------

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                # Injects `today_ist` / `today_ist_iso` (Asia/Kolkata "today")
                # into every template so <input type="date"> can render
                # max="{{ today_ist_iso }}" without each view plumbing it.
                'accounts.date_utils.today_ist_context',
            ],
        },
    },
]

# -------------------------------------------------------------------
# DATABASE — uses os.environ directly so Railway vars are always read
# -------------------------------------------------------------------

DATABASES = {
    'default': dj_database_url.parse(
        os.environ['DATABASE_URL'],
        conn_max_age=600,
        ssl_require=True,
    )
}

# -------------------------------------------------------------------
# INTERNATIONALIZATION
# -------------------------------------------------------------------

LANGUAGE_CODE = 'en-in'

TIME_ZONE = 'Asia/Kolkata'

USE_I18N = True
USE_TZ = True

# -------------------------------------------------------------------
# CURRENCY SETTINGS
# -------------------------------------------------------------------

CURRENCY_SYMBOL = '₹'
CURRENCY_CODE = 'INR'

# -------------------------------------------------------------------
# SPIM LITE APP VERSION GATE
# -------------------------------------------------------------------
# Single source of truth for the SPIM Lite (mobile APK) version policy.
# Bumping either value here is the ONLY change needed to shift the gate;
# all API-side checks read from these constants via api.version_check.
#
#   CURRENT_APP_VERSION        — latest APK build published to users.
#   MINIMUM_SUPPORTED_VERSION  — oldest APK still allowed to hit the API.
#                                Anything older is force-updated (HTTP 426).
SPIM_LITE_CURRENT_APP_VERSION       = "2.0.0"
# MINIMUM lowered from "2.0.0" → "1.0.0". The APK in production identifies
# as a pre-2.0.0 build and was hitting HTTP 426 across every mobile
# endpoint. Dropping the floor to 1.0.0 admits the deployed build while
# still rejecting requests with missing/malformed App-Version headers
# (parse_version returns None for those and _wrapped still rejects).
# Bump this back up in the same commit that ships the next APK rebuild.
SPIM_LITE_MINIMUM_SUPPORTED_VERSION = "1.0.0"

# Master switch for the App-Version gate. Kept ON so unversioned or
# malformed clients are still rejected; only the floor was lowered.
SPIM_LITE_ENFORCE_VERSION_GATE = True

# -------------------------------------------------------------------
# STATIC FILES
# -------------------------------------------------------------------

STATIC_URL = '/static/'

STATICFILES_DIRS = [
    BASE_DIR / 'static'
]

STATIC_ROOT = BASE_DIR / 'staticfiles'

STATICFILES_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'

# -------------------------------------------------------------------
# MEDIA FILES
# -------------------------------------------------------------------

MEDIA_URL = '/media/'

MEDIA_ROOT = BASE_DIR / 'media'

# S3-compatible object storage (Railway Bucket) for uploaded media such as
# Employee.photo. Railway's web-service filesystem is ephemeral, so uploads
# must NOT live on local disk in production. Enabled only when a bucket name
# is configured; without it (local dev) media falls back to MEDIA_ROOT above.
# Railway's own Bucket variables (BUCKET, ENDPOINT, ACCESS_KEY_ID, ...) can be
# referenced into the AWS_* names below, which are read first.
_S3_BUCKET = os.environ.get('AWS_STORAGE_BUCKET_NAME') or os.environ.get('AWS_S3_BUCKET_NAME')
if _S3_BUCKET:
    DEFAULT_FILE_STORAGE = 'storages.backends.s3boto3.S3Boto3Storage'
    AWS_STORAGE_BUCKET_NAME = _S3_BUCKET
    AWS_ACCESS_KEY_ID       = os.environ.get('AWS_ACCESS_KEY_ID', '')
    AWS_SECRET_ACCESS_KEY   = os.environ.get('AWS_SECRET_ACCESS_KEY', '')
    AWS_S3_ENDPOINT_URL     = os.environ.get('AWS_S3_ENDPOINT_URL') or os.environ.get('AWS_ENDPOINT_URL') or None
    AWS_S3_REGION_NAME      = os.environ.get('AWS_S3_REGION_NAME') or os.environ.get('AWS_DEFAULT_REGION') or 'auto'
    AWS_S3_ADDRESSING_STYLE = 'virtual'
    AWS_S3_SIGNATURE_VERSION = 's3v4'
    AWS_DEFAULT_ACL         = None
    AWS_S3_FILE_OVERWRITE   = False
    # Private bucket: files are served through signed URLs valid for 7 days.
    AWS_QUERYSTRING_AUTH    = True
    AWS_QUERYSTRING_EXPIRE  = 7 * 24 * 60 * 60

# -------------------------------------------------------------------
# ATTENDANCE TRACKING CUTOFF (business constant)
# Attendance marking began on this date (first AttendanceRecord in
# production: 2026-07-01). Salary cycles that end before it pay nothing, and
# a cycle that straddles it is prorated from this date. See
# employees/paid_days.py::paid_window. Set to None to disable the gate.
# -------------------------------------------------------------------
from datetime import date as _date
ATTENDANCE_TRACKING_STARTED_ON = _date(2026, 7, 1)

# -------------------------------------------------------------------
# LOGGING
# -------------------------------------------------------------------

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '[{asctime}] {levelname} {name}: {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
    },
    'loggers': {
        # Full tracebacks for 500s go to stdout so Railway log view surfaces
        # them. Django normally only emits django.request errors when
        # DEBUG=False, which is this deployment's case.
        'django.request': {
            'handlers': ['console'],
            'level': 'ERROR',
            'propagate': False,
        },
        'django': {
            'handlers': ['console'],
            'level': 'WARNING',
            'propagate': False,
        },
        'spim.slow': {'handlers': ['console'], 'level': 'WARNING', 'propagate': False},
    },
}

# -------------------------------------------------------------------
# DEFAULT AUTO FIELD
# -------------------------------------------------------------------

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
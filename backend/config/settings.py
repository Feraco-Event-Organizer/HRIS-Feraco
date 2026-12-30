"""Django settings for the HRIS backend."""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_env(path):
    """Load KEY=VALUE pairs from a .env file without overwriting the real env."""
    try:
        with open(path, encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                key, value = line.split('=', 1)
                os.environ.setdefault(key.strip(), value.strip())
    except FileNotFoundError:
        pass


_load_env(BASE_DIR.parent / '.env')

SECRET_KEY = os.environ.get('DJANGO_SECRET_KEY', 'dev-insecure-change-me')
DEBUG = os.environ.get('DJANGO_DEBUG', 'true').lower() == 'true'
ALLOWED_HOSTS = [h for h in os.environ.get('DJANGO_ALLOWED_HOSTS', 'localhost,127.0.0.1').split(',') if h]

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'rest_framework',
    'corsheaders',
    'django_filters',
    'apps.accounts',
    'apps.personnel',
    'apps.audit',
    'apps.leaves',
    'apps.reimbursement',
    'apps.recruitment',
    'apps.freelance',
    'apps.payroll',
    'apps.onboarding',
    'apps.announcements',
    'apps.notifications',
    'apps.kms',
]

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'
ASGI_APPLICATION = 'config.asgi.application'

# Environment: 'development' | 'production'. Controls defaults (storage bucket,
# security flags). The database backend is chosen explicitly by DB_ENGINE.
APP_ENV = os.environ.get('APP_ENV', 'development').lower()

# DB_ENGINE: 'sqlite' (tests/quick local) | 'postgresql' (local PostgreSQL) |
# 'supabase' (Supabase PostgreSQL). Defaults to supabase in production,
# postgresql otherwise.
_db = os.environ.get('DB_ENGINE', '').strip().lower() or (
    'supabase' if APP_ENV == 'production' else 'postgresql'
)
if _db == 'sqlite':
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }
elif _db == 'supabase':
    # Supabase PostgreSQL — credentials from server env vars only.
    _missing = [k for k in ('SUPABASE_DB_NAME', 'SUPABASE_DB_USER', 'SUPABASE_DB_PASSWORD', 'SUPABASE_DB_HOST') if not os.environ.get(k)]
    if _missing:
        raise RuntimeError(f'Missing Supabase DB env vars: {", ".join(_missing)}')
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.environ['SUPABASE_DB_NAME'],
            'USER': os.environ['SUPABASE_DB_USER'],
            'PASSWORD': os.environ['SUPABASE_DB_PASSWORD'],
            'HOST': os.environ['SUPABASE_DB_HOST'],
            'PORT': os.environ.get('SUPABASE_DB_PORT', '5432'),
            'CONN_MAX_AGE': 60,
        }
    }
else:
    # Local PostgreSQL.
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.environ.get('DB_NAME', os.environ.get('POSTGRES_DB', 'hris_dev')),
            'USER': os.environ.get('DB_USER', os.environ.get('POSTGRES_USER', 'postgres')),
            'PASSWORD': os.environ.get('DB_PASSWORD', os.environ.get('POSTGRES_PASSWORD', '')),
            'HOST': os.environ.get('DB_HOST', os.environ.get('POSTGRES_HOST', 'localhost')),
            'PORT': os.environ.get('DB_PORT', os.environ.get('POSTGRES_PORT', '5432')),
            'CONN_MAX_AGE': 60,
        }
    }

# Supabase — storage + auth metadata (service key is backend-only).
SUPABASE_URL = os.environ.get('SUPABASE_URL', '')
SUPABASE_SECRET_KEY = os.environ.get('SUPABASE_SECRET_KEY', '')

# Object storage backend (apps.personnel.storage): 'supabase' or 'r2'.
# R2 uses ONE bucket; the logical bucket names below become key prefixes.
STORAGE_BACKEND = os.environ.get('STORAGE_BACKEND', 'supabase').strip().lower()
R2_ACCOUNT_ID = os.environ.get('R2_ACCOUNT_ID', '')
R2_ACCESS_KEY_ID = os.environ.get('R2_ACCESS_KEY_ID', '')
R2_SECRET_ACCESS_KEY = os.environ.get('R2_SECRET_ACCESS_KEY', '')
R2_BUCKET = os.environ.get('R2_BUCKET', '')

SUPABASE_STORAGE_BUCKET = os.environ.get(
    'SUPABASE_STORAGE_BUCKET',
    'employee-documents' if APP_ENV == 'production' else 'employee-documents-dev',
)
REIMBURSEMENT_STORAGE_BUCKET = os.environ.get(
    'REIMBURSEMENT_STORAGE_BUCKET',
    'reimbursement-documents' if APP_ENV == 'production' else 'reimbursement-documents-dev',
)
RECRUITMENT_STORAGE_BUCKET = os.environ.get(
    'RECRUITMENT_STORAGE_BUCKET',
    'recruitment-cvs' if APP_ENV == 'production' else 'recruitment-cvs-dev',
)
ONBOARDING_STORAGE_BUCKET = os.environ.get(
    'ONBOARDING_STORAGE_BUCKET',
    'employee-documents' if APP_ENV == 'production' else 'employee-documents-dev',
)
# Announcement attachments live under the `announcements/` prefix.
ANNOUNCEMENT_STORAGE_BUCKET = os.environ.get(
    'ANNOUNCEMENT_STORAGE_BUCKET',
    'employee-documents' if APP_ENV == 'production' else 'employee-documents-dev',
)

AUTH_USER_MODEL = 'accounts.User'

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
]

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Asia/Jakarta'
USE_I18N = True
USE_TZ = True

STATIC_URL = 'static/'
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# DRF — session/cookie auth (secure server-side), JSON only.
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'rest_framework.authentication.SessionAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_FILTER_BACKENDS': [
        'django_filters.rest_framework.DjangoFilterBackend',
        'rest_framework.filters.SearchFilter',
        'rest_framework.filters.OrderingFilter',
    ],
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 20,
    'DEFAULT_RENDERER_CLASSES': [
        'rest_framework.renderers.JSONRenderer',
    ],
}

# CORS — cookie-based session auth requires explicit origins + credentials.
from corsheaders.defaults import default_headers  # noqa: E402

CORS_ALLOWED_ORIGINS = [
    o for o in (os.environ.get('CORS_ALLOWED_ORIGINS') or 'http://localhost:3000,http://localhost:3001,http://localhost:3002').split(',') if o
]
CORS_ALLOW_CREDENTIALS = True
CORS_ALLOW_HEADERS = list(default_headers) + ['x-csrftoken']
CSRF_TRUSTED_ORIGINS = [
    o for o in (os.environ.get('CSRF_TRUSTED_ORIGINS') or 'http://localhost:3000,http://localhost:3001,http://localhost:3002').split(',') if o
]

# Public base URL of the HRIS (frontend + /api on the same host behind Nginx),
# used for absolute links inside notification emails.
HRIS_PUBLIC_URL = (
    os.environ.get('HRIS_PUBLIC_URL') or (CORS_ALLOWED_ORIGINS[0] if CORS_ALLOWED_ORIGINS else '')
).rstrip('/')

# Login brute-force lockout (apps.accounts.throttle): max failed logins per
# email and per IP within the window.
LOGIN_FAILURE_LIMIT = int(os.environ.get('LOGIN_FAILURE_LIMIT', '5'))
LOGIN_FAILURE_WINDOW_MINUTES = int(os.environ.get('LOGIN_FAILURE_WINDOW_MINUTES', '15'))

# Lupa password (apps.accounts.password_reset): link lifetime in seconds and
# how many links per account / per IP within the window.
PASSWORD_RESET_TIMEOUT = int(os.environ.get('PASSWORD_RESET_TIMEOUT', '3600'))
PASSWORD_RESET_LIMIT = int(os.environ.get('PASSWORD_RESET_LIMIT', '3'))
PASSWORD_RESET_IP_LIMIT = int(os.environ.get('PASSWORD_RESET_IP_LIMIT', '10'))
PASSWORD_RESET_WINDOW_MINUTES = int(os.environ.get('PASSWORD_RESET_WINDOW_MINUTES', '15'))

# Sales CRM (apps.leaves.integrations): shared key, 32+ characters. Empty = endpoint off.
CRM_INTEGRATION_KEY = os.environ.get('CRM_INTEGRATION_KEY', '').strip()

# Email (freelance task reminders). Console backend prints to stderr in dev;
# set EMAIL_BACKEND=smtp + SMTP_* in production env to actually deliver.
EMAIL_BACKEND = os.environ.get('EMAIL_BACKEND', 'django.core.mail.backends.console.EmailBackend')
EMAIL_HOST = os.environ.get('EMAIL_HOST', '')
EMAIL_PORT = int(os.environ.get('EMAIL_PORT', '587') or 587)
EMAIL_HOST_USER = os.environ.get('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = os.environ.get('EMAIL_HOST_PASSWORD', '')
EMAIL_USE_TLS = os.environ.get('EMAIL_USE_TLS', 'true').lower() == 'true'
EMAIL_USE_SSL = os.environ.get('EMAIL_USE_SSL', 'false').lower() == 'true'
DEFAULT_FROM_EMAIL = os.environ.get('DEFAULT_FROM_EMAIL', 'HRIS Feraco <hris.noreply@feraco.co.id>')
# Never let a slow SMTP server hang a worker (seconds).
EMAIL_TIMEOUT = int(os.environ.get('EMAIL_TIMEOUT', '15') or 15)

SESSION_COOKIE_SAMESITE = 'Lax'
CSRF_COOKIE_SAMESITE = 'Lax'
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = False  # JS must read the token value for the X-CSRFToken header

# Production HTTPS behind a reverse proxy (nginx).
if APP_ENV == 'production':
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

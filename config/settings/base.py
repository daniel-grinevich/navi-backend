# ruff: noqa: ERA001, E501
"""Base settings to build other settings files upon."""

import os
from datetime import timedelta
from pathlib import Path

import environ
from celery.schedules import crontab
from corsheaders.defaults import default_headers

BASE_DIR = Path(__file__).resolve(strict=True).parent.parent.parent
# navi_backend/
APPS_DIR = BASE_DIR / "navi_backend"
env = environ.Env()

READ_DOT_ENV_FILE = env.bool("DJANGO_READ_DOT_ENV_FILE", default=False)
if READ_DOT_ENV_FILE:
    # OS environment variables take precedence over variables from .env
    env.read_env(str(BASE_DIR / ".env"))

# GENERAL
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#debug
DEBUG = env.bool("DJANGO_DEBUG", False)
# Local time zone. Choices are
# http://en.wikipedia.org/wiki/List_of_tz_zones_by_name
# though not all of them may be available with every OS.
# In Windows, this must be set to your system time zone.
TIME_ZONE = "UTC"
# https://docs.djangoproject.com/en/dev/ref/settings/#language-code
LANGUAGE_CODE = "en-us"
# https://docs.djangoproject.com/en/dev/ref/settings/#languages
# from django.utils.translation import gettext_lazy as _
# LANGUAGES = [
#     ('en', _('English')),
#     ('fr-fr', _('French')),
#     ('pt-br', _('Portuguese')),
# ]
# https://docs.djangoproject.com/en/dev/ref/settings/#site-id
SITE_ID = 1
# https://docs.djangoproject.com/en/dev/ref/settings/#use-i18n
USE_I18N = True
# https://docs.djangoproject.com/en/dev/ref/settings/#use-tz
USE_TZ = True
# https://docs.djangoproject.com/en/dev/ref/settings/#locale-paths
LOCALE_PATHS = [str(BASE_DIR / "locale")]

# DATABASES
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#databases
DATABASES = {"default": env.db("DATABASE_URL")}


# If POSTGRES_PASSWORD_FILE is set, read the password from the file
if "POSTGRES_PASSWORD_FILE" in os.environ:
    try:
        from pathlib import Path

        with Path(os.environ["POSTGRES_PASSWORD_FILE"]).open() as f:
            DATABASES["default"]["PASSWORD"] = f.read().strip()
    except OSError as e:
        import logging

        logging.getLogger(__name__).warning("Failed to read password file: %s", e)

DATABASES["default"]["ATOMIC_REQUESTS"] = True
# Thin wrapper around the postgresql engine that exports query/connection
# metrics (django_db_*) to Prometheus
DATABASES["default"]["ENGINE"] = "django_prometheus.db.backends.postgresql"
# Don't touch the DB at import time to export migration state; the PreSync
# migrate job owns that concern
PROMETHEUS_EXPORT_MIGRATIONS = False

# Celery config
CELERY_BROKER_URL = env("CELERY_BROKER_URL", default="redis://redis:6379/0")
CELERY_RESULT_BACKEND = env("CELERY_RESULT_BACKEND", default="redis://redis:6379/0")
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = TIME_ZONE
# Workers use our dictConfig (see navi_backend/core/logging/celery.py);
# backup for the setup_logging signal so Celery never reformats the root logger
CELERY_WORKER_HIJACK_ROOT_LOGGER = False
# Without these, each worker forks one child per *node* CPU (it can't see the
# pod's CPU limit), i.e. 4+ copies of Django per pod -> OOM at the 512Mi limit.
CELERY_WORKER_CONCURRENCY = env.int("CELERY_WORKER_CONCURRENCY", default=2)
# Recycle a child once its RSS passes this many KiB (WeasyPrint PDFs bloat it).
CELERY_WORKER_MAX_MEMORY_PER_CHILD = env.int(
    "CELERY_WORKER_MAX_MEMORY_PER_CHILD",
    default=200_000,
)
# All tasks use the single default queue; every worker consumes it. If a task
# ever needs isolation (dedicated workers), add CELERY_TASK_QUEUES/ROUTES here
# rather than queue= at call sites or -Q in start scripts.
CELERY_BEAT_SCHEDULE = {
    "expire-inactive-loyalty-points": {
        "task": "navi_backend.awards.tasks.expire_inactive_points_task",
        "schedule": crontab(hour="3", minute="15"),
    },
    "cancel-abandoned-reward-orders": {
        "task": "navi_backend.orders.tasks.cancel_abandoned_reward_orders_task",
        "schedule": crontab(minute="*/10"),
    },
    "refresh-effective-tax-rates": {
        "task": "navi_backend.payments.tasks.refresh_effective_tax_rates",
        # Nightly at 03:00; jurisdiction rates change rarely, so daily is ample.
        "schedule": crontab(hour="3", minute="0"),
    },
    "purge-old-device-events": {
        "task": "navi_backend.devices.tasks.purge_old_device_events",
        "schedule": crontab(hour="3", minute="30"),
    },
}
# How long an order may hold reward points while the customer has no card saved.
ABANDONED_REWARD_ORDER_MINUTES = env.int("ABANDONED_REWARD_ORDER_MINUTES", default=30)
# How long the device event log (connects, claims, brews, ...) is kept.
DEVICE_EVENT_RETENTION_DAYS = env.int("DEVICE_EVENT_RETENTION_DAYS", default=30)

# https://docs.djangoproject.com/en/stable/ref/settings/#std:setting-DEFAULT_AUTO_FIELD
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# URLS
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#root-urlconf
ROOT_URLCONF = "config.urls"
# https://docs.djangoproject.com/en/dev/ref/settings/#wsgi-application
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"
# APPS
# ------------------------------------------------------------------------------
DJANGO_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.sites",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # "django.contrib.humanize", # Handy template tags
    "django.contrib.admin",
    "django.forms",
]
THIRD_PARTY_APPS = [
    "channels",
    "crispy_forms",
    "crispy_bootstrap5",
    "allauth",
    "allauth.account",
    "allauth.mfa",
    "allauth.socialaccount",
    "rest_framework",
    "rest_framework_simplejwt",
    "rest_framework_simplejwt.token_blacklist",
    "corsheaders",
    "drf_spectacular",
    "django_celery_beat",
    "storages",
    "django_prometheus",
]

LOCAL_APPS = [
    "navi_backend.core",
    "navi_backend.users.apps.UsersConfig",
    "navi_backend.menu",
    "navi_backend.payments",
    "navi_backend.orders",
    "navi_backend.notifications.apps.NotificationsConfig",
    "navi_backend.devices",
    "navi_backend.awards.apps.AwardsConfig",
]
# https://docs.djangoproject.com/en/dev/ref/settings/#installed-apps
INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

# MIGRATIONS
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#migration-modules
MIGRATION_MODULES = {"sites": "navi_backend.contrib.sites.migrations"}

# AUTHENTICATION
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#authentication-backends
AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]
# https://docs.djangoproject.com/en/dev/ref/settings/#auth-user-model
AUTH_USER_MODEL = "users.User"
# https://docs.djangoproject.com/en/dev/ref/settings/#login-redirect-url
LOGIN_REDIRECT_URL = "users:redirect"
# https://docs.djangoproject.com/en/dev/ref/settings/#login-url
LOGIN_URL = "account_login"

# PASSWORDS
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#password-hashers
PASSWORD_HASHERS = [
    # https://docs.djangoproject.com/en/dev/topics/auth/passwords/#using-argon2-with-django
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher",
    "django.contrib.auth.hashers.BCryptSHA256PasswordHasher",
]

# Payment
STRIPE_API_KEY = os.getenv("STRIPE_API_KEY")
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET")
STRIPE_PUBLISHABLE_KEY = env("STRIPE_PUBLISHABLE_KEY", default="")

# Tax rates are pulled per NaviPort jurisdiction from TaxJar by a nightly job
# and cached in the EffectiveTaxRate table; the scan-time charge reads the
# cached rate instead of calling a tax API in the Pi's critical path.
TAXJAR_API_KEY = env("TAXJAR_API_KEY", default="")
# https://docs.djangoproject.com/en/dev/ref/settings/#auth-password-validators
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# MIDDLEWARE
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#middleware
MIDDLEWARE = [
    # Outermost pair: Before starts the request timer, After (last in the
    # list) records it — together they measure the whole stack
    "django_prometheus.middleware.PrometheusBeforeMiddleware",
    # Early so every log line is tagged with a request_id, and (response
    # phase runs in reverse) the log context is cleared after everything else
    "navi_backend.core.middleware.RequestLogContextMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "django_prometheus.middleware.PrometheusAfterMiddleware",
]

# STATIC
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#static-root
STATIC_ROOT = str(BASE_DIR / "staticfiles")
# https://docs.djangoproject.com/en/dev/ref/settings/#static-url
STATIC_URL = "/static/"
# https://docs.djangoproject.com/en/dev/ref/contrib/staticfiles/#std:setting-STATICFILES_DIRS
STATICFILES_DIRS = [str(APPS_DIR / "static")]
# https://docs.djangoproject.com/en/dev/ref/contrib/staticfiles/#staticfiles-finders
STATICFILES_FINDERS = [
    "django.contrib.staticfiles.finders.FileSystemFinder",
    "django.contrib.staticfiles.finders.AppDirectoriesFinder",
]

# MEDIA
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#media-root
MEDIA_ROOT = str(APPS_DIR / "media")
# https://docs.djangoproject.com/en/dev/ref/settings/#media-url
MEDIA_URL = "/media/"

# OBJECT STORAGE (S3-compatible)
# ------------------------------------------------------------------------------
# S3-compatible storage for user media/uploads. All values come from the env so
# the same code targets Cloudflare R2 (production) and in-cluster MinIO (staging).
# staging.py / production.py set STORAGES["default"] = S3_MEDIA_STORAGE; local and
# test keep filesystem storage. Buckets are PRIVATE, so files are served via
# short-lived presigned URLs (AWS_QUERYSTRING_AUTH).
AWS_ACCESS_KEY_ID = env("S3_ACCESS_KEY_ID", default="")
AWS_SECRET_ACCESS_KEY = env("S3_SECRET_ACCESS_KEY", default="")
AWS_STORAGE_BUCKET_NAME = env("S3_BUCKET_NAME", default="")
AWS_S3_ENDPOINT_URL = env("S3_ENDPOINT_URL", default="")
AWS_S3_REGION_NAME = env("S3_REGION", default="auto")
AWS_S3_SIGNATURE_VERSION = "s3v4"
AWS_S3_ADDRESSING_STYLE = "path"  # R2 and MinIO both prefer path-style URLs
AWS_DEFAULT_ACL = None  # private bucket; no per-object ACLs
AWS_QUERYSTRING_AUTH = True  # serve media via signed, expiring URLs
AWS_QUERYSTRING_EXPIRE = env.int("S3_QUERYSTRING_EXPIRE", default=3600)
S3_MEDIA_STORAGE = {"BACKEND": "storages.backends.s3.S3Storage"}

# TEMPLATES
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#templates
TEMPLATES = [
    {
        # https://docs.djangoproject.com/en/dev/ref/settings/#std:setting-TEMPLATES-BACKEND
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        # https://docs.djangoproject.com/en/dev/ref/settings/#dirs
        "DIRS": [str(APPS_DIR / "templates")],
        # https://docs.djangoproject.com/en/dev/ref/settings/#app-dirs
        "APP_DIRS": True,
        "OPTIONS": {
            # https://docs.djangoproject.com/en/dev/ref/settings/#template-context-processors
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.template.context_processors.i18n",
                "django.template.context_processors.media",
                "django.template.context_processors.static",
                "django.template.context_processors.tz",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

# https://docs.djangoproject.com/en/dev/ref/settings/#form-renderer
FORM_RENDERER = "django.forms.renderers.TemplatesSetting"

# http://django-crispy-forms.readthedocs.io/en/latest/install.html#template-packs
CRISPY_TEMPLATE_PACK = "bootstrap5"
CRISPY_ALLOWED_TEMPLATE_PACKS = "bootstrap5"

# FIXTURES
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#fixture-dirs
FIXTURE_DIRS = (str(APPS_DIR / "fixtures"),)

# SECURITY
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#session-cookie-httponly
# https://docs.djangoproject.com/en/dev/ref/settings/#csrf-cookie-httponly
CSRF_COOKIE_SECURE = False  # OK for local dev over HTTP
CSRF_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = False
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_HTTPONLY = False
CSRF_COOKIE_DOMAIN = None
# https://docs.djangoproject.com/en/dev/ref/settings/#x-frame-options
X_FRAME_OPTIONS = "DENY"

# SIMPLE JWT
SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=5),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=7),
    "ALGORITHM": "HS256",
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "AUTH_COOKIE_HTTPONLY": True,
    "AUTH_COOKIE_SECURE": False,
    "AUTH_COOKIE_SAMESITE": "Lax",
    "AUTH_COOKIE_DOMAIN": None,
    "AUTH_COOKIE_ACCESS": os.getenv("ACCESS_TOKEN", default="access_token"),
    "AUTH_COOKIE_REFRESH": os.getenv("REFRESH_TOKEN", default="refresh_token"),
    "AUTH_COOKIE_USE_CSRF": True,
}

# GOOGLE OAUTH
# ------------------------------------------------------------------------------
# Credentials from the Google Cloud Console OAuth 2.0 client (Web application).
# REDIRECT_URI must exactly match an "Authorized redirect URI" registered there
# and point at this backend's callback. FRONTEND_URL is where the callback
# sends the browser after setting the auth cookies.
# This pod's own IP, via the Downward API (rainbow-road navi/base/navi-api.yaml).
# Prometheus scrapes /metrics at it; see navi_backend.core.views.internal_metrics.
POD_IP = env("POD_IP", default="")

GOOGLE_OAUTH_CLIENT_ID = env("GOOGLE_OAUTH_CLIENT_ID", default="")
GOOGLE_OAUTH_CLIENT_SECRET = env("GOOGLE_OAUTH_CLIENT_SECRET", default="")
GOOGLE_OAUTH_REDIRECT_URI = env(
    "GOOGLE_OAUTH_REDIRECT_URI",
    default="http://localhost:8000/api/oauth/google/callback/",
)
FRONTEND_URL = env("FRONTEND_URL", default="http://localhost:5173")
# Public origin of THIS backend -- used to build absolute magic-link URLs that
# the browser opens to have cookies set before redirecting to FRONTEND_URL.
BACKEND_URL = env("BACKEND_URL", default="http://localhost:8000")

# NAVI PORTS
# ------------------------------------------------------------------------------
# Rough seconds per drink in a port's queue, used for the customer-facing wait
# estimate on the sticker deep link (est_wait_seconds = queue_length * this).
NAVI_PORT_SECONDS_PER_DRINK = env.int("NAVI_PORT_SECONDS_PER_DRINK", default=90)

# SMS (passwordless OTP + notifications)
# ------------------------------------------------------------------------------
# "console" (default) just logs the message -- fine for local dev. Set to
# "twilio" and provide the credentials below to actually send texts.
SMS_BACKEND = env("SMS_BACKEND", default="console")
TWILIO_ACCOUNT_SID = env("TWILIO_ACCOUNT_SID", default="")
TWILIO_AUTH_TOKEN = env("TWILIO_AUTH_TOKEN", default="")
TWILIO_FROM_NUMBER = env("TWILIO_FROM_NUMBER", default="")

# EMAIL
# ------------------------------------------------------------------------------
# https://docs.djangoproject.com/en/dev/ref/settings/#email-backend
EMAIL_BACKEND = env(
    "DJANGO_EMAIL_BACKEND",
    default="django.core.mail.backends.smtp.EmailBackend",
)
EMAIL_HOST = env("EMAIL_HOST", default="localhost")
EMAIL_PORT = env("EMAIL_PORT", default="587")
# https://docs.djangoproject.com/en/dev/ref/settings/#email-timeout
EMAIL_TIMEOUT = 5

# SMS
# ------------------------------------------------------------------------------
# Selects the SMS delivery backend (see notifications.services.sms). "console"
# just logs (dev default); "twilio" sends for real and marks SMS "available" so
# the frontend surfaces the SMS notification toggles.
SMS_BACKEND = env("SMS_BACKEND", default="console")

# ADMIN
# ------------------------------------------------------------------------------
# Django Admin URL.
ADMIN_URL = "admin/"
# https://docs.djangoproject.com/en/dev/ref/settings/#admins
# Comma-separated emails. Only mailed when DJANGO_ERROR_EMAILS is on (production).
ADMINS = [(email, email) for email in env.list("DJANGO_ADMINS", default=[])]
# https://docs.djangoproject.com/en/dev/ref/settings/#managers
MANAGERS = ADMINS
# https://cookiecutter-django.readthedocs.io/en/latest/settings.html#other-environment-settings
# Force the `admin` sign in process to go through the `django-allauth` workflow
DJANGO_ADMIN_FORCE_ALLAUTH = env.bool("DJANGO_ADMIN_FORCE_ALLAUTH", default=False)

# LOGGING
# ------------------------------------------------------------------------------
# Deployment environment stamped onto every log line (see StaticFieldsFilter)
# and reused by Sentry later. Overridden in staging.py / production.py.
ENVIRONMENT = "local"
# https://docs.djangoproject.com/en/dev/ref/settings/#logging
# See https://docs.djangoproject.com/en/dev/topics/logging for
# more details on how to customize your logging configuration.
# JSON lines to stdout (Loki-ready). All handlers live on the root logger;
# app code just uses logging.getLogger(__name__) and propagation does the rest.
# local.py swaps the formatter to "plain" for readable dev output.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "log_context": {"()": "navi_backend.core.logging.filters.LogContextFilter"},
        "static_fields": {
            "()": "navi_backend.core.logging.filters.StaticFieldsFilter",
        },
    },
    "formatters": {
        "json": {
            "()": "navi_backend.core.logging.formatters.JSONFormatter",
            "fmt_keys": {
                "level": "levelname",
                "logger": "name",
                "module": "module",
                "line": "lineno",
                "process": "process",
            },
        },
        "plain": {
            "format": "%(levelname)s %(asctime)s %(name)s req=%(request_id)s %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",
            "filters": ["log_context", "static_fields"],
            "formatter": "json",
        },
    },
    "root": {"level": "INFO", "handlers": ["console"]},
    "loggers": {
        # Replaces Django's default "django" logger, which mails ADMINS on every
        # error; records still reach root's console. Production opts back in to
        # 500 emails via DJANGO_ERROR_EMAILS.
        "django": {"handlers": [], "level": "INFO"},
    },
}

REDIS_URL = env("REDIS_URL", default="redis://redis:6379/0")
REDIS_SSL = REDIS_URL.startswith("rediss://")

# CACHES
# ------------------------------------------------------------------------------
# Safe default so caching works in every environment. `production` overrides this
# with a shared Redis cache and `test` swaps in a dummy cache for isolation.
# https://docs.djangoproject.com/en/dev/ref/settings/#caches
CACHES = {
    "default": {
        "BACKEND": "django_prometheus.cache.backends.locmem.LocMemCache",
        "LOCATION": "",
    },
}

# Django Channels
# ------------------------------------------------------------------------------
CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {"hosts": [REDIS_URL]},
    }
}


# django-allauth
# ------------------------------------------------------------------------------
ACCOUNT_ALLOW_REGISTRATION = env.bool("DJANGO_ACCOUNT_ALLOW_REGISTRATION", True)
# https://docs.allauth.org/en/latest/account/configuration.html
ACCOUNT_AUTHENTICATION_METHOD = "email"
# https://docs.allauth.org/en/latest/account/configuration.html
ACCOUNT_EMAIL_REQUIRED = True
# https://docs.allauth.org/en/latest/account/configuration.html
ACCOUNT_USERNAME_REQUIRED = False
# https://docs.allauth.org/en/latest/account/configuration.html
ACCOUNT_USER_MODEL_USERNAME_FIELD = None
# https://docs.allauth.org/en/latest/account/configuration.html
ACCOUNT_EMAIL_VERIFICATION = "mandatory"
# https://docs.allauth.org/en/latest/account/configuration.html
ACCOUNT_ADAPTER = "navi_backend.users.adapters.AccountAdapter"
# https://docs.allauth.org/en/latest/account/forms.html
ACCOUNT_FORMS = {"signup": "navi_backend.users.forms.UserSignupForm"}
# https://docs.allauth.org/en/latest/socialaccount/configuration.html
SOCIALACCOUNT_ADAPTER = "navi_backend.users.adapters.SocialAccountAdapter"
# https://docs.allauth.org/en/latest/socialaccount/configuration.html
SOCIALACCOUNT_FORMS = {"signup": "navi_backend.users.forms.UserSocialSignupForm"}

# django-rest-framework
# -------------------------------------------------------------------------------
# django-rest-framework - https://www.django-rest-framework.org/api-guide/settings/
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "navi_backend.core.authentication.JWTCookieAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": ("rest_framework.permissions.IsAuthenticated",),
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "EXCEPTION_HANDLER": "navi_backend.core.exceptions.custom_exception_handler",
    "DEFAULT_THROTTLE_CLASSES": ("rest_framework.throttling.ScopedRateThrottle",),
    "DEFAULT_THROTTLE_RATES": {
        "auth-login": "10/min",
        "auth-refresh": "30/min",
        "auth-signup": "20/hour",
        "auth-guest": "20/hour",
    },
}

# django-cors-headers - https://github.com/adamchainz/django-cors-headers#setup
# CORS_URLS_REGEX = r"^/api/.*$"
CORS_ALLOW_HEADERS = [
    *default_headers,
    "X-Request-ID",
    "Idempotency-Key",
]

# By Default swagger ui is available only to admin user(s). You can change permission classes to change that
# See more configuration options at https://drf-spectacular.readthedocs.io/en/latest/settings.html#settings
SPECTACULAR_SETTINGS = {
    "TITLE": "Navi Backend API",
    "DESCRIPTION": "Documentation of API endpoints of Navi Backend",
    "VERSION": "1.0.0",
    "SERVE_PERMISSIONS": ["rest_framework.permissions.IsAdminUser"],
    "SCHEMA_PATH_PREFIX": "/api/",
}

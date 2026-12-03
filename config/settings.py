import os
import sys
from pathlib import Path
from datetime import timedelta
from django.core.exceptions import ImproperlyConfigured
from decouple import config, Csv

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# Quick-start development settings - unsuitable for production
SECRET_KEY = config('SECRET_KEY')
DEBUG = config('DEBUG', default=False, cast=bool)
ALLOWED_HOSTS = [
    h for h in config(
        'ALLOWED_HOSTS',
        default='localhost,127.0.0.1,10.0.2.2' if DEBUG else '',
        cast=Csv(),
    ) if h
]

# Application definition
DJANGO_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
]

THIRD_PARTY_APPS = [
    'rest_framework',
    'rest_framework_simplejwt',
    'rest_framework_simplejwt.token_blacklist',
    'django_filters',
    'corsheaders',
    'drf_spectacular',
]

LOCAL_APPS = [
    'apps.accounts',
    'apps.rooms',
    'apps.devices',
    'apps.sensors',
    'apps.telemetry',
    'apps.energy',
    'apps.alerts',
    'apps.automation',
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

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
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'

# PostgreSQL Database Configuration using psycopg (v3)
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': config('DB_NAME', default='smart_energy_db'),
        'USER': config('DB_USER', default='smart_energy_user'),
        'PASSWORD': config('DB_PASSWORD', default=''),
        'HOST': config('DB_HOST', default='127.0.0.1'),
        'PORT': config('DB_PORT', default='5432'),
        'CONN_MAX_AGE': 60,
    }
}

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
        'OPTIONS': {'min_length': 8},
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

# Internationalization & Timezone
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Asia/Kolkata'  # Configured to institutional Indian Standard Time
USE_I18N = True
USE_TZ = True

# Static files (CSS, JavaScript, Images)
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_DIRS = [BASE_DIR / 'static']

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Custom User Model (to be created in apps.accounts)
# AUTH_USER_MODEL = 'accounts.User'

# Django REST Framework Configuration
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'rest_framework_simplejwt.authentication.JWTAuthentication',
        'rest_framework.authentication.SessionAuthentication',
    ),
    'DEFAULT_PERMISSION_CLASSES': (
        'rest_framework.permissions.IsAuthenticated',
    ),
    'DEFAULT_RENDERER_CLASSES': (
        ('rest_framework.renderers.JSONRenderer', 'rest_framework.renderers.BrowsableAPIRenderer')
        if DEBUG
        else ('rest_framework.renderers.JSONRenderer',)
    ),
    'DEFAULT_FILTER_BACKENDS': (
        'django_filters.rest_framework.DjangoFilterBackend',
        'rest_framework.filters.SearchFilter',
        'rest_framework.filters.OrderingFilter',
    ),
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 20,
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
    'NUM_PROXIES': config('DRF_NUM_PROXIES', default=0, cast=int),
    'DEFAULT_THROTTLE_RATES': {
        'auth_forgot_password': config('THROTTLE_FORGOT_PASSWORD', default='5/hour'),
        'auth_register': config('THROTTLE_REGISTER', default='10/hour'),
        'auth_verify_email': config('THROTTLE_VERIFY_EMAIL', default='10/hour'),
        'auth_reset_password': config('THROTTLE_RESET_PASSWORD', default='10/hour'),
    },
}

# drf-spectacular OpenAPI 3.0 Settings
SPECTACULAR_SETTINGS = {
    'TITLE': 'Smart Energy Manager API',
    'DESCRIPTION': 'Institutional Multi-Floor Campus Energy Management and ESP32 IoT Backend',
    'VERSION': '1.0.0',
    'SERVE_INCLUDE_SCHEMA': False,
    'COMPONENT_SPLIT_REQUEST': True,
}

# SimpleJWT Settings
SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(minutes=config('JWT_ACCESS_TOKEN_LIFETIME_MINUTES', default=60, cast=int)),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=config('JWT_REFRESH_TOKEN_LIFETIME_DAYS', default=30, cast=int)),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
    'AUTH_HEADER_TYPES': ('Bearer',),
    'AUTH_TOKEN_CLASSES': ('rest_framework_simplejwt.tokens.AccessToken',),
}

# CORS Configuration (for web dashboards / browser clients)
# React Native apps communicate over HTTP/HTTPS and do not enforce browser CORS restrictions.
CORS_ALLOW_ALL_ORIGINS = config('CORS_ALLOW_ALL_ORIGINS', default=False, cast=bool)
CORS_ALLOW_CREDENTIALS = True
CORS_ALLOWED_ORIGINS = config(
    'CORS_ALLOWED_ORIGINS',
    default='http://localhost:3000,http://127.0.0.1:3000,http://localhost:8081',
    cast=Csv()
)

# Shared Cache Configuration (Redis or DatabaseCache for production/multi-worker; LocMem for local dev/testing)
USE_REDIS_CACHE = config('USE_REDIS_CACHE', default=False, cast=bool)
USE_DB_CACHE = config('USE_DB_CACHE', default=False, cast=bool)
DB_CACHE_TABLE = config('DB_CACHE_TABLE', default='django_cache_table')
CACHE_REDIS_URL = config('CACHE_REDIS_URL', default=config('REDIS_URL', default='redis://127.0.0.1:6379/2'))
ALLOW_IN_MEMORY_CACHE = config('ALLOW_IN_MEMORY_CACHE', default=DEBUG, cast=bool)
_IS_TEST_RUN = (
    ('test' in sys.argv)
    or ('pytest' in sys.modules)
    or os.environ.get('DJANGO_SETTINGS_MODULE', '').endswith('settings_test')
)

if USE_REDIS_CACHE:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.redis.RedisCache',
            'LOCATION': CACHE_REDIS_URL,
        }
    }
elif USE_DB_CACHE:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.db.DatabaseCache',
            'LOCATION': DB_CACHE_TABLE,
        }
    }
elif ALLOW_IN_MEMORY_CACHE or _IS_TEST_RUN:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'LOCATION': 'smart-energy-local-cache',
        }
    }
else:
    raise ImproperlyConfigured(
        'Production requires USE_REDIS_CACHE=True, USE_DB_CACHE=True (run manage.py createcachetable), '
        'or ALLOW_IN_MEMORY_CACHE=True (single-worker only).'
    )

# Production HTTPS / Reverse Proxy Security (PythonAnywhere terminates TLS at proxy)
CSRF_TRUSTED_ORIGINS = [o for o in config('CSRF_TRUSTED_ORIGINS', default='', cast=Csv()) if o]
if not DEBUG and not _IS_TEST_RUN:
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
    SECURE_SSL_REDIRECT = config('SECURE_SSL_REDIRECT', default=True, cast=bool)
    SESSION_COOKIE_SECURE = config('SESSION_COOKIE_SECURE', default=True, cast=bool)
    CSRF_COOKIE_SECURE = config('CSRF_COOKIE_SECURE', default=True, cast=bool)
    SECURE_CONTENT_TYPE_NOSNIFF = True

# Email Configuration
EMAIL_BACKEND = config('EMAIL_BACKEND', default='django.core.mail.backends.smtp.EmailBackend')
EMAIL_HOST = config('EMAIL_HOST', default='smtp.gmail.com')
EMAIL_PORT = config('EMAIL_PORT', default=587, cast=int)
EMAIL_USE_TLS = config('EMAIL_USE_TLS', default=True, cast=bool)
EMAIL_HOST_USER = config('EMAIL_HOST_USER', default='')
EMAIL_HOST_PASSWORD = config('EMAIL_HOST_PASSWORD', default='')
DEFAULT_FROM_EMAIL = config('DEFAULT_FROM_EMAIL', default='Smart Energy Manager <noreply@smartenergy.local>')

# HTTP ESP32 Device Command Delivery Lease & Expiry
DEVICE_COMMAND_DELIVERY_LEASE_SECONDS = config('DEVICE_COMMAND_DELIVERY_LEASE_SECONDS', default=30, cast=int)
DEVICE_COMMAND_EXPIRY_SECONDS = config('DEVICE_COMMAND_EXPIRY_SECONDS', default=300, cast=int)

# PIR Motion Occupancy State Transition Grace Periods
PIR_IDLE_TRANSITION_SECONDS = config('PIR_IDLE_TRANSITION_SECONDS', default=60, cast=int)
PIR_NO_MOTION_GRACE_SECONDS = config('PIR_NO_MOTION_GRACE_SECONDS', default=300, cast=int)

# Optional Electricity Tariff (INR per kWh); remains None unless explicitly configured
_raw_tariff = config('ENERGY_TARIFF_INR_PER_KWH', default='')
ENERGY_TARIFF_INR_PER_KWH = float(_raw_tariff) if str(_raw_tariff).strip() else None

os.makedirs(BASE_DIR / 'logs', exist_ok=True)

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '[{asctime}] {levelname} {name}:{lineno} - {message}',
            'style': '{',
        },
        'simple': {
            'format': '{levelname} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
        'file': {
            'class': 'logging.FileHandler',
            'filename': BASE_DIR / 'logs' / 'smart_energy.log',
            'formatter': 'verbose',
            'encoding': 'utf-8',
        },
    },
    'root': {
        'handlers': ['console', 'file'],
        'level': 'INFO',
    },
    'loggers': {
        'django': {
            'handlers': ['console', 'file'],
            'level': 'INFO',
            'propagate': False,
        },
        'apps': {
            'handlers': ['console', 'file'],
            'level': 'DEBUG',
            'propagate': False,
        },
    },
}


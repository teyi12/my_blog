from pathlib import Path
import os
from urllib.parse import unquote, urlparse

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent


def env_bool(name, default=False):
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def env_list(name, default=""):
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


def env_positive_int(name, default):
    raw_value = os.getenv(name, str(default)).strip()
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise ImproperlyConfigured(
            f"{name} doit être un entier strictement positif."
        ) from exc
    if value <= 0:
        raise ImproperlyConfigured(f"{name} doit être un entier strictement positif.")
    return value


def env_nonnegative_int(name, default):
    raw_value = os.getenv(name, str(default)).strip()
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise ImproperlyConfigured(
            f"{name} doit être un entier positif ou nul."
        ) from exc
    if value < 0:
        raise ImproperlyConfigured(f"{name} doit être un entier positif ou nul.")
    return value


def validate_email_transport_security(use_tls, use_ssl):
    if use_tls and use_ssl:
        raise ImproperlyConfigured(
            "EMAIL_USE_TLS et EMAIL_USE_SSL ne peuvent pas être activés simultanément."
        )


def validate_allowed_hosts(hosts):
    if not hosts:
        raise ImproperlyConfigured("ALLOWED_HOSTS doit être défini en production.")
    if "*" in hosts:
        raise ImproperlyConfigured(
            "ALLOWED_HOSTS ne peut pas contenir le joker global en production."
        )
    for host in hosts:
        if "://" in host or "/" in host or any(
            character.isspace() for character in host
        ):
            raise ImproperlyConfigured(
                "ALLOWED_HOSTS doit contenir uniquement des noms d’hôte."
            )


def validate_csrf_trusted_origins(origins):
    for origin in origins:
        parsed = urlparse(origin)
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.username
            or parsed.password
            or parsed.path not in {"", "/"}
            or parsed.params
            or parsed.query
            or parsed.fragment
        ):
            raise ImproperlyConfigured(
                "CSRF_TRUSTED_ORIGINS doit contenir uniquement des origines HTTPS."
            )


def validate_site_base_url(value):
    parsed = urlparse(value)
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        raise ImproperlyConfigured(
            "SITE_BASE_URL doit être une URL HTTPS publique en production."
        )


ENVIRONMENT = os.getenv("ENVIRONMENT", "development").strip().lower()
IS_PRODUCTION = ENVIRONMENT == "production" or env_bool("RENDER", False)
DEBUG = env_bool("DEBUG", default=not IS_PRODUCTION)
if IS_PRODUCTION and DEBUG:
    raise ImproperlyConfigured("DEBUG doit être désactivé en production.")

SECRET_KEY = os.getenv("SECRET_KEY", "").strip()
if not SECRET_KEY:
    if IS_PRODUCTION:
        raise ImproperlyConfigured("SECRET_KEY doit être définie en production.")
    SECRET_KEY = "unsafe-dev-key"

ALLOWED_HOSTS = env_list(
    "ALLOWED_HOSTS",
    "" if IS_PRODUCTION else "127.0.0.1,localhost",
)
render_hostname = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip()
if render_hostname and render_hostname not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(render_hostname)
if IS_PRODUCTION:
    validate_allowed_hosts(ALLOWED_HOSTS)

CSRF_TRUSTED_ORIGINS = env_list("CSRF_TRUSTED_ORIGINS")
if IS_PRODUCTION:
    validate_csrf_trusted_origins(CSRF_TRUSTED_ORIGINS)

# -----------------------------------------------------------------------------
# Base de données
# SQLite en développement, PostgreSQL via DATABASE_URL en production.
# Exemple : postgresql://user:password@host:5432/dbname
# -----------------------------------------------------------------------------
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

if IS_PRODUCTION and not DATABASE_URL:
    raise ImproperlyConfigured("DATABASE_URL doit être définie en production.")

if DATABASE_URL:
    parsed_db = urlparse(DATABASE_URL)
    if parsed_db.scheme not in {"postgres", "postgresql"}:
        raise ImproperlyConfigured("DATABASE_URL doit utiliser PostgreSQL.")
    database_sslmode = os.getenv(
        "DATABASE_SSLMODE",
        "require" if IS_PRODUCTION else "prefer",
    ).strip().lower()
    if IS_PRODUCTION and database_sslmode not in {
        "require",
        "verify-ca",
        "verify-full",
    }:
        raise ImproperlyConfigured(
            "DATABASE_SSLMODE doit imposer TLS en production."
        )

    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": unquote(parsed_db.path.lstrip("/")),
            "USER": unquote(parsed_db.username or ""),
            "PASSWORD": unquote(parsed_db.password or ""),
            "HOST": parsed_db.hostname or "",
            "PORT": str(parsed_db.port or 5432),
            "CONN_MAX_AGE": 60,
            "CONN_HEALTH_CHECKS": IS_PRODUCTION,
            "OPTIONS": {
                "sslmode": database_sslmode,
            },
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }

# -----------------------------------------------------------------------------
# E-mail
# -----------------------------------------------------------------------------
EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = os.getenv("EMAIL_HOST", "smtp.gmail.com")
EMAIL_PORT = env_positive_int("EMAIL_PORT", 587)
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", True)
EMAIL_USE_SSL = env_bool("EMAIL_USE_SSL", False)
validate_email_transport_security(EMAIL_USE_TLS, EMAIL_USE_SSL)
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "").strip()
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
EMAIL_TIMEOUT = env_positive_int("EMAIL_TIMEOUT", 10)
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", EMAIL_HOST_USER).strip()
CONTACT_EMAIL = os.getenv("CONTACT_EMAIL", "").strip()
SITE_BASE_URL = (
    os.getenv("SITE_BASE_URL", "").strip()
    or os.getenv("RENDER_EXTERNAL_URL", "").strip()
    or ("" if IS_PRODUCTION else "http://127.0.0.1:8800")
).rstrip("/")
if IS_PRODUCTION:
    validate_site_base_url(SITE_BASE_URL)
ORDER_RECEIPT_ISSUER_NAME = os.getenv(
    "ORDER_RECEIPT_ISSUER_NAME",
    "Teyilawson",
).strip() or "Teyilawson"
ORDER_RECEIPT_ISSUER_CONTACT = os.getenv(
    "ORDER_RECEIPT_ISSUER_CONTACT",
    DEFAULT_FROM_EMAIL or SITE_BASE_URL,
).strip() or DEFAULT_FROM_EMAIL or SITE_BASE_URL

# -----------------------------------------------------------------------------
# Applications
# -----------------------------------------------------------------------------
INSTALLED_APPS = [
    "modeltranslation",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sites",
    "django.contrib.sitemaps",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "rest_framework",
    "sslserver",
    "articles",
    "videos",
    "accounts",
    "shop",
    "payments",
    "social",
    "monetization",
]

if IS_PRODUCTION:
    INSTALLED_APPS += ["cloudinary", "cloudinary_storage"]

SITE_ID = 1
AUTH_USER_MODEL = "accounts.CustomUser"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# -----------------------------------------------------------------------------
# Middleware
# WhiteNoise est placé juste après SecurityMiddleware afin de servir les
# fichiers statiques collectés sur Render, sans dépendre d'un serveur séparé.
# -----------------------------------------------------------------------------
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "blog.security_middleware.PermissionsPolicyMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "blog.i18n_middleware.PaymentLanguageCookieMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "allauth.account.middleware.AccountMiddleware",
]

# -----------------------------------------------------------------------------
# Templates / WSGI
# -----------------------------------------------------------------------------
ROOT_URLCONF = "blog.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "shop.context_processors.panier_counter",
                "blog.context_processors.seo_metadata",
                "payments.context_processors.donation_availability",
            ],
        },
    },
]

WSGI_APPLICATION = "blog.wsgi.application"

# -----------------------------------------------------------------------------
# Authentification / mots de passe
# -----------------------------------------------------------------------------
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"
    },
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LOGIN_REDIRECT_URL = "home"
LOGOUT_REDIRECT_URL = "accounts:login"
LOGIN_URL = "accounts:login"

# -----------------------------------------------------------------------------
# Internationalisation
# -----------------------------------------------------------------------------
LANGUAGE_CODE = "fr"
LANGUAGES = [
    ("fr", "Français"),
    ("de", "Deutsch"),
    ("en", "English"),
]
LOCALE_PATHS = [BASE_DIR / "locale"]
MODELTRANSLATION_AUTO_POPULATE = "default"
MODELTRANSLATION_FALLBACK_LANGUAGES = {"default": ("fr",)}
MODELTRANSLATION_PREPOPULATE_LANGUAGE = "fr"
TIME_ZONE = os.getenv("TIME_ZONE", "Europe/Berlin")
USE_I18N = True
USE_TZ = True

# -----------------------------------------------------------------------------
# Fichiers statiques et médias
# WhiteNoise sert uniquement les statiques. En production, les fichiers
# uploadés sont stockés sur Cloudinary afin de ne pas dépendre du disque
# éphémère du service Render. Le développement local conserve MEDIA_ROOT.
# -----------------------------------------------------------------------------
STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

# Limite commune aux formulaires qui acceptent une photo de profil. La
# validation a lieu avant tout appel au backend de stockage.
PROFILE_PHOTO_MAX_UPLOAD_SIZE = 5 * 1024 * 1024


def get_media_storage_backend(is_production):
    return (
        "cloudinary_storage.storage.MediaCloudinaryStorage"
        if is_production
        else "django.core.files.storage.FileSystemStorage"
    )


def get_product_file_storage_backend(is_production):
    # Paid digital files (PDF guides) must not use the image media
    # storage: they are raw assets with authenticated delivery, only
    # reachable through the post-purchase download view.
    return (
        "shop.storage.PrivateRawCloudinaryStorage"
        if is_production
        else "django.core.files.storage.FileSystemStorage"
    )


if IS_PRODUCTION:
    CLOUDINARY_CLOUD_NAME = os.getenv("CLOUDINARY_CLOUD_NAME", "").strip()
    CLOUDINARY_API_KEY = os.getenv("CLOUDINARY_API_KEY", "").strip()
    CLOUDINARY_API_SECRET = os.getenv("CLOUDINARY_API_SECRET", "").strip()

    missing_cloudinary = [
        name
        for name, value in {
            "CLOUDINARY_CLOUD_NAME": CLOUDINARY_CLOUD_NAME,
            "CLOUDINARY_API_KEY": CLOUDINARY_API_KEY,
            "CLOUDINARY_API_SECRET": CLOUDINARY_API_SECRET,
        }.items()
        if not value
    ]
    if missing_cloudinary:
        raise ImproperlyConfigured(
            "Variables Cloudinary manquantes en production : "
            + ", ".join(missing_cloudinary)
        )

    CLOUDINARY_STORAGE = {
        "CLOUD_NAME": CLOUDINARY_CLOUD_NAME,
        "API_KEY": CLOUDINARY_API_KEY,
        "API_SECRET": CLOUDINARY_API_SECRET,
    }

STORAGES = {
    "default": {
        "BACKEND": get_media_storage_backend(IS_PRODUCTION),
    },
    "produits_fichiers": {
        "BACKEND": get_product_file_storage_backend(IS_PRODUCTION),
    },
    "staticfiles": {
        "BACKEND": (
            "whitenoise.storage.CompressedManifestStaticFilesStorage"
            if IS_PRODUCTION
            else "django.contrib.staticfiles.storage.StaticFilesStorage"
        ),
    },
}

# -----------------------------------------------------------------------------
# Sécurité HTTP
# Ces paramètres sont activés uniquement en production afin de préserver le
# développement local sur http://127.0.0.1:8800.
# -----------------------------------------------------------------------------
if IS_PRODUCTION:
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    CSRF_COOKIE_SECURE = True
    CSRF_COOKIE_SAMESITE = "Lax"
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_HSTS_SECONDS = env_nonnegative_int("SECURE_HSTS_SECONDS", 3600)
    SECURE_HSTS_INCLUDE_SUBDOMAINS = env_bool(
        "SECURE_HSTS_INCLUDE_SUBDOMAINS",
        False,
    )
    SECURE_HSTS_PRELOAD = env_bool("SECURE_HSTS_PRELOAD", False)
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = "same-origin"
    SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin"
    X_FRAME_OPTIONS = "DENY"
else:
    SECURE_SSL_REDIRECT = False
    SESSION_COOKIE_SECURE = False
    CSRF_COOKIE_SECURE = False

# -----------------------------------------------------------------------------
# Stripe
# -----------------------------------------------------------------------------
STRIPE_PUBLIC_KEY = os.getenv("STRIPE_PUBLIC_KEY", "")
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "")
STRIPE_PRICE_MONTHLY = os.getenv("STRIPE_PRICE_MONTHLY", "")
STRIPE_ENABLED = env_bool("STRIPE_ENABLED", bool(STRIPE_SECRET_KEY))
DONATIONS_ENABLED = env_bool("DONATIONS_ENABLED", False)
SUBSCRIPTIONS_ENABLED = env_bool("SUBSCRIPTIONS_ENABLED", False)
PAYMENT_PROCESSING_TIMEOUT_SECONDS = int(
    os.getenv("PAYMENT_PROCESSING_TIMEOUT_SECONDS", "3600")
)
STOCK_RESERVATION_TIMEOUT_SECONDS = int(
    os.getenv(
        "STOCK_RESERVATION_TIMEOUT_SECONDS",
        str(PAYMENT_PROCESSING_TIMEOUT_SECONDS),
    )
)

# -----------------------------------------------------------------------------
# Mobile Money
# -----------------------------------------------------------------------------
MOBILE_MONEY_API_KEY = os.getenv("MOBILE_MONEY_API_KEY")
MOBILE_MONEY_SECRET_KEY = os.getenv("MOBILE_MONEY_SECRET_KEY")
MOBILE_MONEY_BASE_URL = os.getenv(
    "MOBILE_MONEY_BASE_URL",
    "https://app.paydunya.com/api/v1/checkout-invoice/create",
)

# -----------------------------------------------------------------------------
# CinetPay
# -----------------------------------------------------------------------------
CINETPAY_API_KEY = os.getenv("CINETPAY_API_KEY", "")
CINETPAY_SITE_ID = os.getenv("CINETPAY_SITE_ID", "")
CINETPAY_ENABLED = env_bool(
    "CINETPAY_ENABLED",
    bool(CINETPAY_API_KEY and CINETPAY_SITE_ID),
)
CINETPAY_BASE_URL = os.getenv(
    "CINETPAY_BASE_URL",
    "https://api-checkout.cinetpay.com/v2",
)
PAYMENT_MINIMUM_AMOUNTS = {
    "EUR": os.getenv("PAYMENT_MINIMUM_AMOUNT_EUR", "0.50"),
    "USD": os.getenv("PAYMENT_MINIMUM_AMOUNT_USD", "0.50"),
    "XOF": os.getenv("PAYMENT_MINIMUM_AMOUNT_XOF", "500"),
}

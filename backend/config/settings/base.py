"""Shared Django settings."""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "")
DEBUG = False
ALLOWED_HOSTS = [host.strip() for host in os.getenv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,backend").split(",") if host.strip()]

INSTALLED_APPS = [
    "django.contrib.admin", "django.contrib.auth", "django.contrib.contenttypes",
    "django.contrib.sessions", "django.contrib.messages", "django.contrib.staticfiles",
    "rest_framework", "drf_spectacular",
    "apps.inventory", "apps.reservations", "apps.orders", "apps.checkout",
    "apps.payments", "apps.allocation", "apps.idempotency", "apps.audit",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware", "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware", "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware", "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "config.urls"
TEMPLATES = [{"BACKEND":"django.template.backends.django.DjangoTemplates", "DIRS":[], "APP_DIRS":True,
    "OPTIONS":{"context_processors":["django.template.context_processors.request", "django.contrib.auth.context_processors.auth", "django.contrib.messages.context_processors.messages"]}}]
WSGI_APPLICATION = "config.wsgi.application"

DATABASES = {"default": {"ENGINE":"django.db.backends.postgresql", "NAME":os.getenv("POSTGRES_DB", ""),
    "USER":os.getenv("POSTGRES_USER", ""), "PASSWORD":os.getenv("POSTGRES_PASSWORD", ""),
    "HOST":os.getenv("POSTGRES_HOST", "postgres"), "PORT":os.getenv("POSTGRES_PORT", "5432"),
    "CONN_MAX_AGE":int(os.getenv("DB_CONN_MAX_AGE", "60"))}}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME":"django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME":"django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME":"django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME":"django.contrib.auth.password_validation.NumericPasswordValidator"},
]
LANGUAGE_CODE = "en-us"
TIME_ZONE = os.getenv("TIME_ZONE", "UTC")
USE_I18N = True
USE_TZ = True
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

REST_FRAMEWORK = {
    "DEFAULT_SCHEMA_CLASS":"drf_spectacular.openapi.AutoSchema",
    "DEFAULT_PERMISSION_CLASSES":["rest_framework.permissions.AllowAny"],
}
SPECTACULAR_SETTINGS = {"TITLE":"Aptos Inventory Engine API", "DESCRIPTION":"Omnichannel inventory reservation and allocation API.", "VERSION":"0.1.0"}
CHECKOUT_RECONCILIATION_MAX_RETRIES = int(os.getenv("CHECKOUT_RECONCILIATION_MAX_RETRIES", "6"))
CHECKOUT_RECONCILIATION_BASE_DELAY_SECONDS = int(os.getenv("CHECKOUT_RECONCILIATION_BASE_DELAY_SECONDS", "5"))
ALLOCATION_MAX_STATES = int(os.getenv("ALLOCATION_MAX_STATES", "50000"))
ALLOCATION_MAX_SECONDS = float(os.getenv("ALLOCATION_MAX_SECONDS", "0.1"))
ALLOCATION_COMMIT_RETRIES = int(os.getenv("ALLOCATION_COMMIT_RETRIES", "3"))

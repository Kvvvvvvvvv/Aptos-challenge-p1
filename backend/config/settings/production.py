"""Production settings; provide secrets and hosts via the environment."""
from django.core.exceptions import ImproperlyConfigured

from .base import *  # noqa: F403
DEBUG = False
if not SECRET_KEY:  # noqa: F405
    raise ImproperlyConfigured("DJANGO_SECRET_KEY must be set in production.")
SECURE_CONTENT_TYPE_NOSNIFF = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True

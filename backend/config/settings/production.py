"""Production settings; provide secrets and hosts via the environment."""
from .base import *  # noqa: F403
DEBUG = False
SECURE_CONTENT_TYPE_NOSNIFF = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True

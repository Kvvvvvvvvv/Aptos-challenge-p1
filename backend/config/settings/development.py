"""Local development settings."""
import secrets

from .base import *  # noqa: F403
DEBUG = True
if not SECRET_KEY:  # noqa: F405
    SECRET_KEY = secrets.token_urlsafe(48)

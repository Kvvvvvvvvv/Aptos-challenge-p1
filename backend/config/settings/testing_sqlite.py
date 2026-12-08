"""SQLite settings for fast non-concurrency unit tests only.

PostgreSQL is required for applying production migrations and for the row-lock
integration test; SQLite does not emulate PostgreSQL select_for_update().
"""
from .development import *  # noqa: F403

DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}

# Architecture

The Django application is modular and runs as two interchangeable replicas. PostgreSQL is the source of truth for inventory and saga state. Redis is the Celery broker.

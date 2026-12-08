# Aptos Inventory Engine

A backend-focused foundation for an omnichannel inventory reservation and allocation system. The project is organized for incremental development with Django REST Framework, PostgreSQL, Celery/Redis, a React/Vite frontend, and a dedicated verification harness.

## Architecture at a glance

- **Django + DRF** provides a modular API and OpenAPI documentation.
- **PostgreSQL** is the authoritative source for inventory records and saga/workflow state.
- **Redis** is used as the Celery message broker; it is not an inventory store.
- **Two Django containers** connect to the same PostgreSQL service and Redis broker.
- **Celery workers** use separate `default` and `recovery` queues. The recovery queue is scaffolding only; no recovery tasks are implemented.

## Project structure

```text
backend/       Django project, domain apps, shared helpers, and pytest suites
frontend/      React/Vite starter application
harness/       Placeholders for k6, fault injection, invariants, and benchmarks
docs/          Architecture and design notes
docker/        Backend and frontend container definitions
docker-compose.yml  Local PostgreSQL, Redis, two API replicas, workers, and frontend
```

## Architecture documents

- [System architecture](docs/architecture.md)
- [PostgreSQL data model](docs/database-design.md)
- [Consistency and concurrency model](docs/consistency-model.md)
- [Failure handling and recovery](docs/failure-handling.md)
- [API contracts](docs/api-design.md)

## Prerequisites

Docker Desktop with Docker Compose v2. No local Python or Node installation is needed for the container workflow.

## Start locally

```powershell
Copy-Item .env.example .env
# Edit .env and replace the placeholder secret and database password.
docker compose up --build
```

The frontend is at http://localhost:5173. The two API instances are available at http://localhost:8001 and http://localhost:8002. Health checks are at `/health/`; OpenAPI JSON and Swagger UI are at `/api/schema/` and `/api/docs/` respectively. Django migrations have not been created because domain models are not part of this foundation.

To stop the services, run `docker compose down`. To also remove local database and Redis data, run `docker compose down -v`.

## Backend development

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pytest
```

Set `DJANGO_SETTINGS_MODULE=config.settings.development` and provide PostgreSQL/Redis variables when running Django outside Compose. Initial test package directories are intentionally empty.

## Scope and current limitations

This commit creates the project structure and service configuration only. It does not implement inventory logic, reservation workflows, checkout, payment processing, allocation algorithms, idempotency behavior, audit persistence, concurrency control, or crash recovery. The recovery worker listens on its own queue, but the queue has no registered work yet. The health endpoint confirms HTTP process availability only, not database or broker readiness.

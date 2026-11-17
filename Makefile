COMPOSE := docker compose -f infra/compose/docker-compose.yml

.PHONY: install up down logs migrate seed run-api run-gateway run-eastwind lint fmt typecheck test check

install:
	uv sync

up:
	$(COMPOSE) up -d

down:
	$(COMPOSE) down

logs:
	$(COMPOSE) logs -f

migrate:
	uv run alembic -c apps/api/alembic.ini upgrade head

seed: migrate
	uv run python -m solvestar_api.tenants.sync
	uv run python -m eastwind_mock.seed

run-api:
	uv run uvicorn solvestar_api.main:app --reload --port 8000

run-gateway:
	uv run uvicorn solvestar_gateway.main:app --reload --port 8001

run-eastwind:
	uv run uvicorn eastwind_mock.main:app --reload --port 8002

lint:
	uv run ruff check .
	uv run ruff format --check .

fmt:
	uv run ruff check --fix .
	uv run ruff format .

typecheck:
	uv run mypy

test:
	uv run pytest

check: lint typecheck test

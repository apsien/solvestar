# syntax=docker/dockerfile:1
# SolveStar's Python services (DESIGN.md §21, ADR-013): one target per service, built from the
# repository root for linux/amd64 and linux/arm64 (make images, make images-multiarch):
#   docker build -f infra/docker/python.Dockerfile --target api .
# Each image has only its service's packages (uv sync --package), its code, and config/ (the
# tenants, prompts, and gateway routes, as defaults a deployment can replace by mounting its
# own). No secrets: settings come from the environment. Runs as a non-root user.

ARG PYTHON_IMAGE=python:3.12.16-slim-bookworm

FROM ghcr.io/astral-sh/uv:0.13.7 AS uv

# The workspace's lock and sources; uv needs every member's pyproject.toml to check the lock.
FROM ${PYTHON_IMAGE} AS workspace
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY libs libs
COPY apps apps
COPY evals/pyproject.toml evals/pyproject.toml
COPY evals/src evals/src

FROM workspace AS build-api
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --package solvestar-api
FROM workspace AS build-gateway
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --package solvestar-gateway
FROM workspace AS build-worker
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --package solvestar-worker
FROM workspace AS build-eastwind
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --package eastwind-mock

FROM ${PYTHON_IMAGE} AS runtime
RUN useradd --create-home --uid 10001 solvestar
WORKDIR /app
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1
ARG VERSION=dev
ENV SOLVESTAR_VERSION=${VERSION}
LABEL org.opencontainers.image.source="solvestar" org.opencontainers.image.version=${VERSION}

# The api; also runs the database migrations: alembic -c apps/api/alembic.ini upgrade head
FROM runtime AS api
COPY --from=build-api /app/.venv .venv
COPY libs libs
COPY apps/api apps/api
COPY config config
USER solvestar
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8000/healthz', timeout=2)"]
CMD ["uvicorn", "solvestar_api.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "20"]

FROM runtime AS gateway
COPY --from=build-gateway /app/.venv .venv
COPY libs libs
COPY apps/gateway apps/gateway
COPY config config
USER solvestar
EXPOSE 8001
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8001/healthz', timeout=2)"]
CMD ["uvicorn", "solvestar_gateway.main:app", "--host", "0.0.0.0", "--port", "8001", "--timeout-graceful-shutdown", "20"]

# The worker runs the api's steps as Temporal activities, so it has the api's code too.
FROM runtime AS worker
COPY --from=build-worker /app/.venv .venv
COPY libs libs
COPY apps/api apps/api
COPY apps/worker apps/worker
COPY config config
USER solvestar
CMD ["python", "-m", "solvestar_worker"]

# The simulated store (the demo's Eastwind Commerce), with its help-center articles.
FROM runtime AS eastwind
COPY --from=build-eastwind /app/.venv .venv
COPY libs libs
COPY apps/eastwind-mock apps/eastwind-mock
USER solvestar
EXPOSE 8002
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8002/healthz', timeout=2)"]
CMD ["uvicorn", "eastwind_mock.main:app", "--host", "0.0.0.0", "--port", "8002", "--timeout-graceful-shutdown", "20"]

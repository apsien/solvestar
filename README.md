# SolveStar

AI customer support platform: resolves routine support requests end to end, takes policy-checked actions, and hands complex cases to human agents, rolled out in stages from shadow mode to production.

- [Project Plan](docs/PROJECT_PLAN.md): goals, deliverables, rollout, customer involvement
- [System Design](docs/DESIGN.md): architecture and components
- [Architecture Decision Records](docs/adr/)

## Prerequisites

- Docker with Docker Compose
- [uv](https://docs.astral.sh/uv/) (installs Python 3.12 automatically)

## Quick start

```bash
cp .env.example .env      # then fill in API keys
make install              # create the Python environment
make up                   # start local infrastructure
make check                # lint, type-check, test
```

Run a service locally:

```bash
uv run uvicorn solvestar_api.main:app --reload --port 8000
uv run uvicorn solvestar_gateway.main:app --reload --port 8001
```

## Local services

| Service | URL / port |
|---|---|
| Postgres (pgvector) | `localhost:5432` (user/password/db: `solvestar`) |
| Redis | `localhost:6379` |
| Temporal | `localhost:7233`, UI at http://localhost:8080 |
| Keycloak | http://localhost:8081 (admin / admin) |
| Mailpit | SMTP `localhost:1025`, UI at http://localhost:8025 |
| API | http://localhost:8000 |
| LLM gateway | http://localhost:8001 |

Local credentials are for development only.

## Repository layout

```
apps/
  api/        API service
  gateway/    LLM gateway
infra/
  compose/    local infrastructure
docs/         plan, design, ADRs
```

## Common commands

| Command | Does |
|---|---|
| `make up` / `make down` | Start / stop local infrastructure |
| `make logs` | Follow infrastructure logs |
| `make fmt` | Auto-fix lint and formatting |
| `make check` | Lint, type-check, and test |

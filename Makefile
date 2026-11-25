COMPOSE := docker compose -f infra/compose/docker-compose.yml
# The services' telemetry (DESIGN.md §16): traces to the local collector and JSON logs, when
# the collector is up (`make up-observability`); otherwise off.
TELEMETRY = $(if $(shell nc -z localhost 4318 2>/dev/null && echo up),OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318 SOLVESTAR_LOG_FORMAT=json)
# Site analytics (4.9): the web app's public pages are counted in Umami when it's up (`make
# up-observability`); otherwise off. The website's id is the same everywhere (on AWS too:
# infra/terraform/env/observability.tf).
ANALYTICS_WEBSITE_ID := c64b62e6-1116-4cf3-bbe7-28f62041da81
ANALYTICS = $(if $(shell nc -z localhost 3003 2>/dev/null && echo up),SOLVESTAR_ANALYTICS_WEBSITE_ID=$(ANALYTICS_WEBSITE_ID))

.PHONY: install up up-observability up-app load-up load-test load-down images images-multiarch check-images down logs migrate seed run-api run-gateway run-eastwind run-worker run-web lint fmt typecheck test check smoke-llm \
	check-rules approvals approve reject mcp-pin \
	kb-ingest kb-search eval-retrieval clear-embedding-cache chat email eval eval-ci eval-baseline web-install web-check e2e-live \
	aws-bootstrap aws-shared aws-api-keys aws-push aws-up aws-smoke aws-status aws-down check-terraform

install: web-install
	uv sync

# The web app (apps/web): pnpm packages and the browser for its Playwright tests.
web-install:
	cd apps/web && pnpm install --frozen-lockfile && pnpm exec playwright install chromium

up:
	$(COMPOSE) up -d

# Also the OpenTelemetry Collector, Tempo, Loki, Prometheus (http://localhost:9090),
# Alertmanager (http://localhost:9093), Grafana (http://localhost:3001), Langfuse
# (http://localhost:3002), and Umami (http://localhost:3003, with SolveStar's website added).
# Those reading config files from infra/compose/ are restarted, so a changed file takes effect
# (compose recreates a container when its definition changes, not a file it mounts).
up-observability:
	$(COMPOSE) --profile observability up -d
	$(COMPOSE) restart otel-collector tempo loki prometheus alertmanager grafana
	uv run python infra/analytics_setup.py http://localhost:3003 $(ANALYTICS_WEBSITE_ID) http://localhost:3000

# SolveStar's images (infra/docker; ADR-013), tagged :local and with the commit, for this
# machine's architecture; images-multiarch builds them for linux/amd64 and linux/arm64 too.
VERSION := $(shell git rev-parse --short HEAD 2>/dev/null || echo dev)
PYTHON_IMAGES := api gateway worker eastwind
images:
	for target in $(PYTHON_IMAGES); do \
		docker build -f infra/docker/python.Dockerfile --target $$target --build-arg VERSION=$(VERSION) \
			-t solvestar-$$target:local -t solvestar-$$target:$(VERSION) . || exit 1; \
	done
	docker build -f infra/docker/web.Dockerfile --build-arg VERSION=$(VERSION) \
		-t solvestar-web:local -t solvestar-web:$(VERSION) .
	docker build -f infra/docker/observability.Dockerfile --build-arg VERSION=$(VERSION) \
		-t solvestar-observability:local -t solvestar-observability:$(VERSION) .

images-multiarch:
	for target in $(PYTHON_IMAGES); do \
		docker buildx build --platform linux/amd64,linux/arm64 --output type=cacheonly \
			-f infra/docker/python.Dockerfile \
			--target $$target --build-arg VERSION=$(VERSION) . || exit 1; \
	done
	docker buildx build --platform linux/amd64,linux/arm64 --output type=cacheonly \
		-f infra/docker/web.Dockerfile \
		--build-arg VERSION=$(VERSION) .
	docker buildx build --platform linux/amd64,linux/arm64 --output type=cacheonly \
		-f infra/docker/observability.Dockerfile \
		--build-arg VERSION=$(VERSION) .

# Each image runs as a non-root user, has its health check and version, holds no .env or
# secrets, and starts its code (needs `make images`).
check-images:
	uv run python infra/docker/check_images.py $(PYTHON_IMAGES) web observability

# AWS (DESIGN.md §21.2, item 4.4), with the AWS CLI profile `aws login` signed in
# (AWS_PROFILE, default solvestar). Once per account: aws-bootstrap (Terraform's state bucket),
# aws-shared (the image repositories, the API-keys secret, GitHub's roles), aws-api-keys (the
# model keys from .env). Then per environment, on demand:
# make aws-push; make aws-up PROFILE=demo; make aws-smoke PROFILE=demo; ...; make aws-down PROFILE=demo.
PROFILE ?= demo

aws-bootstrap:
	AWS_PROFILE=$${AWS_PROFILE:-solvestar} AWS_REGION=$${AWS_REGION:-us-east-2} infra/terraform/bootstrap.sh

aws-shared:
	infra/terraform/aws.sh shared

aws-api-keys:
	infra/terraform/aws.sh api-keys

aws-push:
	infra/terraform/aws.sh push

aws-up:
	infra/terraform/aws.sh up $(PROFILE)

aws-smoke:
	infra/terraform/aws.sh smoke $(PROFILE)

aws-status:
	infra/terraform/aws.sh status $(PROFILE)

aws-down:
	infra/terraform/aws.sh down $(PROFILE)

# Formatting and validity of the Terraform (no AWS calls; its own data folder, apart from the
# one make aws-* initialises with the state in S3).
check-terraform:
	terraform fmt -check -recursive infra/terraform
	for dir in shared env; do \
		TF_DATA_DIR=.terraform/check terraform -chdir=infra/terraform/$$dir init -backend=false -input=false >/dev/null && \
		TF_DATA_DIR=.terraform/check terraform -chdir=infra/terraform/$$dir validate -no-color || exit 1; \
	done

# The whole stack from the images (needs `make up`; stop `make run-*` first): the
# migrations, then the api, gateway, simulated store, worker, and web app, on the usual ports.
up-app: images
	$(TELEMETRY) $(ANALYTICS) $(COMPOSE) --profile app up -d

# Load tests (4.7; loadtest/). load-up starts a separate, throwaway SolveStar from the images
# (its own Postgres, Redis, and Temporal; the simulated model platforms, so nothing is paid);
# load-test runs k6 against it, SCENARIO being questions, orders, mixed, or ramp, with RATE
# new conversations a minute for DURATION (not for ramp); load-down removes it, data included.
LOADTEST := docker compose -f loadtest/compose.yml
SCENARIO ?= mixed
RATE ?= 60
DURATION ?= 5m
load-up: images
	@mkdir -p loadtest/.data
	@test -f loadtest/.data/load.env || uv run python -c "import secrets; \
		from solvestar_pii.crypto import generate_key; \
		print(f'GATEWAY_API_KEY={secrets.token_urlsafe(32)}'); \
		print(f'PII_ENCRYPTION_KEY={generate_key()}')" > loadtest/.data/load.env
	@grep -q EASTWIND_MCP_TOKENS loadtest/.data/load.env || uv run python -c "import json, secrets; \
		print('EASTWIND_MCP_TOKENS=' + json.dumps({'home': secrets.token_urlsafe(32)}))" \
		>> loadtest/.data/load.env
	uv run python loadtest/data.py > loadtest/.data/stores.json
	$(LOADTEST) up -d --wait api gateway eastwind worker
	$(LOADTEST) run --rm ingest

load-test:
	$(LOADTEST) run --rm k6 run -e SCENARIO=$(SCENARIO) -e RATE=$(RATE) -e DURATION=$(DURATION) chat.js

load-down:
	$(LOADTEST) --profile k6 down -v

down:
	$(COMPOSE) --profile observability --profile app down

logs:
	$(COMPOSE) logs -f

# Says whether anything was applied, and the database's version.
migrate:
	@before=$$(uv run alembic -c apps/api/alembic.ini current 2>/dev/null | awk '{print $$1}'); \
	uv run alembic -c apps/api/alembic.ini upgrade head || exit 1; \
	after=$$(uv run alembic -c apps/api/alembic.ini current 2>/dev/null | awk '{print $$1}'); \
	if [ "$$before" = "$$after" ]; then \
		echo "Database already at the latest version ($$after); nothing to migrate."; \
	else \
		echo "Database migrated from version $${before:-none} to $$after."; \
	fi

seed: migrate
	uv run python -m solvestar_api.tenants.sync
	uv run python -m eastwind_mock.seed

run-api:
	$(TELEMETRY) uv run uvicorn solvestar_api.main:app --reload --port 8000

run-gateway:
	$(TELEMETRY) uv run uvicorn solvestar_gateway.main:app --reload --port 8001

run-eastwind:
	$(TELEMETRY) uv run uvicorn eastwind_mock.main:app --reload --port 8002

# The worker: workflows on Temporal (`make up`): approvals and conversations (DESIGN.md §11).
run-worker:
	$(TELEMETRY) uv run python -m solvestar_worker

# The store's MCP tools against their reviewed copy (config/mcp/eastwind.json; item 4.8): shows
# the differences; WRITE=1 makes the live tools the reviewed copy. Needs the store (make
# run-eastwind) with EASTWIND_MCP_TOKENS in .env. make mcp-pin [STORE=home] [WRITE=1]
mcp-pin:
	uv run python -m solvestar_api.mcp_pin --store $(or $(STORE),home) $(if $(WRITE),--write)

# Approvals waiting for a decision, and deciding one (also in the console, item 2.6):
# make approve ID=<approval id> BY=<name> [NOTE="..."]; make reject ID=<id> BY=<name> NOTE="..."
approvals:
	uv run python -m solvestar_worker.approvals list

approve:
	uv run python -m solvestar_worker.approvals approve $(ID) --by "$(BY)" $(if $(NOTE),--note "$(NOTE)")

reject:
	uv run python -m solvestar_worker.approvals reject $(ID) --by "$(BY)" --note "$(NOTE)"

# Demo storefronts with the chat widget: http://localhost:3000/demo/outdoor and /demo/home.
run-web:
	cd apps/web && $(ANALYTICS) pnpm dev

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

check: lint typecheck test check-rules web-check

# The SLO and alert rules: Prometheus's own checks and the tests in
# infra/compose/prometheus/tests (with its container image; needs Docker).
PROMTOOL = docker run --rm -v "$(CURDIR)/infra/compose/prometheus:/etc/prometheus:ro" \
	-w /etc/prometheus --entrypoint promtool prom/prometheus:v3.15.1
check-rules:
	$(PROMTOOL) check config prometheus.yml
	$(PROMTOOL) test rules tests/alerts_test.yml tests/anomalies_test.yml

# The web app: lint, types, and the widget's Playwright tests against canned api responses.
web-check:
	cd apps/web && pnpm lint && pnpm typecheck && pnpm test

# Calls the real Anthropic and Voyage APIs (costs well under a cent); needs ANTHROPIC_API_KEY
# and VOYAGE_API_KEY in .env.
smoke-llm:
	RUN_LIVE_TESTS=1 uv run pytest -s -q apps/gateway/tests/test_live.py

# Knowledge base. Need the gateway (make run-gateway) and, for ingestion, the Eastwind mock
# (make run-eastwind) running. make kb-ingest [TENANT=…] builds in the worker (make
# run-worker); DIRECT=1 builds here, without it.
kb-ingest:
	uv run python -m solvestar_api.retrieval ingest $(if $(TENANT),--tenant $(TENANT)) \
		$(if $(DIRECT),--direct)

# make kb-search Q="Can I return a tent?" [TENANT=eastwind-home]
kb-search:
	uv run python -m solvestar_api.retrieval search --tenant $(or $(TENANT),eastwind-outdoor) "$(Q)"

# Retrieval quality on evals/datasets/retrieval/eastwind.yaml (calls Voyage; about a cent per run).
eval-retrieval:
	uv run python -m solvestar_api.retrieval.evaluate

# Chat with the agent in the terminal. Needs the gateway running and the knowledge base ingested.
# make chat [TENANT=eastwind-home] [CONVERSATION=cli-1a2b3c4d]
chat:
	uv run python -m solvestar_api.agent $(if $(TENANT),--tenant $(TENANT)) \
		$(if $(CONVERSATION),--conversation $(CONVERSATION))

# Email a store's support address as a customer, as SES would deliver it. Needs the api
# running and EMAIL_WEBHOOK_SECRET in .env. Prints the email's Message-ID, for REPLY_TO.
# make email FROM=pat@example.com SUBJECT="..." BODY="..." [TO=support@eastwind-home.example]
#            [REPLY_TO="<...>"] [REPEAT=2] [SPOOFED=1]
email:
	uv run python -m solvestar_api.email.send --from "$(FROM)" --subject "$(SUBJECT)" \
		--body "$(BODY)" $(if $(TO),--to "$(TO)") $(if $(REPLY_TO),--reply-to "$(REPLY_TO)") \
		$(if $(REPEAT),--repeat $(REPEAT)) $(if $(SPOOFED),--spoofed)

# Evals (evals/, DESIGN.md §17): golden conversations, the adversarial set, and triage, in their
# own throwaway databases. Need `make up` and the API keys in .env; call the real models.
# Report in evals/reports/; exit 1 when the gate fails. A failed golden case is run once more
# (flaky if it then passes); `uv run python -m solvestar_evals --no-rerun` turns that off.
# make eval [SUITE=golden,adversarial,triage] [ONLY="lost"] [PROMPT=resolution=FILE]
#           [MODEL=resolution=claude-opus-5-5] [COMPARE=evals/reports/<run>/results.json]
EVAL_ARGS = $(if $(SUITE),--suite $(SUITE)) $(if $(ONLY),--only "$(ONLY)") \
	$(if $(PROMPT),--prompt $(PROMPT)) $(if $(MODEL),--model $(MODEL)) \
	$(if $(COMPARE),--compare $(COMPARE))

# Everything: about $1.30.
eval:
	uv run python -m solvestar_evals $(EVAL_ARGS)

# The CI subset, capped at $0.75.
eval-ci:
	uv run python -m solvestar_evals --ci --max-cost 0.75 $(EVAL_ARGS)

# A full run that also writes evals/baselines/full.json and ci.json (review and commit them).
eval-baseline:
	uv run python -m solvestar_evals --update-baseline

# Deletes the gateway's cached embeddings (Redis keys emb:v1:*); the next ingest embeds every
# chunk again.
clear-embedding-cache:
	$(COMPOSE) exec -T redis sh -c "redis-cli --scan --pattern 'emb:v1:*' | xargs -r redis-cli del"

# The widget in a browser, one real conversation per brand. Needs the api, the gateway, and the
# Eastwind API running and both knowledge bases ingested; uses `make run-web` if it is running.
# Calls the real models (a few cents).
e2e-live:
	cd apps/web && pnpm test:live

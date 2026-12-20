PY ?= python3.12
VENV := platform/.venv

.PHONY: help up down logs ps setup test venv dashboard-dev

help:
	@echo "make up       build and start the platform, its database and the dashboard"
	@echo "make setup    show integration status (OpenAI, Slack, target repo, telemetry)"
	@echo "make test     run the platform test suite"
	@echo "make logs     tail platform logs"
	@echo "make down     stop the stack"

venv:
	test -d $(VENV) || $(PY) -m venv $(VENV)
	$(VENV)/bin/pip install -q -r platform/requirements-dev.txt

up:
	test -f .env || (echo "create .env from .env.example first" && exit 1)
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f --tail 50 platform

ps:
	docker compose ps

setup:
	@curl -s -X POST localhost:$${PLATFORM_PORT:-8000}/api/setup/recheck | $(PY) -m json.tool

test: venv
	cd platform && .venv/bin/pytest -q

dashboard-dev:
	cd dashboard && npm install && PLATFORM_URL=http://localhost:8000 npm run dev

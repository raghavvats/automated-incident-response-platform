PY ?= python3.12
VENV := platform/.venv
SCENARIO ?= payment_exception

.PHONY: help bootstrap up down logs ps test reset scenario scenarios benchmark dashboard-dev venv

help:
	@echo "make bootstrap          build the demo Git repo (var/demo-repo)"
	@echo "make up                 build and start the full stack"
	@echo "make scenario SCENARIO=payment_exception   run one failure scenario"
	@echo "make reset              return the demo environment to baseline"
	@echo "make benchmark          run the evaluation benchmark (all scenarios)"
	@echo "make test               run the platform test suite"
	@echo "make down               stop the stack"

venv:
	test -d $(VENV) || $(PY) -m venv $(VENV)
	$(VENV)/bin/pip install -q -r platform/requirements-dev.txt

bootstrap:
	$(PY) -m scenarios bootstrap

up: bootstrap
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f --tail 50 platform

ps:
	docker compose ps

test: venv
	cd platform && .venv/bin/pytest -q

reset:
	$(PY) -m scenarios reset

scenario:
	$(PY) -m scenarios run $(SCENARIO)

scenarios:
	$(PY) -m scenarios list

benchmark: venv
	$(VENV)/bin/python -m benchmark.run --repeats 1

dashboard-dev:
	cd dashboard && npm install && PLATFORM_URL=http://localhost:8000 npm run dev

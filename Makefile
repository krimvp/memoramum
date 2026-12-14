.PHONY: venv setup db up down smoke check monitoring scan drill benchmark helm-check migrate test api mcp consolidate extract

venv:
	python3 -m venv .venv && .venv/bin/pip install -e '.[dev,otel]'

setup:
	python3 deploy/setup-local.py

db: setup
	docker compose up -d --wait postgres

up: setup
	docker compose build migrate
	docker compose up -d --no-build --wait

monitoring:
	OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318 COMPOSE_PROFILES=telemetry $(MAKE) up
	$(MAKE) smoke
	python3 deploy/monitoring/check.py

scan:
	deploy/scan-image.sh

drill:
	.venv/bin/python deploy/ha/failover.py --include-recovery

benchmark:
	deploy/local-env.sh test .venv/bin/python deploy/benchmark/run.py

helm-check:
	PATH="$$PWD/.venv/bin:$$PATH" deploy/helm/tests/render.sh

down:
	docker compose --profile telemetry down

smoke:
	python3 deploy/smoke-local.py

check: up
	$(MAKE) smoke
	docker compose exec -T worker python - < deploy/check-worker.py
	$(MAKE) test

migrate:
	deploy/local-env.sh migration sh -ec '.venv/bin/memoramum-migrate; \
	    if [ "$${MEMORAMUM_LOCAL_DATABASE:-}" = 1 ]; then .venv/bin/python deploy/grant-runtime.py; fi'

test:
	deploy/local-env.sh test .venv/bin/pytest -q

api: migrate
	deploy/local-env.sh app .venv/bin/memoramum-api

mcp: migrate
	MEMORAMUM_MCP_TRANSPORT=http deploy/local-env.sh app .venv/bin/memoramum-mcp

consolidate: migrate
	deploy/local-env.sh app .venv/bin/memoramum-consolidate

extract: migrate
	deploy/local-env.sh app .venv/bin/memoramum-extract

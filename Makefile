.PHONY: help setup up demo simulate drill-all down clean monitoring dev lint unit integration test audit image openapi ci

help:            ## this list
	@grep -E '^[a-z-]+: .*##|^[a-z-]+:  +##' $(MAKEFILE_LIST) | sed -E 's/:.*## /\t/' | expand -t 14

setup:           ## create .env with random secrets
	@./scripts/setup.sh

up: setup        ## build and start Surge
	docker compose up -d --build --wait

demo: up         ## start, then send a signed webhook and follow it to the test receiver
	docker compose exec -T api python -m app.demo

simulate: up      ## attack the test receiver with everything that goes wrong in real life
	docker compose exec -T receiver sh -c 'SURGE_SIM_SECRET=$$RECEIVER_SECRET surge-sim --url http://localhost:9000/hook --kind standard --probe http://localhost:9000/effects --control http://localhost:9000/fail'

drill-all:       ## break everything on purpose and compare the ids; one drill: make drill-redis_down
	python3 drills/run.py

drill-%:
	python3 drills/run.py $*

monitoring: setup ## start with Prometheus, Grafana and Jaeger
	OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318 docker compose --profile monitoring up -d --build --wait

down:            ## stop, keep the data
	docker compose --profile monitoring down

clean:           ## stop and DELETE the data
	docker compose --profile monitoring down -v

dev:             ## install the locked development dependencies into the active virtualenv
	pip install --require-hashes -r requirements-dev.lock
	pip install --no-deps -e .

# The commands below are exactly what CI runs. They need: make dev
lint:            ## style, types, OpenAPI file up to date
	ruff check .
	ruff format --check .
	mypy
	python -m app.openapi --check

unit:            ## tests without services
	pytest -q tests/unit

integration:     ## tests with real Postgres and Redis (Docker, or TEST_DATABASE_URL and TEST_REDIS_URL)
	pytest -q tests/integration

test: unit integration ## all tests

audit:           ## known vulnerabilities in the dependencies
	pip-audit --disable-pip --require-hashes -r requirements-dev.lock --progress-spinner off

image:           ## build the image
	docker build -t surge:ci .

openapi:         ## regenerate openapi.json
	python -m app.openapi

ci: lint test audit image ## everything CI does

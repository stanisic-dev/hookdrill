# A failing command on the left of a pipe must fail the target.
SHELL := /bin/bash
.SHELLFLAGS := -o pipefail -c

.PHONY: help setup up bus demo connect example check-receiver simulate drill-all down clean monitoring dev lint unit integration support support-test evals evals-report retrieval test audit image openapi ci \
        ui-install ui ui-dev alerts e2e e2e-down chart terraform k8s-up k8s-down k8s-drills

help:            ## this list
	@grep -E '^[a-z0-9-]+: .*##|^[a-z0-9-]+:  +##' $(MAKEFILE_LIST) | sed -E 's/:.*## /\t/' | expand -t 17

setup:           ## create .env with random secrets
	@./scripts/setup.sh

up: setup        ## build and start Hookdrill
	docker compose up -d --build --wait

demo: up         ## start, then send a signed webhook and follow it to the test receiver
	docker compose exec -T -e HOOKDRILL_PORT api python -m app.demo

connect:         ## connect a sender with YOUR application and test it: make connect KIND=github URL=http://host.docker.internal:3000/webhooks
	@KIND="$(KIND)" URL="$(URL)" NAME="$(NAME)" docker compose exec -T -e KIND -e URL -e NAME -e SECRET api python -m app.connect

example:         ## an example application (examples/receiver.py) next to Hookdrill, already connected with a GitHub source
	@./scripts/example.sh

check-receiver:  ## is YOUR application safe against duplicates, bursts, forgeries? make check-receiver KIND=standard URL=… SECRET=… PROBE=…
	@HOOKDRILL_SIM_SECRET="$$SECRET" docker compose exec -T -e HOOKDRILL_SIM_SECRET api hookdrill-sim --kind "$(or $(KIND),standard)" --url "$(URL)" $(if $(PROBE),--probe "$(PROBE)")

simulate: up      ## attack the test receiver with everything that goes wrong in real life
	docker compose exec -T receiver sh -c 'HOOKDRILL_SIM_SECRET=$$RECEIVER_SECRET hookdrill-sim --url http://localhost:9000/hook --kind standard --probe http://localhost:9000/effects --control http://localhost:9000/fail'

drill-all:       ## break everything on purpose and compare the ids; one drill: make drill-redis_down
	python3 drills/run.py

drill-%:
	python3 drills/run.py $*

bus: setup       ## start with the event bus: audit log and analytics
	@./scripts/turn-on.sh bus
	docker compose up -d --build --wait

support: setup   ## start with the support example: an agent that prepares replies, a person approves them
	@./scripts/turn-on.sh support
	docker compose up -d --build --wait
	docker compose exec -T support python -m support.demo

monitoring: setup ## start with Prometheus, Grafana and Jaeger
	@./scripts/turn-on.sh monitoring
	docker compose up -d --build --wait

down:            ## stop, keep the data
	docker compose --profile monitoring --profile bus --profile support down

clean:           ## stop and DELETE the data
	docker compose --profile monitoring --profile bus --profile support down -v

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

support-test:    ## tests of the support example (Docker, or TEST_SUPPORT_DATABASE_URL with pgvector and TEST_REDIS_URL)
	pytest -q tests/support

evals:           ## is every recorded answer of the models still good enough? (no model, no key)
	python -m evals.gate

evals-report:    ## write evals/REPORT.md again
	python -m evals.gate --write

retrieval:       ## does the search find the right articles? (Docker or SUPPORT_DATABASE_URL; downloads 220 MB once)
	python -m support.evals.retrieval --split test --check

test: unit integration support-test ## all tests

audit:           ## known vulnerabilities in the dependencies
	@# CVE-2026-137940: arithmetic on images in Pillow. It comes with fastembed, we never open an image, and there is
	@# no repaired version yet (29 December 2026). Remove the exception when there is one.
	pip-audit --disable-pip --require-hashes -r requirements-dev.lock --progress-spinner off --ignore-vuln CVE-2026-137940

image:           ## build the image
	docker build -t hookdrill:ci .

openapi:         ## regenerate openapi.json
	python -m app.openapi

alerts:          ## alert rules: valid, and each fires when it should (Docker)
	docker run --rm -v ./deploy/prometheus:/p:ro -w /p --entrypoint promtool prom/prometheus:v2.54.1 check rules rules.yml
	docker run --rm -v ./deploy/prometheus:/p:ro -w /p --entrypoint promtool prom/prometheus:v2.54.1 test rules rules.test.yml rules.days.test.yml

# The screen (ui/). Needs Node 22; not needed to run Hookdrill, the image builds it.
ui-install:
	cd ui && npm ci --no-audit --no-fund

ui: ui-install   ## screen: style, types, API types up to date, unit tests, build, known vulnerabilities
	cd ui && npm run lint && npm test && npm run build && npm audit --audit-level=high
	cd ui && npm run -s types && git diff --exit-code src/api-types.ts

ui-dev: ui-install ## screen with hot reload on :5173, with the data of a running Hookdrill
	cd ui && npm run dev

# Two API replicas behind nginx. The tests kill one of them, so they get their own project and data.
E2E_PORT ?= 18080
E2E_RECEIVER_PORT ?= 19080
E2E = HOOKDRILL_PORT=$(E2E_PORT) RECEIVER_PORT=$(E2E_RECEIVER_PORT) docker compose -p hookdrill-e2e -f docker-compose.yml -f ui/e2e/compose.yml
e2e: setup ui-install ## screen in a real browser, against the running product
	cd ui && npx playwright install chromium
	$(E2E) up -d --build --wait
	cd ui && HOOKDRILL_URL=http://localhost:$(E2E_PORT) HOOKDRILL_PROJECT=hookdrill-e2e npm run e2e

e2e-down:
	$(E2E) down -v

# Kubernetes. Needs helm, kubectl, k3d and kubeconform: ./scripts/tools.sh
KUBECONFORM = kubeconform -strict -summary -kubernetes-version 1.34.0
chart:           ## Helm chart: lint, valid for Kubernetes, refuses too many database connections
	helm lint --strict deploy/helm/hookdrill -f deploy/k8s/values-local.yaml
	@# The type of KEDA (ScaledObject) is not part of Kubernetes and has no schema here; the drills test it.
	helm template hookdrill deploy/helm/hookdrill -f deploy/k8s/values-local.yaml | $(KUBECONFORM) -skip ScaledObject
	helm template hookdrill deploy/helm/hookdrill --set existingSecret=hookdrill | $(KUBECONFORM)
	$(KUBECONFORM) deploy/k8s/local.yaml
	@if helm template hookdrill deploy/helm/hookdrill --set existingSecret=hookdrill,worker.replicas=40 >/dev/null 2>&1; \
	  then echo "40 workers need more connections than there are, but the chart accepted it"; exit 1; fi

terraform:       ## GKE files: format and types only; nothing is created and no account is needed
	cd deploy/terraform/gke && terraform fmt -check -diff && terraform init -backend=false -input=false && terraform validate

k8s-up:          ## a Kubernetes cluster on this machine (k3d) with Hookdrill in it, for trying things out
	python3 drills/k8s.py up

k8s-down:        ## delete that cluster
	python3 drills/k8s.py down

k8s-drills:      ## scaling, updates and lost pods in that cluster, with compared ids; one: python3 drills/k8s.py spike
	python3 drills/k8s.py

ci: lint evals test audit alerts ui image chart ## what CI does without a browser and a cluster

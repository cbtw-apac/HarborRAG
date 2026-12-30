SHELL := /bin/bash
PYTHON ?= python
PYTEST ?= pytest
PACKAGE ?=
PROMETHEUS_IMAGE = $(shell sed -n 's|^ *image: \(prom/prometheus:.*\)|\1|p' deploy/compose/docker-compose.monitoring.yml)

.PHONY: help bootstrap install-dev test test-package acl-e2e acl-e2e-stack coverage coverage-html openapi cli-reference lint complexity file-length alert-rules import-boundaries format typecheck compile doctor deps-check clean hooks

help:
	@echo "HarborRAG development targets"
	@echo ""
	@echo "Setup:"
	@echo "  make bootstrap        Install workspace in editable mode with dev tools"
	@echo "  make install-dev      Alias for bootstrap"
	@echo "  make hooks            Install git pre-commit and pre-push hooks"
	@echo ""
	@echo "Quality:"
	@echo "  make test             Run all root and package-local tests"
	@echo "  make test-package PACKAGE=harborrag-core"
	@echo "  make acl-e2e         Run HTTP ACL tests on disposable services, or HTTP and MCP ACL tests on a test stack"
	@echo "  make acl-e2e-stack    Check the dev stack, reset its ACL test tenants, then run the ACL e2e suites on it"
	@echo "  make coverage         Run tests with 90% coverage gate"
	@echo "  make openapi          Export the OpenAPI contract to openapi.json"
	@echo "  make cli-reference    Generate docs/users/cli-reference/commands.md from the CLI and OpenAPI"
	@echo "  make lint             Run Ruff lint checks"
	@echo "  make complexity       Enforce the Ruff complexity ratchet"
	@echo "  make file-length      Require every Python file to stay at most 1000 lines"
	@echo "  make alert-rules      Test the Prometheus alert rules with promtool (needs Docker)"
	@echo "  make import-boundaries Run import-linter architecture contracts"
	@echo "  make format           Format and fix imports with Ruff"
	@echo "  make typecheck        Run mypy across packages and release tooling"
	@echo "  make compile          Compile package and script Python files"
	@echo ""
	@echo "Diagnostics:"
	@echo "  make doctor           Run CLI doctor as JSON"
	@echo "  make deps-check       Check package dependency direction"
	@echo "  make clean            Remove Python build/test caches"

bootstrap:
	$(PYTHON) -m pip install -e packages/harborrag-core
	$(PYTHON) -m pip install -e "packages/harborrag-adapters[control-plane]"
	$(PYTHON) -m pip install -e packages/harborrag-engine
	$(PYTHON) -m pip install -e "packages/harborrag-runtime[production]"
	$(PYTHON) -m pip install -e "packages/harborrag-app[api]"
	$(PYTHON) -m pip install -e packages/harborrag-mcp-server
	$(PYTHON) -m pip install -e packages/harborrag
	$(PYTHON) -m pip install -e ".[dev]"

install-dev: bootstrap

test:
	$(PYTEST)

ifndef HARBORRAG_E2E_API_URL
acl-e2e: export HARBORRAG_ACL_STRICT = 1
acl-e2e: export HARBORRAG_ACL_REQUIRED_LAYERS = unit,e2e
endif
acl-e2e:
	$(PYTEST) packages/harborrag-app/tests/acl_e2e -m acl -n 0 -p no:cacheprovider -rs
ifneq ($(and $(HARBORRAG_E2E_API_URL),$(HARBORRAG_E2E_MCP_URL)),)
	$(PYTEST) tests/acl -m e2e -n 0 -p no:cacheprovider -rs
endif

test-package:
	@if [[ -z "$(PACKAGE)" ]]; then \
		echo "Usage: make test-package PACKAGE=harborrag-core"; \
		exit 2; \
	fi
	$(PYTEST) packages/$(PACKAGE)/tests

acl-e2e-stack:
	$(PYTHON) scripts/acl_e2e_preflight.py
	$(PYTHON) -m harborrag_app.cli.main acl canary-reset --yes
	HARBORRAG_ACL_STRICT=0 \
	HARBORRAG_E2E_API_URL=$${HARBORRAG_E2E_API_URL:-http://127.0.0.1:8000} \
	HARBORRAG_E2E_MCP_URL=$${HARBORRAG_E2E_MCP_URL:-http://127.0.0.1:8010/mcp} \
	  $(PYTEST) packages/harborrag-app/tests/acl_e2e tests/acl -m "e2e and acl" -n 0 -p no:cacheprovider

coverage:
	$(PYTEST) -n 4 --cov --cov-report=term-missing

openapi:
	$(PYTHON) -m harborrag_app.api.export_openapi > openapi.json
	@echo "openapi.json written"

cli-reference: openapi
	$(PYTHON) -m harborrag_app.cli.reference openapi.json > docs/users/cli-reference/commands.md
	@echo "docs/users/cli-reference/commands.md written"

coverage-html:
	$(PYTEST) --cov --cov-report=term-missing --cov-report=html

lint:
	ruff format --check .
	ruff check --ignore C901,PLR0913 .

complexity:
	$(PYTHON) scripts/check_ruff_complexity.py

alert-rules:
	docker run --rm --entrypoint promtool -v "$(CURDIR)/deploy/prometheus:/rules:ro" $(PROMETHEUS_IMAGE) \
		test rules /rules/harborrag_alerts_test.yml

file-length:
	$(PYTHON) scripts/check_python_file_length.py

import-boundaries:
	lint-imports

format:
	ruff format .
	ruff check --fix --ignore C901,PLR0913 .

typecheck:
	mypy packages release_support release.py

compile:
	$(PYTHON) -m compileall -q packages scripts

doctor:
	$(PYTHON) -m harborrag_app.cli.main doctor -o json

deps-check:
	$(PYTHON) scripts/check_dependency_direction.py

clean:
	find . -type d \( -name __pycache__ -o -name .pytest_cache -o -name .ruff_cache -o -name .mypy_cache -o -name htmlcov \) -prune -exec rm -rf {} +
	find . -type f \( -name "*.pyc" -o -name ".coverage" -o -name "coverage.xml" \) -delete

hooks:
	pre-commit install -t pre-commit -t pre-push

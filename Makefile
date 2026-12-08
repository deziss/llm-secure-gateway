# Developer shortcuts. The admin UI lives in frontend/ (React + Vite) and is
# served by FastAPI from src/llm_gateway/static/app at /app.
#
#   make frontend         install deps and build the UI into the package
#   make frontend-dev     Vite dev server on :5173, proxying API calls to GATEWAY_URL
#   make frontend-check   what CI runs: lint, types, unit tests
#   make test             backend pytest suite

GATEWAY_URL ?= http://localhost:8000
PNPM := cd frontend && pnpm

.PHONY: frontend frontend-install frontend-dev frontend-check test

frontend-install:
	$(PNPM) install --frozen-lockfile

frontend: frontend-install
	$(PNPM) build

frontend-dev: frontend-install
	cd frontend && GATEWAY_URL=$(GATEWAY_URL) pnpm dev

frontend-check: frontend-install
	$(PNPM) lint:ci && $(PNPM) typecheck && $(PNPM) test

test:
	python -m pytest tests/ -q --tb=short

SHELL := /bin/bash
.PHONY: setup install dev dev-backend dev-frontend test test-e2e test-frontend test-all seed-test lint build clean db-start pre-commit typecheck setup-db-roles ledger-check tour

BACKEND_PORT ?= 8000
UV_RUN = uv run --frozen
NODE_DIRS = frontend workers/email-receipt workers/weekly-recap

# One-command setup: backend/.venv from backend/uv.lock (Python from .python-version) and every
# package's node_modules from its pnpm-lock.yaml. Needs uv and pnpm (corepack enable, or brew install pnpm).
setup:
	cd backend && uv sync --frozen
	for d in $(NODE_DIRS); do (cd $$d && pnpm install --frozen-lockfile) || exit 1; done

# Development
dev: dev-backend dev-frontend

dev-backend:  ## BACKEND_PORT=8010 runs a second checkout's backend beside the main one (pair with VITE_API_PROXY)
	cd backend && $(UV_RUN) uvicorn app.main:app --reload --port $(BACKEND_PORT)

dev-frontend:
	cd frontend && pnpm run dev

# Database (PostgreSQL)
db-start:
	docker compose up -d postgres
	@echo "Waiting for Postgres to be ready..."
	@until docker compose exec postgres pg_isready -U tallied 2>/dev/null; do sleep 1; done
	@echo "Postgres is ready on localhost:5432"

setup-db-roles:
	cd backend && PYTHONPATH=. $(UV_RUN) python ../scripts/setup_postgres_roles.py

seed-test:
	cd backend && PYTHONPATH=. $(UV_RUN) python ../scripts/seed_test_data.py --reset

generate-docs:
	cd backend && $(UV_RUN) python ../scripts/generate_test_documents.py

# Testing
test:
	cd backend && $(UV_RUN) pytest tests/ -v

test-e2e:
	cd backend && $(UV_RUN) pytest tests/test_e2e/ -v -m e2e

test-frontend:
	cd frontend && pnpm exec vitest run

test-all: test typecheck test-frontend

# Linting & type checking
lint:
	cd backend && $(UV_RUN) ruff check app ../scripts
	cd frontend && pnpm run lint

typecheck:
	cd frontend && pnpm exec vue-tsc -b

build-smoke:  ## build the production bundle and load it in a real browser (catches chunk-order bugs the dev server never shows)
	cd frontend && pnpm run build
	node scripts/build_smoke.mjs

# Requirements ledger gate (docs/requirements/ledger.yaml)
ledger-check:
	cd backend && $(UV_RUN) python ../scripts/ledger_check.py

# Screenshot tour: every route at phone and desktop width into artifacts/screens/ (needs make dev + seeded DB)
tour:
	node scripts/screenshot_tour.mjs

# Run before committing — catches what CI would catch
pre-commit: lint test typecheck test-frontend build-smoke ledger-check

# Build
build:
	docker build -t tallied .

# Clean
clean:
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null
	find . -type f -name "*.pyc" -delete 2>/dev/null
	rm -rf frontend/dist backend/build

# Install dependencies (kept as an alias of setup)
install: setup

# Help
help:
	@echo "Tallied — Personal Finance Dashboard"
	@echo ""
	@echo "  make setup        Install everything (uv sync + pnpm install, from the lockfiles)"
	@echo "  make dev          Start backend + frontend dev servers"
	@echo "  make db-start     Start PostgreSQL container"
	@echo "  make setup-db-roles  Create restricted tallied_app Postgres role"
	@echo "  make seed-test    Reset DB with Claudius Banks test data"
	@echo "  make test         Run backend tests (fast, SQLite)"
	@echo "  make test-e2e     Run E2E tests against PostgreSQL"
	@echo "  make typecheck    Run frontend TypeScript strict check"
	@echo "  make test-frontend Run frontend unit tests (vitest)"
	@echo "  make ledger-check Validate docs/requirements/ledger.yaml"
	@echo "  make tour         Screenshot every route into artifacts/screens/"
	@echo "  make pre-commit   Run tests + typecheck + ledger check (always run before pushing)"
	@echo "  make lint         ruff (backend) + eslint (frontend); fails on findings"
	@echo "  make build        Build Docker image"
	@echo "  make clean        Remove build artifacts"
	@echo "  make install      Same as make setup"

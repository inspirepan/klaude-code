.DEFAULT_GOAL := help

UV ?= uv
PNPM ?= pnpm
NPM ?= npm
KLAUDE ?= klaude
PREFIX ?= $(HOME)/.local

WEB_DIR := web

RUFF := $(UV) run ruff
TY := $(UV) run ty
IMPORT_LINT := $(UV) run lint-imports
PYTEST := $(UV) run pytest

.PHONY: help pre-push install install-python web build lint ruff-check format format-check typecheck imports test test-network
.PHONY: blood blood-check test-blood compare-blood blood-package verify-blood

help:
	@printf "%s\n" \
		"Targets:" \
		"  make blood        Build the web viewer and native build/klaude" \
		"  make blood-check  Check the pinned Blood package and run its linter" \
		"  make test-blood   Run the native tests and CLI, ACP, MCP, Web and package checks" \
		"  make compare-blood  Compare the native CLI with the Python reference" \
		"  make blood-package  Build a relocatable native release in dist/" \
		"  make verify-blood   Run all native and reference checks and package the release" \
		"  make pre-push     Run all formatting, linting, tests, and builds" \
		"  make install      Build and install the native Blood CLI + viewer (PREFIX defaults to ~/.local)" \
		"  make install-python  Install the editable Python CLI + viewer with uv" \
		"  make web          Install web viewer deps and build the static bundle (pnpm preferred, npm fallback)" \
		"  make build        Build web viewer + Python package and verify bundled assets" \
		"  make lint         Run ruff + ty + import-linter" \
		"  make format       Auto-fix with ruff" \
		"  make format-check Check formatting without fixing" \
		"  make test         Run tests"

pre-push:
	$(MAKE) format
	$(MAKE) lint
	$(MAKE) test
	$(MAKE) build verify-blood

blood: web
	scripts/blood-build

blood-check:
	scripts/blood-bootstrap -- check
	scripts/blood-bootstrap --offline -- lint
	node --test tests/blood/layers/*.test.mjs
	scripts/blood-bootstrap --offline -- map --names --limit 100000 --json | node scripts/blood-layers.mjs --names
	scripts/blood-bootstrap --offline -- map --deps --limit 100000 --json | node scripts/blood-layers.mjs

test-blood: blood
	scripts/blood-bootstrap --offline -- test --engine native
	node --test tests/blood/acp/*.test.mjs tests/blood/runtime/*.mjs
	tests/blood/context/smoke.sh
	node tests/blood/mcp/check.mjs --interop
	node tests/blood/web/check.mjs build/klaude
	node tests/blood/upgrade/check.mjs build/klaude
	node tests/blood/package/check.mjs build/klaude
	sh tests/blood/package/install.sh

compare-blood: blood
	UV="$(UV)" scripts/blood-compare

blood-package: blood
	scripts/blood-package

verify-blood: blood-check test-blood compare-blood blood-package

install: blood
	@test ! -d "$(PREFIX)/bin/klaude-code" || { echo "error: $(PREFIX)/bin/klaude-code is a directory" >&2; exit 1; }
	scripts/blood-package --prefix "$(PREFIX)"
	ln -sfn klaude "$(PREFIX)/bin/klaude-code"
	@echo "Native Klaude installed. Restart Klaude and use 'klaude -r' to resume a session."
	@case ":$$PATH:" in *":$(PREFIX)/bin:"*) ;; *) echo "Add $(PREFIX)/bin to PATH to use klaude and klaude-code." ;; esac

install-python: web
	@echo "==> Installing Python package (editable, via uv tool)..."
	UV_TOOL_BIN_DIR="$${UV_TOOL_BIN_DIR:-$(PREFIX)/bin}" $(UV) tool install --force -e .
	@echo "Installed. Restart each Klaude process to load the updated code."

web:
	@if command -v $(PNPM) >/dev/null 2>&1; then \
		pkg=$(PNPM); flags="--frozen-lockfile"; \
	elif command -v $(NPM) >/dev/null 2>&1; then \
		pkg=$(NPM); flags="--no-package-lock"; \
	else \
		echo "error: neither '$(PNPM)' nor '$(NPM)' found in PATH; cannot build the web viewer" >&2; \
		exit 1; \
	fi; \
	echo "==> Building web viewer bundle with $$pkg..."; \
	cd $(WEB_DIR) && $$pkg install $$flags && $$pkg run build

build: web
	$(UV) build
	$(UV) run .claude/skills/publish/scripts/verify_dist.py

lint: ruff-check typecheck imports

ruff-check:
	$(RUFF) check .

format:
	$(RUFF) check --fix .
	$(RUFF) format .

format-check:
	$(RUFF) format --check .

typecheck:
	$(TY) check

imports:
	$(IMPORT_LINT)

test:
	$(PYTEST) -m "not network" --ignore=tests/blood

test-network:
	$(PYTEST) -m "network"

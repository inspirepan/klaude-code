.DEFAULT_GOAL := help

UV ?= uv
PNPM ?= pnpm
NPM ?= npm
PREFIX ?= $(HOME)/.local

ifneq ($(shell command -v $(PNPM)),)
WEB := $(PNPM) --dir web
WEB_FLAGS := --frozen-lockfile
else
WEB := $(NPM) --prefix web
WEB_FLAGS := --no-package-lock
endif

WEB_DEPS := web/node_modules/.klaude-deps
WEB_INDEX := assets/server/web/index.html
WEB_MANIFESTS := web/package.json web/pnpm-lock.yaml web/pnpm-workspace.yaml

.PHONY: help check-context pre-push lint test build install install-cli web web-deps test-web comments
.PHONY: blood blood-cli blood-check test-blood compare-blood blood-package blood-wheel verify-blood install-python build-python

help:
	@printf "%s\n" \
		"make install        Install the native CLI and viewer under PREFIX (default ~/.local)" \
		"make install-cli    Install only the native CLI, leaving any installed viewer intact" \
		"make web            Rebuild the web viewer" \
		"make blood          Build the native CLI and viewer" \
		"make blood-cli      Build only the native CLI" \
		"make build          Build a native archive with bundled assets" \
		"make blood-wheel    Build and test the native PyPI wheel for this platform" \
		"make lint           Check types, dependencies, modules and comments" \
		"make check-context  Audit role prompts, tool budgets and model input" \
		"make test           Run native, integration and viewer tests" \
		"make compare-blood  Run the frozen Python comparisons in an isolated directory" \
		"make pre-push       Run all checks, comparisons and packaging" \
		"make build-python   Rebuild the frozen Python release from Git history" \
		"make install-python Install that Python release using uv"

pre-push: lint test build compare-blood

lint: blood-check comments web-deps
	$(WEB) run typecheck

test: test-blood test-web
	node --test tests/blood/config/builtin-models.test.mjs

test-web: web-deps
	$(WEB) run test

comments: web-deps
	node --test tests/blood/layers/comments.test.mjs tests/blood/layers/contracts.test.mjs
	node scripts/comments.mjs

build: blood-package

web-deps: $(WEB_DEPS)

$(WEB_DEPS): $(WEB_MANIFESTS)
	$(WEB) install $(WEB_FLAGS)
	touch $@

web: $(WEB_INDEX)

# Only an explicit "make web" forces a rebuild.
ifneq ($(filter web,$(MAKECMDGOALS)),)
.PHONY: $(WEB_INDEX)
endif

# Include directories so removing a source file also invalidates the bundle.
$(WEB_INDEX): $(WEB_DEPS) web/index.html web/vite.config.ts web/tsconfig.json $(shell find web/src web/public)
	$(WEB) run build

blood: web blood-cli

blood-cli:
	scripts/blood-build

blood-check:
	scripts/blood-bootstrap -- check
	scripts/blood-bootstrap --offline -- lint
	node --test tests/blood/layers/boundaries.test.mjs
	scripts/blood-bootstrap --offline -- map --names --limit 100000 --json | node scripts/blood-layers.mjs --names
	scripts/blood-bootstrap --offline -- map --deps --limit 100000 --json | node scripts/blood-layers.mjs

test-blood: blood
	scripts/blood-bootstrap --offline -- test --engine native
	node --test tests/blood/auth/*.test.mjs tests/blood/acp/*.test.mjs tests/blood/runtime/*.mjs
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

blood-wheel: blood
	UV="$(UV)" scripts/blood-wheel
	UV="$(UV)" node tests/blood/package/wheel.mjs

verify-blood: blood-check test-blood compare-blood blood-package

install: blood
install-cli: blood-cli
install install-cli:
	@test ! -d "$(PREFIX)/bin/klaude-code" || { echo "error: $(PREFIX)/bin/klaude-code is a directory" >&2; exit 1; }
	scripts/blood-package --prefix "$(PREFIX)" $(if $(filter install-cli,$@),--cli-only)
	ln -sfn klaude "$(PREFIX)/bin/klaude-code"
	@echo "Native Klaude installed. Restart Klaude and use 'klaude -r' to resume a session."
	@case ":$$PATH:" in *":$(PREFIX)/bin:"*) ;; *) echo "Add $(PREFIX)/bin to PATH to use klaude and klaude-code." ;; esac

build-python: web
	UV="$(UV)" scripts/blood-compare build

install-python: web
	UV_TOOL_BIN_DIR="$${UV_TOOL_BIN_DIR:-$(PREFIX)/bin}" UV="$(UV)" scripts/blood-compare install

check-context: blood
	scripts/blood-bootstrap --offline -- test --engine native prompts context
	node --test tests/blood/acp/context.test.mjs

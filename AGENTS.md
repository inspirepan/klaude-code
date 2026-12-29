# Repository Guidelines

Klaude is a terminal coding agent. The native Blood CLI lives in `blood/`.
The Python application in `src/klaude_code/` provides the behavior reference
and shared assets. Both use the same web viewer.

Module-level `AGENTS.md` files are loaded automatically when you touch files near them, so
there is no index to maintain here — put area-specific rules next to the code they govern.

## Commands

- `make install` — install the native Blood CLI and viewer under `~/.local` or `PREFIX`. Use `make install-python` for the editable Python tool.
- `make blood` — build the native CLI and viewer. Run `build/klaude` or `build/klaude acp`.
- `make blood-check test-blood` — check and test the native program.
- `make compare-blood` — compare both implementations using isolated fixtures.
- `make lint` / `make format` / `make test` — lint, format, and test Python.
- `uv run pytest tests/<area>/test_foo.py -x -q --tb=short` — single file.
- Bundle `klaude-config` and `klaude-session-logs` with the application and sync them to
  `~/.klaude/skills/`, respecting manifest-based protection for local edits and deletions.

## Usage Model Semantics

Internal `Usage` model (`protocol/models/usage.py`) uses **inclusive counts** — consumers must subtract when they want net values:

- `input_tokens` is the **total prompt** and includes `cached_tokens + cache_write_tokens` across all providers (including Bedrock ConverseStream, which adds cache counts on ingress). Legacy persisted Bedrock records written before that change may have `input_tokens < cached_tokens + cache_write_tokens`; use `Usage.normalized_input_tokens` and `Usage.net_input_tokens` so totals and net values stay consistent.
- `output_tokens` is the **total output** and includes `reasoning_tokens` (thinking / Google thoughts / OpenAI reasoning). Net text output = `Usage.net_output_tokens` (`max(output_tokens - reasoning_tokens, 0)`).

TUI display (`tui/components/metadata.py`) and aggregation (`cli/cost_cmd.py`) read `Usage.normalized_input_tokens`, `Usage.net_input_tokens`, and `Usage.net_output_tokens` — never treat `input_tokens` as "just the non-cached portion".

## Architecture Constraints

Layering is enforced by import-linter (`[tool.importlinter]` in `pyproject.toml`):

```
cli > tui > server > app > agent > tool/control > skill > session > config > llm > protocol > auth > log > prompts/const
```

- `prompts` is a bottom-layer package for model-facing text and small, dependency-free
  formatting helpers. Keep runtime orchestration out of it. The system prompt is assembled in
  `agent/system_prompt.py`.
- Tools must not import from `agent`, `app`, `tui`, or `server`; they receive everything through
  `ToolContext`.
- Sub-agent profiles are declared in `protocol/sub_agent.py` (bottom-up registration) while their
  runtime lives in `agent/` — adding a sub-agent means touching both.

## Model-Facing Text

Anything the model reads is context budget, so it is written once, in one place:

- Guidance about a single tool belongs in that tool's own description, not the system prompt.
- Cross-tool orchestration (which tool to reach for, what to do after a result) belongs in
  `build_dynamic_tool_strategy_prompt`.
- Prefer expressing a constraint in the tool schema (enums, required fields, parameter
  descriptions) or enforcing it in code over restating it in prose.
- Run `/context` to see what the window is actually spent on before adding more.

## Push Workflow

- Push completed changes directly to `main`; do not create a pull request or use the `submit-pr` skill.
- Before every push, inspect the commits being pushed relative to `origin/main` and run formatting, linting, tests, and a build. All checks must pass before pushing:

  ```bash
  make pre-push
  ```

- If formatting changes files, include those changes in the commit and rerun the affected checks before pushing.

## Python Conventions

- For complex function inputs or outputs, define a Pydantic model rather than returning tuples.
- Style, line length, import order, and type-hint modernization are enforced by `ruff` and `ty`;
  run `make format` rather than hand-matching a style.

# Klaude Code

A coding agent for your terminal. Klaude reads and edits files, runs commands, and delegates work to specialized sub-agents.

Use models from Anthropic, OpenAI, Google, OpenRouter, and other providers, or sign in with a ChatGPT subscription.

## Run the native Blood CLI

Build from a checkout on Apple silicon or Linux (arm64 or x86-64). You need Clang, curl, libcurl development headers, Git, Node.js and pnpm or npm. The build downloads Blood 0.0.26 and checks its SHA-256.

```bash
make install
klaude models
klaude
```

`make install` builds the native CLI and web viewer. It installs `klaude` and `klaude-code` in `~/.local/bin`. Add that directory to `PATH` if needed. Both commands use your existing configuration and sessions. Restart Klaude after installing and run `klaude -r` to resume.

To add credentials, run `klaude login` or set `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or `GEMINI_API_KEY`. Pick a model on first use.

Klaude restores your shell screen on exit. Run `klaude --no-alt-screen` to keep the conversation in scrollback. The TUI follows your terminal’s colors. Set `theme: light` or `theme: dark` in `~/.klaude/klaude-config.yaml` to pin a theme, or set `NO_COLOR=1` to disable colors.

In the default alternate screen, scroll to review the conversation. Drag over the text and press `Ctrl+C` to copy it. In Rex on macOS, `⌘C` also works. Press `Esc` to clear the selection, or `Ctrl+]` to switch between Klaude scrolling and your terminal’s native selection.

Installing over a uv tool replaces the two launchers and keeps the Python environment. To keep both versions on separate paths, choose a different prefix.

```bash
make install PREFIX="$HOME/.local/klaude-blood"
"$HOME/.local/klaude-blood/bin/klaude"
```

The installed program runs without Python, Node.js or the Blood compiler. `make blood-package` creates a relocatable archive and SHA-256 file in `dist/`. See [installation](docs/tasks/blood-port/packaging.md) and [compatibility notes](docs/tasks/blood-port/progress.md).

### Connect T3 Code over ACP v2

1. In T3 Code, open **Settings → Providers → Add provider → Set up manually → Run a local command**.
2. Set the executable to the absolute path printed by `command -v klaude` after installing the native CLI.
3. Add `acp` as the only argument. Use the same home directory as the CLI to share credentials and sessions.

Klaude speaks ACP v2 over stdio. It supports session replay, model selection, per-call permissions and questions. Built-in tools work without MCP. T3 can also pass stdio MCP servers when it opens or resumes a session. A v1-only client cannot connect.

### Install the Python release

Install the original Python CLI from [PyPI](https://pypi.org/project/klaude-code/) with [uv](https://docs.astral.sh/uv/getting-started/installation/).

```bash
uv tool install klaude-code
klaude login
cd your-project
klaude
```

Update the Python package with `klaude upgrade` or `uv tool upgrade klaude-code`. If uv manages the same launchers as the native install, upgrading or uninstalling the uv tool can replace or remove them. Run `make install` to restore the native commands.

## Work in the terminal

Describe a task in the input editor. Use `@path` to attach a file or directory, or paste an image with `ctrl-v`.

Klaude can search the codebase, edit files, run tests, and search the web. Specialized sub-agents handle code search, implementation, correctness review, and maintainability review. Use `/tasks` to inspect background agents and shell commands.

While Klaude works, you can send more input. `enter` queues a message for the next safe step boundary. `alt-enter` queues a follow-up for after the current turn.

### Choose a model

```bash
klaude models                 # Available models and role bindings
klaude models --all           # Include disabled entries and missing credentials
klaude -m                     # Open the model picker
klaude -m sonnet              # Choose by name
klaude -m sonnet@anthropic    # Choose a specific provider
```

If a model query has several matches, Klaude opens a filtered picker. Inside a session, use `/model` to switch models or `/sub-agent-model` to configure sub-agents.

The model catalog comes from your installed version and configuration. Use `klaude models` to check availability.

### Resume a conversation

```bash
klaude -c              # Resume the latest session in this directory
klaude -r              # Browse saved sessions
klaude -r SESSION_ID   # Resume by ID, unique prefix, or name
```

Each terminal runs its own conversation and background tasks. Exiting saves history and stops that process's owned work. Klaude asks for confirmation when tasks are still running. A session open in another process cannot be resumed at the same time.

Use `/fork-session` to branch a conversation. `/rewind` creates a branch from an earlier message and carries a summary of the discarded tail into the new session. Stop owned tasks before starting a new session or switching branches.

### Use interactive commands

Type `/` to browse commands and installed skills. These commands cover common tasks:

| Command | Action |
| --- | --- |
| `/init` | Create project instructions |
| `/model` | Switch the main model |
| `/sub-agent-model` | Configure sub-agent models |
| `/manage-providers` | Manage model and WebSearch providers |
| `/tasks` | Browse background tasks and their output |
| `/stop` | Stop session tasks and clear queued messages |
| `/context` | Inspect context usage |
| `/compact` | Summarize older context |
| `/status` | Show session usage and cost |
| `/copy` | Pick a code block or long reply. Use `/copy 1` for the latest reply or `/copy code` for the latest code block |
| `/fork-session` | Branch the conversation |
| `/rewind` | Branch from an earlier message with a summary |
| `/new` | Start a new conversation |
| `/exit` | Save history and exit |

Klaude compacts older context as the conversation approaches the model's limit. The agent can also use Handoff to summarize a long conversation and continue in a fresh context.

### Use keyboard shortcuts

| Key | Action |
| --- | --- |
| `enter` | Submit input |
| `alt-enter` | Queue a follow-up while the agent works |
| `ctrl-j` | Insert a newline |
| `shift-enter` | Insert a newline in supported terminals |
| `ctrl-l` | Open the model picker. Move with the arrow keys or scroll in the native alternate screen. Press `Enter` to switch models |
| `ctrl-v` | Paste an image |
| `ctrl-o` | Toggle compact and expanded transcript views |
| `ctrl-t` | Expand or fold diffs and compaction summaries |
| `esc` or `ctrl-c` | Interrupt the main agent when no text is selected |

## Add project instructions and skills

Klaude reads `AGENTS.md`, `CLAUDE.md`, and `AGENT.md` for project instructions. It loads instructions from the initial search paths and discovers scoped instructions near files as you work.

Project memory uses `~/.klaude/projects/<project-key>/memory/MEMORY.md`. Klaude also reads compatible Claude Code project memory. The index enters context automatically; the agent can read additional memory files as needed.

The bundled skills `klaude-config` and `klaude-session-logs` sync to `~/.klaude/skills/`. A manifest protects local edits and user-deleted skills from being overwritten or restored. Other skills can be installed separately with `npx skills`.

Shared user skills can live in `~/.agents/skills/`. Project skills can live in `.agents/skills/` or `.claude/skills/`. Same-name project skills override user skills; later user directories override earlier ones, so `~/.agents/skills/` takes precedence over `~/.klaude/skills/`. See the full order in the [configuration reference](docs/configuration.md#skill-directories).

Type `//` for skill-only completion. Use `/skill:name` or `//skill:name` to invoke a skill explicitly. The agent can also select a skill from its description and read its instructions.

## Configure providers and models

Run `klaude config` to edit `~/.klaude/klaude-config.yaml`. You can add providers, override built-in models, and set model fallback lists.

The [configuration reference](docs/configuration.md) covers credentials, model selection, sub-agent defaults, custom providers, and WebSearch.

## Run tasks from scripts

Use `klaude run` to start an independent background process:

```bash
id=$(klaude run "Investigate the failing tests and report the cause")
klaude brief "$id"
klaude wait "$id" --timeout 600
klaude output "$id"
```

`run` returns a session ID immediately. `wait` returns when the session finishes or needs attention. The default approval policy holds permission requests for your response. Use `klaude respond` to answer pending approvals or questions.

Use `klaude ps` to list online sessions and `klaude send SESSION_ID "message"` to message one. Messages require an online process. For one command that waits and prints the result, use `klaude run --wait "your task"`.

For command options, run `klaude --help` or `klaude COMMAND --help`. `klaude --skill` prints the integration guide with the models and agent types available in your configuration. Inside Klaude, agents use the native `Agent` and task-management tools for delegated work.

## Inspect history and costs

```bash
klaude web             # Open the read-only viewer of saved history
klaude cost            # Usage from the last 7 days
klaude cost --days 30  # Usage from the last 30 days
klaude cost --all      # All recorded usage
```

## Develop Klaude

The native build uses the [Blood toolchain](https://github.com/anomalyco/blood). To run from a checkout without installing, use `make blood` followed by `./build/klaude`. Run `make install` again to pick up source changes. Use `make blood-check test-blood` to check the package and test the native program. Run `make compare-blood` with Python 3.13+, uv and tmux to compare it with the original implementation.

To switch the commands back to an editable Python checkout, use Python 3.13 or later and uv. Building the shared web viewer requires Node.js and either pnpm or npm.

```bash
git clone https://github.com/inspirepan/klaude-code.git
cd klaude-code
uv sync
make install-python
```

For automatic upgrades of an editable Python install, set the following option in its clone.

```bash
git config --local klaude.autoUpgrade true
```

Interactive `klaude` launches then check `origin/main` and start the new version
when the installed clone can fast-forward. A dirty checkout, a different branch,
or divergent history skips the upgrade. Close other Klaude processes before
launching to update the shared install. Other clones keep manual upgrades. Set
`klaude.autoUpgrade` to `false` in the clone to turn it off.

Use the following checks during development:

```bash
make format      # Apply Python formatting and lint fixes
make lint        # Run ruff, ty, and import-linter
make test        # Run the Python non-network test suite
make build       # Build the web viewer and Python distributions
make verify-blood # Run native and comparison tests and create an archive
make pre-push    # Check and build both implementations
```

See [AGENTS.md](AGENTS.md) for repository conventions, [the model checklist](docs/add-model.md) to add or upgrade a model, and [CHANGELOG.md](CHANGELOG.md) for release history.

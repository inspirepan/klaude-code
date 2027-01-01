# Klaude Code

A coding agent for your terminal. Klaude reads and edits files, runs commands, and delegates work to specialized sub-agents.

Use models from Anthropic, OpenAI, Google, OpenRouter, and other providers, or sign in with a ChatGPT subscription.

## Install Klaude

### From PyPI

```bash
uv tool install klaude-code
klaude login
klaude
```

[Klaude Code 3](https://pypi.org/project/klaude-code/) ships the compiled Blood program, web viewer and built-in skills in each wheel. Both `klaude` and `klaude-code` run it directly. Python is only needed by the installer. You can also use `pipx install klaude-code`.

Supported platforms are macOS 15+ on Apple silicon and Linux with glibc 2.34+ on x86-64 or ARM64. Use `uv tool install 'klaude-code>=3'` to require a native wheel. Otherwise a package manager can select the last compatible Python release on other platforms.

To switch from the Python CLI, run `uv tool upgrade klaude-code` or `pipx upgrade klaude-code`. Your settings and sessions stay in place. Resume with `klaude -r`. To keep the Python CLI, pin `'klaude-code<3'`. Version 3 ships commands only and drops the old Python modules.

### From a native archive

Download the [latest release](https://github.com/inspirepan/klaude-code/releases/latest) and its matching `.sha256` file. Verify the archive, extract it into an empty directory and run `./bin/klaude` there. Keep the adjacent `bin/` and `share/` directories together. The Linux release archives include their network libraries. Run `klaude upgrade --check` to check for updates or `klaude upgrade` to install one.

### Build from source

Build from a checkout on Apple silicon or Linux (arm64 or x86-64). You need Clang, curl, libcurl development headers and Git. The build downloads Blood 0.0.26 and checks its SHA-256. The web viewer also needs Node.js and pnpm or npm to build.

```bash
make install
klaude models
klaude
```

- `make install` installs the native CLI and web viewer. It reuses the viewer until its sources, configuration or dependencies change.
- `make install-cli` installs the CLI, TUI and ACP support without Node.js. It leaves any installed viewer untouched.
- `make web` forces a viewer rebuild in the checkout. Run `make install` to install it.

Both install targets put `klaude` and `klaude-code` in `~/.local/bin`. Add that directory to `PATH` if needed. Both commands use your existing configuration and sessions. Restart Klaude after installing and run `klaude -r` to resume.

To add credentials, run `klaude login` or set `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or `GEMINI_API_KEY`. Pick a model on first use.

If a desktop client such as T3 Code cannot see your shell variables, run `klaude login --from-env` in your terminal. This saves recognized API keys locally and skips providers with saved keys. Use `klaude login opencode-go --from-env` to import just OpenCode Go.

Klaude restores your shell screen on exit. Run `klaude --no-alt-screen` to keep the conversation in scrollback. The TUI follows your terminal’s colors. Set `theme: light` or `theme: dark` in `~/.klaude/klaude-config.yaml` to pin a theme, or set `NO_COLOR=1` to disable colors.

In the default alternate screen, scroll to review the conversation. Drag over the text and press `Ctrl+C` to copy it. In Rex on macOS, `⌘C` also works. Press `Esc` to clear the selection, or `Ctrl+]` to switch between Klaude scrolling and your terminal’s native selection.

Installing over a uv tool replaces the two launchers and keeps the Python environment. To keep both versions on separate paths, choose a different prefix.

```bash
make install PREFIX="$HOME/.local/klaude-blood"
"$HOME/.local/klaude-blood/bin/klaude"
```

The installed program runs without Python, Node.js or the Blood compiler. `make blood-package` creates a relocatable archive and SHA-256 file in `dist/`. Keep `bin/` and `share/` together when moving an extracted release.

### Connect T3 Code over ACP v2

1. In T3 Code, open **Settings → Providers → Add provider → Set up manually → Run a local command**.
2. Set the executable to the absolute path printed by `command -v klaude` after installing the native CLI.
3. Add `acp` as the only argument. Use the same home directory as the CLI to share credentials and sessions.

Klaude speaks ACP v2 over stdio. It supports session replay, forking from the current session head, model selection, per-call permissions and questions. Use `/compact` to summarize context and `$name` to invoke a skill. Clients can receive prompt suggestions, file changes, live shell output and turn usage. T3 also receives child session updates.

Google models with vision enabled receive inline PDF, audio and video resources. Other models use extracted PDF text and reject audio and video submissions.

Built-in tools work without MCP. T3 can also pass stdio MCP servers when it opens or resumes a session. A v1-only client cannot connect.

## Work in the terminal

Describe a task in the input editor. Use `@path` to attach a file or directory, or paste an image with `ctrl-v`.

Klaude can search the codebase, edit files, run tests, and search the web. Specialized sub-agents handle code search, implementation, correctness review, and maintainability review. Use `/tasks` to inspect background agents and shell commands.

While Klaude works, you can send more input. `enter` queues a message for the next safe step boundary. `alt-enter` queues a follow-up for after the current turn.

When a gray suggestion follows your typing, `tab` accepts it and `enter` sends only what you typed. With an empty prompt, either key loads the suggestion for editing.

Three or more consecutive successful reads, searches, or directory listings collapse into one line. Press `ctrl-o` to see each step or the full answer to a long `/btw` question.

Failed commands show up to three diagnostic lines. After file edits, the usage line includes file and line counts plus the outcome of recognized checks when space permits. Repeating the same command in the same directory updates its result. Use `/changes` to see individual attempts.

Below each reply, `5s · ↑18.3k ↓12` shows elapsed time, input tokens excluding cache reads and writes, and output tokens excluding reasoning. The footer tracks session totals. Press `ctrl-o` to see the model, timestamp, token breakdown, and loaded files.

### Choose a model

```bash
klaude models                 # Available models and role bindings
klaude models --all           # Include disabled entries and missing credentials
klaude -m                     # Open the model picker
klaude -m sonnet              # Choose by name
klaude -m sonnet@anthropic    # Choose a specific provider
```

If a model query has several matches, Klaude opens a filtered picker. Press `Ctrl-L` or run `/model` to choose the main model. Use ↑/↓ to browse models, ← to choose another role, → to adjust reasoning effort, and Tab to switch speed.

The model catalog comes from your installed version and configuration. Use `klaude models` to check availability.

Run `klaude doctor` to check local model settings, credential presence, the ACP executable and PATH, and command-line dependencies. It makes no network requests. Blocking problems exit with code 1.

### Resume a conversation

```bash
klaude -c              # Resume the latest session in this directory
klaude -r              # Browse saved sessions
klaude -r SESSION_ID   # Resume by ID, unique prefix, or name
```

In `klaude -r`, type to search this directory’s sessions. Titles and recent previews filter immediately. Full-text matches from saved history, including earlier compacted messages, appear in the preview as the index catches up. Press Enter to resume.

Each terminal runs its own conversation and background tasks. Exiting saves history and stops that process's owned work. Klaude asks for confirmation when tasks are still running. A session open in another process cannot be resumed at the same time.

Use `/fork-session` to branch a conversation. `/rewind` creates a branch from an earlier message and carries a summary of the discarded tail into the new session. Stop owned tasks before starting a new session or switching branches.

### Use interactive commands

Type `/` to browse grouped commands and installed skills. Type `//` to show only skills. These commands cover common tasks:

| Command | Action |
| --- | --- |
| `/init` | Create project instructions |
| `/model` | Select the main model or configure a role |
| `/manage-providers` | Manage model and WebSearch providers |
| `/tasks` | Browse agents and shells together. Enter opens output, `m` messages a running agent, `x` asks to stop, `/` filters, Tab cycles status |
| `/stop` | Stop session tasks and clear queued messages |
| `/context` | Inspect context usage |
| `/compact [focus]` | Summarize older context after the current turn. Use `/compact --cancel` to remove a queued request |
| `/recap` | Get a short recap while the current task continues |
| `/status` | Show session usage and cost |
| `/changes` | Show file-tool edits and recognized checks for the current or most recent turn, even while it runs |
| `/btw QUESTION` | Ask about the current context without changing the main task. Tab toggles this mode while busy |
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
| `tab` | Accept a suggestion while idle or toggle a side question while busy |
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

The bundled skills `klaude-session-logs` and `klaude-visuals` sync to `~/.klaude/skills/`. A manifest protects local edits and user-deleted skills from being overwritten or restored. Other skills can be installed separately with `npx skills`.

Shared user skills can live in `~/.agents/skills/`. Project skills can live in `.agents/skills/` or `.claude/skills/`. Same-name project skills override user skills; later user directories override earlier ones, so `~/.agents/skills/` takes precedence over `~/.klaude/skills/`. See the full order in the [configuration reference](docs/configuration.md#skill-directories).

Type `//` for skill-only completion. Klaude checks for skill changes about once a second, refreshes open completion menus and sends updated command lists to ACP clients. Use `/skill:name` or `//skill:name` to invoke a skill explicitly. The agent can also select a skill from its description and read its instructions.

Set `metadata.klaude-command` to `"true"` in a skill’s YAML frontmatter to accept `/name` at the start of a message. This repository’s [`/delete-comment`](.claude/skills/delete-comment/SKILL.md) uses that shortcut and stays out of the automatic skill list.

## Configure providers and models

Run `klaude config` to edit `~/.klaude/klaude-config.yaml`. You can add providers, override built-in models, and choose one model per role.

Run `klaude config show` to inspect effective role bindings and `klaude config validate` to check your settings. The agent can read `klaude://help` for the installed version's configuration reference and `klaude://models` for available models.

The [configuration reference](docs/configuration.md) covers credentials, model selection, sub-agent defaults, custom providers, and WebSearch.

## Run tasks from scripts

Use `klaude run` to start an independent background process:

```bash
id=$(klaude run "Investigate the failing tests and report the cause")
klaude brief "$id"
klaude wait "$id" --timeout 600
klaude output "$id"
```

`run` returns a session ID immediately. `wait` returns when the session finishes or needs attention. For a pending question, use `klaude respond SESSION_ID` with one of `--option N`, `--text TEXT` or `--deny`.

Use `klaude ps` to list online sessions and `klaude send SESSION_ID "message"` to message one. Messages require an online process. For one command that waits and prints the result, use `klaude run --wait "your task"`.

`klaude run --wait --stats "your task"` writes elapsed time, input, output, cached tokens and tool counts to stderr. Standard output stays available for the answer or `--json`. With `--session`, counting begins at the delivered message. Stats cover the main agent and exclude separate child sessions and auxiliary requests.

For command options, run `klaude --help` or `klaude COMMAND --help`. `klaude --skill` prints the integration guide with the models and agent types available in your configuration. Inside Klaude, agents use the native `Agent` and task-management tools for delegated work.

## Inspect history and costs

```bash
klaude search cache miss                    # Both terms in one event, in any order
klaude search --literal "cache miss"        # Contiguous phrase
klaude search "缓存" --all --limit 5        # All working directories
klaude search "timeout" --session ID --json # One saved session
klaude web             # Open the read-only viewer of saved history
klaude cost            # Usage from the last 7 days
klaude cost --days 30  # Usage from the last 30 days
klaude cost --all      # All recorded usage
```

`klaude search` searches saved conversations in the current working directory, including turns before compaction. It splits on whitespace even inside a quoted argument. Original user messages rank first, with contiguous phrases preferred within each group. Each hit links to an event and, when available, its turn. Pass `session://ID/event/N` or `session://ID/turn/N` to the agent's Read tool. Numbers start at 1. Use `current` for the active session.

Search builds a local SQLite FTS5 index in `~/.klaude/search.db` on demand. It stores searchable text, including tool inputs and outputs. It indexes individual Han characters and adjacent pairs alongside trigrams. Other one- and two-character terms scan the selected candidates. Use `--rebuild` with a query to refresh the selected sessions from their JSONL logs.

Read also accepts `skill://NAME` for discovered skills, `task://ID/output` for owned background tasks and `agent://ID` for child results by task or child session ID. Task and agent pages use one-based byte offsets. Continue with the returned `next_offset`.

## Develop Klaude

Run `make blood-cli` (or `make blood` to include the viewer) and launch `./build/klaude` to try a change without installing it. The [Blood compiler](https://github.com/anomalyco/blood) and locked dependencies are cached after the first build. Use `BLOOD_OFFLINE=1` to rebuild from that cache.

```sh
make lint
make test
make build
```

`make pre-push` also runs `make compare-blood`. This checks the native CLI against a frozen Python reference extracted from Git history into a temporary directory. It needs a full clone, uv, Python 3.13 and tmux. The reference shares the viewer and tool text with the native build.

`make blood-wheel` builds a native wheel and matching release archive in `dist/` and tests the wheel with uv. Linux wheels use Debian 12, Clang 19, CMake, xz, `libssl-dev`, `libnghttp2-dev`, `zlib1g-dev`, `libbrotli-dev` and `libzstd-dev`. The build verifies the curl source archive, links the network libraries statically and checks the result with auditwheel.

`make build-python` rebuilds only the frozen 2.x reference wheel and source archive in `dist/`. To install the reference alongside the native CLI, use `make install-python PREFIX="$HOME/.local/klaude-python"`. Without a separate prefix it replaces the same two commands.

See the [release history](CHANGELOG.md) and [migration checks](docs/tasks/blood-port/progress.md).

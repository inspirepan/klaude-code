# Configuration reference

Klaude reads user configuration from `~/.klaude/klaude-config.yaml`. `klaude config` opens that file in your editor.

User settings merge with the [built-in configuration](../assets/config/assets/builtin_config.yaml). Matching `provider_name` values inherit provider settings. Matching `model_name` values override individual model settings. Omitted fields keep their built-in values.

## Credentials

`klaude login` lists providers and configures credentials.

- Run `klaude login chatgpt` to sign in. Choose a saved account or add another account or workspace. The picker marks the active account with `*`. Each registration has a distinct client ID, even when two accounts share an email address.
- Klaude verifies the OpenAI ID token before switching accounts. If ChatGPT plan usage is disabled or an older login lacks a recorded grant, sign in again to grant access or run `klaude login openai` to use an API key.
- Run `klaude logout chatgpt` to sign out of one account. Klaude attempts to revoke the renewable session and clears its local tokens. If revocation could not be confirmed, disconnect the app in ChatGPT Settings. The saved registration and host ID remain available for later sign-ins.

API keys configured through login are stored in `~/.klaude/klaude-auth.json`. Environment variables take precedence over stored keys. Provider configuration supports `${VAR_NAME}` references and `${FIRST_VAR|SECOND_VAR}` alternatives.

Run `klaude login --from-env` from a shell that has the keys to save them for clients such as T3 Code. Add a provider name to limit the import, for example `klaude login opencode-go --from-env`. Klaude imports only recognized provider and search API keys, excludes AWS and OAuth, and skips providers with a saved key under any recognized name. OpenCode Go checks `OPENCODE_GO_API_KEY` before `OPENCODE_API_KEY` and saves the detected name. The file contains plaintext credentials with owner-only permissions. Changes to the shell variables do not update the saved copy.

Common credential variables include:

| Provider | Environment variables |
| --- | --- |
| Anthropic | `ANTHROPIC_API_KEY` |
| OpenAI | `OPENAI_API_KEY` |
| OpenRouter | `OPENROUTER_API_KEY` |
| Google | `GEMINI_API_KEY` |
| DeepSeek | `DEEPSEEK_API_KEY` |
| Moonshot | `MOONSHOT_API_KEY` |
| MiniMax | `MINIMAX_API_KEY` |
| OpenCode Go | `OPENCODE_GO_API_KEY` or `OPENCODE_API_KEY` |
| Azure OpenAI Responses | `AZURE_OPENAI_API_KEY` and `AZURE_OPENAI_ENDPOINT` or `AZURE_OPENAI_BASE_URL` |
| AWS Bedrock | `AWS_BEDROCK_ACCESS_KEY_ID`, `AWS_BEDROCK_SECRET_ACCESS_KEY`, and `AWS_BEDROCK_REGION` |

Bedrock also accepts the standard `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, and `AWS_REGION` variables. The built-in configuration contains the full provider list, including disabled providers. `klaude models --all` includes models whose providers lack credentials.

## Model preferences

Use `/model` to inspect role bindings. Select a role with ↑/↓, preview a model with ←/→ and adjust effort with [ or ]. Press Enter to apply a preview or open the searchable picker. Esc discards a preview or returns to the previous panel. Use `r` to reset a role, `a` to choose a profile, `f` to prefer a provider and `p` to manage providers.

- `auto` (default) uses an available `preferred_provider`, then ChatGPT, then the first available provider. With the built-in ChatGPT catalog, the default is Sol for the main role, Luna for fast tasks and Finder, and Sol at high effort for both reviewers.
- `inherit` uses the main model for unassigned roles.
- `custom` uses your configured preferences and the built-in fallback lists. Set `main_model` to skip the initial model picker.

Explicit role settings override profile defaults. A model supplied to an individual Agent call applies only to that call. Forks otherwise follow the active parent. Changing a profile leaves the current session model in place.

```sh
klaude config show
klaude config set preferred_provider chatgpt
klaude config set sub_agent_models.finder gpt-6.2-sol:high@chatgpt
klaude config reset sub_agent_models.finder
klaude config validate
```

The agent can use Read with `klaude://help`, `klaude://config/schema`, `klaude://config`, `klaude://models`, `klaude://providers` and `klaude://skills`. The installed CLI supplies the help pages. The live configuration view includes session overrides and excludes credentials.

The model settings accept a selector or an ordered list of selectors:

```yaml
main_model:
  - sonnet
  - gpt-6.2-sol

fast_model: haiku
compact_model: gemini-flash
```

Use `model_name@provider` to select a provider, such as `sonnet@anthropic`. An unqualified selector expands into available providers in `provider_list` order. Klaude tries those candidates before the next selector in the list.

Runtime fallback handles non-retryable failures such as quota, billing, permission, and unavailable-model errors. Enter switches the main model for this session. Ctrl-S also saves the selection at the front of `main_model`, preserving the remaining fallback order.

The helper settings have these roles:

| Setting | Role |
| --- | --- |
| `main_model` | Main conversation |
| `fast_model` | Session-title generation |
| `compact_model` | Compaction and helper tasks |

An unavailable helper preference falls back to its built-in default, then to the main model. An unset helper preference inherits the main model.

## In-flight changes

Changing only reasoning effort takes effect on the next model request in the current turn. A model or speed change waits until the turn ends. For GPT-6 on the official OpenAI Responses endpoint, Klaude keeps the initial effort in the request and records later changes as `configuration_update` items.

During generation, Klaude sends plain-text follow-ups over the active GPT-6 WebSocket. An automatic continuation inherits the original settings. Commands, attachments and references wait for the next input boundary. If steering fails, Klaude keeps the message for regular submission.

Set `KLAUDE_OPENAI_WEBSOCKET=0` to use HTTP streaming and keep effort updates. Set `KLAUDE_OPENAI_GPT6=0` to disable both GPT-6 extensions. Third-party Responses endpoints require explicit opt-in with `KLAUDE_OPENAI_GPT6=1` and, for live steering, `KLAUDE_OPENAI_WEBSOCKET=1`.

## Sub-agent models

`sub_agent_models` maps registered agent types to model preferences:

```yaml
sub_agent_models:
  general-purpose: sonnet
  finder:
    - haiku
    - gemini-flash
  code-reviewer: opus
```

The registered types are:

| Type | Role |
| --- | --- |
| `general-purpose` | Autonomous implementation and other multi-step tasks |
| `general-purpose-fork-context` | General-purpose work with the parent's conversation history |
| `finder` | Codebase search and exploration |
| `code-reviewer` | Correctness review |
| `code-maintenance-reviewer` | Maintainability review |

Missing entries follow the selected profile. Unavailable sub-agent preferences fall back to the parent model. `/sub-agent-model` changes these preferences interactively. `klaude config show` shows each role's source and reset target.

## Custom providers and models

The following example adds a model to an existing provider and defines a separate OpenAI-compatible provider:

```yaml
provider_list:
  - provider_name: openrouter
    model_list:
      - model_name: custom-coder
        model_id: vendor/model-id
        context_limit: 128000
        cost: { input: 0.3, output: 0.9 }

  - provider_name: local
    protocol: openai
    base_url: http://localhost:8000/v1
    api_key: ${LOCAL_MODEL_API_KEY}
    model_list:
      - model_name: local-coder
        model_id: local-model-id
        context_limit: 32768
        supports_vision: false
```

The model IDs and limits above are placeholders for the server's actual values. Prices are per million tokens. `supports_vision` defaults to `true`. Text-only models need `false`.

`cost.peak` uses half-open time windows in `timezone` (default `Asia/Shanghai`). Omit `weekdays` for every day. Overnight windows start on the named day. Dates in `exclude_dates` use local calendar days. DeepSeek's built-in calendar covers the published 2026 and 2027 holiday schedules.

`cost.tiers` selects the highest `above` threshold strictly below the request's input count, including cache reads and writes. The selected rates apply to the whole request. Omitted rates keep their time-adjusted values.

Supported protocols

| Value | API |
| --- | --- |
| `anthropic` | Anthropic Messages |
| `openai` | OpenAI Chat Completions |
| `responses` | OpenAI Responses |
| `openrouter` | OpenRouter, including reasoning details |
| `chatgpt_oauth` | ChatGPT subscription authentication |
| `google` | Google Gemini |
| `bedrock` | AWS Bedrock for Claude |

Run `klaude models --all --json` to inspect resolved model settings. See the [native configuration schema](../blood/config/schema.blood) for supported fields.

## Add selected models to the built-in catalog

In a Klaude session opened in this checkout, use `/update-builtin-models` with a provider and optional model IDs. The [repository skill](../.claude/skills/update-builtin-models/SKILL.md) also covers manual review of existing entries.

From a source checkout, run the following commands to list compatible models, preview a selection, and apply it to [the built-in YAML](../assets/config/assets/builtin_config.yaml). Substitute the exact IDs you want. The script reuses the viewer's YAML parser. If the viewer dependencies are absent, install just the parser with `npm install --prefix scripts --no-save --no-package-lock --ignore-scripts yaml@2.9.1`.

```sh
node scripts/builtin-models.mjs opencode-go
node scripts/builtin-models.mjs opencode-go glm-5.4
node scripts/builtin-models.mjs opencode-go glm-5.4 --write
git diff -- assets/config/assets/builtin_config.yaml
make install-cli
```

- Only this maintenance command fetches the public models.dev v2 catalog. Pass `--catalog FILE` to reuse an offline snapshot.
- The list compares local context and output limits with the catalog. Existing IDs and aliases are protected. Pass several IDs together or use `--name` to set a selector for one ID.
- Review model access, pricing tiers, peak rates, reasoning defaults, and routing before committing. For a gateway or subscription with no matching catalog, use `--source PROVIDER` only after verifying access and limits.

## WebSearch providers

`/manage-providers` controls which WebSearch providers are enabled and their order. The default order is Parallel, Exa, Brave, DeepSeek, then OpenAI. Providers without credentials are skipped. Request failures fall back to the next provider.

| Search provider | Environment variable |
| --- | --- |
| Parallel | `PARALLEL_API_KEY` |
| Exa | `EXA_API_KEY` |
| Brave | `BRAVE_API_KEY` |
| DeepSeek | `DEEPSEEK_API_KEY` |
| OpenAI | `OPENAI_API_KEY` |

DeepSeek uses its standalone Search API. OpenAI search uses a model.

## Skill directories

The bundled skills `klaude-session-logs` and `klaude-visuals` sync to `~/.klaude/skills/`. A manifest protects local edits and user-deleted skills from being overwritten or restored. Other skills can be installed independently. User directories are searched in this order, with later entries overriding earlier entries of the same name:

1. `~/.claude/skills/`
2. `~/.klaude/skills/`
3. `~/.agents/skills/`
4. `~/.config/agents/skills/`

Project discovery searches ancestor directories for `.claude/skills/` and `.agents/skills/`. Nearer directories override more distant directories. In the same directory, `.agents/skills/` takes precedence. Hidden child directories are skipped, and directory symlinks are supported.

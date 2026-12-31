---
name: builtin-providers
description: Builtin provider credentials, protocols, and model discovery
---

# Builtin Providers

Run `klaude models` to see locally available models and role bindings. `klaude models --all` includes disabled models and unavailable providers; `--json` emits machine-readable output. Availability reflects local configuration and credentials, not a live request. For the current builtin catalog, provider order, model IDs, variants, prices, and default preferences, inspect `assets/config/assets/builtin_config.yaml` in the klaude-code source. User configuration can override these defaults.

## Maintaining the built-in catalog

For the full repository workflow, see `.claude/skills/update-builtin-models/SKILL.md` in a Klaude checkout or invoke `/update-builtin-models` there.

When asked to add a built-in model in a Klaude checkout, run `node scripts/builtin-models.mjs <provider>` to list compatible candidates. Append the requested model IDs for a preview. Add `--write` to insert only those IDs. Inspect the YAML diff for provider-specific prices, limits and reasoning defaults. Keep existing overrides. See `docs/configuration.md` for offline use and setup.

## Providers and Credentials

| Provider | Protocol | Credentials or login |
|----------|----------|----------------------|
| `youtu-anthropic` | `anthropic` | `YOUTU_API_KEY`; disabled by default |
| `anthropic` | `anthropic` | `ANTHROPIC_API_KEY` |
| `aws-bedrock` | `bedrock` | `AWS_BEDROCK_ACCESS_KEY_ID`, `AWS_BEDROCK_SECRET_ACCESS_KEY`, `AWS_BEDROCK_REGION`; falls back respectively to `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION` |
| `openai` | `responses` | `OPENAI_API_KEY` |
| `google` | `google` | `GEMINI_API_KEY` |
| `deepseek` | `anthropic` | `DEEPSEEK_API_KEY` |
| `moonshot-cn` | `anthropic` | `MOONSHOT_API_KEY` |
| `moonshot-ai` | `openai` | `MOONSHOT_API_KEY` |
| `opencode-go` | `openai` | `OPENCODE_GO_API_KEY`; falls back to `OPENCODE_API_KEY` |
| `chatgpt` | `chatgpt_oauth` | `klaude login chatgpt` |
| `openrouter` | `openrouter` | `OPENROUTER_API_KEY` |

Bedrock also supports an `aws_profile` plus `aws_region` in provider configuration. The table describes builtin defaults; custom providers and overrides can use different credentials or endpoints.

## Credential Setup

- Set the relevant environment variable, or run `klaude login` to choose a provider and save an API key in `~/.klaude/klaude-auth.json`.
- For desktop clients that lack shell variables, use `klaude login <provider> --from-env` with permission to persist the key. Omit the provider only when importing all recognized API keys. Existing saved credentials are skipped.
- Use `klaude login chatgpt` for subscription OAuth. `klaude logout <provider>` removes a login.
- Provider config can reference `${ENV_VAR}` or `${FIRST_VAR|SECOND_VAR}`. For each name, the environment takes precedence over stored credentials.

See [config-file.md](config-file.md) for configuration, model selection, and merge rules.

# Klaude help

Use Read with these addresses. No source checkout is needed.

- klaude://models — available selectors, aliases, reasoning levels and live role bindings
- klaude://config — active model settings, sources and reset targets
- klaude://config/schema — configuration fields and editing examples
- klaude://providers — provider availability and enabled state
- klaude://skills — discovered skill names and paths. Read skill://NAME for instructions.
- klaude://help/providers — provider setup and authentication
- klaude://help/agents — background jobs and session commands
- klaude://help/skills — skill discovery and installation
- klaude://help/memory — instruction and memory files

For authorized changes, inspect the live resources, use klaude config set KEY VALUE or klaude config reset KEY, then run klaude config validate and klaude config show. Prefer these commands over rewriting YAML. Use klaude login for credentials. Never print keys or auth files. Consult klaude COMMAND --help for command options.

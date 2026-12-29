#!/bin/sh
# Exercise the native CLI and real JSONL codec with an isolated home and no inherited credentials.
set -eu
root=$(CDPATH='' cd -- "$(dirname -- "$0")/../../.." && pwd)
stage=$(mktemp -d "${TMPDIR:-/tmp}/klaude-context.XXXXXXXX")
trap 'rm -rf "$stage"' EXIT
case ${PROFILE:---dev} in
    --dev) set -- ;;
    --release) set -- --release ;;
    *) echo "Expected PROFILE=--dev or --release" >&2; exit 2 ;;
esac
"$root/scripts/blood-module" "$@" --driver "$root/tests/blood/context/driver.blood" "$stage/context" context config session
export HOME="$stage/context-smoke-home"
mkdir -p "$HOME"
run_context() {
    env -i PATH="$PATH" HOME="$HOME" KLAUDE_ASSETS="$root/src/klaude_code" COLUMNS=120 "$stage/context" "$@"
}
[ "$(run_context price)" = "¥12.02
¥6.01
¥12.02
¥6.01" ]
[ "$(run_context roundtrip)" = "roundtrip ok" ]
[ "$(run_context cost --all)" = "No usage data found." ]
ledger="$HOME/.klaude/projects/work/sessions/compaction/events.jsonl"
cat >> "$ledger" <<'JSONL'
{"type":"TaskMetadataItem","data":{"created_at":"2026-08-17T19:00:00","main_agent":{"model_name":"real-id","provider":"demo","usage":{"input_tokens":20,"cached_tokens":100,"output_tokens":5,"input_cost":0.1}},"sub_agent_task_metadata":[{"model_name":"child","provider":"demo","usage":{"input_tokens":25,"currency":"CNY","output_cost":0.25}}]}}
{"type":"LLMRequestEntry","data":{"created_at":"2026-08-17T19:01:00","kind":"cache_warm","model":"real-id","provider":"demo","usage":{"input_tokens":200,"cached_tokens":120,"cache_write_tokens":30,"cache_write_cost":0.05}}}
JSONL
write_config() {
    cat > "$HOME/.klaude/klaude-config.yaml" <<YAML
provider_list:
  - provider_name: demo
    protocol: openai
    api_key: fake-never-copy
    model_list:
      - model_id: real-id
        model_label: "$1"
YAML
}
write_config 'First label'
[ "$(run_context reports)" = "reports ok" ]
run_context cost --all > "$stage/first"
grep -q 'First label' "$stage/first"
grep -Eq '\(total\) +95 +220 +5 +350 +\$0.15 +¥0.25' "$stage/first"
cache="$HOME/.klaude/cache/cost_cache.json"
cp "$cache" "$stage/cache-before"
write_config 'Renamed [v1]'
run_context cost --all > "$stage/second"
grep -Fq 'Renamed [v1]' "$stage/second"
cmp "$stage/cache-before" "$cache"
if grep -F 'fake-never-copy' "$stage/first" "$stage/second" "$cache" "$ledger"; then exit 1; fi
printf 'Context smoke passed\n'

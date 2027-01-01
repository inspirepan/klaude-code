import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, readdirSync, realpathSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { test } from "node:test";

const root = resolve(import.meta.dirname, "../../..");
const binary = realpathSync(process.env.KLAUDE_BIN || join(root, "build/klaude"));
const secret = "sensitive-doctor-fixture";

function setup(t) {
  const home = mkdtempSync(join(tmpdir(), "klaude-doctor-"));
  t.after(() => rmSync(home, { recursive: true, force: true }));
  const dir = join(home, ".klaude");
  mkdirSync(dir);
  const config = join(dir, "klaude-config.yaml");
  const auth = join(dir, "klaude-auth.json");
  function run(status, extra = {}, args = ["doctor"]) {
    const env = { HOME: home, PATH: home, KLAUDE_ASSETS: join(root, "assets"), ...extra };
    const result = spawnSync(binary, args, { cwd: home, env, encoding: "utf8", timeout: 5000 });
    const text = result.stdout + result.stderr;
    assert.ok(!text.includes(secret));
    assert.equal(result.status, status, text);
    return text;
  }
  return { home, dir, config, auth, run };
}

test("structured config edits preserve credentials and role pins, reset to live defaults and reject invalid values", t => {
  const { config, auth, run } = setup(t);
  const store = JSON.stringify({ env: { OPENAI_API_KEY: secret, OPENCODE_API_KEY: secret } });
  writeFileSync(auth, store);
  writeFileSync(config, "theme: dark\n");
  const command = (...args) => run(0, {}, ["config", ...args]);
  const role = key => JSON.parse(command("show")).roles.find(r => r.role === key);
  command("set", "preferred_provider", "OpenAI");
  assert.equal(role("main").selector, "gpt-6.2-sol@openai");
  assert.equal(role("finder").selector, "gpt-6-luna@openai");
  command("set", "sub_agent_models.finder", "gpt-6.2-sol:high@openai");
  command("set", "model_profile", "inherit");
  assert.equal(role("finder").source, "pinned");
  assert.equal(role("finder").effort, "high");
  command("reset", "sub_agent_models.finder");
  assert.equal(role("finder").source, "inherit");
  command("reset", "model_profile");
  assert.equal(role("finder").selector, "gpt-6-luna@openai");
  assert.equal(role("code-reviewer").effort, "high");
  command("validate");
  const before = readFileSync(config, "utf8");
  assert.match(before, /theme: dark/);
  assert.doesNotMatch(before, /api_key|sub_agent_models|gpt-6/);
  for (const [key, value] of [["model_profile", "bogus"], ["preferred_provider", "missing"], ["main_model", "unknown"],
    ["sub_agent_models.missing", "gpt-6-luna"], ["sub_agent_models.general-purpose-fork-context", "gpt-6-luna"], ["api_key", "key"]]) {
    run(1, {}, ["config", "set", key, value]);
  }
  assert.equal(readFileSync(config, "utf8"), before);
  assert.equal(readFileSync(auth, "utf8"), store);
  writeFileSync(config, "sub_agent_models: {finder: unknown}\n");
  assert.match(run(1, {}, ["config", "validate"]), /unavailable/);
  for (const yaml of ["sub_agent_models: {findre: unknown}", "main_modle: unknown"]) {
    writeFileSync(config, yaml);
    assert.match(run(1, {}, ["config", "validate"]), /Unknown/);
    run(1, {}, ["config", "set", "model_profile", "inherit"]);
    assert.equal(readFileSync(config, "utf8"), yaml);
  }
});

test("legacy lists select only the first entry and saving a model replaces the old choice", t => {
  const { config, auth, run } = setup(t);
  writeFileSync(auth, JSON.stringify({ env: { OPENCODE_API_KEY: secret, OPENAI_API_KEY: secret } }));
  const stale = "main_model: [unknown, deepseek-flash@opencode-go]\n";
  writeFileSync(config, stale);
  assert.match(run(1, {}, ["config", "validate"]), /unavailable/);
  assert.equal(readFileSync(config, "utf8"), stale);
  const roles = () => JSON.parse(run(0, {}, ["config", "show"])).roles;
  const legacy = "main_model: [gpt-6.2-sol@openai, deepseek-flash@opencode-go]\nfast_model: [gpt-6-luna@openai, unknown]\n";
  writeFileSync(config, legacy);
  assert.equal(roles().find(r => r.role === "main").selector, "gpt-6.2-sol@openai");
  assert.equal(readFileSync(config, "utf8"), legacy);
  run(0, {}, ["config", "set", "main_model", "deepseek-flash@opencode-go"]);
  const updated = readFileSync(config, "utf8");
  assert.match(updated, /main_model: deepseek-flash@opencode-go/);
  assert.match(updated, /fast_model: gpt-6-luna@openai/);
  assert.doesNotMatch(updated, /gpt-6.2-sol|unknown/);
});

test("doctor uses separate ACP command and argument, respects symlinks and leaves credentials untouched", t => {
  const { home, dir, config, auth, run } = setup(t);
  symlinkSync(binary, join(home, "klaude"));
  writeFileSync(config, "main_model: [deepseek-flash@opencode-go, unknown]\n");
  const creds = JSON.stringify({ env: { OPENCODE_API_KEY: secret } });
  writeFileSync(auth, creds);
  const text = run(0);
  assert.match(text, /deepseek-flash@opencode-go \(API key configured\)/);
  assert.ok(text.includes("ACP v2 command: " + binary + "\n       argument: acp"));
  assert.doesNotMatch(text, /PATH/);
  assert.match(text, /warn +missing git/);
  assert.equal(readFileSync(auth, "utf8"), creds);
  assert.deepEqual(readdirSync(dir).sort(), ["klaude-auth.json", "klaude-config.yaml"]);
});

test("doctor distinguishes missing credentials, disabled models, and invalid config without echoing secrets", t => {
  const { config, run } = setup(t);
  assert.match(run(1), /no available model/);
  writeFileSync(config, "main_model: deepseek-flash@opencode-go\n");
  assert.match(run(1), /missing credentials.*klaude login/);
  assert.match(run(0, { OPENCODE_API_KEY: secret }), /klaude missing from PATH/);
  writeFileSync(config, "main_model: deepseek-flash@opencode-go\nprovider_list: [{provider_name: opencode-go, disabled: true}]\n");
  assert.match(run(1, { OPENCODE_API_KEY: secret }), /main_model disabled/);
  writeFileSync(config, JSON.stringify({ provider_list: [{ protocol: secret, api_key: secret }] }));
  assert.match(run(1), /cannot load configuration/);
});

test("doctor detects PATH shadowing and missing resources, and supports offline help", t => {
  const { home, run } = setup(t);
  symlinkSync("/bin/sh", join(home, "klaude"));
  const text = run(0, { OPENCODE_API_KEY: secret });
  assert.match(text, /PATH selects another klaude/);
  assert.match(text, /model deepseek-flash@opencode-go/);
  writeFileSync(join(home, ".klaude/klaude-config.yaml"), "model_profile: custom\n");
  assert.match(run(0, { OPENCODE_API_KEY: secret }), /main_model unset/);
  assert.match(run(1, { KLAUDE_ASSETS: home }), /assets missing/);
  assert.match(run(0, { KLAUDE_ASSETS: home }, ["doctor", "--help"]), /Usage: klaude doctor/);
  assert.match(run(0, {}, ["--help"]), /doctor +Check local/);
  assert.match(run(2, {}, ["doctor", "--invalid"]), /No such option/);
});

test("doctor only inspects a saved OAuth login, even when it is due for refresh", t => {
  const { config, auth, dir, run } = setup(t);
  writeFileSync(config, "main_model: gpt-6.3-astra@chatgpt\n");
  const creds = JSON.stringify({ chatgpt: { client_id: "local", access_token: secret, refresh_token: secret, expires_at: 1, scopes: ["chatgpt.tokens.use.direct"] } });
  writeFileSync(auth, creds);
  assert.match(run(0), /saved login/);
  assert.equal(readFileSync(auth, "utf8"), creds);
  assert.deepEqual(readdirSync(dir).sort(), ["klaude-auth.json", "klaude-config.yaml"]);
});

test("ChatGPT login selects the GPT family without persisting derived settings", t => {
  const { auth, run, dir } = setup(t);
  const creds = JSON.stringify({ chatgpt: { client_id: "local", access_token: secret, refresh_token: secret, expires_at: 1, scopes: ["chatgpt.tokens.use.direct"] } });
  writeFileSync(auth, creds);
  const result = JSON.parse(run(0, { OPENCODE_API_KEY: secret }, ["config", "show"]));
  const roles = Object.fromEntries(result.roles.map(row => [row.role, row]));
  assert.equal(roles.main.selector, "gpt-6.2-sol@chatgpt");
  assert.equal(roles.finder.selector, "gpt-6-luna@chatgpt");
  assert.equal(roles["code-reviewer"].selector, "gpt-6.2-sol:high@chatgpt");
  assert.equal(roles.compact.selector, roles.main.selector);
  assert.deepEqual(readdirSync(dir), ["klaude-auth.json"]);
  assert.equal(readFileSync(auth, "utf8"), creds);
});

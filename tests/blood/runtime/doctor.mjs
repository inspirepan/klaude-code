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

test("doctor uses separate ACP command and argument, respects symlinks and leaves credentials untouched", t => {
  const { home, dir, config, auth, run } = setup(t);
  symlinkSync(binary, join(home, "klaude"));
  writeFileSync(config, "main_model: [unknown, deepseek-flash@opencode-go]\n");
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
  assert.match(text, /main_model unset/);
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

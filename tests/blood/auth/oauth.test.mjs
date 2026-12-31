import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { createHash, generateKeyPairSync, sign } from "node:crypto";
import { once } from "node:events";
import { mkdtempDisposableSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { createServer } from "node:https";
import { createServer as socket } from "node:net";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { createInterface } from "node:readline";
import { test } from "node:test";

const root = resolve(import.meta.dirname, "../../..");
const encode = value => Buffer.from(JSON.stringify(value)).toString("base64url");

async function listen(server) {
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  return server.address().port;
}

test("ChatGPT OAuth validates a signed identity before committing, refreshes and revokes locally", async t => {
  const dir = mkdtempDisposableSync(join(tmpdir(), "klaude-oidc-"));
  t.after(() => dir.remove());
  const home = dir.path;
  const probe = join(home, "probe");
  execFileSync("scripts/blood-module", ["--driver", "tests/blood/auth/probe.blood", probe], { cwd: root });
  const cert = join(home, "cert.pem");
  const key = join(home, "key.pem");
  writeFileSync(join(home, "cert.cnf"), "[req]\ndistinguished_name=dn\nx509_extensions=ext\n[dn]\n[ext]\nsubjectAltName=IP:127.0.0.1\n");
  execFileSync("openssl", ["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
    "-config", join(home, "cert.cnf"), "-subj", "/CN=localhost", "-keyout", key, "-out", cert], { stdio: "pipe" });
  const { privateKey, publicKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const jwk = { ...publicKey.export({ format: "jwk" }), kid: "test", alg: "RS256", use: "sig" };
  const file = join(home, ".klaude/klaude-auth.json");
  const read = () => JSON.parse(readFileSync(file, "utf8"));
  let request, mode, revocations = 0;
  const server = createServer({ key: readFileSync(key), cert: readFileSync(cert) }, async (req, res) => {
    const reply = (data, status = 200) => res.writeHead(status).end(JSON.stringify(data));
    if (req.url === "/keys") return reply({ keys: [jwk] });
    if (req.url === "/.well-known/openid-configuration") {
      return reply({ issuer: origin, revocation_endpoint: origin + "/revoke" });
    }
    let body = "";
    for await (const chunk of req) body += chunk;
    const form = Object.fromEntries(new URLSearchParams(body));
    assert.equal(form.client_id, "issued");
    if (req.url === "/revoke") {
      assert.equal(form.token_type_hint, "refresh_token");
      assert.equal(form.token, read().chatgpt.refresh_token);
      if (++revocations === 1 || mode === "offline") return reply({}, 503);
      return res.writeHead(200).end();
    }
    assert.equal(req.url, "/token");
    assert.equal(form.resource, "https://api.openai.com/v1");
    if (form.grant_type === "refresh_token") {
      assert.equal(form.refresh_token, "secret-refresh");
      assert.equal(form.scope, undefined);
      if (mode === "transient") return reply({ error: "invalid_grant" }, 503);
      if (mode === "expired") return reply({ error: "invalid_grant" }, 400);
      return reply({ access_token: "secret-new", refresh_token: "secret-rotated" });
    }
    assert.equal(form.grant_type, "authorization_code");
    assert.equal(form.redirect_uri, request.redirect_uri);
    assert.equal(createHash("sha256").update(form.code_verifier).digest("base64url"), request.code_challenge);
    if (mode === "retry" && request.client_id === "dynamic_agent_client") return reply({ error: "invalid_grant" }, 400);
    const claims = { iss: "https://auth.openai.com", aud: "issued", sub: mode === "swap" ? "other" : "user",
      nonce: request.nonce, exp: Math.floor(Date.now() / 1000) + 3600, email: "user@example.com" };
    const message = encode({ alg: "RS256", kid: "test" }) + "." + encode(claims);
    const signature = sign("sha256", Buffer.from(message), privateKey);
    if (mode === "tamper") signature[0] ^= 1;
    reply({ access_token: "secret-access", refresh_token: "secret-refresh",
      id_token: message + "." + signature.toString("base64url"), scope: mode === "no-plan" ? "openid" : request.scope });
  });
  const origin = "https://127.0.0.1:" + await listen(server);
  t.after(() => server.close());
  const temp = socket();
  const callback = await listen(temp);
  temp.close();
  const env = { HOME: home, PATH: "/usr/bin:/bin", KLAUDE_ASSETS: join(root, "assets"),
    TEST_AUTH_PORT: String(server.address().port), TEST_CALLBACK_PORT: String(callback), CURL_CA_BUNDLE: cert };
  const calls = [];
  async function run(action, scenario, status = 0) {
    mode = scenario;
    const child = spawn(probe, action === "check" ? [action] : [action, "chatgpt"], { env, cwd: home, timeout: 15000 });
    const done = once(child, "close");
    child.stdin.end(action === "check" ? JSON.stringify({ selector: "gpt-6.3-astra@chatgpt" }) : action === "login" ? "1\n" : "y\n");
    let log = "";
    child.stdout.on("data", chunk => { log += chunk; });
    for await (const line of createInterface({ input: child.stderr })) {
      log += line;
      const start = line.match(/http:\/\/127\.0\.0\.1:\d+\/auth\/start\/\S+/)?.[0];
      if (!start) continue;
      const result = await fetch(start, { redirect: "manual" });
      const url = new URL(result.headers.get("location"));
      assert.equal(url.origin, "https://auth.openai.com");
      request = Object.fromEntries(url.searchParams);
      calls.push(request);
      const params = new URLSearchParams({ state: request.state, code: "secret-code" });
      if (request.client_id === "dynamic_agent_client") params.set("client_id", "issued");
      const response = await fetch(request.redirect_uri + "?" + params);
      assert.equal(response.status, 200);
    }
    assert.equal((await done)[0], status, log);
    assert.doesNotMatch(log, /secret-|id_token_hint|eyJ/);
    return log;
  }
  await run("login", "retry");
  assert.equal(calls.length, 2);
  assert.equal(calls[0].client_id, "dynamic_agent_client");
  assert.equal(calls[1].client_id, "issued");
  assert.equal(calls[1].agent_name_hint, undefined);
  assert.equal(calls[0].ext_agent_host_id, calls[1].ext_agent_host_id);
  for (const key of ["state", "nonce", "code_challenge"]) assert.notEqual(calls[0][key], calls[1][key]);
  const original = read();
  assert.equal(original.chatgpt.subject, "user");
  assert.equal(statSync(file).mode & 0o777, 0o600);
  await run("login", "tamper", 1);
  assert.equal(request.id_token_hint, original.chatgpt.id_token);
  await run("login", "swap", 1);
  assert.deepEqual(read(), original);
  const expire = () => {
    const store = read();
    store.chatgpt.expires_at = 1;
    writeFileSync(file, JSON.stringify(store));
  };
  expire();
  await run("check", "transient", 1);
  assert.equal(read().chatgpt.refresh_token, "secret-refresh");
  await run("check", "rotate");
  assert.equal(read().chatgpt.refresh_token, "secret-rotated");
  assert.equal(read().chatgpt.id_token, original.chatgpt.id_token);
  assert.doesNotMatch(await run("logout", "retry-revoke"), /not confirmed/);
  assert.equal(revocations, 2);
  assert.equal(read().chatgpt, undefined);
  assert.equal(read().chatgpt_accounts.issued.subject, "user");
  assert.doesNotMatch(JSON.stringify(read()), /secret-|id_token/);
  assert.match(await run("login", "no-plan"), /plan usage is disabled/);
  assert.equal(request.id_token_hint, undefined);
  assert.equal(request.client_id, "issued");
  await run("check", "disabled", 1);
  await run("login", "enable");
  assert.equal(request.prompt, "consent");
  expire();
  assert.match(await run("check", "expired", 1), /invalid_grant/);
  assert.equal(read().chatgpt, undefined);
  await run("login", "reauthorize");
  assert.equal(request.client_id, "issued");
  assert.match(await run("logout", "offline"), /not confirmed/);
  assert.equal(read().chatgpt, undefined);
});

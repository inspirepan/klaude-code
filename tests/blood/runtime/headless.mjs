import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { once } from "node:events";
import { existsSync } from "node:fs";
import { mkdir, mkdtemp, readdir, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { test } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { promisify } from "node:util";

const root = resolve(import.meta.dirname, "../../..");
const binary = resolve(process.env.KLAUDE_BIN || process.argv[2] || join(root, "build/klaude"));
const runFile = promisify(execFile);

async function setup(t, handler) {
  const home = await mkdtemp(join(tmpdir(), "klaude-headless-"));
  const cwd = join(home, "work");
  const conf = join(home, ".klaude");
  await Promise.all([mkdir(cwd), mkdir(conf)]);
  const server = createServer(async (req, res) => {
    let data = "";
    for await (const chunk of req) data += chunk;
    const body = JSON.parse(data);
    const tail = JSON.stringify(body.messages.at(-1));
    if (!body.tools?.length && tail.includes("Return the session title") || tail.includes("[PREDICT MODE]")) {
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.write(`data: ${JSON.stringify({ id: "t", model: "offline", choices: [{ index: 0, delta: { content: "fixture" }, finish_reason: "stop" }] })}\n\n`);
      res.end("data: [DONE]\n\n");
      return;
    }
    await handler(body, res);
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const env = { PATH: "/usr/bin:/bin", HOME: home, KLAUDE_ASSETS: join(root, "assets") };
  const cli = async (...args) => {
    const child = runFile(binary, args, { cwd, env, timeout: 12000 });
    child.child.stdin.end();
    return await child;
  };
  t.after(async () => {
    server.close();
    const peers = join(conf, "run/peers");
    const deadline = Date.now() + 5000;
    while (existsSync(peers) && (await readdir(peers)).some(name => name.endsWith(".json"))) {
      assert.ok(Date.now() < deadline, "worker did not unregister");
      await delay(20);
    }
    await rm(home, { recursive: true, force: true });
  });
  const config = {
    main_model: "fixture",
    cache_warming: "off",
    provider_list: [{
      provider_name: "private-loopback", protocol: "openai", api_key: "fake",
      base_url: "http://127.0.0.1:" + server.address().port + "/v1",
      model_list: [{ model_name: "fixture", model_id: "offline", context_limit: 128000 }],
    }],
  };
  await writeFile(join(conf, "klaude-config.yaml"), JSON.stringify(config));
  return { cli, cwd, conf };
}

function sendStream(res, { text, call }) {
  res.writeHead(200, { "Content-Type": "text/event-stream" });
  const frame = (delta, finish_reason = null) => {
    res.write(`data: ${JSON.stringify({ id: "c", model: "offline", choices: [{ index: 0, delta, finish_reason }] })}\n\n`);
  };
  frame({ role: "assistant" });
  if (text) frame({ content: text });
  if (call) frame({ tool_calls: [{ index: 0, id: "ask-1", type: "function", function: call }] });
  frame({}, call ? "tool_calls" : "stop");
  res.end("data: [DONE]\n\n");
}

test("klaude respond validates --answer and --question combinations", async t => {
  const { cli } = await setup(t, async (_body, res) => {
    sendStream(res, { text: "ok" });
  });
  await assert.rejects(
    cli("respond", "sess-1", "--answer", "q1=1", "--option", "1"),
    e => e.code === 1 && e.stderr.includes("--answer cannot be combined"),
  );
  await assert.rejects(
    cli("respond", "sess-1", "--answer", "missing-equals"),
    e => e.code === 1 && e.stderr.includes("QUESTION=VALUE"),
  );
  await assert.rejects(
    cli("respond", "sess-1", "--deny", "--question", "q2"),
    e => e.code === 1 && e.stderr.includes("--question cannot be combined"),
  );
});

test("headless worker stays online after error when follow-up work is queued for dismiss and unpause", async t => {
  let step = 0;
  let releaseFirst;
  const firstInFlight = new Promise(r => { releaseFirst = r; });
  let firstStarted;
  const startedPromise = new Promise(r => { firstStarted = r; });
  const { cli } = await setup(t, async (_body, res) => {
    step += 1;
    if (step === 1) {
      firstStarted();
      await firstInFlight;
      res.writeHead(400, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: { message: "boom", type: "invalid_request_error" } }));
      return;
    }
    sendStream(res, { text: "recovered-followup" });
  });
  const started = JSON.parse((await cli("run", "--json", "first-turn")).stdout);
  const sid = started.session_id;
  await startedPromise;
  await cli("send", sid, "queued-turn");
  releaseFirst();
  const deadline = Date.now() + 6000;
  let state;
  while (Date.now() < deadline) {
    state = JSON.parse((await cli("brief", sid, "--json")).stdout);
    if (state.state === "needs_you") break;
    await delay(30);
  }
  assert.equal(state.state, "needs_you");
  await delay(120);
  const dismissed = JSON.parse((await cli("dismiss", sid, "--json")).stdout);
  assert.equal(dismissed.state, "needs_you");
  await delay(120);
  await cli("unpause", sid);
  const waited = JSON.parse((await cli("wait", sid, "--timeout", "8", "--json")).stdout);
  assert.equal(waited.sessions[0].output, "recovered-followup");
});

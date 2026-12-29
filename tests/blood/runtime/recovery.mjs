// Drive the installed command and its detached worker against a loopback SSE provider.
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { once } from "node:events";
import { existsSync } from "node:fs";
import { mkdir, mkdtemp, readdir, readFile, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { test } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { promisify } from "node:util";

const root = resolve(import.meta.dirname, "../../..");
const binary = resolve(process.env.KLAUDE_BIN || process.argv[2] || join(root, "build/klaude"));
const run = promisify(execFile);

async function scenario(t, responses) {
  const home = await mkdtemp(join(tmpdir(), "klaude-recovery-"));
  const cwd = join(home, "work");
  const conf = join(home, ".klaude");
  await Promise.all([mkdir(cwd), mkdir(conf)]);
  const seen = [];
  const server = createServer(async (req, res) => {
    let data = "";
    for await (const chunk of req) data += chunk;
    const body = JSON.parse(data);
    // Title and suggestion requests run concurrently with the main conversation.
    const tail = JSON.stringify(body.messages.at(-1));
    const title = !body.tools?.length && tail.includes("Return the session title");
    const suggestion = tail.includes("[SUGGESTION MODE:");
    if (!title && !suggestion) seen.push(body);
    const response = title || suggestion ? { text: "fixture" }
      : responses[seen.length - 1] ?? { http: 400, error: "unexpected request" };
    if (response.http) {
      res.writeHead(response.http, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: { message: response.error, type: "invalid_request_error" } }));
      return;
    }
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    function send(delta, reason = null) {
      const frame = { id: "chatcmpl-test", model: "offline", choices: [{ index: 0, delta, finish_reason: reason }] };
      res.write("data: " + JSON.stringify(frame) + "\n\n");
    }
    send({ role: "assistant" });
    if (response.text) send({ content: response.text });
    if (response.call) send({ tool_calls: [{ index: 0, id: "act", type: "function", function: response.call }] });
    send({}, response.stop ?? "stop");
    if (response.usage) res.write("data: " + JSON.stringify({ id: "chatcmpl-test", choices: [], usage: response.usage }) + "\n\n");
    res.end("data: [DONE]\n\n");
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(async () => {
    server.close();
    // run --wait can return before the detached worker's final metadata write.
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
  const options = {
    cwd, timeout: 18000,
    env: { PATH: "/usr/bin:/bin", HOME: home, KLAUDE_ASSETS: join(root, "src/klaude_code") },
  };
  let reply;
  try {
    const child = run(binary, ["run", "--wait", "--timeout", "12", "--json", "recovery"], options);
    child.child.stdin.end();
    reply = await child;
  } catch (e) {
    if (!e.stdout?.trim()) throw e;
    reply = e;
  }
  const snapshot = JSON.parse(reply.stdout);
  assert.notEqual(reply.code, 124);
  const project = snapshot.work_dir.replace(/^\/+|\/+$/g, "").replaceAll("/", "-");
  const dir = join(conf, "projects", project, "sessions", snapshot.id);
  const events = (await readFile(join(dir, "events.jsonl"), "utf8")).trim().split("\n").map(JSON.parse);
  return { cwd, conf, events, seen, snapshot };
}

test("a valid but length-truncated Write never reaches the filesystem", async t => {
  const call = { name: "Write", arguments: JSON.stringify({ file_path: "must-not-exist", content: "wrong" }) };
  const { cwd, events, seen, snapshot } = await scenario(t, [{ call, stop: "length" }, { text: "recovered" }]);
  await assert.rejects(readFile(join(cwd, "must-not-exist")), { code: "ENOENT" });
  assert.equal(snapshot.output, "recovered");
  assert.equal(seen.length, 2);
  const result = events.find(e => e.type === "ToolResultMessage").data;
  assert.equal(result.status, "error");
  assert.equal(result.call_id, "act");
  assert.match(result.output_text, /truncated/);
  assert.match(JSON.stringify(seen[1].messages), /Re-emit/);
});

test("only two automatic continuations are allowed for repeated output limits", async t => {
  const { seen, snapshot } = await scenario(t, Array(3).fill({ text: "partial", stop: "length" }));
  assert.equal(seen.length, 3);
  assert.equal(snapshot.state, "needs_you");
  assert.match(snapshot.status.attention[0].message, /two continuations/);
});

test("a rejected request is surfaced without reissuing it", async t => {
  const { seen, events, snapshot } = await scenario(t, [{ http: 400, error: "bad argument" }]);
  assert.equal(seen.length, 1);
  assert.equal(snapshot.state, "needs_you");
  assert.match(snapshot.status.attention[0].message, /bad argument/);
  assert.equal(events.at(-1).type, "StreamErrorItem");
});

test("empty content retries with the original history and a reminder", async t => {
  const { seen, snapshot } = await scenario(t, [{ text: "" }, { text: "完成" }]);
  assert.equal(seen.length, 2);
  assert.match(JSON.stringify(seen[1].messages), /previous model response was empty/);
  assert.equal(snapshot.output, "完成");
});

test("turn metadata records file deltas, per-step cache history and a redacted cache break", async t => {
  const call = { name: "Write", arguments: JSON.stringify({ file_path: "created.txt", content: "private-fixture\n" }) };
  const usage = (input, cached) => ({
    prompt_tokens: input, completion_tokens: 10, total_tokens: input + 10,
    prompt_tokens_details: { cached_tokens: cached },
  });
  const { cwd, conf, events, snapshot } = await scenario(t, [
    { call, stop: "tool_calls", usage: usage(10000, 9000) },
    { text: "done", usage: usage(11000, 5000) },
  ]);
  assert.equal(snapshot.state, "idle");
  assert.equal(await readFile(join(cwd, "created.txt"), "utf8"), "private-fixture\n");
  const only = type => {
    const rows = events.filter(e => e.type === type);
    assert.equal(rows.length, 1, type);
    return rows[0].data;
  };
  const [file] = only("TaskFileChangeSummaryEntry").files;
  assert.equal(file.created, true);
  assert.equal(file.added, 1);
  assert.match(file.path, /created\.txt$/);
  assert.equal(only("CacheHitRateEntry").prev_step_input_tokens, 10000);
  const meta = only("TaskMetadataItem").main_agent;
  assert.equal(meta.step_count, 2);
  assert.equal(meta.usage.input_tokens, 21000);
  assert.equal(meta.usage.cached_tokens, 14000);
  assert.equal(meta.usage.cache_hit_rate, 0.5);
  assert.equal(meta.usage.context_size, 11010);
  const dir = join(conf, "logs", "cache-break-reports");
  const files = await readdir(dir);
  assert.equal(files.length, 1);
  const report = await readFile(join(dir, files[0]), "utf8");
  assert.match(report, /Cached tokens: 9,000 -> 5,000/);
  assert.doesNotMatch(report, /private-fixture|created\.txt|fake/);
});

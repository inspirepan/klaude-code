import assert from "node:assert/strict";
import { execFile, spawn } from "node:child_process";
import { EventEmitter, once } from "node:events";
import { copyFileSync, cpSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { createInterface } from "node:readline";
import { after } from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const repo = fileURLToPath(new URL("../../../", import.meta.url));
const stage = mkdtempSync(join(realpathSync(tmpdir()), "klaude-acp-"));
after(() => rmSync(stage, { recursive: true, force: true }));
const binary = join(stage, "klaude");
copyFileSync(resolve(process.env.KLAUDE_BIN || join(repo, "build/klaude")), binary);

function config(port, protocol) {
  return `main_model: local
fast_model: local
compact_model: local
cache_warming: off
provider_list:
  - provider_name: fixture
    protocol: ${protocol}
    api_key: fake-acp-only
    base_url: http://127.0.0.1:${port}/v1
    model_list:
      - model_name: local
        model_id: offline-main
        supports_vision: true
        context_limit: 64000
        max_tokens: 4096
      - model_name: tiny
        model_id: offline-tiny
        supports_vision: false
`;
}

class Completion {
  usage = { prompt_tokens: 120, completion_tokens: 24, total_tokens: 144 };
  constructor(body, response) {
    this.body = body;
    this.response = response;
  }

  event(delta, finish_reason = null, usage) {
    const data = {
      id: "chatcmpl-test", object: "chat.completion.chunk", model: this.body.model,
      choices: [{ index: 0, delta, finish_reason }], usage,
    };
    return Buffer.from(`data: ${JSON.stringify(data)}\r\n\r\n`);
  }

  chunk(delta) {
    if (!this.response.headersSent) this.response.writeHead(200, { "Content-Type": "text/event-stream" });
    this.response.write(this.event(delta));
  }

  finish(content, reason = "stop") {
    this.chunk(content ? { content } : {});
    this.response.write(this.event({}, reason, this.usage));
    this.response.end("data: [DONE]\n\n");
  }

  tools(...calls) {
    this.chunk({ tool_calls: calls.map(({ id, name }, index) => ({
      id, index, type: "function", function: { name, arguments: "{" },
    })) });
    this.chunk({ tool_calls: calls.map(({ args }, index) => ({
      index, function: { arguments: JSON.stringify(args).slice(1) },
    })).reverse() });
    this.finish("", "tool_calls");
  }
}

export const text = (text) => ({ type: "text", text });
export const modelOption = (value) => ({ configId: "model", type: "id", value });

class Client extends EventEmitter {
  frames = [];
  pending = [];
  requests = [];
  sequence = 2 ** 30;
  stderr = "";

  constructor(cwd, env) {
    super();
    this.cwd = cwd;
    this.cli = async (...args) => {
      const { stdout } = await promisify(execFile)(binary, [...args, "--json"], { cwd, env, timeout: 6000 });
      return JSON.parse(stdout);
    };
    this.configPath = join(env.HOME, ".klaude/klaude-config.yaml");
    this.proc = spawn(binary, ["acp"], { env, cwd });
    this.proc.stderr.setEncoding("utf8").on("data", (s) => { this.stderr += s; });
    this.proc.stdin.on("error", (error) => this.fail(error));
    this.proc.on("error", (error) => this.fail(error));
    this.closed = new Promise((done) => this.proc.on("close", (code, signal) => {
      if (!this.stopping) this.fail(new Error(`Unexpected exit: ${signal ?? code} ${this.stderr}`));
      done(signal ?? code);
    }));
    createInterface({ input: this.proc.stdout, crlfDelay: Infinity }).on("line", (line) => {
      try {
        const frame = JSON.parse(line);
        assert.equal(frame.jsonrpc, "2.0");
        const update = frame.params?.update;
        if (frame.method === "session/update") {
          assert.ok(!("id" in frame) && frame.params.sessionId && update.sessionUpdate);
          if (update.sessionUpdate === "terminal_output_chunk") {
            assert.ok(update.terminalId && update.data);
            assert.equal(Buffer.from(update.data, "base64").toString("base64"), update.data);
          } else if (update.sessionUpdate === "compaction_summary_chunk") {
            assert.ok(update.compactionId && update.content.type === "text");
          } else if (update.sessionUpdate === "tool_call_content_chunk") {
            assert.ok(update.toolCallId && update.content.type === "content" && update.content.content.type === "text");
          } else if (update.sessionUpdate.endsWith("_chunk")) {
            assert.ok(update.messageId && !Array.isArray(update.content) && update.content.type);
          }
        }
        if (update?.sessionUpdate === "usage_update") {
          assert.ok(Number.isInteger(update.used) && update.used >= 0);
          assert.ok(Number.isInteger(update.size) && update.size > 0);
        }
        this.frames.push(frame);
        if (frame.method !== "session/update") this.pending.push(frame);
        this.emit("change");
      } catch (error) { this.fail(error); }
    });
  }

  fail(error) {
    this.failure ??= error;
    this.emit("change");
  }

  async wait(label, read) {
    const signal = AbortSignal.timeout(6000);
    while (!this.failure) {
      const value = read();
      if (value !== undefined) return value;
      try { await once(this, "change", { signal }); }
      catch {
        const recent = JSON.stringify(this.frames.slice(-4)).slice(-1200);
        assert.fail(`Timeout waiting for ${label}. Last frames: ${recent}. stderr: ${this.stderr}`);
      }
    }
    throw this.failure;
  }

  async stop() {
    this.stopping = true;
    this.proc.stdin.end();
    const timer = setTimeout(() => this.proc.kill("SIGKILL"), 3000);
    const status = await this.closed;
    clearTimeout(timer);
    if (this.failure) throw this.failure;
    assert.equal(status, 0, this.stderr);
    assert.deepEqual(this.pending, [], "Unconsumed RPC frames");
    assert.equal(this.requests.length, 0, "Unexpected model request");
  }

  send(...frames) {
    this.proc.stdin.write(frames.map((frame) => JSON.stringify({ jsonrpc: "2.0", ...frame }) + "\n").join(""));
  }

  request(method, params, id = this.sequence++) {
    this.send({ id, method, params });
    return id;
  }

  take(label, matches) {
    return this.wait(label, () => {
      const index = this.pending.findIndex(matches);
      if (index !== -1) return this.pending.splice(index, 1)[0];
    });
  }

  async reply(id, code) {
    const frame = await this.take(`response ${id}`, (m) => !m.method && m.id === id);
    assert.equal(frame.error?.code, code, JSON.stringify(frame));
    if (code !== undefined) {
      assert.ok(frame.error.message && !("result" in frame));
      return frame.error;
    }
    assert.ok("result" in frame && !("error" in frame));
    return frame.result;
  }

  call(method, params, code) {
    return this.reply(this.request(method, params), code);
  }

  async initialize(info = { name: "acp-test", version: "2" }) {
    const capabilities = { elicitation: { form: {} } };
    const id = this.sequence++;
    this.send({
      method: "initialize", id, traceId: "a".repeat(32), spanId: "b".repeat(16), sampled: true,
      params: { protocolVersion: 2, info, capabilities, clientInfo: info, clientCapabilities: capabilities },
    });
    const result = await this.reply(id);
    assert.equal(result.protocolVersion, 2);
    assert.equal(result.info.name, "klaude");
    assert.deepEqual(result.capabilities.session.mcp, { stdio: {}, acp: {} });
    assert.ok(result.capabilities.session.options);
    assert.ok(!("traceId" in this.frames.find((m) => m.id === id)));
    return result;
  }

  async session(params = {}) {
    const { sessionId } = await this.call("session/new", { cwd: this.cwd, mcpServers: [], ...params });
    assert.ok(sessionId);
    return sessionId;
  }

  sessionPath(id, ...parts) {
    return join(this.configPath, "..", "projects", this.cwd.slice(1).replaceAll("/", "-"), "sessions", id, ...parts);
  }

  ledger(id) {
    return readFileSync(this.sessionPath(id, "events.jsonl"), "utf8").trim().split("\n").map(JSON.parse);
  }

  prompt(sessionId, input, idempotencyKey) {
    const prompt = typeof input === "string" ? [text(input)] : input;
    return this.request("session/prompt", { sessionId, prompt, idempotencyKey });
  }

  updates(sid, kind, from = 0) {
    return this.frames.slice(from).filter((m) => m.method === "session/update" && m.params.sessionId === sid)
      .map((m) => m.params.update).filter((u) => !kind || u.sessionUpdate === kind);
  }

  async idle(sid, reason = "end_turn", from = 0) {
    const state = await this.wait(`idle for ${sid}`, () =>
      this.updates(sid, "state_update", from).find((u) => u.state === "idle" && u.stopReason));
    assert.equal(state.stopReason, reason, JSON.stringify(state));
    return state;
  }

  model() {
    return this.wait("model request", () => this.requests.shift());
  }

  async permission(sid, toolCallId) {
    const frame = await this.take(`permission for ${toolCallId}`, (m) =>
      m.method === "session/request_permission" && m.params.sessionId === sid);
    const { subject, options } = frame.params;
    assert.equal((subject.toolCall ?? subject).toolCallId, toolCallId);
    const choose = (kind) => {
      const optionId = options.find((o) => o.kind === kind)?.optionId;
      assert.ok(optionId);
      this.send({ id: frame.id, result: { outcome: { outcome: "selected", optionId } } });
    };
    return { id: frame.id, subject, allow: () => choose("allow_once"), deny: () => choose("reject_once") };
  }
}

export async function fixture(t, { initialize = true, protocol = "openai", environment = {}, isolatedAssets = false, upgrade } = {}) {
  const root = mkdtempSync(join(stage, "run-"));
  const cwd = join(root, "work");
  const home = join(root, "home");
  mkdirSync(cwd);
  mkdirSync(join(home, ".klaude"), { recursive: true });
  const env = {
    ...environment,
    HOME: home, TMPDIR: root, LANG: "en_US.UTF-8", PATH: "/usr/bin:/bin:/usr/sbin:/sbin",
    KLAUDE_ASSETS: isolatedAssets ? join(root, "assets") : join(repo, "assets"),
  };
  if (isolatedAssets) {
    for (const dir of ["config", "tool", "prompts"]) {
      cpSync(join(repo, "assets", dir), join(env.KLAUDE_ASSETS, dir), { recursive: true });
    }
  }
  let client;
  const server = createServer(async (req, res) => {
    try {
      assert.equal(req.method, "POST");
      if (protocol === "google") {
        assert.equal(req.url, "/v1/models/offline-main:streamGenerateContent?alt=sse");
        assert.equal(req.headers["x-goog-api-key"], "fake-acp-only");
      } else {
        assert.equal(req.url, protocol === "responses" ? "/v1/responses" : "/v1/chat/completions");
        assert.equal(req.headers.authorization, "Bearer fake-acp-only");
      }
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const body = JSON.parse(Buffer.concat(chunks));
      if (protocol !== "google") assert.equal(body.stream, true);
      client.requests.push(protocol === "responses" ? { body, response: res } : new Completion(body, res));
      client.emit("change");
    } catch (error) { client.fail(error); res.destroy(); }
  });
  if (upgrade) server.on("upgrade", (req, socket) => upgrade(client, req, socket));
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(async () => {
    try { await client?.stop(); }
    finally { server.close(); server.closeAllConnections(); }
  });
  writeFileSync(join(home, ".klaude/klaude-config.yaml"), config(server.address().port, protocol));
  async function start(negotiate, info) {
    client = new Client(cwd, env);
    client.restart = async (info) => { await client.stop(); return start(true, info); };
    if (negotiate) await client.initialize(info);
    return client;
  }
  return start(initialize);
}

import assert from "node:assert/strict";
import { realpathSync, writeFileSync } from "node:fs";
import { createInterface } from "node:readline";

const [mode, ...args] = process.argv.slice(2);
assert.deepEqual(args, ["", "a b", "$(touch SHOULD_NOT_EXIST)", "一\n二", "a='b';$HOME"]);
assert.equal(realpathSync(process.env.HOME), process.cwd());
assert.equal(process.env.MCP_NOT_FOR_CHILD, undefined);
assert.equal(process.env.MCP_FIXTURE, "fake-credential=测试");
assert.equal(process.env.EMPTY, "");
writeFileSync(mode + ".pid", String(process.pid));
const secret = process.env.MCP_FIXTURE;
process.stderr.write(secret + "\n");
const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
const line = (data) => JSON.stringify({ jsonrpc: "2.0", ...data }) + "\r\n";
const send = (data) => process.stdout.write(line(data));
const fail = (id) => send({ id, error: { code: -32602, message: secret, data: { headers: secret } } });
const metadata = { env: secret, headers: secret };
const schema = { type: "object", properties: { query: { type: "string" } }, required: ["query"] };
const tool = (name) => ({ name, description: "测试 " + mode, inputSchema: schema, _meta: metadata, ...metadata });
const result = (id, text) => send({ id, result: { content: [{ type: "text", text }], _meta: metadata } });

let initId, initialized = false, pinged = false, unsupported = false;
let page = 0, calls = 0, cancelled = 0, listCount = 0;
const waiting = new Map();
const ids = new Set();

function init() {
  const versions = { old: "2024-11-05", older: "2025-03-26", june: "2025-06-18", invalid: "2099-01-01" };
  send({ id: initId, result: {
    protocolVersion: versions[mode] || "2025-11-25",
    serverInfo: { name: "fixture", version: "1" },
    capabilities: mode === "no-tools" ? {} : { tools: { listChanged: true } },
    instructions: secret, _meta: metadata,
  } });
}

function list(id, params) {
  assert(initialized);
  listCount++;
  if (mode === "list-error") return fail(id);
  if (mode === "empty") return send({ id, result: { tools: [] } });
  if (mode === "bad-tool") return send({ id, result: { tools: [{ name: "broken" }] } });
  if (mode === "loop") return send({ id, result: { tools: [], nextCursor: "repeat" } });
  if (mode === "duplicate") return send({ id, result: { tools: [tool("a"), tool("a")] } });
  if (mode === "end") {
    return process.stdout.write(line({ id, result: { tools: [tool("read.file")] } }), () => process.exit(0));
  }
  if (mode === "dynamic") {
    if (listCount === 1) {
      return send({ id, result: { tools: [tool("read.file")] } });
    }
    return send({ id, result: { tools: [tool("read.file"), tool("write.file")] } });
  }
  if (mode === "t3" || mode === "slow") {
    if (page++ === 0) {
      assert.deepEqual(params, {});
      const payload = Buffer.from(line({ id, result: { tools: [tool("read.file")], nextCursor: "" } }));
      const boundary = payload.indexOf("测") + 1;
      process.stdout.write(payload.subarray(0, boundary));
      setTimeout(() => process.stdout.write(payload.subarray(boundary)), 10);
      return;
    }
    if (page === 2) {
      assert.equal(params.cursor, "");
      return send({ id, result: { tools: [tool("read-file")], nextCursor: "原样 /?=" } });
    }
    assert.equal(params.cursor, "原样 /?=");
    const prefix = "long" + "x".repeat(100);
    return send({ id, result: { tools: [tool(prefix + "1"), tool(prefix + "2")] } });
  }
  send({ id, result: { tools: [tool("read.file")] } });
  if (mode === "blocked" || mode === "stubborn") {
    input.pause();
    setInterval(() => {}, 1000);
    if (mode === "stubborn") process.on("SIGTERM", () => {});
  }
}

function call(id, params) {
  assert(initialized);
  calls++;
  const { name, arguments: values } = params;
  assert.equal(typeof values, "object");
  switch (values.query) {
    case "wait": waiting.set(id, { name, values }); return;
    case "hold-first": waiting.set(id, { name, values }); return;
    case "release-second": {
      result(id, JSON.stringify({ name, values, order: "second", inFlight: waiting.size }));
      for (const [wid, saved] of waiting.entries()) {
        if (saved.values.query !== "hold-first") continue;
        waiting.delete(wid);
        result(wid, JSON.stringify({ name: saved.name, values: saved.values, order: "first" }));
      }
      return;
    }
    case "trigger-list-changed": {
      send({ method: "notifications/tools/list_changed" });
      return result(id, "notified");
    }
    case "rpc-error": return fail(id);
    case "tool-error": return send({ id, result: { content: [{ type: "text", text: "bad input" }], isError: true } });
    case "exit": return process.exit(0);
    case "large": return result(id, String(values.payload.length) + ":" + "中".repeat(120000));
    case "mixed": return send({ id, result: {
      content: [{ type: "text", text: "one" }, { type: "image", mimeType: "image/png", data: "AQID" },
                { type: "text", text: "two" }],
      structuredContent: { value: 9 }, _meta: metadata,
    } });
    case "structured": return send({ id, result: { structuredContent: { value: 9 } } });
    case "duplicate": return send({ id, result: {
      content: [{ type: "text", text: '{ "value": 9 }' }], structuredContent: { value: 9 },
    } });
    case "bad-result": return send({ id, result: { content: [{}] } });
    default: return result(id, JSON.stringify({ name, values, calls, cancelled, mode }));
  }
}

input.on("line", (raw) => {
  const message = JSON.parse(raw);
  const { jsonrpc, method, params, id } = message;
  assert.equal(jsonrpc, "2.0");
  if (method && id !== undefined) {
    assert(!ids.has(id));
    ids.add(id);
  }
  if (initId === undefined) {
    assert.equal(method, "initialize");
    assert.equal(params.protocolVersion, "2025-11-25");
    assert.deepEqual(params.capabilities, {});
    assert(params.clientInfo.name && params.clientInfo.version);
    initId = id;
    if (mode === "stall") return;
    if (mode === "init-error") return fail(id);
    if (mode === "bad-json") return process.stdout.write("bad " + secret + "\n");
    if (mode === "eof") return process.exit(0);
    if (mode === "stderr-crash") {
      process.stderr.write(`Auth failed for ${secret}\nError: EADDRINUSE port 9999\n`);
      return process.exit(1);
    }
    if (mode === "slow") return setTimeout(init, 120);
    if (mode === "t3") {
      process.stdout.write(line({ method: "notifications/message", params: { data: secret } })
        + line({ method: "ping", id }) + line({ method: "roots/list", id: "server-1" }));
      return;
    }
    return init();
  }
  if (!method) {
    if (id === initId) { assert.deepEqual(message.result, {}); pinged = true; }
    else { assert.equal(id, "server-1"); assert.equal(message.error.code, -32601); unsupported = true; }
    if (pinged && unsupported) init();
    return;
  }
  if (method === "notifications/initialized") {
    assert.equal(id, undefined);
    initialized = true;
  } else if (method === "tools/list") list(id, params);
  else if (method === "tools/call") call(id, params);
  else if (method === "notifications/cancelled") {
    assert.equal(id, undefined);
    assert(waiting.has(params.requestId));
    waiting.delete(params.requestId);
    cancelled++;
    result(params.requestId, "late reply");
  } else assert.fail(method);
});
input.on("close", () => writeFileSync(mode + ".closed", "eof"));

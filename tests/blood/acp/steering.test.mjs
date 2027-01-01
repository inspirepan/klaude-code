import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import { test } from "node:test";
import { fixture } from "./harness.mjs";

function upgrade(c, request, socket) {
  const accept = createHash("sha1").update(request.headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest("base64");
  socket.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`);
  let data = Buffer.alloc(0);
  socket.on("error", () => {});
  socket.on("data", chunk => {
    data = Buffer.concat([data, chunk]);
    while (data.length >= 14) {
      const tag = data[1] & 127;
      const size = tag < 126 ? tag : tag === 126 ? data.readUInt16BE(2) : Number(data.readBigUInt64BE(2));
      const start = tag < 126 ? 6 : tag === 126 ? 8 : 14;
      if (data.length < start + size) return;
      const message = data.subarray(start, start + size);
      for (let i = 0; i < size; i++) message[i] ^= data[start - 4 + i % 4];
      c.requests.push({ body: JSON.parse(message), socket });
      data = data.subarray(start + size);
      c.emit("change");
    }
  });
}

function send(socket, ...events) {
  socket.write(Buffer.concat(events.map(event => {
    const body = Buffer.from(JSON.stringify(event));
    const head = body.length < 126 ? [129, body.length] : [129, 126, body.length >> 8, body.length & 255];
    return Buffer.concat([Buffer.from(head), body]);
  })));
}

const created = id => ({ type: "response.created", response: { id, status: "in_progress" } });
const text = value => ({ type: "message", role: "assistant", content: [{ type: "output_text", text: value }] });
const completed = (id, item, steered = false) => {
  const status = steered ? "incomplete" : "completed";
  return { type: "response." + status, response: {
    id, status, output: item ? [item] : [], usage: { input_tokens: 30, output_tokens: 5, total_tokens: 35 },
    ...(steered ? { incomplete_details: { reason: "steered" } } : {}),
  } };
};
const steer = { id: "st1", previous_response_id: "r1" };
const accepted = { type: "response.steer.accepted", steer };
const failed = { type: "response.steer.failed", steer, error: { code: "steering_not_supported", message: "unsupported" } };
const level = value => ({ type: "configuration_update", reasoning: { effort: value } });
const changes = body => body.input.filter(i => i.type === "configuration_update");
const occurrences = (body, str) => body.input.filter(i => i.content?.some(p => p.text === str)).length;

async function client(t, open = upgrade) {
  const c = await fixture(t, { protocol: "responses", upgrade: open,
    environment: { KLAUDE_OPENAI_GPT6: "1", KLAUDE_OPENAI_WEBSOCKET: "1" } });
  writeFileSync(c.configPath, readFileSync(c.configPath, "utf8").replace("model_id: offline-main", `model_id: gpt-6.3-astra
        supported_efforts: [low, medium, high]
        thinking: {reasoning_effort: low}`));
  return c;
}

async function setup(t) {
  const c = await client(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "first"));
  const { socket, body } = await c.model();
  assert.equal(body.type, "response.create");
  assert.equal(body.reasoning.effort, "low");
  send(socket, created("r1"));
  const set = value => c.call("session/set_config_option", { sessionId: sid, configId: "effort", type: "id", value });
  return { c, sid, socket, set };
}

function finish(stream, id, output = "done") {
  stream.response.writeHead(200, { "Content-Type": "text/event-stream" });
  stream.response.end(`data: ${JSON.stringify(completed(id, text(output)))}\n\n`);
}

for (const [mode, native, levels, effort] of [
  ["native", "1", "low, medium, high", "high"],
  ["gateway", "0", "low, medium, high", "high"],
  ["no low effort", "1", "medium, high", "high"],
  ["persistent", "1", "low, medium, high, persistent", "persistent"],
]) {
  test(`GPT-6 prompt suggestions preserve the main effort and request prefix (${mode})`, async t => {
    const c = await fixture(t, { initialize: false, protocol: "responses",
      environment: { KLAUDE_OPENAI_GPT6: native, KLAUDE_OPENAI_WEBSOCKET: "0" } });
    writeFileSync(c.configPath, readFileSync(c.configPath, "utf8").replace("model_id: offline-main", `model_id: gpt-6.3-astra
        supported_efforts: [${levels}]
        thinking: {reasoning_effort: ${effort}, reasoning_summary: concise}`));
    await c.call("initialize", {
      protocolVersion: 2, info: { name: "t3-code", version: "0.0.0" }, capabilities: { session: { promptSuggestions: {} } },
    });
    const sid = await c.session();
    async function turn(id) {
      const from = c.frames.length;
      await c.reply(c.prompt(sid, id));
      const main = await c.model();
      assert.equal(main.body.reasoning.effort, effort === "persistent" ? "disabled" : effort);
      assert.deepEqual(changes(main.body), []);
      finish(main, id);
      await c.idle(sid, "end_turn", from);
      return main.body;
    }
    await turn("first");
    const main = await turn("second");
    const hint = await c.model();
    for (const key of ["model", "prompt_cache_key", "instructions", "tools", "reasoning", "max_output_tokens"]) {
      assert.deepEqual(hint.body[key], main[key]);
    }
    assert.deepEqual(hint.body.input.slice(0, main.input.length), main.input);
    assert.deepEqual(changes(hint.body), []);
    assert.equal(hint.body.input.at(-2).role, "assistant");
    assert.match(hint.body.input.at(-1).content[0].text, /SUGGESTION MODE/);
    finish(hint, "hint", "Run tests");
    await c.wait("suggestion", () => c.updates(sid, "prompt_suggestions_update").at(-1)?.suggestions[0]);
    const next = await turn("third");
    assert.doesNotMatch(JSON.stringify(next.input), /SUGGESTION MODE/);
    finish(await c.model(), "end", "[DONE]");
  });
}

test("a rejected upgrade falls back to HTTP and applies queued effort without retrying the socket", async t => {
  let upgrades = 0;
  const c = await client(t, (_, req, socket) => {
    upgrades++;
    socket.end("HTTP/1.1 426 Upgrade Required\r\nContent-Length: 0\r\nConnection: close\r\n\r\n");
  });
  const sid = await c.session();
  await c.reply(c.prompt(sid, "first"));
  const first = await c.model();
  const submitted = c.prompt(sid, "adjust");
  await c.call("session/set_config_option", { sessionId: sid, configId: "effort", type: "id", value: "high" });
  finish(first, "http1");
  await c.reply(submitted);
  const next = await c.model();
  assert.equal(upgrades, 1);
  assert.equal(next.body.reasoning.effort, "low");
  assert.deepEqual(changes(next.body), [level("high")]);
  assert.equal(occurrences(next.body, "adjust"), 1);
  finish(next, "http2");
  await c.idle(sid);
});

test("cancel during steering isolates concurrent sessions and opens a fresh connection", async t => {
  const { c, sid, socket } = await setup(t);
  const other = await c.session();
  await c.reply(c.prompt(other, "parallel"));
  const parallel = await c.model();
  assert.equal(parallel.socket !== socket, true);
  send(parallel.socket, created("other"));
  const id = await inject(c, sid);
  send(socket, accepted);
  c.send({ method: "session/cancel", params: { sessionId: sid } });
  await c.reply(id, -32800);
  await c.idle(sid, "cancelled");
  const from = c.frames.length;
  await c.reply(c.prompt(sid, "fresh"));
  let fresh = await c.model();
  if (fresh.body.type === "response.interrupt") fresh = await c.model();
  assert.equal(fresh.socket !== socket && fresh.socket !== parallel.socket, true);
  assert.equal(fresh.body.previous_response_id, undefined);
  assert.equal(occurrences(fresh.body, "adjust"), 0);
  assert.equal(occurrences(fresh.body, "parallel"), 0);
  send(parallel.socket, completed("other", text("parallel reply")));
  send(fresh.socket, created("fresh"), completed("fresh", text("new reply")));
  await c.idle(other);
  await c.idle(sid, "end_turn", from);
});

async function inject(c, sid) {
  const id = c.prompt(sid, "adjust", "uniq");
  const { body } = await c.model();
  assert.equal(body.type, "response.steer");
  assert.equal(body.previous_response_id, "r1");
  assert.equal(occurrences(body, "adjust"), 1);
  return id;
}

test("accepted steer gets an automatic continuation, including coalesced frames and late acceptance", async t => {
  const { c, sid, socket } = await setup(t);
  const id = await inject(c, sid);
  send(socket, completed("r1", text("prior"), true), accepted, created("r2"), completed("r2", text("continued")));
  await c.reply(id);
  await c.idle(sid);
  const rows = c.ledger(sid);
  assert.deepEqual(rows.filter(e => e.type === "AssistantMessage").map(e => e.data.response_id), ["r1", "r2"]);
  assert.equal(rows.filter(e => e.type === "UserMessage").length, 2);
  assert.equal(c.requests.length, 0);
});

test("rejected steer falls back once and effort switches in the same turn, then replays across resume", async t => {
  const { c, sid, socket, set } = await setup(t);
  const id = await inject(c, sid);
  await set("medium");
  await set("high");
  send(socket, failed, completed("r1", text("prior")));
  await c.reply(id);
  const next = await c.model();
  assert.equal(next.body.previous_response_id, "r1");
  assert.equal(next.body.reasoning.effort, "low");
  assert.deepEqual(changes(next.body), [level("high")]);
  assert.equal(occurrences(next.body, "adjust"), 1);
  send(next.socket, created("r2"), completed("r2", text("done")));
  await c.idle(sid);
  const resumed = await c.restart();
  await resumed.call("session/resume", { sessionId: sid, cwd: c.cwd });
  await resumed.call("session/set_config_option", { sessionId: sid, configId: "effort", type: "id", value: "low" });
  await resumed.reply(resumed.prompt(sid, "again"));
  const replay = await resumed.model();
  assert.equal(replay.body.reasoning.effort, "low");
  assert.deepEqual(changes(replay.body), [level("high"), level("low")]);
  assert.equal(occurrences(replay.body, "adjust"), 1);
  send(replay.socket, created("r3"), completed("r3", text("done")));
  await resumed.idle(sid);
});

test("pending steer sends tool output on the same connection without duplicating the user", async t => {
  const { c, sid, socket, set } = await setup(t);
  const id = await inject(c, sid);
  await set("high");
  const tool = { type: "function_call", id: "fc1", call_id: "call1", name: "Read", arguments: '{"file_path":"absent"}', status: "completed" };
  const thought = { type: "reasoning", encrypted_content: "opaque", summary: [] };
  const end = completed("r1", tool);
  end.response.output.unshift(thought);
  send(socket, accepted, { type: "response.output_item.done", item: thought, output_index: 0 }, end,
    { type: "response.steer.pending", steer, required_input: [{ type: "function_call_output", call_id: "call1" }] });
  await c.reply(id);
  (await c.permission(sid, "call1")).allow();
  const next = await c.model();
  assert.equal(next.socket === socket, true);
  assert.equal(next.body.previous_response_id, "r1");
  assert.equal(occurrences(next.body, "adjust"), 0);
  assert.deepEqual(changes(next.body), [level("high")]);
  assert.equal(next.body.reasoning.effort, "low");
  assert.equal(next.body.input.filter(i => i.type === "function_call_output" && i.call_id === "call1").length, 1);
  socket.end();
  const replay = await c.model();
  assert.equal(replay.body.previous_response_id, undefined);
  assert.equal(occurrences(replay.body, "adjust"), 1);
  assert.deepEqual(changes(replay.body), [level("high")]);
  assert.deepEqual(replay.body.input.filter(i => i.type === "reasoning"), [thought]);
  assert.equal(replay.body.input.filter(i => i.type === "function_call_output" && i.call_id === "call1").length, 1);
  send(replay.socket, created("r2"), completed("r2", text("done")));
  await c.idle(sid);
  assert.equal(c.ledger(sid).filter(e => e.type === "ToolResultMessage").length, 1);
  assert.equal(c.frames.filter(e => e.method === "session/request_permission").length, 1);
});

test("a late failure retains encrypted reasoning and never dispatches an incomplete tool", async t => {
  const { c, sid, socket } = await setup(t);
  const id = await inject(c, sid);
  const thought = { type: "reasoning", summary: [{ type: "summary_text", text: "working" }], encrypted_content: "opaque" };
  const end = completed("r1", thought, true);
  end.response.output.push({ type: "function_call", call_id: "skip", name: "Read", arguments: "{}", status: "incomplete" });
  send(socket, accepted, end, failed);
  await c.reply(id);
  const replay = await c.model();
  assert.equal(replay.body.previous_response_id, undefined);
  assert.equal(occurrences(replay.body, "adjust"), 1);
  assert.deepEqual(replay.body.input.filter(i => i.type === "reasoning"), [thought]);
  assert.equal(replay.body.input.some(i => i.call_id === "skip"), false);
  send(replay.socket, created("r2"), completed("r2", text("done")));
  await c.idle(sid);
});

test("consecutive steers keep one submission per response and chain the next normal request", async t => {
  const { c, sid, socket } = await setup(t);
  const first = await inject(c, sid);
  const second = c.prompt(sid, "one more", "uniq2");
  send(socket, accepted, completed("r1", text("prior")), created("r2"));
  await c.reply(first);
  const next = await c.model();
  assert.equal(next.body.type, "response.steer");
  assert.equal(next.body.previous_response_id, "r2");
  assert.equal(occurrences(next.body, "one more"), 1);
  send(socket, { type: "response.steer.accepted", steer: { id: "st2", previous_response_id: "r2" } },
    completed("r2", text("second"), true), created("r3"), completed("r3", text("third")));
  await c.reply(second);
  await c.idle(sid);
  const from = c.frames.length;
  await c.reply(c.prompt(sid, "next turn"));
  const final = await c.model();
  assert.equal(final.body.previous_response_id, "r3");
  assert.equal(occurrences(final.body, "adjust"), 0);
  assert.equal(occurrences(final.body, "one more"), 0);
  send(socket, created("r4"), completed("r4", text("done")));
  await c.idle(sid, "end_turn", from);
});

for (const when of ["before", "after"]) {
  test(`disconnect ${when} terminal event recovers accepted input once`, async t => {
    const { c, sid, socket } = await setup(t);
    const id = await inject(c, sid);
    send(socket, accepted, ...(when === "after" ? [completed("r1", text("prior"), true)] : []));
    socket.end();
    await c.reply(id);
    const next = await c.model();
    assert.equal(next.body.previous_response_id, undefined);
    assert.equal(occurrences(next.body, "adjust"), 1);
    send(next.socket, created("r2"), completed("r2", text("done")));
    await c.idle(sid);
    assert.equal(c.ledger(sid).filter(e => e.type === "UserMessage").length, 2);
  });
}

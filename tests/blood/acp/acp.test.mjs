import assert from "node:assert/strict";
import { once } from "node:events";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { fixture, modelOption, text } from "./harness.mjs";

const selected = (result) => result.configOptions.find((o) => o.configId === "model").currentValue;
const users = (request) => request.body.messages.filter((m) => m.role === "user")
  .flatMap(({ content }) => typeof content === "string" ? [content] : content.map((part) => part.text))
  .filter((value) => value && !value.startsWith("<system-reminder>"));
const answer = (c, sid) => c.updates(sid, "agent_message_chunk").map((u) => u.content.text).join("");
const statuses = (c, sid, id) => c.updates(sid, "tool_call_update").filter((u) => u.toolCallId === id && u.status).map((u) => u.status);
const toolOutput = (request, id) => request.body.messages.findLast((m) => m.role === "tool" && m.tool_call_id === id)?.content;
const write = (id, file_path) => ({ id, name: "Write", args: { file_path, content: "only if approved\n" } });

test("bad frames, unsupported calls and invalid submissions leave the connection usable", async (t) => {
  const c = await fixture(t, { initialize: false });
  c.proc.stdin.write("{bad json}\n");
  await c.reply(null, -32700);
  await c.reply(c.request("session/list", {}, 0), -32600);
  const error = await c.call("initialize", { protocolVersion: 1 }, -32022);
  assert.deepEqual(error.data.supported, [2]);
  await c.call("initialize", { protocolVersion: 2 }, -32602);
  await c.initialize();
  c.send({ method: "unknown/notification" }, { method: "session/new", params: { cwd: c.cwd } });
  await c.reply(c.request("unknown/request", {}, "request-1"), -32601);
  await c.call("session/new", { cwd: "." }, -32602);
  await c.call("session/new", { cwd: c.cwd, systemPrompt: { type: "append", content: [text("custom")] } }, -32602);
  await c.call("session/new", { cwd: c.cwd, mcpServers: [{ type: "stdio", name: "x", command: "relative" }] }, -32602);
  const remote = { type: "http", name: "remote", url: "http://127.0.0.1:1/mcp", headers: [] };
  await c.call("session/new", { cwd: c.cwd, mcpServers: [remote] }, -32602);
  await c.call("session/list", { cursor: "bad" }, -32602);
  await c.call("session/resume", { sessionId: "missing", cwd: c.cwd }, -32002);
  assert.deepEqual((await c.call("session/list", {})).sessions, []);
  const sessionId = await c.session({ additionalDirectories: [join(c.cwd, "..")] });
  const [row] = (await c.call("session/list", {})).sessions;
  assert.equal(row.cwd, c.cwd);
  assert.ok(!row.additionalDirectories);
  await c.call("session/resume", { sessionId, cwd: c.cwd, mcpServers: [remote] }, -32602);
  await c.call("session/cancel", { sessionId }, -32600);
  await c.reply(c.prompt(sessionId, []), -32602);
  await c.reply(c.prompt(sessionId, [text("valid"), { type: "audio" }]), -32602);
  await c.reply(c.prompt(sessionId, "bad key", "x".repeat(256)), -32602);
  await c.reply(c.prompt("missing", "wrong session"), -32002);
  assert.deepEqual(c.updates(sessionId).map(u => u.sessionUpdate), ["available_commands_update"]);
  await c.reply(c.prompt(sessionId, "valid", "字".repeat(255)));
  const request = await c.model();
  assert.deepEqual(users(request), ["valid"]);
  request.finish("ok");
  await c.idle(sessionId);
});

test("T3-style content and usage survive fragmented UTF-8, CRLF and coalesced frames", async (t) => {
  const c = await fixture(t);
  const sessionId = await c.session();
  const png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR4nGNgYAAAAAMAAbitOmMAAAAASUVORK5CYII=";
  const uri = pathToFileURL(join(c.cwd, "inline.txt")).href;
  const prompt = [
    text("提问" + "a".repeat(65536)), { type: "image", data: png, mimeType: "image/png" },
    text("<runtime_info>offline</runtime_info>"),
    { type: "resource", resource: { uri, text: "内嵌文本" } },
    { type: "resource_link", name: "ref", uri },
  ];
  const frame = Buffer.from(JSON.stringify({
    jsonrpc: "2.0", id: "split", method: "session/prompt", params: { sessionId, prompt },
  }) + "\r\n");
  const cut = frame.indexOf("提") + 1;
  const barrier = Buffer.from('{"jsonrpc":"2.0","id":7,"method":"session/list"}\n');
  c.proc.stdin.write(Buffer.concat([barrier, frame.subarray(0, cut)]));
  await c.reply(7);
  assert.deepEqual(c.updates(sessionId).map(u => u.sessionUpdate), ["available_commands_update"]);
  c.proc.stdin.write(frame.subarray(cut));
  const { messageId } = await c.reply("split");
  assert.ok(messageId);
  assert.deepEqual(c.updates(sessionId, "user_message"), [{ messageId, sessionUpdate: "user_message", content: prompt }]);
  const stream = await c.model();
  const parts = stream.body.messages.findLast((m) => m.role === "user").content;
  assert.deepEqual(parts.at(-5), prompt[0]);
  assert.deepEqual(parts.slice(-4), [
    { type: "image_url", image_url: { url: `data:image/png;base64,${png}` } },
    prompt[2], text(`${uri}\n内嵌文本`), text(`[ref](${uri})`),
  ]);
  stream.chunk({ reasoning_content: "分析" });
  const event = stream.event({ content: "回" });
  const offset = event.indexOf("回") + 1;
  stream.response.write(event.subarray(0, offset));
  const thought = await c.wait("thought", () => c.updates(sessionId, "agent_thought_chunk")[0]);
  assert.deepEqual(thought.content, text("分析"));
  stream.response.write(event.subarray(offset));
  stream.finish("答✓");
  await c.idle(sessionId);
  assert.equal(answer(c, sessionId), "回答✓");
  assert.deepEqual(c.updates(sessionId, "usage_update").map(({ used, size }) => [used, size]), [[144, 44928]]);
  assert.deepEqual(c.updates(sessionId, "state_update").map((s) => s.state), ["running", "idle"]);
});

test("rich prompt blocks survive a cancelled duplicate, model projection and restart", async (t) => {
  let c = await fixture(t);
  const sessionId = await c.session();
  await c.reply(c.prompt(sessionId, "hold"));
  const first = await c.model();
  const uri = pathToFileURL(join(c.cwd, "example.md")).href;
  const prompt = [
    { ...text("use the document"), annotations: { audience: ["assistant"] } },
    { type: "resource_link", uri, name: "doc", mimeType: "text/markdown" },
    { type: "resource", resource: { uri, text: "内容", mimeType: "text/plain" } },
  ];
  const original = c.prompt(sessionId, prompt, "submission");
  const retry = c.prompt(sessionId, prompt, "submission");
  c.send({ method: "$/cancel_request", params: { requestId: original } });
  await c.reply(original, -32800);
  first.finish("initial answer");
  const { messageId } = await c.reply(retry);
  const second = await c.model();
  assert.doesNotMatch(JSON.stringify(second.body), /acp_blocks|submission|audience/);
  second.finish("read");
  await c.idle(sessionId);
  const sent = c.updates(sessionId, "user_message");
  assert.equal(sent.length, 2);
  assert.deepEqual(sent[1], { messageId, sessionUpdate: "user_message", content: prompt });
  await c.call("session/close", { sessionId });
  c = await c.restart();
  await c.call("session/resume", { sessionId, cwd: c.cwd, replayFrom: { type: "start" } });
  assert.deepEqual(c.updates(sessionId, "user_message"), sent);
  assert.deepEqual(await c.reply(c.prompt(sessionId, prompt, "submission")), { messageId });
  assert.deepEqual(c.requests, []);
});

test("an explicit refusal without text ends the turn on the first response", async (t) => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "fixture refusal"));
  const request = await c.model();
  request.chunk({ refusal: "fixture refused" });
  request.finish("");
  const state = await c.wait("refusal or retry", () =>
    c.updates(sid, "state_update").find(u => u.stopReason) ?? c.requests[0]);
  assert.equal(state.stopReason, "refusal");
  assert.ok(!("error" in state));
  assert.equal(c.requests.length, 0);
  const after = c.frames.length;
  await c.reply(c.prompt(sid, "fixture normal response"));
  (await c.model()).finish("ok");
  await c.idle(sid, "end_turn", after);
});

test("exhausting two length continuations reports max_tokens without a protocol error", async (t) => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "request a long response"));
  for (const part of ["first ", "second ", "third"]) (await c.model()).finish(part, "length");
  const idle = await c.idle(sid, "max_tokens");
  const metadata = c.ledger(sid).filter(row => row.type === "TaskMetadataItem");
  assert.equal(metadata.length, 1);
  assert.equal(metadata[0].data.is_partial, true);
  assert.equal(metadata[0].data.main_agent.step_count, 3);
  assert.ok(!("error" in idle));
  assert.deepEqual(c.updates(sid, "state_update").map((u) => u.state), ["running", "idle"]);
  const after = c.frames.length;
  await c.reply(c.prompt(sid, "next question"));
  (await c.model()).finish("ok");
  await c.idle(sid, "end_turn", after);
});

test("failed model request rejects held input and never inserts it on recovery", async (t) => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "before-error"));
  const request = await c.model();
  const held = c.prompt(sid, "rejected");
  await c.call("session/list", {});
  request.response.writeHead(400, { "Content-Type": "application/json" });
  request.response.end(JSON.stringify({ error: { type: "invalid_request_error", message: "fixture-error" } }));
  await c.reply(held, -32603);
  const state = await c.idle(sid, "error");
  assert.match(state.error.message, /fixture-error/);
  const start = c.frames.length;
  await c.reply(c.prompt(sid, "recovered"));
  const next = await c.model();
  assert.deepEqual(users(next), ["before-error", "recovered"]);
  next.finish("ok");
  await c.idle(sid, "end_turn", start);
  assert.deepEqual(c.updates(sid, "user_message").map((u) => u.content[0].text), ["before-error", "recovered"]);
});

test("session/options previews saved models without reactivating or replaying a session", async (t) => {
  let c = await fixture(t);
  const sessionId = await c.session();
  const params = { sessionId, cwd: c.cwd };
  const set = await c.call("session/set_config_option", { sessionId, ...modelOption("tiny@fixture") });
  assert.equal(selected(set), "tiny@fixture");
  await c.reply(c.prompt(sessionId, "switch while idle"));
  const stream = await c.model();
  assert.equal(stream.body.model, "offline-tiny");
  stream.finish("ok");
  await c.idle(sessionId);
  c = await c.restart();
  const preview = await c.call("session/options", params);
  assert.deepEqual(c.updates(sessionId), []);
  await c.reply(c.prompt(sessionId, "inactive"), -32002);
  const resumed = await c.call("session/resume", params);
  assert.deepEqual(c.updates(sessionId).map((u) => u.sessionUpdate), ["available_commands_update", "session_info_update", "state_update"]);
  assert.equal(selected(resumed), "tiny@fixture");
  assert.equal(selected(preview), selected(resumed));
});

test("session/options rejects missing sessions without creating them", async (t) => {
  const c = await fixture(t);
  await c.call("session/options", { sessionId: "missing", cwd: c.cwd }, -32002);
  assert.deepEqual((await c.call("session/list", {})).sessions, []);
});

test("initial options reject duplicate IDs before creating a session", async (t) => {
  const c = await fixture(t);
  const configOptions = [modelOption("local@fixture"), modelOption("tiny@fixture")];
  await c.call("session/new", { cwd: c.cwd, configOptions }, -32602);
  assert.deepEqual((await c.call("session/list", {})).sessions, []);
});

test("initial options ignore stale selections but explicit changes reject them", async (t) => {
  const c = await fixture(t);
  const stale = { type: "id", configId: "old-option", value: "retired" };
  const configOptions = [stale, modelOption("tiny@fixture")];
  const sessionId = await c.session({ configOptions });
  await c.call("session/set_config_option", { sessionId, ...stale }, -32602);
  await c.call("session/close", { sessionId });
  const resumed = await c.call("session/resume", { sessionId, cwd: c.cwd, configOptions: [modelOption("retired")] });
  assert.equal(selected(resumed), "tiny@fixture");
});

test("model choices advertise individual effort levels and keep speed model-specific", async (t) => {
  const c = await fixture(t, { environment: { GEMINI_API_KEY: "fake", OPENCODE_API_KEY: "fake", OPENAI_API_KEY: "fake" } });
  const option = (result, key) => result.configOptions.find(o => o.configId === key);
  const meta = (result, value) => option(result, "model").options.find(o => o.value === value)._meta;
  const preview = await c.call("session/options", { cwd: c.cwd });
  const go = "deepseek-flash@opencode-go";
  const gemini = "gemini-4-neon@google";
  assert.equal(meta(preview, "gpt-6.3-astra@openai").reasoningEfforts.at(-1).value, "persistent");
  assert.equal(meta(preview, go).reasoningEffort, "low");
  assert.deepEqual(meta(preview, go).reasoningEfforts.map(o => o.value), ["low", "high", "max"]);
  assert.deepEqual(meta(preview, gemini).reasoningEfforts.map(o => o.value), ["low", "medium", "high", "xhigh"]);
  assert.equal(meta(preview, "gemini-flash-lite@google").supportsReasoningEffort, false);
  const created = await c.call("session/new", { cwd: c.cwd, configOptions: [modelOption(go)] });
  const set = (configId, value) => c.call("session/set_config_option", { sessionId: created.sessionId, configId, type: "id", value });
  assert.equal(option(created, "effort").category, "thought_level");
  assert.equal(meta(await set("effort", "max"), go).reasoningEffort, "max");
  const next = await set("model", gemini);
  assert.equal(meta(next, go).reasoningEffort, "low");
  assert.equal(option(next, "effort").currentValue, "medium");
  assert.equal(option(next, "speed"), undefined);
  assert.equal(option(await set("model", "gemini-flash-lite@google"), "effort"), undefined);
});

test("models without an explicit default effort allow selecting and restoring the provider default", async (t) => {
  const c = await fixture(t);
  const initial = readFileSync(c.configPath, "utf8");
  writeFileSync(c.configPath, initial.replace("model_id: offline-main", `model_id: offline-main
        supported_efforts: [low, high]
        speeds: {fast: {fast_mode: true}}`));
  const created = await c.call("session/new", { cwd: c.cwd });
  const effort = result => result.configOptions.find(o => o.configId === "effort");
  assert.equal(created.configOptions.find(o => o.configId === "speed").category, "model_config");
  assert.equal(effort(created).currentValue, "default");
  assert.deepEqual(effort(created).options.map(o => o.value), ["default", "low", "high"]);
  for (const value of ["high", "default"]) {
    const result = await c.call("session/set_config_option", { sessionId: created.sessionId, configId: "effort", type: "id", value });
    assert.equal(effort(result).currentValue, value);
  }
});

test("model options apply per session, including changes during a live request", async (t) => {
  const c = await fixture(t);
  const options = await c.call("session/options", { cwd: c.cwd });
  assert.equal(selected(options), "local@fixture");
  const sessionId = await c.session();
  const set = (value, code) => c.call("session/set_config_option", { sessionId, ...modelOption(value) }, code);
  await set("missing@fixture", -32602);
  await c.reply(c.prompt(sessionId, "before-switch"));
  const first = await c.model();
  assert.equal(first.body.model, "offline-main");
  assert.equal(selected(await set("tiny@fixture")), "tiny@fixture");
  first.finish("old model");
  await c.idle(sessionId);
  const start = c.frames.length;
  await c.reply(c.prompt(sessionId, "after-switch"));
  const second = await c.model();
  assert.equal(second.body.model, "offline-tiny");
  second.finish("new model");
  await c.idle(sessionId, "end_turn", start);
  assert.equal(selected(await c.call("session/options", { cwd: c.cwd, sessionId })), "tiny@fixture");
  assert.equal(selected(await c.call("session/new", { cwd: c.cwd, mcpServers: [] })), "local@fixture");
});

test("new sessions follow config reloads while the current model stays selected", async (t) => {
  const c = await fixture(t);
  const sid = await c.session();
  const initial = readFileSync(c.configPath, "utf8");
  await c.reply(c.prompt(sid, "first"));
  const stream = await c.model();
  writeFileSync(c.configPath, initial.replace("main_model: local", "main_model: tiny"));
  assert.equal(selected(await c.call("session/options", { cwd: c.cwd })), "tiny@fixture");
  const update = await c.wait("reload", () => c.updates(sid, "config_option_update")[0]);
  assert.equal(selected(update), "local@fixture");
  const fresh = await c.call("session/new", { cwd: c.cwd });
  assert.equal(selected(fresh), "tiny@fixture");
  stream.finish("answer");
  await c.idle(sid);
  const from = c.frames.length;
  await c.reply(c.prompt(sid, "again"));
  const continued = await c.model();
  assert.equal(continued.body.model, "offline-main");
  continued.finish("same model");
  await c.idle(sid, "end_turn", from);
  assert.equal(c.updates(sid, "config_option_update").length, 1);
});

test("an explicit disable takes effect before the next HTTP request and can be undone", async (t) => {
  const c = await fixture(t);
  const sid = await c.session();
  const initial = readFileSync(c.configPath, "utf8");
  writeFileSync(c.configPath, initial.replace("protocol: openai", "protocol: openai\n    disabled: true"));
  await c.reply(c.prompt(sid, "disabled"));
  const error = await c.idle(sid, "error");
  assert.match(error.error.message, /model_not_available.*fixture.*disabled/);
  assert.equal(c.requests.length, 0);
  writeFileSync(c.configPath, initial);
  const from = c.frames.length;
  await c.reply(c.prompt(sid, "back"));
  (await c.model()).finish("ok");
  await c.idle(sid, "end_turn", from);
});

test("held prompts acknowledge insertion once, cancel by request ID, and preserve order", async (t) => {
  const c = await fixture(t);
  const sid = await c.session();
  const first = c.prompt(sid, "first");
  const { messageId } = await c.reply(first);
  const stream = await c.model();
  const drop = c.prompt(sid, "drop");
  const retry = c.prompt(sid, "second", "same");
  const keep = c.prompt(sid, "second", "same");
  const alsoKeep = c.prompt(sid, "second", "same");
  const last = c.prompt(sid, "third");
  const cancel = (requestId) => ({ method: "$/cancel_request", params: { requestId } });
  c.send(cancel(first), cancel(drop), cancel(retry));
  await c.reply(drop, -32800);
  await c.reply(retry, -32800);
  await c.call("session/list", {});
  assert.deepEqual(c.pending, []);
  assert.deepEqual(c.updates(sid, "user_message").map((m) => m.messageId), [messageId]);
  stream.finish("ready");
  const second = await c.reply(keep);
  assert.deepEqual(await c.reply(alsoKeep), second);
  const third = await c.reply(last);
  const next = await c.model();
  assert.deepEqual(c.updates(sid, "user_message").map((m) => m.messageId), [messageId, second.messageId, third.messageId]);
  assert.deepEqual(users(next), ["first", "second", "third"]);
  next.finish("ok");
  await c.idle(sid);
  assert.deepEqual(await c.reply(c.prompt(sid, "second", "same")), second);
});

test("session cancellation stops only earlier submissions in that session", async (t) => {
  const c = await fixture(t);
  const a = await c.session();
  const b = await c.session({ configOptions: [modelOption("tiny@fixture")] });
  const accepted = await c.reply(c.prompt(a, "A1", "key"));
  const stream = await c.model();
  stream.chunk({ content: "partial" });
  await c.wait("partial output", () => c.updates(a, "agent_message_chunk")[0]);
  const other = await c.reply(c.prompt(b, "B1", "key"));
  assert.notEqual(accepted.messageId, other.messageId);
  const ongoing = await c.model();
  assert.equal(ongoing.body.model, "offline-tiny");
  assert.deepEqual(users(ongoing), ["B1"]);
  const drop = c.prompt(a, "A2", "held");
  const retry = c.prompt(a, "A2", "held");
  const keep = c.prompt(b, "B2", "held");
  c.send(
    { method: "session/cancel", params: { sessionId: a } },
    { id: "after", method: "session/prompt", params: { sessionId: a, prompt: [text("A3")] } },
  );
  await c.reply(drop, -32800);
  await c.reply(retry, -32800);
  await c.idle(a, "cancelled");
  if (!stream.response.closed) await once(stream.response, "close", { signal: AbortSignal.timeout(6000) });
  await c.reply("after");
  const recovered = await c.model();
  assert.deepEqual(users(recovered), ["A1", "A3"]);
  assert.equal(recovered.body.model, "offline-main");
  ongoing.finish("B-");
  await c.reply(keep);
  const next = await c.model();
  assert.deepEqual(users(next), ["B1", "B2"]);
  next.finish("done");
  await c.idle(b);
  recovered.finish("A-done");
  await c.idle(a, "end_turn", c.frames.findIndex((m) => m.id === "after"));
  assert.equal(answer(c, a), "partialA-done");
  assert.equal(answer(c, b), "B-done");
  assert.deepEqual(c.updates(a, "user_message").map((u) => u.content[0].text), ["A1", "A3"]);
});

test("closing with held prompts cancels them before restart, replay preserves IDs and idempotency", async (t) => {
  let c = await fixture(t);
  const sessionId = await c.session();
  const params = { sessionId, cwd: c.cwd, mcpServers: [] };
  await c.call("session/set_title", { sessionId, title: "离线回放" });
  assert.equal(c.updates(sessionId, "session_info_update").at(-1).title, "离线回放");
  const one = await c.reply(c.prompt(sessionId, "one", "retry-me"));
  const first = await c.model();
  first.chunk({ content: "答" });
  first.finish("案");
  await c.idle(sessionId);
  const messageId = c.updates(sessionId, "agent_message_chunk")[0].messageId;
  const start = c.frames.length;
  const two = await c.reply(c.prompt(sessionId, "two"));
  const second = await c.model();
  second.chunk({ content: "partial" });
  await c.wait("partial", () => c.updates(sessionId, "agent_message_chunk", start)[0]);
  const held = c.prompt(sessionId, "never-inserted");
  const close = c.request("session/close", { sessionId });
  await c.reply(close);
  await c.reply(held, -32800);
  const closed = c.frames.findIndex((m) => m.id === close);
  assert.equal(c.frames.slice(start, closed).findLast((m) => m.params?.update?.state)?.params.update.stopReason, "cancelled");
  await c.reply(c.prompt(sessionId, "inactive"), -32002);
  c = await c.restart();
  const { sessions } = await c.call("session/list", { cwd: c.cwd });
  assert.deepEqual(sessions.map((s) => [s.sessionId, s.title]), [[sessionId, "离线回放"]]);
  await c.call("session/resume", { ...params, replayFrom: { type: "start" } });
  const replay = c.updates(sessionId);
  assert.equal(replay.filter((u) => u.sessionUpdate === "replay_complete").length, 1);
  assert.deepEqual(replay.slice(-3).map((u) => u.sessionUpdate), ["replay_complete", "session_info_update", "state_update"]);
  assert.equal(replay.at(-1).state, "idle");
  assert.ok(!("stopReason" in replay.at(-1)));
  assert.equal(replay.at(-2).title, "离线回放");
  assert.deepEqual(c.updates(sessionId, "user_message").map((u) => u.messageId), [one.messageId, two.messageId]);
  const answers = c.updates(sessionId, "agent_message");
  assert.equal(answers[0].messageId, messageId);
  assert.deepEqual(answers.map((u) => u.content), [[text("答案")], [text("partial")]]);
  assert.deepEqual(await c.reply(c.prompt(sessionId, "one", "retry-me")), one);
  assert.deepEqual(c.updates(sessionId), replay);
  const fresh = await c.reply(c.prompt(sessionId, "one", "Retry-me"));
  assert.notEqual(fresh.messageId, one.messageId);
  const resumed = await c.model();
  assert.deepEqual(users(resumed), ["one", "two", "one"]);
  resumed.finish("done");
  await c.idle(sessionId);
});

test("manual commands use the session directory and only expand when explicitly invoked", async (t) => {
  const c = await fixture(t);
  const cwd = join(c.cwd, "second workspace");
  const dir = join(cwd, ".claude/skills/inspect");
  mkdirSync(dir, { recursive: true });
  writeFileSync(join(dir, "SKILL.md"), `---
name: inspect
description: Manual inspection
disable-model-invocation: true
metadata:
  klaude-command: "true"
---
Read the local manifest first.`);
  const sid = await c.session({ cwd });
  await c.reply(c.prompt(sid, "/inspect/log.txt mentions /inspect"));
  const first = await c.model();
  assert.doesNotMatch(JSON.stringify(first.body), /Manual inspection|Read the local manifest first/);
  first.finish("ready");
  await c.idle(sid);
  await c.reply(c.prompt(sid, "/inspect now"));
  const second = await c.model();
  assert.match(JSON.stringify(second.body.messages), /Read the local manifest first/);
  second.tools(write("separate", "result.txt"));
  (await c.permission(sid, "separate")).allow();
  const done = await c.model();
  assert.equal(readFileSync(join(cwd, "result.txt"), "utf8"), "only if approved\n");
  assert.equal(existsSync(join(c.cwd, "result.txt")), false);
  done.finish("done");
  await c.idle(sid);
});

test("out-of-order approvals only affect their session, even with the same tool call ID", async (t) => {
  const c = await fixture(t);
  const a = await c.session();
  const b = await c.session();
  await c.reply(c.prompt(a, "write a"));
  (await c.model()).tools(write("shared", "a.txt"));
  const denied = await c.permission(a, "shared");
  assert.equal(denied.subject.toolCall.rawInput.file_path, "a.txt");
  await c.reply(c.prompt(b, "shell b"));
  const command = "printf approved > b.txt && printf shell-result";
  (await c.model()).tools({ id: "shared", name: "Bash", args: { command } });
  const approved = await c.permission(b, "shared");
  assert.notEqual(approved.id, denied.id);
  assert.deepEqual(approved.subject, { type: "command", toolCallId: "shared", command, cwd: c.cwd });
  assert.equal(existsSync(join(c.cwd, "a.txt")), false);
  assert.equal(existsSync(join(c.cwd, "b.txt")), false);
  approved.allow();
  const second = await c.model();
  assert.match(toolOutput(second, "shared"), /shell-result/);
  assert.equal(readFileSync(join(c.cwd, "b.txt"), "utf8"), "approved");
  second.finish("B");
  await c.idle(b);
  assert.deepEqual(statuses(c, a, "shared"), ["pending"]);
  denied.deny();
  const first = await c.model();
  assert.match(toolOutput(first, "shared"), /declined/i);
  first.finish("A");
  await c.idle(a);
  assert.deepEqual(statuses(c, a, "shared"), ["pending", "failed"]);
  assert.deepEqual(statuses(c, b, "shared"), ["pending", "in_progress", "completed"]);
  assert.equal(existsSync(join(c.cwd, "a.txt")), false);
});

test("each tool needs its own approval and T3 form answers reach the model", async (t) => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "review changes"));
  const ask = {
    id: "ask", name: "AskUserQuestion", args: { questions: [{
      header: "测试", question: "选哪个？", multiSelect: false,
      options: [{ label: "甲", description: "first" }, { label: "乙", description: "second" }],
    }] },
  };
  (await c.model()).tools(write("save", "ok.txt"), write("skip", "skip.txt"), ask);
  (await c.permission(sid, "save")).allow();
  const skip = await c.permission(sid, "skip");
  assert.equal(readFileSync(join(c.cwd, "ok.txt"), "utf8"), "only if approved\n");
  c.send({ id: skip.id, result: { outcome: { outcome: "cancelled" } } });
  const form = await c.take("form", (m) => m.method === "elicitation/create");
  assert.equal(form.params.mode, "form");
  assert.equal(form.params.sessionId, sid);
  assert.equal(form.params.toolCallId, "ask");
  const pick = form.params.requestedSchema.properties.q1.oneOf[1];
  assert.match(pick.title, /乙/);
  c.send({ id: form.id, result: { action: "accept", content: { q1: pick.const } } });
  const next = await c.model();
  assert.match(toolOutput(next, "skip"), /declined/i);
  assert.match(toolOutput(next, "ask"), /乙: second/);
  next.finish("done");
  await c.idle(sid);
  assert.deepEqual(statuses(c, sid, "skip"), ["pending", "failed"]);
  assert.equal(existsSync(join(c.cwd, "skip.txt")), false);
  assert.deepEqual(c.updates(sid, "state_update").map((u) => u.state), [
    "running", "requires_action", "running", "requires_action", "running", "requires_action", "running", "idle",
  ]);
});

test("cancelling a waiting tool revokes its permission and ignores a late allow", async (t) => {
  const c = await fixture(t);
  const sessionId = await c.session();
  await c.reply(c.prompt(sessionId, "interrupt"));
  (await c.model()).tools(write("cancel", "cancel.txt"));
  const stale = await c.permission(sessionId, "cancel");
  c.send({ method: "session/cancel", params: { sessionId } });
  const revoke = await c.take("revoke", (m) => m.method === "$/cancel_request");
  assert.equal(revoke.params.requestId, stale.id);
  await c.idle(sessionId, "cancelled");
  assert.deepEqual(statuses(c, sessionId, "cancel"), ["pending", "cancelled"]);
  const from = c.frames.length;
  await c.reply(c.prompt(sessionId, "new work"));
  (await c.model()).tools(write("new", "new.txt"));
  const current = await c.permission(sessionId, "new");
  stale.allow();
  await c.call("session/list", {});
  c.send({ id: current.id, error: { code: -32603, message: "client error" } });
  const next = await c.model();
  assert.match(toolOutput(next, "new"), /declined/i);
  next.finish("done");
  await c.idle(sessionId, "end_turn", from);
  for (const file of ["cancel.txt", "new.txt"]) assert.equal(existsSync(join(c.cwd, file)), false);
});

function echoServer(prefix, waitFor) {
  const env = [{ name: "PREFIX", value: prefix }];
  if (waitFor) env.push({ name: "WAIT_FOR", value: waitFor });
  return {
    type: "stdio", name: "t3-code", command: process.execPath,
    args: [fileURLToPath(new URL("./mcp.mjs", import.meta.url))], env,
  };
}

test("resuming an active session lets an approved MCP call finish before replacing servers", async (t) => {
  const c = await fixture(t);
  const log = join(c.cwd, "calls.log");
  const release = join(c.cwd, "release");
  const name = "mcp__t3_code__echo";
  const sessionId = await c.session({ mcpServers: [echoServer("first", release)] });
  await c.reply(c.prompt(sessionId, "go"));
  (await c.model()).tools({ id: "slow", name, args: { text: "once" } });
  (await c.permission(sessionId, "slow")).allow();
  await t.waitFor(() => assert.equal(readFileSync(log, "utf8"), "first:once\n"));
  const at = c.frames.length;
  await c.call("session/resume", { sessionId, cwd: c.cwd, replayFrom: { type: "start" } });
  writeFileSync(release, "");
  assert.equal(c.updates(sessionId, "state_update", at)[0].state, "running");
  const next = await c.model();
  const result = toolOutput(next, "slow");
  next.finish("done");
  await c.idle(sessionId);
  assert.equal(result, "first:once");
  assert.ok(!next.body.tools.some((tool) => tool.function.name === name));
  assert.equal(readFileSync(log, "utf8"), "first:once\n");
});

test("stdio MCP calls require approval and replay cannot restart the server or repeat a call", async (t) => {
  let c = await fixture(t);
  const sessionId = await c.session({ mcpServers: [echoServer("本地")] });
  const log = join(c.cwd, "calls.log");
  await c.reply(c.prompt(sessionId, "echo"));
  const stream = await c.model();
  const name = "mcp__t3_code__echo";
  assert.ok(stream.body.tools.some((tool) => tool.function.name === name));
  stream.tools({ id: "no", name, args: { text: "拒绝" } }, { id: "yes", name, args: { text: "执行" } });
  (await c.permission(sessionId, "no")).deny();
  const yes = await c.permission(sessionId, "yes");
  assert.equal(existsSync(log), false);
  yes.allow();
  const next = await c.model();
  assert.match(toolOutput(next, "no"), /declined/i);
  assert.equal(toolOutput(next, "yes"), "本地:执行");
  next.finish("ok");
  await c.idle(sessionId);
  assert.deepEqual(statuses(c, sessionId, "yes"), ["pending", "in_progress", "completed"]);
  c = await c.restart();
  await c.call("session/resume", { sessionId, cwd: c.cwd, mcpServers: [], replayFrom: { type: "start" } });
  assert.equal(statuses(c, sessionId, "no").at(-1), "failed");
  assert.equal(statuses(c, sessionId, "yes").at(-1), "completed");
  await c.reply(c.prompt(sessionId, "without MCP"));
  const resumed = await c.model();
  assert.ok(resumed.body.tools.some((tool) => tool.function.name === "Read"));
  assert.ok(!resumed.body.tools.some((tool) => tool.function.name.startsWith("mcp__")));
  resumed.finish("done");
  await c.idle(sessionId);
  assert.equal(readFileSync(log, "utf8"), "本地:执行\n");
});

async function launchChild(c, sessionId) {
  await c.reply(c.prompt(sessionId, "parent-input"));
  (await c.model()).tools({
    id: "delegate", name: "Agent",
    args: { type: "general-purpose", description: "offline task", prompt: "child-input" },
  });
  const launch = await c.permission(sessionId, "delegate");
  launch.allow();
  const pair = [await c.model(), await c.model()];
  const parent = pair.find((r) => users(r).includes("parent-input"));
  const child = pair.find((r) => users(r).includes("child-input"));
  assert.ok(parent && child && parent !== child);
  assert.match(toolOutput(parent, "delegate"), /task_id=/);
  return { parent, child };
}

test("Read retrieves a child result by Agent session or task id", async t => {
  const c = await fixture(t, { initialize: false });
  await c.initialize({ name: "t3-code", version: "0.0.0" });
  const sid = await c.session();
  const { parent, child } = await launchChild(c, sid);
  const task = toolOutput(parent, "delegate").match(/task_id=([^;]+)/)[1];
  const childId = c.updates(sid, "subagent_update")[0].sessionId;
  child.finish("child evidence");
  await c.wait("child complete", () => c.updates(sid, "subagent_update").find(u => u.state.stopReason));
  parent.tools(...[childId, task].map((target, index) => ({
    id: "read" + index, name: "Read", args: { file_path: "agent://" + target },
  })));
  for (const id of ["read0", "read1"]) (await c.permission(sid, id)).allow();
  const end = await c.model();
  for (const id of ["read0", "read1"]) {
    assert.equal(toolOutput(end, id).split("\n<system-reminder>")[0], "[" + task + " · completed]\nchild evidence");
  }
  end.finish("done");
  await c.idle(sid);
});

test("T3 receives child lifecycle and tool progress on the child session", async t => {
  const c = await fixture(t, { initialize: false });
  await c.initialize({ name: "t3-code", version: "0.0.0" });
  const sid = await c.session();
  const { parent, child } = await launchChild(c, sid);
  const [start] = c.updates(sid, "subagent_update");
  assert.notEqual(start.sessionId, sid);
  assert.equal(start.description, "offline task");
  const link = c.updates(sid, "tool_call_update").find(u => u.toolCallId === "delegate" && u.status === "completed");
  assert.deepEqual(link.content.at(-1), { type: "session", sessionId: start.sessionId });
  const delegated = c.updates(start.sessionId, "session_message");
  assert.equal(delegated.length, 1);
  const [message] = delegated;
  assert.ok(message.messageId);
  assert.equal(message.senderSessionId, sid);
  assert.equal(message.recipientSessionId, start.sessionId);
  assert.deepEqual(message.content, [{ type: "text", text: "child-input" }]);
  const frames = c.frames.map(f => f.params?.update);
  assert.ok(frames.indexOf(start) < frames.indexOf(message));
  assert.equal(c.updates(start.sessionId)[0], message);
  assert.equal(c.ledger(start.sessionId).filter(e => e.type === "UserMessage").length, 1);
  assert.equal(start.state.state, "running");
  parent.finish("launched");
  child.tools(write("child-write", "child.txt"));
  (await c.permission(start.sessionId, "child-write")).allow();
  (await c.model()).finish("reported");
  const report = await c.model();
  assert.deepEqual(statuses(c, start.sessionId, "child-write"), ["pending", "in_progress", "completed"]);
  assert.deepEqual(statuses(c, sid, "child-write"), []);
  assert.equal(answer(c, start.sessionId), "reported");
  const last = c.updates(sid, "subagent_update").at(-1);
  assert.equal(last.sessionId, start.sessionId);
  assert.equal(last.state.state, "idle");
  assert.equal(last.state.stopReason, "end_turn");
  assert.equal(last.state.usage.totalTokens, 288);
  const states = c.updates(start.sessionId, "state_update");
  assert.deepEqual(states.map(s => s.state), ["running", "requires_action", "running", "idle"]);
  assert.deepEqual(states.at(-1).usage, last.state.usage);
  assert.equal(c.updates(start.sessionId, "usage_update").length, 2);
  assert.equal(start.cwd, c.cwd);
  assert.deepEqual(start.capabilities.cancel, {});
  assert.ok(c.updates(start.sessionId, "config_option_update")[0].configOptions.every(o => o.options.length === 1));
  report.finish("complete");
  await c.wait("final parent answer", () => answer(c, sid).includes("complete") || undefined);
  await c.call("session/list", {});
  const next = await c.restart(t3Client);
  const usage = () => JSON.parse(readFileSync(next.sessionPath(sid, "meta.json"), "utf8")).usage_summary;
  assert.equal(usage().sources.subagent.input_tokens, 240);
  assert.equal(usage().sources.reply.input_tokens, 360);
  assert.equal(usage().tokens.input_tokens, 600);
  assert.doesNotMatch(JSON.stringify(report.body.messages), /request_usage|request_metered/);
  await next.call("session/resume", { sessionId: sid, cwd: c.cwd, replayFrom: { type: "start" } });
  const restored = next.updates(sid, "subagent_update");
  assert.equal(restored[0].sessionId, start.sessionId);
  assert.deepEqual(next.updates(sid, "tool_call_update").find(u => u.toolCallId === "delegate" && u.status === "completed"), link);
  assert.equal(restored[0].state, undefined);
  assert.equal(restored.at(-1).state.state, "idle");
  assert.equal(restored.at(-1).state.stopReason, "end_turn");
  assert.deepEqual(next.updates(start.sessionId, "session_message"), delegated);
  assert.deepEqual(next.updates(sid, "session_message"), []);
  assert.equal(next.updates(sid, "notice").some(n => n.title.startsWith("Subagent result")), false);
  assert.equal(next.updates(start.sessionId, "usage_update").at(-1).used, 144);
  assert.deepEqual(next.updates(start.sessionId, "state_update").map(u => u.state), ["idle"]);
  assert.deepEqual(statuses(next, start.sessionId, "child-write"), ["in_progress", "completed"]);
  assert.equal(usage().tokens.input_tokens, 600);
  assert.equal(next.requests.length, 0);
});

test("child tools require separate approvals through the parent ACP session", async (t) => {
  const c = await fixture(t);
  const sessionId = await c.session();
  const { parent, child } = await launchChild(c, sessionId);
  parent.finish("launched");
  await c.wait("parent reply", () => c.updates(sessionId, "agent_message_chunk")[0]);
  child.tools(write("child-deny", "rejected.txt"), write("child-allow", "accepted.txt"));
  (await c.permission(sessionId, "child-deny")).deny();
  const save = await c.permission(sessionId, "child-allow");
  assert.equal(existsSync(join(c.cwd, "accepted.txt")), false);
  save.allow();
  const next = await c.model();
  assert.match(toolOutput(next, "child-deny"), /declined/i);
  assert.equal(existsSync(join(c.cwd, "rejected.txt")), false);
  assert.equal(readFileSync(join(c.cwd, "accepted.txt"), "utf8"), "only if approved\n");
  next.finish("child-reported");
  const report = await c.model();
  assert.match(JSON.stringify(report.body.messages), /child-reported/);
  const start = c.frames.length;
  report.finish("parent-completed");
  await c.idle(sessionId, "end_turn", start);
  assert.equal(answer(c, sessionId), "launchedparent-completed");
  const [received] = c.updates(sessionId, "session_message");
  assert.ok(received.senderSessionId && received.senderSessionId !== sessionId);
  assert.equal(received.recipientSessionId, sessionId);
  assert.deepEqual(received.content, [text("child-reported")]);
  const cursor = c.frames.length;
  await c.call("session/resume", { sessionId, cwd: c.cwd, replayFrom: { type: "start" } });
  assert.deepEqual(c.updates(sessionId, "session_message", cursor), [received]);
  assert.deepEqual(c.updates(sessionId, "user_message", cursor).map((m) => m.content), [[text("parent-input")]]);
  assert.deepEqual((await c.call("session/list", {})).sessions.map((s) => s.sessionId), [sessionId]);
});

test("closing a parent revokes child approvals and blocks late writes", async (t) => {
  const c = await fixture(t);
  const sessionId = await c.session();
  const { child } = await launchChild(c, sessionId);
  child.tools(write("late", "late.txt"));
  const stale = await c.permission(sessionId, "late");
  const close = c.request("session/close", { sessionId });
  await c.reply(close);
  const end = c.frames.findIndex((m) => m.id === close) + 1;
  stale.allow();
  const fresh = await c.session();
  await c.reply(c.prompt(fresh, "check isolation"));
  const check = await c.model();
  assert.equal(existsSync(join(c.cwd, "late.txt")), false);
  assert.deepEqual(users(check), ["check isolation"]);
  check.finish("ok");
  await c.idle(fresh);
  assert.deepEqual(c.updates(sessionId, undefined, end), []);
  const revoke = await c.take("child permission revocation", (m) => m.method === "$/cancel_request");
  assert.equal(revoke.params.requestId, stale.id);
  assert.ok(c.frames.indexOf(revoke) < end - 1);
});

for (const method of ["session/cancel", "session/close"]) {
  test(`${method} revokes permission when only the child is waiting for approval`, async (t) => {
    const c = await fixture(t);
    const sessionId = await c.session();
    const { parent, child } = await launchChild(c, sessionId);
    parent.finish("launched");
    await c.wait("parent reply", () => c.updates(sessionId, "agent_message_chunk")[0]);
    child.tools(write("pending", "blocked.txt"));
    const pending = await c.permission(sessionId, "pending");
    const before = c.updates(sessionId, "state_update").at(-1);
    if (method === "session/cancel") c.send({ method, params: { sessionId } });
    else await c.call(method, { sessionId });
    const revoke = await c.take("child revocation", (m) => m.method === "$/cancel_request");
    assert.equal(revoke.params.requestId, pending.id);
    c.send({ id: pending.id, result: { outcome: { outcome: "cancelled" } } });
    await c.call("session/list", {});
    const final = c.updates(sessionId, "state_update").at(-1);
    assert.equal(final.state, "idle");
    if (before.state !== "idle") assert.equal(final.stopReason, "cancelled");
    assert.equal(existsSync(join(c.cwd, "blocked.txt")), false);
  });
}

const t3Client = { name: "t3-code", version: "0.0.0" };

test("foreground cancellation preserves a listed terminal until terminal/cancel and clears the background set", async t => {
  const c = await fixture(t, { initialize: false });
  await c.initialize(t3Client);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "build"));
  (await c.model()).tools({ id: "build", name: "Bash", args: { command: "sleep 30", wait_ms: 10, timeout_ms: 40000 } });
  (await c.permission(sid, "build")).allow();
  const pending = await c.model();
  assert.match(toolOutput(pending, "build"), /running in background/);
  const terminal = c.updates(sid, "terminal_update")[0];
  assert.deepEqual(terminal.capabilities.cancel, {});
  const params = { sessionId: sid, terminalId: terminal.terminalId };
  const listed = [{ type: "terminal", terminalId: terminal.terminalId }];
  await c.wait("background terminal", () => c.updates(sid, "state_update").find(u => u.background?.length));
  c.send({ method: "session/cancel", params: { sessionId: sid } });
  await c.idle(sid, "cancelled");
  assert.deepEqual(c.updates(sid, "state_update").at(-1).background, listed);
  assert.equal(c.updates(sid, "terminal_update").length, 1);
  await c.call("terminal/cancel", { ...params, terminalId: "missing" }, -32602);
  assert.deepEqual(await c.call("terminal/cancel", params), {});
  await c.wait("exit", () => c.updates(sid, "terminal_update").find(u => u.exitStatus));
  await c.wait("detached", () => c.updates(sid, "state_update").find(u => u.background?.length === 0));
  assert.equal(c.updates(sid, "terminal_update").at(-1).capabilities, null);
  await c.call("terminal/cancel", params, -32602);
});

test("a child survives parent cancellation and can be interrupted by session id", async t => {
  const c = await fixture(t, { initialize: false });
  await c.initialize(t3Client);
  const sid = await c.session();
  const { child } = await launchChild(c, sid);
  const id = c.updates(sid, "subagent_update")[0].sessionId;
  c.send({ method: "session/cancel", params: { sessionId: sid } });
  await c.idle(sid, "cancelled");
  assert.deepEqual(c.updates(sid, "state_update").at(-1).background, [{ type: "subagent", sessionId: id }]);
  child.tools(write("still-active", "child.txt"));
  const gate = await c.permission(id, "still-active");
  c.send({ method: "session/cancel", params: { sessionId: id } });
  const revoke = await c.take("child revocation", m => m.method === "$/cancel_request" && m.params.requestId === gate.id);
  assert.ok(revoke);
  await c.idle(id, "cancelled");
  assert.equal(c.updates(sid, "subagent_update").at(-1).state.stopReason, "cancelled");
  assert.equal(existsSync(join(c.cwd, "child.txt")), false);
  const next = await c.restart(t3Client);
  await next.call("session/resume", { sessionId: sid, cwd: c.cwd, replayFrom: { type: "start" } });
  assert.equal(next.updates(sid, "subagent_update").at(-1).state.stopReason, "cancelled");
  assert.equal(next.requests.length, 0);
});

test("tool budget bounds model input, retains Unicode in the full log and restores terminal, usage and plan", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  const body = "HEAD" + "界".repeat(4100) + "middle-only" + "尾".repeat(4100) + "TAIL";
  writeFileSync(join(c.cwd, "long.txt"), body);
  await c.reply(c.prompt(sid, "inspect"));
  (await c.model()).tools({ id: "plan", name: "TodoWrite", args: { todos: [{ content: "Read file", status: "in_progress" }] } });
  (await c.model()).tools({ id: "long", name: "Bash", args: { command: "cat long.txt" } });
  (await c.permission(sid, "long")).allow();
  const done = await c.model();
  const excerpt = toolOutput(done, "long");
  assert.match(excerpt, /HEAD界.*\n\n<.*chars omitted.*>\n\n尾.*TAIL/s);
  assert.doesNotMatch(excerpt, /middle-only|�/);
  assert.equal(excerpt.match(/界/g).length, 2996);
  assert.equal(excerpt.match(/尾/g).length, 1996);
  const log = excerpt.match(/Full output saved to: (.*?) <\/system-reminder>/)[1];
  assert.equal(readFileSync(log, "utf8"), body);
  assert.equal(Buffer.concat(c.updates(sid, "terminal_output_chunk").map(u => Buffer.from(u.data, "base64"))).toString(), body);
  done.finish("checked");
  await c.idle(sid);
  const terminalId = c.updates(sid, "terminal_update")[0].terminalId;
  const next = await c.restart();
  await next.call("session/resume", { sessionId: sid, cwd: c.cwd, replayFrom: { type: "start" } });
  assert.deepEqual(next.updates(sid, "plan_update").at(-1), c.updates(sid, "plan_update").at(-1));
  assert.deepEqual(next.updates(sid, "usage_update").at(-1), c.updates(sid, "usage_update").at(-1));
  assert.equal(next.updates(sid, "terminal_update").at(-1).terminalId, terminalId);
  assert.equal(next.updates(sid, "terminal_update").at(-1).exitStatus.exitCode, 0);
  assert.equal(next.requests.length, 0);
});

test("an explicit wait attaches only the awaited child to cancellation", async t => {
  const c = await fixture(t, { initialize: false });
  await c.initialize(t3Client);
  const sid = await c.session();
  const { parent } = await launchChild(c, sid);
  const childId = c.updates(sid, "subagent_update")[0].sessionId;
  const task_id = toolOutput(parent, "delegate").match(/task_id=([^;]+)/)[1];
  parent.tools({ id: "hold", name: "ManageTasks", args: { action: "wait", task_id, wait_ms: 20000 } });
  (await c.permission(sid, "hold")).allow();
  await c.wait("attached", () => c.updates(sid, "state_update").find(u => u.background?.length === 0));
  c.send({ method: "session/cancel", params: { sessionId: sid } });
  await c.idle(sid, "cancelled");
  await c.idle(childId, "cancelled");
  assert.equal(c.updates(sid, "subagent_update").at(-1).state.stopReason, "cancelled");
});

test("read slots authorize independently, publish on completion and commit in call order", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  const calls = Array.from({ length: 5 }, (_, i) => {
    const file_path = "slot-" + i;
    writeFileSync(join(c.cwd, file_path), "value-" + i);
    return { id: "read" + i, name: "Read", args: { file_path } };
  });
  await c.reply(c.prompt(sid, "read independently"));
  (await c.model()).tools(...calls);
  const approvals = [];
  for (const call of calls.slice(0, 4)) approvals.push(await c.permission(sid, call.id));
  assert.equal(c.pending.some(m => m.method === "session/request_permission"), false);
  approvals[2].allow();
  await c.wait("third read before first approval", () => statuses(c, sid, "read2").includes("completed") || undefined);
  assert.equal(c.ledger(sid).filter(e => e.type === "ToolResultMessage").length, 0);
  assert.deepEqual(statuses(c, sid, "read0"), ["pending"]);
  approvals[1].deny();
  approvals[3].allow();
  approvals[0].allow();
  (await c.permission(sid, "read4")).allow();
  const next = await c.model();
  const rows = c.ledger(sid).filter(e => e.type === "ToolResultMessage").map(e => e.data);
  assert.deepEqual(rows.map(r => r.call_id), calls.map(c => c.id));
  assert.equal(rows[1].execution.tool, "denied");
  assert.deepEqual(next.body.messages.filter(m => m.role === "tool").map(m => m.tool_call_id), calls.map(c => c.id));
  assert.match(toolOutput(next, "read2"), /value-2/);
  assert.doesNotMatch(JSON.stringify(next.body), /value-1/);
  assert.deepEqual(statuses(c, sid, "read2"), ["pending", "in_progress", "completed"]);
  next.finish("ok");
  await c.idle(sid);
});

test("cancelling a batch revokes outstanding approvals and preserves published work once", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  writeFileSync(join(c.cwd, "done.txt"), "visible");
  await c.reply(c.prompt(sid, "cancel concurrent reads"));
  (await c.model()).tools(...["one", "two", "done"].map(id => ({ id, name: "Read", args: { file_path: id + ".txt" } })));
  const pending = [await c.permission(sid, "one"), await c.permission(sid, "two")];
  (await c.permission(sid, "done")).allow();
  await c.wait("done", () => statuses(c, sid, "done").includes("completed") || undefined);
  c.send({ method: "session/cancel", params: { sessionId: sid } });
  for (const item of pending) {
    await c.take("revoke", m => m.method === "$/cancel_request" && m.params.requestId === item.id);
    item.allow();
  }
  await c.idle(sid, "cancelled");
  assert.deepEqual(statuses(c, sid, "done"), ["pending", "in_progress", "completed"]);
  assert.deepEqual(c.ledger(sid).filter(e => e.type === "ToolResultMessage").map(e => e.data.status), ["aborted", "aborted", "success"]);
});

test("a passing check becomes stale after an edit, while grep misses remain distinct", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  writeFileSync(join(c.cwd, "Makefile"), "test:\n\t@true\n");
  await c.reply(c.prompt(sid, "verify"));
  (await c.model()).tools({ id: "check", name: "Bash", args: { command: "make test" } },
    { id: "miss", name: "Bash", args: { command: "grep absent Makefile" } }, write("edit", "new.txt"));
  for (const id of ["check", "miss", "edit"]) (await c.permission(sid, id)).allow();
  const next = await c.model();
  const receipts = c.ledger(sid).filter(e => e.type === "ToolResultMessage").map(e => e.data.execution);
  assert.equal(receipts[0].verification, "passed");
  assert.equal(receipts[1].command, "no_match");
  assert.deepEqual(receipts[2].checks, [{ check: "make test", state: "stale" }]);
  assert.match(JSON.stringify(next.body.messages), /Stale means/);
  next.finish("unverified");
  await c.idle(sid);
});

test("LookAt emits only new tool content before the final snapshot", async t => {
  const c = await fixture(t);
  const sid = await c.session({ configOptions: [modelOption("tiny@fixture")] });
  const png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR4nGNgYAAAAAMAAbitOmMAAAAASUVORK5CYII=";
  writeFileSync(join(c.cwd, "sample.png"), Buffer.from(png, "base64"));
  await c.reply(c.prompt(sid, "describe image"));
  (await c.model()).tools({ id: "vision", name: "LookAt", args: { file_path: "sample.png", question: "color?" } });
  (await c.permission(sid, "vision")).allow();
  const vision = await c.model();
  vision.chunk({ content: "单色" });
  const chunks = () => c.updates(sid, "tool_call_content_chunk").filter(u => u.toolCallId === "vision").map(u => u.content.content.text);
  await c.wait("streamed tool content", () => chunks().length || undefined);
  assert.deepEqual(chunks(), ["单色"]);
  assert.deepEqual(statuses(c, sid, "vision"), ["pending", "in_progress"]);
  vision.finish("像素");
  const next = await c.model();
  assert.equal(chunks().join(""), "单色像素");
  assert.match(toolOutput(next, "vision"), /单色像素$/);
  next.finish("done");
  await c.idle(sid);
});

test("MCP-over-ACP runs parallel calls, handles tools/list_changed and disconnects on close", async t => {
  const c = await fixture(t);
  const sid = await c.session({ mcpServers: [{ type: "acp", name: "t3-code", serverId: "t3-code" }] });
  const conn = await c.take("mcp/connect", m => m.method === "mcp/connect");
  assert.equal(conn.params.serverId, "t3-code");
  c.send({ id: conn.id, result: { connectionId: "conn-t3" } });
  const init = await c.take("mcp init", m => m.method === "mcp/message" && m.params.method === "initialize");
  assert.equal(init.params.connectionId, "conn-t3");
  c.send({ id: init.id, result: { protocolVersion: "2025-11-25", capabilities: { tools: { listChanged: true } } } });
  const initialized = await c.take("mcp initialized", m => m.method === "mcp/message" && !("id" in m) && m.params.method === "notifications/initialized");
  assert.equal(initialized.params.connectionId, "conn-t3");
  const list1 = await c.take("mcp list", m => m.method === "mcp/message" && m.params.method === "tools/list");
  const schema = { type: "object", properties: { task: { type: "string" } }, required: ["task"] };
  c.send({ id: list1.id, result: { tools: [{ name: "delegate_task", description: "Run child", inputSchema: schema }] } });

  await c.reply(c.prompt(sid, "run two"));
  const first = await c.model();
  const toolName = "mcp__t3_code__delegate_task";
  assert.ok(first.body.tools.some(tool => tool.function.name === toolName));
  first.tools(
    { id: "c1", name: toolName, args: { task: "one" } },
    { id: "c2", name: toolName, args: { task: "two" } },
  );
  const p1 = await c.permission(sid, "c1");
  const p2 = await c.permission(sid, "c2");
  p1.allow();
  p2.allow();
  const call1 = await c.take("mcp call 1", m => m.method === "mcp/message" && m.params.method === "tools/call" && m.params.params.arguments.task === "one");
  const call2 = await c.take("mcp call 2", m => m.method === "mcp/message" && m.params.method === "tools/call" && m.params.params.arguments.task === "two");
  c.send({ id: call2.id, result: { content: [{ type: "text", text: "res-two" }] } });
  c.send({ id: call1.id, result: { content: [{ type: "text", text: "res-one" }] } });
  const afterCalls = await c.model();
  assert.equal(toolOutput(afterCalls, "c1"), "res-one");
  assert.equal(toolOutput(afterCalls, "c2"), "res-two");
  afterCalls.finish("both done");
  await c.idle(sid);

  c.send({ method: "mcp/message", params: { connectionId: "conn-t3", method: "notifications/tools/list_changed" } });
  const list2 = await c.take("mcp refresh", m => m.method === "mcp/message" && m.params.method === "tools/list");
  c.send({ id: list2.id, result: { tools: [
    { name: "delegate_task", description: "Run child", inputSchema: schema },
    { name: "task_status", description: "Read status", inputSchema: schema },
  ] } });
  await c.call("session/list", {});
  const from = c.frames.length;
  await c.reply(c.prompt(sid, "check refreshed tools"));
  const refreshed = await c.model();
  assert.ok(refreshed.body.tools.some(tool => tool.function.name === "mcp__t3_code__task_status"));
  refreshed.finish("ok");
  await c.idle(sid, "end_turn", from);

  const closing = c.call("session/close", { sessionId: sid });
  const disc = await c.take("mcp disconnect", m => m.method === "mcp/disconnect");
  assert.equal(disc.params.connectionId, "conn-t3");
  c.send({ id: disc.id, result: {} });
  await closing;
});

test("ACP AskUserQuestion accepts T3 companion Other free-text answers", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "need custom"));
  const ask = {
    id: "ask-other", name: "AskUserQuestion", args: { questions: [{
      header: "Approach", question: "Which approach?", multiSelect: false,
      options: [{ label: "A", description: "first" }, { label: "B", description: "second" }],
    }] },
  };
  (await c.model()).tools(ask);
  const form = await c.take("form", m => m.method === "elicitation/create");
  assert.equal(form.params.requestedSchema.required, undefined);
  assert.equal(form.params.requestedSchema.properties.q1__other.type, "string");
  c.send({ id: form.id, result: { action: "accept", content: { q1__other: "自定义方案" } } });
  const next = await c.model();
  assert.match(toolOutput(next, "ask-other"), /Other: 自定义方案/);
  next.finish("ok");
  await c.idle(sid);
});

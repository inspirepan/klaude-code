import assert from "node:assert/strict";
import { chmodSync, mkdirSync, readFileSync, renameSync, statSync, symlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fixture, modelOption } from "./harness.mjs";

test("CLI messages keep their sender and ID across live delivery and replay", async (t) => {
  const c = await fixture(t);
  const sessionId = await c.session();
  const send = () => c.cli("send", sessionId, "外部消息", "--message-id", "peer-1", "--from", "external");
  const receipt = await send();
  assert.equal(receipt.accepted, true);
  const model = await c.model();
  assert.match(JSON.stringify(model.body.messages.at(-1)), /source=peer_message/);
  const pending = await c.cli("brief", sessionId);
  assert.equal(pending.state, "working");
  model.finish("received");
  await c.idle(sessionId);
  assert.deepEqual(await send(), receipt);
  const live = c.updates(sessionId, "session_message");
  assert.deepEqual(live, [{
    sessionUpdate: "session_message", recipientSessionId: sessionId, messageId: "peer-1",
    content: [{ type: "text", text: "外部消息" }],
  }]);
  assert.deepEqual(c.updates(sessionId, "user_message"), []);
  const next = await c.restart();
  await next.call("session/resume", { sessionId, cwd: c.cwd, replayFrom: { type: "start" } });
  assert.deepEqual(next.updates(sessionId, "session_message"), live);
  assert.deepEqual(next.updates(sessionId, "user_message"), []);
  assert.doesNotMatch(JSON.stringify(next.frames), /source=peer_message/);
});

test("T3 registry renders live peer notices and never replays them as commands", async (t) => {
  const c = await fixture(t, { initialize: false });
  await c.initialize({ name: "t3-code", version: "0.0.0" });
  const sessionId = await c.session();
  await c.cli("send", sessionId, "action item", "--message-id", "external");
  (await c.model()).finish("done");
  await c.idle(sessionId);
  assert.deepEqual(c.updates(sessionId, "session_message"), []);
  assert.deepEqual(c.updates(sessionId, "notice").filter(n => n.title === "Peer message"), [
    { sessionUpdate: "notice", title: "Peer message", severity: "info", description: "action item" },
  ]);
  const cursor = c.frames.length;
  await c.call("session/resume", { sessionId, cwd: c.cwd, replayFrom: { type: "start" } });
  assert.deepEqual(c.updates(sessionId, "notice", cursor), []);
  assert.deepEqual(c.updates(sessionId, "user_message", cursor), []);
  assert.equal(c.updates(sessionId, "session_message", cursor)[0].messageId, "external");
});

test("replaying a length continuation keeps only the actual submissions, even with identical text", async (t) => {
  const c = await fixture(t);
  const sessionId = await c.session();
  await c.reply(c.prompt(sessionId, "begin"));
  (await c.model()).finish("first", "length");
  const continuation = await c.model();
  const content = continuation.body.messages.at(-1).content;
  const reminder = typeof content === "string" ? content : content[0].text;
  assert.match(reminder, /output token limit/);
  continuation.finish("second");
  await c.idle(sessionId);
  const cursor = c.frames.length;
  await c.reply(c.prompt(sessionId, reminder));
  (await c.model()).finish("third");
  await c.idle(sessionId, "end_turn", cursor);
  const live = c.updates(sessionId, "user_message");
  assert.deepEqual(live.map(m => m.content[0].text), ["begin", reminder]);
  const next = await c.restart();
  await next.call("session/resume", { sessionId, cwd: c.cwd, replayFrom: { type: "start" } });
  assert.deepEqual(next.updates(sessionId, "user_message"), live);
  assert.deepEqual(next.updates(sessionId, "agent_message").map(m => m.content[0].text), ["first", "second", "third"]);
});

test("local commands replay as commands and results without leaking instructions or executing again", async t => {
  const c = await fixture(t);
  const sessionId = await c.session();
  const log = c.sessionPath(sessionId, "events.jsonl");
  await c.call("session/close", { sessionId });
  const line = (id, command, output) => JSON.stringify({
    type: "UserMessage", data: {
      role: "user", source: "bash_mode", id,
      parts: [{ type: "text", text: "<local-command-caveat>internal</local-command-caveat>\n" +
        `<bash-input>${command}</bash-input>\n<bash-stdout>${output}</bash-stdout>` }],
    },
  }) + "\n";
  const rows = line("local-1", "echo &lt;x&gt; &amp;&amp; touch rerun", "&lt;x&gt; &amp; &amp;lt;\n")
    + line("local-2", "exit 3", "Command exited with code 3\nfail")
    + line("local-3", "sleep 30", "(command cancelled)");
  writeFileSync(log, rows);
  const next = await c.restart();
  await next.call("session/resume", { sessionId, cwd: c.cwd, replayFrom: { type: "start" } });
  assert.deepEqual(next.updates(sessionId, "user_message").map(m => [m.messageId, m.content[0].text]), [
    ["local-1", "!echo <x> && touch rerun"], ["local-2", "!exit 3"], ["local-3", "!sleep 30"],
  ]);
  assert.doesNotMatch(JSON.stringify(next.frames), /local-command-caveat|bash-stdout/);
  const results = next.updates(sessionId, "tool_call_update");
  assert.deepEqual(results.map(m => m.status), ["completed", "failed", "cancelled"]);
  assert.equal(results[0].content[0].content.text, "<x> & &lt;\n");
  assert.match(results[1].content[0].content.text, /code 3\nfail/);
  assert.equal(readFileSync(log, "utf8"), rows);
  assert.equal(statSync(join(c.cwd, "rerun"), { throwIfNoEntry: false }), undefined);
});

test("rejected session changes preserve the active stream and can be retried", async (t) => {
  if (process.getuid?.() === 0) return t.skip("Root bypasses read-only directories");
  const c = await fixture(t);
  const sessionId = await c.session();
  await c.reply(c.prompt(sessionId, "first"));
  const active = await c.model();
  const dir = c.sessionPath(sessionId);
  const metadata = () => readFileSync(c.sessionPath(sessionId, "meta.json"), "utf8");
  const before = metadata();
  const mode = statSync(dir).mode;
  const title = { sessionId, title: "Recovered" };
  const option = modelOption("tiny@fixture");
  const resume = { sessionId, cwd: c.cwd, configOptions: [option] };
  chmodSync(dir, mode & ~0o222);
  try {
    for (const error of [
      await c.call("session/set_title", title, -32603),
      await c.call("session/set_config_option", { sessionId, ...option }, -32603),
      await c.call("session/resume", resume, -32603),
      await c.reply(c.prompt(sessionId, "retry me", "same-key"), -32603),
    ]) assert.match(error.message, /Permission denied/);
    assert.equal(metadata(), before);
    assert.equal(active.response.closed, false);
    assert.equal(c.updates(sessionId, "state_update").at(-1).state, "running");
    assert.equal(c.updates(sessionId, "session_info_update").length, 0);
  } finally {
    chmodSync(dir, mode);
  }
  active.finish("still working");
  await c.idle(sessionId);
  await c.call("session/set_title", title);
  await c.call("session/set_config_option", { sessionId, ...option });
  assert.equal(JSON.parse(metadata()).title, title.title);
  const mark = c.frames.length;
  const accepted = await c.reply(c.prompt(sessionId, "retry me", "same-key"));
  assert.deepEqual(await c.reply(c.prompt(sessionId, "retry me", "same-key")), accepted);
  const next = await c.model();
  assert.equal(next.body.model, "offline-tiny");
  assert.equal(c.updates(sessionId, "user_message", mark).length, 1);
  next.finish("recovered");
  await c.idle(sessionId, "end_turn", mark);
});

test("resuming mid-stream restores the current title and visible chunks under their original IDs", async (t) => {
  const c = await fixture(t);
  const sessionId = await c.session();
  await c.call("session/set_title", { sessionId, title: "离线对话" });
  await c.reply(c.prompt(sessionId, "start"));
  const stream = await c.model();
  stream.chunk({ reasoning_content: "提示" });
  stream.chunk({ content: "上" });
  const start = await c.wait("first delta", () => c.updates(sessionId, "agent_message_chunk")[0]);
  const thought = c.updates(sessionId, "agent_thought_chunk")[0];
  const cursor = c.frames.length;
  await c.call("session/resume", { sessionId, cwd: c.cwd, replayFrom: { type: "start" } });
  const replay = c.updates(sessionId, undefined, cursor);
  stream.finish("下");
  await c.idle(sessionId);
  const content = c.updates(sessionId, "agent_message_chunk", cursor);
  assert.deepEqual(content.map(m => [m.messageId, m.content.text]), [[start.messageId, "下"]]);
  const last = replay.findIndex(m => m.sessionUpdate === "replay_complete");
  assert.deepEqual(replay.slice(0, last).filter(m => m.sessionUpdate.startsWith("agent_")), [
    { sessionUpdate: "agent_thought", messageId: thought.messageId, content: [thought.content] },
    { sessionUpdate: "agent_message", messageId: start.messageId, content: [start.content] },
  ]);
  assert.equal(replay[last + 1].sessionUpdate, "session_info_update");
  assert.equal(replay[last + 1].title, "离线对话");
  assert.equal(replay.at(-1).state, "running");
});

test("an inactive session can be renamed without resuming or replaying it", async t => {
  let c = await fixture(t);
  const sessionId = await c.session();
  await c.reply(c.prompt(sessionId, "saved conversation"));
  (await c.model()).finish("saved reply");
  await c.idle(sessionId);
  const before = c.ledger(sessionId);
  await c.call("session/close", { sessionId });
  c = await c.restart();
  const rename = (title, error) => c.call("session/set_title", { sessionId, title }, error);
  const start = c.frames.length;
  assert.deepEqual(await rename("   离线\n\t标题   "), { title: "离线 标题" });
  await rename("   \t\n ", -32602);
  await rename(null, -32602);
  assert.equal((await c.call("session/list", {})).sessions[0].title, "离线 标题");
  assert.ok(!c.frames.slice(start).some(frame => frame.method === "session/update"));
  assert.deepEqual((await c.reply(c.prompt(sessionId, "still inactive"), -32002)).data, { sessionId });
  assert.deepEqual(c.ledger(sessionId), before);
  await c.call("session/resume", { sessionId, cwd: c.cwd });
  await rename("  ", -32602);
  assert.deepEqual(c.updates(sessionId, "session_info_update").map(u => u.title), ["离线 标题"]);
  assert.deepEqual(await rename("新的标题"), { title: "新的标题" });
  assert.equal(c.updates(sessionId, "session_info_update").at(-1).title, "新的标题");
  c = await c.restart();
  assert.equal((await c.call("session/list", {})).sessions[0].title, "新的标题");
});

test("session errors identify the requested session and never resolve a prefix", async t => {
  const c = await fixture(t);
  const id = await c.session();
  const sessionId = id.slice(0, 8);
  for (const [method, params] of [
    ["session/set_title", { title: "wrong" }],
    ["session/set_config_option", modelOption("tiny@fixture")],
    ["session/resume", { cwd: c.cwd }],
    ["session/options", { cwd: c.cwd }],
  ]) {
    const error = await c.call(method, { sessionId, ...params }, -32002);
    assert.deepEqual(error.data, { sessionId });
  }
  const { sessions } = await c.call("session/list", {});
  assert.equal(sessions.length, 1);
  assert.ok(!sessions[0].title);
});

test("session/list paginates recent activity across canonical workspace paths", async t => {
  const c = await fixture(t);
  const alias = join(c.cwd, "alias");
  symlinkSync(c.cwd, alias);
  const sessions = Array.from({ length: 53 }, (_, i) => ({
    id: "test-" + (i * 19 % 53), work_dir: c.cwd, updated_at: 1700000000 - i,
  }));
  for (const row of [
    ...sessions,
    { ...sessions[0], id: "archived", archived: true },
    { ...sessions[0], id: "child", parent_session_id: sessions[0].id },
    { ...sessions[0], id: "deleted", deleted_at: 1700000001 },
  ]) {
    mkdirSync(c.sessionPath(row.id), { recursive: true });
    writeFileSync(c.sessionPath(row.id, "meta.json"), JSON.stringify(row));
  }
  const page = await c.call("session/list", { cwd: c.cwd });
  assert.equal(typeof page.nextCursor, "string");
  assert.deepEqual(page.sessions.map(s => s.sessionId), sessions.slice(0, 50).map(row => row.id));
  const tail = await c.call("session/list", { cwd: alias, cursor: page.nextCursor });
  assert.deepEqual(tail.sessions.map(s => s.sessionId), sessions.slice(50).map(row => row.id));
  assert.ok(!tail.nextCursor);
  for (const sessionId of ["deleted", "child"]) {
    for (const method of ["session/options", "session/resume", "session/set_title"]) {
      const params = method === "session/set_title" ? { title: "private" } : { cwd: c.cwd };
      const error = await c.call(method, { ...params, sessionId }, -32002);
      assert.deepEqual(error.data, { sessionId });
    }
  }
  assert.ok(!c.frames.some(frame => frame.method === "session/update"));
  for (const params of [{ cwd: "" }, { cwd: 5 }, { cursor: 0 }, { cwd: "./" }]) {
    await c.call("session/list", params, -32602);
  }
});

test("session index tracks external edits, rebuilds and tolerates an unavailable database", async t => {
  const c = await fixture(t);
  const sid = "indexed";
  const path = c.sessionPath(sid, "meta.json");
  const db = join(c.configPath, "..", "index.db");
  mkdirSync(c.sessionPath(sid), { recursive: true });
  const write = fields => writeFileSync(path, JSON.stringify({
    id: sid, work_dir: c.cwd, updated_at: 123, file_tracker: { secret: "private-tracker" },
    user_messages: ["first", "private-previous-input"], api_key: "private-credential", ...fields,
  }));
  const list = async () => (await c.call("session/list", { cwd: c.cwd })).sessions;
  write({ title: "before" });
  assert.equal((await list())[0].title, "before");
  assert.equal(statSync(db).mode & 0o777, 0o600);
  for (const marker of ["private-tracker", "private-previous-input", "private-credential"]) {
    assert(!readFileSync(db).includes(marker));
  }
  write({ title: "after" });
  assert.equal((await list())[0].title, "after");
  renameSync(db, db + ".old");
  assert.equal((await list())[0].title, "after");
  assert.ok(statSync(db).size > 0);
  write({ deleted_at: 300 });
  assert.deepEqual(await list(), []);
  renameSync(db, db + ".rebuilt");
  writeFileSync(db, "invalid database");
  write({ title: "fallback" });
  assert.equal((await list())[0].title, "fallback");
  assert.equal(readFileSync(db, "utf8"), "invalid database");
});

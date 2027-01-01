import assert from "node:assert/strict";
import { readFileSync, writeFileSync } from "node:fs";
import { test } from "node:test";
import { fixture } from "./harness.mjs";

const messages = r => JSON.stringify(r.body.messages);
const receipt = (r, id) => r.body.messages.find(m => m.tool_call_id === id)?.content;
const posts = (r, id) => JSON.parse(receipt(r, id)).posts;
const post = (id, topic, title, body) => ({ id, name: "PostBoard", args: { topic, title, body } });
const read = (id, args = {}) => ({ id, name: "ReadBoard", args });

async function invoke(c, sid, stream, tool) {
  stream.tools(tool);
  (await c.permission(sid, tool.id)).allow();
  return c.model();
}

async function spawn(c, sid, stream, label) {
  const next = await invoke(c, sid, stream, {
    id: label, name: "Agent", args: { type: "general-purpose", name: label, description: label, prompt: "task-" + label }
  });
  const pair = [next, await c.model()];
  const parent = pair.find(r => receipt(r, label));
  assert.ok(parent);
  return [parent, pair.find(r => r !== parent)];
}

test("board titles reach a late teammate once, with isolated reads and no access from another root", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "root"));
  const posted = await invoke(c, sid, await c.model(), post("a", "api", "Gallery\ncontract", "private-detail"));
  assert.match(receipt(posted, "a"), /Posted #1/);
  const own = await invoke(c, sid, posted, read("own"));
  assert.deepEqual(posts(own, "own"), []);
  const [lead, child] = await spawn(c, sid, own, "client");
  assert.match(messages(child), /Team board: 1 unread.*#1 \[api\] Gallery contract/);
  assert.doesNotMatch(messages(child), /private-detail/);
  const missed = await invoke(c, sid, child, read("miss", { topic: "other" }));
  assert.deepEqual(posts(missed, "miss"), []);
  assert.equal(messages(missed).split("Team board:").length, 2);
  const opened = await invoke(c, sid, missed, read("open"));
  assert.equal(posts(opened, "open")[0].body, "private-detail");
  const again = await invoke(c, sid, opened, read("again", { id: 1 }));
  assert.equal(posts(again, "again")[0].sender, sid);
  const unrelated = await c.session();
  await c.reply(c.prompt(unrelated, "same directory"));
  const isolated = await c.model();
  assert.doesNotMatch(messages(isolated), /Gallery contract|private-detail/);
  const empty = await invoke(c, unrelated, isolated, read("other", { id: 1 }));
  assert.deepEqual(posts(empty, "other"), []);
  empty.finish("done");
  await c.idle(unrelated);
  again.finish("done");
  lead.finish("done");
});

test("ReadBoard accepts filled optional fields and only marks the requested ID read", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "root"));
  const first = await invoke(c, sid, await c.model(), post("a", "continuation", "Resume", "details-a"));
  const second = await invoke(c, sid, first, post("b", "preview", "Preview", "details-b"));
  const [lead, child] = await spawn(c, sid, second, "client");
  let stream = child;
  for (const [key, args] of [
    ["exact", { after: 0, id: 1, topic: "continuation" }],
    ["blank", { after: 0, id: 1, topic: "" }],
    ["conflict", { after: 0, id: 1, topic: "preview" }],
    ["unread", { after: 0, id: 1, topic: "unread" }],
    ["space", { after: 0, id: 1, topic: " " }],
    ["default", { after: 0, id: 1, topic: "default" }],
  ]) {
    stream = await invoke(c, sid, stream, read(key, args));
    assert.deepEqual(posts(stream, key).map(p => p.body), ["details-a"]);
  }
  const invalid = await invoke(c, sid, stream, read("bad", { id: -1 }));
  assert.match(receipt(invalid, "bad"), /non-negative/);
  const remaining = await invoke(c, sid, invalid, read("remaining", { id: 0, topic: " ", after: 0 }));
  assert.deepEqual(posts(remaining, "remaining").map(p => p.id), [2]);
  stream = remaining;
  for (const [key, topic, after] of [["match", "preview", 0], ["revisit", "preview", 1], ["empty", "", 0], ["padding", " ", 0]]) {
    stream = await invoke(c, sid, stream, read(key, { id: 2, topic, after }));
    assert.deepEqual(posts(stream, key).map(p => p.id), [2]);
  }
  stream.finish("done");
  lead.finish("done");
});

test("posting never wakes the lead and selective reads survive a restart", async t => {
  const c = await fixture(t, { initialize: false });
  await c.initialize({ name: "t3-code", version: "0.0.0" });
  const sid = await c.session();
  await c.reply(c.prompt(sid, "root"));
  const [lead, child] = await spawn(c, sid, await c.model(), "server");
  lead.finish("waiting");
  await c.idle(sid);
  const worker = c.updates(sid, "subagent_update")[0].sessionId;
  const first = await invoke(c, worker, child, post("a", "api", "API ready", "server-v2"));
  const second = await invoke(c, worker, first, post("b", "finding", "Check SQL", "migration-29"));
  assert.match(receipt(second, "b"), /Posted #2/);
  assert.equal(c.requests.length, 0);
  assert.doesNotMatch(JSON.stringify(c.updates(sid, "notice")), /API ready|Check SQL/);
  second.finish("finished");
  const notified = await c.model();
  assert.match(messages(notified), /Team board: 2 unread.*API ready.*Check SQL/);
  assert.doesNotMatch(messages(notified), /server-v2|migration-29/);
  const selected = await invoke(c, sid, notified, read("topic", { topic: "finding" }));
  assert.deepEqual(posts(selected, "topic").map(p => [p.author, p.body]), [["server", "migration-29"]]);
  assert.doesNotMatch(messages(selected), /server-v2/);
  selected.finish("done");
  await c.idle(sid);
  const next = await c.restart();
  await next.call("session/resume", { sessionId: sid, cwd: c.cwd });
  await next.reply(next.prompt(sid, "continue"));
  const resumed = await next.model();
  assert.match(messages(resumed), /Team board: 1 unread.*API ready/);
  const rest = await invoke(next, sid, resumed, read("rest"));
  assert.deepEqual(posts(rest, "rest").map(p => p.body), ["server-v2"]);
  const allRead = await invoke(next, sid, rest, read("check"));
  assert.deepEqual(posts(allRead, "check"), []);
  allRead.finish("done");
  await next.idle(sid);
});

test("invalid posts and unreadable storage cannot replace board data", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "validate"));
  const invalid = await invoke(c, sid, await c.model(), post("bad", "api", " ", "details"));
  assert.match(receipt(invalid, "bad"), /non-empty/);
  invalid.finish("done");
  await c.idle(sid);
  const path = c.sessionPath(sid, "team-board.json");
  writeFileSync(path, "[broken");
  const next = await c.restart();
  await next.call("session/resume", { sessionId: sid, cwd: c.cwd });
  await next.reply(next.prompt(sid, "resume"));
  const failed = await invoke(next, sid, await next.model(), post("fail", "api", "v2", "details"));
  assert.match(receipt(failed, "fail"), /Invalid team board/);
  assert.equal(readFileSync(path, "utf8"), "[broken");
  failed.finish("done");
  await next.idle(sid);
});

test("each reader gets a bounded page and only returned posts are marked read", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "start"));
  const stream = await c.model();
  stream.finish("ready");
  await c.idle(sid);
  const entries = Array.from({ length: 10 }, (_, i) => ({
    id: i + 1, sender: "another-member", author: "server", topic: "api", title: "Entry-" + (i + 1), body: "detail-" + (i + 1)
  }));
  writeFileSync(c.sessionPath(sid, "team-board.json"), JSON.stringify(entries));
  const next = await c.restart();
  await next.call("session/resume", { sessionId: sid, cwd: c.cwd });
  await next.reply(next.prompt(sid, "continue"));
  const notified = await next.model();
  assert.match(messages(notified), /Team board: 10 unread.*Entry-8/);
  assert.doesNotMatch(messages(notified), /Entry-9|detail-/);
  const first = await invoke(next, sid, notified, read("first", { topic: "api" }));
  const page = JSON.parse(receipt(first, "first"));
  assert.equal(page.posts.length, 8);
  assert.equal(page.next_after, 8);
  const [lead, child] = await spawn(next, sid, first, "second");
  assert.match(messages(child), /Team board: 10 unread/);
  const unread = await invoke(next, sid, lead, read("unread"));
  assert.deepEqual(posts(unread, "unread").map(p => p.id), [9, 10]);
  const tail = await invoke(next, sid, child, read("tail", { topic: "api", after: page.next_after }));
  assert.deepEqual(posts(tail, "tail").map(p => p.id), [9, 10]);
  assert.equal(JSON.parse(receipt(tail, "tail")).next_after, undefined);
  const earlier = await invoke(next, sid, tail, read("earlier"));
  assert.equal(posts(earlier, "earlier").length, 8);
  earlier.finish("done");
  unread.finish("done");
});

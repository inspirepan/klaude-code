import assert from "node:assert/strict";
import { writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fixture } from "./harness.mjs";

async function t3(t) {
  const c = await fixture(t, { initialize: false });
  await c.initialize({ name: "t3-code", version: "0.0.0" });
  return c;
}

const messages = r => JSON.stringify(r.body.messages);
const inputs = r => JSON.stringify(r.body.messages.filter(m => m.role === "user"));
const receipt = (r, id) => r.body.messages.find(m => m.tool_call_id === id)?.content;
const peer = (id, target, body, kind) => ({ id, name: "MessagePeer", args: { target, body, kind } });
const agent = label => ({ id: label, name: "Agent", args: { type: "general-purpose", description: label, prompt: "task-" + label } });

async function invoke(c, sid, stream, tool) {
  stream.tools(tool);
  (await c.permission(sid, tool.id)).allow();
}

test("quiet peer messages persist across restart and join the next normal request without a T3 notice", async t => {
  const c = await t3(t);
  const sender = await c.session();
  const recipient = await c.session();
  await c.reply(c.prompt(sender, "hello"));
  const first = await c.model();
  assert.deepEqual(first.body.tools.find(t => t.function.name === "MessagePeer").function.parameters.properties.kind.enum,
    ["info", "question", "blocker", "directive"]);
  await invoke(c, sender, first, peer("quiet", recipient, "schema-ready"));
  const sent = await c.model();
  assert.match(receipt(sent, "quiet"), /Accepted: true/);
  sent.finish("sent");
  await c.idle(sender);
  assert.equal(c.requests.length, 0);
  assert.equal(c.updates(recipient, "state_update").some(u => u.state === "running"), false);
  const next = await c.restart();
  await next.call("session/resume", { sessionId: recipient, cwd: c.cwd });
  await next.reply(next.prompt(recipient, "new input"));
  const joined = await next.model();
  assert.match(messages(joined), /schema-ready/);
  assert.match(messages(joined), /new input/);
  joined.finish("done");
  await next.idle(recipient);
  assert.equal(next.ledger(recipient).filter(x => x.data.peer_message?.kind === "info").length, 1);
  assert.equal(next.updates(recipient, "session_message").length, 0);
  assert.doesNotMatch(JSON.stringify(next.frames), /schema-ready/);
});

test("agent messages distinguish quiet facts, questions, blockers and verified parent directives", async t => {
  const c = await t3(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "root"));
  await invoke(c, sid, await c.model(), agent("gallery"));
  const pair = [await c.model(), await c.model()];
  const child = pair.find(r => inputs(r).includes("task-gallery"));
  const parent = pair.find(r => r !== child);
  const childId = c.updates(sid, "subagent_update")[0].sessionId;
  assert.match(messages(child), /parent \(lead\)/);
  assert.ok(messages(parent).includes(childId.slice(0, 8) + " gallery"));
  await invoke(c, sid, child, peer("no", "parent", "invalid-direction", "directive"));
  const rejected = await c.model();
  assert.match(receipt(rejected, "no"), /verified parent/);
  await invoke(c, sid, rejected, peer("fact", "parent", "quiet-fact", "info"));
  const informed = await c.model();
  parent.finish("ready");
  await c.idle(sid);
  assert.equal(c.requests.length, 0);
  await invoke(c, sid, informed, peer("ask", "parent", "which-schema", "question"));
  const awake = [await c.model(), await c.model()];
  const lead = awake.find(r => inputs(r).includes("source=peer_message"));
  const worker = awake.find(r => r !== lead);
  assert.match(messages(lead), /quiet-fact/);
  assert.match(messages(lead), /which-schema/);
  assert.deepEqual(c.updates(sid, "notice").filter(x => x.title.startsWith("Peer")).map(x => x.title), ["Peer question · gallery"]);
  await invoke(c, sid, lead, peer("assign", childId.slice(0, 8), "use-v2", "directive"));
  const pending = await c.model();
  assert.match(receipt(pending, "assign"), /Accepted: true/);
  await invoke(c, sid, worker, peer("stop", "parent", "needs-migration", "blocker"));
  const redirected = await c.model();
  assert.match(messages(redirected), /runtime-verified parent agent/);
  assert.match(messages(redirected), /use-v2/);
  pending.finish("prior");
  const result = await c.model();
  assert.match(messages(result), /needs-migration/);
  assert.ok(c.updates(sid, "notice").some(x => x.title === "Peer blocker · gallery"));
  redirected.finish("finished");
  result.finish("done");
});

test("a team learns sibling targets once and T3 groups reports delivered together", async t => {
  const c = await t3(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "coordinate"));
  const root = await c.model();
  const named = agent("gallery");
  named.args.name = "images";
  root.tools(named, agent("storage"));
  for (const id of ["gallery", "storage"]) (await c.permission(sid, id)).allow();
  const requests = [await c.model(), await c.model(), await c.model()];
  const main = requests.find(r => receipt(r, "gallery"));
  const gallery = requests.find(r => inputs(r).includes("task-gallery"));
  const storage = requests.find(r => inputs(r).includes("task-storage"));
  const short = c.updates(sid, "subagent_update").find(u => u.description === "gallery").sessionId.slice(0, 8);
  assert.ok(messages(storage).includes(short + " [images] gallery"));
  await invoke(c, sid, storage, peer("invalid", "images", "take over", "directive"));
  const blocked = await c.model();
  assert.match(receipt(blocked, "invalid"), /verified parent/);
  await invoke(c, sid, blocked, peer("share", "images", "new-contract", "info"));
  const next = await c.model();
  assert.match(receipt(next, "share"), /Accepted: true/);
  assert.equal(messages(next).split("Team changes").length, 2);
  await invoke(c, sid, gallery, peer("ack", "parent", "local-result", "info"));
  const updated = await c.model();
  assert.match(messages(updated), /new-contract/);
  next.finish("storage-result");
  updated.finish("gallery-result");
  await c.wait("both children", () => c.updates(sid, "subagent_update").filter(x => x.state.state === "idle").length === 2 || undefined);
  main.finish("collect");
  const reports = await c.model();
  assert.match(messages(reports), /storage-result/);
  assert.match(messages(reports), /gallery-result/);
  assert.ok(messages(reports).includes("- " + short));
  const notices = c.updates(sid, "notice").filter(x => x.title.startsWith("Subagent result"));
  assert.deepEqual(notices.map(x => x.title), ["Subagent results (2)"]);
  assert.match(notices[0].description, /storage-result/);
  assert.match(notices[0].description, /gallery-result/);
  assert.equal(c.ledger(sid).filter(x => x.data.source === "task_completion").length, 2);
  reports.finish("done");
});

for (const action of ["wait", "wait_any"]) test(`info leaves ${action} intact until a question arrives`, async t => {
  const c = await t3(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "start and wait"));
  await invoke(c, sid, await c.model(), agent("storage"));
  const pair = [await c.model(), await c.model()];
  const main = pair.find(r => receipt(r, "storage"));
  const worker = pair.find(r => r !== main);
  const task_id = receipt(main, "storage").match(/task_id=([^;]+)/)[1];
  await invoke(c, sid, main, { id: "wait", name: "ManageTasks", args: { action, task_id: action === "wait" ? task_id : undefined, wait_ms: 20000 } });
  await c.wait("waiting", () => c.updates(sid, "tool_call_update").find(u => u.toolCallId === "wait" && u.status === "in_progress"));
  await invoke(c, sid, worker, peer("update", "parent", "queued-info", "info"));
  const next = await c.model();
  assert.match(receipt(next, "update"), /Accepted: true/);
  assert.equal(c.ledger(sid).some(x => x.data.call_id === "wait"), false);
  await invoke(c, sid, next, peer("decision", "parent", "need-decision", "question"));
  const replies = [await c.model(), await c.model()];
  const awake = replies.find(r => receipt(r, "wait"));
  assert.match(receipt(awake, "wait"), /interrupted-wait; still-running/);
  assert.match(inputs(awake), /queued-info.*need-decision/);
  assert.equal(c.updates(sid, "notice").filter(n => n.title.startsWith("Peer")).length, 1);
  for (const reply of replies) reply.finish("done");
});

test("wait_any tracks an Agent and a foreground Bash handed off to the background", async t => {
  const c = await t3(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "work together"));
  await invoke(c, sid, await c.model(), agent("review"));
  const pair = [await c.model(), await c.model()];
  const main = pair.find(r => receipt(r, "review"));
  const worker = pair.find(r => r !== main);
  await invoke(c, sid, main, { id: "build", name: "Bash", args: {
    command: "while [ ! -f release ]; do sleep 0.02; done; printf build-result", wait_ms: 10, timeout_ms: 30000,
  } });
  const both = await c.model();
  assert.match(receipt(both, "build"), /running in background/);
  assert.match(messages(both), /agents=1, shells=1/);
  const wait = async (request, id) => {
    await invoke(c, sid, request, { id, name: "ManageTasks", args: { action: "wait_any" } });
    await c.wait(id, () => c.updates(sid, "tool_call_update").find(u => u.toolCallId === id && u.status === "in_progress"));
  };
  await wait(both, "first");
  await invoke(c, sid, worker, { id: "post", name: "PostBoard", args: { topic: "build", title: "Decision", body: "Use v2" } });
  const posted = await c.model();
  assert.ok(receipt(posted, "post"));
  assert.equal(c.ledger(sid).some(e => e.data.call_id === "first"), false);
  posted.finish("review-result");
  const reviewed = await c.model();
  assert.match(receipt(reviewed, "first"), /Task finished/);
  assert.match(inputs(reviewed), /review-result/);
  await wait(reviewed, "second");
  writeFileSync(join(c.cwd, "release"), "");
  const built = await c.model();
  assert.match(receipt(built, "second"), /Task finished/);
  assert.match(inputs(built), /build-result/);
  assert.equal(c.ledger(sid).filter(e => e.data.source === "task_completion").length, 2);
  assert.equal(c.updates(sid, "notice").some(n => n.title.startsWith("Background shell")), false);
  built.finish("done");
  await c.idle(sid);
});

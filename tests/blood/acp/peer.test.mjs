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
const agent = label => ({ id: label, name: "Agent", args: { type: "general-purpose", description: label, prompt: "task-" + label } });

async function invoke(c, sid, stream, tool) {
  stream.tools(tool);
  (await c.permission(sid, tool.id)).allow();
}

test("T3 announces sibling tasks independently and delivers their reports without duplicate notices", async t => {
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
  storage.finish("storage-result");
  gallery.finish("gallery-result");
  await c.wait("both children", () => c.updates(sid, "subagent_update").filter(x => x.state.state === "idle").length === 2 || undefined);
  main.finish("collect");
  const reports = await c.model();
  assert.match(messages(reports), /storage-result/);
  assert.match(messages(reports), /gallery-result/);
  const notices = c.updates(sid, "notice").filter(x => x.title.startsWith("Subagent result"));
  assert.deepEqual(notices, []);
  const launches = c.updates(sid, "subagent_update").filter(u => u.description && u.state.state === "running");
  assert.equal(launches.length, 2);
  const ids = launches.map(u => c.updates(u.sessionId, "session_message")[0].messageId);
  assert.equal(new Set(ids).size, 2);
  assert.equal(c.ledger(sid).filter(x => x.data.source === "task_completion").length, 2);
  reports.finish("done");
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
  worker.finish("review-result");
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

test("T3 receives a fresh delegation for a resumed child and for steering", async t => {
  const c = await t3(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "start"));
  await invoke(c, sid, await c.model(), agent("storage"));
  const pair = [await c.model(), await c.model()];
  const main = pair.find(r => receipt(r, "storage"));
  const worker = pair.find(r => r !== main);
  const task_id = receipt(main, "storage").match(/task_id=([^;]+)/)[1];
  const child = c.updates(sid, "subagent_update")[0].sessionId;
  const send = id => ({ id, name: "ManageTasks", args: { action: "send", task_id, message: id } });
  await invoke(c, sid, main, send("correction"));
  const after = await c.model();
  assert.match(receipt(after, "correction"), /Steered/);
  worker.finish("first");
  const steered = await c.model();
  assert.match(inputs(steered), /correction/);
  steered.finish("revised");
  await c.wait("child idle", () => c.updates(sid, "subagent_update").find(u => u.state.state === "idle"));
  await invoke(c, sid, after, send("followup"));
  const again = [await c.model(), await c.model()];
  const messages = c.updates(child, "session_message");
  assert.deepEqual(messages.map(m => m.content[0].text), ["task-storage", "correction", "followup"]);
  assert.equal(new Set(messages.map(m => m.messageId)).size, 3);
  assert.ok(messages.every(m => m.senderSessionId === sid && m.recipientSessionId === child));
  assert.equal(c.updates(sid, "subagent_update").filter(u => u.sessionId === child && u.description && u.state.state === "running").length, 2);
  for (const r of again) r.finish("done");
});

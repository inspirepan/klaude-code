import assert from "node:assert/strict";
import { once } from "node:events";
import { existsSync, readFileSync, readdirSync, watch, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fixture } from "../acp/harness.mjs";

async function bash(t, command) {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "run a foreground command"));
  (await c.model()).tools({ id: "exec", name: "Bash", args: { command } });
  (await c.permission(sid, "exec")).allow();
  return { c, sid };
}

function result(c, sid) {
  const calls = c.ledger(sid).filter(e => e.type === "ToolResultMessage" && e.data.call_id === "exec");
  assert.equal(calls.length, 1);
  return calls[0].data;
}

function assertReaped(c) {
  const pid = Number(readFileSync(join(c.cwd, "shell.pid"), "utf8"));
  assert.ok(Number.isSafeInteger(pid) && pid > 1);
  assert.throws(() => process.kill(pid, 0), { code: "ESRCH" });
}

async function waitForFile(c, name) {
  const watcher = watch(c.cwd);
  const signal = AbortSignal.timeout(4000);
  try {
    while (!existsSync(join(c.cwd, name))) await once(watcher, "change", { signal });
  } finally { watcher.close(); }
}

test("Bash is reaped before the model receives its result", async t => {
  const { c, sid } = await bash(t, 'echo "$$" > shell.pid; printf complete');
  const next = await c.model();
  assertReaped(c);
  assert.equal(result(c, sid).output_text, "complete");
  next.finish("done");
  await c.idle(sid);
});

test("a 2005-line Bash result points to one original log across ACP, disk and model", async t => {
  const { c, sid } = await bash(t, "awk 'BEGIN {for (i=1; i<=2005; i++) print i}'");
  const next = await c.model();
  next.finish("done");
  await c.idle(sid);
  const { output_text: text, status } = result(c, sid);
  assert.equal(status, "success");
  assert.equal(text.match(/Full output saved to/g)?.length, 1);
  assert.match(text, /1000\n\n<\.\.\.5 lines omitted\.\.\.>\n\n1006\n/);
  assert.match(text, /\n2005$/);
  const path = text.match(/Full output saved to: (.*?) <\/system-reminder>/)?.[1];
  const logs = c.sessionPath(sid, "tool_outputs");
  assert.deepEqual(readdirSync(logs).map(name => join(logs, name)), [path]);
  assert.equal(readFileSync(path, "utf8"), Array.from({ length: 2005 }, (_, i) => i + 1 + "\n").join(""));
  const message = next.body.messages.find(m => m.role === "tool" && m.tool_call_id === "exec");
  assert.ok(message.content.includes(text));
  assert.ok(c.updates(sid, "tool_call_update").some(u => JSON.stringify(u).includes(path)));
});

test("cancelling a running Bash command preserves both partial streams and the next turn", async t => {
  const { c, sid } = await bash(t, "printf '半条 🐰'; printf 'warning' >&2; echo $$ > shell.pid; touch ready; sleep 30");
  await waitForFile(c, "ready");
  c.send({ method: "session/cancel", params: { sessionId: sid } });
  await c.idle(sid, "cancelled");
  assertReaped(c);
  const { output_text: text, status } = result(c, sid);
  assert.equal(status, "aborted");
  assert.match(text, /\[stdout before interrupt\]\n半条 🐰/);
  assert.match(text, /\[stderr before interrupt\]\nwarning/);
  const start = c.frames.length;
  await c.reply(c.prompt(sid, "continue without retrying"));
  const next = await c.model();
  assert.equal(next.body.messages.filter(m => m.tool_call_id === "exec").length, 1);
  next.finish("continued");
  await c.idle(sid, "end_turn", start);
  assert.equal(result(c, sid).output_text, text);
});

test("a stopping shell releases other sessions and the next prompt waits for final output", async t => {
  const { c, sid } = await bash(t, `
    trap 'touch stopping; while [ ! -f release ]; do sleep 0.01; done; printf cleaned; exit 0' TERM
    echo $$ > shell.pid
    touch ready
    sleep 30
  `);
  const other = await c.session();
  await waitForFile(c, "ready");
  const start = c.frames.length;
  c.send({ method: "session/cancel", params: { sessionId: sid } });
  const follow = c.prompt(sid, "submitted after cancellation");
  await waitForFile(c, "stopping");
  await c.reply(c.prompt(other, "unrelated turn"));
  const request = await c.model();
  assert.match(JSON.stringify(request.body.messages), /unrelated turn/);
  request.finish("independent");
  await c.idle(other);
  assert.equal(c.updates(sid, "state_update", start).some(u => u.state === "idle"), false);
  assert.equal(c.frames.some(f => f.id === follow), false);
  writeFileSync(join(c.cwd, "release"), "");
  await c.idle(sid, "cancelled", start);
  assertReaped(c);
  await c.reply(follow);
  const next = await c.model();
  assert.match(next.body.messages.find(m => m.tool_call_id === "exec").content, /cleaned/);
  assert.match(JSON.stringify(next.body.messages), /submitted after cancellation/);
  const resumed = c.frames.length;
  next.finish("finished");
  await c.idle(sid, "end_turn", resumed);
  assert.equal(result(c, sid).status, "aborted");
});

test("closing the session during a cancellation finishes one tool result and reaps Bash", async t => {
  const { c, sid } = await bash(t, 'echo "$$" > shell.pid; touch ready; sleep 30');
  await waitForFile(c, "ready");
  const start = c.frames.length;
  c.send({ method: "session/cancel", params: { sessionId: sid } });
  await c.call("session/close", { sessionId: sid });
  assertReaped(c);
  assert.equal(result(c, sid).status, "aborted");
  assert.deepEqual(c.updates(sid, "state_update", start).filter(u => u.state === "idle").map(u => u.stopReason), ["cancelled"]);
});

for (const [name, action] of [["ManageShell", "wait"], ["ManageTasks", "wait"], ["ManageTasks", "wait_any"]]) {
  test(`steering ends ${name} ${action} without stopping the background shell`, async t => {
    const c = await fixture(t);
    const sid = await c.session();
    await c.reply(c.prompt(sid, "start in background and wait"));
    (await c.model()).tools({ id: "bg", name: "Bash", args: { command: "sleep 30", run_in_background: true } });
    (await c.permission(sid, "bg")).allow();
    const request = await c.model();
    const receipt = request.body.messages.find(m => m.tool_call_id === "bg").content;
    const task_id = receipt.match(/Shell task (\S+) is running/)?.[1];
    assert.ok(task_id, receipt);
    request.tools({ id: "wait", name, args: { action, task_id: action === "wait" ? task_id : undefined, wait_ms: 20000 } });
    (await c.permission(sid, "wait")).allow();
    await c.wait("waiting tool", () => c.updates(sid, "tool_call_update")
      .find(u => u.toolCallId === "wait" && u.status === "in_progress"));
    await c.reply(c.prompt(sid, "give me the current status"));
    const interrupted = await c.model();
    const answer = interrupted.body.messages.find(m => m.tool_call_id === "wait").content;
    assert.match(answer, /interrupted-wait; still-running/);
    assert.match(JSON.stringify(interrupted.body.messages), /give me the current status/);
    const reminders = c.ledger(sid).filter(e => e.type === "DeveloperMessage" &&
      e.data.parts[0].text.startsWith("Active background tasks"));
    assert.equal(reminders.length, 1);
    assert.ok(reminders[0].data.parts[0].text.includes(task_id));
    interrupted.tools({ id: "stop", name, args: { action: "stop", task_id } });
    (await c.permission(sid, "stop")).allow();
    (await c.model()).finish("stopped");
    await c.idle(sid);
  });
}

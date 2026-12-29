// Exercise approval, foreground capture, persistence and model continuation together.
import assert from "node:assert/strict";
import { existsSync, readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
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
  const { c, sid } = await bash(t, "printf '半条 🐰'; printf 'warning' >&2; touch ready; sleep 30");
  const ready = join(c.cwd, "ready");
  for (let i = 0; i < 200 && !existsSync(ready); ++i) await delay(10);
  assert.ok(existsSync(ready));
  c.send({ method: "session/cancel", params: { sessionId: sid } });
  await c.idle(sid, "cancelled");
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

for (const name of ["ManageShell", "ManageTasks"]) {
  test("steering ends " + name + " wait without stopping the background shell", async t => {
    const c = await fixture(t);
    const sid = await c.session();
    await c.reply(c.prompt(sid, "start in background and wait"));
    (await c.model()).tools({ id: "bg", name: "Bash", args: { command: "sleep 30", run_in_background: true } });
    (await c.permission(sid, "bg")).allow();
    const request = await c.model();
    const receipt = request.body.messages.find(m => m.tool_call_id === "bg").content;
    const task_id = receipt.match(/Shell task (\S+) is running/)?.[1];
    assert.ok(task_id, receipt);
    request.tools({ id: "wait", name, args: { action: "wait", task_id, wait_ms: 20000 } });
    (await c.permission(sid, "wait")).allow();
    await c.wait("waiting tool", () => c.updates(sid, "tool_call_update")
      .find(u => u.toolCallId === "wait" && u.status === "in_progress"));
    await c.reply(c.prompt(sid, "give me the current status"));
    const interrupted = await c.model();
    const answer = interrupted.body.messages.find(m => m.tool_call_id === "wait").content;
    assert.match(answer, /interrupted-wait; still-running/);
    assert.match(JSON.stringify(interrupted.body.messages), /give me the current status/);
    interrupted.tools({ id: "stop", name, args: { action: "stop", task_id } });
    (await c.permission(sid, "stop")).allow();
    (await c.model()).finish("stopped");
    await c.idle(sid);
  });
}

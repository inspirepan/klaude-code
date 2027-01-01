import assert from "node:assert/strict";
import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fixture } from "../acp/harness.mjs";

const reply = (stream, id) => stream.body.messages.find(m => m.tool_call_id === id)?.content;
const reports = (c, sid) => c.ledger(sid).filter(e => e.type === "UserMessage" && e.data.source === "task_completion");

async function invoke(c, sid, stream, id, name, args) {
  stream.tools({ id, name, args });
  (await c.permission(sid, id)).allow();
  return c.model();
}

async function start(t, command, background = true, before = "") {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "run"));
  const stream = await invoke(c, sid, await c.model(), "launch", "Bash", {
    command: background ? before + "while [ ! -f release ]; do sleep 0.02; done; " + command : command,
    description: "audit job", run_in_background: background, timeout_ms: 30000, wait_ms: 10000,
  });
  const task_id = reply(stream, "launch").match(/Shell task (\S+) is running/)?.[1];
  if (background) assert.ok(task_id);
  const release = async () => {
    writeFileSync(join(c.cwd, "release"), "");
    return c.wait("background exit", () => c.updates(sid, "terminal_update").find(u => u.exitStatus));
  };
  return { c, sid, stream, task_id, release };
}

test("Read pages a background shell via its task address and rejects it as an Agent", async t => {
  const { c, sid, stream, task_id, release } = await start(t, "printf abcdefgh");
  await release();
  const file_path = "task://" + task_id + "/output";
  const first = await invoke(c, sid, stream, "first", "Read", { file_path, limit: 4 });
  assert.match(reply(first, "first"), /abcd[\s\S]*next_offset=5/);
  const second = await invoke(c, sid, first, "second", "Read", { file_path, offset: 5 });
  assert.match(reply(second, "second"), /efgh/);
  const end = await invoke(c, sid, second, "wrong", "Read", { file_path: "agent://" + task_id });
  assert.match(reply(end, "wrong"), /No matching Agent/);
  end.finish("done");
  await c.idle(sid);
});

test("foreground Bash preserves the original log and the exit diagnostic beyond 16k", async t => {
  const { c, sid, stream } = await start(t, "awk 'BEGIN {printf \"HEAD%18000sTAIL\", \"x\"}'; printf diagnostic >&2; exit 7", false);
  const text = reply(stream, "launch");
  assert.match(text, /Command exited with code 7[\s\S]*HEAD[\s\S]*chars omitted[\s\S]*TAIL[\s\S]*diagnostic/);
  assert.ok(text.length < 9000);
  const path = text.match(/Full output saved to: (.*?) <\/system-reminder>/)[1];
  const log = readFileSync(path, "utf8");
  assert.ok(log.includes("diagnostic"));
  assert.equal(log.replace("diagnostic", ""), "HEAD" + " ".repeat(17999) + "xTAIL");
  stream.finish("done");
  await c.idle(sid);
});

test("a failed idle shell reports the tail once, keeps pages readable and survives resume", async t => {
  const { c, sid, stream, task_id, release } = await start(t, "awk 'BEGIN {printf \"start%12000s最后一行\", \"x\"}'; exit 7");
  stream.finish("started");
  await c.idle(sid);
  assert.equal((await release()).exitStatus.exitCode, 7);
  const notice = await c.wait("shell notice", () => c.updates(sid, "notice").find(u => u.title.includes(task_id)));
  assert.match(notice.title, /audit job: failed, exit 7/);
  assert.equal(c.requests.length, 0);
  const from = c.frames.length;
  await c.reply(c.prompt(sid, "check"));
  const next = await c.model();
  const events = reports(c, sid);
  assert.equal(events.length, 1);
  const report = events[0].data;
  assert.equal(report.task_response.truncated, true);
  assert.equal(report.task_response.delivery_id, null);
  const text = report.parts[0].text;
  assert.ok(text.includes(task_id) && text.length < 900);
  assert.match(text, /Status: failed[\s\S]*Exit code: 7[\s\S]*最后一行[\s\S]*ManageTasks/);
  assert.match(JSON.stringify(next.body.messages), /最后一行/);
  const page = await invoke(c, sid, next, "page", "ManageTasks", { action: "output", task_id });
  assert.match(reply(page, "page"), /start[\s\S]*next_offset=8192; truncated=true/);
  const last = await invoke(c, sid, page, "last", "ManageTasks", {
    action: "output", task_id, message: null, view: "result", status: null, offset: 8192, limit: 5000, wait_ms: 1000,
  });
  assert.match(reply(last, "last"), /最后一行/);
  last.finish("done");
  await c.idle(sid, "end_turn", from);
  const resumed = await c.restart();
  await resumed.call("session/resume", { sessionId: sid, cwd: resumed.cwd, mcpServers: [] });
  await resumed.reply(resumed.prompt(sid, "check again"));
  (await resumed.model()).finish("done");
  await resumed.idle(sid);
  assert.equal(reports(resumed, sid).length, 1);
});

for (const [name, action, limit, count] of [
  ["ManageTasks", "output", 4000, 0], ["ManageTasks", "output", 3, 1], ["ManageTasks", "wait", 2000, 0],
  ["ManageShell", "output", 4000, 0], ["ManageShell", "wait", 2000, 1],
]) {
  test(`${name} ${action} limit=${limit} receives ${count} shell callbacks`, async t => {
    const { c, sid, stream, task_id, release } = await start(t, "printf finished");
    await release();
    const next = await invoke(c, sid, stream, "inspect", name, {
      action, task_id, offset: 0, limit, wait_ms: 10000,
    });
    assert.match(reply(next, "inspect"), /Status: completed[\s\S]*Exit code: 0/);
    assert.equal(reports(c, sid).length, count);
    if (count) assert.match(reports(c, sid)[0].data.parts[0].text, /finished[\s\S]*Complete report/);
    else assert.match(reply(next, "inspect"), /finished/);
    const status = await invoke(c, sid, next, "state", "ManageTasks", {
      action: "wait", task_id, message: null, status: null, view: "status", offset: 0, limit: 300, wait_ms: 5,
    });
    assert.doesNotMatch(reply(status, "state"), /finished/);
    status.finish("done");
    await c.idle(sid);
    assert.equal(reports(c, sid).length, count);
  });
}

test("identical failures skip execution and approval, retain pairing and reset on the next turn", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "bad input"));
  const args = { action: "wait", task_id: "", offset: 0, limit: 2000, wait_ms: 10000 };
  const name = "ManageTasks";
  let r = await c.model();
  for (const id of ["first", "second"]) {
    r = await invoke(c, sid, r, id, name, args);
    assert.match(reply(r, id), /task_id is required/);
  }
  r.tools({ id: "skip", name, args });
  r = await c.model();
  assert.match(reply(r, "skip"), /Skipped ManageTasks/);
  r.tools({ id: "halt", name, args });
  await c.idle(sid, "error");
  assert.deepEqual(c.ledger(sid).filter(e => e.type === "ToolResultMessage").map(e => e.data.call_id),
    ["first", "second", "skip", "halt"]);
  const from = c.frames.length;
  await c.reply(c.prompt(sid, "try again"));
  r = await invoke(c, sid, await c.model(), "retry", name, args);
  assert.match(reply(r, "retry"), /task_id is required/);
  r.finish("done");
  await c.idle(sid, "end_turn", from);
});

test("a live read preserves completion and new shell evidence resets repeated failures", async t => {
  const { c, sid, stream, task_id, release } = await start(t, "printf evidence");
  let r = await invoke(c, sid, stream, "live", "ManageTasks", {
    action: "output", task_id, offset: 0, limit: 5000, wait_ms: 1000,
  });
  assert.match(reply(r, "live"), /running/);
  assert.equal(reports(c, sid).length, 0);
  const name = "ManageTasks";
  const args = { action: "output", task_id: "unknown" };
  for (const id of ["one", "two"]) {
    r = await invoke(c, sid, r, id, name, args);
    assert.match(reply(r, id), /Task not found/);
  }
  await release();
  r.tools({ id: "blocked", name, args });
  r = await c.model();
  assert.match(reply(r, "blocked"), /Skipped ManageTasks/);
  assert.equal(reports(c, sid).length, 1);
  assert.match(reports(c, sid)[0].data.parts[0].text, /evidence/);
  r = await invoke(c, sid, r, "after-report", name, args);
  assert.match(reply(r, "after-report"), /Task not found/);
  r = await invoke(c, sid, r, "corrected", name, {
    action: "list", task_id: null, message: null, view: "result", status: "completed", offset: 0, limit: 20, wait_ms: 1000,
  });
  assert.ok(reply(r, "corrected").includes(task_id));
  assert.doesNotMatch(reply(r, "corrected"), /evidence|Command:/);
  r.finish("done");
  await c.idle(sid);
  assert.equal(reports(c, sid).length, 1);
});

test("wait_any wakes on shell exit, leaves the report to normal delivery and returns immediately once idle", async t => {
  const { c, sid, stream, release } = await start(t, "printf job-finished");
  const wait = invoke(c, sid, stream, "waiting", "ManageTasks", { action: "wait_any" });
  await c.wait("waiting", () => c.updates(sid, "tool_call_update").find(u => u.toolCallId === "waiting" && u.status === "in_progress"));
  await release();
  const received = await wait;
  assert.match(reply(received, "waiting"), /Task finished/);
  assert.doesNotMatch(reply(received, "waiting"), /job-finished/);
  assert.match(reports(c, sid)[0].data.parts[0].text, /job-finished/);
  const idle = await invoke(c, sid, received, "idle", "ManageTasks", { action: "wait_any" });
  assert.match(reply(idle, "idle"), /No active/);
  assert.equal(reports(c, sid).length, 1);
  idle.finish("done");
  await c.idle(sid);
});

for (const name of ["ManageTasks", "ManageShell"]) {
  test(name + " shortens unchanged lists but preserves UI rows and refreshes on changes", async t => {
    const { c, sid, stream, task_id, release } = await start(t, "printf done");
    const args = { action: "list" };
    const first = await invoke(c, sid, stream, "one", name, args);
    assert.ok(reply(first, "one").includes(task_id));
    const other = await invoke(c, sid, first, "other", "ManageTasks", { action: "wait_any", wait_ms: 0 });
    assert.match(reply(other, "other"), /timed out/);
    const repeat = await invoke(c, sid, other, "two", name, args);
    assert.match(reply(repeat, "two"), /No changes.*wait_any/);
    const data = c.ledger(sid).find(e => e.type === "ToolResultMessage" && e.data.call_id === "two").data;
    assert.ok(JSON.stringify(data.ui_extra).includes(task_id));
    const page = await invoke(c, sid, repeat, "page", name, { ...args, limit: 1 });
    assert.ok(reply(page, "page").includes(task_id));
    await release();
    const changed = await invoke(c, sid, page, "three", name, { ...args, limit: 1 });
    assert.match(reply(changed, "three"), /completed/);
    changed.finish("done");
    await c.idle(sid);
    const from = c.frames.length;
    await c.reply(c.prompt(sid, "show that list again"));
    const fresh = await invoke(c, sid, await c.model(), "fresh", name, { ...args, limit: 1 });
    assert.ok(reply(fresh, "fresh").includes(task_id));
    fresh.finish("done");
    await c.idle(sid, "end_turn", from);
  });
}

test("ManageTasks stops background Bash, keeps its log and suppresses the callback", async t => {
  const { c, sid, stream, task_id } = await start(t, "printf unreachable", true, "printf ready; ");
  await c.wait("first log entry", () => c.updates(sid, "terminal_output_chunk").some(u => u.terminalId === task_id));
  const stopped = await invoke(c, sid, stream, "stop", "ManageTasks", { action: "stop", task_id });
  assert.match(reply(stopped, "stop"), /Status: stopped/);
  const page = await invoke(c, sid, stopped, "log", "ManageTasks", { action: "output", task_id });
  assert.match(reply(page, "log"), /Status: stopped/);
  assert.match(reply(page, "log"), /Output:\nready\nnext_offset=5; truncated=false/);
  page.finish("done");
  await c.idle(sid);
  assert.equal(reports(c, sid).length, 0);
});

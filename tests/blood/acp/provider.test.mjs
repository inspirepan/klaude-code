import assert from "node:assert/strict";
import { mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fixture, text } from "./harness.mjs";

async function turn(c, sid, input, output) {
  const start = c.frames.length;
  await c.reply(c.prompt(sid, input));
  (await c.model()).finish(output);
  return c.idle(sid, "end_turn", start);
}

test("a legacy list and a second provider never switch models after a quota error", async t => {
  const c = await fixture(t);
  const config = readFileSync(c.configPath, "utf8").replace("main_model: local", "main_model: [local, tiny]");
  const other = config.slice(config.indexOf("  - provider_name:"))
    .replace("provider_name: fixture", "provider_name: other").replace("offline-main", "other-main");
  writeFileSync(c.configPath, config + other);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "quota"));
  const req = await c.model();
  assert.equal(req.body.model, "offline-main");
  req.response.writeHead(429, { "Content-Type": "application/json" });
  req.response.end(JSON.stringify({ error: { code: "insufficient_quota", message: "quota exceeded" } }));
  const state = await c.idle(sid, "error");
  assert.match(state.error.message, /quota/);
  assert.equal(c.requests.length, 0);
  assert.ok(!c.ledger(sid).some(e => e.type === "FallbackModelConfigWarnEntry"));
});

test("temporary errors retry the selected model", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "retry"));
  const req = await c.model();
  req.response.writeHead(503, { "Content-Type": "application/json", "Retry-After": "0" });
  req.response.end(JSON.stringify({ error: { message: "temporarily unavailable" } }));
  const retry = await c.model();
  assert.equal(retry.body.model, req.body.model);
  retry.finish("ok");
  await c.idle(sid);
});

test("idle sessions receive skill command changes only for their workspace", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  const sibling = join(c.cwd, "..", "sibling");
  mkdirSync(sibling);
  const other = await c.session({ cwd: sibling });
  const unrelated = join(sibling, ".agents", "skills", "private");
  mkdirSync(unrelated, { recursive: true });
  writeFileSync(join(unrelated, "SKILL.md"), "Incomplete skill");
  const updates = id => c.updates(id, "available_commands_update");
  const next = index => c.wait("skill command update", () => updates(sid)[index]?.availableCommands);
  const initial = await next(0);
  const path = join(c.cwd, ".agents", "skills", "group", "reviewer");
  mkdirSync(path, { recursive: true });
  const write = desc => writeFileSync(join(path, "SKILL.md"), `---\nname: reviewer\ndescription: ${desc}\n---\nReview changes.`);
  write("Check the manifest");
  const added = await next(1);
  assert.deepEqual(added.find(cmd => cmd.name === "$reviewer"), { name: "$reviewer", description: "Check the manifest" });
  assert.deepEqual(added, (await c.call("session/options", { cwd: c.cwd, sessionId: sid })).availableCommands);
  write("Check the build");
  assert.equal((await next(2)).find(cmd => cmd.name === "$reviewer").description, "Check the build");
  assert.equal(updates(other).length, 1);
  writeFileSync(join(path, "SKILL.md"), "---\nname: reviewer\ndescription: Check the build\n---\nChanged body.");
  writeFileSync(join(unrelated, "SKILL.md"), "---\nname: private\ndescription: Local only\n---\nBody.");
  const repaired = await c.wait("repaired skill", () => updates(other)[1]);
  assert.equal(repaired.availableCommands.find(cmd => cmd.name === "$private").description, "Local only");
  renameSync(path, join(sibling, "retired"));
  assert.deepEqual(await next(3), initial);
  assert.equal(updates(other).length, 2);
});

test("session commands match workspace skills and forked sessions share only their prefix", async t => {
  const c = await fixture(t);
  const path = join(c.cwd, ".agents", "skills", "reviewer");
  mkdirSync(path, { recursive: true });
  writeFileSync(join(path, "SKILL.md"), "---\nname: reviewer\ndescription: Check the manifest\n---\nVerify all release artifacts.");
  const options = await c.call("session/options", { cwd: c.cwd });
  const sid = await c.session();
  const commands = c.updates(sid, "available_commands_update")[0].availableCommands;
  assert.deepEqual(commands, options.availableCommands);
  assert.ok(commands.some(c => c.name === "$reviewer"));
  assert.ok(commands.some(c => c.name === "compact"));
  await c.reply(c.prompt(sid, "/$reviewer now"));
  const first = await c.model();
  assert.match(JSON.stringify(first.body.messages), /Verify all release artifacts/);
  const fork = { sessionId: sid, cwd: c.cwd };
  await c.call("session/fork", fork, -32602);
  first.finish("shared prefix");
  await c.idle(sid);
  const { sessionId } = await c.call("session/fork", fork);
  assert.notEqual(sessionId, sid);
  await c.reply(c.prompt(sessionId, "private branch"));
  const second = await c.model();
  assert.match(JSON.stringify(second.body.messages), /shared prefix/);
  second.finish("branch result");
  await c.idle(sessionId);
  assert.doesNotMatch(JSON.stringify(c.ledger(sid)), /private branch|branch result/);
  const forkUsage = JSON.parse(readFileSync(c.sessionPath(sessionId, "meta.json"), "utf8")).usage_summary;
  assert.equal(forkUsage.tokens.input_tokens, 120);
  assert.ok(c.ledger(sessionId).some(e => e.type === "AssistantMessage" && e.data.inherited_usage));
  await c.call("session/close", { sessionId: sid });
  const offline = await c.call("session/fork", fork);
  assert.notEqual(offline.sessionId, sessionId);
  assert.match(JSON.stringify(c.ledger(offline.sessionId)), /shared prefix/);
});

test("suggestions are negotiated and idle reports turn usage separately from context", async t => {
  const c = await fixture(t, { initialize: false });
  const init = await c.call("initialize", {
    protocolVersion: 2, info: { name: "t3-code", version: "0.0.0" }, capabilities: { session: { promptSuggestions: {} } },
  });
  assert.ok(init.capabilities.session.fork);
  assert.equal(init.capabilities.session.prompt.audio, undefined);
  const sid = await c.session();
  await turn(c, sid, "one", "first answer");
  const { usage } = await turn(c, sid, "two", "second answer");
  assert.deepEqual([usage.inputTokens, usage.outputTokens, usage.totalTokens], [120, 24, 144]);
  const hint = await c.model();
  hint.finish("Run the tests");
  const last = () => c.updates(sid, "prompt_suggestions_update").at(-1)?.suggestions;
  assert.deepEqual(await c.wait("suggestion", () => last()?.[0]), { prompt: [text("Run the tests")] });
  const billed = c.ledger(sid).filter(e => e.type === "LLMRequestEntry" && e.data.kind === "suggestion");
  assert.equal(billed.length, 1);
  assert.equal(billed[0].data.usage.input_tokens, 120);
  assert.equal(c.updates(sid, "usage_update").at(-1).used, 144);
  await c.reply(c.prompt(sid, "continue"));
  const main = await c.model();
  assert.deepEqual(last(), []);
  main.finish("done");
  (await c.model()).finish("[DONE]");
});

test("a rejected suggestion records its error without usage and the next turn can suggest again", async t => {
  const c = await fixture(t, { initialize: false });
  await c.call("initialize", {
    protocolVersion: 2, info: { name: "t3-code", version: "0.0.0" }, capabilities: { session: { promptSuggestions: {} } },
  });
  const sid = await c.session();
  await turn(c, sid, "one", "first answer");
  await turn(c, sid, "two", "second answer");
  const hint = await c.model();
  hint.response.writeHead(400, { "Content-Type": "application/json" });
  hint.response.end(JSON.stringify({ error: { code: "subscription_sharing_unsupported_capability", message: "unsupported input" } }));
  await t.waitFor(() => {
    const failed = c.ledger(sid).find(e => e.type === "LLMRequestEntry" && e.data.kind === "suggestion");
    assert.equal(failed?.data.status, "error");
    assert.match(JSON.stringify(failed.data.error), /unsupported input/);
  });
  await turn(c, sid, "three", "third answer");
  (await c.model()).finish("Run the tests");
  await c.wait("next suggestion", () => c.updates(sid, "prompt_suggestions_update").at(-1)?.suggestions[0]);
});

test("successful edits expose the same structured diff live and after replay", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "save"));
  (await c.model()).tools({ id: "create", name: "Write", args: { file_path: "new.txt", content: "new line\n" } });
  (await c.permission(sid, "create")).allow();
  (await c.model()).finish("written");
  const { usage } = await c.idle(sid);
  assert.equal(usage.totalTokens, 288);
  const result = () => c.updates(sid, "tool_call_update").filter(u => u.status === "completed");
  const [live] = result();
  const path = join(c.cwd, "new.txt");
  assert.deepEqual(live.locations, [{ path }]);
  const diff = live.content.find(b => b.type === "diff");
  assert.deepEqual(diff.changes, [{ operation: "add", path }]);
  assert.ok(diff.patch.text.startsWith("diff --git " + path + " " + path));
  assert.match(diff.patch.text, /\n\+new line/);
  await c.call("session/resume", { sessionId: sid, cwd: c.cwd, replayFrom: { type: "start" } });
  assert.deepEqual(result(), [live, live]);
});

test("shell output streams before exit and keeps the tool result", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "shell"));
  const command = "printf '开始\\n'; sleep 0.4; printf 'end\\n'; exit 7";
  (await c.model()).tools({ id: "run", name: "Bash", args: { command } });
  (await c.permission(sid, "run")).allow();
  const terminal = () => c.updates(sid, "terminal_update");
  const output = () => c.updates(sid, "terminal_output_chunk").map(u => Buffer.from(u.data, "base64").toString()).join("");
  await c.wait("first chunk", () => output().includes("开始") ? true : undefined);
  assert.equal(terminal().length, 1);
  assert.equal(terminal()[0].command, command);
  const end = await c.model();
  assert.match(output(), /开始\nend/);
  assert.equal(terminal().at(-1).exitStatus.exitCode, 7);
  const receipt = c.updates(sid, "tool_call_update").find(u => u.toolCallId === "run" && u.rawOutput);
  assert.deepEqual(receipt.rawOutput, { tool: "success", command: "failed", exit_code: 7 });
  assert.ok(c.updates(sid, "tool_call_update").some(u => u.toolCallId === "run" && u.content?.[0]?.terminalId === terminal()[0].terminalId));
  assert.match(JSON.stringify(end.body.messages), /开始/);
  end.finish("finished");
  await c.idle(sid);
});

test("queued compaction waits through tool calls, uses the latest focus once and preserves usage", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await turn(c, sid, "previous " + "E".repeat(44000), "previous answer");
  const start = c.frames.length;
  await c.reply(c.prompt(sid, "recent " + "C".repeat(44000)));
  const work = await c.model();
  const queue = () => c.reply(c.prompt(sid, "/compact old-focus", "first"));
  const receipt = await queue();
  await c.reply(c.prompt(sid, "/compact 保留文件位置", "second"));
  assert.deepEqual(await queue(), receipt);
  assert.ok(c.updates(sid, "notice", start).some(u => u.title.includes("/compact --cancel")));
  work.tools({ id: "run", name: "Bash", args: { command: "printf still-working" } });
  (await c.permission(sid, "run")).allow();
  const next = await c.model();
  assert.match(JSON.stringify(next.body.messages), /still-working/);
  assert.doesNotMatch(JSON.stringify(next.body.messages), /old-focus|保留文件位置/);
  assert.equal(c.updates(sid, "compaction_update", start).length, 0);
  next.finish("recent answer");
  const summary = await c.model();
  assert.match(JSON.stringify(summary.body.messages), /保留文件位置/);
  assert.doesNotMatch(JSON.stringify(summary.body.messages), /old-focus/);
  assert.ok(!c.updates(sid, "state_update", start).some(u => u.state === "idle"));
  summary.finish("## Summary\nRemember the files");
  const idle = await c.idle(sid, "end_turn", start);
  assert.equal(idle.usage.totalTokens, 288);
  assert.deepEqual(c.updates(sid, "compaction_update", start).map(u => u.status), ["in_progress", "completed"]);
  assert.equal(c.ledger(sid).filter(e => e.type === "CompactionEntry").length, 1);
  assert.equal(c.ledger(sid).filter(e => e.type === "UserMessage").length, 2);
});

test("cancelling queued compaction leaves the running reply alone, including on retry", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "keep working"));
  const work = await c.model();
  const queue = () => c.reply(c.prompt(sid, "/compact", "queue"));
  const receipt = await queue();
  await c.reply(c.prompt(sid, "/compact --cancel"));
  assert.deepEqual(await queue(), receipt);
  work.finish("uninterrupted");
  await c.idle(sid);
  assert.ok(c.updates(sid, "notice").some(u => u.title.includes("Queued compaction cancelled")));
  assert.ok(!c.updates(sid, "notice").some(u => u.title.includes("nothing to compact")));
  assert.equal(c.updates(sid, "compaction_update").length, 0);
  assert.equal(c.ledger(sid).filter(e => e.type === "UserMessage").length, 1);
});

test("session cancellation drops a pending compaction before the next turn", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "first"));
  await c.model();
  await c.reply(c.prompt(sid, "/compact"));
  c.send({ method: "session/cancel", params: { sessionId: sid } });
  await c.idle(sid, "cancelled");
  await turn(c, sid, "next", "done");
  assert.equal(c.updates(sid, "compaction_update").length, 0);
  assert.ok(!c.updates(sid, "notice").some(u => u.title.includes("nothing to compact")));
});

test("a queued compaction without enough history still finishes the turn", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "short"));
  const work = await c.model();
  await c.reply(c.prompt(sid, "/compact"));
  work.finish("done");
  const idle = await c.idle(sid);
  assert.equal(idle.usage.totalTokens, 144);
  assert.ok(c.updates(sid, "notice").some(u => u.title.includes("nothing to compact")));
  assert.equal(c.updates(sid, "compaction_update").length, 0);
});

test("manual compaction uses the summary request and a single receipt", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await turn(c, sid, "previous " + "E".repeat(44000), "previous answer");
  await turn(c, sid, "recent " + "C".repeat(44000), "recent answer");
  const start = c.frames.length;
  const compact = () => c.reply(c.prompt(sid, "/compact focus-on-files", "once"));
  const receipt = await compact();
  assert.deepEqual(await compact(), receipt);
  const summary = await c.model();
  assert.match(JSON.stringify(summary.body.messages), /focus-on-files/);
  summary.finish("## Summary\nRemember the files");
  const idle = await c.idle(sid, "end_turn", start);
  assert.equal(idle.usage, undefined);
  const reports = c.updates(sid, "compaction_update", start);
  assert.deepEqual(reports.map(r => r.status), ["in_progress", "completed"]);
  assert.equal(reports[0].compactionId, reports[1].compactionId);
  const [chunk] = c.updates(sid, "compaction_summary_chunk", start);
  assert.equal(chunk.compactionId, reports[0].compactionId);
  assert.deepEqual(reports[1].summary, [chunk.content]);
  assert.doesNotMatch(chunk.content.text, /Remember the files|E{50}|C{50}/);
  const [usage] = c.updates(sid, "usage_update", start);
  assert.equal(usage.size, 44928);
  assert.ok(usage.used > 11000 && usage.used < 22000);
  assert.equal(usage.cost, undefined);
  assert.equal(c.ledger(sid).filter(e => e.type === "CompactionEntry").length, 1);
  assert.equal(c.updates(sid, "user_message", start).length, 0);
  const next = await c.restart();
  await next.call("session/resume", { sessionId: sid, cwd: c.cwd, replayFrom: { type: "start" } });
  assert.deepEqual(next.updates(sid, "compaction_update"), [reports.at(-1)]);
  assert.deepEqual(next.updates(sid, "usage_update"), [usage]);
  assert.equal(next.requests.length, 0);
  await next.reply(next.prompt(sid, "continue after restart"));
  const restored = await next.model();
  const body = JSON.stringify(restored.body.messages);
  assert.match(body, /Runtime checkpoint/);
  assert.equal(body.match(/previous E{100}/g)?.length, 1);
  assert.doesNotMatch(body, /E{44000}/);
  assert.equal(body.match(/recent C{100}/g)?.length, 1);
  restored.finish("continued");
  await next.idle(sid);
});

function document() {
  const stream = "BT /F1 12 Tf 16 42 Td (Check page) Tj ET";
  const objects = [
    "<< /Type /Catalog /Pages 2 0 R >>",
    "<< /Type /Pages /Kids [3 0 R] /Count 1 /MediaBox [0 0 100 100] >>",
    "<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
    "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    "<< /Length " + stream.length + " >>\nstream\n" + stream + "\nendstream",
  ];
  let pdf = "%PDF-1.4\n";
  let table = "xref\n0 6\n0000000000 65535 f \n";
  for (const [i, value] of objects.entries()) {
    table += String(pdf.length).padStart(10, "0") + " 00000 n \n";
    pdf += (i + 1) + " 0 obj\n" + value + "\nendobj\n";
  }
  return Buffer.from(pdf + table + "trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n" + pdf.length + "\n%%EOF\n").toString("base64");
}

const attached = (mimeType, blob) => ({ type: "resource", resource: { uri: "file:///attachment", mimeType, blob } });
const audio = { type: "audio", mimeType: "audio/wav", data: "UklGRg==" };

test("text providers use the shared PDF reader and reject unsupported media before submission", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, [audio]), -32602);
  await c.reply(c.prompt(sid, [attached("application/pdf", "YQ==")]), -32602);
  const prompt = [text("summarize"), attached("application/pdf", document())];
  await c.reply(c.prompt(sid, prompt));
  const main = await c.model();
  assert.match(JSON.stringify(main.body.messages), /Check page/);
  assert.deepEqual(c.updates(sid, "user_message")[0].content, prompt);
  main.finish("done");
  await c.idle(sid);
});

test("Google receives inline audio, video and PDF bytes and replay preserves the original blocks", async t => {
  const c = await fixture(t, { protocol: "google", initialize: false });
  assert.ok((await c.initialize()).capabilities.session.prompt.audio);
  const sid = await c.session();
  const prompt = [text("review"), audio, attached("video/mp4", "ZnR5cA=="), attached("application/pdf", document())];
  await c.reply(c.prompt(sid, prompt));
  const main = await c.model();
  const parts = main.body.contents.findLast(m => m.role === "user").parts;
  assert.deepEqual(parts.filter(p => p.inlineData).map(p => p.inlineData), [
    { mime_type: audio.mimeType, data: audio.data },
    ...prompt.slice(2).map(({ resource }) => ({ mime_type: resource.mimeType, data: resource.blob })),
  ]);
  main.response.writeHead(200, { "Content-Type": "text/event-stream" });
  main.response.end('data: {"candidates":[{"content":{"role":"model","parts":[{"text":"done"}]},"finishReason":"STOP"}]}\n\n');
  await c.idle(sid);
  await c.call("session/resume", { sessionId: sid, cwd: c.cwd, replayFrom: { type: "start" } });
  assert.deepEqual(c.updates(sid, "user_message").at(-1).content, prompt);
});

for (const code of [0, 7]) test(`T3 links background output and only adds a failure notice after idle (exit ${code})`, async t => {
  const c = await fixture(t, { initialize: false });
  await c.initialize({ name: "t3-code", version: "0.0.0" });
  const sid = await c.session();
  await c.reply(c.prompt(sid, "background"));
  (await c.model()).tools({ id: "bg", name: "Bash", args: { command: `while [ ! -f finish ]; do sleep 0.05; done; printf ready; exit ${code}`, run_in_background: true } });
  (await c.permission(sid, "bg")).allow();
  (await c.model()).finish("started");
  const state = await c.idle(sid);
  const events = c.updates(sid);
  const linked = events.findIndex(u => u.toolCallId === "bg" && u.content?.[0]?.type === "terminal");
  const start = events.findIndex(u => u.sessionUpdate === "terminal_update");
  assert.ok(linked >= 0 && linked < start);
  const terminalId = events[start].terminalId;
  assert.deepEqual(state.background, [{ type: "terminal", terminalId }]);
  writeFileSync(join(c.cwd, "finish"), "");
  const exit = await c.wait("background exit", () => c.updates(sid, "terminal_update").find(u => u.exitStatus));
  assert.equal(exit.terminalId, terminalId);
  assert.equal(exit.exitStatus.exitCode, code);
  await turn(c, sid, "continue", "done");
  const notices = c.updates(sid, "notice").filter(u => u.title.startsWith("Background shell"));
  assert.equal(notices.length, code === 0 ? 0 : 1);
  assert.equal(c.ledger(sid).filter(e => e.data.source === "task_completion").length, 1);
});

test("cancelling manual compaction closes its progress without committing the summary", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await turn(c, sid, "earlier " + "A".repeat(44000), "prior");
  await turn(c, sid, "later " + "B".repeat(44000), "latest");
  const start = c.frames.length;
  await c.reply(c.prompt(sid, "/compact"));
  await c.model();
  c.send({ method: "session/cancel", params: { sessionId: sid } });
  await c.idle(sid, "cancelled", start);
  assert.deepEqual(c.updates(sid, "compaction_update", start).map(u => u.status), ["in_progress", "cancelled"]);
  assert.equal(c.ledger(sid).filter(e => e.type === "CompactionEntry").length, 0);
});

test("ACP accumulates priced requests, restores cost once and keeps context separate from turn totals", async t => {
  const c = await fixture(t);
  const cfg = readFileSync(c.configPath, "utf8").replace("max_tokens: 4096", "max_tokens: 4096\n        cost: { input: 10, output: 50 }");
  writeFileSync(c.configPath, cfg);
  const sid = await c.session();
  await turn(c, sid, "first", "done");
  const idle = await turn(c, sid, "second", "done");
  const usage = c.updates(sid, "usage_update");
  assert.equal(usage.length, 2);
  assert.equal(usage[0].cost.currency, "USD");
  assert.ok(Math.abs(usage[0].cost.amount - 0.0024) < 1e-9);
  assert.ok(Math.abs(usage[1].cost.amount - 0.0048) < 1e-9);
  assert.equal(usage[1].used, 144);
  assert.equal(idle.usage.totalTokens, 144);
  const next = await c.restart();
  await next.call("session/resume", { sessionId: sid, cwd: c.cwd });
  await next.call("session/list", {});
  assert.deepEqual(next.updates(sid, "usage_update"), [usage[1]]);
});

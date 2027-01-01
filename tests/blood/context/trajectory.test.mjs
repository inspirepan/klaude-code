import assert from "node:assert/strict";
import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { redact, score } from "../../../scripts/trajectory.mjs";
import { fixture } from "../acp/harness.mjs";

const samples = readFileSync(new URL("trajectory.jsonl", import.meta.url), "utf8").trim().split("\n").map(JSON.parse);

test("redacted long-session baseline tracks costs and leaves missing evidence unknown", () => {
  assert.deepEqual(score(samples), {
    tasks: 5, graded: 0, successRate: null, uncachedInput: 723803, callsPerTask: 28,
    estimatedOutputTokens: 102315, missingResults: 0, repeatedReads: 2, followupReads: 0, polls: 1, retries: 0,
    compactionsPerTask: 0.4, meanContextAfter: 54793.5, adoptionRate: null,
    meanFirstTokenMs: 7103.33835, meanDurationMs: 317111.8,
  });
  const changed = structuredClone(samples);
  const poll = changed[2].calls.find(call => call.list);
  changed[2].calls.push(poll);
  assert.equal(score(changed).polls, 2);
});

test("export removes names, arguments, paths and responses, counts retries without double billing", () => {
  const rows = [];
  const add = (type, data) => rows.push({ type, data });
  for (const [i, tool_name] of ["Read", "Read", "private-tool"].entries()) {
    const arguments_json = JSON.stringify({ file_path: "/private", password: "private" });
    add("AssistantMessage", { parts: [{ type: "tool_call", tool_name, arguments_json, call_id: i }],
      usage_id: "private", usage: { input_tokens: 100, cached_tokens: 80 } });
    add("ToolResultMessage", { call_id: i, output_text: "private Full output saved to /private", status: i ? "success" : "error" });
  }
  add("PrecompactionEntry", { reason: "adopted", input_tokens: 100 });
  add("CompactionEntry", { summary: "private", context_after: 333 });
  add("TaskMetadataItem", { main_agent: { task_duration_s: 1 } });
  const tasks = redact(rows);
  assert.doesNotMatch(JSON.stringify(tasks), /private|password|saved/);
  const report = score(tasks, [false]);
  assert.equal(report.successRate, 0);
  assert.equal(report.uncachedInput, 20);
  assert.equal(report.followupReads, 1);
  assert.equal(report.retries, 1);
  assert.equal(report.adoptionRate, 1);
  assert.equal(report.meanContextAfter, 333);
});

test("replay a real read sequence against anonymous files and grade the model input", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  const reads = samples[1].calls.filter(call => call.file);
  const calls = reads.map(({ file }, i) => {
    const file_path = "file-" + file;
    writeFileSync(join(c.cwd, file_path), "sentinel-" + file);
    return { id: "read-" + i, name: "Read", args: { file_path } };
  });
  await c.reply(c.prompt(sid, "Read the requested files in order"));
  (await c.model()).tools(...calls);
  for (const call of calls) (await c.permission(sid, call.id)).allow();
  const next = await c.model();
  const outputs = next.body.messages.filter(m => m.role === "tool");
  const success = outputs.length === calls.length && outputs.every((m, i) =>
    m.tool_call_id === calls[i].id && (m.content.includes("sentinel-" + reads[i].file) ||
      (m.content.includes("File unchanged since last read") && outputs.slice(0, i).some(previous =>
        previous.content.includes("sentinel-" + reads[i].file)))));
  next.finish("done");
  await c.idle(sid);
  const measured = score(redact(c.ledger(sid)), [success]);
  assert.equal(measured.successRate, 1, JSON.stringify(outputs).slice(0, 1600));
  assert.equal(measured.callsPerTask, reads.length);
  assert.equal(measured.repeatedReads, score([samples[1]]).repeatedReads);
  assert.equal(measured.retries + measured.missingResults + measured.polls, 0);
});

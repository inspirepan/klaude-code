import assert from "node:assert/strict";
import { once } from "node:events";
import { readFileSync, writeFileSync } from "node:fs";
import { test } from "node:test";
import { fixture } from "../acp/harness.mjs";

const fork = (request) => JSON.stringify(request.body.messages.at(-1)).includes("meta-instruction for context compaction");
const summaries = (c, id) => c.ledger(id).filter((e) => e.type === "CompactionEntry" || e.type === "LLMRequestEntry");
const reject = (request, message, code = 400) => {
  request.response.writeHead(code, { "Content-Type": "application/json" });
  request.response.end(JSON.stringify({ error: { type: code === 400 ? "invalid_request_error" : "server_error", message } }));
};

async function history(t, size, configure, previousTokens = 16000) {
  const c = await fixture(t);
  if (configure) writeFileSync(c.configPath, configure(readFileSync(c.configPath, "utf8")));
  const sid = await c.session();
  await c.reply(c.prompt(sid, "earlier " + "E".repeat(44000)));
  const previous = await c.model();
  previous.usage = { prompt_tokens: previousTokens - 4, completion_tokens: 4, total_tokens: previousTokens };
  previous.finish("past answer");
  await c.idle(sid);
  const start = c.frames.length;
  await c.reply(c.prompt(sid, "current " + "C".repeat(size)));
  return { c, sid, start };
}

async function parallel(t) {
  const state = await history(t, 92000);
  const { c } = state;
  const a = await c.model();
  const b = await c.model();
  assert.notEqual(fork(a), fork(b));
  assert.equal((await c.cli("brief", state.sid)).status.precompaction, "running");
  return { ...state, main: fork(a) ? b : a, summary: fork(a) ? a : b };
}

async function ready(c, sid, summary) {
  summary.finish("## Ready\nbackground summary");
  const deadline = AbortSignal.timeout(6000);
  for (;;) {
    deadline.throwIfAborted();
    const { status } = await c.cli("brief", sid);
    if (status.precompaction === "ready") break;
    assert.equal(status.precompaction, "running");
  }
  assert.deepEqual(summaries(c, sid).map(e => e.type), ["LLMRequestEntry"]);
  assert.equal(summaries(c, sid)[0].data.usage.input_tokens, 120);
}

function closed({ response }) {
  if (!response.closed) return once(response, "close", { signal: AbortSignal.timeout(6000) });
}

function crossThreshold(main) {
  main.usage = { prompt_tokens: 40250, completion_tokens: 6900, total_tokens: 47150 };
  main.chunk({ content: "tool step " + "x".repeat(26000) });
  main.tools({ id: "update", name: "TodoWrite", args: { todos: [] } });
}

test("Astra reports the same 244.8k budget that triggers compaction after a tool result", async t => {
  const { c, sid, start } = await history(t, 130000, s => s
    .replace("offline-main", "gpt-6.3-astra")
    .replace("context_limit: 64000", "context_limit: 400000")
    .replace("max_tokens: 4096", "max_tokens: 128000"), 180000);
  const [a, b] = [await c.model(), await c.model()];
  assert.notEqual(fork(a), fork(b));
  const [main, summary] = fork(a) ? [b, a] : [a, b];
  const usage = () => c.updates(sid, "usage_update").map(({ used, size }) => [used, size]);
  assert.deepEqual(usage(), [[180000, 244800]]);
  await ready(c, sid, summary);
  main.usage = { prompt_tokens: 214250, completion_tokens: 30549, total_tokens: 244799 };
  main.tools({ id: "update", name: "TodoWrite", args: { todos: [] } });
  const next = await c.model();
  const choice = c.ledger(sid).find(e => e.type === "PrecompactionEntry").data;
  assert.equal(choice.reason, "adopted", JSON.stringify(choice));
  assert.match(JSON.stringify(next.body.messages), /background summary/);
  assert.equal(next.body.messages.at(-1).role, "tool");
  assert.deepEqual(usage().at(-3), [244799, 244800]);
  const [trigger, threshold] = usage().at(-2);
  assert.equal(threshold, 244800);
  assert.ok(trigger >= threshold && trigger < threshold + 100);
  const [refreshed, limit] = usage().at(-1);
  assert.equal(limit, 244800);
  assert.ok(refreshed > 34000 && refreshed < 50000);
  next.finish("done");
  await c.idle(sid, "end_turn", start);
  assert.deepEqual(usage().at(-1), [144, 244800]);
  assert.equal(summaries(c, sid).filter(e => e.type === "CompactionEntry").length, 1);
});

test("early compaction runs alongside the agent and commits once on crossing the threshold", async (t) => {
  const { c, sid, start, main, summary } = await parallel(t);
  await ready(c, sid, summary);
  crossThreshold(main);
  const next = await c.model();
  const decision = c.ledger(sid).find(e => e.type === "PrecompactionEntry").data;
  assert.equal(decision.reason, "adopted", JSON.stringify(decision));
  assert.equal(decision.input_tokens, 120);
  assert.ok(decision.growth_tokens > 0 && decision.estimated_context_after > 0);
  assert.equal(fork(next), false);
  assert.equal((await c.cli("brief", sid)).status.precompaction, undefined);
  const body = JSON.stringify(next.body.messages);
  assert.match(body, /background summary/);
  assert.match(body, /current C{200}/);
  assert.doesNotMatch(body, /past answer/);
  assert.equal(next.body.messages.at(-1).role, "tool");
  next.finish("done");
  await c.idle(sid, "end_turn", start);
  const log = summaries(c, sid);
  assert.deepEqual(log.map((e) => e.type), ["LLMRequestEntry", "CompactionEntry"]);
  assert.equal(log[0].data.request_id, log[1].data.request_id);
  assert.equal(log[1].data.context_after, decision.estimated_context_after);
  assert.ok(log[1].data.checkpoint.user_constraints.some(text => text.startsWith("earlier ")));
  assert.equal(log[1].data.checkpoint.user_constraints.some(text => text.startsWith("current ")), false);
  const stats = (await c.cli("brief", sid)).precompaction_stats;
  assert.equal(stats.adoption_rate, 1);
  assert.equal(stats.discarded_known_tokens, 0);
  assert.equal(log[0].data.model, "offline-main");
  assert.equal(log[0].data.label, "fork");
  assert.doesNotMatch(JSON.stringify(log[0]), /fake-acp-only|C{100}|E{100}/);
  assert.equal(c.ledger(sid)[log[1].data.first_kept_line].type, "UserMessage");
});

test("an eligible old Bash result cannot displace a ready summary at the threshold", async t => {
  const { c, sid, start, main, summary } = await parallel(t);
  await ready(c, sid, summary);
  main.usage = { prompt_tokens: 34996, completion_tokens: 4, total_tokens: 35000 };
  const large = ["a", "b", "c"].map(id => ({
    id, name: "Bash", args: { command: "awk 'BEGIN {for(i=0;i<2005;i++) print \"123456789012345\"}'" },
  }));
  main.tools(...large);
  for (const { id } of large) (await c.permission(sid, id)).allow();
  const step = await c.model();
  const old = step.body.messages.filter(m => large.some(call => call.id === m.tool_call_id));
  assert.equal(old.length, 3);
  for (const m of old) assert.match(m.content, /Full output saved to/);
  assert.ok(old.reduce((sum, m) => sum + m.content.length, 0) > 20000);
  step.usage = { prompt_tokens: 43500, completion_tokens: 4, total_tokens: 43504 };
  step.tools({ id: "recent", name: "TodoWrite", args: { todos: [] } });
  const last = await c.model();
  last.usage = { prompt_tokens: 44923, completion_tokens: 4, total_tokens: 44927 };
  last.tools({ id: "last", name: "TodoWrite", args: { todos: [] } });
  const next = await c.model();
  const decision = c.ledger(sid).find(e => e.type === "PrecompactionEntry").data;
  assert.equal(decision.reason, "adopted", JSON.stringify(decision));
  assert.match(JSON.stringify(next.body.messages), /background summary/);
  next.finish("done");
  await c.idle(sid, "end_turn", start);
  assert.equal(c.ledger(sid).some(e => e.type === "ContextEditEntry"), false);
  assert.deepEqual(summaries(c, sid).map(e => e.type), ["LLMRequestEntry", "CompactionEntry"]);
});

test("unfinished precompaction is discarded at the threshold, never delaying the foreground summary", async (t) => {
  const { c, sid, start, main, summary } = await parallel(t);
  crossThreshold(main);
  const retry = await c.model();
  assert.equal(fork(retry), true);
  await closed(summary);
  assert.equal((await c.cli("brief", sid)).status.precompaction, undefined);
  retry.finish("## Actual\nforeground answer");
  const next = await c.model();
  assert.match(JSON.stringify(next.body.messages), /foreground answer/);
  assert.ok(summary.response.destroyed);
  next.finish("done");
  await c.idle(sid, "end_turn", start);
  assert.equal(summaries(c, sid).length, 2);
});

test("a finished turn keeps only metering for the unused speculative summary", async (t) => {
  const { c, sid, start, main, summary } = await parallel(t);
  await ready(c, sid, summary);
  main.finish("all done");
  await c.idle(sid, "end_turn", start);
  assert.equal((await c.cli("brief", sid)).status.precompaction, undefined);
  assert.deepEqual(summaries(c, sid).map(e => e.type), ["LLMRequestEntry"]);
  assert.equal(summaries(c, sid)[0].data.usage.input_tokens, 120);
});

test("cancelling after precompaction is ready discards the summary and keeps metering", async (t) => {
  const { c, sid, start, main, summary } = await parallel(t);
  await ready(c, sid, summary);
  c.send({ method: "session/cancel", params: { sessionId: sid } });
  await c.idle(sid, "cancelled", start);
  await closed(main);
  const stats = (await c.cli("brief", sid)).precompaction_stats;
  assert.equal(stats.adoption_rate, 0);
  assert.equal(stats.last.reason, "cancelled");
  assert.equal(stats.discarded_known_tokens, 144);
  assert.equal((await c.cli("brief", sid)).status.precompaction, undefined);
  assert.deepEqual(summaries(c, sid).map(e => e.type), ["LLMRequestEntry"]);
  assert.equal(summaries(c, sid)[0].data.usage.input_tokens, 120);
});

test("cancelling the foreground while a speculative summary reads closes both streams", async (t) => {
  const { c, sid, start, main, summary } = await parallel(t);
  c.send({ method: "session/cancel", params: { sessionId: sid } });
  await c.idle(sid, "cancelled", start);
  await Promise.all([closed(main), closed(summary)]);
  assert.ok(main.response.destroyed && summary.response.destroyed);
  assert.deepEqual(summaries(c, sid), []);
});

for (const fix of ["accept", "bad format", "error"]) {
  test("a long unstructured summary gets one optional formatting pass: " + fix, async (t) => {
    const { c, sid, start } = await history(t, 130000);
    const first = await c.model();
    assert.ok(fork(first));
    first.finish("original answer ".repeat(20));
    const nudge = await c.model();
    assert.match(JSON.stringify(nudge.body.messages.at(-1)), /Reformat your summary/);
    assert.equal(nudge.body.messages.at(-2).role, "assistant");
    if (fix === "error") reject(nudge, "fixture format error");
    else nudge.finish(fix === "accept" ? "## Fixed\nformatted correctly" : "invalid repeat ".repeat(25));
    const main = await c.model();
    assert.match(JSON.stringify(main.body.messages), fix === "accept" ? /formatted correctly/ : /original answer/);
    main.finish("done");
    await c.idle(sid, "end_turn", start);
    const log = summaries(c, sid);
    assert.deepEqual(log.map((e) => e.data.label), ["fork", "fork_nudge", undefined]);
    assert.equal(log[1].data.status, fix === "error" ? "error" : "completed");
    assert.equal(log[0].data.request_id, log[2].data.request_id);
  });
}

test("a failed threshold summary keeps the live turn and original uncompressed history", async (t) => {
  const { c, sid, start } = await history(t, 130000);
  const summary = await c.model();
  assert.ok(fork(summary));
  reject(summary, "summary request failed");
  const main = await c.model();
  assert.match(JSON.stringify(main.body.messages), /past answer/);
  main.tools({ id: "update", name: "TodoWrite", args: { todos: [] } });
  const next = await c.model();
  assert.equal(next.body.messages.at(-1).role, "tool");
  next.finish("done");
  await c.idle(sid, "end_turn", start);
  const log = summaries(c, sid);
  assert.equal(log.length, 1);
  assert.equal(log[0].data.status, "error");
});

test("a truncated cache-sharing fork retries as a standalone summary", async (t) => {
  const { c, sid, start } = await history(t, 130000);
  const summary = await c.model();
  assert.ok(fork(summary));
  summary.finish("do not retain this", "length");
  const standalone = await c.model();
  assert.ok(!standalone.body.tools?.length);
  assert.match(JSON.stringify(standalone.body.messages), /summarization assistant/);
  standalone.finish("## Retried\nstandalone answer");
  const main = await c.model();
  assert.match(JSON.stringify(main.body.messages), /standalone answer/);
  assert.doesNotMatch(JSON.stringify(main.body.messages), /do not retain this/);
  main.finish("done");
  await c.idle(sid, "end_turn", start);
  const log = summaries(c, sid);
  assert.deepEqual(log.map((e) => e.data.label), ["fork", "summary", undefined]);
  assert.equal(log[1].data.request_id, log[2].data.request_id);
});


const beforeThreshold = (t, size) => history(t, size, s => s.replace("context_limit: 64000", "context_limit: 128000"));

test("a provider overflow below the local threshold compacts and resumes the same input", async t => {
  const { c, sid, start } = await beforeThreshold(t, 84000);
  const main = await c.model();
  assert.ok(!fork(main));
  reject(main, "maximum context length is 32000 tokens");
  const summary = await c.model();
  assert.ok(fork(summary));
  summary.finish("## Earlier work\nRecovered compact history");
  const retry = await c.model();
  const text = JSON.stringify(retry.body.messages);
  assert.match(text, /Recovered compact history/);
  assert.doesNotMatch(text, /past answer|maximum context length/);
  assert.equal(text.match(/current C{200}/g)?.length, 1);
  retry.finish("reply after overflow");
  await c.idle(sid, "end_turn", start);
  const log = summaries(c, sid);
  assert.deepEqual(log.map(e => e.type), ["LLMRequestEntry", "CompactionEntry"]);
  assert.equal(log[0].data.request_id, log[1].data.request_id);
  const errors = c.ledger(sid).filter(e => e.type === "StreamErrorItem");
  assert.equal(errors.length, 1);
  assert.match(errors[0].data.error, /maximum context length/);
});

for (const size of [20, 84000]) {
  test("an unrecoverable overflow leaves the source messages available, input length " + size, async t => {
    const { c, sid, start } = await beforeThreshold(t, size);
    reject(await c.model(), "prompt is too long");
    if (size > 20) {
      const summary = await c.model();
      assert.ok(fork(summary));
      reject(summary, "cannot summarize this conversation");
    }
    const state = await c.idle(sid, "error", start);
    assert.match(state.error.message, /prompt is too long/);
    assert.match(state.error.message, /Compaction failed while recovering from context overflow/);
    assert.match(state.error.message, size > 20 ? /cannot summarize/ : /Nothing to compact/);
    assert.ok(!summaries(c, sid).some(e => e.type === "CompactionEntry"));
    const next = c.frames.length;
    await c.reply(c.prompt(sid, "try this instead"));
    const retry = await c.model();
    const text = JSON.stringify(retry.body.messages);
    assert.match(text, /past answer/);
    assert.match(text, /try this instead/);
    assert.doesNotMatch(text, /prompt is too long|cannot summarize/);
    retry.finish("recovered");
    await c.idle(sid, "end_turn", next);
  });
}

for (const code of [400, 429]) {
  test("overflow recovery uses one step retry even for HTTP " + code, async t => {
    const { c, sid, start } = await beforeThreshold(t, 84000);
    reject(await c.model(), "maximum context length is 32000 tokens", code);
    const summary = await c.model();
    assert.ok(fork(summary));
    summary.finish("## Earlier work\nRecovered compact history");
    reject(await c.model(), "fixture server failure", 500);
    const retry = await c.wait("step retry", () =>
      c.updates(sid, "notice", start).find(n => n.title.includes("Retrying")));
    assert.match(retry.title, /^Retrying 2\/5 /);
    c.send({ method: "session/cancel", params: { sessionId: sid } });
    await c.idle(sid, "cancelled", start);
  });
}

test("a large suffix forces a new summary and keeps the metered discard reason", async t => {
  const { c, sid, start, main, summary } = await parallel(t);
  await ready(c, sid, summary);
  main.usage = { prompt_tokens: 40250, completion_tokens: 15500, total_tokens: 55750 };
  main.chunk({ content: "x".repeat(61000) });
  main.tools({ id: "pending", name: "TodoWrite", args: { todos: [{ status: "pending", content: "verify inputs" }] } });
  const replacement = await c.model();
  assert.equal(fork(replacement), true);
  const decision = c.ledger(sid).find(e => e.type === "PrecompactionEntry").data;
  assert.equal(decision.reason, "excess_growth");
  assert.ok(decision.growth_tokens > 11232 && decision.input_tokens === 120);
  replacement.finish("## Updated\nreplacement");
  const next = await c.model();
  const entry = c.ledger(sid).find(e => e.type === "CompactionEntry").data;
  assert.deepEqual(entry.checkpoint.active_plan, [{ status: "pending", content: "verify inputs" }]);
  assert.match(JSON.stringify(next.body.messages), /Runtime checkpoint/);
  next.finish("done");
  await c.idle(sid, "end_turn", start);
});

test("a streaming speculative summary gets one bounded grace period", async t => {
  const { c, sid, start, main, summary } = await parallel(t);
  summary.chunk({ content: "## Partial\n" });
  crossThreshold(main);
  const replacement = await c.model();
  assert.equal(fork(replacement), true);
  const decision = c.ledger(sid).find(e => e.type === "PrecompactionEntry").data;
  assert.equal(decision.reason, "unfinished");
  assert.ok(decision.wait_ms >= 180 && decision.wait_ms < 3000);
  replacement.finish("## Final\nsummary");
  (await c.model()).finish("done");
  await c.idle(sid, "end_turn", start);
});

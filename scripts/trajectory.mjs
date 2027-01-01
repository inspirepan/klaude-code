import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const tools = new Set(["Read", "LookAt", "Edit", "Write", "apply_patch", "Bash", "Agent", "ManageTasks", "ManageShell",
  "WebSearch", "WebFetch", "TodoWrite", "MessagePeer", "AskUserQuestion", "ReadBoard", "PostBoard"]);
const number = x => Number.isFinite(x) && x >= 0 ? x : null;
const mean = values => values.length ? values.reduce((a, b) => a + b, 0) / values.length : null;
const known = values => values.filter(Number.isFinite);

function tokens(text) {
  let total = 0, cjk = 0;
  for (const c of text) {
    total++;
    if (/[\u3000-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]/u.test(c)) cjk++;
  }
  const estimate = cjk * 0.7 + (total - cjk) / 3.8;
  const rounded = Math.round(estimate);
  return total ? Math.max(1, rounded % 2 && rounded - estimate === 0.5 ? rounded - 1 : rounded) : 0;
}

function invocation(part, ids) {
  const name = tools.has(part.tool_name) ? part.tool_name : "other";
  let args;
  try { args = JSON.parse(part.arguments_json); } catch { args = null; }
  const key = JSON.stringify([part.tool_name, args ? Object.entries(args).sort() : part.arguments_json]);
  const id = k => {
    if (!ids.has(k)) ids.set(k, ids.size + 1);
    return ids.get(k);
  };
  const call = { name, id: id(key) };
  if (["Read", "LookAt"].includes(name) && args?.file_path) call.file = id("path:" + args.file_path);
  if (["ManageShell", "ManageTasks"].includes(name) && args?.action === "list") call.list = true;
  return call;
}

export function redact(rows) {
  const tasks = [], calls = new Map(), ids = new Map(), metered = new Set();
  const fresh = () => ({ calls: [], compacted: [], adopted: [], uncached: null, firstMs: null, durationMs: null });
  let task = fresh(), pending = false, first = true;
  for (const { type, data: d } of rows) {
    if (type === "AssistantMessage" || type === "LLMRequestEntry") {
      const u = d.usage, key = d.usage_id ?? d.request_id;
      if (!d.inherited_usage && number(u?.input_tokens) !== null && (!key || !metered.has(key))) {
        if (key) metered.add(key);
        const cache = (number(u.cached_tokens) ?? 0) + (number(u.cache_write_tokens) ?? 0);
        task.uncached = (task.uncached ?? 0) + (u.input_tokens >= cache ? u.input_tokens - cache : u.input_tokens);
      }
      if (type !== "AssistantMessage") continue;
      if (first) task.firstMs = number(u?.first_token_latency_ms);
      first = false;
      if (pending) {
        task.compacted[task.compacted.length - 1] = number(u?.input_tokens);
        pending = false;
      }
      for (const part of d.parts ?? []) {
        if (part.type !== "tool_call") continue;
        const call = invocation(part, ids);
        calls.set(part.call_id, call);
        task.calls.push(call);
      }
    } else if (type === "ToolResultMessage") {
      const call = calls.get(d.call_id);
      if (!call) continue;
      const output = String(d.output_text ?? "");
      call.tokens = tokens(output);
      if (d.status === "error" || d.execution?.command === "failed") call.failed = true;
      if (/Full output saved to|output truncated|lines omitted|more lines truncated due to/i.test(output)) call.truncated = true;
    } else if (type === "PrecompactionEntry") {
      task.adopted.push(d.reason === "adopted");
    } else if (type === "CompactionEntry") {
      task.compacted.push(number(d.context_after));
      pending = task.compacted.at(-1) === null;
    } else if (type === "TaskMetadataItem" && !d.background_task_id && d.main_agent) {
      const duration = number(d.main_agent.task_duration_s);
      task.durationMs = duration === null ? null : Math.round(duration * 1000);
      task.partial = d.is_partial === true;
      tasks.push(task);
      task = fresh();
      first = true;
      pending = false;
      calls.clear();
      ids.clear();
    }
  }
  return tasks;
}

export function score(tasks, verdicts = []) {
  let calls = 0, output = 0, repeatedReads = 0, followupReads = 0, polls = 0, retries = 0, missingResults = 0;
  for (const task of tasks) {
    const seen = new Set(), failed = new Set(), truncated = new Set();
    for (const call of task.calls) {
      calls++;
      if (call.tokens == null) missingResults++;
      output += call.tokens ?? 0;
      if (call.list) polls++;
      if (failed.has(call.id)) retries++;
      if (call.failed) failed.add(call.id);
      else failed.delete(call.id);
      if (call.file) {
        if (seen.has(call.id)) repeatedReads++;
        if (truncated.has(call.file)) followupReads++;
        if (call.truncated) truncated.add(call.file);
        else truncated.delete(call.file);
        seen.add(call.id);
      }
    }
  }
  const graded = tasks.map((_, i) => verdicts[i]).filter(x => typeof x === "boolean");
  const after = tasks.flatMap(t => t.compacted);
  const inputs = known(tasks.map(t => t.uncached));
  return {
    tasks: tasks.length, graded: graded.length, successRate: mean(graded.map(Number)),
    uncachedInput: inputs.length ? inputs.reduce((a, b) => a + b, 0) : null,
    callsPerTask: tasks.length ? calls / tasks.length : null, estimatedOutputTokens: output, missingResults,
    repeatedReads, followupReads, polls, retries,
    compactionsPerTask: tasks.length ? after.length / tasks.length : null, meanContextAfter: mean(known(after)),
    adoptionRate: mean(tasks.flatMap(t => t.adopted).map(Number)),
    meanFirstTokenMs: mean(known(tasks.map(t => t.firstMs))), meanDurationMs: mean(known(tasks.map(t => t.durationMs))),
  };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const [, , file, option, grades] = process.argv;
  if (!file) throw new Error("Expected events.jsonl [--export | --grades verdicts.json]");
  const lines = readFileSync(file, "utf8").split(/\r?\n/).filter(Boolean);
  const tasks = redact(lines.map(line => JSON.parse(line)));
  if (option === "--export") {
    for (const task of tasks) console.log(JSON.stringify(task));
  } else {
    const verdicts = option === "--grades" ? JSON.parse(readFileSync(grades, "utf8")) : [];
    console.log(JSON.stringify(score(tasks, verdicts), null, 2));
  }
}

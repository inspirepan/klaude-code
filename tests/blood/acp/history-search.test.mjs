import assert from "node:assert/strict";
import { appendFileSync, mkdirSync, readFileSync, renameSync, statSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fixture, text } from "./harness.mjs";

const message = (type, body) => ({ type, data: { parts: [text(body)] } });
const jsonl = (...rows) => rows.map(row => JSON.stringify(row) + "\n").join("");
const output = (request, id) => request.body.messages.find(m => m.tool_call_id === id)?.content;
const read = (id, file_path, options) => ({ id, name: "Read", args: { file_path, ...options } });

function seed(c, id, work = c.cwd) {
  const dir = join(c.configPath, "..", "projects", work.slice(1).replaceAll("/", "-"), "sessions", id);
  mkdirSync(dir, { recursive: true });
  writeFileSync(join(dir, "meta.json"), JSON.stringify({ id, work_dir: work, name: id + "-name" }));
  const path = join(dir, "events.jsonl");
  writeFileSync(path, jsonl(
    message("UserMessage", "修复压缩前的缓存失效"),
    { type: "AssistantMessage", data: { parts: [{ type: "thinking_text", text: "private-thought" }, text('Keep "API-Key" literal.')] } },
    { type: "ToolResultMessage", data: { status: "success", output_text: "历史命令输出" } },
    message("DeveloperMessage", "private-prompt"),
    message("UserMessage", "后续问题"),
    { type: "CompactionEntry", data: { first_kept_index: 4, summary: "会话小结" } },
  ));
  return path;
}

test("search scopes saved history, supports short Chinese and literal punctuation, refreshes and rebuilds", async t => {
  const c = await fixture(t);
  const path = seed(c, "aa001");
  const other = seed(c, "aa002", join(c.cwd, "another"));
  const original = readFileSync(path);
  const db = join(c.configPath, "..", "search.db");
  const search = (...args) => c.cli("search", ...args);
  const hits = await search("缓存失效");
  assert.equal(statSync(db).mode & 0o777, 0o600);
  assert.equal(hits.length, 1);
  assert.equal(hits[0].uri, "session://aa001/event/1");
  assert.equal(hits[0].turn_uri, "session://aa001/turn/1");
  assert.deepEqual(await search("缓存"), hits);
  assert.equal((await search("缓存", "--all")).length, 2);
  assert.equal((await search("--all", "压", "--limit", "1")).length, 1);
  assert.equal((await search("--session", "aa002-name", '"api-key"'))[0].session, "aa002");
  assert.equal((await search("历史命令", "--session", "aa001"))[0].event, 3);
  assert.equal((await search("后续问题"))[0].turn, 2);
  assert.deepEqual(await search("private-"), []);
  assert.deepEqual(await search('foo" OR "缓存'), []);
  await assert.rejects(search("--session", "aa0", "缓存"), /ambiguous/);
  await assert.rejects(search("--session", "aa001", "--all", "缓存"), /either/);
  await assert.rejects(search("缓存", "--limit", "0"), /between/);
  assert.deepEqual(readFileSync(path), original);
  appendFileSync(path, jsonl(message("AssistantMessage", "新增唯一片段")));
  assert.equal((await search("新增唯一片段"))[0].event, 7);
  writeFileSync(path, jsonl(message("UserMessage", "替换整份记录")));
  assert.deepEqual(await search("缓存失效"), []);
  assert.equal((await search("替换整份", "--rebuild")).length, 1);
  renameSync(other, other + ".old");
  assert.deepEqual(await search("缓存失效", "--all"), []);
  renameSync(db, db + ".old");
  assert.equal((await search("替换整份"))[0].event, 1);
});

test("Read resolves search hits, active turns and discovered skills in a mixed parallel batch", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  seed(c, "prior");
  const [hit] = await c.cli("search", "历史命令输出");
  const skill = join(c.cwd, ".agents", "skills", "recall");
  mkdirSync(skill, { recursive: true });
  writeFileSync(join(skill, "SKILL.md"), "---\nname: recall\ndescription: recall context\n---\nSkill instructions.\n");
  writeFileSync(join(c.cwd, "local.txt"), "normal file");
  await c.reply(c.prompt(sid, "retrieve context"));
  const stream = await c.model();
  const reads = [read("one", hit.uri), read("turn", hit.turn_uri), read("skill", "skill://recall"), read("file", "local.txt")];
  stream.tools(...reads);
  for (const call of reads) (await c.permission(sid, call.id)).allow();
  const next = await c.model();
  assert.match(output(next, "one"), /历史命令输出/);
  assert.doesNotMatch(output(next, "one"), /缓存失效/);
  assert.match(output(next, "turn"), /缓存失效[\s\S]*API-Key[\s\S]*历史命令输出/);
  assert.doesNotMatch(output(next, "turn"), /private-|后续问题/);
  assert.match(output(next, "skill"), /SKILL.md[\s\S]*Skill instructions/);
  assert.match(output(next, "file"), /normal file/);
  next.tools(read("current", "session://current/turn/1", { offset: 2, limit: 1 }), read("bad", "session://prior/event/0"),
    read("missing", "skill://../recall"), read("expired", "task://unknown/output"));
  for (const id of ["current", "bad", "missing", "expired"]) (await c.permission(sid, id)).allow();
  const last = await c.model();
  assert.match(output(last, "current"), /retrieve context[\s\S]*next_offset=3/);
  assert.match(output(last, "bad"), /start at 1/);
  assert.match(output(last, "missing"), /invalid resource/);
  assert.match(output(last, "expired"), /Task not found/);
  last.finish("done");
  await c.idle(sid);
});

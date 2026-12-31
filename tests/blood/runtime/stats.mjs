import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { readFileSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { fixture } from "../acp/harness.mjs";

function run(c, ...args) {
  const env = {
    HOME: dirname(dirname(c.configPath)), PATH: "/usr/bin:/bin",
    KLAUDE_ASSETS: fileURLToPath(new URL("../../../assets", import.meta.url)),
  };
  const command = promisify(execFile)(c.proc.spawnfile, ["run", ...args], { cwd: c.cwd, env, timeout: 10000 });
  command.child.stdin.end();
  return command;
}

test("run --stats requires --wait and does not launch a session on misuse", async t => {
  const c = await fixture(t);
  await assert.rejects(run(c, "--stats", "noop"), e =>
    e.code === 2 && !e.stdout && e.stderr.includes("--stats requires --wait"));
});

test("run --stats totals requests, cache reads and tools on stderr without changing JSON", async t => {
  const c = await fixture(t);
  writeFileSync(c.configPath, readFileSync(c.configPath, "utf8").replace("fast_model: local", "fast_model: null"));
  const done = run(c, "--wait", "--json", "--stats", "read a file");
  (await c.model()).tools({ id: "r", name: "Read", args: { file_path: "absent" } });
  const response = await c.model();
  const replyToHints = () => {
    for (const request of c.requests.splice(0)) request.finish("hint");
  };
  c.on("change", replyToHints);
  t.after(() => c.off("change", replyToHints));
  response.chunk({ content: "result" });
  response.response.write(response.event({}, "stop", {
    prompt_tokens: 240, completion_tokens: 30, total_tokens: 270, prompt_tokens_details: { cached_tokens: 60 },
  }));
  response.response.end("data: [DONE]\n\n");
  const { stdout, stderr } = await done;
  const body = JSON.parse(stdout);
  assert.equal(body.output, "result");
  assert.equal(body.usage.input_tokens, 240);
  assert.match(stderr, /^stats: [\d.]+s · in 360 · out 54 · cached 60 · tools 1\n$/);
});

test("run --session --stats starts at the delivered message", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "previous"));
  (await c.model()).finish("old");
  await c.idle(sid);
  const done = run(c, "--session", sid, "--wait", "--stats", "next");
  (await c.model()).finish("new");
  const { stdout, stderr } = await done;
  assert.equal(stdout, "new\n");
  assert.match(stderr, /^stats: [\d.]+s · in 120 · out 24 · cached 0 · tools 0\n$/);
});

test("run --stats timeout cannot reuse a previous turn's usage", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "previous"));
  (await c.model()).finish("old");
  await c.idle(sid);
  const timedOut = await run(c, "--session", sid, "--stats", "--wait", "--timeout", "0", "next").catch(e => e);
  (await c.model()).finish("late");
  assert.equal(timedOut.code, 124);
  assert.equal(timedOut.stdout, "");
  assert.match(timedOut.stderr, /timeout: .* is still working\nstats \(partial\): [\d.]+s · usage unavailable\n$/);
});

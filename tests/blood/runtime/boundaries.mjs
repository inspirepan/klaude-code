import assert from "node:assert/strict";
import { once } from "node:events";
import { appendFileSync, existsSync, statSync, truncateSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { join } from "node:path";
import { test } from "node:test";
import { fixture, modelOption } from "../acp/harness.mjs";

test("model inventory resolves configured credentials without publishing them", async t => {
  const c = await fixture(t);
  appendFileSync(c.configPath, `
  - provider_name: direct
    protocol: anthropic
    api_key: shortkey
    model_list: [{model_id: configured}]
  - provider_name: signed
    protocol: bedrock
    aws_region: us-west-2
    aws_access_key: fixture-access-id
    aws_secret_key: fixture-secret-key
    aws_session_token: fixture-session-token
    model_list: [{model_id: signed-model}]
`);
  const inventory = await c.cli("models", "--all");
  for (const model of ["offline-main", "configured", "signed-model"]) {
    assert.equal(inventory.models.find(m => m.model_id === model)?.available, true);
  }
  assert.doesNotMatch(JSON.stringify(inventory), /shortkey|fake-acp-only|fixture-(access|secret|session)|api_key|aws_secret_key/);
});

test("concurrent Anthropic calls use only their own keys and leave the Bash environment intact", async t => {
  const c = await fixture(t, {
    environment: { ANTHROPIC_API_KEY: "inherited-key", ANTHROPIC_AUTH_TOKEN: "inherited-token" },
  });
  const pending = new Map();
  const server = createServer(async (req, res) => {
    try {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const { model, stream } = JSON.parse(Buffer.concat(chunks));
      assert.ok(["alpha", "beta"].includes(model) && stream && !pending.has(model));
      assert.equal(req.url, "/" + model + "/v1/messages?beta=true");
      assert.equal(req.headers["x-api-key"], "key-" + model);
      assert.equal(req.headers.authorization, undefined);
      assert.doesNotMatch(Buffer.concat(chunks).toString(), /key-(alpha|beta)|inherited-(key|token)/);
      pending.set(model, res);
      c.emit("change");
    } catch (error) { c.fail(error); res.destroy(); }
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => { server.close(); server.closeAllConnections(); });
  for (const name of ["alpha", "beta"]) {
    appendFileSync(c.configPath, `
  - provider_name: ${name}
    protocol: anthropic
    api_key: key-${name}
    base_url: http://127.0.0.1:${server.address().port}/${name}
    model_list: [{model_id: ${name}}]
`);
  }
  const begin = async name => {
    const sid = await c.session({ configOptions: [modelOption(name + "@" + name)] });
    await c.reply(c.prompt(sid, "answer " + name));
    await c.wait(name, () => pending.get(name));
    return sid;
  };
  const finish = async (name, sid) => {
    const res = pending.get(name);
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    for (const event of [
      { type: "message_start", message: { id: name, model: name, role: "assistant", usage: { input_tokens: 10 } } },
      { type: "content_block_start", index: 0, content_block: { type: "text", text: "" } },
      { type: "content_block_delta", index: 0, delta: { type: "text_delta", text: name } },
      { type: "content_block_stop", index: 0 },
      { type: "message_delta", delta: { stop_reason: "end_turn" }, usage: { output_tokens: 1 } },
      { type: "message_stop" },
    ]) res.write(`event: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`);
    res.end();
    await c.idle(sid);
    assert.equal(c.updates(sid, "agent_message_chunk").map(u => u.content.text).join(""), name);
  };
  const a = await begin("alpha");
  const b = await begin("beta");
  const sid = await c.session();
  await c.reply(c.prompt(sid, "read the test environment"));
  (await c.model()).tools({ id: "env", name: "Bash", args: { command: 'echo "$ANTHROPIC_API_KEY/$ANTHROPIC_AUTH_TOKEN"' } });
  (await c.permission(sid, "env")).allow();
  const next = await c.model();
  assert.match(next.body.messages.find(m => m.tool_call_id === "env").content, /inherited-key\/inherited-token/);
  next.finish("done");
  await c.idle(sid);
  await finish("beta", b);
  await c.call("session/close", { sessionId: b });
  await c.call("session/resume", { sessionId: b, cwd: c.cwd });
  assert.equal(c.updates(a, "agent_message_chunk").length, 0);
  await finish("alpha", a);
});

test("Edit rejects an oversized file before reading it and leaves it untouched", async t => {
  const c = await fixture(t);
  const file = join(c.cwd, "large.txt");
  writeFileSync(file, "original\n");
  truncateSync(file, 1024 ** 3 + 1);
  const before = statSync(file, { bigint: true });
  const sid = await c.session();
  await c.reply(c.prompt(sid, "edit a large file"));
  (await c.model()).tools({
    id: "oversized", name: "Edit", args: { file_path: file, old_string: "original", new_string: "changed" },
  });
  (await c.permission(sid, "oversized")).allow();
  const next = await c.model();
  const entry = c.ledger(sid).find(e => e.type === "ToolResultMessage" && e.data.call_id === "oversized");
  assert.equal(entry.data.status, "error");
  assert.match(entry.data.output_text, /too large to edit.*1024MB/);
  assert.match(next.body.messages.find(m => m.tool_call_id === "oversized").content, /too large to edit/);
  const after = statSync(file, { bigint: true });
  for (const field of ["ino", "size", "mtimeNs", "ctimeNs", "blocks"]) assert.equal(after[field], before[field], field);
  next.finish("rejected");
  await c.idle(sid);
});

test("interruption before the first token persists once and survives a process restart", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "retry me"));
  const pending = await c.model();
  const closed = once(pending.response, "close", { signal: AbortSignal.timeout(6000) });
  c.send({ method: "session/cancel", params: { sessionId: sid } });
  await Promise.all([c.idle(sid, "cancelled"), closed]);
  const entries = () => c.ledger(sid).filter(e => e.type === "InterruptEntry");
  const before = entries();
  assert.equal(before.length, 1);
  assert.equal(before[0].data.show_notice, false);
  assert.equal(c.ledger(sid).some(e => e.type === "AssistantMessage"), false);
  const next = await c.restart();
  await next.call("session/resume", { sessionId: sid, cwd: c.cwd });
  assert.deepEqual(entries(), before);
  await next.reply(next.prompt(sid, "resume now"));
  const follow = await next.model();
  assert.match(JSON.stringify(follow.body.messages), /resume now/);
  follow.finish("done");
  await next.idle(sid);
  assert.deepEqual(entries(), before);
});

test("a shell parse failure cannot bypass approval, even if a complete line precedes it", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "try malformed shell input"));
  const marker = join(c.cwd, "approval-proof");
  const command = "printf ran > approval-proof\necho 'unfinished";
  (await c.model()).tools({ id: "deny", name: "Bash", args: { command } });
  const choice = await c.permission(sid, "deny");
  assert.equal(choice.subject.command, command);
  choice.deny();
  const next = await c.model();
  assert.match(next.body.messages.find(m => m.tool_call_id === "deny").content, /declined/i);
  assert.equal(existsSync(marker), false);
  next.tools({ id: "permit", name: "Bash", args: { command: "echo 'unfinished" } });
  const allowed = await c.permission(sid, "permit");
  assert.equal(existsSync(marker), false);
  allowed.allow();
  const result = await c.model();
  const entry = c.ledger(sid).find(e => e.type === "ToolResultMessage" && e.data.call_id === "permit");
  assert.ok(entry.data.ui_extra.exit_code > 0);
  assert.match(entry.data.output_text, /unexpected EOF|unmatched|syntax error/i);
  assert.ok(result.body.messages.find(m => m.tool_call_id === "permit").content.includes(entry.data.output_text));
  assert.equal(existsSync(marker), false);
  result.finish("shell reported an error");
  await c.idle(sid);
});

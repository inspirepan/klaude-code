import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fixture } from "./harness.mjs";

function stream({ body, response }, id) {
  let sequence = 0;
  const base = { id, object: "response", model: body.model, status: "in_progress", output: [] };
  function send(kind, fields, split) {
    const type = "response." + kind;
    const data = JSON.stringify({ type, sequence_number: sequence++, output_index: 0, ...fields });
    const wire = Buffer.from(`event: ${type}\r\ndata: ${data}\r\n\r\n`);
    if (split) {
      const cut = wire.indexOf(split) + 1;
      assert.ok(cut > 0);
      response.write(wire.subarray(0, cut));
      response.write(wire.subarray(cut));
    } else response.write(wire);
  }
  response.writeHead(200, { "Content-Type": "text/event-stream" });
  send("created", { response: base });
  function finish(item) {
    const usage = { input_tokens: 120, output_tokens: 24, total_tokens: 144 };
    send("output_item.done", { item });
    send("completed", { response: { ...base, status: "completed", output: [item], usage } });
    response.end();
  }
  return { send, finish };
}

for (const choice of ["allow", "deny"]) {
  test(`Responses streams a fragmented tool call through ACP, ${choice} and resume`, async (t) => {
    const c = await fixture(t, { protocol: "responses" });
    const sid = await c.session();
    await c.reply(c.prompt(sid, "处理这份样本📃"));
    const first = await c.model();
    assert.ok(JSON.stringify(first.body.input).includes("处理这份样本📃"));
    assert.ok(first.body.tools.some((tool) => tool.name === "Write" && tool.type === "function"));
    const args = { file_path: "记录📝.txt", content: "上午🌅\n第二行\n" };
    const path = join(c.cwd, args.file_path);
    const raw = JSON.stringify(args);
    const a = stream(first, "resp_1");
    const tool = { type: "function_call", id: "fc_1", call_id: "call_1", name: "Write" };
    a.send("output_item.added", { item: { ...tool, status: "in_progress", arguments: "" } });
    const cut = raw.indexOf("content");
    a.send("function_call_arguments.delta", { item_id: tool.id, delta: raw.slice(0, cut) }, "📝");
    a.send("function_call_arguments.delta", { item_id: tool.id, delta: raw.slice(cut) }, "午");
    a.send("function_call_arguments.done", { item_id: tool.id, arguments: raw });
    a.finish({ ...tool, status: "completed", arguments: raw });
    const gate = await c.permission(sid, tool.call_id);
    assert.equal(existsSync(path), false);
    gate[choice]();
    const next = await c.model();
    if (choice === "allow") assert.equal(readFileSync(path, "utf8"), args.content);
    else assert.equal(existsSync(path), false);
    const pair = next.body.input.filter((item) => item.call_id === tool.call_id);
    assert.deepEqual(pair.map((item) => item.type), ["function_call", "function_call_output"]);
    assert.deepEqual(JSON.parse(pair[0].arguments), args);
    assert.equal(pair[1].output[0].type, "input_text");
    if (choice === "allow") assert.ok(pair[1].output[0].text.includes(args.file_path));
    else assert.match(pair[1].output[0].text, /declined/);

    const b = stream(next, "resp_2");
    const message = { type: "message", id: "msg_2", role: "assistant" };
    const prefix = choice === "allow" ? "已写入" : "已取消";
    const part = { type: "output_text", text: prefix + "📝。", annotations: [] };
    const field = { item_id: message.id, content_index: 0 };
    const answer = () => c.updates(sid, "agent_message_chunk").map((m) => m.content.text).join("");
    b.send("output_item.added", { item: { ...message, status: "in_progress", content: [] } });
    b.send("content_part.added", { ...field, part: { ...part, text: "" } });
    b.send("output_text.delta", { ...field, delta: prefix }, "已");
    await c.wait("text before completion", () => answer() === prefix);
    b.send("output_text.delta", { ...field, delta: "📝。" }, "📝");
    b.send("output_text.done", { ...field, text: part.text });
    b.send("content_part.done", { ...field, part });
    b.finish({ ...message, status: "completed", content: [part] });
    await c.idle(sid);
    assert.equal(answer(), part.text);
    assert.equal(c.updates(sid, "usage_update").at(-1).used, 144);
    assert.equal(c.frames.filter((frame) => frame.method === "session/request_permission").length, 1);
    assert.equal(existsSync(path), choice === "allow");
  });
}

test("independent siblings share the Responses cache key and stable prefix, with separate task inputs", async t => {
  const c = await fixture(t, { protocol: "responses" });
  const sid = await c.session();
  await c.reply(c.prompt(sid, "root-request"));
  const root = await c.model();
  async function launch(request, id, type = "general-purpose") {
    const s = stream(request, "resp_" + id);
    const args = { type, description: id, prompt: "private-job-" + id };
    const tool = { type: "function_call", id: "fc_" + id, call_id: id, name: "Agent" };
    s.send("output_item.added", { item: { ...tool, status: "in_progress", arguments: "" } });
    s.finish({ ...tool, status: "completed", arguments: JSON.stringify(args) });
    (await c.permission(sid, id)).allow();
    const pair = [await c.model(), await c.model()];
    const parent = pair.find(r => r.body.input.some(i => i.type === "function_call_output" && i.call_id === id));
    assert.ok(parent);
    return [parent, pair.find(r => r !== parent).body];
  }
  const [first, a] = await launch(root, "alpha");
  const [second, b] = await launch(first, "bravo");
  const [, finder] = await launch(second, "charlie", "finder");
  assert.ok(a.prompt_cache_key);
  assert.equal(a.prompt_cache_key, b.prompt_cache_key);
  assert.notEqual(root.body.prompt_cache_key, a.prompt_cache_key);
  assert.notEqual(finder.prompt_cache_key, a.prompt_cache_key);
  assert.deepEqual(a.tools, b.tools);
  assert.deepEqual(a.instructions, b.instructions);
  const left = JSON.stringify(a.input);
  const right = JSON.stringify(b.input);
  assert.ok(left.includes("private-job-alpha") && right.includes("private-job-bravo"));
  assert.equal(left.slice(0, left.indexOf("private-job-alpha")), right.slice(0, right.indexOf("private-job-bravo")));
  assert.ok(!right.includes("private-job-alpha"));
});

test("fork-context child keeps parent tools, instructions and cache key while blocking nested Agent", async t => {
  const c = await fixture(t, { protocol: "responses" });
  const sid = await c.session();
  await c.reply(c.prompt(sid, "parent-work"));
  const root = await c.model();
  const s = stream(root, "resp_root");
  const args = { type: "general-purpose-fork-context", description: "forked", prompt: "child-job" };
  const tool = { type: "function_call", id: "fc_fork", call_id: "fork_1", name: "Agent" };
  s.send("output_item.added", { item: { ...tool, status: "in_progress", arguments: "" } });
  s.finish({ ...tool, status: "completed", arguments: JSON.stringify(args) });
  (await c.permission(sid, "fork_1")).allow();
  const pair = [await c.model(), await c.model()];
  const parent = pair.find(r => r.body.input.some(i => i.type === "function_call_output" && i.call_id === "fork_1"));
  const child = pair.find(r => r !== parent);
  assert.equal(child.body.prompt_cache_key, root.body.prompt_cache_key);
  assert.equal(child.body.instructions, root.body.instructions);
  assert.deepEqual(child.body.tools, root.body.tools);
  const cs = stream(child, "resp_child");
  const nested = { type: "function_call", id: "fc_nest", call_id: "nest_1", name: "Agent" };
  cs.send("output_item.added", { item: { ...nested, status: "in_progress", arguments: "" } });
  cs.finish({ ...nested, status: "completed", arguments: JSON.stringify({ type: "finder", description: "x", prompt: "y" }) });
  const blocked = await c.model();
  const out = blocked.body.input.find(i => i.type === "function_call_output" && i.call_id === "nest_1");
  assert.match(out.output[0].text, /cannot invoke Agent/i);
  const endParent = stream(parent, "resp_p2");
  endParent.finish({ type: "message", id: "m_p", role: "assistant", status: "completed", content: [{ type: "output_text", text: "ok", annotations: [] }] });
  const endChild = stream(blocked, "resp_c2");
  endChild.finish({ type: "message", id: "m_c", role: "assistant", status: "completed", content: [{ type: "output_text", text: "done", annotations: [] }] });
});

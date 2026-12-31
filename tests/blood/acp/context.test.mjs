import assert from "node:assert/strict";
import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fixture } from "./harness.mjs";

function userText(body) {
  return body.messages.filter(m => m.role === "user")
    .flatMap(m => typeof m.content === "string" ? m.content : m.content.map(p => p.text)).join("\n");
}

for (const type of ["finder", "general-purpose", "code-reviewer", "code-maintenance-reviewer"]) {
  test(`ACP keeps the parent prefix stable and scopes ${type} context`, async t => {
    const c = await fixture(t);
    const sid = await c.session();
    writeFileSync(join(c.cwd, "AGENTS.md"), "project-rule");
    for (let i = 0; i < 42; i++) {
      const name = `example-${i}`;
      const dir = join(c.cwd, ".agents", "skills", name);
      mkdirSync(dir, { recursive: true });
      writeFileSync(join(dir, "SKILL.md"), `---\nname: ${name}\ndescription: Search ${"test ".repeat(65)}code\n---\nprivate-body-${i}`);
    }
    await c.reply(c.prompt(sid, "parent-request"));
    const first = await c.model();
    const catalog = userText(first.body).split("<available_skills>")[1].split("</available_skills>")[0];
    assert.ok(Array.from(catalog.trim()).length <= 64000 * 0.08);
    assert.equal([...catalog.matchAll(/<skill name="example-\d+"[^>]*>Search [^<]*code<\/skill>/g)].length, 42);
    assert.doesNotMatch(userText(first.body), /private-body/);
    assert.ok(first.body.tools.some(t => t.function.name === "Agent"));
    first.tools({ id: "delegate", name: "Agent", args: { type, description: "inspect project", prompt: "child-request" } });
    (await c.permission(sid, "delegate")).allow();
    const requests = [await c.model(), await c.model()];
    const parent = requests.find(r => userText(r.body).includes("parent-request"));
    const child = requests.find(r => userText(r.body).includes("child-request"));
    assert.deepEqual(parent.body.tools, first.body.tools);
    assert.deepEqual(parent.body.messages.slice(0, first.body.messages.length), first.body.messages);
    assert.equal(userText(parent.body).split("<available_skills>").length, 2);
    assert.match(userText(child.body), /project-rule/);
    assert.doesNotMatch(userText(child.body), /private-body/);
    const names = child.body.tools.map(t => t.function.name);
    assert.ok(!names.includes("Agent"));
    const system = child.body.messages[0].content;
    assert.doesNotMatch(system, /type="finder"|type="code-reviewer"|share brief progress/);
    if (type !== "general-purpose") {
      assert.doesNotMatch(userText(child.body), /No auto memory file yet/);
      assert.match(system, /read-only/);
    }
    if (type.endsWith("reviewer")) {
      assert.match(system, /insufficient evidence/);
      assert.doesNotMatch(system, /Confidence:/);
    }
    if (type === "finder") {
      assert.deepEqual(names.toSorted(), ["Bash", "ManageShell", "Read", "ReadBoard"]);
      assert.doesNotMatch(system, /MessagePeer|ManageTasks/);
      assert.match(system, /grep/);
    }
    parent.finish("ok");
    child.finish("ok");
  });
}

test("ACP publishes the task list without echoing it into the tool receipt", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "outline a verification plan"));
  let request = await c.model();
  for (const [id, todos] of [
    ["create", [{ content: "Check the saved file", status: "in_progress" }]],
    ["clear", []],
  ]) {
    request.tools({ id, name: "TodoWrite", args: { todos } });
    request = await c.model();
    const receipt = request.body.messages.at(-1);
    assert.equal(receipt.tool_call_id, id);
    assert.equal(receipt.content, todos.length ? "Task list updated." : "Task list cleared.");
    assert.deepEqual(c.updates(sid, "plan_update").at(-1).plan.entries, todos.map(item => ({ ...item, priority: "medium" })));
  }
  request.finish("done");
  await c.idle(sid);
});

test("the diagram tutorial enters context only on demand", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "hello"));
  const first = await c.model();
  assert.match(userText(first.body), /name="klaude-visuals"/);
  assert.doesNotMatch(JSON.stringify(first.body.messages), /sequenceDiagram|show-me-\{description\}/);
  first.finish("hello");
  await c.idle(sid);
  await c.reply(c.prompt(sid, "/skill:klaude-visuals explain the CLI"));
  const next = await c.model();
  assert.match(userText(next.body), /sequenceDiagram/);
  next.finish("done");
});

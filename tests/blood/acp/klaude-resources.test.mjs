import assert from "node:assert/strict";
import { appendFileSync, existsSync, mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fixture } from "./harness.mjs";

for (const override of [false, true]) {
  test(`Finder uses the ${override ? "explicit call selector" : "configured role model"} in actual ACP requests`, async t => {
    const c = await fixture(t);
    appendFileSync(c.configPath, "\nsub_agent_models: {finder: tiny@fixture}\n");
    const sid = await c.session();
    await c.reply(c.prompt(sid, "parent request"));
    const first = await c.model();
    const args = { type: "finder", description: "inspect", prompt: "find the entry point" };
    if (override) args.model = "local@fixture";
    first.tools({ id: "delegate", name: "Agent", args });
    (await c.permission(sid, "delegate")).allow();
    const requests = [await c.model(), await c.model()];
    const parent = requests.find(r => r.body.tools.some(tool => tool.function.name === "Agent"));
    const child = requests.find(r => r !== parent);
    assert.equal(parent.body.model, "offline-main");
    assert.equal(child.body.model, override ? "offline-main" : "offline-tiny");
    parent.finish("ok");
    child.finish("ok");
  });
}

test("Klaude resources use live, redacted settings and only bundled help topics", async t => {
  const c = await fixture(t);
  const dir = join(c.cwd, ".agents/skills/example");
  mkdirSync(dir, { recursive: true });
  writeFileSync(join(dir, "SKILL.md"), "---\nname: example\ndescription: local\n---\nPrivate skill body");
  const sid = await c.session();
  assert.equal(existsSync(join(c.configPath, "../skills/klaude-config")), false);
  await c.reply(c.prompt(sid, "inspect settings"));
  const first = await c.model();
  const agent = first.body.tools.find(row => row.function?.name === "Agent");
  assert.match(agent.function.description, /klaude:\/\/models/);
  assert.doesNotMatch(agent.function.description, /tiny|offline-main|fixture/);
  const topics = ["help", "models", "config", "config/schema", "providers", "skills", "help/agents", "help/../config"];
  const calls = topics.map((topic, i) => ({ id: "read" + i, name: "Read", args: { file_path: "klaude://" + topic } }));
  first.tools(...calls);
  for (const call of calls) (await c.permission(sid, call.id)).allow();
  const next = await c.model();
  const outputs = calls.map(call => next.body.messages.find(m => m.tool_call_id === call.id)?.content);
  assert.doesNotMatch(outputs.join("\n"), /fake-acp-only|127\.0\.0\.1|Private skill body/);
  for (const [i, pattern] of [/klaude:\/\/config/, /tiny@fixture/, /local@fixture/, /preferred_provider/, /fixture/, /example/, /klaude run/, /Unknown Klaude resource/].entries()) {
    assert.match(outputs[i], pattern);
  }
  next.finish("done");
  await c.idle(sid);
  appendFileSync(c.configPath, "      - model_name: added-model\n        model_id: test-new\nsub_agent_model_decision_tree: custom-guidance\n");
  await c.reply(c.prompt(sid, "check updated catalog"));
  const again = await c.model();
  assert.deepEqual(again.body.tools.find(row => row.function?.name === "Agent"), agent);
  again.tools({id: "after", name: "Read", args: {file_path: "klaude://models"}});
  (await c.permission(sid, "after")).allow();
  const final = await c.model();
  const models = final.body.messages.find(m => m.tool_call_id === "after").content;
  assert.match(models, /added-model@fixture/);
  assert.match(models, /custom-guidance/);
  final.finish("done");
  await c.idle(sid);
});

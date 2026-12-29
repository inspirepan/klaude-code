import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const checker = fileURLToPath(new URL("../../../scripts/blood-layers.mjs", import.meta.url));

function check(input, ...args) {
  const result = spawnSync(process.execPath, [checker, ...args], {
    input: JSON.stringify(input), encoding: "utf8",
  });
  assert.ifError(result.error);
  return result;
}

const graph = {
  deps: [{ from: "cli", to: "runtime" }, { from: "runtime", to: "flow" },
    { from: "flow", to: "common" }, { from: "tui", to: ".blood/pkgs/terminal" }],
  cycles: [], skipped: 0,
};

test("the CLI can compose modules and external packages stay outside local rules", () => {
  const result = check(graph);
  assert.equal(result.status, 0, result.stderr);
});

test("the runtime cannot depend on its host or UI and shared types cannot import the runtime", () => {
  const deps = [{ from: "runtime", to: "cli" }, { from: "runtime", to: "tui" },
    { from: "common", to: "runtime" }, { from: "cli", to: "unknown" }];
  const result = check({ ...graph, deps });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /Forbidden dependency runtime -> cli/);
  assert.match(result.stderr, /Forbidden dependency runtime -> tui/);
  assert.match(result.stderr, /Forbidden dependency common -> runtime/);
  assert.match(result.stderr, /Unclassified dependency cli -> unknown/);
});

test("a cycle or a truncated compiler map cannot pass", () => {
  for (const patch of [{ skipped: 1 }, { deps: [] }, { cycles: [["runtime", "flow", "runtime"]] }]) {
    const result = check({ ...graph, ...patch });
    assert.equal(result.status, 1);
    assert.match(result.stderr, patch.cycles ? /Cycle through runtime/ : /Incomplete Blood dependency graph/);
  }
});

test("the entry namespace cannot leak into a module or hide an absent module", () => {
  const result = check([
    { name: "klaude.bad", file: "runtime/loop.blood" },
    { name: "flow.Turn", file: "flow/turn.blood" },
    { name: "flow.ToolCall", file: "common/tool_call.blood" },
    { name: "other.ignored", file: ".blood/pkgs/external/lib.blood" },
  ], "--names");
  assert.equal(result.status, 1);
  assert.match(result.stderr, /Unexpected namespace klaude in runtime\/loop.blood/);
  assert.match(result.stderr, /Missing Blood module cli/);
  assert.doesNotMatch(result.stderr, /Unexpected namespace (flow|other)|Missing Blood module (flow|common)/);
});

import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { test } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { fixture } from "./harness.mjs";

const messages = r => JSON.stringify(r.body.messages);
const toolNames = r => (r.body.tools ?? []).map(t => t.function.name);
const receipt = (r, id) => r.body.messages.find(m => m.tool_call_id === id)?.content;
const swarm = (id, args) => ({ id, name: "Swarm", args });

function readSwarm(c, sid) {
  return JSON.parse(readFileSync(c.sessionPath(sid, "swarm.json"), "utf8"));
}

function readBoard(c, sid) {
  return JSON.parse(readFileSync(c.sessionPath(sid, "swarm-board.json"), "utf8"));
}

function memberOf(c, sid, name) {
  return readSwarm(c, sid).members.find(m => m.name === name);
}

function initGit(cwd) {
  writeFileSync(join(cwd, "README.md"), "hello swarm\n");
  for (const args of [
    ["init"],
    ["config", "user.email", "qa@example.com"],
    ["config", "user.name", "QA"],
    ["add", "."],
    ["commit", "-m", "init"],
  ]) {
    execFileSync("git", args, { cwd, stdio: "ignore" });
  }
}

async function waitUntil(label, read, timeoutMs = 6000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const value = read();
    if (value !== undefined && value !== false) return value;
    await delay(20);
  }
  assert.fail(`Timeout waiting for ${label}`);
}

async function invoke(c, sid, stream, tool) {
  stream.tools(tool);
  (await c.permission(sid, tool.id)).allow();
  return c.model();
}

async function collectModels(c, count) {
  const out = [];
  for (let i = 0; i < count; i++) out.push(await c.model());
  return out;
}

function findWorker(requests, name) {
  const found = requests.find(r => messages(r).includes(`You are @${name} (`));
  assert.ok(found, `Missing model request for worker @${name}`);
  return found;
}

function findByReceipt(requests, id) {
  const found = requests.find(r => receipt(r, id) !== undefined);
  assert.ok(found, `Missing model request with receipt ${id}`);
  return found;
}

async function quietFinish(c, permSid, stream, postId, body, finalText = "done") {
  const after = await invoke(c, permSid, stream, swarm(postId, { action: "post", body }));
  assert.match(receipt(after, postId), /^Posted #\d+/);
  after.finish(finalText);
}

test("Swarm is always available without /swarm, auto-activates on use, and /swarm acts as a coordinator prompt", async t => {
  const c = await fixture(t);
  const direct = await c.session();
  await c.reply(c.prompt(direct, "coordinate two parallel checks"));
  const directReq = await c.model();
  assert.equal(toolNames(directReq).includes("Swarm"), true);
  assert.equal(toolNames(directReq).some(n => ["PostBoard", "ReadBoard", "ListPeers", "MessagePeer"].includes(n)), false);
  const swarmDef = directReq.body.tools.find(tool => tool.function.name === "Swarm");
  assert.deepEqual(swarmDef.function.parameters.properties.action.enum, [
    "add", "post", "board", "status", "models", "model", "kill", "title", "monitor",
  ]);
  assert.equal(existsSync(c.sessionPath(direct, "swarm.json")), false);

  const listed = await invoke(c, direct, directReq, swarm("m1", { action: "models" }));
  assert.match(receipt(listed, "m1"), /local@fixture/);
  assert.match(receipt(listed, "m1"), /tiny@fixture/);
  assert.equal(existsSync(c.sessionPath(direct, "swarm.json")), false);

  const titled = await invoke(c, direct, listed, swarm("t1", { action: "title", title: "Release v2", goal: "Ship v2 cleanly" }));
  assert.match(receipt(titled, "t1"), /Release v2/);
  assert.equal(readSwarm(c, direct).active, true);
  assert.equal(readSwarm(c, direct).title, "Release v2");
  assert.equal(readSwarm(c, direct).goal, "Ship v2 cleanly");

  const monOn = await invoke(c, direct, titled, swarm("mon1", { action: "monitor", interval_s: 45 }));
  assert.match(receipt(monOn, "mon1"), /45s/);
  assert.equal(readSwarm(c, direct).monitor_interval_s, 45);

  const monOff = await invoke(c, direct, monOn, swarm("mon2", { action: "monitor", interval_s: 0 }));
  assert.match(receipt(monOff, "mon2"), /disabled/i);
  assert.equal(readSwarm(c, direct).monitor_interval_s, 0);

  const st = await invoke(c, direct, monOff, swarm("s1", { action: "status" }));
  assert.match(receipt(st, "s1"), /Swarm: Release v2/);
  assert.match(receipt(st, "s1"), /Ship v2 cleanly/);
  assert.match(receipt(st, "s1"), /Members: none/);
  st.finish("ready");
  await c.idle(direct);

  const from = c.frames.length;
  await c.reply(c.prompt(direct, "/swarm status"));
  const notice = await c.wait("swarm status notice", () =>
    c.updates(direct, "notice", from).find(u => /Swarm active: 0 member\(s\)/.test(u.text ?? u.body ?? JSON.stringify(u))));
  assert.ok(notice);
  assert.equal(c.requests.length, 0);

  const sid = await c.session();
  const commands = c.updates(sid, "available_commands_update").flatMap(u => u.availableCommands ?? []);
  assert.ok(commands.some(cmd => cmd.name === "swarm"));
  await c.reply(c.prompt(sid, "/swarm ship swarm feature"));
  const first = await c.model();
  assert.equal(toolNames(first).includes("Swarm"), true);
  assert.match(messages(first), /ship swarm feature/);
  assert.equal(existsSync(c.sessionPath(sid, "swarm.json")), false);
  first.finish("planned");
  await c.idle(sid);
});

test("share and branch workspaces stay isolated, persist across waiting, auto-post once, and clean up on kill", async t => {
  const c = await fixture(t);
  initGit(c.cwd);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "/swarm workspace isolation"));
  const coord1 = await c.model();

  coord1.tools(swarm("add-share", { action: "add", name: "share-w", brief: "edit in share", workspace: "share" }));
  (await c.permission(sid, "add-share")).allow();
  const pair1 = await collectModels(c, 2);
  const coord2 = findByReceipt(pair1, "add-share");
  const shareReq = findWorker(pair1, "share-w");
  assert.match(receipt(coord2, "add-share"), /Added @share-w/);

  const shareMeta = memberOf(c, sid, "share-w");
  assert.equal(shareMeta.workspace, "share");
  assert.equal(shareMeta.state, "working");
  assert.notEqual(shareMeta.work_dir, c.cwd);
  assert.equal(existsSync(shareMeta.worktree_path), true);
  assert.equal(existsSync(join(shareMeta.work_dir, "README.md")), true);
  assert.equal(statSync(join(shareMeta.worktree_path, ".git")).isFile(), true);

  coord2.finish("waiting-for-share");
  await c.idle(sid);

  shareReq.finish("share-auto-reply");
  await waitUntil("share-w waiting", () => memberOf(c, sid, "share-w").state === "waiting");
  assert.equal(existsSync(shareMeta.worktree_path), true);

  const coord3 = await c.model();
  assert.match(messages(coord3), /<swarm-post id=\\"\d+\\" from=\\"@share-w\\" kind=\\"post\\">/);
  assert.match(messages(coord3), /@coordinator share-auto-reply/);
  assert.deepEqual(shareReq.body.tools, coord1.body.tools);
  assert.deepEqual(shareReq.body.messages[0], coord1.body.messages[0]);
  const boardAfterAuto = readBoard(c, sid);
  assert.ok(boardAfterAuto.some(p => p.sender === "share-w" && p.body.includes("@coordinator share-auto-reply")));

  coord3.tools(swarm("add-branch", { action: "add", name: "branch-w", brief: "edit in branch", workspace: "branch" }));
  (await c.permission(sid, "add-branch")).allow();
  const pair2 = await collectModels(c, 2);
  const coord4 = findByReceipt(pair2, "add-branch");
  const branchReq = findWorker(pair2, "branch-w");

  const branchMeta = memberOf(c, sid, "branch-w");
  assert.equal(branchMeta.workspace, "branch");
  assert.equal(branchMeta.state, "working");
  assert.equal(existsSync(branchMeta.worktree_path), true);
  assert.equal(statSync(join(branchMeta.worktree_path, ".git")).isDirectory(), true);
  const branchGitDir = resolve(branchMeta.work_dir, execFileSync("git", ["rev-parse", "--git-common-dir"], { cwd: branchMeta.work_dir, encoding: "utf8" }).trim());
  const rootGitDir = resolve(c.cwd, execFileSync("git", ["rev-parse", "--git-common-dir"], { cwd: c.cwd, encoding: "utf8" }).trim());
  assert.notEqual(branchGitDir, rootGitDir);

  coord4.finish("waiting-for-branch");
  await c.idle(sid);

  branchReq.tools(swarm("b-post", { action: "post", body: "@coordinator branch-explicit-post" }));
  (await c.permission(sid, "b-post")).allow();
  const pair3 = await collectModels(c, 2);
  const branchAfterPost = findByReceipt(pair3, "b-post");
  const coord5 = pair3.find(r => r !== branchAfterPost);
  assert.match(messages(coord5), /branch-explicit-post/);

  branchAfterPost.finish("non-auto-posted-summary");
  await waitUntil("branch-w waiting", () => memberOf(c, sid, "branch-w").state === "waiting");
  assert.equal(existsSync(branchMeta.worktree_path), true);
  assert.equal(readBoard(c, sid).some(p => p.body.includes("non-auto-posted-summary")), false);

  const killedShare = await invoke(c, sid, coord5, swarm("k1", { action: "kill", name: "share-w" }));
  assert.match(receipt(killedShare, "k1"), /Killed @share-w/);
  assert.equal(memberOf(c, sid, "share-w").state, "killed");
  assert.equal(existsSync(shareMeta.worktree_path), false);

  const killedBranch = await invoke(c, sid, killedShare, swarm("k2", { action: "kill", name: "branch-w" }));
  assert.match(receipt(killedBranch, "k2"), /Killed @branch-w/);
  assert.equal(memberOf(c, sid, "branch-w").state, "killed");
  assert.equal(existsSync(branchMeta.worktree_path), false);

  const noRevive = await invoke(c, sid, killedBranch, swarm("p-dead", { action: "post", body: "@share-w wake up" }));
  assert.match(receipt(noRevive, "p-dead"), /permanently killed/);
  assert.equal(memberOf(c, sid, "share-w").state, "killed");
  assert.equal(c.requests.length, 0);

  noRevive.finish("all-cleaned");
  await c.idle(sid);
});

test("sharded tasks, n copies, @worker/@group/@all mentions, and board pagination work end to end", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "/swarm fanout coordination"));
  const coord1 = await c.model();

  coord1.tools(swarm("add-shards", { action: "add", name: "shard", brief: "base-brief", tasks: ["slice-alpha", "slice-beta"] }));
  (await c.permission(sid, "add-shards")).allow();
  const shardBatch = await collectModels(c, 3);
  const coord2 = findByReceipt(shardBatch, "add-shards");
  const s1 = findWorker(shardBatch, "shard-1");
  const s2 = findWorker(shardBatch, "shard-2");
  assert.match(messages(s1), /base-brief[\s\S]*slice-alpha/);
  assert.match(messages(s2), /base-brief[\s\S]*slice-beta/);
  await quietFinish(c, sid, s1, "s1-p", "shard-1-ready");
  await quietFinish(c, sid, s2, "s2-p", "shard-2-ready");
  await waitUntil("shards waiting", () =>
    memberOf(c, sid, "shard-1").state === "waiting" && memberOf(c, sid, "shard-2").state === "waiting");

  coord2.tools(swarm("add-copies", { action: "add", name: "copy", brief: "same-brief", n: 2 }));
  (await c.permission(sid, "add-copies")).allow();
  const copyBatch = await collectModels(c, 3);
  const coord3 = findByReceipt(copyBatch, "add-copies");
  const c1 = findWorker(copyBatch, "copy-1");
  const c2 = findWorker(copyBatch, "copy-2");
  assert.match(messages(c1), /same-brief/);
  assert.match(messages(c2), /same-brief/);
  await quietFinish(c, sid, c1, "c1-p", "copy-1-ready");
  await quietFinish(c, sid, c2, "c2-p", "copy-2-ready");
  await waitUntil("copies waiting", () =>
    memberOf(c, sid, "copy-1").state === "waiting" && memberOf(c, sid, "copy-2").state === "waiting");

  coord3.tools(swarm("ping-group", { action: "post", body: "@shard group-wakeup" }));
  (await c.permission(sid, "ping-group")).allow();
  const groupBatch = await collectModels(c, 3);
  const coord4 = findByReceipt(groupBatch, "ping-group");
  assert.match(receipt(coord4, "ping-group"), /@shard-1/);
  assert.match(receipt(coord4, "ping-group"), /@shard-2/);
  const gs1 = findWorker(groupBatch, "shard-1");
  const gs2 = findWorker(groupBatch, "shard-2");
  assert.match(messages(gs1), /group-wakeup/);
  assert.match(messages(gs2), /group-wakeup/);
  await quietFinish(c, sid, gs1, "gs1-p", "shard-1-ack");
  await quietFinish(c, sid, gs2, "gs2-p", "shard-2-ack");
  await waitUntil("shards waiting again", () =>
    memberOf(c, sid, "shard-1").state === "waiting" && memberOf(c, sid, "shard-2").state === "waiting");

  coord4.tools(swarm("ping-one", { action: "post", body: "@copy-1 solo-wakeup" }));
  (await c.permission(sid, "ping-one")).allow();
  const oneBatch = await collectModels(c, 2);
  const coord5 = findByReceipt(oneBatch, "ping-one");
  const oc1 = findWorker(oneBatch, "copy-1");
  assert.match(messages(oc1), /solo-wakeup/);
  await quietFinish(c, sid, oc1, "oc1-p", "copy-1-ack");
  await waitUntil("copy-1 waiting", () => memberOf(c, sid, "copy-1").state === "waiting");

  coord5.tools(swarm("ping-all", { action: "post", body: "@all broadcast-wakeup" }));
  (await c.permission(sid, "ping-all")).allow();
  const allBatch = await collectModels(c, 5);
  const coord6 = findByReceipt(allBatch, "ping-all");
  for (const name of ["shard-1", "shard-2", "copy-1", "copy-2"]) {
    const req = findWorker(allBatch, name);
    assert.match(messages(req), /broadcast-wakeup/);
    await quietFinish(c, sid, req, `all-${name}`, `${name}-all-ack`);
  }
  await waitUntil("all four waiting", () =>
    ["shard-1", "shard-2", "copy-1", "copy-2"].every(name => memberOf(c, sid, name).state === "waiting"));

  const page1 = await invoke(c, sid, coord6, swarm("b1", { action: "board", after: 0, limit: 3 }));
  const r1 = receipt(page1, "b1");
  assert.match(r1, /#1 \[/);
  assert.match(r1, /#2 \[/);
  assert.match(r1, /#3 \[/);
  assert.match(r1, /after=3/);
  assert.doesNotMatch(r1, /#4 \[/);

  const page2 = await invoke(c, sid, page1, swarm("b2", { action: "board", after: 3, limit: 2 }));
  const r2 = receipt(page2, "b2");
  assert.doesNotMatch(r2, /#3 \[/);
  assert.match(r2, /#4 \[/);
  assert.match(r2, /#5 \[/);
  assert.doesNotMatch(r2, /#6 \[/);

  page2.finish("fanout-complete");
  await c.idle(sid);
});

test("fork copies conversation history, worker helpers enforce ownership, and killing owner spares helpers", async t => {
  const c = await fixture(t, { initialize: false });
  await c.initialize({ name: "t3-code", version: "0.0.0" });
  const sid = await c.session();

  await c.reply(c.prompt(sid, "seed-prompt-alpha-99"));
  const seed = await c.model();
  seed.finish("seed-answer-beta-88");
  await c.idle(sid);

  await c.reply(c.prompt(sid, "/swarm fork and helpers"));
  const coord1 = await c.model();

  coord1.tools(swarm("add-lead", { action: "add", name: "lead", brief: "coordinate helpers", fork: "coordinator" }));
  (await c.permission(sid, "add-lead")).allow();
  const pair1 = await collectModels(c, 2);
  const coord2 = findByReceipt(pair1, "add-lead");
  const leadReq = findWorker(pair1, "lead");
  const leadSid = memberOf(c, sid, "lead").session_id;
  assert.match(messages(leadReq), /seed-prompt-alpha-99/);
  assert.match(messages(leadReq), /seed-answer-beta-88/);
  assert.deepEqual(leadReq.body.tools, coord1.body.tools);
  assert.deepEqual(leadReq.body.messages.slice(0, coord1.body.messages.length), coord1.body.messages);

  coord2.tools(swarm("add-other", { action: "add", name: "other", brief: "independent worker" }));
  (await c.permission(sid, "add-other")).allow();
  const pair2 = await collectModels(c, 2);
  const coord3 = findByReceipt(pair2, "add-other");
  const otherReq = findWorker(pair2, "other");
  const otherSid = memberOf(c, sid, "other").session_id;
  assert.doesNotMatch(messages(otherReq), /seed-answer-beta-88/);
  await quietFinish(c, otherSid, otherReq, "other-p", "other-ready");
  await waitUntil("other waiting", () => memberOf(c, sid, "other").state === "waiting");

  leadReq.tools(swarm("spawn-ha", { action: "add", name: "helper-a", brief: "help task a" }));
  (await c.permission(leadSid, "spawn-ha")).allow();
  const pair3 = await collectModels(c, 2);
  const lead2 = findByReceipt(pair3, "spawn-ha");
  const helperAReq = findWorker(pair3, "helper-a");
  const helperASid = memberOf(c, sid, "helper-a").session_id;
  assert.equal(memberOf(c, sid, "helper-a").owner, "lead");
  await quietFinish(c, helperASid, helperAReq, "ha-p", "helper-a-ready");
  await waitUntil("helper-a waiting", () => memberOf(c, sid, "helper-a").state === "waiting");

  const deniedKill = await invoke(c, leadSid, lead2, swarm("bad-kill", { action: "kill", name: "other" }));
  assert.match(receipt(deniedKill, "bad-kill"), /Not authorized to kill @other/);
  assert.equal(memberOf(c, sid, "other").state, "waiting");

  const ownKill = await invoke(c, leadSid, deniedKill, swarm("ok-kill", { action: "kill", name: "helper-a" }));
  assert.match(receipt(ownKill, "ok-kill"), /Killed @helper-a/);
  assert.equal(memberOf(c, sid, "helper-a").state, "killed");

  ownKill.tools(swarm("spawn-hb", { action: "add", name: "helper-b", brief: "help task b", fork: "lead" }));
  (await c.permission(leadSid, "spawn-hb")).allow();
  const pair4 = await collectModels(c, 2);
  const lead3 = findByReceipt(pair4, "spawn-hb");
  const helperBReq = findWorker(pair4, "helper-b");
  const helperBSid = memberOf(c, sid, "helper-b").session_id;
  assert.equal(memberOf(c, sid, "helper-b").owner, "lead");
  assert.match(messages(helperBReq), /seed-answer-beta-88/);
  await quietFinish(c, helperBSid, helperBReq, "hb-p", "helper-b-ready");
  await waitUntil("helper-b waiting", () => memberOf(c, sid, "helper-b").state === "waiting");

  await quietFinish(c, leadSid, lead3, "lead-p", "lead-finished");
  await waitUntil("lead waiting", () => memberOf(c, sid, "lead").state === "waiting");

  const killedLead = await invoke(c, sid, coord3, swarm("kill-lead", { action: "kill", name: "lead" }));
  assert.match(receipt(killedLead, "kill-lead"), /Killed @lead/);
  assert.equal(memberOf(c, sid, "lead").state, "killed");
  assert.equal(memberOf(c, sid, "helper-b").state, "waiting");

  killedLead.tools(swarm("ping-hb", { action: "post", body: "@helper-b confirm-still-alive" }));
  (await c.permission(sid, "ping-hb")).allow();
  const pair5 = await collectModels(c, 2);
  const coord4 = findByReceipt(pair5, "ping-hb");
  const hbAlive = findWorker(pair5, "helper-b");
  assert.match(messages(hbAlive), /confirm-still-alive/);
  await quietFinish(c, helperBSid, hbAlive, "hb-p2", "helper-b-still-here");
  await waitUntil("helper-b waiting after ping", () => memberOf(c, sid, "helper-b").state === "waiting");

  coord4.finish("helpers-verified");
  await c.idle(sid);
});

test("in-place model switch preserves worker history, rejects killed workers, and restart revives stopped workers", async t => {
  const c = await fixture(t);
  const sid = await c.session();
  await c.reply(c.prompt(sid, "/swarm verify model switching and resume"));
  const coord1 = await c.model();

  coord1.tools(swarm("add-coder", { action: "add", name: "coder", brief: "remember-secret-777" }));
  (await c.permission(sid, "add-coder")).allow();
  const pair1 = await collectModels(c, 2);
  const coord2 = findByReceipt(pair1, "add-coder");
  const coder1 = findWorker(pair1, "coder");
  assert.equal(coder1.body.model, "offline-main");
  await quietFinish(c, sid, coder1, "coder-p1", "coder-initial-post", "memorized-777");
  await waitUntil("coder waiting", () => memberOf(c, sid, "coder").state === "waiting");

  const switched = await invoke(c, sid, coord2, swarm("sw-tiny", { action: "model", name: "coder", model: "tiny" }));
  assert.match(receipt(switched, "sw-tiny"), /Switched @coder to tiny@fixture/);
  assert.equal(memberOf(c, sid, "coder").model, "tiny@fixture");
  assert.equal(memberOf(c, sid, "coder").state, "waiting");

  switched.tools(swarm("wake-coder", { action: "post", body: "@coder confirm-tiny-switch" }));
  (await c.permission(sid, "wake-coder")).allow();
  const pair2 = await collectModels(c, 2);
  const coord3 = findByReceipt(pair2, "wake-coder");
  const coder2 = findWorker(pair2, "coder");
  assert.equal(coder2.body.model, "offline-tiny");
  assert.match(messages(coder2), /remember-secret-777/);
  assert.match(messages(coder2), /memorized-777/);
  assert.match(messages(coder2), /switched to tiny@fixture/);
  await quietFinish(c, sid, coder2, "coder-p2", "coder-tiny-post", "reply-from-tiny");
  await waitUntil("coder waiting on tiny", () => memberOf(c, sid, "coder").state === "waiting");

  coord3.tools(swarm("add-temp", { action: "add", name: "temp", brief: "short-lived" }));
  (await c.permission(sid, "add-temp")).allow();
  const pair3 = await collectModels(c, 2);
  const coord4 = findByReceipt(pair3, "add-temp");
  const tempReq = findWorker(pair3, "temp");
  await quietFinish(c, sid, tempReq, "temp-p", "temp-done");
  await waitUntil("temp waiting", () => memberOf(c, sid, "temp").state === "waiting");

  const killedTemp = await invoke(c, sid, coord4, swarm("kill-temp", { action: "kill", name: "temp" }));
  assert.equal(memberOf(c, sid, "temp").state, "killed");
  const rejectKilled = await invoke(c, sid, killedTemp, swarm("sw-dead", { action: "model", name: "temp", model: "tiny" }));
  assert.match(receipt(rejectKilled, "sw-dead"), /permanently killed/);

  rejectKilled.finish("before-restart");
  await c.idle(sid);

  const next = await c.restart();
  await next.call("session/resume", { sessionId: sid, cwd: c.cwd });
  assert.equal(memberOf(next, sid, "coder").state, "stopped");
  assert.equal(memberOf(next, sid, "temp").state, "killed");

  const from = next.frames.length;
  await next.reply(next.prompt(sid, "/swarm post @coder revive-after-restart"));
  const notice = await next.wait("post notice", () =>
    next.updates(sid, "notice", from).find(u => /Posted #\d+ -> @coder/.test(u.text ?? u.body ?? JSON.stringify(u))));
  assert.ok(notice);

  const revived = await next.model();
  assert.equal(revived.body.model, "offline-tiny");
  assert.match(messages(revived), /remember-secret-777/);
  assert.match(messages(revived), /reply-from-tiny/);
  assert.match(messages(revived), /revive-after-restart/);
  await quietFinish(next, sid, revived, "coder-p3", "coder-revived-post", "revived-final-answer");
  await waitUntil("coder waiting after revive", () => memberOf(next, sid, "coder").state === "waiting");

  const outFrom = next.frames.length;
  await next.reply(next.prompt(sid, "/swarm output coder"));
  const outNotice = await next.wait("output notice", () =>
    next.updates(sid, "notice", outFrom).find(u => /revived-final-answer/.test(u.text ?? u.body ?? JSON.stringify(u))));
  assert.ok(outNotice);
});

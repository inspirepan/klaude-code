// Run from the repository root with node tests/blood/mcp/check.mjs [--interop] [--asan].
import { spawnSync } from "node:child_process";
import { cpSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { frozenPackages } from "../packages.mjs";

const here = fileURLToPath(new URL(".", import.meta.url));
const root = resolve(here, "../../..");
const stage = mkdtempSync(join(tmpdir(), "klaude-mcp-"));
try {
  const home = join(stage, "home");
  const cwd = join(stage, "src");
  mkdirSync(home);
  mkdirSync(cwd);
  for (const part of ["common", "mcp", "package.lock"]) {
    cpSync(join(root, "blood", part), join(cwd, part), { recursive: true });
  }
  const manifest = readFileSync(join(root, "blood/package.blood"), "utf8");
  writeFileSync(join(cwd, "package.blood"), manifest.replace(
    /^        common: Link .*$/m, '        common: Link { c_sources: ["mcp/posix.c"] }',
  ));
  cpSync(join(here, "mcp_tests.blood"), join(cwd, "mcp/mcp_tests.blood"));
  if (process.argv.includes("--interop")) {
    for (const part of ["llm", "session"]) {
      cpSync(join(root, "blood", part), join(cwd, part), {
        recursive: true, filter: (path) => !path.endsWith("_tests.blood"),
      });
    }
    cpSync(join(here, "interop_tests.blood"), join(cwd, "mcp/interop_tests.blood"));
  }
  symlinkSync(process.execPath, join(home, "mock node"));
  cpSync(join(here, "mock.mjs"), join(home, "mock.mjs"));
  const blood = process.env.BLOOD || join(root, "build/toolchain/blood");
  const env = {
    PATH: "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin",
    HOME: home, TMPDIR: stage, MCP_NOT_FOR_CHILD: "fake-parent-only",
    BLOOD_NO_VERDICT_CACHE: "1",
    BLOOD_CACHE_DIR: join(stage, "cache"),
    ...frozenPackages,
  };
  const flags = process.argv.slice(2).filter((arg) => arg !== "--interop");
  for (const command of [["check"], ["test", "--show-output", ...flags]]) {
    const run = spawnSync(blood, [...command, "--frozen"], { cwd, env, encoding: "utf8", timeout: 120_000 });
    if (run.error) throw run.error;
    if ((run.stdout + run.stderr).includes("fake-credential=测试")) throw new Error("MCP credential leaked");
    process.stdout.write(run.stdout);
    process.stderr.write(run.stderr);
    if (run.status !== 0) {
      process.exitCode = run.status ?? 1;
      break;
    }
  }
} finally {
  rmSync(stage, { recursive: true, force: true });
}

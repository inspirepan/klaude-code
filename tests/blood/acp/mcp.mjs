import assert from "node:assert/strict";
import { setTimeout as delay } from "node:timers/promises";
import { appendFileSync, existsSync } from "node:fs";
import { createInterface } from "node:readline";

const input = createInterface({ input: process.stdin });
const tool = {
  name: "echo", description: "Local echo",
  inputSchema: { type: "object", properties: { text: { type: "string" } }, required: ["text"] },
};
let ready = false;
for await (const line of input) {
  const { method, params, id } = JSON.parse(line);
  const reply = (result) => process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, result }) + "\n");
  switch (method) {
    case "initialize":
      assert.ok(process.env.HOME && process.env.PATH);
      reply({ protocolVersion: params.protocolVersion, capabilities: { tools: {} }, serverInfo: { name: "local", version: "1" } });
      break;
    case "notifications/initialized": ready = true; break;
    case "tools/list": assert.ok(ready); reply({ tools: [tool] }); break;
    case "tools/call": {
      assert.equal(params.name, tool.name);
      const value = `${process.env.PREFIX}:${params.arguments.text}`;
      appendFileSync("calls.log", value + "\n");
      if (process.env.WAIT_FOR) {
        while (!existsSync(process.env.WAIT_FOR)) await delay(10);
      }
      reply({ content: [{ type: "text", text: value }] });
      break;
    }
    default: assert.fail(method);
  }
}

# 原生 ACP v2 进程回归

仓库根目录运行，使用 Node.js 内置模块和已编译的 `build/klaude`。

```sh
node --test tests/blood/acp/*.test.mjs
KLAUDE_BIN=/path/to/klaude node --test --test-name-pattern='held prompts' tests/blood/acp/acp.test.mjs
```

- 每次运行先复制二进制。每例启动真实的 `klaude acp`，只传临时 HOME、TMPDIR、系统 PATH、LANG 和仓库的 `KLAUDE_ASSETS`。重启用例保留同一份临时会话。
- 模型使用假密钥和随机回环端口。用例控制 SSE 推进，在请求未结束时发起取消、重试或切换模型。工具和 stdio MCP 在临时工作目录执行。
- T3 覆盖握手扩展、消息分块、用量字段、审批和表单的协议格式。测试不依赖 T3 客户端或历史录制。
- 握手仅声明 stdio MCP。新建或恢复会话时拒绝 HTTP 服务，传空列表后保留内置工具，移除之前的 MCP 工具。
- 重新同步已激活会话时，已批准的 MCP 调用只执行一次，返回后应用新服务器清单。流式回复以原消息 ID 补回已显示的部分，随后接收新的增量。
- `persistence.test.mjs` 验证未打开会话改名、只读写入失败后重试、精确会话 ID、按目录筛选及 50 + 3 条分页。历史恢复和重命名不需要模型请求。
- 另用本机 T3 Code Beta 的 ACP 客户端跑过隔离联调，覆盖范围见[迁移记录](../../../docs/tasks/blood-port/progress.md)。

# ACP 会话用一个 `mcp.Mcp {}`

1. `namespace mcp`，`V` 为 `std.json.Value`。入口提供 `std.sys.Host` 和 `mcp.KcMcp`，manifest 声明 `kc_mcp_*` 并链接 `mcp/posix.c`。活动实例按所有权移动，勿复制或持久化。
2. 仅从已确认的 ACP `session/new` 或 `session/resume` 传入当次完整的 `mcpServers`。省略按空数组处理，恢复时不从历史、环境或模型参数取启动配置。
   - 先检查数组类型，再调用纯函数 `mcp.validate(servers: Vec<V>) -> str`。非空错误串交给 ACP 返回 `-32602`。只接收 `type="stdio"`、唯一服务名、绝对路径命令、字符串参数数组和 `{name,value}` 环境数组。
   - `mcp.start(mut m, servers, cwd)` 替换服务并整批复检。如有一条已发起的调用，待取回结果或取消后再切换至最新清单。工作目录须为绝对路径。直接执行 argv，只传配置中的环境变量，丢弃 stderr。
3. 每个调度周期调用 `mcp.poll(mut m)`，各服务非阻塞读写。`mcp.ready(m) -> bool` 表示所有服务完成列举或失败。
   - `mcp.errors(m) -> Vec<str>` 按配置下标报告脱敏原因。`mcp.tools(m) -> Vec<V>` 就绪后返回可用服务的 `name`、`type="function"`、`description`、`input_schema`。
   - 别名形如 `mcp__t3_code__read_file`，最长 64 个 ASCII 字符。按配置和列举顺序分配冲突后缀，调用时还原原名。断开时撤下对应工具，不重用其别名。
4. 主循环取得外部授权后，每次只调用一次 `mcp.call(mut m, name, args) -> Option<V>`。参数必须是对象。已有调用时，即使名字和参数相同，第二次提交也返回错误。
   - `.None` 表示等待。后续每轮调用 `mcp.poll`，再用 `mcp.take_result(mut m)` 取一次结果。`.Some(data)` 对应 `ToolResultMessage.data`，主循环补 `call_id`。文字和结构化 JSON 进 `output_text`，内联图片进 `parts`。
   - `mcp.cancel(mut m)` 放弃在途调用，不再取回结果。已完整写出的请求发送取消通知并忽略迟到回复，未写完则断开该服务，避免继续提交。
   - 退出时调用 `mcp.close(mut m)`。先关闭管道，未退出的进程组依次收到 TERM、KILL，并回收直接子进程。关闭是同步的，每台服务两段宽限各 150 ms。
5. `mcp.start`、`mcp.poll`、`mcp.call` 需要 `mcp.KcMcp, std.sys.Clock`。`mcp.cancel`、`mcp.close` 仅需 `mcp.KcMcp`。取结果无需服务。发现总时限 15 秒，调用时限 300 秒，帧上限 32 MiB。

## 已验证的范围

- 按 [MCP 握手](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)、[stdio](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)、[工具](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) 和 [取消](https://modelcontextprotocol.io/specification/2025-11-25/basic/utilities/cancellation) 实现。请求版本 `2025-11-25`，兼容服务端协商到 `2025-06-18`、`2025-03-26`、`2024-11-05`。本期只在启动时分页列举。
- 在 macOS arm64、Blood 0.0.26 下通过 `scripts/blood-module mcp`。Clang 严格语法检查通过，临时调用入口下 Blood lint 为 0 项。
- `node tests/blood/mcp/check.mjs` 用临时 HOME、临时缓存、离线 Node mock。开发版、`--release`、`--asan`、`--ubsan` 各通过 10 项 MCP 测试和 1 项共享测试，覆盖握手、ping、分页、别名冲突、调用、取消、错误隔离、脱敏、分段读写、超时及进程回收。
- 加 `--interop` 后 12 项通过，另验证会话编解码和 7 种模型协议的请求构造。没有发出模型请求。
- macOS arm64 在隔离宿主用 T3 Code Beta 0.1.18 的真实 ACP 客户端验证 stdio 调用、权限和重启。Linux arm64 跑过 14 项模块和生命周期回归，未调用真实模型或账号。

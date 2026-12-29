# Blood 模块接口

1. 单包 `blood/package.blood`，工具链锁定 Blood 0.0.26。依赖见[官方包复用](packages.md)。
2. `make blood-check` 用编译器解析的符号和依赖检查命名空间、跨层调用和循环。规则见 [blood-layers.mjs](../../../scripts/blood-layers.mjs)。
3. `scripts/blood-module <目录名> ...` 复制选中模块和 common，在临时目录运行原生测试。加 `--driver <入口文件> <输出路径>` 可构建独立驱动，入口使用驱动自身的命名空间。省略模块时使用整包。
4. 模块内测试放在 `*_tests.blood`，跨程序对照放在 `tests/blood/<模块>/`。Python 只参与对照和资源生成。

## 状态按生命周期归属

1. `klaude.main` 提供平台服务。CLI 负责终端和协议入口，`runtime.Live.tick` 调度会话、子任务和网络轮询。
2. `runtime.Chat` 持有长期的 `SessionLog`、`SessionJobs`、`InputQueue` 和短期的 `ReplyRun`、`ModelStep`、`ToolPlan`。
   - 新回合替换 `ReplyRun`。重试替换请求，保留回合预算、排队输入和后台任务。
   - `flow.Turn` 管理阶段和待处理交互。一次只接受当前请求的首个匹配回答。
   - `flow.Activity` 统一生成终端、离线状态和自动继续决策。`flow.Reports` 从第一份报告起合并 500 ms。
3. `flow.ToolCall` 保存工具参数和原始文本。管理命令解析成 `tasks.Command` 或 `shell.Command` 后可跨轮询复用。
   - `shell.Task` 持有运行资源，持久化只读取 `shell.Snapshot`。
   - `tasks.Record` 关联子任务，`tasks.Action` 决定等待、回包、发信或读取 Shell 输出。
4. `tui.Action`、`tui.Command` 和 `flow.TerminalEvent` 连接终端与运行时。选择器负责筛选和焦点，CLI 读取会话预览和锁。
5. `llm.Recovery` 维护重试预算。模型流输出 `llm.Delta`。ACP 在握手恢复时发送快照，在回合结束时发送 `stopReason`。

## JSON 保留在数据边界

1. 磁盘事件、ACP、MCP、模型协议、动态配置和工具载荷沿用原字段。`json` 提供容错读取，协议解码单独校验。
2. 历史记录使用事件外壳，模型输入只取消息的 `data`。用量沿用 inclusive 语义。
   - `{"type":"UserMessage","data":{"role":"user","parts":[{"type":"text","text":"hi"}]}}`
3. `cfg.Watch` 管理合并后的配置快照。含凭证的模型配置仅限进程内使用。日志、历史和 UI 都不得输出凭证。
4. `kc` 提供主目录、时间、资源路径和输入输出。`strings` 统一处理字符偏移。服务依赖由 `needs` 声明，写入失败应传给调用者。

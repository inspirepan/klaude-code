# Klaude ACP Provider

1. TUI 与 ACP 共用 `flow.SessionUpdate`、工具参数、任务、用量和摘要逻辑。入口在 `blood/runtime/chat.blood`，协议映射在 `blood/acp/output.blood`，请求在 `blood/runtime/acp.blood`。
2. 仅在客户端声明支持时生成续写。分叉取同工作目录的会话最新状态。Shell 实时预览上限约 1 MiB，完整日志沿用原有机制。音视频走启用视觉的 Google 接口，其他模型接收 PDF 提取文本。
3. 本期不做 Plan Mode、Goal 或新增审批策略。
4. `make lint test-blood` 通过，含 612 项原生测试、95 项 ACP 与运行时测试。用本机 T3 Beta 0.1.18 解码了 1,236 条回环测试更新，另核验命令与技能分类、子任务状态、后台终端标识。回归见 `tests/blood/acp/provider.test.mjs`。
5. 下一步用 T3 本地命令指向仓库的 `build/klaude`，独立参数 `acp`，实测界面和真实模型附件。当前未替换本机入口或发布。

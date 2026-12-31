# Klaude ACP Provider

1. TUI 与 ACP 共用 `flow.SessionUpdate`、工具参数、任务、用量和摘要逻辑。入口在 `blood/runtime/chat.blood`，协议映射在 `blood/acp/output.blood`，请求在 `blood/runtime/acp.blood`。
2. 仅在客户端声明支持时生成续写。分叉取同工作目录的会话最新状态。Shell 实时预览上限约 1 MiB，完整日志沿用原有机制。音视频走启用视觉的 Google 接口，其他模型接收 PDF 提取文本。
3. 本期不做 Plan Mode、Goal 或新增审批策略。
4. `make lint test-blood` 通过，含 612 项原生测试、95 项 ACP 与运行时测试。用本机 T3 Beta 0.1.18 解码了 1,236 条回环测试更新，另核验命令与技能分类、子任务状态、后台终端标识。回归见 `tests/blood/acp/provider.test.mjs`。

## ACP v2 档位

1. 只改 Klaude。模型选项的 `_meta` 声明各自可调档位，当前模型继续用 `thought_level`。未配置默认档位时可选 `default` 恢复服务端默认值。速度归入 `model_config`。
2. 本机 T3 源码的 `normalizeV2SessionSetupResponse` 不返回旧 `models` 字段，探测器只从旧模型列表读取档位元数据。现有 T3 继续逐模型刷新探测。
3. `make blood-check`、624 项原生测试、101 项集成测试、15 项仓库及模型检查通过。已执行 `make install-cli` 并比对二进制。隔离 ACP 会话核验了 12 个模型和仓库命令 `/update-builtin-models`。未实测新版 T3 界面及线上模型。

## 运行中追加输入和改档

1. 只改 Klaude。同模型、同速度切换推理档位，在同轮下一次客户端请求生效。官方 GPT-6 Responses 保留首档，按历史响应重放 `configuration_update`。见 `blood/llm/responses.blood`、`blood/runtime/preferences.blood`。
2. 官方端点沿用 WebSocket 默认设置。GPT-6 生成期间用 `response.steer` 发送单条纯文本。自动续答继承原档位。若需工具结果，沿用连接并跳过服务端已经接收的消息。拒绝或断线时从本地队列或会话恢复。见 `blood/llm/websocket.blood`、`blood/runtime/finish.blood`。
3. 旧 Python 版在 `ccdff81f4` 移除 WebSocket，未记录原因。`b7febef67` 重新接入 v2，`82279e7f8` 迁移到 Blood。可用 `KLAUDE_OPENAI_WEBSOCKET=0` 单独回退 HTTP。
4. `make blood-check`、626 项原生测试、110 项集成测试通过。`tests/blood/acp/steering.test.mjs` 覆盖并发取消、握手回退、自动续答、工具去重、断线和改档重放。已运行 `make install-cli`，本机 3.0.2 与测试二进制一致。
5. 下一步用真实 GPT-6 会话核对服务端接受事件、缓存用量和 T3 显示，当前只验证到本地回环。

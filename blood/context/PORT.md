# 上下文与用量

## 运行时持有会话，ctx 只规划和计算

1. `events` 为磁盘事件，`messages` 为模型消息。`ctx.hygiene(events, work_dir, prune)` 返回 `ctx.Projection`。运行时写入变更、重置受影响的缓存基线，再使用投影后的消息。只读回放用 `ctx.project(events, -1)`。
2. `ctx.estimate(messages)` 只估消息。`ctx.input_tokens(messages, model, prompt)` 还计系统提示、工具和视觉能力。`flow.ModelPrompt` 独立保存系统提示和工具。
3. `ctx.measure_budget(model, input, options)` 返回 `ctx.Budget`。手动压缩和子任务标志放在 `ctx.BudgetOptions`。触发压缩时，先用 `prune=true` 清理，再按节省量重算。

## 一次压缩只提交完整结果

1. `ctx.SummarySource` 持有模型、提示、文件跟踪和子任务信息。`ctx.plan_summary(events, source, mode, instructions, compact)` 返回 `Option<ctx.Plan>`。
   - `ctx.Mode` 区分自动、预压缩、溢出、手动、交接和回退。自动和预压缩带输入量，回退带历史位置。
   - `ctx.SummaryRequest` 说明当前请求。复用主请求前缀失败时，`plan.retry` 可改用独立请求或缩短输入。切分位置保持不变。`plan.nudge` 只重试一次格式。
2. `ctx.answer(reply)` 校验结束原因。`ctx.consume(move plan, move answer)` 消费一次答案。
   - `.Next(plan)` 还需另一段摘要。`.Done(result)` 才能提交。`.Invalid` 不写入半份摘要。
   - `runtime.SummaryPhase` 管理读取、格式修正、就绪和失败。预压缩使用前由 `result.current(events, model)` 核对历史和模型。
3. 回退时写新会话，保留原会话。压缩和交接后重置附件标志和提示缓存。空闲回顾独立使用 `ctx.recap_request` 与 `ctx.recap_entry`，不进入模型历史。

## 账单以落盘用量为准

1. `ctx.display_usage` 保留含缓存的总输入、含推理的总输出，另算净值。旧 Bedrock 记录先归一化。请求完成时计价。
2. `ctx.cost_cli(args, home)` 扫描顶层会话并原子更新 `~/.klaude/cache/cost_cache.json`。缓存版本 4，`billing_revision` 为 1。Python 可读取。
   - 按任务结束日期归档。ISO 时间保留所写日期，Unix 秒和毫秒按 UTC。按实际模型和供应商分别汇总，保留配置中的展示标签。
   - 原始响应逐步有价且步数、用量与合计相符时才拆分混合币种。缺失记录不推算，不回写历史。
3. `ctx.session_stats(events, meta, home)` 返回 `flow.SessionStats`。`ctx.analyze(events, model, prompt, pending)` 返回 `flow.ContextUsage`。图和明细共享分类结果。

## 提示缓存只保留摘要和增量统计

1. 新会话用 `ctx.PromptCache.new()`。恢复时用 `ctx.cache_restore(usage, at)`，上次请求时间未知时传负数。
2. 请求前取 `ctx.cache_snapshot(model, messages, image_hashes, prompt)`，完成后 `cache.observe(move snapshot, usage, now)` 更新均值并返回 `ctx.CacheChange`。发生突降时才构建 `ctx.CacheBreak`。
3. `ctx.save_cache_report(home, report)` 写诊断报告，失败抛出 `std.sys.IoError`。报告不收录正文和凭证。

## 历次专项验证

- `scripts/blood-module context config session` 89 项通过。离线对照 Python 的 3038 组计价和 401 组缓存损失估算，含 UTC、默认上海时区、夏令时、跨午夜和缺失时区。
- 计费增量验证通过 52 项 Python 参考测试和 11 项 Blood 发布版定向测试。7 种协议的 210 组带价流、42 组三步任务、350 组合成会话与 Python 对照一致，覆盖新旧 Bedrock、缓存读写、推理、子任务和预热。
- 隔离 HOME 和禁网驱动执行 30 次两版 CLI 调用，核对跨日期、跨项目和缓存复用。17 条同口径账单的计数及展示金额一致，缓存浮点差值最大 `7.11e-15`。另用真实 `runtime.Chat.complete` 回放输出截断、续写额度不足和自动切换，恢复 `$1.00` 与 `¥3.00`，Python 读取同一缓存仍分币显示。
- `scripts/blood-module llm context session config` 150 项通过。用量、缓存和 LLM 传输的 22 项测试分别在 `--guard`、`--release`、ASan、UBSan 下通过。
- `tests/blood/context/smoke.sh` 在隔离 HOME 用假配置、真实文件和时区数据验证预压缩、失败重试、回退新会话、交接、账单缓存、诊断报告。开发版和发布版通过，发布版用 `PROFILE=--release`。
- 5000 个合成会话，macOS arm64 发布构建，交替各 11 次。路径索引改动后 `cost --all` 热缓存中位数从 81.8 ms 降到 39.1 ms，表格和缓存逐字节相同。

本轮跨模块验证见[主线进度](../../docs/tasks/blood-port/progress.md)。上述调用均用本地样例和回环模型。

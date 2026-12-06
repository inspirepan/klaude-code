# 上下文工程与 OpenAI API 升级

## 已确认范围

- 来源调研：OpenCode + Pi + Codex（上下文工程 + OpenAI Responses / ChatGPT API），详见会话 scratchpad 存档。
- 明确边界：本期不做 MCP，不做 code mode。
- 已批准执行：**Wave 1 + Wave 2 + Wave 3 + Wave 4 #9（两阶段后台跨会话 Memory 沉淀）**，并在完成后用本地真实 ChatGPT 配置验证可用性。

## 阶段计划

### Wave 1：缓存保护、工具容错与 OpenAI API P0 修复
1. **Wave 1A · 前缀缓存保护与上下文卫生持久化**
   - 冻结会话级 env/date 基线，易变 env/date 改为尾部 append-only diff 片段。
   - 零 watcher 懒检 `AGENTS.md` diff 热重载 + 补齐 monorepo 中间祖先目录 + Linked Worktree `AGENTS.md` 去重 + 支持 `AGENTS.override.md`。
   - 内联图片淘汰双阈值滞后窗口（25 MiB 触发 → 15 MiB 目标）+ 切非视觉模型优雅降级校验。
   - `context_hygiene.py` 水位线持久化为 append-only 投影，resume 后零 cache break。
2. **Wave 1B · 工具并发、容错与输出护栏**
   - `ReadTool` 升级 `CONCURRENT` + Unicode/macOS 截图路径自愈（NFD / U+202F / 弯撇号）+ 最近父目录提示 + 图片缩放坐标倍率提示。
   - `EditTool` / `ApplyPatch` 增强 4 级渐进模糊匹配（保留未改行原文）+ 失败 `missHint`（已应用检测 + ≤12 行投票）+ 按文件 `realpath` 并发写锁（跨文件并行、同文件串行）。
   - 紧凑参数校验错误（≤5 条 `field: message`）；`WebFetchTool` 避免二次落盘 + mtime 清理；Shell 采集层 `HeadTailBuffer` 内存硬顶。
3. **Wave 1C · OpenAI Responses / ChatGPT API P0 修复 + 缓存浪费统计**
   - 图片 `detail: "original"`（GPT-5.4+ 原图，其余默认 `"high"`，切模型自动降级）。
   - `phase` 粒度下沉到分段 `TextPart`/message 级 + `partial_answer` + `response.completed.end_turn`。
   - 细粒度错误分类、`try again in X s/ms` 正则退避、`OpenAI-Model`/`X-Reasoning-Included`/`x-request-id` 诊断头、会话级 `missedCost` 缓存浪费美元统计、`ChatGPTClient` 缓存参数对齐。

### Wave 2：Freeform `apply_patch`、Responses WebSocket v2、流中 Steering 与 Zstd
1. Freeform Custom Tools（`type: "custom"` + Lark grammar）仅用于 OpenAI Responses / ChatGPT 协议下的 `ApplyPatch`，含流式 delta 处理。
2. Responses WebSocket v2（`OpenAI-Beta: responses_websockets=2026-02-06` + `permessage-deflate` + `prewarm(generate: false)` + 同连接 `previous_response_id` 增量续传 + 426/断连自动回退 HTTP SSE）。
3. 流中精细 Steering：`response.interrupt`（`mode: "discard_partial_items"`）接入运行时插话边界。
4. HTTP 请求体 Zstd 压缩（`Content-Encoding: zstd`）+ JSON 路由字段前置。
5. **本地真实 ChatGPT 配置端到端实测**：逐项验证 WS 建连、增量续传、`response.interrupt`、Freeform `apply_patch`、图片 `original`、缓存参数与 Zstd。

### Wave 3：Compaction 增强、Prompt/Skill/模板与多 Agent 深化
1. **Compaction**：85% 阈值后台投机异步预压缩；优先保留近期真实用户消息；多步溢出 `SHRINK_STEPS` 降级；缺 `##` 模板 nudge 重试；`/compact` 优先于同边界 `steer`；压缩后重注最新 `WorldState`；可选 In-band Remote Compaction V2（`compaction_trigger` + `type: "compaction"` 加密回放，本地 cache-safe fork 兜底）。
2. **Prompt / Skill / Templates**：审计精简常驻 System Prompt + 模型族 `append`/`override` 补丁；Skill `disable-model-invocation`、显式激活附带 ≤10 伴随文件、目录 2% 窗口预算 + 路径别名表 + 脏 YAML 容错；零常驻开销 `.klaude/prompts/*.md` 参数化模板。
3. **多 Agent 复用与协同**：向运行中/空闲子 Agent 发送 `send_message`/`followup_task` 复用上下文与 KV Cache；并行 worker 显式文件所有权约定；Code Review 补充 `AGENTS.md` 行范围归因。

### Wave 4（#9）：两阶段后台跨会话 Memory 沉淀
1. Phase 1：后台低 effort 从历史会话提取结构化 `raw_memory` + `rollout_summary`（No-Op 门控 + secrets 脱敏）。
2. Phase 2：基于 git baseline diff 增量汇总为 `memory_summary.md`（≤2500 tokens 常驻注入）+ `MEMORY.md` 索引。
3. Read Path + `<oai-mem-citation>` 引用回写计数淘汰闭环。

## 进度与验证记录

- [x] 四仓库调研汇总与范围确认
- [x] Wave 1C（API P0 + 缓存浪费统计）
- [x] Wave 1B（工具并发、容错与护栏）
- [x] Wave 1A（前缀缓存保护 + `ContextEditEntry` 持久化）
- [x] Wave 2（Freeform `apply_patch` + WS v2 + `response.interrupt` + Zstd）+ 本地 ChatGPT 实测（`gpt-6.2-astra@chatgpt` 实测通过：WS v2 建连、同连接 `previous_response_id` 增量续传 recall `7742`、Freeform `apply_patch` `custom_tool_call`、图片 `detail="original"`、HTTP SSE + `Content-Encoding: zstd`；实测确认 `compaction_trigger` 暂不支持 subscription sharing，`CompactionEntry` 仅预留远端压缩 schema 字段，本期继续使用本地缓存安全预压缩）
- [x] Wave 3（Compaction + Prompt/Skill/Templates + 多 Agent 复用）
- [x] Wave 4 #9（两阶段后台 Memory 沉淀：`memory_consolidation.py` Phase 1/2 + secrets 脱敏 + `memory_summary.md` 优先读路径 + `<oai-mem-citation>` 回写闭环 + 启动非阻塞触发）
- [x] 全量 `make pre-push` 与最终收口（`ruff` / `ty` / `import-linter` / `pytest` 4700 passed, 1 skipped / `uv build` + `verify_dist.py` 全部通过）

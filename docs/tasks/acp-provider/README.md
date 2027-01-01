# Klaude ACP Provider

1. TUI 与 ACP 共用 `flow.SessionUpdate`、工具参数、任务、用量和摘要逻辑。入口在 `blood/runtime/chat.blood`，协议映射在 `blood/acp/output.blood`，请求在 `blood/runtime/acp.blood`。
2. 仅在客户端声明支持时生成续写。分叉取同工作目录的会话最新状态。Shell 实时预览上限约 1 MiB，完整日志沿用原有机制。音视频走启用视觉的 Google 接口，其他模型接收 PDF 提取文本。
3. 本期不做 Plan Mode、Goal 或新增审批策略。
4. `make lint test-blood` 通过，含 612 项原生测试、95 项 ACP 与运行时测试。用本机 T3 Beta 0.1.18 解码了 1,236 条回环测试更新，另核验命令与技能分类、子任务状态、后台终端标识。回归见 `tests/blood/acp/provider.test.mjs`。

## T3 已关联终端的正常退出只更新原工具

1. `blood/runtime/shells.blood` 用 `toolCallId` 关联 `terminalId`，退出时发送 `terminal_update.exitStatus`。T3 会把额外的 `notice` 单独显示为 `system_notice`。
2. 已发送退出状态时，成功和主动停止省略独立提醒。失败、超时和未关联的任务保留原提醒。其他客户端与模型报告沿用原规则。
3. `tests/blood/acp/provider.test.mjs` 模拟 T3 检查空闲后退出码 0 和 7。实际界面折叠待验证。

## ACP v2 档位

1. 只改 Klaude。模型选项的 `_meta` 声明各自可调档位，当前模型继续用 `thought_level`。未配置默认档位时可选 `default` 恢复服务端默认值。速度归入 `model_config`。
2. 本机 T3 源码的 `normalizeV2SessionSetupResponse` 不返回旧 `models` 字段，探测器只从旧模型列表读取档位元数据。现有 T3 继续逐模型刷新探测。
3. `make blood-check`、624 项原生测试、101 项集成测试、15 项仓库及模型检查通过。已执行 `make install-cli` 并比对二进制。隔离 ACP 会话核验了 12 个模型和仓库命令 `/update-builtin-models`。未实测新版 T3 界面及线上模型。

## 运行中追加输入和改档

1. 只改 Klaude。同模型、同速度切换推理档位，在同轮下一次客户端请求生效。GPT-6 官方 API Key 请求保留首档，按历史响应重放 `configuration_update`。ChatGPT 订阅使用顶层 `reasoning.effort`。输入建议沿用主对话的模型和推理档位，仅在历史末尾追加预测指令。Astra 的 `persistent` 在请求中映射为 `disabled` 并附持续工作指令。见 `blood/llm/responses.blood`、`blood/runtime/preferences.blood`。
2. 官方端点沿用 WebSocket 默认设置。GPT-6 生成期间用 `response.steer` 发送单条纯文本。自动续答继承原档位。若需工具结果，沿用连接并跳过服务端已经接收的消息。拒绝或断线时从本地队列或会话恢复。见 `blood/llm/websocket.blood`、`blood/runtime/finish.blood`。
3. 旧 Python 版在 `ccdff81f4` 移除 WebSocket，未记录原因。`b7febef67` 重新接入 v2，`82279e7f8` 迁移到 Blood。可用 `KLAUDE_OPENAI_WEBSOCKET=0` 单独回退 HTTP。
4. `make blood-check`、660 项原生测试、110 项 ACP 集成测试通过。`tests/blood/acp/steering.test.mjs` 覆盖并发取消、握手回退、自动续答、工具去重、断线和改档重放。已运行 `make install-cli`，本机 3.0.2 与测试二进制一致。
5. 本地回环已验证 `high` 和 `persistent` 的输入建议保留主请求前缀、缓存键和推理档位。模拟拒绝预测后记录错误，下一轮可以恢复。旧版零用量失败未落盘，无法追溯。下一步用真实订阅核对改档、预测和缓存用量。

## T3 创建子任务卡片需要子会话收到委派

1. 现场第 56 轮有 7 次成功的 Agent 调用，T3 子任务表为 0。旧 CLI 只发布父会话的 `subagent_update`。本机 Nightly 还要求子会话收到 `session_message`。
2. `blood/runtime/children.blood` 先宣布子会话，再以实际输入 ID 发布委派。运行中追加输入和恢复后继续使用新的消息 ID。仅发送协议事件，不重复写入模型输入。
3. `tests/blood/acp/acp.test.mjs`、`peer.test.mjs` 检查顺序、追加输入、恢复和通知去重。本机 Nightly 的消息校验和委派解析逻辑已识别运行、委派、完成。下一步在新进程核对卡片与详情显示。

## Peer 消息与团队名单

1. `MessagePeer` 默认 `info`，随下次正常请求投递。问题、阻塞和已验证的父级指令保留唤醒能力。旧版未分类 CLI 消息沿用原行为。
2. `Agent.name` 可选。团队名单增量显示可联系的活跃成员、短 ID 和职责。仅在对方需要提前行动时私信。共享决定发一次公告，结果用最终答复。
3. T3 通知隐藏普通信息，标明重要消息的发送者，已发送卡片委派的成功任务省略额外通知，其余同批结果合并。原始记录保留。见 `blood/runtime/peer.blood`、`blood/acp/output.blood`。
4. `make blood-check`、627 项原生测试、114 项集成测试通过。首次 Shell 存储测试超时，单项与全量复跑通过。新增场景见 `tests/blood/acp/peer.test.mjs`。下一步在真实 T3 多人重构中核验通知与通信调用占比。

## 团队公告板

1. `PostBoard` 把公告写入主会话目录的 `team-board.json`。主会话与所属子 Agent 共享，同目录的其他主会话隔离。Finder 只读。见 `blood/runtime/board.blood`。
2. 发布不唤醒成员。下次正常推理提示未读总数和最多 8 个新标题。新成员能补读，重启或压缩后可再次提醒未读。阻塞继续用 `MessagePeer`。
3. `ReadBoard` 优先按正整数编号读取，兼容同时传入主题和游标。编号为 0 或省略时按主题、游标查询，空主题表示未读。每页最多 8 条，每位成员的 `board_read` 仅记录返回的条目。
4. `make blood-check`、627 项原生测试、118 项集成测试通过。`tests/blood/acp/board.test.mjs` 覆盖隔离、静默发布、补读、重启、损坏文件和分页。
5. 真实 T3 团队的 129 次读取都携带多个参数，旧版全部拒绝。用相同参数和模拟公告本地回放，修复后 129 次均命中指定编号。后续验证见 [长会话审计](../context-audit/README.md)。

## 运行时五项 P0

1. `blood/session/projection.blood` 从 JSONL 还原计划、上下文、工具和文件变更。追加时增量更新，回退或撤回时重算。压缩后保留估算值，后续主请求用实测值替换。
2. `blood/runtime/collect.blood` 区分前台中断、停止子任务和整树停止。T3 的指定等待把目标子任务接入前台，`wait_any` 不接入。独立终端支持 `terminal/cancel`。其他客户端保留父会话审批与取消。
3. `Charges` 按请求 ID 去重，分来源、币种累计。分叉历史不重复收费。预压缩即使未采用也保留已完成请求的用量。旧记录保留聚合回退。
4. `blood/shell/budget.blood` 区分检查成败、搜索、查看、差异和普通命令。入模预览与原日志分开。Web 和 MCP 文本单独限制，保留分页读取。
5. `blood/runtime/projection.blood` 恢复委派和子会话。T3 子会话独立发布状态、授权和用量，父会话同步状态。回放跳过已关联的完成回执，避免反向委派。普通消息保留 ID。
6. 验证
   1. Blood 原生 639 项、ACP 等集成 144 项、MCP 14 项、Web 178 项、仓库与模型 15 项通过。上下文冒烟、Web 服务、类型和注释检查通过。Shell 停止用例一次超时，单独及全量复跑通过。
   2. Image Playground 的 36 笔压缩用量脱敏回放共 2.17M token，按记录单价估算 0.56 美元。连续两次 `cost --all` 输出一致。
   3. 本机 T3 Nightly 的 v2 校验器和子任务解析器通过模拟实时与重启回放，均只识别一次委派。未安装本次构建。
7. 下一步在真实 T3 界面核对子任务卡片、取消和后台终端折叠。

## 运行时五项 P1

1. `blood/runtime/summary.blood` 记录后台摘要的采用率、废弃原因、增量和已知消耗。生成已出字时最多等 180 ms。新增超过触发线的 1/4 或 24k，或预计压后余量低于触发线的 1/12，重新规划。
   - `blood/runtime/checkpoint.blood` 保存未完成计划、任务、终端、文件、验证和最多 3 条被压缩的用户原文摘录。保留尾部不重复注入。
2. `blood/runtime/changes.blood` 区分工具状态、命令结果与验证。跟踪到文件编辑后，之前通过的检查标记过期。
3. `blood/runtime/tool_batch.blood` 每批最多 4 个独立读取或查询。ACP 逐项授权，完成即展示，按调用顺序入账。写入和 Bash 串行。
4. `blood/acp/output.blood` 增加 LookAt 增量与子会话引用。压缩只展示用量和任务计数，恢复时回放最终快照。
5. `make check-context` 运行 5 个脱敏样本的指标断言和读取回放。用 `node scripts/trajectory.mjs <events.jsonl>` 评测其他会话。
   - 每个主任务按元数据分段。输出 token 为估算。可附 `--grades verdicts.json`，按顺序传布尔值或 null。无独立验收时不计算成功率。
   - `--export` 输出脱敏 JSONL。样本只保留白名单工具名、匿名序号、数值和布尔值。
6. 本期不做 Goal、文件撤回和 MCP Tool Search。
7. 验证通过。Blood 检查、上下文冒烟、641 项原生、154 项集成、15 项契约与配置、178 项 Web 测试及 Web 服务检查。Shell 停止用例曾超时，单独复跑与限制 4 个测试文件并发的全量复跑通过。
8. 本机 T3 Nightly v2 协议及委派解析回放通过。未安装。下一步在真实 T3 界面核对并行授权、子会话引用和压缩摘要。

## 会话存储与查询

1. P0 保留 `events.jsonl`。运行时随事件更新消息计数和用户输入，撤回、回退后重新投影。
   - `blood/session/store.blood` 按需分离用户消息、文件跟踪和变更摘要。旧格式可读，保存时转换。备份需包含整个会话目录。
2. P0 Web 按字节续读，沿用物理行号和轮次。保留未完成行，截断、替换或末尾校验失败后重读。
3. P1 `blood/session/index.blood` 在 CLI、ACP 和 peer 列表查询时核对元数据文件标识，更新 `~/.klaude/index.db`。终端选择器按项目补读用户消息。
4. P1 `blood/context/billing.blood` 在运行 `klaude cost` 时更新用量。只回放有变化的主会话，沿用第 2 版计费。可通过 `daily_usage` 和 `compactions` 查询缓存、成本和压缩结果。
   - 删除数据库后按查询重建。系统 SQLite 不可用时直接读会话，账单回退至原 JSON 缓存。
5. 本机隔离目录验证，原始会话只读。
   - 3,108 个会话，列表首次建库 146 ms，后续 5 次中位数从 114 ms 降至 51 ms。7,238 行样本的主元数据从 464 KiB 降至约 8 KiB，不含拆出文件。
   - `cost --all` 首次 0.77 s，复查 0.12 s，与改动前仓库输出逐字节一致。SQLite 完整性检查通过。
   - Blood 检查、643 项原生、155 项集成、178 项 Web、15 项契约与配置、上下文冒烟及 Web 服务验证通过。5 个独立测试驱动编译通过。
6. 尚未安装，未在 Linux 验证。下一步可在安装后从 T3 恢复旧会话，核对保存和再次恢复。

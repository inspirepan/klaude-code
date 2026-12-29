# 模型适配层

1. `llm.request(model, system, messages, tools)` 接收扁平模型配置和消息 data，返回 `url、headers、body、timeout_s` 或 `error`。只把 body 交给传输层，凭证、请求头和模型配置留在进程内。
   - `openai、openrouter、responses、chatgpt_oauth、anthropic、bedrock、google` 共用历史投影、文本模型占位、冻结快照读取和媒体预算。
   - 图片仅在请求时展开。会话快照可复用 `.request-cache`，原历史不变。调用方保存 `image_watermark`，把 `request_image_hashes` 交给缓存诊断，按需提示 `image_cache_warning`。
   - `llm.http_body(req)` 仅在指定的 OpenAI Responses 接口、原文至少 1024 字节且压缩有收益时返回 zstd 字节，保持逻辑 body 不变。
2. `llm.new_stream(model)` 在构包前启动时钟。将 SSE 行、普通 JSON 或 `llm.bedrock_frames(mut pending)` 解出的记录交给 `llm.feed`，它返回 `Vec<llm.Delta>`。轮询间隙用 `llm.failed` 检查进度，结束取 `llm.finish`。HTTP 错误走 `llm.http_error(model, status, body, retry_after)`，网络异常走 `llm.response_error(0, message, "")`。输入 token 包含缓存，输出 token 包含推理。请求时长满 150 ms 才计算吞吐率。
   - `llm.cost_at` 按请求开始时间选价，`llm.finish` 用 `common/usage.blood` 计算净输入、含推理的输出、缓存读写四项费用。1 小时写入包含在总写入内，缺少单价时用当时输入价的两倍。
   - OpenAI 兼容 HTTP 错误只显示脱敏后的 `message、type、code、param、error` 标量，复用 `json.repr`。ChatGPT 的用量限制按 HTTP 状态判断，流内仍按供应商错误码判断。
   - WS 用系统 libcurl multi 建立非阻塞连接并验证 TLS，Blood 的 http 包负责握手、掩码、分帧和控制帧。每个会话独立持有 `llm.Ws`。
   - `start(req, false)` 返回 false 时直接走 HTTP。轮询 `receive()`，完成后 `release()` 允许再用。若 `fallback` 为真则 `take_request()` 取回原请求转 HTTP。已经交付事件后断流交回恢复策略。
3. 每个用户任务新建 `llm.Recovery {}`，只对主请求应用 `llm.effort_override`。将 `llm.outcome` 产出的 failure、assistant、results、prompt 依次写入历史。只有 `.Deliver` 可以执行工具。
   - 截断调用补失败回执，最多续写两次。仅推理超限或超时时最多临时降档两次。空正文最多追问三次。
   - `llm.outcome` 末项接收 `flow.Surface`，默认 `.Headless`。ACP 在无待处理输入、无工具且 `llm.refused` 为真时一次返回 `refusal`。CLI 仍按 Python 的空答规则续写，保留原停止原因和用量。
   - 仅接受正常关闭的 Chat `refusal` 字段、Responses 的拒答事件和内容块、Anthropic 及 Bedrock 原生 Claude 的 `stop_reason` 或 `stop_details.type` 拒答标记。丢弃中断项的标记，不保存拒答字段内容。正文措辞、过滤、长度和错误均不足以判定拒答。
   - CLI 收到供应商主动结束的完整响应时保留其确认的部分，工具只记入历史。正文为空且无工具时继续原空答流程。用户主动取消仍立即停止。
   - 普通失败最多重试五次。连接不可达且没有需保留的正文和推理时，使用独立的 30 分钟单调时钟窗口。硬中断用 `llm.interrupted` 仅保留可见正文。
   - Bedrock 发起流时先按原 SDK 重试最多两次，复用原请求，重新签名。成功响应开始后断流，交给普通恢复流程。内层重试不写历史，不重复发起步骤，取消会释放请求。
   - `llm.bedrock_delay` 处理响应头前断连、408、409、429 和 5xx。服务端的 `x-should-retry` 可改变内层决定。`retry-after-ms` 优先于 `Retry-After`，无有效正数时用 0.5 秒和 1 秒乘以 0.75 至 1 的随机系数。退避用同一调度器的时限。
4. `runtime/assistant_hints.blood` 的 `runtime.AuxClient` 使用同一个 `net.KcIO` 轮询器和独立流。辅助请求使用 `flow.ModelInput`，发送时由 `llm.call_model` 合并模型参数。调用 `start` 后用 `active()` 判断是否继续轮询，`poll()` 返回非空结果时消费请求，`close()` 随时取消。
   - 标题优先用 `runtime.hint_fast_models`，没有候选时等主请求结束。后台报告唤醒只检查建议，不重发标题。
   - 建议使用主模型上下文，只持久化筛选后的 `PromptSuggestionEntry`。ACP 和子会话均不触发这两类请求。
   - 普通 Bedrock 辅助请求复用相同的内层重试。预热按 `bedrock_anthropic/client.py` 的 `_warm_messages_client` 只发一次。

## 模型地址沿用 Python 客户端的优先级

`config/config.py` 和 `blood/config/schema.blood` 均允许提供商设置 `base_url`。发请求时按 `src/klaude_code/llm/` 下各客户端的选择执行。`models --all` 显示提供商和模型，不显示地址或凭证。

| 协议 | 依次采用 | 原客户端 |
| --- | --- | --- |
| openai、responses | 配置、`OPENAI_BASE_URL`、OpenAI v1 | `openai_compatible/client.py`、`openai_responses/client.py` |
| openrouter、chatgpt_oauth | 固定的 OpenRouter、ChatGPT 地址，忽略配置地址和 `OPENAI_BASE_URL` | `openrouter/client.py`、`chatgpt/client.py` |
| anthropic | 配置、`ANTHROPIC_BASE_URL`、Anthropic API。思考显示选项只检查配置地址 | `anthropic/client.py` |
| bedrock | `ANTHROPIC_BEDROCK_BASE_URL`、区域运行时地址，忽略配置地址 | `bedrock_anthropic/client.py` |
| google | 配置原路径、`GOOGLE_GEMINI_BASE_URL` 加 `/v1beta`、Gemini v1beta | `google/client.py` |

## 模型流保留按行兼容处理

- 隔离复验 Blood 0.0.26 的 `http.SseParser`，它能处理 BOM、纯 CR、扩展字段和多行数据。它要等空行才交付事件，连续两条 `data:` JSON 会合并，NDJSON 被忽略，单行超过 1 MiB 或事件超过 4 MiB 会报错。
- 隔离适配原型仍需手工管理缓冲区。原型中插入 `data: ping` 会打断未结束的 JSON，部分原始错误会变成 `premature_eof`。
- `net.wire_lines` 使用 `std.bytes.find_byte2` 处理 CR、LF 和跨包 CRLF，分行后才解码 UTF-8。`llm.feed` 按 JSON 是否完整即时交付。保留 libcurl、AWS 二进制帧和 WS 入口。

## 已验证

- macOS arm64，Blood 0.0.26，`scripts/blood-module llm net` 79 项通过。Python 停止原因与流状态刻画测试 104 项通过。离线对照 Python 的 720 组流式用量与账单，覆盖 Chat、Responses、Bedrock、Anthropic 和 Google，含跨峰时结束、重复结束和单次入账。
- 独立模块 llm、net 和 common 的 `--release --guard`、ASan、UBSan 各 72/72。此前加入 retrieval 后常规测试 98/98。Clang 严格语法检查通过。
- `uv run --offline --no-sync python -m pytest tests/blood/llm/process.py -q` 使用临时 HOME。发布版对照 Python 进程原 85 项及新增 22 项分批通过。对照请求路径、最终正文、用量、工具回执、错误分类、模型切换、断流续写及取消。只核对延迟和吞吐率为正，忽略 SDK 异常类名、时间戳和随机 ID。
  - 新增拒答、过滤、未完成工具、供应商主动结束、Google 阻止提示、Responses 自定义工具等场景，逐条对照用量。最终参数明确为空时清除流式草稿，`Read` 返回参数错误，`ListPeers` 可省略参数。
  - 另用临时回环对照 14 组 Responses 和 Google 流错误。显式报错的 `had_reasoning` 看已发出的非空白思考增量，Responses 提前断流也检查保留的思考正文。只有签名或终帧用量时不据此推断曾发送正文。
  - 本地服务分块发送 SSE、UTF-8 和带校验的 AWS 二进制事件流。固定地址通过本机代理和测试 CA 终止 TLS，无外部转发。macOS 子进程的出站权限限于回环端口。
  - Bedrock 23 项含响应头前后断开、挂起错误响应正文、毫秒优先、三次失败后转普通重试、退避中断和标题重试。完整 ASan 二进制另跑其中 7 项通过。`tests/blood/background/compare.py --cli` 验证预热 503 只发一次。
- `uv run --offline --no-sync tests/blood/llm/compare.py` 离线对照 Python 构包和 SDK 解析，1690 组请求体、237 组流归并、290 组错误持久化及续写提示、396 组 OpenAI SDK HTTP 异常均匹配。流归并对照忽略时间和额外的工具参数增量，流内错误取分类和可重试性。HTTP 异常对照包含文案和重试元数据。zstd 压缩由 libzstd 解码核验。
- `uv run --offline --no-sync tests/blood/llm/ws_local.py` 在本机假服务验证预热、复用、前缀续传、取消、过期响应、断流、HTTP 回退、私有 CA 接受和未信任证书拒绝。独立 ASan、UBSan 探针也通过。
- `uv run --offline --no-sync tests/blood/hints/compare.py` 的 112 组 Python 对照和 19 个回环 HTTP 场景通过。真实进程 `hints_after_report`、`rejected` 通过。另核对 HTTP 400 在 `run --wait`、离线 `ps --history` 和 `brief` 的错误详情均逐字匹配。
- ACP 进程测试此前 21/21，另跑拒答、长度、失败、取消和 MCP 相关 6 项通过。分包测试逐字节枚举 UTF-8、CR、LF、CRLF 和末尾缺少换行的边界。
- 另用临时 HOME 和进程测试的本地 OpenAI 服务验证了截断 Write 未执行、断流仅回填正文、仅思考时 high 降到 medium、空回复续写。快慢请求的 `brief` 与 `output --transcript` 均包含 fixture 供应商，延迟 200 ms 时两者吞吐率相同。

## 未验证和边界

- 保留两处执行限制。回环实测 Python 仍会执行 Anthropic 在 `content_filter` 前发出的工具和无调用 ID 的 Chat 工具。Blood 收到工具事件后仍等结束帧，过滤时丢弃调用，缺少必需 ID 或名称时按不完整流处理。Google 沿用协议允许的本地 ID。
- 未调用真实模型、用户账户或云凭证。HTTP、OAuth 刷新和 AWS SigV4 由主线提供。以上进程差分仅在 macOS 实测。非 macOS 使用本地 `ANTHROPIC_BEDROCK_BASE_URL`，跳过需要固定地址的沙箱用例。
- Bedrock 发送沿用原版启用的 InvokeWithResponseStream，另能解析 ConverseStream 返回帧。未启用 Converse 请求和远程图片下载。
- 为防泄露，OpenAI 兼容错误舍弃原始 HTML 和非白名单字段。标题和建议随进程关闭取消，未完成的辅助请求不会延迟退出。
- 图片缩放使用 Blood image 包，重新编码后的字节可能与 Pillow 不同。WS 使用未压缩消息，zstd 只用于 HTTP。

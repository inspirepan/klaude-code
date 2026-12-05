# 接入新模型

执行清单：给内置配置加一个模型或一个 provider 时按顺序过一遍。
落点几乎只有一个文件：`src/klaude_code/config/assets/builtin_config.yaml`。模型配置字段定义在 `src/klaude_code/config/config.py` 和 `src/klaude_code/protocol/llm_param.py`。

用户侧 `~/.klaude/klaude-config.yaml` 用同一套 schema（`UserProviderConfig`），按字段与内置配置合并，所以本文的字段说明对用户配置同样成立。

---

## 0. 判断改动范围

| 情况                      | 要改什么                                                  |
| ------------------------- | --------------------------------------------------------- |
| 已有 provider 加 / 换模型 | 只改 `builtin_config.yaml` 的 `model_list`                |
| 新的模型**代际**          | 上一行 + `protocol/model_id.py` 的家族判定，见第 1 步末尾 |
| 新 provider，协议已支持   | 加 `provider_list` 条目 + `SUPPORTED_API_KEYS` + 排好优先级 |
| 新协议（上游 wire 不同）  | 要写 `src/klaude_code/llm/<protocol>/client.py`，超出本文  |

已支持的 `protocol`：`openai` / `responses` / `openrouter` / `anthropic` / `bedrock` / `chatgpt_oauth` / `xai_oauth` / `google` / `google_vertex`。上游能被这几种之一直接说通，就是纯配置改动。

---

## 1. 升级：`model_name` 跟上游走，不留旧名别名

`model_id` 是发给上游的真实 ID，`model_name` 是选择器。上游换名（新代际把版本号写进名字就是换名）就**连 `model_name` 一起换**，并更新 `model_label` 里的版本：

```yaml
- model_name: gpt-6-sol # 上一次叫 gpt-5.6-sol
  model_label: GPT 6 Sol
  model_id: gpt-6-sol
```

**旧名字不写进 `model_alias`。** 这里没有兼容层：留着旧名只会让选择器里同时出现新旧两个名字，而真正写旧名的配置该由用户自己改。`model_alias` 只放**当前这个模型**的等价写法：

| 可以放                                 | 不要放                                            |
| -------------------------------------- | ------------------------------------------------- |
| 上游全称（`claude-sonnet-5`）          | 上一个模型名（`gpt-5.6-sol`）                     |
| 习惯简写（`sonnet5`、`dsf`、`astra`）  | 上一版上游名（`claude-fable-5`、`gemini-3.7-flash`） |
| 官方 `-latest`（`gemini-flash-latest`） | 同一条目的历史档位变体（`gemini-3.7-flash:low`）  |
| 同义档位名（`gemini-flash:minimal` → `:low`） |                                            |

名字里不含版本的角色名（`opus` / `sonnet` / `haiku` / `gemini-flash` / `kimi`）不换名，升级时更新 `model_id` 和 `model_label`，并从别名表删掉上一版的写法。

真正需要**新增条目**的只有两种：模型定位不同（如 flash 与 flash-lite），或需要与旧版本长期并存对比。并存意味着两条目、两份价格、两处后续维护，默认不要选它。

### 新**代际**不是纯配置：先改 `protocol/model_id.py`

同代新版本（3.7 → 3.8 Flash）只改 YAML；跨代际（`gpt-5.x` → `gpt-6-astra`）必须先看 `src/klaude_code/protocol/model_id.py` 的家族判定函数，它们按名字里的版本号做子串匹配，新代际**一个都不会命中**：

| 函数                                | 漏了的后果                                                       |
| ----------------------------------- | ---------------------------------------------------------------- |
| `is_gpt5_plus_model`                | 拿不到 apply_patch 工具集、走错 system prompt、OpenRouter reasoning detail 形状错 |
| `supports_prompt_cache_options_ttl` | 不发 `prompt_cache_options.ttl`，缓存命中率下降（不报错，只是变贵） |
| `supports_extended_prompt_cache`    | 同上，老代际走的是 `prompt_cache_retention` 分支                  |
| `supports_adaptive_thinking` 等     | Claude / Gemini 侧的同类聚合函数，新代际同样要加                  |

这类漏配**没有任何报错**：判定返回 `False`，模型照常能跑，只是行为退化成默认分支。`is_gpt5_plus_model` 这种「某代及更新」的聚合函数是唯一该被调用方引用的入口，`is_gpt5_model` / `is_gpt6_model` 只做单代际判定；新增代际就加一个单代际函数并挂进聚合函数，不要在调用方写第二个 `or`。

Gemini 同样使用单代际判定（`is_gemini4_model`）和聚合判定（`is_gemini3_plus_model`）。新增代际时检查 thinking 与多模态 function response 的调用方，并验证序列化请求。Gemini 4 支持 `low`、`medium`、`high`，Neon 和 Hydrogen 还支持 `xhigh`。使用 thinking level 和隐式缓存。1,048,576 是输入输出共享窗口，`max_tokens` 填单次流式上限 65,536。代际特有的参数限制和超时只作用于该代际。

---

## 2. 模型条目字段

| 字段              | 说明                                                                       |
| ----------------- | -------------------------------------------------------------------------- |
| `model_name`      | 稳定选择名。同名可在多个 provider 下重复，解析规则见第 4 步                |
| `model_label`     | 可选。终端模型列表的显示名和搜索词，如 `Gemini 4 Hydrogen`；缺省显示 `model_name`，不参与选择器解析 |
| `model_alias`     | 别名列表：上游全称、习惯简写、官方 `-latest`；不写旧版本名（见第 1 步）    |
| `model_id`        | 发给上游的真实 ID（OpenRouter 要带 `google/` 这类前缀）                    |
| `context_limit`   | 上下文窗口，驱动 compact 时机                                              |
| `max_tokens`      | 单次最大输出                                                               |
| `thinking`        | `reasoning_effort`（OpenAI 风格）或 `type` / `budget_tokens`（Claude 风格） |
| `effort`          | Anthropic `output_config.effort`：`low` / `medium` / `high` / `xhigh` / `max` |
| `verbosity`       | OpenAI 文本详略                                                            |
| `cost`            | 每百万 token 价格，见第 5 步                                               |
| `supports_vision` | **默认 `true`**，纯文本模型必须显式写 `false`，否则图片会真的发出去        |
| `fast_mode`       | Anthropic `speed=fast` / OpenAI `service_tier=priority`                    |
| `cache_retention` | `short`（默认 5m）/ `long`（1h）                                           |
| `provider_routing`| 仅 OpenRouter：`order` / `only` / `ignore` 等                              |
| `disabled`        | 临时下线单个模型，保留条目                                                 |

没读到官方依据的字段就别填。填错 `context_limit` 会让 compact 在错误的时机触发，填错 `supports_vision` 会把图片发给不认识图片的模型。

用户配置覆盖内置 `model_id` 时，若未设置 `model_label`，终端显示 `model_name`。

---

## 3. thinking 档位的命名约定

同一个模型的不同思考档位写成**多个条目**，用 `:<档位>` 后缀，YAML 锚点复用重复部分：

```yaml
- model_name: gemini-flash # 默认档
  thinking: { reasoning_effort: medium }

- &gemini_flash_low
  model_name: gemini-flash:low
  model_alias: [gemini-flash:minimal] # 上游不支持 minimal 时，用别名把它接到 low
  thinking: { reasoning_effort: low }

# 另一个 provider 复用同一份定义
- *gemini_flash_low
```

两个坑：

- **上游停用某个档位名时，把它挂成同档位条目的别名**（Gemini 3.7 / 3.8 Flash 拒绝 `minimal`，所以 `:minimal` 是 `:low` 的别名）：同一个模型、同一个档位的另一种写法，属于第 1 步允许的别名。换代换的是模型名，那时不回头补旧名。
- 锚点（`&name` / `*name`）只在同一个 YAML 文档内有效，且**复制的是整条包括 `model_id`**。跨 provider 复用时确认这几个 provider 用的是同一个上游 ID（OpenRouter 的带前缀 ID 就不能复用）。

---

## 4. 多 provider 同名与解析顺序

选择器形如 `model_name@provider`（如 `sonnet@openrouter`），可写进用户配置。

- **不带 `@` 时**：`iter_model_config_candidates` 把它展开成**所有**「有凭据 + 未 disabled + 该模型未 disabled」的 provider 候选，顺序就是 `provider_list` 的声明顺序；第一个候选是实际使用的，其余是配额 / 权限 / 模型不可用这类不可重试错误时的运行时 fallback。所以 provider 在 YAML 里的位置既是默认优先级也是降级顺序。`tests/config/test_builtin_config_priority.py` 钉住了第一个必须是 `youtu-anthropic`——往前插 provider 会让这条测试失败，这是有意的护栏。
- **`_find_model` 先匹配 `model_name`，再匹配 `model_alias`**：同一个 provider 内，别名永远让位于同名的正式条目。
- 交互选择时（`model_matcher.py`）匹配优先级是：完整选择器 → `model_name` → `别名@provider` → 别名 → 忽略大小写 → provider 限定 → 归一化 → 子串。多个命中不报错，而是**弹出选择器**让人挑。

归一化匹配只保留字母和数字（`gemini38` 命中 `gemini-3.8-flash`），子串匹配要求查询串 ≥4 字符。加别名时留意：**一个太短或太通用的别名会把别的模型也拖进候选列表**，让原本能直接命中的名字变成需要手选。

---

## 5. 价格

`cost` 是每百万 token 单价，`currency` 只接受 `USD`（默认）或 `CNY`——**按官方计价币种填，不要自己折算**。

```yaml
cost: { input: 0.75, output: 3.75, cache_read: 0.075 }
```

分时定价用 `peak`（`windows` + `timezone`，价格留 0 表示沿用平峰价），当前只有 DeepSeek 用到，`tests/config/test_builtin_config_cost.py` 按官方公告钉住了它的窗口和倍数。推广价要在 YAML 注释里写明到期时间与恢复后的价格。

不填 `cost` 不会报错，但不会计算成本；用量统计显示 `unavailable`，TUI 不显示成本。

---

## 6. 新 provider 额外要做的

- [ ] `provider_list` 加条目：`provider_name` / `protocol` / `api_key`（`${ENV_VAR}` 或 `${A|B}` 多候选）/ `base_url`
- [ ] `src/klaude_code/config/builtin_config.py` 的 `SUPPORTED_API_KEYS` 加 `ApiKeyInfo`，否则 `klaude` 的 key 引导和诊断不认识这个环境变量（`tests/config/test_builtin_config_api_keys.py` 要求 env_var 唯一）
- [ ] 想清楚插在 `provider_list` 的哪个位置——那就是它的默认优先级
- [ ] Bedrock / Vertex 走的是 AWS / GCP 凭据字段（`aws_*` / `google_*`）而不是 `api_key`，可用性判断也走各自分支

`${A|B}` 的解析顺序是：先 `A` 后 `B`，每个变量都是真实环境变量优先于 `klaude-auth.json` 的 env 段。

---

## 7. 验证

```bash
make pre-push   # format + lint + test + build，AGENTS.md 要求推送前必须全绿
```

改内置配置至少要跑 `tests/config/`：优先级、价格、API key、`supports_vision` 都有断言盯着这份 YAML。

手动验证：

- [ ] `klaude --model <新名字>` 与 `klaude --model <别名>` 都能起会话
- [ ] 模型列表（`/model` 选择器）里的显示名、provider 归属、价格正确
- [ ] 别名没有把无关模型拖进候选列表

---

## 附：Gemini 3.8 Flash 的实际改动（2026-09-03，可作模板）

只改了 `builtin_config.yaml`：`youtu-gemini` / `google` / `google-vertex` / `openrouter`（`google/` 前缀）四个 provider 下的 `gemini-flash` 及其档位条目，`model_id` 全部指向 `gemini-3.8-flash`（`youtu-gemini` 有 `:low` / `:high` 两档，其余 provider 只有 `:low`，`google-vertex` 经锚点复用 `google` 的定义）。别名表只放 `gemini-3.8-flash` 及各档位变体，3.6 / 3.7 的旧名不保留。价格与 3.7 Flash 同为 Google 推广价，2027-01-01 起恢复 $1.50 / $7.50 / $0.15。

# Klaude TUI 配色审计

基线：`51a8ab9c` 加已验证的 `>` 正体修复。范围：终端聊天、输入区、选择器、Markdown、工具和后台任务。Web 查看器有独立 CSS 色板，本次只核对了这条边界。

结论：**保留现有色相和深浅主题，先按用途重排文字层级。** 灰阶有梯度，浅色的问题主要是把可读内容放到了只适合弱提示的色阶。深色整体较稳，叠加卡片底色后仍有个别文字对比不足。逐项定义见同目录 `tokens.md`。

## 两个渲染器共用色板，但各自定义用途

- `Palette` → Rich 应用、普通 Markdown、思考 Markdown、代理身份色；同一 `Palette` → prompt-toolkit 样式。`lines`、输入语法色、`thinking` 已有对应关系。来源：`src/klaude_code/tui/components/rich/theme.py:310`、`src/klaude_code/tui/input/pt_theme.py:80`。
- Rich 的运行状态转成 prompt-toolkit 片段时保留颜色和部分字形属性。实时 Bash/思考尾部和用量页脚则先取纯文本，再由 prompt-toolkit 着色。定位这几处色值要先分清路径。来源：`src/klaude_code/tui/renderer.py:974`、`src/klaude_code/tui/input/prompt_status_bar.py:324`。
- 助手正文和未上色区域使用终端默认色；普通代码围栏用 Pygments 分词，Rich `ansi_light` / `ansi_dark` 映射到终端 ANSI 色槽，围栏内不铺应用底色。Bash 工具的命令框有自己的底色。请勿用其中一套色值推断另一套。来源：`src/klaude_code/tui/components/rich/markdown.py:161`、`src/klaude_code/tui/components/tools/_bash.py:42`。
- 反白会把原前景变成底色，原终端底色变成字色。暗色 H1 甚至用 ANSI `white` 色槽；时间标记、展开态子代理徽章、`/tasks` 和提问页签也会反白。来源：`src/klaude_code/tui/components/rich/theme.py:365`、`src/klaude_code/tui/components/rich/theme.py:496`、`src/klaude_code/tui/input/pt_theme.py:117`。
- 未指定 `theme` 时，启动读 OSC 11，运行中由支持 DEC 2031 的终端通知深浅变化；应用切换两层样式再重绘。Klaude 不设置终端的底色、默认前景或 ANSI 色槽。来源：`src/klaude_code/tui/terminal/color.py:17`、`src/klaude_code/tui/runner.py:649`。

## 有梯度，但文字、标记和边线没有各用各的梯度

- **浅色文字偏弱。** `grey1 → grey2 → grey3` 的 OKLCH 明度 `L` 为 `0.581 → 0.710 → 0.846`，深色则为 `0.730 → 0.619 → 0.474`，两者都单调、有间距。但在 Rex 暖浅底上三档只有 `3.90 / 2.36 / 1.47:1`；`grey2` 同时用于思考文字、页脚统计、Markdown H4 和列表标记。装饰线可以轻，正文和标题不能靠同一个弱色。
- **容器填色的克制值得保留。** Rex 暖浅底上，用户卡片、peer 卡片、摘要卡片与画布的对比为 `1.05 / 1.04 / 1.04:1`；炭灰底上分别为 `1.18 / 1.46 / 1.52:1`。浅色主要靠 `❯`、引线和留白识别卡片；填色不适合再承担可读性。普通用户消息在自身底色上已经是浅 `4.74:1`、深 `4.53:1`。
- **强调色按表面分工。** 页脚的目录、模型和推理档位都走 `accent.blue`；模型选择器用蓝显示模型 ID，却把提供商分组染黄。绿色同时标列表指向、任务活跃、成功与新增；黄色同时标警告、重试、中断、模型推荐和代理身份。跨表面可以复用色相，同一表面仍要靠标签或符号区分意义。
- **相同样式名不等于相同状态。** `pointer` 是列表指向，`history.selected` 是恢复列表的高亮底，`question_tab_active` 是活动页签，`picker.suggested` 是推荐。应分别检查何时出现，无需让它们统一成同一颜色。来源：`src/klaude_code/tui/terminal/selector.py:189`、`src/klaude_code/cli/history.py:207`、`src/klaude_code/tui/task_browser.py:121`。

## 可读性先处理已证实的坏色对

普通文字用 WCAG 2 的 `4.5:1` 作为筛查线，不用于判定纯装饰边线。Rex 参照底：Sunlit Parchment `#faf5ea`、Charcoal Atelier `#1a1a1a`；浅色再用白底 `#ffffff` 复核。表中标明哪些底色由组件自己铺设。

| 优先级 | 实际位置 | 对比度与影响 | 证据 |
|---|---|---|---|
| 高 | 收到的代理消息 | 正文对自身蓝灰底浅 `2.26:1`、深 `3.27:1`；比同卡片的发件人更难读。浅色 `· Received` 为 `3.74:1`，深色发件人为 `4.18:1`，应分别看。 | `src/klaude_code/tui/components/background_tasks.py:377`；两主题 Rich 片段 |
| 高 | 浅色工具输出、子代理结论、diff 上下文 | `tool.result` 在白底 `2.70:1`；紧凑子代理有身份底色，抽测正文 `2.40–2.47:1`。diff 上下文和行号也复用这个色。 | `src/klaude_code/tui/components/sub_agent.py:71`、`src/klaude_code/tui/components/diffs.py:190`、`src/klaude_code/tui/renderer.py:1854` |
| 高 | 浅色 Bash 命令预览和警告 | Bash 自有灰底上，命令和参数 `3.80:1`、管道 `2.15:1`；警告黄在白底 `3.25:1`、暖浅底 `2.99:1`。管道和重试原因都需要读清。 | `src/klaude_code/tui/components/tools/_bash.py:42`、`src/klaude_code/tui/components/errors.py:9` |
| 高 | 暗色 diff 的新增字符 | 增强背景后正文降到 `3.76:1`，普通新增正文仍 `7.39:1`。仅需重看字符高亮色对。 | `src/klaude_code/tui/components/diffs.py:200`、`src/klaude_code/tui/components/rich/theme.py:118` |
| 中 | 页脚、Markdown 标题、选择器 | 浅色页脚 `grey1` 在暖底 `3.90:1`；白底 H2 / H3 / H4 为 `4.53 / 4.24 / 2.57:1`；模型推荐星标在自身浅黄底 `2.89:1`。分别检验信息层级、标题可读性和推荐标记。 | `src/klaude_code/tui/input/prompt_toolkit.py:870`、`src/klaude_code/tui/components/rich/theme.py:496`、`src/klaude_code/tui/terminal/selector.py:189` |

- 七组代理身份色也逐对测量：浅色 3 组、深色 3 组达到 `4.5:1`。优先让身份色出现在名称、徽章或引线，长正文采用在各色底上可读的文字色。完整色对见 `tokens.md`。
- `ASSISTANT_MESSAGE_MARK`、`spinner.status`、`metadata.token.*` 等在内置路径中未找到消费；`markdown.h1.border` 可被原生 Rich 使用，Klaude 的 `LeftHeading` 绕过了它。不能把静态无引用直接当成可删除。`ATTACHMENT_BOLD` 当前与 `ATTACHMENT` 同色且未设粗体。

## 第一版：按用途修复两层样式

1. 页脚模型名保留蓝色；路径、分支、推理档位和提供商用浅 `#556879`、深 `#8091a3`。收到的代理正文保留卡片底色，改用浅 `#556879`、深 `#99aabb`。参照底上的页脚对比为 `5.30 / 5.38:1`，来信正文在自身底色上为 `5.08 / 5.01:1`。
2. Rich 和 prompt-toolkit 共用可读的工具结果色：浅 `#56695b`、深 `#9eafa2`；七种身份底上最弱的色对分别为 `5.09 / 4.64:1`。diff 上下文复用工具色，省略标记用线条色。
3. 浅色警告、重试和中断用独立琥珀色 `#8c610b`，在白底与暖底上为 `5.48 / 5.04:1`。Bash 命令词与操作符各有色值；操作符与 here-doc 分隔符在 Bash 底色上为浅 `4.71:1`、深 `4.75:1`。Edit 替换箭头仍用原色。深色 diff 新增字符保留高亮底，提亮前景至 `4.67:1`。
4. 本期不做：ANSI 围栏、终端画布、身份调色板、选择器、Markdown 标题层级和清理未接线样式。`tokens.md` 保留审计基线，第一版差异以本节为准。

审计验证：枚举两套 Palette 和全部显式样式，解析 Rich/PT 样式并测量显式色对，对 peer 和用户卡片读取实际 Rich 片段。审计未实测 ANSI 色槽、字体视觉表现或 DEC 2031 切换。

第一版验证：`make test` **4570 通过、1 跳过、4 个网络用例未选中**；全量 TUI 测试 **1956 通过、1 跳过**；`make lint`、`make format-check` 通过。Rex 只看过页脚和来信的候选对照，实装后的人工巡检尚未做。
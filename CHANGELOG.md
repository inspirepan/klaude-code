# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [3.0.2] - 2026-12-31

### Added

- `klaude doctor` 可离线检查模型配置、凭据、ACP 入口和命令行依赖。`klaude run --wait --stats` 将用量写入标准错误，方便脚本读取回答。
- `/changes` 展示本轮文件编辑和检查记录。改过文件时，耗时行会附上文件数、增删行数和检查结果。

### Changed

- 让角色提示词与实际工具权限保持一致，精简技能目录、工具声明和 Finder 的初始上下文。`/context` 与模型请求共用上下文规划。
- 连续成功的只读探索会折叠，按 Ctrl-O 可展开。侧问在原位显示，失败的工具突出关键错误行，文件差异标出行内改动。
- 输入时可按 Tab 接受匹配的续写建议。长输入框可滚动，文件候选会缩短长路径并突出匹配部分。

## [3.0.1] - 2026-12-31

### Fixed

- 恢复 `/recap` 和自动回顾的黄色标记、加粗黄色标签和灰蓝色正文。修复窄窗口里首行换行时丢字的问题，历史回放也会生效。
- 重试和长时间运行的工具使用警告色，重试不再被记作最终错误。失败消息保留红色。
- 统一通知、会话间消息、时间标记、上下文压缩和回退摘要的配色。

## [3.0.0] - 2026-12-30

### Changed

- PyPI 的 `klaude-code` 切换到 Blood 原生 CLI。安装包内含可执行程序、Web 查看器和内置技能。`klaude`、`klaude-code`、配置和会话沿用原来的入口与路径。
- 支持 macOS 15 及以上的 Apple 芯片机型，以及 glibc 2.34 及以上的 Linux ARM64 和 x86-64。Linux 的 PyPI 包和 GitHub 压缩包均内置网络库。
- `klaude upgrade --check` 按安装来源检查更新。uv 工具交给 uv 升级，独立版继续通过 GitHub Releases 升级。

### Fixed

- Linux 构建不再要求 `GLIBC_ABI_DT_RELR`。2.45.0 的两个 Linux 压缩包实际需要 glibc 2.36，3.0.0 将最低版本降到 2.34。

### Removed

- 3.x 不再提供旧的 Python 模块和源码发行包。依赖旧接口的项目可固定 `klaude-code<3`。

## [2.45.0] - 2026-12-30

### Added

- 首次提供 Blood 原生安装包，支持 macOS Apple 芯片、Linux ARM64 和 x86-64。随包提供 Web 查看器、内置资源和 SHA-256 校验文件。
- `klaude acp` 支持通过 ACP v2 接入 T3 Code，支持会话回放、模型切换、权限确认和按会话注入的 stdio MCP 工具。
- 备用屏幕支持滚轮浏览、拖选复制和返回最新输出。在 Rex 中也可以用 `⌘C` 复制选区。

### Changed

- `make install` 默认安装原生版，沿用原有配置与会话。PyPI 保留 Python 版。
- 终端默认在退出时恢复原屏幕。使用 `--no-alt-screen` 可把对话留在终端回滚区。
- 子任务在启动行下显示最近的工具调用。思考中显示最近三行，结束后收成一行。`Ctrl-O` 可展开思考、工具详情和用量。
- 回合结束后只显示耗时和净输入、输出。模型信息保留在底栏，切换模型与保存默认模型使用相同的显示名。

### Fixed

- 统一实时输出和历史回放的间距，避免子任务结束时正文跳行。修正窄屏中文标点换行和模型选择器抖动。
- 修复长会话 Web 刷新、后台压缩、部分模型用量计价和 Bash 中断状态。

## [2.44.0] - 2026-11-03

### Added

- TUI 与 Headless 使用独立进程，分别加载配置、持有所属任务，通过本地 IPC 发现和通信 (`d6bc59db`)
- `klaude -r` 展示目录、最近回复与日期分组；活跃会话置灰禁选
- `klaude --skill` 输出供外部 Agent 使用的 CLI 指南

### Changed

- `klaude web` 仅轮询落盘历史；退出 TUI 会保存历史并停止所属任务

### Removed

- 移除共享 WS/daemon、CLI attach/peek、`agents`、`/reload` 和 `/detach`；使用 `ps` 查看进程、`/exit` 退出
- 移除内置 system skills、旧 skills 子模块及升级同步流程

### Fixed

- 完善 OSC 7501 状态上报与标题回退 (`e60e58b6`)
- 修复 `/rewind` 预加载会话后切换漏发欢迎信息和历史回放

## [2.43.1] - 2026-10-31

### Added

- 使用 OSC 7501 替换旧 Herdr 状态上报 (`84d15dce`)
- 接入 GPT-6.1 Terra 并清理 Youtu 配置 (`2ca4157d`)
- 为有警告的技能名称添加黄色圆点 (`ee96de53`)
- 在 compact 模式折叠技能警告 (`acd2fd4c`)

### Changed

- 移除内置技能打包与自动安装机制 (`9062906a`)

### Fixed

- 精简 OpenCode 模型并更新 Flash 配置 (`c147e42a`)
- 修复标题生成及模型回退 (`0f0dfa81`)
- 统一使用服务端模型候选 (`cf54346d`)
- 允许父代理在已有授权内更新子任务 (`addccc7e`)
- 排除独立技能目录的静态检查 (`2c239dda`)
- 统一子代理注册并保持启动颜色一致 (`422c85ce`)
- 按内容去重记忆文件 (`0a7cbef9`)
- 修复长图覆盖后续文字 (`e5330568`)
- 修复确认后台任务结果时的字典迭代竞态 (`c1d15028`)

## [2.43.0] - 2026-10-21

### Added

- 为任务浏览器添加代理与 Bash 类型筛选 (`d268d285`)
- 为任务浏览器添加状态筛选和实时输出预览 (`f264757e`)
- 重设计状态费用展示并补全主代理指标 (`80679772`)
- 重设计 status 并展示会话 Agent 消耗树 (`57448b3d`)
- 优化 agents 面板消息预览与布局 (`8e956a8e`)

### Fixed

- 修复 DeepSeek 思考回传与缓存误报 (`80171cff`)
- 补全会话描述并过滤过期空闲会话 (`a615b126`)
- 修正子代理输出之间的分隔线 (`b136ee4c`)
- 修复任务详情滚动并添加快捷键 (`824c0c02`)
- 精简 ManageShell 紧凑模式输出 (`acdb8873`)
- 移除剪贴板图片自动轮询 (`b484c3a3`)
- restore complete ordered history and sub-agent replay (`afcbf694`)
- align sub-agent quote gutters with tool margins (`5c5290ae`)
- 启动行不再复用子代理背景色 (`0b81325d`)
- 用 Launch 表达后台代理启动 (`9933086a`)
- synchronize interactions across attached clients (`4d74d8c8`)
- 统一子代理配色并移除标题冒号 (`e74e0271`)
- 显示补全空结果并修复输入底栏抖动 (`f41b105b`)
- 默认禁用全部 Youtu provider (`3881d5e1`)

## [2.42.0] - 2026-10-20

### Added

- 统一会话入口并优化 agents 面板 (`e681a4f1`)
- 向上发现所有祖先目录的共享技能 (`9cb77ea2`)
- 新增 /detach 命令保留后台任务 (`9e5954e5`)
- 让 /stop 停止当前会话全部任务 (`4e7afd53`)
- 显示折叠 diff 的隐藏增删行数 (`73a61096`)
- 简化模型结果并展示 Agent 最近状态 (`0ee1a785`)

### Changed

- 精简状态栏并突出后台运行任务 (`7e96f7e0`)

### Fixed

- 移除连续工具与协作消息间的多余空行 (`07587687`)
- 加粗 agents 面板当前选中行 (`70ebeaf5`)
- 将首个后台 Agent 启动记录合并为单行 (`174bcbd0`)
- 统一快捷键提示风格 (`d8583f53`)
- 修复网页搜索与 Markdown 文件超链接 (`8a6b2d5a`)
- 会话选择器只展示真实用户输入 (`0f987f2f`)
- 将子 Agent 费用计入状态栏总额 (`787f4cb2`)
- 防止后台任务截断主会话流式输出 (`34ad1174`)
- 串行提交显示操作并同步重建画面 (`6bc24024`)
- 统一底部高度预算并区分后台等待状态 (`28f53979`)
- 异步发送任务完成通知 (`59df14f1`)
- 按文件分行展示子代理变更摘要 (`16ce3227`)
- 移除每轮自动文件变更摘要 (`822a76cd`)
- 加粗子代理状态区工具名 (`db488593`)
- 隐藏无模型变化的配置重载提示 (`0ba204e2`)
- stabilize bottom layout during stream updates (`da92a0be`)

## [2.41.0] - 2026-10-20

### Added

- 新增会话管理面板并独立模型列表 (`a06e514d`)
- 精简内部消息回执并区分 Agent 身份 (`10f10bb1`)
- 模型回退链路、配置热更新与会话模型可见性 (`f7114278`)

### Changed

- 统一会话状态、调度准入与持久化 (`97a1c700`)

### Fixed

- 去掉消息面板尾部多余的子 Agent 框线 (`2e288614`)
- 修复配置保存与模型回退的边界问题 (`4ac80706`)
- 子 agent 内容统一使用引用框线 (`8e65987c`)
- 隐藏父 transcript 中子 agent 的 shell 完成回调 (`6925dc08`)
- 去重后台 shell 等待与完成输出 (`d128f016`)

## [2.40.0] - 2026-10-19

### Added

- 迁移到 Sign in with ChatGPT 动态注册 (`0d4ad990`)

## [2.39.0] - 2026-10-19

### Added

- 接入 DeepSeek 独立搜索并展示实际 provider (`458bf95e`)

### Fixed

- 隐藏紧凑视图中的子代理中断提示 (`91d2e62f`)
- 修正后台任务元数据显示并建议长等待 (`4e168c44`)

### Other

- 清理过时的提示词与工具描述 (`45522ebf`)

## [2.38.2] - 2026-10-17

### Changed

- remove unused Python and web code (`7a62ef1b`)

### Fixed

- 在 herdr 中启用 Kitty 图片显示 (`b7a0fba8`)

## [2.38.1] - 2026-10-17

### Fixed

- 超长任务报告分页投递，修复唤醒 turn 发出无新输入的请求 (`80dfd964`)

## [2.38.0] - 2026-10-16

### Added

- 子 agent 改动汇总进完成块，agent 消息改为按方向着色的面板 (`674b0ad9`)
- 升级等待时说明阻塞会话与原因 (`95761e57`)
- 按改动规模折叠 diff 并新增 ctrl-t 展开，统一后台回填展示 (`bd1c5bb4`)

### Fixed

- 合并分块的历史回放并统一快捷键写法 (`98c6bb4b`)
- 修复刷新活跃会话时工具记录重复展示 (`7f83bb74`)
- 修复 peer 会话事件串流，明确 wait/awaiting 状态并约束 peer 沟通 (`4ce61a33`)

## [2.37.0] - 2026-10-16

### Added

- 异步后台 Agent、任务管理与 Peer 协作，并统一 TUI 展示 (`47fb0d25`)

## [2.36.0] - 2026-10-15

### Added

- 接入 Gemini 4 Argon (`993434ad`)

### Fixed

- 精简 ManageShell 任务信息与简洁模式输出 (`6886046a`)
- 恢复已加载会话时保留运行态模型 (`d97948a6`)
- 构建并校验发布包中的 Web 静态资源 (`720da13a`)
- 清理后台唤醒后已完成的子代理状态 (`7222688b`)

## [2.35.0] - 2026-10-10

### Added

- 完善后台 Shell 展示并精简模型结果 (`2540d4a1`)
- 展示近期工具调用与模型输出以支持协作 (`b0b70816`)
- 支持后台命令与生命周期管理 (`7e0b8b4a`)

### Fixed

- 隔离本地配置与凭据并消除环境依赖 (`f41f9d91`)
- 将后台 Shell 完成报告显示为任务通知 (`26f71314`)
- 隔离 macOS 剪贴板子进程的应用身份 (`f61a1d5c`)

## [2.34.0] - 2026-10-08

### Added

- 升级 Haiku 到 Claude Haiku 5.5 (`52643423`)
- 同步 Nano Banana 2.1 图像生成技能 (`2ceac88b`)
- 接入 GPT-6.1 Sol (`438af24e`)
- 接入 Claude Sonnet 5.5 (`00e4557b`)
- let the Agent tool run a sub-agent in another directory (`a2c10cc3`)
- complete auto memory prompt and simplify its templating (`a1fecf41`)
- own upgrade and reload scheduling at idle boundaries (`b9fc1997`)
- add Parallel Search provider in fast mode (`d0c9865b`)
- add Opus 5.5 and GPT-6 Sol/Luna (`8e1dc602`)
- render mermaid fences as box art (`fdb87511`)
- reattach transparently when the klaude server restarts (`53067169`)
- re-login the active Codex account and survive slow token requests (`0729fd1f`)
- print the exit message in grey (`cc380875`)
- hang a bullet off markdown headings and indent their sections (`e6a4176c`)
- tighten response verbosity and add visual explanation guidance (`54923731`)
- set markdown h2 apart with a blue title and a rule (`cb7fe45a`)
- frame markdown code blocks in a panel (`40c7e44b`)
- add deepseek-flash high/max tiers to opencode-go, drop retired selectors (`12bf18da`)
- align Codex OAuth wire format with the pi client (`9e0b6fde`)
- mark deepseek-flash as vision-capable (`c5689385`)

### Changed

- drop duplicated command-safety matrix and a tautological assert (`41568c85`)
- tighten away-summary prompt and soften TUI style (`52a5a550`)
- retune prompt text for Claude Opus 5.5 (`8d67f145`)

### Fixed

- 额度耗尽时切换 provider，subagent 优先沿用父会话 provider (`825200b1`)
- 校验图片内容并阻止无效图片请求 (`2725f5de`)
- stop re-requesting auto-upgrade that cannot succeed (`f778222c`)
- show sub-agent retry errors in compact transcript (`f0a754d2`)
- only request Opus 5.5 updates display on first-party API (`281ab742`)
- preserve Opus 5.5 progress updates (`54701571`)
- use httpx2 for the anthropic clients and pin anthropic <2 (`5f7c51a3`)
- surface boot failures and degrade unknown configured models (`ca275585`)
- report the recovery after a reattach (`a1435f3d`)
- allow reattach across code updates (`c8aa6b65`)
- mark markdown headings with a triangle (`a00e45e1`)
- repair pre-existing pre-push failures (`c5645bd5`)
- convert dropped plain paths, not only file:// URIs (`e08613e3`)
- skip invalid assistant turns in chat requests (`81c2d366`)
- keep status and summary visible (`72a04591`)
- use DeepSeek V4.1 Flash model ID (`ce7a9935`)
- route DeepSeek default to V4.1 Flash (`311a7466`)
- verify klaude-config skill asset instead of removed web-search (`39734d8b`)

### Other

- pnpm 优先、npm 回退,并声明 esbuild 构建审批 (`ed10cb82`)
- make install 后重启运行中的 klaude server (`071ee19c`)
- bump agent-skills submodule (`cea660a1`)
- build web viewer bundle in make install (`14840d4f`)

## [2.33.0] - 2026-09-07

### Added

- expose GPT 6 Astra on the codex provider (`2d000811a`)
- add GPT 6 Astra (`1f1c9386f`)
- document how to add or upgrade a builtin model (`b3a8ae636`)
- update gemini flash to 3.8 (`083fb0844`)
- upgrade Fable models to Fable 5.1 (`dfb2c2235`)
- add a git-branch favicon served from the viewer bundle (`6351e77c6`)
- keep the session list warm across navigation and add a back button (`c37209c08`)
- show message counts and sub-agent type/description in the session list (`065e71e3e`)
- rename 'klaude web' to 'klaude trace' (`e3e2155c1`)
- use Paper Mono as the self-hosted code font (`fb5a974cb`)
- search jump into unloaded history (M5-F) (`37f7b38a9`)
- request inspector data, SYSTEM rows and tool schemas (M4-F) (`880677c63`)
- server-side ledger search over events.jsonl (M5-B) (`e896609bc`)
- persist out-of-band LLM requests and expose system context (M4-B) (`c4d670b78`)
- timeline strip scrolls at a fixed px-per-record scale (M3, D1) (`e0714f619`)
- session list page and live WebSocket state for online sessions (M2-F2) (`e9b897598`)
- absolute turn/step ordinals and auto flags on ledger rows (M2-B2) (`d57073b47`)
- klaude data adapter and trajectory page on REST history (M2-F1) (`17bbc715d`)
- web ledger API — disk history paging with line statuses (M2-B) (`7e93dc34e`)
- serve the web viewer on 127.0.0.1 alongside the UDS socket (M1) (`f2950f923`)
- fork deepseek-harness ui-trajectory into web/ (bootstrap) (`b463496bc`)
- name the OS suspend when a stream dies across one (`bb4d6f3bb`)
- keep server debug logging always on with payload sanitization (`b18599e48`)
- show turn timing line above compact task metadata (`bf0887edd`)
- allow anchoring /rewind at model-rewind boundaries (`f47ef7d9e`)
- move rewind-entire-conversation to the top of the picker (`87faa332f`)
- align /rewind picker styling with /fork (`e5c0dff59`)
- add /rewind command — fork with summarized tail (`8c6806da7`)
- clarify fork selection boundary (`d075c89a5`)
- add glm-5.3-flash and grok-4.6, drop ox-alpha stealth (`2a96ebc10`)
- optimize agent code review rules (`6a5adce85`)
- strengthen sub-agent delegation guidance (`f4f659bf6`)
- add deepseek-flash-vision:high/:max to opencode-go (`4690df1b7`)
- add deepseek-flash-vision to opencode-go (`c7f222163`)
- add deepseek-flash-vision builtin model entries (`b8fa9d312`)
- sync client env vars to the daemon with each request (`0794084e6`)
- refresh builtin provider model list (`057f7ee71`)
- make provider disable reach live sessions at next LLM call (`cc39fd69d`)
- add LookAt tool so text-only models can view images (`c80816bca`)
- warn in /manage-providers when the server runs stale code (`5811f4939`)
- add DeepSeek/OpenAI LLM-backed web search providers with configurable chain (`4d87d0cd2`)
- document background-agent CLI in klaude-config skill (`3bbcda8e1`)
- attribute agent-to-agent sends with sender identity (`b1ff07bdc`)
- fall back to Brave when Exa search fails (`ae105bf1f`)
- make finder delegation the default for codebase searches (`09fe41316`)
- update gemini flash to 3.7 (`3585159ae`)
- follow terminal light/dark switches via mode-2031 reports (`1b0922d91`)
- add short aliases for opencode-go deepseek models (`60e4d6235`)
- refresh opencode-go model roster (`e5adb91b7`)
- support peak-hour model costs (`322b40141`)
- update Grok model preset (`92efc71a4`)
- move idle-sleep prevention from TUI to server (`e04405bb7`)
- make claude-sonnet-5 introductory pricing permanent (`cfebc8c46`)
- add short aliases for deepseek models (`52ec28bc9`)
- scale autocompact reserve by window size for earlier compaction (`7cedef213`)
- refresh builtin provider roster (`b677ddf70`)
- show temporary paths in paste markers (`c7fef3906`)
- run sub-agents as server sessions (`36139c898`)
- rich ps table and clearer agents param color (`1eba0d8af`)
- show session titles in klaude ps (`22aaa3a5c`)
- attach TUI to the server over UDS websocket (phase 3) (`07c20278a`)
- add headless agent command surface (phase 2) (`d6852ad7a`)
- replace web UI with UDS server core (phase 1) (`c1d33bac9`)
- track local git checkout updates (`89a03ff87`)
- show sub-agent model effort (`85b2ab839`)
- add interactive response copying (`824675a37`)
- add Youtu Claude Opus 4.6 (`73626b4a1`)
- prioritize outcomes in final responses (`73c49cbc4`)
- add deepseek-flash:max variant (`b91c4adee`)
- use luna for fast model (`d7c16da86`)
- update GPT-5.6 pricing and Luna options (`8cc641bd7`)
- add xAI Grok OAuth login and client (`3c9b6c4db`)
- toggle follow-up and /btw input modes (`c2b2ce322`)
- add /btw for side questions during a task (`864fecd4d`)
- retract unanswered user message on interrupt (`50f13f98c`)
- add shortcut to clear input (`8e1daea4b`)
- guide technical design discussions (`a0f6f56b6`)
- preview reasoning in compact mode (`9bf024a31`)
- rebuild transcript from event tape (`5ed82fbf0`)
- refine full transcript rendering (`222c35e0d`)
- expand full transcript details (`51a99e1fe`)
- widen Bash description column (`93f736b4c`)
- polish compact transcript rendering (`a4bec4028`)
- stabilize sub-agent activity status (`f404d8481`)
- drop thinking from the compact transcript (`b4102b633`)
- improve web tool result display (`a313f3829`)
- improve tool activity and stream display - Preserve styled tool labels in the activity spinner - Show raw first Bash command lines and active file-tool forms - Improve stream result styling and collapse layout - Update focused TUI regression tests (`a03ef871a`)
- improve subagent activity display (`e5bf3a6e4`)
- add context usage command (`5a22c8f69`)
- upgrade Opus models to Opus 5 (`f211138e6`)
- show coarse time markers in expanded transcript (`e838fd879`)
- show model effort in prompt footer (`82bc899e3`)
- mark compact sub-agent continuations (`7aa8c767c`)
- refine compact agent status display (`f81649d14`)
- add compact task metadata view (`237cff857`)
- polish compact tool and subagent status display (`4f0920d48`)
- add compact subagent transcript view (`1d6d8276e`)
- add grill-me command (`d8f25d411`)
- add Herdr agent reporting (`e98ee74a5`)
- align sub-agent metadata columns and color model names blue (`cde5e0c43`)
- add fuzzy file path completion (`4987f7ff6`)
- add Kimi K3 effort variants (`1b6fd939a`)
- load Claude Code auto memory (`531e9952f`)
- show model provider in prompt footer (`7001f3ba7`)
- show spinner while preparing session (`26a468b1f`)

### Changed

- assert the renamed trace help line (`cd4f4df58`)
- mark M0–M5 of the viewer plan as landed (`cddbfe61a`)
- record M3–M5 backend progress in the viewer plan (`1e84e3400`)
- record the implemented D1 timeline scale in the UX spec (`a66e2dd34`)
- record M2 contract details and progress in the viewer plan (`1cb7b90dd`)
- remove the checkpoint/Rewind tool mechanism (M0-1) (`7c3723f63`)
- revise viewer plan — fork route, M0 history cleanup, add UX spec (`cd84f8970`)
- revise viewer plan — vendor deepseek UI, drop auth and log tab (`fe5922960`)
- correct viewer implementation contracts (`1c165c2e7`)
- add klaude web viewer design plan (`446ab3d33`)
- remove /export-session static HTML export (`57307b0d7`)
- skip spinner status computation during transcript rebuild (`3e8fb6022`)
- split headless state into completed vs attached idle (`3dee9247b`)
- format resize watcher changes (`00dcaf514`)
- fix runner fake type annotations (`f3a0b8641`)
- silence ty diagnostics for stubbed handler kwargs (`a174c630c`)
- limit sub-agent model overrides (`9140cc007`)
- format paste marker pattern (`a60396bc0`)
- align the agents model list into global columns (`853e5777d`)
- sync multiplexer spec with implementation (`8d36451e7`)
- remove cross-process coordination, add code-fingerprint handshake (phase 4) (`e18e8d1e3`)
- feature the agent multiplexer concept (`29a943425`)
- add agent multiplexer design (`d30597c1e`)
- update task LLM config stubs (`5af48503b`)
- use DeepSeek Flash Max for Chinese subagents (`2862388ee`)
- focus prompt tests on behavior (`eaec4b981`)
- cover cache lineage in forked sub-agent (`cc707b336`)
- reuse model anchors for Azure (`2a0789b4a`)
- remove GPT-5.4 models (`ff5983789`)
- simplify large paste handling (`0725faf76`)
- simplify response language (`08fd040d2`)
- apply current ruff formatting (`9850ec7b4`)
- align spacing expectation with input padding (`bac7a9c5d`)
- unify tool presentation semantics (`50bb24e7a`)
- replace grey subagent color with deep blue (`e60860a99`)
- pad user input background (`f6e869bc9`)
- format tests (`52a5c6af7`)
- align project guidance with current architecture (`7df1b3fc5`)
- centralize transcript spacing (`f1f464e2d`)
- use tool color for markdown previews (`6cd8bbc60`)
- unify the compact/expanded rendering decision (`d3eacad50`)
- assert thinking emphasis comes from the theme (`73c1b11ca`)
- extract bash file-tracking heuristics (`913a591a1`)
- drop dead code and pass-through indirection (`f06b6dd94`)
- shrink always-loaded tool definitions by 15% (`9a8bf0edf`)
- trim repo guidelines to non-derivable gotchas (`2c74b54e1`)
- dedupe and condense model-facing instructions (`38a050d85`)
- reduce streaming render overhead (`d7f77a1d8`)
- streamline away summaries (`bd8ff799c`)
- remove external file search commands (`9ab807eed`)
- align Codex prompt cache expectation (`acb148fb5`)
- refine agent operating guidance (`c4737859a`)

### Fixed

- report declined login flows and suggest re-login on refresh failure (`d4a747e2a`)
- route GPT 6 through the GPT-5-plus family checks (`5fb5e8ec1`)
- give the session message count its own column left of the time (`add4e135c`)
- keep session titles on the conversation's main task (`90cd8f1b1`)
- render tool call names in the code-font token (`8053fc3cf`)
- add the upstream font composite tokens to the theme (`85e108916`)
- unify history coordinates and add line-indexed scan (M0-2) (`e2350d670`)
- keep unreachable-endpoint failures off the step retry budget (`e5245fd23`)
- survive macOS sleep for long-running tasks (`3f9a77bae`)
- make the first user point non-selectable in /rewind (`733277798`)
- narrow tool message param types for ty typecheck (`22fae0bce`)
- enforce plain text and 3-line cap in away summary (`ad49a7847`)
- limit self-review to one pass by default (`0a46b5365`)
- release client busy state when a turn dies on a fatal error (`528b4b49a`)
- keep tool messages contiguous when tool results carry images (`6e09161cb`)
- omit null temperature/reasoning_effort from payloads (`6e2890a8d`)
- treat empty web_search section as inherited, not disabled (`eaddefb05`)
- bind lowercase j/k for search reorder in /manage-providers (`f0c48ed03`)
- stop Alt+arrows from cancelling /manage-providers (`b84d42dae`)
- use low thinking for Gemini 3.7 Flash (`45bd8d121`)
- shrink model picker list on short terminals (`ac5d17240`)
- key skill discovery and TUI paths by work_dir, ban CWD APIs (`d499db538`)
- resolve session paths against work_dir, not process CWD (`7cae427eb`)
- send klaude-code/2 user-agent from all providers (`fda692a25`)
- enable server-side logging for --debug and /debug (`47dd23bff`)
- close completed turns in replay after a retraction (`72b72d2af`)
- finish run ops absorbed into the follow-up queue (`a118ad9e8`)
- repaint transcript on every width change (`e470734d6`)
- skip Esc retraction when the input box has text (`4ddc0991b`)
- scope Esc interrupts to the active turn (`4394eefb5`)
- stop a recovered mid-turn error from latching the queue (`05355011c`)
- queue /skill: invocations instead of rejecting them as commands (`72b657c68`)
- stop stranding queued follow-ups and freezing the input area (`c40fe6152`)
- surface pipeline failures in bash tool (`f75d38057`)
- warn and skip user providers missing protocol (`42c0245e8`)
- build a new session's LLM clients from the current config (`b724d1f35`)
- merge config writes across processes and refresh the server cache (`4495b995e`)
- reattach the client after /fork instead of submitting to the server (`7c054954a`)
- isolate event-consumer failures and log drain give-ups (`50a1052e6`)
- re-arm the follow-up drain when a background op completes (`923daf76b`)
- drain a persisted follow-up queue on attach and rehydration (`3dc8f097e`)
- apply the Esc prefill without waiting for the op wind-down (`c234c75e1`)
- survive actor reclaim and operation crashes while attached (`76a8bc724`)
- omit null fields from ps JSON (`08e652a9a`)
- restore the retracted message into the prompt at Esc time (`502662658`)
- auto-detach when the server connection is lost (`442a5074b`)
- harden attach client UX (`4a7f33cf0`)
- never hang run on a silent inherited stdin pipe (`c183a1e54`)
- harden multiplexer scheduling and recovery (`8e93bda81`)
- drop dangling tasks when replaying persisted history (`c57d7d3f1`)
- drained follow-up leaves the queue UI when its turn starts (`aa86715f8`)
- instant queue echo and Esc resumes queued turns (`e1434f7dc`)
- instant user-message echo and idle-attach spinner (`94093fda3`)
- cache request-ready image variants (`814ce48ad`)
- avoid retry prompt on user interrupt (`f7fadbc56`)
- accept typed history sequences in copy picker (`d3871ebf5`)
- shorten large paste file paths (`89b80aff5`)
- restore line-scoped Ctrl-U deletion (`c48ef4dc1`)
- stop recommending terra for subagents (`6cb4675a1`)
- preserve prompt cache across forks (`e9ae407fb`)
- preserve resumed prompt input (`f0aae3e80`)
- anchor stream collapse to scrollback writes (`2b6fffc42`)
- stabilize bottom bar height and tighten blank lines (`2d1c4da44`)
- complete Opus 5 request support (`7b3dd48a4`)
- request adaptive thinking summaries (`3a082b6ce`)
- restore cache baseline across turns (`ca9d59557`)
- stabilize bash live tail layout (`8c6a34bef`)
- truncate live stream lines to terminal width (`c097abf17`)
- load one memory file per directory (`daba62c4d`)
- emit metadata on task interrupt (`c53ce4f36`)
- stabilize prompt spacing (`4918381fe`)
- size diff panels to content (`8a10d24fb`)
- rewrap transcript after terminal resize (`95c377ea3`)
- require relative file path references (`b3ee022d9`)
- continue subagent colors across batches (`e8eaf2084`)
- avoid residual gap before question prompt (`b357f8211`)
- remove gap before question prompt (`59088dd9e`)
- replace metadata separators with spaces (`f7780f62e`)
- align attachment marks with tool icons (`a4a24fbc1`)
- clarify pending tool activity (`6e6691dd5`)
- render patch file lifecycle changes (`6681bf90f`)
- reduce terminal title spinner refresh rate (`27d1f6ef2`)
- shorten generated session titles (`ad9085dfb`)
- unify scrollback status spacing (`eef81c69c`)
- align question result panel indentation (`ef63bc07e`)
- keep maintenance review out of correctness scope (`0aff52822`)
- normalize interactive transcript spacing (`facf834b3`)
- skip notifications for cancelled tasks (`e5e1187fd`)
- wait for Ghostty title before notification (`bc6f237fa`)
- finalize title before task notification (`ae79d2b86`)
- shorten compact tool paths (`69ba35f7a`)
- parse compact bash summaries reliably (`a6eeb7ab5`)
- stabilize image result rendering (`b29bfb713`)
- preserve user language in away summaries (`f4ff63687`)
- tighten compact bash spacing (`338c21070`)
- compact cache break alerts (`3bbcd80cb`)
- narrow optional file_change_summary in apply-patch test (`5f4efa639`)
- compact diff context display (`eb4f8c9f7`)
- collapse stale status height (`60786cad8`)
- hide diffs for deleted files (`3da918090`)
- unify compact file change rendering (`4cc2e9e33`)
- preserve compact sub-agent file changes (`8bb7022ea`)
- unify shortcut key labels (`76c733cb7`)
- preserve home-relative path display (`d356d9180`)
- reduce bold status styling (`f092f369f`)
- highlight time markers (`a376ce654`)
- prefer jj workspace detection (`6fcccfd8e`)
- refine compact bash error status (`5b1b90e59`)
- soften dark green backgrounds (`c44e94180`)
- batch session replay scrollback writes (`7f77e3c64`)
- close event-loop stall and silent-death hazards (`f58b41d5a`)
- keep image processing off event loop (`03bcafe5b`)
- prevent image workloads from stalling UI (`26e5e1c9b`)
- retry terminal title updates (`99ef72607`)
- stop mid-write stalls from tearing down the bottom UI (`c5528283d`)
- stop blocking event loop on stalled terminal writes (`abac0c408`)
- clear pending queue display before flush wait (`0ed117106`)
- skip prompt_cache_options unsupported by Codex backend (`66404b1c9`)
- keep input responsive during follow-up (`790eeaa4f`)

### Other

- disable sourcemaps in the shipped bundle (`cef740ded`)
- update bundled skill assets (`4151a78ab`)
- declare websockets as a direct dependency (`853994dbc`)
- update bundled image-gen skill (`8a86072f1`)
- format (`0f0b5ffe9`)
- maintenance pass on protocol coverage, holder state, and deps (`48f181828`)
- update bundled skills (`12ba77691`)
- update bundled skills submodule (`b72a93a10`)
- fix lint, type and test failures pre-existing on main (`b8cd6ba15`)
- update bundled skills (`c1bd9b7be`)
- update Gemini Flash models (`44d167594`)
- use concise reasoning summaries (`781be4e56`)
- improve session title failure logging (`da2f91788`)
- prune legacy codex models and reorder fast_model list (`6386ef18d`)

## [2.32.0] - 2026-07-20

### Added

- blink title while awaiting answers (`3dba48a14`)
- show live subagent progress (`8480848ce`)
- show subagent thinking summaries (`146592fb9`)
- wrap provider manager navigation (`98e86ecdd`)
- coordinate background client warmup (`862b9d6d7`)
- add Kimi K3 builtin models (`9b0f198a3`)
- use apply_patch for GPT sub-agents (`4e08e5f10`)
- add provider management command (#353) (`4b19b888f`)
- add GPT-5.6 model support (#352) (`0930d4aec`)
- add grok 4.5 youtu gateway preset (#349) (`47f8f2b67`)
- add youtu gateway provider support (#348) (`4c2fd7ec1`)
- improve file change tracking and skill assets (#347) (`2a5d8e8c8`)
- split code review roles (#346) (`b99690560`)
- add sonnet 5 builtin model (#344) (`4e9d35488`)
- show long-running tool warnings (#343) (`859e21e79`)

### Changed

- defer welcome context rendering (`2e96df902`)
- open input before skill discovery (`1d8e6e11c`)
- warm providers behind the input prompt (`c3841bab8`)
- defer provider client creation (`f0c7ef884`)
- bound terminal theme detection delay (`be36c9f74`)
- load Pillow only for image processing (`e315f6ac8`)
- defer OpenAI type imports (`ed6d8c3c4`)
- show task startup feedback immediately (`17df9f464`)
- reduce interactive rendering overhead (`605fddd9e`)
- prefer terra for general tasks (`b013033f1`)
- prefer opus for frontend tasks (#355) (`564eb2eb8`)
- clarify sub-agent model selection (#354) (`eb12544a5`)

### Fixed

- run queued follow-up after interrupt (`fddc086f9`)
- replay resumed transcript after welcome context (`65454cd87`)
- count subagent thoughts by characters (`6ee00e74a`)
- skip color queries on indirect terminals (`42c5d7413`)
- preserve fallback during client warmup (`9355429a1`)
- tolerate leaked kitty keyboard mode (`728c0f341`)
- avoid redundant follow-up reviews (`c6f88a5c8`)
- prevent streaming output flicker (`b4e9761df`)
- queue split messages after active submission (`7ef276e32`)
- continue queued follow-ups after session reset (`c7a5d2f9a`)
- keep input responsive while streaming (#350) (`51b0d7729`)
- preserve bash interrupt output (#345) (`3774622b5`)

### Other

- satisfy Python validation checks (`38431c92e`)
- add direct-push validation workflow (`8ef8033e3`)
- remove retired builtin model variants (#351) (`977476754`)

## [2.31.0] - 2026-06-29

### Added

- add per-invocation model override for sub-agents ([#342](https://github.com/inspirepan/klaude-code/pull/342) by [@inspirepan](https://github.com/inspirepan))
- add fast Kimi model ([#340](https://github.com/inspirepan/klaude-code/pull/340) by [@inspirepan](https://github.com/inspirepan))
- upgrade kimi default to k2.7 code ([#338](https://github.com/inspirepan/klaude-code/pull/338) by [@inspirepan](https://github.com/inspirepan))
- improve compaction continuation cues ([#336](https://github.com/inspirepan/klaude-code/pull/336) by [@inspirepan](https://github.com/inspirepan))
- remove GitHub Copilot support ([#335](https://github.com/inspirepan/klaude-code/pull/335) by [@inspirepan](https://github.com/inspirepan))
- add Claude Opus 4.8 builtin models ([#331](https://github.com/inspirepan/klaude-code/pull/331) by [@inspirepan](https://github.com/inspirepan))
- support multiple Codex accounts ([#329](https://github.com/inspirepan/klaude-code/pull/329) by [@inspirepan](https://github.com/inspirepan))

### Changed

- align GPT system prompt tone ([#339](https://github.com/inspirepan/klaude-code/pull/339) by [@inspirepan](https://github.com/inspirepan))
- remove interactive thinking switching ([#333](https://github.com/inspirepan/klaude-code/pull/333) by [@inspirepan](https://github.com/inspirepan))
- dedup and decompose hot paths with characterization-test guard ([#332](https://github.com/inspirepan/klaude-code/pull/332) by [@inspirepan](https://github.com/inspirepan))
- rename model turn execution to step ([#330](https://github.com/inspirepan/klaude-code/pull/330) by [@inspirepan](https://github.com/inspirepan))

### Fixed

- send fresh turn after Esc-interrupt instead of queueing ([#341](https://github.com/inspirepan/klaude-code/pull/341) by [@inspirepan](https://github.com/inspirepan))
- ignore fork summary meta-instructions ([#337](https://github.com/inspirepan/klaude-code/pull/337) by [@inspirepan](https://github.com/inspirepan))

### Other

- update builtin model pricing ([#334](https://github.com/inspirepan/klaude-code/pull/334) by [@inspirepan](https://github.com/inspirepan))
- sync lockfile for v2.30.0 (`b455aaeb2`)

## [2.30.0] - 2026-05-20

### Added

- polish prompt bottom layout ([#321](https://github.com/inspirepan/klaude-code/pull/321) by [@inspirepan](https://github.com/inspirepan))

### Fixed

- improve model resolution and Gemini tool history ([#328](https://github.com/inspirepan/klaude-code/pull/328) by [@inspirepan](https://github.com/inspirepan))
- stabilize interactive prompt behavior ([#326](https://github.com/inspirepan/klaude-code/pull/326) by [@inspirepan](https://github.com/inspirepan))
- support model fallback with visible TUI status ([#325](https://github.com/inspirepan/klaude-code/pull/325) by [@inspirepan](https://github.com/inspirepan))
- split queued follow-up edits explicitly ([#324](https://github.com/inspirepan/klaude-code/pull/324) by [@inspirepan](https://github.com/inspirepan))
- stabilize prompt footer rendering ([#323](https://github.com/inspirepan/klaude-code/pull/323))
- grow input for soft-wrapped lines ([#322](https://github.com/inspirepan/klaude-code/pull/322))
- polish input status rendering ([#320](https://github.com/inspirepan/klaude-code/pull/320) by [@inspirepan](https://github.com/inspirepan))

### Other

- update gemini flash to 3.5 ([#327](https://github.com/inspirepan/klaude-code/pull/327) by [@inspirepan](https://github.com/inspirepan))

## [2.29.0] - 2026-05-08

### Added

- support queued follow-up input ([#319](https://github.com/inspirepan/klaude-code/pull/319) by [@inspirepan](https://github.com/inspirepan))
- support CJK inline @-file syntax and git file change tracking ([#316](https://github.com/inspirepan/klaude-code/pull/316) by [@inspirepan](https://github.com/inspirepan))

### Fixed

- SOCKS proxy support, lower gpt-5.5 reasoning effort, exclude dep dirs from file tracking ([#317](https://github.com/inspirepan/klaude-code/pull/317) by [@inspirepan](https://github.com/inspirepan))
- enable eager input streaming for Opus 4.7 ([#315](https://github.com/inspirepan/klaude-code/pull/315))
- improve diff rendering and SOCKS proxy installs ([#314](https://github.com/inspirepan/klaude-code/pull/314))

## [2.28.0] - 2026-04-30

### Added

- support model aliases ([#310](https://github.com/inspirepan/klaude-code/pull/310) by [@inspirepan](https://github.com/inspirepan))
- add model fallback chains and preserve /model defaults ([#308](https://github.com/inspirepan/klaude-code/pull/308) by [@inspirepan](https://github.com/inspirepan))
- show active model in prompt placeholder ([#304](https://github.com/inspirepan/klaude-code/pull/304) by [@inspirepan](https://github.com/inspirepan))

### Fixed

- hide empty error usage cost ([#313](https://github.com/inspirepan/klaude-code/pull/313) by [@inspirepan](https://github.com/inspirepan))
- preserve fallback chain for selected models ([#312](https://github.com/inspirepan/klaude-code/pull/312) by [@inspirepan](https://github.com/inspirepan))
- address runtime and read preview regressions ([#311](https://github.com/inspirepan/klaude-code/pull/311) by [@inspirepan](https://github.com/inspirepan))
- prevent duplicate paste attachment reminders after compaction ([#309](https://github.com/inspirepan/klaude-code/pull/309) by [@inspirepan](https://github.com/inspirepan))
- preserve DeepSeek thinking blocks and normalize paste data ([#307](https://github.com/inspirepan/klaude-code/pull/307) by [@inspirepan](https://github.com/inspirepan))
- refresh provider configs and stream handling ([#306](https://github.com/inspirepan/klaude-code/pull/306) by [@inspirepan](https://github.com/inspirepan))
- cap attachment reminders and harden session test isolation ([#305](https://github.com/inspirepan/klaude-code/pull/305) by [@inspirepan](https://github.com/inspirepan))

## [2.27.0] - 2026-04-23

### Added

- add transport switch and harden ConverseStream content ([#302](https://github.com/inspirepan/klaude-code/pull/302) by [@inspirepan](https://github.com/inspirepan))

### Fixed

- refine task UX and suggestion reliability ([#303](https://github.com/inspirepan/klaude-code/pull/303) by [@inspirepan](https://github.com/inspirepan))

## [2.26.0] - 2026-04-22

### Added

- propagate session_id to fork LLM calls ([#300](https://github.com/inspirepan/klaude-code/pull/300))
- validate main_model at startup + prompt suggestion UX polish ([#298](https://github.com/inspirepan/klaude-code/pull/298))
- unified theme palette and x-session-id header for all LLM clients ([#297](https://github.com/inspirepan/klaude-code/pull/297))
- prompt cache sharing, next-prompt prediction, and model UX improvements ([#296](https://github.com/inspirepan/klaude-code/pull/296))
- add moonshot-ai provider and style aborted tool results with interrupt theme ([#295](https://github.com/inspirepan/klaude-code/pull/295))
- auto-upgrade on startup, empty-response recovery, and pyright fixes ([#294](https://github.com/inspirepan/klaude-code/pull/294))
- add azure responses provider and improve TUI context UX ([#291](https://github.com/inspirepan/klaude-code/pull/291))
- bedrock ConverseStream, config cleanups, cost default 7d, CJK @-path fix ([#290](https://github.com/inspirepan/klaude-code/pull/290))
- improve model search and various TUI/config fixes ([#289](https://github.com/inspirepan/klaude-code/pull/289))
- add away-summary recaps and streamline turn handling ([#288](https://github.com/inspirepan/klaude-code/pull/288))
- upgrade to Claude Opus 4.7 with effort/verbosity split ([#285](https://github.com/inspirepan/klaude-code/pull/285))
- improve tool gating and bash mode UX ([#284](https://github.com/inspirepan/klaude-code/pull/284))
- add /export-session command with premium HTML export ([#283](https://github.com/inspirepan/klaude-code/pull/283))
- refine user input and streamed output rendering ([#279](https://github.com/inspirepan/klaude-code/pull/279))
- prefill search and upgrade glm 5.1 ([#271](https://github.com/inspirepan/klaude-code/pull/271))
- add AWS Bedrock provider and expand logout support ([#268](https://github.com/inspirepan/klaude-code/pull/268))
- merge welcome context and skills ([#266](https://github.com/inspirepan/klaude-code/pull/266))
- hot reload newly added skills ([#265](https://github.com/inspirepan/klaude-code/pull/265))
- attach available skill listings to developer messages ([#262](https://github.com/inspirepan/klaude-code/pull/262))

### Changed

- migrate type checker to ty and optimize CI ([#299](https://github.com/inspirepan/klaude-code/pull/299))
- reorganize flat tests/ into domain sub-packages (`80e7b7dc0`)
- split config.py and reorganize config package (`17c1a9c0e`)
- reorganize module layout ([#293](https://github.com/inspirepan/klaude-code/pull/293))
- polish message cards and truncation behavior ([#292](https://github.com/inspirepan/klaude-code/pull/292))
- mark Opus 4.7 workarounds as TODO (`a83aa6d32`)
- drop null fields when serializing session state ([#287](https://github.com/inspirepan/klaude-code/pull/287))
- delay PR browser open and drop todo nudge attachment ([#286](https://github.com/inspirepan/klaude-code/pull/286))
- remove stack splitting guidance ([#270](https://github.com/inspirepan/klaude-code/pull/270))
- split install into Python and web targets ([#269](https://github.com/inspirepan/klaude-code/pull/269))
- use monospace font for model ID in TaskMetadata ([#263](https://github.com/inspirepan/klaude-code/pull/263))
- make JSON copy buttons visible + feat(prompts): add verbosity controls ([#259](https://github.com/inspirepan/klaude-code/pull/259))

### Fixed

- enable Kitty graphics for Warp terminal ([#301](https://github.com/inspirepan/klaude-code/pull/301))
- refine tool result rendering ([#280](https://github.com/inspirepan/klaude-code/pull/280))
- stabilize image history and tui fallbacks ([#277](https://github.com/inspirepan/klaude-code/pull/277))
- isolate apply_patch failures per file ([#276](https://github.com/inspirepan/klaude-code/pull/276))
- align dynamic headers ([#275](https://github.com/inspirepan/klaude-code/pull/275))
- fix builtin model list entries ([#274](https://github.com/inspirepan/klaude-code/pull/274))
- handle malformed finish reasons ([#273](https://github.com/inspirepan/klaude-code/pull/273))
- preserve picker order and interrupt behavior ([#272](https://github.com/inspirepan/klaude-code/pull/272))
- various tui and compaction fixes ([#264](https://github.com/inspirepan/klaude-code/pull/264))
- move blank lines to content boundaries ([#261](https://github.com/inspirepan/klaude-code/pull/261))
- detect stale web dependencies ([#260](https://github.com/inspirepan/klaude-code/pull/260))

### Other

- bump submodule to sync code-reviewer/code-simplifier rename (`e0978c351`)
- Merge pull request #282 from inspirepan/feat/bash-tool-descriptions ([#282](https://github.com/inspirepan/klaude-code/pull/282))
- Revert "fix(tui): add gap above bash live region" ([#281](https://github.com/inspirepan/klaude-code/pull/281))
- Merge pull request #278 from inspirepan/refactor/tui-prompt-caching ([#278](https://github.com/inspirepan/klaude-code/pull/278))

## [2.25.0] - 2026-04-06

### Added

- add Other option to all questions and improve TUI layout ([#257](https://github.com/inspirepan/klaude-code/pull/257))
- use interactive shell to support user aliases ([#254](https://github.com/inspirepan/klaude-code/pull/254))
- agent test harness, sub-agent rename, ask-user-question markdown previews ([#251](https://github.com/inspirepan/klaude-code/pull/251))
- improve agent prompting and terminal rendering ([#249](https://github.com/inspirepan/klaude-code/pull/249))
- add simplifier sub-agent, MiniMax provider, and multiple refinements ([#246](https://github.com/inspirepan/klaude-code/pull/246))
- add fast mode presets and input fixes ([#241](https://github.com/inspirepan/klaude-code/pull/241))
- handoff tool, file tool alignment, theme refactor, and completer improvements ([#239](https://github.com/inspirepan/klaude-code/pull/239))
- prioritize Exa over Brave as default search provider ([#237](https://github.com/inspirepan/klaude-code/pull/237))
- refactor profiles, add review/memory agents, fix tool handling ([#234](https://github.com/inspirepan/klaude-code/pull/234))
- improve web command and tui skill warnings ([#233](https://github.com/inspirepan/klaude-code/pull/233))
- add model-specific prompts ([#220](https://github.com/inspirepan/klaude-code/pull/220))
- add edit/write tool usage guidance to system prompt ([#219](https://github.com/inspirepan/klaude-code/pull/219))

### Changed

- add open command to submit-pr skill for opening PR in browser ([#256](https://github.com/inspirepan/klaude-code/pull/256))
- simplify sub-agent guidance and terminal prompts ([#250](https://github.com/inspirepan/klaude-code/pull/250))
- dissolve core/ package into top-level agent/, control/, prompts/, tool/ modules ([#248](https://github.com/inspirepan/klaude-code/pull/248))
- apply Schoger UI polish -- ring edges, concentric radius, typography ([#247](https://github.com/inspirepan/klaude-code/pull/247))
- improve attachments, skills, sub-agents, and TUI ([#245](https://github.com/inspirepan/klaude-code/pull/245))
- tighten prompt composition and jj stack handling ([#244](https://github.com/inspirepan/klaude-code/pull/244))
- rename reminder to attachment and port upstream improvements ([#240](https://github.com/inspirepan/klaude-code/pull/240))
- add stacked PR guidance to submit-pr skill ([#231](https://github.com/inspirepan/klaude-code/pull/231))
- enable additional Geist OpenType stylistic sets ([#230](https://github.com/inspirepan/klaude-code/pull/230))
- overhaul prompt system, rename explore to finder, fix config save ([#221](https://github.com/inspirepan/klaude-code/pull/221))

### Fixed

- suppress TUI empty code block artifact and support custom Bedrock provider setup ([#258](https://github.com/inspirepan/klaude-code/pull/258))
- deduplicate symlinked CLAUDE.md / AGENTS.md files ([#255](https://github.com/inspirepan/klaude-code/pull/255))
- skip Kitty graphics on unsupported terminals ([#252](https://github.com/inspirepan/klaude-code/pull/252))
- stabilize tool block status indicator ([#242](https://github.com/inspirepan/klaude-code/pull/242))
- downscale images exceeding 8000px dimension limit before sending to Anthropic API ([#238](https://github.com/inspirepan/klaude-code/pull/238))
- misc fixes and sub-agent tool cleanup ([#235](https://github.com/inspirepan/klaude-code/pull/235))
- preserve partial output in tool result on timeout ([#232](https://github.com/inspirepan/klaude-code/pull/232))
- improve planned group boundaries and render rewind note as markdown ([#229](https://github.com/inspirepan/klaude-code/pull/229))
- disable uvicorn websocket keepalive ping to suppress ConnectionClosedError noise ([#223](https://github.com/inspirepan/klaude-code/pull/223))
- avoid duplicate todo explanation rendering ([#222](https://github.com/inspirepan/klaude-code/pull/222))
- stop preserving bash live tail height ([#218](https://github.com/inspirepan/klaude-code/pull/218))
- reduce live height reset threshold ([#217](https://github.com/inspirepan/klaude-code/pull/217))
- handle missing image files and improve type safety ([#216](https://github.com/inspirepan/klaude-code/pull/216))

### Other

- simplify editor invocation, guard empty skill assets, fix web lint ([#253](https://github.com/inspirepan/klaude-code/pull/253))
- Merge pull request #243 from inspirepan/fix/todo-plain-cards ([#243](https://github.com/inspirepan/klaude-code/pull/243))
- update skill/assets submodule ([#236](https://github.com/inspirepan/klaude-code/pull/236))
- merge stacked PRs #224-#227 into main ([#228](https://github.com/inspirepan/klaude-code/pull/228))
- update uv lock (`82ee1005`)

## [2.24.0] - 2026-03-27

### Added

- add copy buttons for user and assistant messages ([#215](https://github.com/inspirepan/klaude-code/pull/215) by [@inspirepan](https://github.com/inspirepan))
- replace temporary green background with persistent unread dot ([#209](https://github.com/inspirepan/klaude-code/pull/209) by [@inspirepan](https://github.com/inspirepan))
- blink browser and terminal title with ▫/▪ while task is running ([#208](https://github.com/inspirepan/klaude-code/pull/208) by [@inspirepan](https://github.com/inspirepan))
- persist composer draft per session in localStorage ([#207](https://github.com/inspirepan/klaude-code/pull/207) by [@inspirepan](https://github.com/inspirepan))
- code quality cleanup and restore lost changes ([#206](https://github.com/inspirepan/klaude-code/pull/206) by [@inspirepan](https://github.com/inspirepan))
- skip first-token timeout for large context inputs ([#204](https://github.com/inspirepan/klaude-code/pull/204) by [@inspirepan](https://github.com/inspirepan))
- exclude trailing messages from planned group and add expand/collapse to summaries ([#203](https://github.com/inspirepan/klaude-code/pull/203) by [@inspirepan](https://github.com/inspirepan))
- UI improvements, perf optimizations, and new features ([#202](https://github.com/inspirepan/klaude-code/pull/202) by [@inspirepan](https://github.com/inspirepan))
- add input placeholder and OSC94 env toggle ([#201](https://github.com/inspirepan/klaude-code/pull/201) by [@inspirepan](https://github.com/inspirepan))
- batch UI polish — fonts, animations, sub-agents, scroll ([#200](https://github.com/inspirepan/klaude-code/pull/200) by [@inspirepan](https://github.com/inspirepan))
- improve scroll behavior and fix UI transition glitches ([#199](https://github.com/inspirepan/klaude-code/pull/199) by [@inspirepan](https://github.com/inspirepan))
- typography overhaul, task metadata redesign, and UI polish ([#196](https://github.com/inspirepan/klaude-code/pull/196) by [@inspirepan](https://github.com/inspirepan))
- polish design system, add i18n, and improve UI components ([#194](https://github.com/inspirepan/klaude-code/pull/194) by [@inspirepan](https://github.com/inspirepan))
- add filesystem directory completion to workspace picker ([#189](https://github.com/inspirepan/klaude-code/pull/189) by [@inspirepan](https://github.com/inspirepan))
- forward sub-agent events through WebSocket ([#187](https://github.com/inspirepan/klaude-code/pull/187) by [@inspirepan](https://github.com/inspirepan))
- UI polish, history API staleness fix, and session card flash fix ([#184](https://github.com/inspirepan/klaude-code/pull/184) by [@inspirepan](https://github.com/inspirepan))
- improve session UI, task metadata display and sub-agent history replay ([#182](https://github.com/inspirepan/klaude-code/pull/182))
- switch to forked session directly instead of showing resume command ([#179](https://github.com/inspirepan/klaude-code/pull/179))
- increase first token timeout from 30s to 60s ([#170](https://github.com/inspirepan/klaude-code/pull/170))
- support multiple skill references in a single user message ([#168](https://github.com/inspirepan/klaude-code/pull/168))
- sticky status bar, header polish, and sidebar enhancements ([#167](https://github.com/inspirepan/klaude-code/pull/167))
- refine sidebar and message metadata ([#165](https://github.com/inspirepan/klaude-code/pull/165))
- support forked sub-agent context ([#164](https://github.com/inspirepan/klaude-code/pull/164))
- improve scroll behavior and tool header collapse timing ([#163](https://github.com/inspirepan/klaude-code/pull/163))
- add sidebar archive cleanup ([#160](https://github.com/inspirepan/klaude-code/pull/160))
- add gpt-5.4-mini and isolate response streams ([#159](https://github.com/inspirepan/klaude-code/pull/159))
- add sora video generation skill ([#157](https://github.com/inspirepan/klaude-code/pull/157))
- add /web command for web mode ([#154](https://github.com/inspirepan/klaude-code/pull/154))
- add fade-in animation for streaming tool result lines ([#150](https://github.com/inspirepan/klaude-code/pull/150))
- add make install target and remap web font size scale ([#146](https://github.com/inspirepan/klaude-code/pull/146))
- render colored file stats in tool summary ([#145](https://github.com/inspirepan/klaude-code/pull/145))
- typography improvements, SubAgent UI redesign, and font update ([#141](https://github.com/inspirepan/klaude-code/pull/141))
- add @file completion in composer ([#138](https://github.com/inspirepan/klaude-code/pull/138))
- support local git self-upgrades ([#137](https://github.com/inspirepan/klaude-code/pull/137))
- improve composer attachments and message UI ([#136](https://github.com/inspirepan/klaude-code/pull/136))

### Changed

- load all memory files per directory and remove recursive @ loading ([#212](https://github.com/inspirepan/klaude-code/pull/212) by [@inspirepan](https://github.com/inspirepan))
- remove EmitOsc94Error command ([#211](https://github.com/inspirepan/klaude-code/pull/211) by [@inspirepan](https://github.com/inspirepan))
- improve prompts, add CI watch loop, fix websocket hang ([#195](https://github.com/inspirepan/klaude-code/pull/195) by [@inspirepan](https://github.com/inspirepan))
- unify update_plan into TodoWrite with explanation field ([#192](https://github.com/inspirepan/klaude-code/pull/192) by [@inspirepan](https://github.com/inspirepan))
- make work_dir parameter required, remove implicit Path.cwd() fallbacks ([#185](https://github.com/inspirepan/klaude-code/pull/185) by [@inspirepan](https://github.com/inspirepan))
- remove metadata from sub-agent status lines ([#180](https://github.com/inspirepan/klaude-code/pull/180))
- reduce useEffect usage with useMountEffect hook and derived state ([#176](https://github.com/inspirepan/klaude-code/pull/176))
- fall back to npm when pnpm is not available ([#175](https://github.com/inspirepan/klaude-code/pull/175))
- improve collapse behavior, layout stability, and UI polish ([#174](https://github.com/inspirepan/klaude-code/pull/174))

### Fixed

- strip thinking content from error/interrupt recovery paths ([#214](https://github.com/inspirepan/klaude-code/pull/214) by [@inspirepan](https://github.com/inspirepan))
- handle reworded todo content in planned group completion check ([#213](https://github.com/inspirepan/klaude-code/pull/213) by [@inspirepan](https://github.com/inspirepan))
- preserve line breaks in ThinkingBlock code blocks ([#210](https://github.com/inspirepan/klaude-code/pull/210) by [@inspirepan](https://github.com/inspirepan))
- eagerly finalize pending request on resolve to fix stale waiting_user_input state ([#205](https://github.com/inspirepan/klaude-code/pull/205) by [@inspirepan](https://github.com/inspirepan))
- auto-discover AGENTS.md when @ referencing directories ([#190](https://github.com/inspirepan/klaude-code/pull/190) by [@inspirepan](https://github.com/inspirepan))
- suppress false duplicate warnings for symlinked skills ([#191](https://github.com/inspirepan/klaude-code/pull/191) by [@ustc-taoyang](https://github.com/ustc-taoyang))
- downgrade eslint to v9 and use global setTimeout ([#188](https://github.com/inspirepan/klaude-code/pull/188) by [@ustc-taoyang](https://github.com/ustc-taoyang))
- improve session card archive button layout ([#186](https://github.com/inspirepan/klaude-code/pull/186) by [@inspirepan](https://github.com/inspirepan))
- persist is_partial flag on TaskMetadataItem for replay ([#183](https://github.com/inspirepan/klaude-code/pull/183) by [@inspirepan](https://github.com/inspirepan))
- suppress Ctrl+C traceback and fix pnpm v10 dev server startup ([#181](https://github.com/inspirepan/klaude-code/pull/181))
- improve tool tooltip and archive cleanup UX ([#178](https://github.com/inspirepan/klaude-code/pull/178))
- strip dangling tool calls from forked/interrupted history ([#173](https://github.com/inspirepan/klaude-code/pull/173))
- pass work_dir as cwd to subprocess exec ([#172](https://github.com/inspirepan/klaude-code/pull/172))
- detect actual image format from magic bytes to correct MIME type mismatch ([#169](https://github.com/inspirepan/klaude-code/pull/169))
- resolve sub-agent model preference lists ([#162](https://github.com/inspirepan/klaude-code/pull/162))
- support sub-agent model preference lists ([#161](https://github.com/inspirepan/klaude-code/pull/161))
- correct sub-agent collapse overflow ([#158](https://github.com/inspirepan/klaude-code/pull/158))
- only add cache_control to last user/tool message for Claude via OpenRouter ([#152](https://github.com/inspirepan/klaude-code/pull/152))
- auto-install missing frontend deps ([#151](https://github.com/inspirepan/klaude-code/pull/151))
- enforce base64 size limit when resizing inline images ([#149](https://github.com/inspirepan/klaude-code/pull/149))
- restore pending interactions after websocket reconnect ([#148](https://github.com/inspirepan/klaude-code/pull/148))
- improve browser impersonation, gzip support, readability extraction, and retry ([#140](https://github.com/inspirepan/klaude-code/pull/140))
- keep tool_result adjacent to tool_use on interrupt ([#135](https://github.com/inspirepan/klaude-code/pull/135))

### Other

- Merge pull request #198 from inspirepan/feat/session-ux-reliability ([#198](https://github.com/inspirepan/klaude-code/pull/198) by [@inspirepan](https://github.com/inspirepan))
- Merge pull request #197 from inspirepan/feat/title-blink-cli-lazy ([#197](https://github.com/inspirepan/klaude-code/pull/197) by [@inspirepan](https://github.com/inspirepan))
- update skill assets submodule ([#177](https://github.com/inspirepan/klaude-code/pull/177))
- add systematic web frontend build script and fix sdist packaging ([#171](https://github.com/inspirepan/klaude-code/pull/171))
- Merge pull request #156 from inspirepan/codex/remove-resume-parameter-from-subagent ([#156](https://github.com/inspirepan/klaude-code/pull/156))
- add pnpm install for web/ in make install ([#155](https://github.com/inspirepan/klaude-code/pull/155))
- update skill assets submodule and exclude from linting ([#153](https://github.com/inspirepan/klaude-code/pull/153))
- merge stacked PRs #142-#144 into main (`19aab215`)
- Merge pull request #139 from inspirepan/feat/web-session-stream-and-ui-polish ([#139](https://github.com/inspirepan/klaude-code/pull/139))

## [2.23.0] - 2026-03-12

### Added

- implement ask_user_question interaction flow ([#134](https://github.com/inspirepan/klaude-code/pull/134) by [@inspirepan](https://github.com/inspirepan))
- refine session sidebar interactions and metadata ([#132](https://github.com/inspirepan/klaude-code/pull/132) by [@inspirepan](https://github.com/inspirepan))
- add GPT phase channel guidance ([#131](https://github.com/inspirepan/klaude-code/pull/131) by [@inspirepan](https://github.com/inspirepan))
- revamp model selection and request flow ([#129](https://github.com/inspirepan/klaude-code/pull/129) by [@inspirepan](https://github.com/inspirepan))
- add new session overlay flow ([#128](https://github.com/inspirepan/klaude-code/pull/128) by [@inspirepan](https://github.com/inspirepan))
- stream bash output as live tail ([#126](https://github.com/inspirepan/klaude-code/pull/126) by [@inspirepan](https://github.com/inspirepan))
- load git-root memory and skill conflict warnings ([#125](https://github.com/inspirepan/klaude-code/pull/125) by [@inspirepan](https://github.com/inspirepan))
- clarify bash tool execution guidance ([#121](https://github.com/inspirepan/klaude-code/pull/121) by [@inspirepan](https://github.com/inspirepan))
- improve sidebar panel interactions ([#117](https://github.com/inspirepan/klaude-code/pull/117) by [@inspirepan](https://github.com/inspirepan))
- stream bash output in tui ([#115](https://github.com/inspirepan/klaude-code/pull/115) by [@inspirepan](https://github.com/inspirepan))
- polish composer docked layout ([#111](https://github.com/inspirepan/klaude-code/pull/111) by [@inspirepan](https://github.com/inspirepan))
- support fast model selection in /sub-agent-model ([#110](https://github.com/inspirepan/klaude-code/pull/110) by [@inspirepan](https://github.com/inspirepan))
- support Exa provider and explicit missing-key failure ([#107](https://github.com/inspirepan/klaude-code/pull/107) by [@inspirepan](https://github.com/inspirepan))
- enforce session holder ownership ([#106](https://github.com/inspirepan/klaude-code/pull/106))
- add cross-process live session support ([#102](https://github.com/inspirepan/klaude-code/pull/102))
- skip empty jj commits & refine thinking block style ([#99](https://github.com/inspirepan/klaude-code/pull/99))
- add gemini flash lite model ([#97](https://github.com/inspirepan/klaude-code/pull/97))
- improve session conversation workflow ([#95](https://github.com/inspirepan/klaude-code/pull/95))
- stabilize session title topic ([#96](https://github.com/inspirepan/klaude-code/pull/96))
- surface session work summaries ([#94](https://github.com/inspirepan/klaude-code/pull/94))
- improve session title prompting ([#93](https://github.com/inspirepan/klaude-code/pull/93))
- bundle frontend assets in wheel ([#92](https://github.com/inspirepan/klaude-code/pull/92))
- tighten titles and polish web ui ([#91](https://github.com/inspirepan/klaude-code/pull/91))
- generate and surface session titles ([#89](https://github.com/inspirepan/klaude-code/pull/89))
- refactor SessionCard layout for better status and archive button positioning ([#85](https://github.com/inspirepan/klaude-code/pull/85))
- font updates and session UI improvements ([#84](https://github.com/inspirepan/klaude-code/pull/84))
- add gpt-5.4-medium model to all gpt-5.4 providers ([#81](https://github.com/inspirepan/klaude-code/pull/81))
- enhance ask_user_question UX and formatting ([#80](https://github.com/inspirepan/klaude-code/pull/80))
- enhance UI components and user message UX ([#77](https://github.com/inspirepan/klaude-code/pull/77))
- add text collapsing and image zoom ([#75](https://github.com/inspirepan/klaude-code/pull/75))
- deliver phase 1 ([#72](https://github.com/inspirepan/klaude-code/pull/72))
- add gpt-5.4 model presets ([#73](https://github.com/inspirepan/klaude-code/pull/73))
- persist raw unified diff in tool UI extras ([#71](https://github.com/inspirepan/klaude-code/pull/71))
- refine log viewer and compaction triggering ([#68](https://github.com/inspirepan/klaude-code/pull/68))
- improve model version tracking and update default gemini models ([#67](https://github.com/inspirepan/klaude-code/pull/67))
- preview likely files for missing file paths ([#59](https://github.com/inspirepan/klaude-code/pull/59))
- preserve usage and cost metadata across replay and task boundaries ([#55](https://github.com/inspirepan/klaude-code/pull/55))
- suggest similar paths when file not found ([#53](https://github.com/inspirepan/klaude-code/pull/53))

### Changed

- move remotion-best-practices to submodule ([#124](https://github.com/inspirepan/klaude-code/pull/124) by [@ustc-taoyang](https://github.com/ustc-taoyang))
- note required submodule sync command (`84d291f4f`)
- batch message updates and smooth streaming UI ([#122](https://github.com/inspirepan/klaude-code/pull/122) by [@inspirepan](https://github.com/inspirepan))
- split monolithic runtime.py into focused modules ([#119](https://github.com/inspirepan/klaude-code/pull/119) by [@inspirepan](https://github.com/inspirepan))
- unify model picker style across /model and /sub-agent-model ([#114](https://github.com/inspirepan/klaude-code/pull/114) by [@inspirepan](https://github.com/inspirepan))
- split message and composer ui ([#105](https://github.com/inspirepan/klaude-code/pull/105))
- extract session title logic ([#98](https://github.com/inspirepan/klaude-code/pull/98))
- polish UI, refactor components and improve search ([#88](https://github.com/inspirepan/klaude-code/pull/88))
- sync built-in provider models table ([#74](https://github.com/inspirepan/klaude-code/pull/74))
- rename runtime command dispatchers to operation ([#70](https://github.com/inspirepan/klaude-code/pull/70))
- migrate commands to op+event workflow ([#69](https://github.com/inspirepan/klaude-code/pull/69))
- remove unused style parameter from log and log_debug ([#66](https://github.com/inspirepan/klaude-code/pull/66))
- implement multi-session actor-based runtime architecture ([#64](https://github.com/inspirepan/klaude-code/pull/64))
- simplify placeholder text in commands ([#58](https://github.com/inspirepan/klaude-code/pull/58))
- simplify list models display ([#57](https://github.com/inspirepan/klaude-code/pull/57))

### Fixed

- preserve string tool content for chat completions ([#133](https://github.com/inspirepan/klaude-code/pull/133) by [@inspirepan](https://github.com/inspirepan))
- improve compaction retry flow and live tail limits ([#130](https://github.com/inspirepan/klaude-code/pull/130) by [@inspirepan](https://github.com/inspirepan))
- emit final tool result for bash mode ([#127](https://github.com/inspirepan/klaude-code/pull/127) by [@inspirepan](https://github.com/inspirepan))
- skip continuation prompt when only thinking content is produced ([#120](https://github.com/inspirepan/klaude-code/pull/120) by [@inspirepan](https://github.com/inspirepan))
- stabilize streamed command rendering ([#116](https://github.com/inspirepan/klaude-code/pull/116))
- unify interrupt continuation prompt flow ([#113](https://github.com/inspirepan/klaude-code/pull/113) by [@inspirepan](https://github.com/inspirepan))
- clean up empty sessions on exit ([#112](https://github.com/inspirepan/klaude-code/pull/112) by [@inspirepan](https://github.com/inspirepan))
- clear stale sub-agent status after sub-agent failures ([#108](https://github.com/inspirepan/klaude-code/pull/108) by [@inspirepan](https://github.com/inspirepan))
- stabilize runtime state persistence and web session UI ([#104](https://github.com/inspirepan/klaude-code/pull/104))
- preserve runtime state and refine web session status ([#103](https://github.com/inspirepan/klaude-code/pull/103))
- refine sub-agent tool preview ([#101](https://github.com/inspirepan/klaude-code/pull/101))
- refine session list and developer message spacing ([#100](https://github.com/inspirepan/klaude-code/pull/100))
- cancel pending websocket task on shutdown ([#90](https://github.com/inspirepan/klaude-code/pull/90))
- normalize status labels and web interrupt exit ([#87](https://github.com/inspirepan/klaude-code/pull/87))
- separate ask-user-question summary items ([#86](https://github.com/inspirepan/klaude-code/pull/86))
- handle connection reset errors ([#83](https://github.com/inspirepan/klaude-code/pull/83))
- abort cancelled response websocket ([#82](https://github.com/inspirepan/klaude-code/pull/82))
- simplify missing-file error suggestions ([#79](https://github.com/inspirepan/klaude-code/pull/79))
- properly track truncation and quota in file completion ([#76](https://github.com/inspirepan/klaude-code/pull/76))
- auto-install missing JS dependencies ([#65](https://github.com/inspirepan/klaude-code/pull/65))
- account anthropic cache write tokens ([#63](https://github.com/inspirepan/klaude-code/pull/63))
- improve ask-user-question result rendering ([#62](https://github.com/inspirepan/klaude-code/pull/62))
- make stream-error retry continuation prompt model-agnostic ([#60](https://github.com/inspirepan/klaude-code/pull/60))
- add first-token retry and google timeouts ([#56](https://github.com/inspirepan/klaude-code/pull/56))
- improve error handling and dependency checking ([#54](https://github.com/inspirepan/klaude-code/pull/54))
- preserve streamed ordered list lines ([#52](https://github.com/inspirepan/klaude-code/pull/52))

### Other

- update skill assets to latest ([#123](https://github.com/inspirepan/klaude-code/pull/123) by [@inspirepan](https://github.com/inspirepan))
- rename remotion to remotion-best-practices (`b284dd16a`)
- move remotion-best-practices from user to project level ([#118](https://github.com/inspirepan/klaude-code/pull/118) by [@ustc-taoyang](https://github.com/ustc-taoyang))
- migrate assets to submodule and update release flow (`63e62c1bc`)
- remove opencode-zen from builtin providers ([#109](https://github.com/inspirepan/klaude-code/pull/109) by [@inspirepan](https://github.com/inspirepan))
- add ESLint and Prettier, integrate into Makefile ([#78](https://github.com/inspirepan/klaude-code/pull/78))

## [2.22.0] - 2026-03-01

### Added

- rename tool to Agent and refine model-role config ([#50](https://github.com/inspirepan/klaude-code/pull/50) by [@inspirepan](https://github.com/inspirepan))
- support fallback env var syntax ([#47](https://github.com/inspirepan/klaude-code/pull/47) by [@inspirepan](https://github.com/inspirepan))
- normalize model defaults and refresh builtins ([#45](https://github.com/inspirepan/klaude-code/pull/45) by [@inspirepan](https://github.com/inspirepan))
- add kimi-k2.5 model config, refactor slash command order ([#44](https://github.com/inspirepan/klaude-code/pull/44) by [@inspirepan](https://github.com/inspirepan))
- improve command flow and debug log viewer ([#43](https://github.com/inspirepan/klaude-code/pull/43) by [@inspirepan](https://github.com/inspirepan))
- improve ask-user-question multi-select UX ([#41](https://github.com/inspirepan/klaude-code/pull/41) by [@inspirepan](https://github.com/inspirepan))
- improve slash/skill completion relevance ([#40](https://github.com/inspirepan/klaude-code/pull/40) by [@inspirepan](https://github.com/inspirepan))
- optimize schema and UX ([#39](https://github.com/inspirepan/klaude-code/pull/39) by [@inspirepan](https://github.com/inspirepan))
- add copilot sonnet-4.5 and memory truncation metadata ([#38](https://github.com/inspirepan/klaude-code/pull/38) by [@inspirepan](https://github.com/inspirepan))
- notify input prompts and polish welcome labels ([#37](https://github.com/inspirepan/klaude-code/pull/37) by [@inspirepan](https://github.com/inspirepan))
- improve AskUserQuestion terminal workflow ([#36](https://github.com/inspirepan/klaude-code/pull/36) by [@inspirepan](https://github.com/inspirepan))
- add AskUserQuestion end-to-end user interaction flow ([#35](https://github.com/inspirepan/klaude-code/pull/35) by [@inspirepan](https://github.com/inspirepan))
- standardize system-reminder tags ([#33](https://github.com/inspirepan/klaude-code/pull/33) by [@inspirepan](https://github.com/inspirepan))
- centralize image resize at provider input ([#31](https://github.com/inspirepan/klaude-code/pull/31) by [@inspirepan](https://github.com/inspirepan))
- automate submit-pr workflow ([#30](https://github.com/inspirepan/klaude-code/pull/30) by [@inspirepan](https://github.com/inspirepan))
- refresh nano-banana image generation defaults to nano-banana-2 ([#29](https://github.com/inspirepan/klaude-code/pull/29) by [@inspirepan](https://github.com/inspirepan))

### Changed

- rename provider to github-copilot ([#48](https://github.com/inspirepan/klaude-code/pull/48) by [@inspirepan](https://github.com/inspirepan))
- remove todo reminder hooks ([#42](https://github.com/inspirepan/klaude-code/pull/42) by [@inspirepan](https://github.com/inspirepan))

### Fixed

- clear stale sub-agent status after interrupt ([#51](https://github.com/inspirepan/klaude-code/pull/51) by [@inspirepan](https://github.com/inspirepan))
- hide web external-content wrapper in results ([#49](https://github.com/inspirepan/klaude-code/pull/49) by [@inspirepan](https://github.com/inspirepan))
- remove duplicated provider in model picker rows ([#46](https://github.com/inspirepan/klaude-code/pull/46) by [@inspirepan](https://github.com/inspirepan))
- split sub-agent identity on narrow metadata width ([#34](https://github.com/inspirepan/klaude-code/pull/34) by [@inspirepan](https://github.com/inspirepan))
- retry transient nano banana network errors ([#32](https://github.com/inspirepan/klaude-code/pull/32) by [@inspirepan](https://github.com/inspirepan))
- correct PR author attribution in changelog (`80922539`)

## [2.21.0] - 2026-02-27

### Added

- switch render-mermaid PNG export to puppeteer-core ([#27](https://github.com/inspirepan/klaude-code/pull/27) by [@inspirepan](https://github.com/inspirepan))
- add developer attachment position marker ([#26](https://github.com/inspirepan/klaude-code/pull/26) by [@inspirepan](https://github.com/inspirepan))
- add bundled pdf system skill ([#25](https://github.com/inspirepan/klaude-code/pull/25) by [@ustc-taoyang](https://github.com/ustc-taoyang))
- auto-memory and system improvements ([#24](https://github.com/inspirepan/klaude-code/pull/24) by [@inspirepan](https://github.com/inspirepan))
- convert Mermaid from tool to skill ([#22](https://github.com/inspirepan/klaude-code/pull/22) by [@inspirepan](https://github.com/inspirepan))
- rename gemini-image-gen assets to nano-banana-image-gen ([#18](https://github.com/inspirepan/klaude-code/pull/18) by [@inspirepan](https://github.com/inspirepan))
- add gemini and gpt image generation skills ([#17](https://github.com/inspirepan/klaude-code/pull/17) by [@inspirepan](https://github.com/inspirepan))
- support symlinked skill subdirectories + tui improvements ([#16](https://github.com/inspirepan/klaude-code/pull/16) by [@inspirepan](https://github.com/inspirepan))
- enrich changelog with PR links ([#10](https://github.com/inspirepan/klaude-code/pull/10) by [@inspirepan](https://github.com/inspirepan))
- add frontend-design skill ([#8](https://github.com/inspirepan/klaude-code/pull/8) by [@inspirepan](https://github.com/inspirepan))
- add submit-pr workflow skill ([#5](https://github.com/inspirepan/klaude-code/pull/5) by [@ustc-taoyang](https://github.com/ustc-taoyang))

### Changed

- remove model image output support ([#19](https://github.com/inspirepan/klaude-code/pull/19) by [@inspirepan](https://github.com/inspirepan))

### Fixed

- preserve ordered list image layout and image captions ([#28](https://github.com/inspirepan/klaude-code/pull/28) by [@inspirepan](https://github.com/inspirepan))
- render loaded skills as tree list ([#23](https://github.com/inspirepan/klaude-code/pull/23) by [@inspirepan](https://github.com/inspirepan))
- improve filter button states ([#21](https://github.com/inspirepan/klaude-code/pull/21) by [@inspirepan](https://github.com/inspirepan))
- create checkpoints only after new user input ([#20](https://github.com/inspirepan/klaude-code/pull/20) by [@inspirepan](https://github.com/inspirepan))
- style Read Skill path segments ([#15](https://github.com/inspirepan/klaude-code/pull/15) by [@inspirepan](https://github.com/inspirepan))
- openrouter gpt-5.3-codex reasoning summary ([#12](https://github.com/inspirepan/klaude-code/pull/12) by [@inspirepan](https://github.com/inspirepan))
- refine skill read path highlighting ([#11](https://github.com/inspirepan/klaude-code/pull/11) by [@inspirepan](https://github.com/inspirepan))
- run shell commands in session work dir ([#7](https://github.com/inspirepan/klaude-code/pull/7) by [@inspirepan](https://github.com/inspirepan))
- support cookie-backed redirect chains ([#4](https://github.com/inspirepan/klaude-code/pull/4) by [@inspirepan](https://github.com/inspirepan))

### Other

- Merge pull request #14 from inspirepan/claude/add-codex-xhigh-variant-Cm46S ([#14](https://github.com/inspirepan/klaude-code/pull/14) by [@inspirepan](https://github.com/inspirepan))
- Merge pull request #13 from inspirepan/claude/add-agent-skills-path-90jor ([#13](https://github.com/inspirepan/klaude-code/pull/13) by [@inspirepan](https://github.com/inspirepan))
- add risk note for Claude Pro/Max login ([#9](https://github.com/inspirepan/klaude-code/pull/9) by [@inspirepan](https://github.com/inspirepan))
- add pull request checks workflow ([#6](https://github.com/inspirepan/klaude-code/pull/6) by [@inspirepan](https://github.com/inspirepan))

## [2.20.0] - 2026-02-25

### Added

- upgrade openai and openrouter codex model to gpt-5.3 (`256a4034`)
- add web search skill (`96b6d98a`)

### Changed

- update export style (`cd87f5cd`)

### Other

- Merge pull request #3 from inspirepan/claude/reorganize-agent-tools-d1Lsm (`71813911`)
- Add web tool strategy instructions for WebSearch/WebFetch (`df786720`)
- Remove Web sub-agent; add WebFetch/WebSearch to general-purpose Task agent (`66bc1ae4`)

## [2.19.0] - 2026-02-24

### Added

- track and display token usage in sub-agent status lines (`667499dc`)
- add SpinnerStatusLine with per-session color for sub-agent lines (`e6763348`)
- add leading blank line and bottom height reset for sub-agent status (`8fb12561`)
- show sub-agent description before token details in metadata (`4a313696`)
- add per-session sub-agent status lines with tool activity tracking (`8fe85539`)
- refactor status bar to three-line todo/status/metadata layout (`aa2d307a`)
- display cache hit rate next to cached tokens in status bar (`d64a21e7`)
- add detailed token and context usage display in status bar (`8d37ff06`)
- add support for volces ark responses api (`445dc134`)
- support web socket connection for openai responses protocok (`c133bd47`)
- change activation syntax to /skill:name format (`8babaaa6`)
- support google-vertex (`f10f7e5b`)
- add haiku via copilot (`48c58202`)

### Changed

- format long lines and fix nullable description access (`8c79d6e7`)
- update cost command style (`5a621122`)
- improve status layout rendering and metadata formatting (`1e0378d0`)
- highlight SKILL.md file reads with special theme styling (`f51b9891`)

### Fixed

- improve status line layout under tight width (`3c49420c`)
- only enabled web socket for openai offical responses api (`08331e5d`)
- persist replayable interrupt events (`967792f0`)

### Other

- fix lint (`df371812`)

## [2.18.0] - 2026-02-23

### Added

- replace dollar-sign skill syntax with slash invocation (`d41f6372`)
- add .klaude and .agents memory search paths (`d88d8c2f`)

### Changed

- modernize session export UI and block spurious delete keys (`79091411`)
- revise system prompt and polish UI details (`3ccc8d5f`)

### Fixed

- prioritize user providers in merge order (`ae19973e`)
- correct login command hints to use 'klaude auth login' (`29144964`)
- allow benchmark DNS answers in SSRF check (`22a60c8b`)

## [2.17.0] - 2026-02-22

### Added

- add login/logout commands and auth selector (`54c874a4`)
- update model list display styles (`ecb3bbd0`)
- add API key providers and Brave search auth env (`952ae1a9`)
- detect install kind and auto-upgrade from PyPI (`4f2ed6a6`)
- show oauth usage in list output (`0c815a5f`)

### Changed

- rename volceng to ark and update models (`7cfe80d0`)
- rework metadata layout with grid (`8589c06b`)
- format and type annotations (`6eaa5e48`)
- increase TRUNCATE_DISPLAY_MAX_LINES from 4 to 10 (`5b6619c6`)

### Fixed

- add blank line before standalone selector prompt (`5668a43e`)
- support interactive provider selection for logout (`3cc7465d`)
- gate worked summary by thresholds (`b4915014`)

### Other

- update UI (`7a266e60`)

## [2.16.0] - 2026-02-22

### Added

- switch skill metadata to XML blocks (`4bad30cd`)
- consolidate system prompt assembly (`bdb9f566`)
- add copilot oauth provider support (`51fa6fae`)
- render model list with rich tree (`28c9c862`)
- display model provider in metadata component (`d370da92`)
- update model provider routing (`6f9fe61d`)

### Changed

- set markdown code color to cyan (`51d23af0`)
- refresh log viewer and export session styles (`63d578b7`)
- change debug mode colors from red to purple/yellow (`4c307f40`)

### Fixed

- log viewer jt_copy align (`c6cb2c22`)

### Other

- format (`8676cc03`)

## [2.15.0] - 2026-02-21

### Added

- enable web tools by default, remove --web flag (`aeee151b`)
- display cache token hit rate in metadata (`8385572e`)
- add session-logs skill for searching conversation history (`cb929ae8`)
- update default Gemini pro model to 3.1-pro-preview (`5a615505`)
- add large HTML protection and extraction fallback (`5baaa392`)

### Changed

- extract cache hit threshold constant and improve sub-agent warning rendering (`cc0d0c13`)
- improve metadata readability with labels and comma separators (`a13cb333`)
- remove special symbols from cache hit warning message (`268e2924`)
- rename cancel hooks to on_interrupt (`c53aaf6d`)
- flatten rewind, sub_agent, mermaid into tool top level (`7af50ad1`)
- darken background colors in dark theme palette (`0cf9b8b1`)
- reorganize metadata display and extract shared utility (`bea2dac9`)
- simplify cost display provider grouping and row styling (`21d34b5e`)
- use rounded tree guides in welcome panel (`b2bb4a7c`)
- use Rich Tree for welcome panel layout (`b3036748`)

### Fixed

- include zero-cache turns in cache hit rate calculation (`3e2de3e1`)
- ensure correct vertical spacing for interrupted tasks (`c09d83aa`)
- preserve status hint during truncation (`f7826b24`)
- remove 'c' key binding to prevent input swallowing (`e6c5bc0c`)

### Other

- format (`756e2b54`)

## [2.14.0] - 2026-02-18

### Added

- add Claude Sonnet 4.6 support with adaptive thinking (`6413ee2e`)
- group image generation models separately in model selector (`ad56620a`)
- add qwen 3.5 plus model (`d2f53294`)
- add volc engine coding plan (`54aeaca7`)
- add SSRF protection, web cache, and external content handling for fetch/search tools (`386598d5`)
- add volcengine seed-2.0 & seed-2.0-code (`798adc61`)
- add Brave LLM Context API backend and XML output format (`7738a703`)
- compact tree-style JSON viewer for log viewer (`8ac52085`)
- show partial tool call transcript on interruption (`bd4e96ba`)
- prefer local rendering via npx mermaid-cli over mermaid.ink (`8f326720`)
- merge assistant messages across Mermaid tool call boundaries (`7d751762`)
- add session-level cost cache and performance improvements (`986da9ef`)

### Changed

- update color palette to Anthropic-inspired design (`895a924a`)
- remove debug filter functionality (`a57aa668`)

### Fixed

- fix lint errors and test failures (`6241d8e5`)
- avoid system prompt in responses input (`3a235550`)
- suppress primp Rust-layer stderr that corrupts TUI (`f2f29038`)

## [2.13.0] - 2026-02-14

### Added

- add debug log viewer with browser-based UI (`0f0f1548`)
- support reasoning_details array round-trip for MiniMax M2.5 (`e1eff4ec`)
- show message content preview in session export TOC (`ccc1a9df`)
- add system prompt for vanilla model profile (`3b73ddda`)
- update model configurations (`57dcbece`)

### Changed

- shorten CLI tools section header in system prompt (`734296e6`)
- add tests for tool message list-format content and cache control (`cb296627`)
- remove fd/rg tool hints from explore sub-agent prompt (`de4cd129`)

### Fixed

- update openrouter minimax provider: minimax/highspeed; add opencode zen (`ab2b098f`)
- use list content format in tool messages for prefix caching (`35f26c79`)

### Other

- fix lint and test (`87243f8b`)
- Merge pull request #2 from inspirepan/claude/review-recent-changes-vUNcZ (`640257fa`)
- update minimax model from M2.1 to M2.5 (`acf9c962`)

## [2.12.0] - 2026-02-11

### Added

- add gpt-5.3-codex prompt (`342e25a6`)

## [2.11.2] - 2026-02-10

### Added

- add openrouter/aurora-alpha model to builtin config (`5651a6a4`)
- add openrouter/pony-alpha model to builtin config (`5cb3700d`)

### Changed

- improve CLI utilities description in system prompt (`6d78ca24`)
- writing-plans focus on intent over full code (`4c6400b8`)
- rename 'backtrack' to 'rewind' (`7ea51c50`)
- remove superpowers dependencies from executing-plans and writing-plans (`ded03740`)
- restyle export session template (`39202630`)

### Fixed

- clarify fd/rg are CLI commands invoked via Bash tool (`e12226cb`)
- use temp files instead of pipes to prevent hanging on background processes (`9cad08b5`)
- disable prefill on retry for opus-4.6 models (`ca9bed3a`)
- enable thinking for minimax and fix openrouter reasoning format (`97f1047a`)

## [2.11.1] - 2026-02-08

### Added

- add provider routing and fix apply_config_defaults (`d9ac0602`)

### Changed

- centralise model identification into protocol/model_id (`8264dcc5`)

### Fixed

- attach thinking signature to reasoning.text for Claude models (`c8b737c7`)

## [2.11.0] - 2026-02-06

### Added

- add adaptive thinking support for Claude Opus 4.6 and upgrade codex to GPT-5.3 (`e38af33c`)
- add qwen model configuration (`3575ac53`)
- add .agents/skills/ to project and user skill directories (`6b7a375f`)

### Changed

- use grey color for status spinner and text (`88575a89`)

### Other

- remove plan.md for backtrack (`5530970c`)
- remove bundled handoff skill (`f0b52eb1`)

## [2.10.4] - 2026-02-03

### Added

- show status prefix in terminal title (⚬ running, ✔ done) (`88dacbbc`)
- load only one memory file per directory with priority (`d106e893`)
- backtrack tool (`beadf9ab`)
- make input area grow dynamically with content (`c3755634`)

### Changed

- simplify bash command display and increase truncation limit (`1e0ab1cb`)
- simplify status bar styling (`de07a1dd`)
- remove antigravity protocol support (`520c97b3`)
- consolidate provider availability checks to is_api_key_missing() (`7acbebb2`)
- split create-plan into writing-plans and executing-plans (`d9aebaca`)

### Fixed

- handle image parts in tool result messages for openai-compatible providers (`b1858ec3`)
- improve developer message display spacing (`eaa0cebd`)
- only retry on empty result for sub-agents (`fc8463de`)
- print empty line when no tool output to display (`0dd5c2f6`)
- resize terminal image (`cd66fb35`)

## [2.10.3] - 2026-01-28

### Added

- auto-resize clipboard images exceeding 5MB limit (`c19c8a3e`)
- add kimi k2.5 (`4187eebe`)

### Changed

- update input tui (`a7270f41`)
- update tui (`3e653349`)

### Fixed

- prevent losing directory completions during keyword scan truncation (`8cbe8e15`)

## [2.10.2] - 2026-01-23

### Added

- enable native web search plugin for xAI models (`723fdb00`)
- remove dynamic prompt sync for Codex (`622e6a81`)

### Fixed

- keep caret stable when cycling history (`6bb298a6`)
- avoid rendering cancelled task as assistant output (`2e9f6ade`)
- show initial thinking indicator (`e5446d95`)

## [2.10.1] - 2026-01-15

### Added

- add gpt-5.2-codex model entries (`d895c644`)
- add PNG download button to mermaid viewer (`b48b52eb`)
- add --web option to enable web tools for main agent (`d07f3194`)

### Changed

- remove bash mode usage hint from toolbar (`629c4499`)
- use Padding with code background for bash tool call (`a2373fc0`)
- use fold overflow for user input text (`be70acc5`)
- update markdown theme (`bbf7f9ee`)

### Fixed

- prioritize char truncation over line truncation (`997df020`)
- adjust token display for cache/thinking (`3126ab04`)
- prevent live area update before stable content renders (`a6872f65`)
- correct session tracking and stream closure in state machine (`3de23999`)
- avoid accessing protected _live_sink attribute (`b68ae0a3`)

## [2.10.0] - 2026-01-13

### Added

- support ! bash mode (`4411c2b3`)
- show memory context sources (`8d1de07d`)
- improve model name display in terminal title (`56664a6b`)
- show language name in code blocks and simplify thinking blocks (`bfc75da3`)
- add title support to CodePanel and use rounded corners (`9b9c2c58`)

### Changed

- extract bash mode execution to dedicated module (`44d6b889`)
- skip streaming UI during replay mode (`8b4e0f60`)
- add theme to Console in test_repl_at_file_chain (`2cf27e70`)
- add separator line before sub_agent description (`b0dc194f`)
- change markdown block_quote color to cyan (`19490415`)
- change metadata color from grey_green to blue (`e6f7cac4`)
- add block-style background to user input (`62fe9ca5`)
- unify metadata styling by replacing METADATA_DIM with METADATA (`992063f1`)
- optimize inline pattern rendering (`7c43f048`)
- update shortcut hints in bottom toolbar (`01e0c5b1`)
- add grey1 style to code panel language title (`6fbca5b3`)
- update code panel style (`c9eb5e15`)
- remove rule line after task completion (`afdb3970`)
- simplify user input rendering (`98706f16`)
- auto-generate mark in markdown streamer (`ac248227`)
- use simpler tree symbols in metadata (`7685dff1`)
- update theme colors for user input and metadata (`7ce75318`)
- remove markdown indent and padding (`c8e5e340`)
- switch terminal notification to OSC 777 (`f5ee6a71`)
- minor UI adjustments (`8648b186`)
- use rounded corners for tree-style UI elements (`c83533c7`)

### Fixed

- discard partial assistant message with only thinking parts (`6dbb48b2`)
- render assistant message when no streaming deltas received (`ef37fdef`)
- emit welcome event before replaying history (`e67f17ec`)

### Other

- Revert "fix(tui): stabilize markdown lists by item" (`ffa3a105`)

## [2.9.1] - 2026-01-12

### Added

- support image_config and modalities in model config with field-level merge (`0c9d3c77`)
- track and preserve reasoning field name for round-trip (`d915e2d2`)
- add cerebras provider with glm model (`f0f96b64`)
- display full thinking content for sub-agent (`5369b560`)
- add file preview UI when using offset (`ddb41c91`)

### Changed

- remove network-dependent test cases (`bc3140e7`)
- rename responses, bedrock and codex to vendor-prefixed modules (`e7c23a2c`)
- update markdown header color (`762c3f91`)
- remove italic from compaction summary (`9c0c448a`)
- remove unused gap_part from bottom renderable (`8503acc5`)
- unify token refresh to use file locking (`834f8ed4`)

### Fixed

- show Task tool activity in spinner (`5278db1e`)
- stabilize markdown lists by item (`e3f2bd61`)
- only include verbosity in payload when set (`ec9c576f`)
- fallback to input cost when cache_read is not set (`6d3ed1ff`)
- clear live area before printing stable block (`176bab36`)
- avoid upscaling small images in terminal display (`ce21d561`)
- improve thinking replay formatting (`faea52e7`)
- defer tool call events until result is ready (`780e3a7f`)
- expand tabs in grid content to prevent incorrect line wrapping (`3d112cd5`)
- add space after ellipsis in status text truncation (`98588af1`)
- replace Rule with Text for horizontal divider (`eb1b44a7`)

## [2.9.0] - 2026-01-10

### Added

- disable file external change reminder (`fbd3855e`)
- update builtin gpt reasoning summary to concise (`dd6d24bb`)
- show image when reading/pasting/attaching images (`284deff0`)
- remove claude-max models (`8b50704e`)
- add compact model configuration to sub-agent-model command (`283dad49`)
- add prompt sync for codex oauth and concurrent file lock (`d8eb65c3`)
- support short prefix matching for --resume (`1dba28f0`)
- add three-level provider hierarchy in cost display (`28ce8774`)

### Changed

- reorganize sub-agent tools (`b6b0c835`)
- use dynamic values in Read tool description and improve error display (`70d9a3cb`)
- move shortcut hints from placeholder to bottom toolbar (`a56912a8`)
- update tool names in UI and mermaid html path (`3f3958a4`)
- switch cache & output column in cost cmd (`0c8c087a`)

### Fixed

- allow Enter to accept history search result in Ctrl-R mode (`42c7ea45`)
- show non-cached input in cost table (`2c0f6a4e`)
- correct Gemini cache token accounting (`e0749828`)

### Other

- lint and update makefile (`1ddc5f6d`)
- remove dead code (`4283f1b1`)

## [2.8.1] - 2026-01-09

### Added

- enhance export UI with collapsible turns (`dfc01429`)
- add markdown image support (`a66b5815`)
- add /continue command (`1a4be5c6`)
- add at file reminder for image model (`c7232ef1`)
- reuse previous_summary when no new messages to summarize (`85961024`)

### Fixed

- update edit tool output when file does not exit (`310505df`)
- update read max image bytes (`dad493c9`)

### Other

- lint (`2108e20b`)

## [2.8.0] - 2026-01-09

### Added

- add fork-after-compaction checkpoint selection (`00dbddda`)
- implement context compaction (`1d5ec5c0`)
- add plan.md for compaction (`0987de5a`)
- support Option+Up/Down to navigate input history (`010d3487`)
- add markdown checkbox support (`9c90dc84`)
- add antigravity oauth support (`970dbaa4`)
- support codex gpt-5.2 model (`79906be7`)

### Changed

- add test for compaction (`afc3d368`)
- update compact result style (`c8a5f7fb`)
- show debug log path in bottom toolbar (`e8779818`)
- update markdown preview ui for writing md files (`29c7d6d9`)

### Fixed

- correct checkbox test expectation and suppress pyright warning (`35b5c605`)
- convert non-PNG images to PNG for Kitty graphics protocol (`11699a0e`)
- skip memory loading for unchanged tracked files (`6d7bac57`)
- handle concurrent OAuth token refresh race condition (`b1a2ea21`)
- only convert file:// URIs on paste, not plain paths (`625d2b4b`)
- fix cost command group provider (`7f76cd12`)
- auto-size kitty image rendering (`52987028`)
- fix model picker height (`c73b8342`)

### Other

- remove compaction plan.md (`75a0165b`)
- add blank lines for readablility (`86e51369`)
- fix changelog.md blank lines (`8fad0a26`)

## [2.7.0] - 2026-01-08

### Added

- support inline $skill patterns anywhere in input (`c26021fc`)
- increase model picker overlay height (`1d09aec0`)
- render thinking HTML blocks in assistant output (`5c7da7c8`)
- add Tab key binding to confirm selection (`ab6cb568`)
- support drag-drop file (code & images) (`d90e35bb`)
- support optional values for --model/--resume (`22dabd8e`)

### Changed

- remove terminal-setup command and handle shift+enter in key bindings (`22206e78`)
- consolidate image handling into single module (`426707b9`)
- remove pillow and term-image dependencies (`1fcc96f1`)

### Fixed

- resolve pyright strict mode type errors (`3f567fa7`)
- remove extra space in status activity text (`abdb3cd7`)

### Other

- replace ty with pyright in Makefile (`40c72e73`)

## [2.6.0] - 2026-01-07

### Added

- update at file completer padding (`8af048e2`)
- add API key storage in klaude-auth.json with provider selection (`291cbe42`)
- add image_config support to Google client (`09223a97`)
- add provider aggregation to cost command (`064047da`)

### Changed

- simplify commands and improve help text (`abc45f0e`)
- merge events submodules into single events.py file (`78bee03e`)
- stream replay via state machine (`82694424`)

### Fixed

- group usage stats by provider with tree structure (`7853e1af`)
- fix partial item order (`95d919bc`)

## [2.5.3] - 2026-01-07

### Added

- preserve partial content on stream error for retry prefill (`bb9c05df`)
- fix google gemini protocol support (`77aafaa5`)
- update model selector style with provider group (`5f4b2253`)
- add gpt-5.2 openai builtin config (`8633c893`)

### Changed

- update metadata style (`91110460`)
- centralize stream part helpers (`c6c92ae1`)
- refactor Anthropic & Chat Completion API client to accumulating-parts style && fix summary part spacing (`2d160706`)
- refactor responses API client to accumulating-parts style && fix summary part spacing (`d39d73fc`)
- unify picker styles and improve model display (`261f2c96`)

### Fixed

- correct quote width measurement (`54ecc6df`)
- update spinner status line style (`e8706c89`)
- fixed responses API degrade other model's thinking text logic & update builtin openai reasoning summary level (`721b8ab4`)
- show full error traceback (`98e266d6`)
- fix responses API output_text (`6763846e`)
- update cost command wrap logic (`08a427ad`)

### Other

- update --help ENV vars (`c19d1347`)
- fix lint (`b5d2f30c`)

## [2.5.2] - 2026-01-06

### Added

- add model disabled support and stream error handling (`50d5feb3`)
- add collapse step UI in export html (`2c697b15`)
- show skill in welcome event (`bc30d041`)
- add jq to available CLI tools in agent profile (`f2e490c3`)

### Fixed

- update config for opus (`54dd0844`)

### Other

- polish export and TUI rendering (`0c142cea`)

## [2.5.1] - 2026-01-06

### Changed

- centralize model_id in session state for model-specific feature flags (`1bc6daec`)

### Fixed

- fix thinking_tail not being reset on new turn causing stale reasoning headers (`1bc6daec`)

## [2.5.0] - 2026-01-06

### Added

- add flux builtin model (`6e814e10`)
- pop up input window height when triggering completion (`1b7fc2f6`)
- display sub-agent description in metadata (`308a1551`)
- update metadata style (`2a3b7669`)
- reduce bash tool prompt (`b43065fb`)
- reduce to-do tool instructions (`bba1f757`)
- extrace common prompt (`4c34a4a3`)

### Changed

- move file saving logic from offload to tool itself (`be6074d5`)
- introduce LLMStreamABC for partial message access on cancel (`17a3c0a8`)
- rename truncation module to offload (`e3a46044`)
- update markdown / export fonts (`849891d6`)
- remove sub-agent model in welcome (`a53d4a98`)
- update --banana implement (`76245715`)

### Fixed

- add blank line before metadata when interrupting (`6b5332e6`)
- collect sub-agent partial metadata on cancellation (`11720d7d`)

## [2.4.2] - 2026-01-05

### Added

- apply sub-agent color to task result description (`9de47cd4`)

### Fixed

- skip activity state for fast tools on non-streaming models (`a6a5a8b6`)

## [2.4.1] - 2026-01-05

### Changed

- update model picker style (`ae3c3976`)
- derive sub-agent types from profile tools instead of separate methods (`c19d4821`)

## [2.4.0] - 2026-01-04

### Added

- sort model selection and rename model_matcher and model_picker (`0d6d3a5c`)
- emit replacement blocks in unified-diff style (`11dc856f`)
- add seedream image gen model (`7d9ec9d2`)

### Changed

- add commandOutputEvent (`1d0160aa`)
- reduce nested model levels in config by flattening model_params. (`eaae7dda`)

### Fixed

- fixing fork command ui and behavior (`0f856c8b`)
- unify command event emit logic, do not persist command output (`bdf6b456`)

## [2.3.0] - 2026-01-04

### Added

- add /sub-agent-model command for runtime model configuration (`4a992d21`)
- support model@provider selectors (`719b2ba4`)
- display sub-agent models in welcome message (`fc678899`)
- add keyword-based model filtering and interactive selection for banana mode (`3685c5a3`)
- add availability requirement system for conditional sub-agent loading (`710a131d`)
- update nano banana config (`0db595e9`)

### Changed

- remove help and release-notes commands, simplify model switching (`9cf0c13e`)
- remove target_model_filter and enabled_for_model (`4ec31fcc`)

### Fixed

- truncate left for status line (`aaf711c1`)

### Other

- use ty (`81903aa8`)
- update commit skill (`14b4aa72`)

## [2.2.0] - 2026-01-04

### Added

- add --banana (`fe1d0641`)
- remove exec mode (`52c43636`)

### Changed

- unify command persistence flag (`5bd04d60`)
- update command style (`9f2b84bc`)
- extract and reuse format_model_params function (`8647a39d`)
- simplify command safety checks to only rm and trash (`55a9113b`)

### Other

- update README.md (`9c516995`)
- add commit skill (`7b760989`)

## [2.1.1] - 2026-01-04

### Added

- add /copy command to copy last assistant message (`7ea14649`)

### Changed

- remove Skill tool (`a2542ac9`)

### Fixed

- duplicate interrupted event (`78afa968`)

## [2.1.0] - 2026-01-03

### Added

- track sub-agent tool calls in spinner status (`971ac278`)

### Changed

- consolidate agent profile related code into agent_profile module (`f0cef29a`)
- extract AgentRuntime and ModelSwitcher from ExecutorContext (`1f2d49d5`)
- improve spinner status text clarity (`ad0fff84`)
- extract app layer for runtime coordination (`286ed756`)
- use command registry for slash highlighting (`38dfed08`)
- change trace to log.py (`333234fc`)
- move command to tui (`6fd0e167`)
- separate tui from ui (`7b66bbe2`)
- restructure events and rewrite REPL rendering pipeline (`7b74e244`)
- make tool execution context explicit (`052e3d6e`)
- update sub-agent result style (`48fca1cd`)

### Fixed

- change thinking mdstream to no live repaint && add check for spinner update (`82251feb`)
- show double Ctrl+C hint without breaking prompt input (`c5eaecfa`)

### Other

- replace dev-docs skill with create-plan skill (`34875646`)
- add Makefile (`ee1f6ac4`)

## [2.0.2] - 2026-01-03

### Added

- update sub-agent params and add background for bash command (`e7746641`)
- remove Move tool (`62ac4c5e`)

### Changed

- update dark background (`b85d922b`)
- update welcome style (`dfe9b89e`)
- update developer ui extra model (`b5b68cb9`)
- remove osc94 effect (`586d0c36`)
- add window around selector overlay and extract constant DIFF_DEFAULT_CONTEXT_LINES (`ccd0c5fe`)

### Fixed

- use synchronized output (2026) for markdown stream (`dc719829`)

## [2.0.1] - 2026-01-02

### Added

- move cursor visually within wrapped line (`aaeb111f`)
- truncate heredoc in bash and remove bash git diff render (`28d13100`)

### Changed

- remove unused UserInputOperation (`14c41ffc`)
- remove unused activeForm parameter from TodoWrite tool (`e01deb86`)
- soften light theme backgrounds (`fa244432`)

### Fixed

- clamp tool output display and update codex pricing (`139a85fa`)

## [2.0.0] - 2026-01-02

### Added

- add tree quote for tool result and tool call (`ce6e6881`)
- update image-gen prompt (`de7e1cf1`)
- show sub-agent thoughts header (`3cf6c3b5`)
- add image token tracking and cost calculation (`43e1b904`)
- add total cost in metadata (`59555da7`)
- support assistant images in multi-turn conversations (`ae86f23f`)
- add resume capability for continuing suspended sub-agent work (`13f334a4`)
- show Mermaid diagrams as images in terminal (`ee37bcc8`)
- add ImageGen sub-agent with OpenRouter Nano Banana Pro support (`20a31841`)
- add PDF file handling support (`9a5f6911`)
- update web search agent prompot (`2d14a65e`)
- improve clear command and session selector display (`f7358b76`)

### Changed

- reduce Hypothesis filtering in replace properties (`848396e5`)
- update truncate hint color (`f5a48117`)
- move ProjectPaths to const module for layer compliance (`2b2a794e`)
- extract format_saved_images helper (`3c38da7b`)
- replace ... with unicode ellipsis (…) for consistent typography (`4af9652d`)
- consolidate constants and extract common input utilities (`fb58de7d`)
- move agentId footer styling to render layer (`3f735931`)
- simplify stream state rendering logic & update /commit prompt (`9ddeb28b`)
- improve error message truncation strategies and extract const (`a5d4f703`)
- use direct imports from klaude_code.const (`d854950c`)
- rename AssistantTextDelta (`08b64bfc`)
- remove redundant startItem & usage emit (`98017ea5`)
- split message.py from model.py (`bb17ac3d`)
- use message + part instead of responses item protocol (`1f20cde3`)

### Fixed

- render Mermaid images via live-safe terminal output (`3566cecd`)
- render banana's thought only (`451866ba`)
- preserve session id when tool call is cancelled (`e92cbe33`)
- remove empty lines around markdown table (`b6bab7df`)
- prioritize basename match quality over depth in @ file completion (`c86699f7`)
- live markdown window max height reset (`5d63dcae`)
- reponses API thinking and tool call id (`ddb2c21f`)

### Other

- plan for message + part protocol (`0e14c396`)

## [1.9.0] - 2026-01-01

### Added

- support anthropic claude oauth login (`aa3cedf8`)
- add weekday to date display in cost summary table (`64cf51f9`)

### Changed

- update list-model style (`2453ad4e`)
- replace jj-describe with unified commit command (`103747dd`)
- remove Oracle sub-agent (`829504c7`)

## [1.8.0] - 2026-01-01

### Added

- add cost command for aggregated usage statistics (`d55e393f`)
- add alias support for terminal selector search (`ac52c7be`)

## [1.7.1] - 2025-12-31

### Added

- add gpt-5.2-medium gpt-5.2-low (`692f0670`)
- cache user messages in meta and restore welcome event (`2024a251`)
- add collapsible headings to sub-agent export results (`502d3a98`)
- allow configuring read limits via environment variables (`e93edeb3`)

### Changed

- simplify mermaid configuration (`7d5e3c15`)
- replace Geist Sans with Inter font (`aa30af80`)
- apply sans-serif font to tool-name elements (`d6802d9b`)
- improve custom model configuration documentation (`2d26be42`)
- move 'Klaude Code' to end of HTML title (`ea5548e1`)

### Fixed

- add cross-platform support for _open_file (`7465ea24`)
- add session_id to ErrorEvent for sub-agent color styling (`2a9befb7`)
- fork session auto copy new command (`865a03eb`)
- allow git push command (`21dc6e0a`)

## [1.7.0] - 2025-12-30

### Added

- support google gen ai protocol (`d0e40901`)
- support aws bedrock protocol (`ebbe5564`)

### Changed

- add new features and CLI commands documentation (`47335593`)

### Other

- fix pytest and ruff check (`e6c575d4`)

## [1.6.0] - 2025-12-30

### Added

- show multiple user messages in session selection (`7d3bfbc5`)
- add interactive fork point selection for /fork command (`3a16877f`)

### Changed

- update context style (`e036fdea`)
- update status, move timecounter to right (`4e4aa5ec`)
- add pbt tests (`7ac68fa7`)
- disable persistence for refresh terminal command (`8cf5b0e3`)
- add hypotheis test for md stream (`3bc7f27f`)

### Fixed

- change TPS calculation to use full request duration (`39defbdf`)

## [1.5.0] - 2025-12-29

### Added

- add ctrl-t thinking picker overlay in REPL prompt (`384d225f`)
- add ctrl-l model picker overlay in REPL prompt (`ef7541f9`)
- display sub-agent metadata individually and add tmux test signal (`b827c19f`)

### Changed

- extract shared thinking picker logic to config module (`cdf08fdb`)
- elevate command layer above ui layer (`9fe0f3b9`)
- apply bold style to question text (`3e27ab0e`)
- change grey_yellow color to green tones (`d3acff25`)

### Fixed

- add number before model list; update /help command (`f09b1053`)

## [1.4.3] - 2025-12-28

### Changed

- simplify completion menu styling with arrow indicator (`bb0613ed`)

## [1.4.2] - 2025-12-28

### Added

- align path completion display (`1e17ab9a`)

### Changed

- improve completion menu styling and sorting (`5b8257b4`)

### Fixed

- keep completion menu left-aligned instead of following cursor (`0badf2ee`)

### Other

- Merge pull request #1 from inspirepan/codex/update-completer-file-path-display (`1a9138b0`)

## [1.4.1] - 2025-12-28

### Changed

- improve model selector display layout (`07202e00`)

### Fixed

- pyright (`790ccf74`)

## [1.4.0] - 2025-12-28

### Added

- display task elapsed time in status line (`e91e9bee`)

### Changed

- group at_files by operation and mentioned_in (`d210c438`)
- replace questionary with custom prompt_toolkit selector (`557567d1`)
- improve session selector with relative time and search filter (`3c887b19`)

### Fixed

- submit immediately when exact completion candidate is typed (`6da43a31`)
- change move tool marker to ± (`c44bcfa7`)

## [1.3.0] - 2025-12-27

### Added

- show replace all param for Edit tool UX (`8e6a551a`)
- add MoveTool for moving code between files (`61a0a8ba`)
- align completion menu UX (`6b890e18`)

### Changed

- add dedicated theme key for mermaid result display (`18128d61`)
- clarify default model save confirmation text (`9c82e382`)

## [1.2.30] - 2025-12-27

### Added

- highlight subcommands in bash syntax highlighting (`b40e7b2a`)
- add confirmation to save model as default (`560e9cd0`)
- add /resume command for session resumption (`6b53d016`)
- use CodePanel for long bash commands (`2d9f78fd`)
- add syntax highlighting for bash tool calls (`33e6a043`)
- add gpt-5-mini (`5942fb44`)

### Changed

- adjust bash syntax highlighting colors for better contrast (`f4de1620`)
- update thinking mark (`ea52a171`)

### Fixed

- retry when agent returns empty result (`d8d609ad`)
- preserve leading whitespace and expand tabs for proper tool result alignment (`5e2049de`)

## [1.2.29] - 2025-12-25

### Added

- create local HTML viewer for Mermaid.live links (`1b3480dd`)
- add example config file and avoid auto-creating user config (`56b6ddd9`)

### Changed

- refresh message and tool markers (`66f6e23e`)
- improve viewer and store code directly (`acd3f7a2`)

### Fixed

- duplicate turn start item when replay history (`9422613b`)

## [1.2.28] - 2025-12-25

### Added

- add klaude-code as alternative command entry point (`21d1d5bd`)
- add color palette guide for Mermaid diagrams (`13b9b25d`)
- support rendering markdown documents in HTML export (`8489c56a`)
- add /fork-session (`acbe85a7`)

### Changed

- separate bold and bold-italic status text styles (`c8a98523`)
- split render_error into separate functions for events and tools (`1ca5369b`)
- show bottom toolbar only for updates (`c6032b87`)

### Fixed

- prioritize shallow @-path completions (`02474453`)
- skip unchanged @ file reminders (`ff619fd5`)
- avoid truncation marker for small overflows (`1ccac87d`)
- correctly track which memory file contains @ references (`8387620b`)
- hide duplicate path in Write tool call for markdown files (`3f25960a`)
- detach stdin from subprocess to prevent terminal state interference (`ad6a49fa`)
- show status spinner during surge login check (`fa330bef`)
- normalize Gemini-3 tool names in accumulator (`24234298`)

### Other

- untrack .vscode/settings.json (`75be5ddb`)

## [1.2.27] - 2025-12-23

### Added

- persist model selection as default (`edadc21c`)
- show thinking config in model selector and reduce default budget (`c2914782`)
- add builtin provider configs with smart merging (`05065080`)
- make main_model configuration optional (`59542281`)
- support ${ENV_VAR} syntax for API key configuration (`b03b074f`)

### Changed

- update bash glyph and spinner status state (`7350368f`)
- nest model_list under each provider (`fcffe898`)
- narrow broad exception catches (`9cd234dc`)

### Other

- remove docs (`d581cf80`)

## [1.2.26] - 2025-12-22

### Added

- enhance composing status with creative verbs and buffer length (`54bced12`)
- add custom table element with MARKDOWN box style (`2a5e8d27`)
- render markdown preview when adding .md files (`9e082581`)

### Changed

- update h2 heading style (`9b4fa47b`)
- simplify h2 heading rendering by removing trailing rule (`ea462b18`)
- remove red from sub-agent color palette (`4f69f1d9`)
- conditionally insert description heading based on output type (`5421b821`)

### Fixed

- gate live markdown streaming behind feature flag (`72ee1a69`)

## [1.2.25] - 2025-12-22

### Added

- auto-trigger thinking selection after model switch (`0179e7b9`)

### Changed

- unify bottom live display for spinner and markdown stream (`637271f5`)
- update status glyph (`e1f344d3`)
- rewrite MarkdownStream with block-level streaming using markdown-it-py (`35bd708f`)
- sync shimmer and breathing animation frequency (`fac8e9b8`)
- use blinking beam cursor in REPL input (`b5a89ab2`)

### Fixed

- keep live height monotonic across block transitions (`ac513ba6`)
- normalize stable/live boundary whitespace in markdown streaming (`fbf753e0`)
- improve code panel border width calculation and spinner stability (`b7ccb2f4`)

## [1.2.24] - 2025-12-21

### Added

- add color-matched backgrounds for sub-agent result panels (`c6625c53`)
- add description header for sub-agent result (`e7da395e`)
- show reasoning headers in status line (`ae362a6d`)
- render markdown files in panel when using Write tool (`2fba67d8`)
- add describe command (`448f18e4`)

### Changed

- update header rule character (`d0543d89`)
- unify thinking and assistant message rendering with left marks (`be0f253c`)
- change sub-agent result truncation from top to middle (`de7350c4`)
- consolidate STATUS_DEFAULT_TEXT and convert const package to module (`56aa1a6c`)
- unify stream processing for OpenAI-compatible and OpenRouter clients (`1b28790b`)
- add background colors to result panels (`0e1cb7fa`)
- bold user input (`f76cfb75`)
- fix status truncation to support cjk via rich cell len (`966c43a9`)
- update box style (`76bbbbb2`)
- update completion selected color (`86f3b5a3`)

### Fixed

- add traceback for error (`e9aec3d2`)
- detect binary files before reading as text (`3e8eed24`)

## [1.2.23] - 2025-12-20

### Added
- add system skills auto-installation from bundled assets (`ca20403`)
- extract skill module and add $skill UX (`880c468`)
- sort skills by priority (project > user > system) (`2c4dfb3`)
- add adaptive placeholder styles based on terminal background (`ac98eb7`)
- support metadata.short-description for REPL completions (`2dd3127`)

### Changed
- support ¥ as skill trigger prefix for Chinese input (`3bb3655`)
- improve skill loading and terminology (`2198796`)
- convert prompt commands to built-in system skills (`9cc04d9`)
- improve diff color contrast for better readability (`f39b30c`)
- update diff header (`4c406f0`)
- unify UI marker constants and improve prompt styling (`8a5bf91`)
- update spinner glyph (`9cabc31`)
- exclude default and none in session (`6be03fa`)
- update readme (`29b6ccc`)
- update display limits and add separator in REPL (`cdaf23f`)
- update tool marks (`3772402`)

### Fixed

- reserve markdown margins for wrapping (`38475a0`)
- emit partial metadata on task cancellation (`9cb8731`)
- retry sub-agent when task result is empty (`e2c7fd3`)

### Other

-  (`c7206e3`)

## [1.2.22] - 2025-12-19

### Added

- track file access for cat/sed/mv commands (`e5d74b0`)
- use content hash instead of mtime for change detection (`7775e60`)
- show head and tail lines when truncating long output (`61a16a4`)
- add context lines and hunk separators to structured diff (`2596d19`)
- add character-level diff highlighting (`b5e8a6a`)
- add spacing after horizontal rules in markdown (`8ad6091`)
- update gpt-5.2-codex prompt (`52ee2e1`)

### Changed

- truncate large files instead of returning error (`1fb966c`)
- improve diff color contrast for better readability (`41c5ee7`)
- remove /diff command (`44c894a`)
- remove MemoryTool (`02589a0`)
- remove MultiEditTool (`bd17a58`)
- simplify GPT codex prompt (`896c457`)

### Fixed

- add type annotation to satisfy pyright strict mode (`56e011f`)
- exclude hint text from shimmer effect (`120bed0`)
- update debug log editor (`ae711c8`)

## [1.2.21] - 2025-12-18

### Added

- add /thinking gemini-3-flash-preview's minimal thinking level (`4f62bd3`)
- add --resume-by-id (`beb0323`)
- add syntax constraint for quoting node labels in Mermaid diagrams (`cae251a`)

### Other

- update agents.md & fix pyright (`616e6c3`)

## [1.2.20] - 2025-12-17

### Added

- tx-02 (`90872ed`)
- add new operation types for commands (`e00af52`)
- add tool metadata for concurrency policy (`cbac822`)
- async JSONL store v2 with background writer (`d3c6786`)
- add codec for conversation item serialization (`d5c4f6d`)
- add jj (jujutsu) to available CLI tools (`20459d2`)
- add /jj-workspace for parallel workflow (`de15c23`)
- add create tool for web-agent to create file (`0d51437`)

### Changed

- remove raw param (`a18ac97`)
- unify file tracking with FileStatus model (`aaa4eac`)
- update tests for async session and tool metadata (`aad3286`)
- handle new operation types (`d5891df`)
- return operations instead of actions (`b025d4d`)
- remove debouncer from streaming (`ac62bd5`)
- add jj workflow decision tree (`5533404`)
- update publish skill with correct jj workflow (`3dce39c`)

### Fixed

- render update_plan (`020d139`)
- make BashTool non-interactive and handle cancellation properly (`f6c4f9a`)
- remove 'v2' in session path (`375d17a`)
- improve Rich wrapping for mixed CJK/ASCII (`fb6dcf9`)
- adjust inline code font size (`ca2935a`)
- patch rich CJK wrapping (`44b83b8`)
- include URL in all error messages (`e801376`)
- handle non-UTF-8 encoded web pages (`a58c09b`)
- fix web fetch tool handling chinese url (`673a952`)

### Other

- minor fixes and cleanup (`bfb5e5f`)
- unify @ completer rg fallback with fd behavior: respect ignore rules (`04277e0`)
- Show (empty) indicator for empty working directory in env info (`ef83b7d`)
- move jj workflow to user claudemd (`c379500`)
- update AGENTS.md jj workflow (`ca2d078`)

## [1.2.19] - 2025-12-13

### Added

- show model name in terminal title (`2b1f971`)
- improve first token latency tracking and display (`9dd2678`)
- add read to gpt-5 for images (`c17429a`)
- support prefix matching for slash commands (`f68a02b`)
- persist and restore model config on session resume (`2f425a8`)
- update explore prompt (`a6089e4`)
- add update aliases and version flag (`fcfd5b0`)

### Changed

- add jj workflow decision tree and commit format (`50dbcfc`)
- add agent workflow rule to create jj change before coding (`9f028a4`)
- add status when exporting online (`9e0d42a`)
- optimize @-files completer with git index caching (`f17edb8`)
- move truncate_display to renderers/common and return rich.Text (`b3476e9`)
- update to jetbrains mono (`f3151fa`)

### Fixed

- preserve dotfile paths in @ completion (`a619cbc`)
- resolve pyright errors in test_command_registry.py (`a274b85`)
- don't save empty sessions on startup (`628dc7f`)
- prevent sending thinking config when type is disabled (`dedd090`)
- prevent ANTHROPIC_AUTH_TOKEN from conflicting with third-party API auth (`e127929`)
- clarify metadata labels as average values (`75078f4`)
- update version available hint text (`6daaa05`)

### Other

- remove finished dev docs (`05cd82f`)
- update dependencies (`0077d6d`)
- add .jj to .gitignore (`8f49725`)
- switch to jj, update AGENTS.md and SKILL.md (`e32db2d`)
- remove memory docs (`218b244`)

## [1.2.18] - 2025-12-12

### Added

- add GPT-5.2 thinking levels (`4bd003e`)
- support normalized model aliases (`3398b34`)
- add debug logging for file completion commands (`dd71edd`)
- trigger model selection when --model is specified (`390c461`)
- add placeholder property and improve /model filtering (`2f850af`)
- add /debug slash command (`1eb200e`)
- always save web content to local files and improve read error diagnostics (`dcb0d15`)
- run WebSearch and WebFetch tools concurrently (`06c543b`)
- add CodePanel for code blocks with top/bottom borders only (`18a0cea`)
- persist partial assistant output on interrupt (`37d3e5f`)

### Changed

- clarify --model interactive selection (`ca90772`)
- rename _normalize_thinking_content to public API (`159f143`)
- use file_tracker for memory loading (`610dd60`)
- tweak ui of status tool names and export (`5f41cbd`)
- update export html style (`8c467b8`)
- inline agent manager into executor (`e0edb91`)

### Fixed

- skip terminal color detection in exec mode to prevent TTY race (`bd8b065`)
- include ToolCallItem in messages_count and isolate test home dir (`ef3b108`)
- normalize thinking stream formatting for OpenRouter (`0cf216a`)
- minor UI adjustments and formatting improvements (`ca3b96e`)
- strip all ANSI/terminal control sequences from output (`4a0aca1`)

### Other

- align test tooling and import layers (`bbf22eb`)
- misc UI and prompt improvements (`dc8ed57`)

## [1.2.17] - 2025-12-10

### Added

- refactor WebFetchAgent to WebAgent with search capability (`6af0058`)
- add /export-online command to deploy session to surge.sh (`5c81f84`)
- display real-time context usage percentage in spinner (`5c387e1`)

### Changed

- enhance markdown hyperlink styling (`342a201`)
- improve session export template markdown styling (`138f0e4`)
- remove obsolete get_example_config tests (`1e59c63`)
- update example config with better defaults (`30795e6`)

### Fixed

- simplify operation label handling in render_write_tool_call (`f826084`)
- fix issue of /clear not working - dynamically retrieve active session ID to handle session changes (`60920ad`)
- improve sub-agent output_format and rendering (`03bd61b`)
- normalize JSON schema type values to lowercase for Gemini compatibility (`c2ad2c6`)

### Other

- update readme.md (`0122e99`)

## [1.2.16] - 2025-12-09

### Added

- add report_back tool for sub-agent structured output (`b35f96b`)
- shuffle spinner glyphs on module load for variety (`70f420e`)
- show WelcomeEvent after changing thinking level (`780f999`)
- update web_fetch agent desc (`4ca4d35`)
- add thinking prefix display in replay (`4be1e50`)
- preserve thinking content when switching models (`e50590d`)
- add recursive @ file loading with cycle detection (`006511b`)
- add handoff command (`0b0315d`)

### Changed

- move sub-agent prompt file mapping to SubAgentProfile (`bf7f5c0`)
- extract reusable helper functions across CLI and protocol modules (`ef0fbd9`)
- update markdown code style (`b72a967`)
- remove Rich private SPINNERS API dependency and increase markdown window (`97fb3fc`)
- use hex color codes for consistent rendering (`ade2dda`)
- tweak spinner and metadata (`6f0efad`)
- spilt sub_agent package, rename subagent to sub_agent (`d805925`)
- update metadata (`cdaeb29`)
- update thinking style (`ad2a10d`)

### Fixed

- improve spinner status width calculation and format cleanups (`41c9d53`)
- dynamically truncate spinner status based on terminal width (`ccd2474`)
- prevent spinner jitter during markdown streaming (`f4f1e38`)
- add padding spaces around reversed h1 headings (`ff4ef9a`)

### Other

- add handoff source (`8e4e94c`)

## [1.2.15] - 2025-12-08

### Added

- support custom markdown class in MarkdownStream (`5d5ae77`)
- update style of export and metadata (`220e49f`)
- update code block style (`605e889`)
- add dedicated markdown renderer for thinking content (`8f60728`)
- display bash timeout in seconds for readability (`0af058b`)

### Fixed

- thinking markdown code style (`3498693`)
- fix thinking command setting anthropic thinking budget 0 (`d1c1828`)
- add missing markdown.code.block style to thinking theme (`8e95cec`)

### Other

- tweak metadata layout and palette (`06a1b07`)
- tweak metadata layout and palette (`e06ed9d`)

## [1.2.14] - 2025-12-06

### Added

- include sub-agent session history in HTML exports (`f72f75e`)
- replay sub-agent history events recursively (`8122256`)
- improve debug logging with per-session files and auto-rotate (`92e3fc4`)

### Changed

- use lazy imports to improve CLI startup time (`dd0d420`)
- modularize CLI commands into separate modules (`a9e5df3`)
- update theme (`844b94b`)

### Fixed

- only cache successful config parses (`06ed727`)
- address pyrefly type checking issues (`13b4c65`)

## [1.2.13] - 2025-12-05

### Added

- add streaming reasoning/thinking output support (`2f23159`)
- support interleaved thinking claude header on openrouter (`0f52bcf`)

### Changed

- remove lazy loading from AgentProfile and LLMClients (`53d29ea`)

### Other

- ruff check (`50f1042`)
- ruff check --fix (`0314923`)
- format (`3adc227`)

## [1.2.12] - 2025-12-05

### Added

- add /thinking command to toggle reasoning mode (`cd06a2d`)
- remove cache ratio (`49943e5`)

### Changed

- improve column width handling in session selection (`8283730`)
- use manual command registration for custom display order (`e18b089`)
- rename context_token -> context_size (`7087dbc`)
- use llm sdk's param type hint; remove useless param option (`1f9f207`)

## [1.2.11] - 2025-12-04

### Added

- remove mouse support in prompt_toolkit input (`9c187ea`)
- add cache ratio display (`3ddbf5f`)
- support fullscreen mermaid (`07dd1f7`)
- add OSC 8 hyperlink detection for Mermaid tool (`0d56261`)
- add turn_count to TaskMetadata (`c1abd7f`)
- use claude code prompt (`4f90dcf`)
- simplify prompts and adjust tool configurations (`8b5b355`)
- disable claude code marketplace skills (`60e7d2b`)
- disable memory tool (`76c8280`)

### Changed

- centralize session ID generation in Session.create() (`4d166e9`)

### Fixed

- unify cache ratio calculation across export and UI (`97f61b8`)
- stabilize spinner position by adjusting padding logic (`e181770`)
- use context_delta for accurate cache ratio calculation (`4ca0d85`)
- issue of haiku explore missing tools  - enabled_for_model should only be applied for main_model_name (`4cfad31`)

### Other

- update agents.md (`53935e5`)

## [1.2.10] - 2025-12-03

### Changed

- optimize startup time with lazy loading (`2c2c343`)
- optimize LLM client loading and increase display lines (`c3e38b9`)
- lazy import (`a15a989`)
- rename context_window_size to context_token for clarity in usage tracking (`ec43ea9`)
- add test coverage for tool, session, and config modules (`5a34919`)
- improve exception handling specificity and extract shared file utils (`ac6e777`)

### Fixed

- correct context usage percentage calculation (`f61dfb0`)

### Other

- remove some pyright ignore (`9a95847`)

## [1.2.9] - 2025-12-02

### Added

- add italic variants for IBM Plex fonts (`12f9b8c`)
- add aggregated usage statistics with per-model breakdown (`369673e`)
- add experimental responses header to Codex API configuration (`b874fbe`)
- add release notes viewer (`2ad2e43`)

### Changed

- use discriminated union for ToolResultUIExtra (`e144a0d`)
- improve state management with encapsulated state classes (`b0aecb5`)
- extract SessionContext for shared session state (`13ac7ca`)
- convert derived state to computed fields (`0548428`)
- replace ModelUsageStats with TaskMetadata aggregation (`1f50839`)

### Fixed

- truncate spinner status text to 30 chars preserving words (`7c31d8c`)
- guard against redundant derived task metadata state (`6ec2213`)
- sort keys in JSON output for consistent formatting (`157506f`)

## [1.2.8] - 2025-12-01

### Changed

- extract TurnResult dataclass and simplify error handling (`aa568e7`)

### Fixed

- persist StreamErrorItem to history for replay (`3dfc33c`)
- catch API errors during stream creation for proper retry (`8c3bde8`)
- send conversation headers for better caching (`a5a95b2`)
- expand error handling to catch all API errors for retry (`8f0c48b`)

## [1.2.7] - 2025-12-01

### Added

- add currency support for cost display and calculation (`974bdd8`)
- adapt for deepseek api by merging multiple toolresult blocks into single user message (`ce08afe`)
- add Codex integration with OAuth authentication (`095bf96`)
- improve explore agent prompt and encourage parallel execution (`0171a46`)
- improve explore agent prompt and encourage parallel execution (`6f90a4e`)

### Changed

- improve spinner status update granularity (`a236c0d`)
- simplify status state management for turn transitions (`1a14a5f`)

### Fixed

- prevent truncation of Read tool outputs in SmartTruncationStrategy (`726d9ca`)
- support filenames with spaces in @-file references (`13ca4f1`)
- trim whitespace from pre-wrap content to avoid formatting artifacts (`aa40aa0`)

### Other

- format (`f04c929`)

## [1.2.6] - 2025-12-01

### Changed

- adjust base and large font sizes for improved readability (`02ad9fe`)

### Fixed

- update font family for improved typography and readability (`ce53f31`)

## [1.2.5] - 2025-11-30

### Added

- remove todo-write tool for gemini-3-pro (`bc88acf`)

### Changed

- simplify metadata layout and update typography (`a807f20`)
- extract executor responsibilities into dedicated managers (`a3cfc81`)

### Fixed

- unify empty tool output handling across all LLM providers (`2332cf7`)

### Other

- format (`d3521c2`)
- remove useless bash command check (`a965fa1`)
- remove useless bash command check (`172cfb4`)

## [1.2.4] - 2025-11-30

### Added

- add TOC sidebar navigation to HTML export (`38b2927`)
- add /status command to display session usage statistics (`93fd5cc`)

## [1.2.3] - 2025-11-30

### Added

- add image reminder for user-attached images (`069c4a1`)
- add cost display and improve tool args collapse in HTML export (`d87227c`)
- add cost calculation and display for LLM API calls (`fa9cd2f`)
- add --stream-json option to stream all events as JSON (`7f28d05`)
- display timestamps for messages and tool calls in HTML export (`2581bfb`)
- add created_at timestamp field to all message items (`9bd3d37`)
- add inline Mermaid diagram rendering in exported HTML (`9758655`)

### Changed

- align sub-agent ops with protocol layer and add lint-imports check (`c68687b`)
- rename and consolidate slash command utilities (`f9793c4`)
- update HTML template font and sizing (`15c98ea`)
- update prompt commands and rename dev-docs files (`d239e43`)
- normalize shimmer animation speed across text lengths (`2f565bf`)
- extract convert_usage to usage.py and rename metadata_tracker (`580faaa`)
- introduce InputAction to decouple command results from executor logic (`2182ce5`)

### Fixed

- escape bash ansi output (`9867416`)
- update system prompt rendering and adjust user input styles (`2bc18dd`)
- improve slash command rendering and update theme style (`9687883`)
- preserve existing session model_name when applying profile (`74df8bd`)
- use JSON mode for datetime serialization (`c98ddf4`)
- reset spinner status on task completion and interruption (`8dbd621`)

### Other

- format (`bab3cae`)
- format & ruff check (`04227b7`)

## [1.2.2] - 2025-11-29

### Added

- show tool call names in spinner during streaming (`04f1c9f`)
- add style for welcome in debug mode (`57c7c38`)
- replace clipboard manifest with UserInputPayload for multimodal input (`4a0c233`)

### Changed

- simplify submission API and agent initialization (`0cc1271`)
- cover cancellation propagation for Explore (`a44faa5`)
- split PromptToolkitInput into modular components (`e1b3e37`)
- extract ReasoningStreamHandler and MetadataTracker (`e5fa591`)
- move status.py to ui/rich and encapsulate spinner in REPLRenderer (`c4d0268`)
- extract event handlers and move display logic to renderer (`4e09677`)
- simplify REPLRenderer with unified renderer entry points (`eaffb74`)
- rename llm_parameter module to llm_param for brevity (`642b538`)
- standardize protocol module imports across LLM clients (`a842ff9`)
- reorganize UI module structure for clearer separation of concerns (`b57186c`)
- add ui display factory (`8f7c4fa`)
- update import paths for Agent to use module-level imports (`f78646a`)
- reorganize prompts and update agent architecture (`56e60e3`)
- use module-level imports for protocol submodules (core.tool) (`c3ab1f0`)
- move apply_config_defaults from protocol to llm/input_common (`2c18ddb`)
- use module-level imports for protocol submodules (config/command/const) (`9817611`)
- use module-level imports for protocol submodules (`32e0ac8`)
- extract common call_with_logged_payload (`ce09314`)

### Fixed

- update spinner text to use ellipsis character (`4e313b6`)
- propagate CancelledError in tool execution loop (`3bcebed`)
- show original file path instead of /dev/null for deleted files in diff view (`8c4193e`)

### Other

- Merge branch 'fix/subagent-cancel' of github.com:inspirepan/klaude-code (`d8e6af7`)
- sort & format (`e04e77e`)
- migrate pyright config from pyrightconfig.json to pyproject.toml (`5e1ec5b`)
- format (`fb10ad0`)

## [1.2.1] - 2025-11-29

### Added

- prioritize non-gitignored files in @ completion (`92d564c`)
- auto-detect terminal theme in list_models command (`66e2a0e`)
- add Write tool for file creation and overwriting (`664e78b`)
- add response metadata rendering in HTML export (`61e218a`)
- add session clean commands for managing sessions (`a76dd6f`)
- add link following capability and improve response format (`bd653eb`)
- improve source traceability for WebFetchAgent (`44af42b`)

### Changed

- split main.py into runtime, session_cmd, and terminal_control modules (`360a529`)
- simplify LLMClients initialization and cleanup (`bd09560`)
- hardcode colors in template and update font styles (`2e0ed76`)
- centralize history grouping and fix OpenRouter reasoning order (`2bae405`)
- extract MetadataAccumulator class (`2edd655`)
- use profile.llm_client.model_name as runtime source of truth (`11aa6c5`)
- simplify Agent and LLM client management (`2273952`)
- split agent.py into TaskExecutor, TurnExecutor (`fa21b67`)
- remove legacy manifest format support (`3d6649e`)
- delegate tool execution to ToolExecutor (`1e7791c`)
- decouple tool context from Session (`bcb3c6e`)
- move constant package (`f04a954`)
- split tool desc to md file (`9d8c8b6`)
- switch from hatchling to uv_build (`b415ca9`)
- switch to light theme and add collapsible sections (`1428fbf`)
- improve HTML export with better template organization (`64ca042`)
- update readme (`e87b9de`)

### Fixed

- responses api empty summary (`16958e6`)
- update GitHub username in changelog (`ca33f5a`)
- update GitHub username in changelog script (`ce7e022`)

### Other

- Refactor tool context management with context manager pattern (`d64d9da`)
- remove docs (`8b1a9ad`)
- memories (`2fa1ab3`)
- clarify memory tool project scope (`8b1016a`)

## [1.2.0] - 2025-11-27

### Added

- add WebFetchAgent sub-agent for fetching and analyzing web content (`82e2e87`)
- add Memory tool for persistent context storage (`cbbb17b`)
- add cache control support for Gemini models via OpenRouter (`ca403cd`)
- add cache control support for Claude models via OpenRouter (`5e010f1`)
- press 'c' to copy selected text to system clipboard (`2689cbd`)

### Changed

- add input shortcuts section to README (`ea4b5ba`)

### Fixed

- update model text bullet style in response metadata rendering (`f138846`)
- Move dev docs back to dev/active (`f620ff4`)
- update memory tool mark (`67ba1cc`)
- improve sub-agent color handling and replay rendering (`80ce897`)
- update memory tool mark (`c0a0417`)
- style welcome metadata prefixes (`e298e3b`)
- handle text selection when pressing backspace (`c4ad37b`)

## [1.1.0] - 2025-11-27

### Added

- enable dynamic mouse support based on input content (`483a3e1`)
- support arrow key wrapping across lines in multiline input (`93069de`)

### Changed

- update installation instructions to use uv tool (`d69311b`)

### Fixed

- update bullet style and spinner mark for consistency; clean up markdown rendering (`968041f`)

### Other

- adjust shimmer and spinner animation timings for consistency (`c6dc386`)

## [1.0.6] - 2025-11-27

### Added

- add syntax highlighting to markdown code blocks (`65e7c19`)
- add breathing spinner animation and improve streaming stability (`a778c63`)
- add --version option and organize help panels (`27e3d22`)
- add PaddedStatus wrapper for improved status display (`62a55d1`)

### Fixed

- update spinner animation duration and color for consistency (`ab2ff3e`)
- remove ellipsis in stream markdown (`b29e88d`)
- improve streaming stability (`bfa064a`)
- improve session selector UI and fix message count calculation (`8fada4a`)
- improve markdown code block styling with panel (`5e3181e`)

### Other

- Revert "feat(ui): add PaddedStatus wrapper for improved status display" (`63b06af`)

## [1.0.5] - 2025-11-26

### Added

- add shimmer animation effect to status text (`0a9e3f9`)
- add copy button for Mermaid code (`fb3565f`)

### Changed

- update marker character (`5cae7a3`)
- remove unused Rule import and grid line separator (`3b47ed3`)
- use softer diff highlight colors (`7b3684f`)
- use tree-style prefixes for welcome panel config items (`9dd5460`)

### Fixed

- change default spinner name from 'copilot' to 'claude' (`05d4c31`)
- reduce flicker during spinner-to-stream transition (`b4c3055`)
- reduce maximum lines for sub-agent result display from 30 to 12 (`49d92f2`)
- cursor disappears after double ctrl+c in Ghostty (`b86b753`)

### Other

- format imports (`3beefa9`)

## [1.0.4] - 2025-11-25

### Added

- show Klaude Code version in welcome panel (`c708383`)

### Changed

- adjust welcome panel theme colors and styling (`2477d80`)
- async version check to avoid blocking status bar (`24ab994`)

## [1.0.3] - 2025-11-25

### Fixed

- correct hatch build configuration to include Python files (`1c45516`)

## [1.0.2] - 2025-11-25

### Added

- add version update check in bottom toolbar (`a54cdfd`)
- enhance tool details display with expandable parameters (`06ae101`)
- add copy button for raw assistant message content in HTML export (`1195d61`)
- show diff for file creation in HTML export (`b8dd4c4`)
- improve todo list display in HTML export (`45e9640`)
- add publish skill for version release workflow (`24a5af2`)

### Changed

- increase tool output max length and simplify gemini prompt (`796c0c6`)
- simplify collapsible details styling in HTML export (`73fc471`)

### Fixed

- switch font to IBM Plex Mono and fix meta value overflow (`70465c1`)

## [1.0.1] - 2025-11-25

### Added

- add support message for unsupported PDF file reading (`9babe56`)
- implement smart truncation strategy with head/tail display (`3bfbcc0`)
- use logging (`3bd72f6`)

### Changed

- centralize constants into dedicated module (`06e26ec`)
- simplify skill loading by consolidating directory management (`586edf2`)

[Unreleased]: https://github.com/inspirepan/klaude-code/compare/v3.0.2...HEAD
[3.0.2]: https://github.com/inspirepan/klaude-code/compare/v3.0.1...v3.0.2
[3.0.1]: https://github.com/inspirepan/klaude-code/compare/v3.0.0...v3.0.1
[3.0.0]: https://github.com/inspirepan/klaude-code/compare/v2.45.0...v3.0.0
[2.45.0]: https://github.com/inspirepan/klaude-code/compare/v2.44.0...v2.45.0
[2.44.0]: https://github.com/inspirepan/klaude-code/compare/v2.43.1...v2.44.0
[2.43.1]: https://github.com/inspirepan/klaude-code/compare/v2.43.0...v2.43.1
[2.43.0]: https://github.com/inspirepan/klaude-code/compare/v2.42.0...v2.43.0
[2.42.0]: https://github.com/inspirepan/klaude-code/compare/v2.41.0...v2.42.0
[2.41.0]: https://github.com/inspirepan/klaude-code/compare/v2.40.0...v2.41.0
[2.40.0]: https://github.com/inspirepan/klaude-code/compare/v2.39.0...v2.40.0
[2.39.0]: https://github.com/inspirepan/klaude-code/compare/v2.38.2...v2.39.0
[2.38.2]: https://github.com/inspirepan/klaude-code/compare/v2.38.1...v2.38.2
[2.38.1]: https://github.com/inspirepan/klaude-code/compare/v2.38.0...v2.38.1
[2.38.0]: https://github.com/inspirepan/klaude-code/compare/v2.37.0...v2.38.0
[2.37.0]: https://github.com/inspirepan/klaude-code/compare/v2.36.0...v2.37.0
[2.36.0]: https://github.com/inspirepan/klaude-code/compare/v2.35.0...v2.36.0
[2.35.0]: https://github.com/inspirepan/klaude-code/compare/v2.34.0...v2.35.0
[2.34.0]: https://github.com/inspirepan/klaude-code/compare/v2.33.0...v2.34.0
[2.33.0]: https://github.com/inspirepan/klaude-code/compare/v2.32.0...v2.33.0
[2.32.0]: https://github.com/inspirepan/klaude-code/compare/v2.31.0...v2.32.0
[2.31.0]: https://github.com/inspirepan/klaude-code/compare/v2.30.0...v2.31.0
[2.30.0]: https://github.com/inspirepan/klaude-code/compare/v2.29.0...v2.30.0
[2.29.0]: https://github.com/inspirepan/klaude-code/compare/v2.28.0...v2.29.0
[2.28.0]: https://github.com/inspirepan/klaude-code/compare/v2.27.0...v2.28.0
[2.27.0]: https://github.com/inspirepan/klaude-code/compare/v2.26.0...v2.27.0
[2.26.0]: https://github.com/inspirepan/klaude-code/compare/v2.25.0...v2.26.0
[2.25.0]: https://github.com/inspirepan/klaude-code/compare/v2.24.0...v2.25.0
[2.24.0]: https://github.com/inspirepan/klaude-code/compare/v2.23.0...v2.24.0
[2.23.0]: https://github.com/inspirepan/klaude-code/compare/v2.22.0...v2.23.0
[2.22.0]: https://github.com/inspirepan/klaude-code/compare/v2.21.0...v2.22.0
[2.21.0]: https://github.com/inspirepan/klaude-code/compare/v2.20.0...v2.21.0
[2.20.0]: https://github.com/inspirepan/klaude-code/compare/v2.19.0...v2.20.0
[2.19.0]: https://github.com/inspirepan/klaude-code/compare/v2.18.0...v2.19.0
[2.18.0]: https://github.com/inspirepan/klaude-code/compare/v2.17.0...v2.18.0
[2.17.0]: https://github.com/inspirepan/klaude-code/compare/v2.16.0...v2.17.0
[2.16.0]: https://github.com/inspirepan/klaude-code/compare/v2.15.0...v2.16.0
[2.15.0]: https://github.com/inspirepan/klaude-code/compare/v2.14.0...v2.15.0
[2.14.0]: https://github.com/inspirepan/klaude-code/compare/v2.13.0...v2.14.0
[2.13.0]: https://github.com/inspirepan/klaude-code/compare/v2.12.0...v2.13.0
[2.12.0]: https://github.com/inspirepan/klaude-code/compare/v2.11.2...v2.12.0
[2.11.2]: https://github.com/inspirepan/klaude-code/compare/v2.11.1...v2.11.2
[2.11.1]: https://github.com/inspirepan/klaude-code/compare/v2.11.0...v2.11.1
[2.11.0]: https://github.com/inspirepan/klaude-code/compare/v2.10.4...v2.11.0
[2.10.4]: https://github.com/inspirepan/klaude-code/compare/v2.10.3...v2.10.4
[2.10.3]: https://github.com/inspirepan/klaude-code/compare/v2.10.2...v2.10.3
[2.10.2]: https://github.com/inspirepan/klaude-code/compare/v2.10.1...v2.10.2
[2.10.1]: https://github.com/inspirepan/klaude-code/compare/v2.10.0...v2.10.1
[2.10.0]: https://github.com/inspirepan/klaude-code/compare/v2.9.1...v2.10.0
[2.9.1]: https://github.com/inspirepan/klaude-code/compare/v2.9.0...v2.9.1
[2.9.0]: https://github.com/inspirepan/klaude-code/compare/v2.8.1...v2.9.0
[2.8.1]: https://github.com/inspirepan/klaude-code/compare/v2.8.0...v2.8.1
[2.8.0]: https://github.com/inspirepan/klaude-code/compare/v2.7.0...v2.8.0
[2.7.0]: https://github.com/inspirepan/klaude-code/compare/v2.6.0...v2.7.0
[2.6.0]: https://github.com/inspirepan/klaude-code/compare/v2.5.3...v2.6.0
[2.5.3]: https://github.com/inspirepan/klaude-code/compare/v2.5.2...v2.5.3
[2.5.2]: https://github.com/inspirepan/klaude-code/compare/v2.5.1...v2.5.2
[2.5.0]: https://github.com/inspirepan/klaude-code/compare/v2.4.2...v2.5.0
[2.4.2]: https://github.com/inspirepan/klaude-code/compare/v2.4.1...v2.4.2
[2.4.1]: https://github.com/inspirepan/klaude-code/compare/v2.4.0...v2.4.1
[2.4.0]: https://github.com/inspirepan/klaude-code/compare/v2.3.0...v2.4.0
[2.3.0]: https://github.com/inspirepan/klaude-code/compare/v2.2.0...v2.3.0
[2.2.0]: https://github.com/inspirepan/klaude-code/compare/v2.1.1...v2.2.0
[2.1.1]: https://github.com/inspirepan/klaude-code/compare/v2.1.0...v2.1.1
[2.1.0]: https://github.com/inspirepan/klaude-code/compare/v2.0.2...v2.1.0
[2.0.2]: https://github.com/inspirepan/klaude-code/compare/v2.0.1...v2.0.2
[2.0.1]: https://github.com/inspirepan/klaude-code/compare/v2.0.0...v2.0.1
[2.0.0]: https://github.com/inspirepan/klaude-code/compare/v1.9.0...v2.0.0
[1.9.0]: https://github.com/inspirepan/klaude-code/compare/v1.8.0...v1.9.0
[1.8.0]: https://github.com/inspirepan/klaude-code/compare/v1.7.1...v1.8.0
[1.7.1]: https://github.com/inspirepan/klaude-code/compare/v1.7.0...v1.7.1
[1.7.0]: https://github.com/inspirepan/klaude-code/compare/v1.6.0...v1.7.0
[1.6.0]: https://github.com/inspirepan/klaude-code/compare/v1.5.0...v1.6.0
[1.5.0]: https://github.com/inspirepan/klaude-code/compare/v1.4.3...v1.5.0
[1.4.3]: https://github.com/inspirepan/klaude-code/compare/v1.4.2...v1.4.3
[1.4.2]: https://github.com/inspirepan/klaude-code/compare/v1.4.1...v1.4.2
[1.4.1]: https://github.com/inspirepan/klaude-code/compare/v1.4.0...v1.4.1
[1.4.0]: https://github.com/inspirepan/klaude-code/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/inspirepan/klaude-code/compare/v1.2.30...v1.3.0
[1.2.30]: https://github.com/inspirepan/klaude-code/compare/v1.2.29...v1.2.30
[1.2.29]: https://github.com/inspirepan/klaude-code/compare/v1.2.28...v1.2.29
[1.2.28]: https://github.com/inspirepan/klaude-code/compare/v1.2.27...v1.2.28
[1.2.27]: https://github.com/inspirepan/klaude-code/compare/v1.2.26...v1.2.27
[1.2.26]: https://github.com/inspirepan/klaude-code/compare/v1.2.25...v1.2.26
[1.2.25]: https://github.com/inspirepan/klaude-code/compare/v1.2.24...v1.2.25
[1.2.24]: https://github.com/inspirepan/klaude-code/compare/v1.2.23...v1.2.24
[1.2.23]: https://github.com/inspirepan/klaude-code/compare/v1.2.22...v1.2.23
[1.2.22]: https://github.com/inspirepan/klaude-code/compare/v1.2.21...v1.2.22
[1.2.21]: https://github.com/inspirepan/klaude-code/compare/v1.2.20...v1.2.21
[1.2.20]: https://github.com/inspirepan/klaude-code/compare/v1.2.19...v1.2.20
[1.2.19]: https://github.com/inspirepan/klaude-code/compare/v1.2.18...v1.2.19
[1.2.18]: https://github.com/inspirepan/klaude-code/compare/v1.2.17...v1.2.18
[1.2.17]: https://github.com/inspirepan/klaude-code/compare/v1.2.16...v1.2.17
[1.2.16]: https://github.com/inspirepan/klaude-code/compare/v1.2.15...v1.2.16
[1.2.15]: https://github.com/inspirepan/klaude-code/compare/v1.2.14...v1.2.15
[1.2.14]: https://github.com/inspirepan/klaude-code/compare/v1.2.13...v1.2.14
[1.2.13]: https://github.com/inspirepan/klaude-code/compare/v1.2.12...v1.2.13
[1.2.12]: https://github.com/inspirepan/klaude-code/compare/v1.2.11...v1.2.12
[1.2.11]: https://github.com/inspirepan/klaude-code/compare/v1.2.10...v1.2.11
[1.2.10]: https://github.com/inspirepan/klaude-code/compare/v1.2.9...v1.2.10
[1.2.9]: https://github.com/inspirepan/klaude-code/compare/v1.2.8...v1.2.9
[1.2.8]: https://github.com/inspirepan/klaude-code/compare/v1.2.7...v1.2.8
[1.2.7]: https://github.com/inspirepan/klaude-code/compare/v1.2.6...v1.2.7
[1.2.6]: https://github.com/inspirepan/klaude-code/compare/v1.2.5...v1.2.6
[1.2.5]: https://github.com/inspirepan/klaude-code/compare/v1.2.4...v1.2.5
[1.2.4]: https://github.com/inspirepan/klaude-code/compare/v1.2.3...v1.2.4
[1.2.3]: https://github.com/inspirepan/klaude-code/compare/v1.2.2...v1.2.3
[1.2.2]: https://github.com/inspirepan/klaude-code/compare/v1.2.1...v1.2.2
[1.2.1]: https://github.com/inspirepan/klaude-code/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/inspirepan/klaude-code/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/inspirepan/klaude-code/compare/v1.0.6...v1.1.0
[1.0.6]: https://github.com/inspirepan/klaude-code/compare/v1.0.5...v1.0.6
[1.0.5]: https://github.com/inspirepan/klaude-code/compare/v1.0.4...v1.0.5
[1.0.4]: https://github.com/inspirepan/klaude-code/compare/v1.0.3...v1.0.4
[1.0.3]: https://github.com/inspirepan/klaude-code/compare/v1.0.2...v1.0.3
[1.0.2]: https://github.com/inspirepan/klaude-code/compare/v1.0.1...v1.0.2
[1.0.1]: https://github.com/inspirepan/klaude-code/compare/v1.0.0...v1.0.1

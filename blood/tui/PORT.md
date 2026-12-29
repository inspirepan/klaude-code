# Blood 终端接线

## 入口

1. 启动前可用 `tui.pick_session(rows, preference, read)` 或 `tui.pick_model(rows, query, current, theme)`。返回 ID 或 selector，取消返回空串。独占 TTY 和 `std.sys.Signals`，返回时释放。
2. `tui.new(home, work_dir, session_id)` 创建状态。切换会话时调用 `tui.session` 和 `tui.history`，随后可用 `tui.prefill` 恢复输入。`tui.live` 接收当前忙闲状态和 `tui.Live`，`tui.status` 只合并传入的展示字段。
3. 主循环先监听 `.Int, .Term, .Hup`，再调用 `tui.start(mut ui) -> bool`。启动会提取并清除环境中的 `OSC7577_TOKEN`，应早于工具子进程。
4. 启动成功后创建 `let editor = tui.editor_idle()`。实时事件交给 `tui.apply_event(mut ui, event)`。每 10–50 ms 调用一次 `tui.poll(mut ui, mut editor) -> tui.Action`，`.None` 表示继续。收到动作后先更新后端状态，再读下一个。`tui.activity(ui)` 记录键盘及鼠标操作，主循环据此重置闲置时间。
5. Ctrl-G、`/config`、`/login`、`/logout` 共用一个 `IoChild`。子进程持有终端时，主循环继续调用 `runtime.Live.tick` 和 `tui.poll`。Ctrl-C 交给前台进程。循环结束先调 `tui.editor_close(mut ui, move editor)` 回收子进程，再用 `tui.close` 正常退出或用 `tui.suspend` 归还终端并保留恢复目标。
6. `tui.start` 和 `tui.poll` 需要 `tui.KcTui` 与 `std.sys.Host` 中的 `Stdio, Env, Fs, Clock, Process`。阻塞选择器另用 `Signals`。链接 `tui/terminal.c`，FFI 前缀 `kc_tui_*`。

## 官方库和原生边界

- `terminal.InputStream` 负责按键、UTF-8、Kitty 协议和分块粘贴。`tui.KcTui` 的 POSIX C 负责终端属性、读取、尺寸、计时和一次性环境变量。
- `ansi` 处理控制序列，`md.EventStream` 增量解析 Markdown，`syntax` 高亮代码和 Shell，`mermaid` 在宽度、行数和图规模限制下渲染，超限或不支持时显示源码。
- `fuzzy.is_subseq` 用于历史和路径候选。文件名排序保留旧版 basename、连续匹配、边界、间隔权重。Git 索引保留交由 git 管理的跟踪文件和子模块，仓库外用文件系统扫描。
- `image` 负责图片识别与解码。支持 Kitty 图形协议的终端传输 PNG，备用屏按视口裁剪和重排。
- 主循环同时轮询会话、IPC、任务和终端。保留 `tui.poll` 供其驱动。官方 `vt` 只用于测试屏幕内容、光标和终端模式恢复。

## 终端行为

- `theme: light` 或 `theme: dark` 同时控制启动选择器和主界面。`NO_COLOR` 或 `TERM=dumb` 关闭着色。自动模式先读 `COLORFGBG`，再用官方 `terminal` 解析背景色和主题变化。tmux 和 SSH 跳过 OSC 11 初始查询。
- 工作状态与耗时使用灰蓝色，输入箭头空闲时为紫红、工作时为青色。模型、速度、供应商和快捷键说明分别着色。流式正文与工作状态间留一行空白，空间不足时优先显示最后一行正文。
- 默认备用屏。`--no-alt-screen` 在启动前传 `alt_screen: false` 使用行内模式。`TERM=dumb` 也回退到行内模式。
- 行内模式只改高度时保留原滚动历史，终端已滚过的行从输入区起点扣除。宽度变化、展开详情和手动刷新沿用原版清屏与重新排版。
- 备用屏固定输入区。滚轮每次三行，PageUp / PageDown 翻页，Ctrl-Home / Ctrl-End 到顶 / 回到底部跟随。输入为空时 Home / End 同效，有文字时移动行内光标。
- 在对话中拖选后 Ctrl-C 复制，Esc 取消。Ctrl-] 切换终端原生选择与应用鼠标模式。松开鼠标不写入剪贴板。
- Rex 备用屏内支持 ⌘C 复制选区。进入时开启 Kitty 键盘协议的按键消歧，暂停或退出时恢复。无选区按 ⌘C 不清空草稿或中断任务。
- Enter 发送，运行时作为下一步输入。Alt-Enter 加入任务结束队列。Shift-Enter 或 Ctrl-J 换行。↑ 或 Alt-↑ 把队列移回编辑器。
- 主任务运行时保留旧版 `/btw`、`/tasks`、`/stop` 和 `/exit`，另允许只读的 `/status` 和 `/context`。其余斜杠命令提示先中断。退出确认默认继续工作，↓ 再 Enter 才停任务退出。
- `/copy N` 复制最近第 N 条助手正文。`/copy code [N]` 按内容去重，包含旁问中的围栏代码块，忽略子会话和纯缩进代码块。
- Ctrl-L 选模，↑ / ↓ 或备用屏滚轮移动焦点，Enter 切换，Ctrl-S 保存默认。滚轮到头停止，单击不选中。按目录和窗口高度给强度、速度预留固定行，筛选或换焦点时列表外框不移动。
- ← / → 调强度，Tab 换速度，Shift-Tab 下一个强度。Ctrl-O 切换详情，Ctrl-T 折叠差异和摘要。双 Esc 回退。
- Ctrl-R 搜历史，Ctrl-G 打开编辑器，Ctrl-V 粘贴图像，Ctrl-X 清空，Ctrl-_ 撤销并恢复原光标。空输入 Ctrl-D 或两次 Ctrl-C 退出。有任务时需要确认。
- ↑ / ↓ 优先按显示行移动，跨短行时记住原列。来回浏览历史会保留本次修改，直到提交或切换会话。连续提交相同文本只写一条输入历史。
- 粘贴达到 20 行或 2000 个字符后折叠。光标移入可查看路径，紧靠标记末尾退格会删除整个标记。恢复草稿时从本机粘贴目录核对文件并续编序号。
- `!` 或 `！` 在本机运行命令。运行时最多显示五个完整行和当前行，过长结果保存到会话 `tool_outputs`。Esc 终止进程组。
- `KLAUDE_NOTIFY=0` 关闭 OSC 777 通知。`LocateSessionEvent` 临时更新标题。`--debug` 使用紫色欢迎页标题和边框。

## 输入

- `-r` 选择器按需读取各会话末尾 128 KiB，预览可搜索，选择前重新检查占用状态。普通启动不扫描历史列表。
- CLI 打开或撤回时用 `ui_history(c)` 重建有效历史。普通会话走 `sessions.history`，有子代理的会话才调用 `sessions.replay` 合并各自时间线。滚动和切换详情复用内存记录。回退和分叉只用主会话的有效历史下标 `raw_index`。
- 终端创建的子任务通过 `runtime.ChildRun.terminal` 继承输出目标。`runtime.Live.collect_child` 逐层移交带 `session_id` 的事件，主会话与子会话各自维护 Markdown 流，完成后释放。紧凑模式保留重试、文件变动统计和汇总回执。Ctrl-T 展开改动，Ctrl-O 展开完整过程。
- `flow.TerminalEvent` 直接传文本流、工具开始和超时、子会话、本地命令、后台 Shell、标题和建议。`Protocol` 保留落盘事件与旧协议回放。历史记录和实时输出共享渲染函数。
- `tui.Live` 保存当前模型、标题、运行状态和队列。主题、仓库、版本、技能和配置菜单在加载或变更时用展示补丁更新。
- `memory` 与 `skill_warnings` 均为 `{user:[str],project:[str]}`。技能用 `location` 分组。Ctrl-O 展开技能明细、冲突链、摘要和工具结果。
- `tui.Work` 保存执行状态、待处理事项和后台任务数量。原生提问用 `tui.ask` 传递 `Vec<flow.Question>`。历史回放保留当前状态。
- 主会话用量从原始 `AssistantMessage` 或回放 `UsageEvent` 逐步累加，上下文只取最新窗口。`status.usage` 仅用于缺少明细时的回退。子任务费用以后台任务 ID 或轮次时间覆盖旧快照。
- 更新会话 ID 后调用 `tui.tasks(mut ui, tasks: Vec<tui.Task>)`。列表、页脚、子任务活动共用这份数据。旧协议的 `tasks` 支持扁平 ID 和嵌套 `ref`，在 `task_view.blood` 转换。
- `tui.open_tasks(mut ui)` 打开任务浏览。每秒刷新选中任务。主循环用 `tui.task_output(mut ui, data: tui.TaskOutput)` 回传分页内容，按任务 ID、预览模式和偏移匹配。停止和发消息结果用 `tui.task_notice(mut ui, task_id, text)` 回传。界面查询不投递模型消息。
- 模型状态用 `model, model_label, provider_name, effort, speed, models`。展示层不接收凭证、未脱敏配置或请求头。

| 菜单输入 | 每行字段 |
| --- | --- |
| `models` | `selector, model_name, model_id, model_label, model_alias, provider_name, provider_label, current, disabled, effort, supported_efforts, default_effort, speed, supported_speeds` |
| `sessions` | `id, title, name, work_dir, preview, user_messages, updated_at, active` |
| `login_providers, logout_providers` | `provider, title`，由认证模块提供可显示的登录和清理项 |
| `providers` | `name, label, disabled, source, model_count` |
| `search_providers` | `name, enabled, has_api_key, model`，启用项按优先级在前 |
| `subagents` | `id, label, description, default_description, selector`，可选 `models` 限定范围。特殊 ID 为 `__compact__` 和 `__fast__` |

## 输出

- `Submit(tui.Submission)` 携带正文、图片路径、`follow_up` 和 `queued_edit`。`Dequeue` 携带原输入 `draft`，清空两队失败时用 `tui.prefill` 恢复。
- `--- split ---` 拆出多段正文时逐条返回，带图消息保持整条。第二段起携带 `continuation: true`，即使以 `!` 或 `！` 开头也按消息入队。
- `Respond(tui.Answer)` 按 `request_id` 回答。`reply` 区分拒绝、多题答案和配置选择。普通选项从 1 起，模型偏好携带独立的档位映射。
- 处理 `Interrupt` 前先读 `tui.can_retract(ui)`。撤回成功且状态已空闲时调用 `tui.retracted(mut ui, ui_history(c), text)`。有草稿、已有可见输出或继续排队时保留原输入。
- `Exit` 在读端断开时 `eof` 为真，主动 Ctrl-D 为假。`Command(tui.Command)` 按用途传参。只有 PTY 测试驱动把动作转成 JSON 日志。

| 命令 | 参数或字段 |
| --- | --- |
| `Model` | `CycleEffort` 切换强度，`Search` 打开筛选，`Select` 传选择器、强度、速度及保存偏好 |
| `Foreground` | `tui.Program` 区分配置、登录、退出登录。初次传 `args`，子进程结束后传 `exit_code`，成功时重新载入配置 |
| `Providers` | `disabled_by_name` 记录禁用状态。`search_provider_names` 为 `.None` 时保留顺序，`.Some([])` 时全部停用 |
| `Subagent` | `target` 指定角色，`selector` 选择模型或 `__default__`。兼容 `/subagent` |
| `Rewind, Fork` | `index, pivot_text`。`index` 为目标在主会话有效历史中的零起始下标，`-1` 选择整个会话 |
| `Tasks` | `Line` 保留手输参数。面板用 `Refresh, Output, Stop, Message`。预览从 0 读 16384 字节，分页按偏移读 4096 字节 |

## 影响使用的差异

- Python 通过 `klaude config` 编辑配置。Blood 另提供同一编辑器的 `/config` 命令。

## 已对照的主要交互

- Ctrl-R 选中后撤销能回到家庭 emoji 前的光标。长粘贴经 Esc 中断、SIGTERM 保存、重开后追加第二份粘贴，提交和历史重发的两份引用顺序一致。原版 Python 重启后会保留首个标记原文，Blood 可恢复仍存在的文件引用。
- `/model` 的精确名称和无匹配查询保留可编辑筛选。Esc 清筛选，再按一次关闭。Ctrl-L、Shift-Tab、强度、速度和 Ctrl-S 保存默认均有 PTY 用例。命令行 `-m` 仍独立解析。
- `/status` 对照两次 Bash 后的消息、工具和用量。三步、追加一轮、回退后页脚依次为 `3.7k/303`、`5.0k/404`、`3.7k/303`。回退后数值按保留的有效历史重算。
- `/context` 用同一三步任务复测，Python 与 Blood 各项用量相同。系统 544、工具 734、记忆 0、技能 47、消息 23 tokens，13 个工具明细逐项相同。
- `/tasks` 空面板和列表，运行中 Agent、Shell 的浏览、刷新、分页、消息及停止。重开会话后每个后台结果只显示一份紧凑回执，父子日志不变。同步运行两个 Finder 可分别看到流式文本和用量，父会话回合只唤醒一次。
- 子代理通过 Write 写入 Markdown 文件，紧凑回执显示工具数、文件名和增删行数。Ctrl-T 在对应回执下展开正文，重开会话后仍只显示一次。Markdown 文档预览默认取 15 行源码，Ctrl-T 或 Ctrl-O 可查看全文。
- `/btw`、`/recap` 有独立进度和结果。紧凑模式只折行思考流最后 1200 个字符，显示三行。Ctrl-O 展开全文并滚动。
- `/rewind` 和 `/fork-session` 的边界显示工具次数，Enter 或 Tab 确认。新旧两种回退摘要均可回放。快捷键 `?` 保留旧版编辑、导航、前缀三组，备用屏增加滚动和选择提示。
- 斜杠命令可在词中补全并保留参数，技能按名称、分词、`skill:` 前缀和说明排序。带引号目录补全后光标留在引号内。
- Ctrl-G 持有终端时，回环模型能完成任务并写入历史，回到 TUI 后显示结果。SIGTERM 可回收编辑器、清理临时文件并恢复原始终端设置。
- `/config` 直接启动编辑器。编辑时子代理交回结果、主会话继续请求模型，其他客户端可中断该请求。返回后显示回执。无效参数和编辑器异常退出分别报告 2 和 1。
- `/login` 和 `/logout` 保留原选择器。认证子命令仅接收已识别的服务商标识，凭证由终端无回显读取。等待输入时仍由原进程响应 `info`，SIGTERM 会回收认证进程并恢复终端。

## 旧版交互路径核对

`src/klaude_code/tui` 下 99 个 Python 文件按目录归组，含包入口。以下记录功能边界，未做逐文件等价认证。

| 原路径 | 文件数 | Blood 落点 | 尚需核对的行为 |
| --- | ---: | --- | --- |
| 顶层 | 13 | `state, transcript, screen, viewport, tasks` | 多子任务在不同模型完成顺序下的汇总 |
| `client` | 3 | 主循环的运行时适配 | 多客户端观测与操作拒绝 |
| `command` | 14 | `commands, providers, picker, tasks` | 真实浏览器 OAuth 登录 |
| `input` | 17 | `input, keys, editor, store, paste, completion, desktop` | 不同终端的输入法和键码 |
| `terminal` | 14 | `terminal, questions, picker, desktop` | 图形客户端像素、系统通知投递 |
| `components` | 17 | `blocks, metadata, screen, transcript` | 各工具产生的文件变动批次 |
| `components/rich` | 8 | `markdown, style` | 复杂 Markdown 与图表的精确排版 |
| `components/tools` | 13 | `tools, blocks` | 特殊工具的详情样式和超长结果 |

## 已验证

- macOS arm64，Blood 0.0.26。独立包 `scripts/blood-module tui` 113 项通过，含公共层，覆盖主子会话交错输入、任务快照、过期分页和刷新失败。`scripts/blood-module shell` 31 项通过。
- 本轮类型迁移复跑独立驱动，29 次 tmux 启动、2 组直接 PTY 均通过。任务列表迁移前后对照 20 帧，18 帧完全相同，2 帧仅旋转指示器不同。5 组动作日志相同。
- `TUI_CLI=/abs/path/to/klaude uv run --no-sync --offline python -B tests/blood/tui/check.py` 在临时 HOME、独立 tmux socket 运行 29 次驱动启动、25 次完整 CLI 启动和 3 组直接 PTY 输入。未设置 `TUI_CLI` 时只跑驱动和 2 组直接 PTY。可传 `TUI_DRIVER` 复用驱动二进制。
- 在 106 × 26 的 tmux 窗口往返浏览 5 家供应商的 13 个模型。25 帧中，输入框固定在第 3 行，标题固定在第 6 行。Rex 桌面端双向滚动能到达首尾，单击不切换模型。解压版实测滚动后按 Enter 切换，Esc 保留当前模型。
- Rex 桌面端实测拖选中文后按 ⌘C，隔离的 `pbcopy` 收到选中文字。解压版回看历史时复制成功，提示消失后恢复原屏。工作时无选区按 ⌘C 保留草稿，复制选区不打断模型。未写入个人剪贴板。
- macOS 对 `/dev/tty` 使用 `poll` 会收到 `POLLNVAL`。改用 `select` 检查标准输入后，`klaude </dev/tty` 无需按键即可显示首屏、处理 peer 请求及响应 SIGTERM。Rex 实测普通启动和重定向启动，Ctrl-G 进入编辑器及退出程序时，键盘协议和 `stty` 均恢复到启动前状态。
- 原版 `test_input_highlighter.py`、`test_key_bindings.py`、`test_prompt_toolkit_input.py`、`test_repl_paste_fold.py`、`test_runner_local.py` 按此顺序运行，331 项通过。单独调换顺序可能改变进程内粘贴编号，影响固定断言 `#1` 的用例。
- 核对进入前后标记、备用屏与鼠标模式、`stty -g`，覆盖正常退出、SIGTERM / SIGHUP / SIGINT、选模时 SIGTERM。终端流检查 OSC 52、777、Kitty 图形载荷和调试色值。完整 CLI 覆盖配置更新、假凭证登录与退出、空任务面板、长命令输出、中断和历史恢复。空会话移到隔离的测试回收目录，有草稿时保留。有历史的会话主动退出给出完整 ID 和短恢复命令，输入端断连省略提醒。
- 用 tmux 比对两版的实际 ANSI。浅色和深色下，欢迎、工作中及回复结束共 82 个取样位置，工具行与展开结果另测 40 个位置。Rex 核对浅色、深色和自动主题，三次退出均恢复终端。直接 PTY 覆盖备用屏和主屏，分段 OSC 11、运行中切换、固定主题和关闭着色均保留中文输入。
- 用隔离的旧版 Python CLI 和本地回环模拟模型对照欢迎页、两次 Bash、Markdown 流式输出与 Ctrl-O 重放。未连接云端模型，未读取个人会话或凭证。

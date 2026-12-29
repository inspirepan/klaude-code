# Headless 接入

1. 主线直接调用 `headless.cli(cmd, args, home, work_dir) -> u8`。args 不含命令名，home 和 work_dir 为绝对路径。
   - 覆盖 `run/ps/brief/output/wait/send/respond/unpause/dismiss/interrupt/stop/tasks`。本模块用 `headless.HeadCommand` 校验选项后显示帮助，`run` 保留专用帮助页，`tasks` 和子命令分别处理帮助。
   - 入口用 `provide { std.sys.Host, peer.KcHost }`。需要 Fs、Env、Clock、Process、Stdio、Signals、Tty、Poll、Random 和 KcHost。
   - 人读模型名称复用 config 的 `cfg.load`、`cfg.display_selector`、`cfg.model_id_label` 和 `cfg.model_info`。机器输出保留原始模型字段。
2. `run` 读取普通文件或管道。有提示词时等管道就绪最多 1 秒，读到 EOF 后用两个换行拼接。带 `--session` 直接复用 send，不启动进程。
   - 主线提供 `worker.spawn(home: str, payload: V) -> V`，V 为 `std.json.Value`。需要 Fs、Env、Process、Clock、Random、Stdio、KcHost。
   - payload 含 `prompt, work_dir, model, agent, name, group`，agent 默认 main。返回 `{session_id,name,status?}` 或 `{error}`。
   - `headless.wait_run(id, home, timeout, json) -> u8` 可供外部单独等待，负数无限等待。`run --wait` 和 `send --wait` 复用同一个轮询函数，保留各自回执。
3. `peer.query(home, op, params) -> V` 由 peer 提供。可选值缺省为 null，错误为 `{error,candidates?}`。
   - `list` 返回数组。参数为 `targets, group, dir_, states, limit, include_archived, include_children, include_history, include_model_source`。
   - `snapshot` 使用 `target, turns, transcript, include_model_source`。仅人读 ps 和 brief 请求模型来源。
   - `deliver` 使用 `target, text, sender, message_id, reply_to`，返回含 session_id 的回执。
   - `respond` 使用 `target, action, option, text`。`control` 使用 `target, action`。`interrupt`、`stop-children` 仅传 `target`。
   - `tasks` 使用 `target, request`。request 为完整 TaskRequest，后端按 wait_ms 阻塞，单次最多 300 秒。

## 验证

- `uv run pytest tests/blood/headless/compare.py -q` 在隔离目录编译 common、config、headless 与测试替身。可用 `KLAUDE_HEADLESS_PROBE` 指定已编译替身，`KLAUDE_HEADLESS_REAL` 指向链接真实 peer、session、`worker.spawn` 的 CLI 以追加联调。
- macOS arm64、Blood 0.0.26。临时副本 check、lint 通过。headless 原生及发布模式各通过 12 项。临时副本 `scripts/blood-module config headless mock` 共通过 34 项，含公共模块和配置。Python 原测试 59 项、含真实联调的差分测试 114 项通过。Ruff 和 ty 通过。
- 真实查询读取 Python 会话并连接使用 FakeLLM 的旧进程。实测消息入队、等待、控制、Shell 任务列表及输出、等待超时后继续运行、显式停止、进程退出后的 follow。真实 `worker.spawn` 启动临时 Blood worker，核对工作目录、参数与回执。完整程序另用回环模型验证原生 worker 的对话、工具和子任务，未调用在线模型。
- 比对 JSON 解析值、普通文本、stderr 和退出码。TTY 核对 80/100/120 列可见文本。Rich 重绘控制序列、多项拼写建议和多个多余位置参数的报错文字可能不同。

# Bash 与 ManageShell

## 会话持有任务，快照只存执行事实

1. 每个会话串行维护 `Vec<shell.Task>`。根入口提供 `std.sys.Host`、`std.sys.Threads.Live` 和 `shell.KcShell`。C 只负责工作线程持有的进程组信号。
2. `task.snapshot` 是与后台任务共用的 `shell.Snapshot`。状态用 `shell.Status`，只有 `.Running` 和 `.Stopping` 属于活动状态。
   - 只在磁盘和协议边界调用 `shell.snapshot(task)` 或 `shell.snapshot_wire(snapshot)`。沿用 Python 的 14 个字段和 Unix 秒。
   - 线程句柄、等待期限、中断、消费标记和所属 Agent 任务只留在内存。主循环负责补全 `call_id`、写快照和通知去重。
3. `shell.restore(raw, session_dir) -> Option<shell.Task>` 校验任务 ID 和会话，重建日志路径。调用方检查文件类型和文件名。
   - 无效记录返回 `.None`。原活动任务转 `.Lost`，调用方按 `recovered_active` 重新落盘。恢复不接管磁盘 PID，不重发完成通知。

## 两种入口共用工作线程

1. `shell.start(args, work_dir, session_dir)` 解码 Bash 工具参数。使用绝对目录、`/bin/bash -lc`、pipefail 和独立输出流。
   - 默认前台等待 10 秒，超时后原进程转后台。`wait_ms=0` 或 `run_in_background=true` 立即转后台。
   - 默认硬超时 30 分钟，显式 `timeout_ms=null` 不限时。启动失败返回任务 ID 为空的 `.Failed`，直接取结果。
2. `shell.start_local(command, work_dir, session_dir)` 专供终端 `!`。使用用户的交互登录 shell，关闭作业控制，合并 stderr，始终在前台等待。
3. 两者继承导出的 UTF-8 环境变量，移除 `OSC7577_TOKEN`，覆盖分页器、编辑器和终端设置。只有 Bash 工具强制设置 `KLAUDE_SESSION_ID` 和 `PYTHONUNBUFFERED`。
   - 命令能读取导出的密钥，Bash 受 `BASH_ENV` 影响。快照不保存环境，仍记录命令，输出另存日志。
   - 两种入口都经 `shell.rejection` 检查裸 `rm`、`trash` 的路径。

## 主循环轮询至终态，再清理日志

1. `task.poll()` 在终态返回 true。前台等待时 `shell.tool_result(task)` 为 `.None`，首次转后台或完成时交付 `.Some(reply)`。成功任务调用一次 `shell.track`。
   - 普通非零退出保留 `success` 与 `ui_extra.exit_code`。超时、停止或管理失败返回 `error`，前台中断返回 `aborted`。
   - `shell.command(args)` 解析 ManageShell，`cmd.advance(mut tasks, interrupt)` 只操作本会话后台任务。返回 `.None` 时下轮继续。打断等待保留进程。
2. `shell.Task.cancel` 仅中断前台，`shell.Task.stop` 主动停止，退出时重复 `shell.close` 至全部回收。中断读取最多等待 40 ms。进程组先收 TERM，1 秒后仍存活再收 KILL。自行脱离组的后代不接收信号。
3. `shell.Task.output` 返回 `shell.Read.Page(shell.OutputPage)` 或 `.Error(str)`，输出在协议边界编码。按日志字节偏移读 1–1048576 字节，补全跨页 UTF-8 字符。
4. 每会话最多 16 个活动任务。Bash 原始流合计与合并日志各限 16 MiB，本地命令各限 200 MiB。超长前台结果保全至 `tool_outputs`。
5. 结果消费或取消后调用 `shell.release`。`shell.prune` 保留最近 64 个完成项，跳过活动任务和未消费的前台结果。部分失败时也要将 `shell.Prune.expired` 逐条落盘，并报告 `error`。

## 本轮验证

- macOS、Blood 0.0.26、临时 HOME，`BLOOD_OFFLINE=1 scripts/blood-module shell` 检查通过，原生测试 38/38，含 1 项 common。
- 覆盖真实命令、登录环境、前后台交接、取消回收、磁盘往返、伪造句柄、UTF-8 分页和清理重试。整包调度与跨语言验证由主线执行。

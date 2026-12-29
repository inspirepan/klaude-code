# 后台任务接入

任务模块依赖 `common` 和 `files`。进程、子会话和唤醒时机归 `runtime` 管理。

## 每个会话只维护一组任务记录

1. 持有会话锁后调用一次 `tasks.load(dir, owner, true)?`，返回 `Vec<tasks.Record>`。默认只加载 Agent，第三参为 true 时也加载 Shell。
   - 中断的 Agent 转为 `.Lost` 并写回。待停止的 Agent 保留 `expected_stop`，不会唤醒父会话。
   - 跳过损坏、越权或软链接记录。目录读取和快照写入失败返回 `std.sys.IoError`。
2. `tasks.Ref` 标识任务归属，`tasks.Status` 区分八种状态。`tasks.prepare(owner, description, agent_type, batch)` 接收 `tasks.Batch`，分配失败返回 `.None`。
   - 先用 `tasks.save(dir, task)?` 保存 `.Queued`，再调用 `tasks.started(mut task, child_id, operation_id)`。启动回执用 `tasks.agent_result(task)`。
   - `tasks.tool_start`、`tasks.tool_end` 和 `tasks.ActivityEvent` 只传进度和有长度限制的工具摘要。`tasks.apply_activity` 在内存更新进度，活动信息不落盘。
3. `tasks.Record.stop` 标记 `.Stopping`。`tasks.stops` 返回可执行取消的 `Vec<tasks.Ref>`。`tasks.finish(mut task, status, result)` 仅写一次终态。真实完成优先于迟到的取消请求。
4. `tasks.record_shell(mut tasks, snapshot)` 接收共享的 `shell.Snapshot`，只处理后台进程。返回 `.Some(i)` 时保存 `tasks[i]`，刷新保留已读、已通知和过期状态。
5. `codec.blood` 保持 Python 的快照字段和旧版 `delivered` 读取方式。快照预览隐藏原文和已读区间。终端用 `tasks.preview_text(task)` 取前 600 字符，已裁剪的记录从摘要读取。任务结果保留原始模型元数据和文件变更载荷。

## Agent 启动与复用

1. 同一步的 Agent 调用组成一批。批次 ID 用 `response_id`，缺省为 `tool-step:<首个 Agent 的 call_id>`。子模型保存配置原名。
2. `fork_context` 保留最后一条助手消息之前的有效历史。没有助手消息时全部保留。子任务只向父会话合并新增文件变更。
3. `tasks.checkout(home, work_dir, task.reference)` 返回 `tasks.Checkout`，失败抛出 `tasks.CheckoutError`。子会话在 `work_dir` 执行。
   - 先停子 Shell，再调用 `tasks.checkout_finish(checkout)`。HEAD 未变且没有修改、未跟踪文件或忽略文件时移除工作区并返回 `.None`。其余情况保留 `tasks.Worktree` 诊断。
4. 后续任务复用同一父会话、同目录、空闲的子会话及其权限和锁。重新分配任务和操作 ID。冷启动从创建记录找目录，已清理的工作区直接报错。
5. 普通子会话回复后立即报送，后台 Bash 可继续。`shell.Task.agent_task` 只在内存标识所属任务，取消后续任务只等对应进程退出。
6. `live.stop_branch(root, false)` 停直接子会话输入和运行中的 Agent，保留父会话及已分离的 Shell。全量停止和 ACP 取消处理整棵树，含已空闲的子会话。

## 父会话处理子会话的提问

1. `run` 的主会话和子会话都禁用交互。终端恢复时清除 `unattended`，`general-purpose` 可再用 `AskUserQuestion`。ACP 另按客户端表单能力决定。
2. `live.tree_status(i)` 按注册顺序合并在线会话的请求。等待子任务时父级状态为 `needs_you / waiting_agents`，空闲后子会话独立提问时为 `needs_you / none`。
3. 终端与 `brief` 展示同一请求。命令行 `respond` 默认答第一张，进程间接口可指定请求 ID。ACP 请求只接受原客户端答复。
4. 拒答保留成功的工具记录，本轮记 `interrupted / input_cancelled`，子任务转为 `.Stopped`，不唤醒父会话。停止子会话记 `user_interrupt`。
5. 只有整批输入都来自其他 Agent 时才计入连续三轮限制。外部 `send` 不计数，可与已排队的 Agent 消息合并执行。

## ManageTasks、headless 和终端共用任务命令

1. 外部请求经 `tasks.parse(args)` 转为 `tasks.Command`，无效参数抛出 `tasks.ParseError`。内部调用直接构造命令。
2. `tasks.manage(mut tasks, owner, command, elapsed_ms, interrupted, shell_page)` 返回 `tasks.Action`。
   - `.Wait` 保留请求与起始时间。`wait` 达到时限或收到新输入时返回当前状态。`stop` 等终态。
   - `.Send(tasks.Send)` 由运行时派发。运行中按原文追加输入，已结束时复用子会话启动新任务。完成后调用 `tasks.sent`。
   - `.Shell(tasks.Page)` 请求读取指定字节范围。把 `shell.Task.output` 返回的 `shell.Read` 作为第六参的 `.Some` 再次调用。
   - `.Reply(tasks.Response)` 和 `.Error(str)` 才能对外发送。headless 用 `tasks.wire`，模型工具用 `tasks.tool_result`。分页回执只落历史。

## 历史落盘后确认投递

1. `tasks.pending_agent` 取首个待投递 Agent 的 `delivery_id`。重启恢复的结果等显式恢复。Shell 等下一轮，停止或过期不投递，失败和超时可报送。
2. `tasks.account` 按 `background_task_ids` 归并文件变更，按已落盘历史补缺少的 `TaskMetadataItem`。两侧独立重试均不会重复记账。
3. `tasks.reconcile` 返回有变化的记录下标，逐条保存。遍历 `tasks.pending_indices` 返回的下标，先用 `tasks.delivery_error` 检测 ID 冲突。
4. `tasks.report` 返回 `.Skip`、`.Message(UserMessage)` 或 `.Shell(tasks.Page)`。Shell 首次读取从 0 开始，最多 6000 字节。`tasks.shell_report` 遇到读取失败时标记过期并返回 JSON null。
5. 以 `task-result:<id>` 和 `source=task_completion` 写入消息后再次确认并持久化。1500 字符内直接确认完整结果。长结果只确认通知，UTF-8 字节区间完整覆盖原文后才确认已读。

## 本轮验证

- `BLOOD_OFFLINE=1 scripts/blood-module tasks files` 检查通过，51 项原生测试通过，含 common 和 files。
- `tests/blood/tasks/test_tasks_interop.py` 离线运行 26 项通过，覆盖 Python 双向读写、活动摘要、分页、真实 Shell 日志和 Git 工作区。
- `live.blood` 已接入类型化接口。整包调度和子会话交互由主线验证。

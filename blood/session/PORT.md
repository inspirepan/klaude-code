# 会话迁移

## 磁盘和历史

1. `sessions.dir(home, work_dir, id)` 使用主目录和已解析的工作目录。`sessions.restore` 读取旧版元数据和队列。元数据时间用 Unix 秒，消息时间用 `kc.iso()`。
2. `sessions.events(dir)` 保留物理行，坏行和未知类型为 `.Null`。`sessions.scan` 记录行状态。`sessions.history` 返回有效记录，`sessions.messages` 生成模型消息，压缩和缺失工具结果的修补只作用于模型视图。
3. `sessions.replay` 按时间交织父子会话。`raw_index` 是有效历史下标，`line_index` 是物理行号，均从零开始。`sessions.fork` 以有效下标为不包含的上界，负数复制全部。撤回标记指向物理行，原输入仍参与去重。
4. `sessions.list` 只读元数据。`sessions.resolve` 依次匹配完整 ID、名称和忽略大小写的 ID 前缀。`sessions.snapshot_live` 可选 `.Summary` 或 `.Turns(n)`，负数取全文，零取最后一条助手答复，正数取最后几轮。离线快照把遗留活动轮标为 `process_exit`。

## 调度和写入

1. `sessions.append` 和 `sessions.append_many` 修复未完成尾行再追加。`sessions.input_index` 按输入及任务 ID 去重。`sessions.refresh` 重算摘要和数量。`sessions.save` 原子替换元数据，失败返回 `std.sys.IoError`。延迟写入和条件更新辅助函数仅供兼容测试。
2. `sessions.acquire(home, id)?` 返回持锁的线性文件描述符。多会话使用 `sessions.new_locks()`、`sessions.lock(mut locks, home, id)` 和 `sessions.unlock(mut locks, id)`。退出时 `sessions.unlock_all(move locks)`。
3. `sessions.recover_inputs` 移除已确认的队首。中途退出的任务重启后等待 `unpause`，由 `sessions.resume_queued` 恢复。`sessions.sync_inputs` 在完成前保留回执。只有 `flow.TurnOrigin.Queue` 和 `.AgentPeer` 更新 `completed_input_id`。
4. 引导消息和任务报告优先。当前答复结束后每次注入一条追问，共用同一轮。终端 Ctrl-C 保留追问到下一次答复，后台 `interrupt` 清空排队输入。恢复时从历史重算最近用量。
5. 终端、ACP 和跨进程请求共用 `runtime.Chat.commit_input`。入队、取回编辑、恢复、清除错误和取消先保存再确认。失败时保留原请求和草稿，恢复成功时立即调度已有任务报告。
6. `/stop` 和进程停止命令共用 `runtime.Live.stop_session`。停止前检查相关会话和任务快照能否写入。自动生成的标题保存失败时只提示一次，后续正常保存时再写。模型结果实际追加失败仍停止任务并记入日志。

## 退出和兼容差异

1. 终端 `/exit`、Ctrl-D、连续两次 Ctrl-C 在有用户输入时显示 `Session ID` 和 `Resume with`，无 `Bye!`。恢复前缀只比较当前项目。旧版 CLI 拒绝 `--no-alt-screen`，Blood 接受。
2. Python 实测保留了含空任务目录的新会话。Blood 主动退出时仅尝试回收本次创建的空会话。重新加锁核对身份、创建时间、目录和草稿后调用 `trash` 或 `gio trash`。有额外目录、草稿或历史时保留。
3. 仅父会话目录只读时，Python 实测接受 `respond` 和 `stop --children`，并在 `dismiss` 保存失败前清除内存错误。Blood 会拒绝这些操作，保留表单、活动请求和错误供重试。写入检查无法保证后续写入期间权限或空间不变。
4. 旧记录的非有限缓存命中率转为 Python 可读取的字符串。未逐字段复刻全部 Pydantic 校验。原生会话与进程测试已在 Linux arm64 通过。

## 验证

1. macOS arm64、Blood 0.0.26、隔离 HOME、回环模型。`scripts/blood-build --offline --release` 构建成功。`scripts/blood-module session flow` 通过 20 项，精简探针包 `blood test --offline --release --guard` 通过 14 项。
2. `uv run pytest tests/session tests/app/test_session_index.py tests/blood/session tests/blood/peer -q` 通过 246 项，含 288 种状态组合、双向读写、崩溃重启、终端撤回、追问、只读故障及恢复。测试脚本通过 Ruff 和 ty。
3. `uv run pytest tests/blood/process/compare.py -q` 通过 17 项，`tests/blood/tasks/` 的任务存取、生命周期和父子问答通过 54 项，`node --test tests/blood/acp/*.test.mjs` 通过 25 项。分别用 `KLAUDE_PROCESS_BINARY` 和 `KLAUDE_BIN` 指定发布版二进制。
4. 整包副本 `blood build --frozen --release` 构建成功。`blood test --frozen --engine native` 通过 447 项。`blood lint --frozen` 通过，会话和轮次模块无诊断。

## 合成会话计时

1. 单会话 10,000 行，用户和助手交替，短文本含中文。事件约 1.88 MB，元数据约 175 KB。两版 `ps --history`、`brief` 和 `output --transcript` 返回相同 JSON。
2. 下表为预热后的中位毫秒。进程内测 5 次，CLI 测 3 次并计入启动开销。1,000 会话列表另加 999 个只有元数据的会话，不读取用户历史。

| 操作 | Blood release | Python |
| --- | ---: | ---: |
| 恢复历史 | 4.7 | 80.1 |
| 生成模型消息 | 3.6 | 4.4 |
| 回放 35,000 个事件 | 15.4 | 191.5 |
| 重建 1,000 会话索引 | 97.2 | 381.7 |
| 单会话 CLI `ps --history` | 13.1 | 254.7 |
| 单会话 CLI `brief` | 20.3 | 401.7 |
| 单会话 CLI `output --transcript` | 23.8 | 312.6 |

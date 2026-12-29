# 文件工具接线与验证

1. `namespace files`。下文 V 为 `std.json.Value`。运行时只依赖 common 和 Blood 0.0.26 的 diff、image、pdf 包。
2. 主线按会话串行调用，传绝对 `work_dir`。相对路径只从该目录解析。参数为 JSON 对象，`apply_patch` 也接受原始补丁字符串。
3. 以下工具入口需要 `std.sys.Fs, std.sys.Env, std.sys.Random`，返回 `ToolResultMessage.data`，主线补 `call_id` 和时间。
   - `files.call_session(name, args, work_dir, session_id, mut tracker, mut summary) -> V` 支持 Read、Write、Edit 和 apply_patch。初始 tracker 用 `json.obj([])`，summary 用 `files.empty_summary()`。跨调用保留两者，兼容按绝对路径索引的 FileStatus。
   - 无会话的差分驱动使用模块内的 `file_call`，按临时会话 ID 保存图片快照。
   - `files.prepare_look_at(args, work_dir, session_id) -> V` 校验、裁剪并冻结图片。成功后把 `parts[0]` 和问题发给视觉模型，最终结果只返回 `output_text` 中的区域说明和模型答案。模型选择、网络和超时由主线处理。
4. 辅助入口
   - `files.freeze_input` 在发送前将用户选择的本地图片写入会话快照。后续同名文件的改动不会改变旧消息。
   - `files.changes_since(before, after) -> Vec<V>` 返回按路径排列的任务增量，`files.merge_changes(mut summary, changes)` 合并增量。
   - `files.offload(output, name, log, limits) -> Option<files.Excerpt>`。短文本和 Read 不截断。FileLog 提供工作目录、会话标识与已有日志路径。Bash 已自行保存日志，跳过此处。
   - `outputs.Limits` 和 `outputs.clip` 与 Shell 共用。流式字节窗口由 Shell 从完整日志按偏移读取。`outputs.prune(directory, now_seconds)` 清理超过七天的临时日志和 WebFetch 文件。
   - `files.write_snapshot(directory, task_id, payload)` 需要 Fs，失败抛 IoError。目录须已存在，原子替换并同步文件和目录。

## 补丁按原始路径分组

- 同一源路径的片段先在内存校验，任一失败整组跳过。其他组仍可成功，结果列出已应用和失败的路径。
- 写盘失败立即停止，返回 error，仅统计已落盘的变更。移动写入目标后删源失败时单列目标文件。
- 已确认的安全例外为同路径移动。原版会误删结果，Blood 按更新处理，写入后也检查文件身份，覆盖相对别名、符号链接、大小写和 Unicode 别名。独立硬链接仍正常移动。

## 本机离线实测

- `scripts/blood-module files` 通过 32 项，含 1 项 common。在临时包执行原生 `--release` 和 `--asan` 均通过 32 项。三项属性测试各通过 3,000 个种子。
- `uv run --offline --no-sync python tests/blood/files/check.py` 在独立临时目录构建并调用 Blood 驱动。Python 只作测试参照。普通用户下通过 107 次工具调用和 1,140 组完整 diff 对照，另验证跨进程恢复、变更检测、只读目录、移动别名、图片快照失败、32 MiB 文本分页与哈希、日志留存。root 会跳过依赖权限拒绝的用例。
- 临时扩展对照中另有 2,930 组 diff 全部一致。301 组补丁及异常参数组合中 21 组有差异，均涉及同路径移动。原版相关 pytest 通过 121 项，静态检查 Ruff、ty 通过。

## 验证边界

- 主程序已用本地模型测试文件读写、工具调度、图片显示指令和图文请求。未调用云端视觉模型。
- 文本 Read 按 64 KiB 分块扫描。Edit 和 Write 覆盖已有文件按原版限制为 1 GiB，编辑、补丁和 diff 会持有完整内容。写入使用同目录临时文件替换，保留普通权限位，要求父目录可写。inode 会变化，其他硬链接、所有者、ACL 和扩展属性可能与原版原地写入不同。
- 图片校验实际格式、像素、尺寸、MIME 和快照哈希。灰度透明小 PNG 已逐字节核对。原生重编码与 Pillow 的字节、EXIF 方向和动画处理可能不同，单帧上限 67,108,864 像素。
- PDF 由原生包解析，文件上限 512 MiB。已测分页、空白页和损坏输入，复杂排版及错误文案可能与 pdfplumber 不同。路径的 NFC/NFD 等价匹配依赖文件系统。

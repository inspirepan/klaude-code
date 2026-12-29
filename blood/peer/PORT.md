# 进程间 peer 接入

`V` 表示 `std.json.Value`。入口 `provide { std.sys.Host, peer.KcHost }`。依赖 common、session。仅本目录声明 `peer.KcHost`，manifest 需链接 `peer/posix.c` 并允许 `kc_peer_*`。

| 接口 | needs，标准库服务省略 std.sys 前缀 |
| --- | --- |
| `peer.start` | Fs、Process、Random、KcHost |
| `peer.refresh` | Fs |
| `peer.close` | Fs、KcHost |
| `peer.poll`、`peer.locate`、`peer.list`、`peer.send` | Fs、Clock、Process、Random、KcHost |
| `peer.reply`、`peer.wait` | Clock、KcHost |
| `peer.query` | Fs、Env、Clock、Process、Random、KcHost |
| `peer.spawn`、`peer.spawn_exited` | KcHost |

## 主循环持有一个 `peer.Server`

1. `peer.start(home: str) -> peer.Server`，检查 `server.error`。home 是绝对 HOME。成功后用 `defer peer.close(mut server)` 关闭连接并移除注册记录及 socket。
2. `peer.refresh(mut server, sessions: Vec<V>)` 在运行时会话或状态变化后调用。发布失败写入 `server.error`。
   - 每项为 `{session_id,name,state,description,work_dir,parent_session_id}`。可用 id 代替 session_id，description 缺省时取 sub_agent_state.sub_agent_desc 或 title。
   - parent_session_id 只在进程内使用。注册目录为 `~/.klaude/run/peers/`，socket 目录按 Python 的 UID 和 HOME 摘要生成。目录 0700，注册文件及 socket 0600。
3. `peer.poll(mut server) -> V` 单次非阻塞。无业务请求返回 null，否则返回 `{"handle":1,"request":{"method":"snapshot","session_id":"abc"}}`。空闲时用 `peer.wait(server, timeout_ms: u64, stdin: bool = false)` 替代固定休眠，socket 就绪或到期即返回。终端另外监听标准输入，外部编辑器接管时关闭这项监听。
   - info、认证、反向验证、错误封装由 peer 处理。request 沿用 Python 字段，移除 token 和 origin。无来源证明的 deliver 清空 sender_session_id，跨进程消息不能自称父会话。
   - 主线负责分发、去重和实际执行。可暂存 handle 异步处理 tasks 等请求，同时继续 poll。
4. `peer.reply(mut server, handle: u64, result: V)` 传原始结果或 `{error:"..."}`。大回复未写完时由后续 poll 续写。关机前可置 `server.accepting_input = false`，只接受 info 和 snapshot。
5. `peer.locate(home: str, id: str) -> bool` 在会话租约冲突时尝试定位原进程，预算 500 毫秒。返回值只表示原端点是否完成定位。

## 查询与工具

1. `peer.query(home: str, op: str, params: V) -> V` 实现 headless 约定的 list、snapshot、deliver、respond、control、interrupt、stop-children 和 tasks。失败返回 `{error,candidates?}`。
   - 先探测远端 info，用 `sessions.list` 和 `sessions.resolve` 定位。列表按状态优先级与更新时间排序。离线只读历史，投递和控制要求在线。
   - 每次连接一行 JSON，64 MiB 上限。一般回包限时 35 秒，tasks 至少等待 wait_ms 加 15 秒。
2. `peer.list(mut server, sender: str) -> V` 返回 PeerInfo 数组或错误。sender 取运行时会话 ID，允许同工作目录的其他会话及本进程直属父子。
3. `peer.send(mut server, sender: str, target: str, body: str, reply_to: V = .Null) -> V` 返回远端 PeerReceipt、错误或 `{local:true,message:PeerMessage}`。本地由主线直接投递。远端同步等待期间会处理反向 info，其他业务请求留待主循环处理。

## 分离进程

1. `peer.spawn(exe, options) -> i64` 的 `peer.SpawnOptions` 含 `input`、`log` 和 `cwd`。所有路径均为绝对路径。在独立会话执行 `exe __worker input`，stdin 接 /dev/null，stdout 和 stderr 共用独占创建的 0600 日志，清除 OSC7577_TOKEN 及多余文件描述符。成功返回 PID，失败返回负 errno。
2. `peer.spawn_exited(pid: i64) -> bool` 非阻塞检查并回收已退出的子进程。主线处理 payload、ready 和启动超时。

## 已验证与边界

- `scripts/blood-module session peer` 通过 18 项，含 common 和 session。隔离 HOME 执行 `uv run pytest tests/blood/peer -q`，开发、发布和 AddressSanitizer 构建各通过 11 项。
- 覆盖 Python 双向互通、Blood 进程互发、身份与范围校验、分包、64 MiB 边界、延迟回复、离线对照和分离启动。
- 链接真实 headless、`worker.spawn`、peer 和 session，headless 对照测试通过 114 项。临时 Blood worker 验证启动回执、在线收发、停止清理、离线回读和启动早退。
- 通过 Python LocalRuntimeClient 验证真实调度和去重，模型使用测试替身。完整 CLI 另测父子会话、在线发送、暂停与停止。
- macOS arm64 与 Debian 13 arm64 均已跑通原生进程测试。Linux 分支使用 glibc 的 posix_spawn 扩展。

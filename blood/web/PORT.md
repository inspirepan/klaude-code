# Web 只读历史

1. 主入口调用 `web.cli(args: Vec<str>, home: str) -> u8`，参数去掉 `web`，`home` 为绝对主目录。
   - `std.sys.Host` 提供 `Net, Poll, Process, Fs, Env, Clock, Stdio`。不需要 Web 专用 FFI 或 Python，不启动 Agent Runtime 或守护进程。
   - 只监听 `127.0.0.1`，默认 8765。`--port 0` 输出实际端口。`--no-open` 跳过启动浏览器。
   - `kc.asset_root()/server/web` 读取原前端。安装时 `KLAUDE_ASSETS` 指向等价于 `src/klaude_code` 的资源根目录，需一同打包配置及提示词资源。
2. 依赖 `common, session, prompts, config, files` 和官方 `http` 包。
   - 静态文件沿用原有 19 种扩展名，复用 `std.mime.from_extension`，保留 ICO 类型和文本编码，其余返回 `application/octet-stream`。会话图片限 PNG、JPEG、GIF、WebP。
   - `http.format_date` 格式化修改时间，`http.reason` 提供通用状态短语。421、422 沿用原文。
   - `sessions.events` 已调用 `sessions.valid_entry`。状态、物理行、轮次、步骤分别复用 `sessions.persisted_status`、`sessions.scan`、`sessions.ordinals`。Web 只缓存公开摘要和当前会话的历史。
   - `prompts.system_prompt`、`prompts.configured_tools` 重建系统上下文，按会话缓存 30 秒。模型字段与历史请求选项按公开字段筛选。浏览器参数复用同包 `cfg.editor_words`，不经 shell。
   - 7 条业务接口、3 条静态路由、4 条文档路由。文档是旧服务生成的静态内容，迁移期可用 `uv run python tests/blood/web/export_docs.py` 刷新。
3. 实测使用 macOS arm64、Blood 0.0.26、临时 HOME 和模拟凭证。
   - Web 与上述 5 个内部模块联测 96 项通过。Web 7 项 dev、release、ASan 测试通过，Web lint 无告警。
   - 完整 CLI 的 dev、release 构建均通过下方检查。替换官方函数前后，187 次回环请求的完整 HTTP 响应逐字节一致。
   - `node tests/blood/web/check.mjs /path/to/klaude` 需要 Node 22.18+ 和已构建的前端。真实 TCP 通过原前端 API、轮询合并、轨迹布局，87 个静态文件逐字节一致。覆盖图片上限、范围、慢连接、域名、路径、凭证、端口冲突、模拟浏览器和缺包提示。
   - 旧版 API 用例 41 个、76 次请求及 36 条列表摘要对齐。同更新时间按 ID 配对，目录枚举顺序可不同。另 3 个依赖 Python 常量替换的文件用例用原生实际边界覆盖。
   - 原版 Session 分批写入 14 条记录，26 次动态请求一致。15 组模型、角色和运行模式的 31 次请求一致。
   - 另与 Uvicorn 对照 141 次 HTTP 响应，比较状态、正文和业务头，忽略连接头、服务端标识、日期、等价的 Allow 顺序。
   - 本地 release 合成 1,000 个会话，当前历史 12,000 行、22.9 MiB。空轮询 10 次中位数 0.2 ms，追加一行后读尾部 5 次中位数 23.8 ms，500 条列表热读 5 次中位数 6.7 ms。
4. 联调边界
   - 每次 HTTP 响应后关闭连接。分离的多段范围按标准 multipart 返回完整内容，旧服务在本机实测会提前断开。
   - 旧日志沿用共享解码器，不为缺少时间或请求 ID 的手写行生成新值。历史中的用户原文和工具输出保持原样。
   - 原生安装包在 macOS arm64、Linux arm64 与仿真 x86-64 上通过资源校验。未检查真实浏览器窗口。

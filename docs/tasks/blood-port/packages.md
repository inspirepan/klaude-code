# Blood 官方包复用

1. 锁定 [anomalyco/blood v0.0.26](https://github.com/anomalyco/blood/tree/v0.0.26/pkg)。源码有 91 个顶层包，计入子包共 122 份包清单。
2. [运行清单](../../../blood/package.blood) 直接使用 17 个官方包，另用 `verify` 和 `vt` 做测试。[锁文件](../../../blood/package.lock) 含 6 个传递依赖，共 25 个包。
3. [原 Python 清单](../../../pyproject.toml) 有 22 个运行依赖。下表按职责列出落点，功能覆盖以实测为准。

## 已经复用的部分

| Python 依赖或原功能 | Blood 实现 |
|---|---|
| prompt-toolkit、Rich | `terminal.InputStream`、`ansi`、`syntax`、`fuzzy`，Klaude 管编辑、屏幕和历史 |
| markdown-it-py、图表 | `md`、`mermaid`，无法渲染时显示源文 |
| Pillow、PDF、diff-match-patch | `image`、`pdf`、`diff` |
| PyYAML、Typer、filelock、Pydantic | `yaml`、`cli.Command`、系统文件锁、Blood 类型与 `std.json` 边界校验 |
| trafilatura、readability-lxml、chardet | `html`、`regex`、字符集检测，部分编码调用系统 iconv |
| FastAPI、Uvicorn | `http`、`std.mime`、`std.url`，只读历史服务沿用 Web 前端 |
| httpx、httpx2、socksio、websockets、zstandard | `http.WsClient`、`std.compress`、系统 libcurl 与流处理 |
| anthropic[bedrock]、google-genai、openai | 提供方请求和流事件适配，复用 `std.json`、`std.crypto`、`time` |
| ACP、MCP、升级、调试 | `jsonrpc`、`semver`、`log.File`，标识符用 `std.Uuid` |

## 需保留的行为

1. [tui](https://github.com/anomalyco/blood/blob/v0.0.26/pkg/tui/README.md) 支持控件、保留式渲染和自定义事件循环。Klaude 复用底层 [terminal](https://github.com/anomalyco/blood/blob/v0.0.26/pkg/terminal/README.md)。`runtime.Live.tick` 统一处理输入、网络、子任务和审批，按模式选择备用屏局部刷新或主屏滚动历史。原生测试用 [vt](https://github.com/anomalyco/blood/blob/v0.0.26/pkg/vt/README.md) 执行输出序列，验证屏幕、光标和滚动历史。
2. [mcp](https://github.com/anomalyco/blood/blob/v0.0.26/pkg/mcp/README.md) 面向服务端。Klaude 只作 T3 注入的 stdio 工具客户端。未传入服务时，直接使用内置工具。ACP 和 MCP 共享 JSON-RPC 层。
3. [http](https://github.com/anomalyco/blood/blob/v0.0.26/pkg/http/README.md) 提供地址和报文工具。保留系统 TLS、非阻塞传输和模型逐行解码。官方 SSE 对大行、相邻 data 行、NDJSON 的解析不同。Cookie、Range 和静态文件路径按原行为单测。
4. `git` 的只读接口无法创建工作树。`walk` 遍历与 Git 已跟踪文件及忽略规则有区别。`config` 不解析现有 YAML。`cache` 的 LRU 与现有检索 FIFO 淘汰顺序不同。
5. `pty` 面向交互式子进程。Bash 需要独立保存标准输出、标准错误及合并日志，并支持后台取消。平台接线集中在各自的 C 文件中。
6. [watch](https://github.com/anomalyco/blood/blob/v0.0.26/pkg/watch/README.md) 可观察目录。配置和登录凭证只有两个文件，现有轮询对比修改时间与长度，同时识别本进程的保存。
7. 升级保留系统 `tar`。在 macOS arm64 上，使用 [tar](https://github.com/anomalyco/blood/blob/v0.0.26/pkg/tar/README.md) 和 `gzip.Decoder` 解压 2.44.0 发布包，预热后 5 次中位数从 98.56 ms 降至 42.15 ms。补齐目录权限后多 64 行、完整程序多 115,745 字节，路径规范化仍有差异。

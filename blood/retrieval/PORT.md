# WebSearch 与 WebFetch 接线

## 主循环只持有内存任务

1. 统一使用 `namespace retrieval`。下文 `V` 表示 `std.json.Value`，所有入口均无 `fails`。
2. 根入口提供 `std.sys.Host, std.sys.Threads.Live, retrieval.Cache.Memory`。每个进程只初始化一次缓存。工作线程需要无状态的 `Fs, Process, Clock, Random, Dns` 层。`Env` 只在调用线程读取。
3. `retrieval.start(name, args, config, home) -> retrieval.Task` 接收 WebSearch 或 WebFetch 的已解析参数和 `cfg.load(home)` 配置。任务持有线程句柄或立即可读的结果，勿持久化任务或配置。
4. 每轮调用 `retrieval.poll(mut task)`，仅需 `std.sys.Clock`。返回 true 后用 `task.result()` 取工具回执。主线补全 `call_id` 和 `tool_name`。
5. 中断或退出时调用 `retrieval.cancel(task)`，无需服务。**保留任务并继续轮询到完成**，让主线回收线程。已单独记录中断结果时丢弃回收结果。正在等待 curl 或重试时每 50 ms 检查取消，系统 DNS 和解码阶段需等当前操作结束。
6. 截断前调用 `retrieval.output_path(result: V) -> str`，仅需 `std.sys.Fs`。返回仍存在的完整文本路径，其余情况返回空串。原文已包安全标记，交给 `files.offload` 复用。PDF 按原工具提示交给 Read。
7. 主程序通过 `std.sys.Thread.spawn` 异步调用。私有同步入口 `retrieval_call(name, args, config, home) -> V` 供模块测试和差分驱动使用。

## 运行行为

- 搜索严格按 `web_search.providers` 顺序，缺密钥跳过，失败回退。内置顺序为 Parallel、Exa、Brave、DeepSeek、OpenAI。默认 10 条，限制 1–20 条。OpenAI 超时 60 秒，其他 30 秒。搜索不跟随重定向。
- 抓取每跳校验主机和 DNS，绑定校验过的 IP，最多 10 次跳转。每次尝试使用独立 Cookie 容器。单跳 30 秒，超时及 500/502/503/504 最多重试两次，间隔 1 秒和 2 秒。读取至 5 MiB 加 1 字节，解压后至多保留 5 MiB。
- 文本结果和搜索结果共享 100 项、900 秒的 FIFO 缓存。PDF 原字节保存，不入缓存。文件按 URL 摘要和随机后缀命名，以 `0600` 创建。沿用 `/tmp/klaude-webfetch-*` 和七天清理规则。
- 运行时只用 Blood、系统 `/usr/bin/curl` 和部分字符集所需的 `/usr/bin/iconv`。curl 参数固定为 `-q --config -`。请求地址、密钥、Cookie 和请求体经标准输入传入，禁用子进程错误输出，不继承用户环境或代理。iconv 仅接受白名单编码名，正文走标准输入。

## Blood 0.0.26 官方库取舍

- `http.parse_ip` 解析字面量和 DNS 答案。`http.is_private` 处理 IPv4 通用范围，按 Python 放行共享地址、组播、旧 6to4 中继及两个任播地址。IPv6 保留 Python 的保留段及 IPv4 映射规则。`198.18.0.0/15` 仅对原生 IPv4 的 DNS 答案例外。
- `http.is_redirect` 判断状态码，`std.url.Url.resolve` 和 `std.url.encode_component` 处理跳转与编码。`http.resolve_location` 会拒绝带空格的路径及国际化域名。文件名和搜索标题共用未经规范化的原始地址。
- 每次尝试保留独立 Cookie 容器。实测 `http.CookieJar` 能按路径长度排序，但拒收 HTTP 设置后供 HTTPS 使用的 `Secure`、缺少 `Secure` 的 `SameSite=None` 和非根路径的 `__Host-`。两位年份也固定以 70 分界。Python 接收这三类，`Secure` 只随 HTTPS 发送。
- 发送时先匹配主机和路径，再按路径长度降序稳定排序。同域同路径同名覆盖保留位置。无 `Domain` 的 Cookie 只发回原主机，和显式 `Domain` 分开更新与删除。`Expires` 通过 `std.time` 按本地当前年份取最近世纪，相差 50 年时取本世纪。`Max-Age` 优先。
- 保留 FIFO。Python 在恰好 900 秒时仍命中，读取不改变顺序，满容量时先淘汰再写入，包括覆盖已有键。`pkg/cache` 只提供 LRU 和 TinyLFU，TTL 到点即失效。

## ACP 进程回归

1. macOS 上用 `node --test tests/blood/runtime/retrieval.mjs` 连跑 10 轮，每轮 2 项通过。复用 ACP harness 复制 `build/klaude`，每例独立 HOME。模型和模拟 DeepSeek 检索服务仅监听回环地址。
2. 模型同轮发起 WebFetch 与 WebSearch，逐项授权。WebFetch 在发请求前拒绝回环地址，成功抓取和原文保存由模块差分覆盖。WebSearch 清除回显密钥和伪造的结束标记。两项输出在 ACP、会话事件、后续模型请求和重启恢复后保持一致。
3. 搜索服务只发一段 JSON 时取消，验证连接关闭及唯一的中断结果。下一轮重试同一查询会重新请求，再次查询命中缓存。
4. 另在限制公共临时目录写入的沙盒中发送 20 条长搜索结果。41,058 字符完整文本只保存一份到会话 `tool_outputs`，ACP、模型和事件截断结果一致，重启后文件不变。超长输出会触发公共临时目录过期清理，常规回归仅用小响应验证事件落盘。

## 模块验证与边界

- macOS、Blood 0.0.26、临时 HOME 和隔离缓存。`scripts/blood-module retrieval` 通过 37 项，含 common 1 项。原生 release、ASan、UBSan、TSan 各通过相同 37 项。隔离包中 `blood lint --frozen retrieval/*.blood probe.blood` 零发现，差分脚本通过 Ruff 和 ty。
- `uv run --offline --no-sync python tests/blood/retrieval/compare.py` 通过 20 组。仅测试脚本导入 Python 原工具。24,351 个 IP 与原工具判定一致。4 条登录链共 28 次请求逐跳比对路径和 Cookie，逻辑 HTTPS 在选好 Cookie 后转到回环 HTTP。覆盖路径优先级、原位更新、删除、两位年份和主机作用域。另用 release 对照同一响应按 3 条路径交错设置 72 个 Cookie，发送顺序一致。
- 差分另覆盖五家请求与解析、配置覆盖、失败回退、重试、超时、取消、压缩、编码、截断、文件与缓存。原工具、外部内容包装和配置的 149 项离线测试通过。
- 未声明字符集时先检查 BOM，再从前 4 KiB 识别 ISO-2022-JP 转义和以拉丁字符为主的 UTF-16/32。后者至少取 20 个字符，要求超过 94% 呈一致的零填充模式。UTF-16/32 各自的大端、小端和日文样例的保存内容与原版逐字节一致。
- 本机实际 PDF 字节一致。122 份 Postfix HTML 手册中，去掉 Markdown 链接目标后，按小写词频交集除以原工具词数，单页最低 98.87%，平均 99.93%。缺少手册时跳过该检查。另用 release 检查 304 份损坏或深层嵌套的 HTML 输入，均返回有效文本。
- release 实测 8 轮，每轮 4 个并发慢请求。取消到全部回收的中位数 10.58 ms，最大值 53.46 ms。32 个 curl 子进程的参数均只有固定选项，取消后全部退出。
- 过滤链接列表后不足 100 个正文字符时，保留目录链接重新提取。纯链接索引样例的 8 个标题和地址全部一致。列表格式、换行与 readability-lxml、trafilatura 仍有差异。多个 `article` 并列时，次要正文块可能多取或漏取。未声明字符集时仍可能误判，例如 Windows-1251 俄文。部分 DNS、传输和损坏 JSON 的错误详情随系统及解析器而异。
- 未请求真实提供方，未验证外网 TLS 或代理。

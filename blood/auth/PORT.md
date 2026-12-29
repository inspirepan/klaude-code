# 认证接线

1. `auth.cli(cmd, args, home, config) -> u8`
   - `login`、`logout`，参数不含命令名。省略 provider 打开选择器。返回 0 成功或取消、1 认证失败、2 参数错误。
   - 传入 `cfg.load(home)` 的结果。登录项沿用固定的 11 组 API Key、Bedrock 和 ChatGPT。来源及退出范围直接核对环境和存储，避免从已展开的配置反推。旧 Copilot 仅清理。
   - 需要 `std.sys.{Stdio,Tty,Env,Fs,Clock,Random,Net,Poll,Process}`。TUI 先释放终端，返回后重新加载配置和候选模型。
2. `auth.poll(home, model, mut wait) -> std.json.Value`
   - 主请求保留在 `.Preparing`，辅助请求进入 `.Authorizing`。每个请求持有一个 `auth.Wait`。空结果表示稍后重试，收到 `{"error":"…"}` 立即停止。预热的同步入口 `auth.prepare` 只使用已解析的 Bedrock 凭证，遇到过期快照停止预热。
   - `auth.Refresh.Live` 按应用进程共享一次 ChatGPT 刷新。依赖 `std.sys.{Fs,Clock,Process,Env,Threads}`。锁被占用时每 50 毫秒尝试一次，取消即停止。工作线程取得锁后重读存储，避免重复兑换或覆盖外部登出。线程只返回脱敏错误，等待者从文件读取新凭证。
   - 已发出的兑换独立于会话。全部会话取消后仍保存轮换结果。进程退出时给在途响应 250 毫秒，超时终止并回收子进程。若服务端已轮换但响应未送达，可能需要重新登录。
   - 同一 HOME、profile 和区域共用一次 AWS 解析，互异的组合可以同时运行。成功结果在进程内最多复用 60 秒，到期前 60 秒停止复用。取消一个等待者不打断其余会话，进程退出时停止全部解析并回收 CLI 进程组。
   - 同一个返回值传给 `llm.request` 和 `net.http_post`。ChatGPT 写入进程内 `api_key`，固定 `base_url`。Bedrock 保留 `aws_access_key`、`aws_secret_key`、`aws_region`、可选 `aws_session_token`，由网络层的 libcurl 做 SigV4。普通 API Key 沿用配置解析结果。模型及请求头禁止落盘或写日志。
   - 原格式 `~/.klaude/klaude-auth.json`，同目录 `klaude-auth.lock`，120 秒锁超时。临时文件从创建起为 0600，原子替换。损坏的 JSON 拒绝覆盖。退出保留 `chatgpt_device_id`。
3. 运行依赖
   - ChatGPT 回调绑定 `127.0.0.1:1455`。使用系统 `open` 或 `xdg-open` 打开本地跳转页，令牌交换和刷新通过 `/usr/bin/curl` 的标准输入发送。运行时不需要 Python 或额外 FFI。
   - Bedrock 显式凭证优先。仅为配置了 `aws_profile` 的请求检查 AWS 配置。依次采用角色或 SSO、共享文件静态凭证、`credential_process`、配置文件静态凭证。静态路径无需 AWS CLI。
   - 动态 profile 需要支持 [`aws configure export-credentials`](https://docs.aws.amazon.com/cli/latest/reference/configure/export-credentials.html) 的 AWS CLI v2。通过参数数组传入 `--profile` 和 `--format process`，按 [AWS 凭证进程格式](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sourcing-external.html) 校验版本、密钥和可选的过期时间。由 CLI 处理其 profile 配置的外部凭证命令。应用不解释或执行命令文本。
   - 标准输入和错误输出接空设备，标准输出限 64 KiB，总时限 20 秒。只传 HOME、PATH、区域、配置文件、证书和代理变量，禁用实例元数据。缺少 CLI、登录失效、输出异常时不换身份。需要交互的登录请预先完成。依赖环境密钥或实例身份的角色来源未支持。
4. 实测与边界
   - macOS arm64，Blood 0.0.26。`scripts/blood-module auth config llm net` 118 项通过，包含 AWS CLI 超时、格式校验、过期快照与 profile 选择。认证目录 Blood lint 为 0。
   - `KLAUDE_PROCESS_BINARY="$binary" uv run --offline --no-sync python -m pytest --import-mode=importlib tests/blood/auth/runtime.py -q`。完整 release 和 ASan 二进制各 17 项分批通过。复现旧版持锁时另一会话的 ACP 请求 2 秒超时，验证会话并发、取消、外部刷新与登出、轮换保存、错误脱敏、标题等待及退出回收。固定域名通过本机代理和临时证书接管，仅在 macOS 出站沙箱中运行。
   - AWS 进程对照使用假 `credential_process` 和假 CLI。Python SDK 和 Blood 均以同一身份完成回环签名请求。验证不同 profile 或区域互不阻塞、同身份合并与复用、临近过期时重新获取、拒绝后恢复、取消和退出。
   - `uv run --offline --no-sync python -B tests/blood/auth/check.py` 15 项通过。临时 HOME、回环 TLS、模拟浏览器、伪终端、8 进程单次刷新和并发登出、拒绝与错误脱敏。实际请求经过 `cfg.candidates → auth → llm.request → net.http_post`，本地接收 Bearer 和 Bedrock 请求，用 Botocore 独立复核显式凭证和动态 profile 的签名。
   - 另用原 Python 的 `ChatGPTTokenManager`、`auth.env`、`FileLock` 双向读写假凭证并验证互斥。原版相关 63 项测试通过。
   - 未访问个人凭证、真实浏览器、真实 AWS CLI、云端认证或模型。TUI 退出恢复由主线集成验证。

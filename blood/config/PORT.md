# 配置模块联调

`V` 为 `std.json.Value`。`home` 为用户主目录的绝对路径。原生运行只依赖 Blood、内置 YAML 资源和用户文件。Python 只用于离线对照。

1. 加载与写回均需 `std.sys.Fs, std.sys.Env`，失败返回 `{"error":"…"}`
   - `cfg.load(home) -> V` 合并 `config/assets/builtin_config.yaml` 和 `~/.klaude/klaude-config.yaml`。`warnings` 列出跳过的旧覆盖项。
   - `${A|B}` 按变量依次查进程环境和 `~/.klaude/klaude-auth.json` 的 `env`。提供商、搜索配置和候选含已展开的密钥，禁止整体输出、写日志或持久化。ChatGPT 仅带 `authenticated`，请求前由 `auth.poll` 刷新。
   - `cfg.update(home, patch) -> V` 重新读取用户文件，`null` 清除键。`sub_agent_models` 和 `model_efforts` 逐键更新，其余字段整体替换。禁止传合并配置。
   - `cfg.set_model(home, agent, selector)` 用空串或 `__default__` 清除。`cfg.save_preferences(home, default_model, efforts)` 以 `Map<str, str>` 接收各模型档位，默认模型空串表示只改档位。
   - `cfg.watch(home) -> cfg.Watch` 保存 `config`、`revision`。调用方定期执行 `cfg.check_change(mut watch)`，只返回一次 `{revision, summary}` 或 `null`。其他读取用 `cfg.refresh(mut watch)`，本地保存用 `cfg.watch_update(mut watch, patch)`。

2. 模型查询无副作用
   - `cfg.candidates(config, selector, agent) -> Vec<V>` 返回扁平候选，含 `selector`、`base_model_name`、`model_name`、`provider_name`、`protocol`、`model_id`、凭证和请求参数。空选择器使用 `main`、`fast`、`compact` 或子角色配置。未配置主模型且没指定选择器时返回空。
   - 显式选择无效时返回空。命中主模型优先列表时保留从匹配处开始的候选。只展开字符串或列表用 `cfg.preference_candidates(config, preference)`。
   - `cfg.diagnose`、`cfg.resolution_error` 解释失败，`cfg.model_warnings(config)` 返回启动告警。已有会话可用 `cfg.disabled_reason(config, provider, name)` 检查最新禁用状态。
   - `cfg.picker_rows(config)` 和 `cfg.inventory(config, show_all)` 只返回公开字段。`cfg.match_model` 用于搜索，`cfg.model_info`、`cfg.display_selector`、`cfg.model_id_label` 用于展示。

3. CLI 参数不含命令名
   - `cfg.models(args, config) -> u8` 需要 `std.sys.{Env,Stdio,Tty}`，支持 `--all`、`--json`。传入 `cfg.load` 的结果即可。
   - `cfg.edit(args, home) -> u8` 需要 `std.sys.{Env,Stdio,Fs,Process}`，配置损坏时也能打开，缺少用户文件时打开示例。

4. macOS arm64、Blood 0.0.26、临时 HOME 和假凭证实测
   - 配置与公共层原生 Release 24 项通过。`scripts/blood-module config auth llm net` 联合检查 66 项通过。`cfg.format_selector` 使用具名的 `cfg.Variant`，区分思考档位、速度和提供商。
   - `uv run --no-sync --offline python -B tests/blood/config/check.py` 通过。对照 Python 的 1,811 个校验样例、1,385 个选择器和 556 个搜索及诊断查询。另测角色、档位、告警、56/80/120 列纯文本与伪终端、跨进程热加载、原子写回、权限、软链接和编辑器。原 Python 相关 281 项测试通过。
   - 校验仅返回首个错误。写回规范化 YAML，不保留注释与锚点。损坏配置拒绝覆盖，需用 `klaude config` 修复。未核验所有 PyYAML 扩展标签、极窄终端折行或 Rich 控制码逐字节一致性。
   - 主程序命令分发、热加载调度、实际 OAuth、在线请求及完整 TUI 由对应模块联调。

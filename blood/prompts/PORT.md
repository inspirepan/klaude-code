# 提示、技能与工具定义

`V` 表示 `std.json.Value`。依赖 `common`、`config` 和 `files`。运行时从 `kc.asset` 与 `kc.asset_root` 读取原包 Markdown 和内置技能目录。技能头部复用配置模块的 `cfg.read_yaml`，不套用配置校验。

## 主入口

1. `prompts.sync(home)` 需要 `Fs, Env, Stdio`。在创建会话或派发无头任务前调用。`--skill`、帮助和只读列表跳过同步。
   - 同步 `klaude-config` 与 `klaude-session-logs`。沿用原版锁、目录哈希和 manifest。已有本地修改、删除、无归属目录和异常链接保留。
2. `prompts.system_prompt(model, agent, home, work_dir, vanilla) -> str` 需要 `Fs, Env, Clock`。
   - 空角色和 `main` 均指主角色。未知角色返回空串。`prompts.profiles()` 列出子角色，`prompts.profile(agent)` 查单个角色。`prompts.fork_identity(agent, work_dir)` 返回继承上下文时的用户提醒。
   - 在首次构造模型时把 `prompts.baseline_date(meta)` 写入 `model.baseline_date`。保留 `__SYSTEM_PROMPT_DYNAMIC_BOUNDARY__` 供缓存分段，普通请求使用 `kc.llm_system(text)`。
3. `prompts.configured_tools(model, agent, vanilla, config) -> Vec<V>` 需要 `Fs, Env`。
   - 每项含 `name`、`description`、`type`、`input_schema`。`apply_patch` 另含 `freeform_format`。无人值守或禁止人机交互时去掉 `AskUserQuestion`，无视觉输入且能读文件时加 `LookAt`。
   - `prompts.tool_names(model, agent, vanilla)` 只返回名称。`prompts.tool_strategy(names)` 按实际工具生成策略。
4. `prompts.guide(config) -> str` 返回 `--skill` 正文，调用方补末尾换行。`prompts.agent_inventory(config)` 返回角色列表。
5. `prompts.skills(home, work_dir) -> Vec<V>`、`prompts.skill_view(home, work_dir)`、`prompts.skills_near(paths, work_dir)` 需要 `Fs`。条目含名称、位置、描述、短描述、技能文件、基目录、授权工具、元数据和手动调用标记。
   - `prompts.skills_xml(skills, context_limit)` 只渲染可见元数据，窗口未知传 0。`prompts.load_skill(path, location)` 读取头部，`prompt_render_skill(skill, work_dir)` 按需加载正文和伴随文件。
   - `prompts.skill_names(text)` 识别 `/skill:` 和 `//skill:`。`prompts.resolve_skill(name, skills, nested)` 优先精确匹配。`prompts.expand_template(text, home, work_dir)` 用于用户输入模板。

## 会话接线

1. `prompts.attachments(mut meta, home, history, inputs) -> Vec<V>` 需要 `Fs, Env, Random, Clock, Stdio`。
   - `history` 传模型可见历史，`inputs` 仅传本批新用户消息。两者都是消息 data。返回 developer 消息 data，按序入历史，按 `attachment_position` 送模型。`ui_extra` 仅用于展示。
   - 读 `meta.work_dir`、`id`、`created_at`、`unattended`、`vanilla`、`context_limit` 或 `last_request_usage.context_limit`，写回 `file_tracker`。工具执行后下一次请求前也要调用，此时 `inputs` 传空数组，才能发现新访问路径附近的指令和技能。
   - 压缩后先调用 `prompts.reset_attachments(mut tracker)`。重放当批用户输入时设置 `meta.refresh_attachments=true`，随后清掉此标记。
2. 拆分调用时，`prompts.references` 先处理文件与目录，`prompts.nearby_memory` 和 `prompts.nested_listing` 再读取访问记录。`prompts.memory`、`prompts.skill_listing` 和 `prompts.activate_skills` 负责会话记忆、可见技能清单和显式调用。单个附件为空时返回 `null`。
3. `prompts.memory_paths(home, work_dir)` 供欢迎界面。`prompts.auto_memory_path(home, work_dir)` 解析隔离后的自动记忆路径。`prompts.truncate_memory(text, path)` 应用单文件行数和字节限制。

## 验证与边界

1. `scripts/blood-module prompts config files` 在临时 HOME 联测 76 项通过。提示模块发布构建 23 项通过，独立测试入口及提示模块 Blood lint 无告警。
2. `uv run --no-sync --offline python tests/blood/prompts/check.py` 在临时 HOME 构建原生程序。对照原版通过 3 份指南、98 组画像、5 种继承提醒、16 个工具、16 条模板输入、4 档技能预算、14 批附件和 5 组自动记忆。两套内置技能双向兼容，实测 Python 持锁与 4 个原生进程并发启动，清空 PATH 可运行。
3. 原版相关 pytest 315 项通过。`uv run --no-sync --offline python tests/blood/prompts/export_data.py` 只用于开发期重导声明和提示常量，重复导出逐字节一致。
4. 技能发现按调用重新扫描，未移植 Python 进程级缓存。同层目录按 Blood 文件系统的稳定顺序发现。对照时按名称匹配发现类 UI 项，模型正文逐字节比对。目录引用直接枚举文件，不启动 shell。记忆变更从可见历史恢复上次内容，哈希无法核实时发送完整替换。
5. 整包 CLI 已验证跨天恢复。系统提示词保留会话创建日，日期变化只在可见历史中提醒一次。`--skill`、`--version`、`--help`、`models --all --json`、`ps --history` 跳过同步，进入 ACP 后两项内置技能均同步。

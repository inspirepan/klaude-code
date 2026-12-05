# Klaude TUI 颜色 token 台账

- 基线：`51a8ab9c` 加已验证的 `>` 正体修复。所有示例路径相对 `src/klaude_code/tui/`。
- 表示范围：Klaude 显式声明的 Palette、Rich 应用/Markdown、prompt-toolkit class、代理身份色；Rich、Pygments、终端的默认调色板作为外部来源。
- 色值为运行时 Style 解析结果。成对对比只统计该条声明同时指定的 24 位前景和背景；`—` 表示需要按组件组合或由终端决定，不能据此判定是否可读。
- 使用入口是源码静态引用样本，不是覆盖率；`接线待核实` 包括库内隐式调用、字符串与动态组合。行号按基线。
- PT 规则列保留 `reverse`、`bg:default` 等声明，继承与反白另见审计主文。

共 **39** 个 Palette 字段、**131** 条 Rich 应用样式、**26 + 28** 条 Markdown 样式、**63** 条 prompt-toolkit 规则、**7** 组身份色。

## Palette：色值及语义映射入口

| 字段 | 浅色 | 深色 | 浅 L/C | 深 L/C | 引用层 |
|---|---|---|---|---|---|
| `red` | `#b83838` | `#d75f5f` | 0.530 / 0.165 | 0.635 / 0.152 | app_theme、pt |
| `yellow` | `#b8860b` | `#e8b040` | 0.652 / 0.132 | 0.790 / 0.140 | app_theme、pt、代理身份色 |
| `green` | `#00875f` | `#4fb06c` | 0.552 / 0.118 | 0.681 / 0.136 | app_theme、markdown_theme、pt、thinking_markdown_theme、代理身份色 |
| `cyan` | `#2a9090` | `#4db8b8` | 0.597 / 0.090 | 0.721 / 0.097 | app_theme、markdown_theme、pt、代理身份色 |
| `blue` | `#2d6ba8` | `#5b9fd4` | 0.518 / 0.116 | 0.679 / 0.105 | app_theme、markdown_theme、pt、thinking_markdown_theme、代理身份色 |
| `bright_blue` | `#0070f5` | `#4d94ff` | 0.575 / 0.217 | 0.673 / 0.174 | markdown_theme |
| `deep_blue` | `#244f7a` | `#7c9bd1` | 0.419 / 0.087 | 0.687 / 0.087 | 代理身份色 |
| `orange` | `#c96542` | `#e69a4a` | 0.619 / 0.137 | 0.747 / 0.132 | app_theme、pt、代理身份色 |
| `magenta` | `#9a508a` | `#b87ab0` | 0.540 / 0.123 | 0.661 / 0.105 | app_theme、pt |
| `grey1` | `#667e90` | `#99aabb` | 0.581 / 0.039 | 0.730 / 0.031 | app_theme、markdown_theme、pt、thinking_markdown_theme |
| `grey2` | `#93a4b1` | `#778899` | 0.710 / 0.027 | 0.619 / 0.032 | app_theme、markdown_theme、pt、thinking_markdown_theme |
| `grey3` | `#c4ced4` | `#545c6c` | 0.846 / 0.014 | 0.474 / 0.028 | app_theme、markdown_theme、pt、thinking_markdown_theme |
| `grey_green` | `#96a096` | `#6d8672` | 0.695 / 0.018 | 0.594 / 0.042 | app_theme、pt |
| `purple` | `#5f5fb7` | `#9090cc` | 0.529 / 0.135 | 0.676 / 0.088 | app_theme、markdown_theme、pt、代理身份色 |
| `lavender` | `#7878b0` | `#9898b8` | 0.595 / 0.085 | 0.691 / 0.047 | 需核实 |
| `black` | `#101827` | `white` | 0.209 / 0.032 | — | app_theme、markdown_theme |
| `dim_red` | `#d88888` | `#9a4545` | 0.710 / 0.098 | 0.501 / 0.114 | app_theme |
| `dim_blue` | `#7ba3c9` | `#417299` | 0.700 / 0.071 | 0.534 / 0.081 | app_theme |
| `dim_grey1` | `#8fa2b0` | `#6e7b89` | 0.702 / 0.030 | 0.577 / 0.027 | app_theme、markdown_theme、thinking_markdown_theme |
| `dim_grey2` | `#b0bec5` | `#576574` | 0.793 / 0.018 | 0.501 / 0.030 | app_theme、thinking_markdown_theme |
| `dim_grey3` | `#d8dfe3` | `#3e444f` | 0.899 / 0.009 | 0.385 / 0.020 | app_theme |
| `diff_add` | `#2e5a32 on #dafbe1` | `#c8e6c9 on #2b4938` | — | — | app_theme |
| `diff_add_char` | `#2e5a32 on #aceebb` | `#c8e6c9 on #3d7b52` | — | — | app_theme |
| `diff_remove` | `#82071e on #ffecec` | `#ffcdd2 on #4d2f33` | — | — | app_theme |
| `diff_remove_char` | `#82071e on #ffcfcf` | `#ffcdd2 on #8a4a52` | — | — | app_theme |
| `code_theme` | `ansi_light` | `ansi_dark` | — | — | 代码高亮配置 |
| `code_background` | `#ebebeb` | `#282c38` | 0.940 / 0.000 | 0.294 / 0.023 | app_theme、thinking_markdown_theme |
| `green_background` | `#f0f7f1` | `#2b4938` | 0.969 / 0.011 | 0.376 / 0.047 | app_theme |
| `blue_grey_background` | `#f0f1f7` | `#343a44` | 0.959 / 0.008 | 0.347 / 0.019 | app_theme |
| `cyan_background` | `#ecf7f7` | `#2c3e3e` | 0.968 / 0.012 | 0.348 / 0.023 | 代理身份色 |
| `green_sub_background` | `#ecf7ec` | `#2c4336` | 0.965 / 0.019 | 0.359 / 0.037 | 代理身份色 |
| `blue_sub_background` | `#ecf1f9` | `#2c3846` | 0.957 / 0.012 | 0.336 / 0.030 | app_theme、代理身份色 |
| `deep_blue_background` | `#e9eff6` | `#29364d` | 0.950 / 0.011 | 0.332 / 0.045 | 代理身份色 |
| `purple_background` | `#f5ecf9` | `#383448` | 0.954 / 0.020 | 0.338 / 0.035 | app_theme、代理身份色 |
| `orange_background` | `#f9f3ec` | `#46382c` | 0.967 / 0.011 | 0.352 / 0.028 | 代理身份色 |
| `red_background` | `#f9ecec` | `#462f32` | 0.953 / 0.014 | 0.333 / 0.034 | app_theme |
| `grey_background` | `#f0f0f0` | `#383a3c` | 0.955 / 0.000 | 0.347 / 0.004 | pt |
| `yellow_background` | `#fdf0d8` | `#423720` | 0.959 / 0.035 | 0.342 / 0.040 | pt、代理身份色 |
| `user_message_background` | `#f0f0f0` | `#1f2933` | 0.955 / 0.000 | 0.276 / 0.023 | app_theme |

## Rich 应用：声明及使用入口

| Token | Palette 字段 | 浅色 Style | 深色 Style | 前/背景内对比（浅 / 深） | 声明 / 使用入口 |
|---|---|---|---|---|---|
| `lines` | `grey3` | `#c4ced4` | `#545c6c` | — / — | `components/rich/theme.py:316` / `components/tools/_common.py:255`、`components/tools/_question.py:42` 等（28 处） |
| `peer_message.body` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:317` / `components/background_tasks.py:379` |
| `peer_message.heading` | `blue` | `bold #2d6ba8` | `bold #5b9fd4` | — / — | `components/rich/theme.py:318` / `components/background_tasks.py:390` |
| `peer_message.background` | `blue_sub_background` | `on #ecf1f9` | `on #2c3846` | — / — | `components/rich/theme.py:319` / `components/background_tasks.py:395` |
| `lines.dim` | `dim_grey3` | `#d8dfe3` | `#3e444f` | — / — | `components/rich/theme.py:320` / `components/tools/_bash.py:56` |
| `code_background` | `code_background` | `on #ebebeb` | `on #282c38` | — / — | `components/rich/theme.py:322` / `components/tools/_bash.py:54` |
| `panel.sub_agent_result` | `blue_grey_background` | `on #f0f1f7` | `on #343a44` | — / — | `components/rich/theme.py:324` / 接线待核实 |
| `panel.compaction_summary` | `blue_grey_background` | `on #f0f1f7` | `on #343a44` | — / — | `components/rich/theme.py:325` / `renderer.py:1969` |
| `diff.file_name` | `blue` | `#2d6ba8` | `#5b9fd4` | — / — | `components/rich/theme.py:327` / `components/diffs.py:148` 等（3 处） |
| `diff.remove` | `diff_remove` | `#82071e on #ffecec` | `#ffcdd2 on #4d2f33` | 9.24 / 8.43 | `components/rich/theme.py:328` / `components/diffs.py:208` |
| `diff.add` | `diff_add` | `#2e5a32 on #dafbe1` | `#c8e6c9 on #2b4938` | 7.19 / 7.39 | `components/rich/theme.py:329` / `components/diffs.py:204` |
| `diff.add.char` | `diff_add_char` | `#2e5a32 on #aceebb` | `#c8e6c9 on #3d7b52` | 5.98 / 3.76 | `components/rich/theme.py:330` / `components/diffs.py:203` |
| `diff.remove.char` | `diff_remove_char` | `#82071e on #ffcfcf` | `#ffcdd2 on #8a4a52` | 7.55 / 4.69 | `components/rich/theme.py:331` / `components/diffs.py:207` |
| `diff.stats.add` | `green` | `#00875f` | `#4fb06c` | — / — | `components/rich/theme.py:332` / `components/diffs.py:115`、`components/sub_agent.py:129` 等（6 处） |
| `diff.stats.remove` | `red` | `#b83838` | `#d75f5f` | — / — | `components/rich/theme.py:333` / `components/diffs.py:119`、`components/sub_agent.py:131` 等（6 处） |
| `diff.file_changes.background` | `green_background` | `on #f0f7f1` | `on #2b4938` | — / — | `components/rich/theme.py:334` / `components/task_file_changes.py:67` |
| `error` | `red` | `#b83838` | `#d75f5f` | — / — | `components/rich/theme.py:336` / `components/tools/_common.py:209`、`components/tools/_dispatch.py:236` 等（16 处） |
| `error.bold` | `red` | `bold #b83838` | `bold #d75f5f` | — / — | `components/rich/theme.py:337` / `components/tools/compact.py:252`、`components/errors.py:13` 等（4 处） |
| `error.dim` | `dim_red` | `#d88888` | `#9a4545` | — / — | `components/rich/theme.py:338` / `components/tools/compact.py:155` |
| `warn` | `yellow` | `#b8860b` | `#e8b040` | — / — | `components/rich/theme.py:339` / `components/tools/_manage_shell.py:169`、`components/tools/_question.py:37` 等（18 处） |
| `warn.bold` | `yellow` | `bold #b8860b` | `bold #e8b040` | — / — | `components/rich/theme.py:340` / `components/errors.py:13`、`components/welcome.py:197` 等（7 处） |
| `interrupt` | `yellow` | `#b8860b` | `#e8b040` | — / — | `components/rich/theme.py:341` / `components/tools/_common.py:207`、`components/tools/_dispatch.py:236` 等（13 处） |
| `user.input` | `magenta`、`user_message_background` | `#9a508a on #f0f0f0` | `#b87ab0 on #1f2933` | 4.74 / 4.53 | `components/rich/theme.py:343` / `components/user_input.py:20` 等（6 处） |
| `user.at_pattern` | `purple`、`user_message_background` | `italic #5f5fb7 on #f0f0f0` | `italic #9090cc on #1f2933` | 4.84 / 4.95 | `components/rich/theme.py:344` / `components/user_input.py:26` |
| `user.slash_command` | `purple`、`user_message_background` | `bold #5f5fb7 on #f0f0f0` | `bold #9090cc on #1f2933` | 4.84 / 4.95 | `components/rich/theme.py:345` / `components/user_input.py:81` |
| `user.skill` | `purple`、`user_message_background` | `bold #5f5fb7 on #f0f0f0` | `bold #9090cc on #1f2933` | 4.84 / 4.95 | `components/rich/theme.py:346` / `components/user_input.py:27` |
| `assistant.message_mark` | — | `bold` | `bold` | — / — | `components/rich/theme.py:348` / 接线待核实 |
| `metadata` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:350` / `components/background_tasks.py:384`、`components/metadata.py:93` 等（13 处） |
| `metadata.dim` | `dim_grey1` | `#8fa2b0` | `#6e7b89` | — / — | `components/rich/theme.py:351` / `components/tools/_dispatch.py:397`、`components/tools/_manage_shell.py:51` 等（77 处） |
| `metadata.bold` | `grey1` | `bold #667e90` | `bold #99aabb` | — / — | `components/rich/theme.py:352` / `components/background_tasks.py:385` |
| `metadata.italic` | `purple` | `italic #5f5fb7` | `italic #9090cc` | — / — | `components/rich/theme.py:353` / `components/metadata.py:94` 等（4 处） |
| `metadata.token` | `green_background`、`grey1` | `#667e90 on #f0f7f1` | `#99aabb on #2b4938` | 3.89 / 4.18 | `components/rich/theme.py:354` / 接线待核实 |
| `metadata.token.ok` | `green_background`、`green` | `#00875f on #f0f7f1` | `#4fb06c on #2b4938` | 4.16 / 3.67 | `components/rich/theme.py:355` / 接线待核实 |
| `metadata.token.warn` | `red_background`、`red` | `#b83838 on #f9ecec` | `#d75f5f on #462f32` | 4.98 / 3.32 | `components/rich/theme.py:356` / 接线待核实 |
| `metadata.context` | `dim_grey1` | `#8fa2b0` | `#6e7b89` | — / — | `components/rich/theme.py:357` / `components/metadata.py:224` |
| `metadata.model` | `blue` | `#2d6ba8` | `#5b9fd4` | — / — | `components/rich/theme.py:358` / `components/metadata.py:110` 等（3 处） |
| `metadata.model.dim` | `dim_blue` | `#7ba3c9` | `#417299` | — / — | `components/rich/theme.py:359` / `components/metadata.py:113` 等（4 处） |
| `metadata.main_agent_name` | `blue_sub_background`、`blue` | `#2d6ba8 on #ecf1f9` | `#5b9fd4 on #2c3846` | 4.90 / 4.18 | `components/rich/theme.py:360` / 接线待核实 |
| `metadata.sub_agent_name` | `purple_background`、`purple` | `#5f5fb7 on #f5ecf9` | `#9090cc on #383448` | 4.79 / 4.02 | `components/rich/theme.py:361` / `components/metadata.py:91` |
| `metadata.sub_agent_name.compact` | `purple` | `bold #5f5fb7` | `bold #9090cc` | — / — | `components/rich/theme.py:362` / `components/metadata.py:490` |
| `metadata.green` | `green` | `#00875f` | `#4fb06c` | — / — | `components/rich/theme.py:363` / `machine.py:1236`、`components/metadata.py:202` 等（3 处） |
| `metadata.green.dim` | `grey_green` | `#96a096` | `#6d8672` | — / — | `components/rich/theme.py:364` / `components/tools/_manage_shell.py:167`、`components/background_tasks.py:207` 等（3 处） |
| `time_marker` | `magenta` | `reverse #9a508a` | `reverse #b87ab0` | — / — | `components/rich/theme.py:365` / `renderer.py:1742` |
| `spinner.status` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:367` / 接线待核实 |
| `spinner.status.text` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:368` / `machine.py:344`、`renderer.py:300` 等（29 处） |
| `spinner.status.text.bold` | `grey1` | `bold #667e90` | `bold #99aabb` | — / — | `components/rich/theme.py:369` / `machine.py:1218` |
| `spinner.status.text.bold_italic` | `grey1` | `bold italic #667e90` | `bold italic #99aabb` | — / — | `components/rich/theme.py:370` / 接线待核实 |
| `spinner.status.toast` | `yellow` | `bold #b8860b` | `bold #e8b040` | — / — | `components/rich/theme.py:371` / `machine.py:602` |
| `status.hint` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:372` / `machine.py:367`、`components/rich/status.py:246` 等（18 处） |
| `attachment` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:374` / `components/developer.py:38` 等（15 处） |
| `attachment.bold` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:375` / `components/developer.py:77` 等（3 处） |
| `recap.mark` | `yellow` | `#b8860b` | `#e8b040` | — / — | `components/rich/theme.py:376` / `components/away_summary.py:22` |
| `recap.label` | `yellow` | `bold #b8860b` | `bold #e8b040` | — / — | `components/rich/theme.py:377` / `components/away_summary.py:17` |
| `recap.text` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:378` / `components/away_summary.py:19` |
| `tool.invalid_tool_call_args` | `yellow` | `#b8860b` | `#e8b040` | — / — | `components/rich/theme.py:380` / `components/tools/_bash.py:31`、`components/tools/_common.py:185` 等（16 处） |
| `tool.name` | `grey1` | `bold #667e90` | `bold #99aabb` | — / — | `components/rich/theme.py:381` / `components/tools/_common.py:159`、`components/background_tasks.py:561` 等（8 处） |
| `tool.param.file_path` | `green` | `#00875f` | `#4fb06c` | — / — | `components/rich/theme.py:382` / `components/tools/_dispatch.py:142`、`components/tools/_file.py:19` 等（11 处） |
| `tool.param.file_path_skill_name` | `code_background`、`blue` | `bold #2d6ba8 on #ebebeb` | `bold #5b9fd4 on #282c38` | 4.66 / 4.88 | `components/rich/theme.py:383` / `components/tools/_read.py:57`、`components/developer.py:146` |
| `tool.param.file_path_skill_file` | `blue` | `#2d6ba8` | `#5b9fd4` | — / — | `components/rich/theme.py:387` / `components/tools/_read.py:51` |
| `tool.param` | `green` | `#00875f` | `#4fb06c` | — / — | `components/rich/theme.py:388` / `components/tools/_common.py:191`、`components/tools/_file.py:65` 等（32 处） |
| `tool.param.bold` | `green` | `bold #00875f` | `bold #4fb06c` | — / — | `components/rich/theme.py:389` / `components/tools/_question.py:58` |
| `tool.param.question` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:391` / `components/tools/_look_at.py:52` |
| `tool.result` | `grey_green` | `#96a096` | `#6d8672` | — / — | `components/rich/theme.py:392` / `components/tools/_common.py:205`、`components/tools/_dispatch.py:151` 等（18 处） |
| `tool.result.link` | `blue` | `underline #2d6ba8` | `underline #5b9fd4` | — / — | `components/rich/theme.py:393` / `components/tools/_web.py:127` |
| `tool.result.question` | `cyan` | `#2a9090` | `#4db8b8` | — / — | `components/rich/theme.py:394` / `components/tools/_question.py:30` |
| `tool.result.question_prompt` | `black` | `#101827` | `white` | — / — | `components/rich/theme.py:395` / `components/tools/_question.py:46` |
| `tool.result.tree_prefix` | `grey3` | `#c4ced4` | `#545c6c` | — / — | `components/rich/theme.py:396` / `components/tools/_common.py:167`、`components/background_tasks.py:560` |
| `tool.result.bold` | `grey_green` | `bold #96a096` | `bold #6d8672` | — / — | `components/rich/theme.py:397` / `components/command_output.py:139`、`components/sub_agent.py:221` |
| `tool.result.truncated` | `dim_grey1` | `#8fa2b0` | `#6e7b89` | — / — | `components/rich/theme.py:398` / `components/tools/_dispatch.py:158`、`components/tools/_file.py:23` 等（25 处） |
| `command.output` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:399` / `components/command_output.py:22` |
| `fork.notice` | `blue` | `bold #2d6ba8` | `bold #5b9fd4` | — / — | `components/rich/theme.py:400` / 接线待核实 |
| `session.status` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:401` / `components/command_output.py:40`、`components/context_usage.py:99` 等（14 处） |
| `session.status.bold` | `grey1` | `bold #667e90` | `bold #99aabb` | — / — | `components/rich/theme.py:402` / `components/context_usage.py:92` 等（4 处） |
| `context.system_prompt` | `blue` | `#2d6ba8` | `#5b9fd4` | — / — | `components/rich/theme.py:403` / `components/context_usage.py:18` |
| `context.system_tools` | `cyan` | `#2a9090` | `#4db8b8` | — / — | `components/rich/theme.py:404` / `components/context_usage.py:19` |
| `context.memory` | `orange` | `#c96542` | `#e69a4a` | — / — | `components/rich/theme.py:405` / `components/context_usage.py:20` |
| `context.skills` | `purple` | `#5f5fb7` | `#9090cc` | — / — | `components/rich/theme.py:406` / `components/context_usage.py:21` |
| `context.messages` | `green` | `#00875f` | `#4fb06c` | — / — | `components/rich/theme.py:407` / `components/context_usage.py:22` |
| `context.reserve` | `grey3` | `#c4ced4` | `#545c6c` | — / — | `components/rich/theme.py:408` / `components/context_usage.py:23` |
| `context.free` | `dim_grey1` | `#8fa2b0` | `#6e7b89` | — / — | `components/rich/theme.py:409` / `components/context_usage.py:24` 等（8 处） |
| `tool.mark` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:410` / `components/tools/_common.py:155`、`components/developer.py:36` 等（11 处） |
| `tool.approved` | `green` | `bold reverse #00875f` | `bold reverse #4fb06c` | — / — | `components/rich/theme.py:411` / 接线待核实 |
| `tool.rejected` | `red` | `bold reverse #b83838` | `bold reverse #d75f5f` | — / — | `components/rich/theme.py:412` / 接线待核实 |
| `tool.timeout` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:413` / `components/tools/_look_at.py:44`、`components/tools/_web.py:191` |
| `bash.tool_description` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:417` / `components/tools/_bash.py:52`、`components/tools/_manage_shell.py:47` 等（9 处） |
| `bash.command` | `green` | `bold #00875f` | `bold #4fb06c` | — / — | `components/rich/theme.py:418` / `components/bash_syntax.py:226` 等（3 处） |
| `bash.argument` | `green` | `#00875f` | `#4fb06c` | — / — | `components/rich/theme.py:419` / `components/tools/_manage_shell.py:229`、`components/bash_syntax.py:144` 等（6 处） |
| `bash.operator` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:420` / `components/tools/_file.py:25`、`components/bash_syntax.py:130` 等（3 处） |
| `bash.string` | `purple` | `#5f5fb7` | `#9090cc` | — / — | `components/rich/theme.py:421` / `components/tools/_file.py:24`、`components/bash_syntax.py:153` 等（7 处） |
| `bash.heredoc.delimiter` | `grey1` | `bold #667e90` | `bold #99aabb` | — / — | `components/rich/theme.py:422` / `components/bash_syntax.py:136` 等（4 处） |
| `thinking` | `grey2` | `italic #93a4b1` | `italic #778899` | — / — | `components/rich/theme.py:424` / `renderer.py:1162`、`components/thinking.py:38` 等（3 处） |
| `thinking.bold` | `grey1` | `italic #667e90` | `italic #99aabb` | — / — | `components/rich/theme.py:425` / 接线待核实 |
| `compaction.summary` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:427` / `renderer.py:1943` 等（5 处） |
| `handoff` | `blue` | `#2d6ba8` | `#5b9fd4` | — / — | `components/rich/theme.py:429` / `renderer.py:2073` |
| `handoff.info` | `dim_grey2` | `#b0bec5` | `#576574` | — / — | `components/rich/theme.py:430` / 接线待核实 |
| `handoff.note` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:431` / `renderer.py:2087` |
| `side_question.label` | `blue` | `bold #2d6ba8` | `bold #5b9fd4` | — / — | `components/rich/theme.py:433` / `components/side_question.py:26` |
| `side_question.question` | `blue` | `#2d6ba8` | `#5b9fd4` | — / — | `components/rich/theme.py:434` / `machine.py:1353`、`components/side_question.py:20` |
| `side_question.answer` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:435` / `components/side_question.py:22` |
| `rewind` | `orange` | `#c96542` | `#e69a4a` | — / — | `components/rich/theme.py:437` / `renderer.py:2032` |
| `rewind.info` | `dim_grey2` | `#b0bec5` | `#576574` | — / — | `components/rich/theme.py:438` / `renderer.py:2046` 等（5 处） |
| `rewind.user_message` | `cyan` | `#2a9090` | `#4db8b8` | — / — | `components/rich/theme.py:439` / `renderer.py:2143` |
| `rewind.note` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:440` / `renderer.py:2053` 等（6 处） |
| `todo.pending.mark` | `grey1` | `bold #667e90` | `bold #99aabb` | — / — | `components/rich/theme.py:442` / `components/tools/_todo.py:53` |
| `todo.completed.mark` | `grey3` | `bold #c4ced4` | `bold #545c6c` | — / — | `components/rich/theme.py:443` / `components/tools/_todo.py:61` |
| `todo.in_progress.mark` | `blue` | `bold #2d6ba8` | `bold #5b9fd4` | — / — | `components/rich/theme.py:444` / `components/tools/_todo.py:57` |
| `todo.new_completed.mark` | `green` | `bold #00875f` | `bold #4fb06c` | — / — | `components/rich/theme.py:445` / `components/tools/_todo.py:61` |
| `todo.pending` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:446` / `components/tools/_todo.py:54` |
| `todo.completed` | `grey3` | `strike #c4ced4` | `strike #545c6c` | — / — | `components/rich/theme.py:447` / `components/tools/_todo.py:62` |
| `todo.in_progress` | `blue_sub_background`、`blue` | `bold #2d6ba8 on #ecf1f9` | `bold #5b9fd4 on #2c3846` | 4.90 / 4.18 | `components/rich/theme.py:448` / `components/tools/_todo.py:58` |
| `todo.new_completed` | `green_background`、`green` | `bold strike #00875f on #f0f7f1` | `bold strike #4fb06c on #2b4938` | 4.16 / 3.67 | `components/rich/theme.py:449` / `components/tools/_todo.py:62` |
| `welcome.highlight.bold` | — | `bold` | `bold` | — / — | `components/rich/theme.py:451` / `components/welcome.py:380` |
| `welcome.highlight` | `blue` | `#2d6ba8` | `#5b9fd4` | — / — | `components/rich/theme.py:452` / `components/welcome.py:238` 等（3 处） |
| `welcome.info` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:453` / `components/welcome.py:255` 等（14 处） |
| `welcome.info.bold` | `blue` | `bold #2d6ba8` | `bold #5b9fd4` | — / — | `components/rich/theme.py:454` / `components/welcome.py:386` |
| `welcome.shortcut` | `green` | `#00875f` | `#4fb06c` | — / — | `components/rich/theme.py:455` / `components/welcome.py:286` |
| `welcome.scope` | `green` | `#00875f` | `#4fb06c` | — / — | `components/rich/theme.py:456` / `components/welcome.py:250` |
| `warn.scope` | `code_background`、`yellow` | `#b8860b on #ebebeb` | `#e8b040 on #282c38` | 2.73 / 7.11 | `components/rich/theme.py:457` / `components/welcome.py:190` |
| `welcome.debug.title` | `purple` | `bold #5f5fb7` | `bold #9090cc` | — / — | `components/rich/theme.py:459` / `components/welcome.py:380` |
| `welcome.debug.border` | `purple` | `#5f5fb7` | `#9090cc` | — / — | `components/rich/theme.py:460` / `components/welcome.py:417` |
| `resume.flag` | `green` | `bold reverse #00875f` | `bold reverse #4fb06c` | — / — | `components/rich/theme.py:462` / 接线待核实 |
| `resume.info` | `green` | `#00875f` | `#4fb06c` | — / — | `components/rich/theme.py:463` / 接线待核实 |
| `config.table.header` | `grey1` | `bold #667e90` | `bold #99aabb` | — / — | `components/rich/theme.py:465` / 接线待核实 |
| `config.status.ok` | `green` | `#00875f` | `#4fb06c` | — / — | `components/rich/theme.py:466` / 接线待核实 |
| `config.status.primary` | `yellow` | `bold #b8860b` | `bold #e8b040` | — / — | `components/rich/theme.py:467` / `../cli/list_model.py:233` |
| `config.status.error` | `red` | `#b83838` | `#d75f5f` | — / — | `components/rich/theme.py:468` / `../cli/list_model.py:52` |
| `config.item.name` | `cyan` | `#2a9090` | `#4db8b8` | — / — | `components/rich/theme.py:469` / `../cli/list_model.py:233` |
| `config.model.id` | `blue` | `#2d6ba8` | `#5b9fd4` | — / — | `components/rich/theme.py:470` / `../cli/list_model.py:236` |
| `config.param.label` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:471` / `../cli/list_model.py:83` 等（3 处） |
| `config.param.value` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:472` / `../cli/list_model.py:49` |
| `config.provider` | `cyan` | `bold #2a9090` | `bold #4db8b8` | — / — | `components/rich/theme.py:473` / `../cli/list_model.py:77` |

## 普通 Markdown：声明及使用入口

| Token | Palette 字段 | 浅色 Style | 深色 Style | 前/背景内对比（浅 / 深） | 声明 / 使用入口 |
|---|---|---|---|---|---|
| `markdown.code` | `purple` | `#5f5fb7` | `#9090cc` | — / — | `components/rich/theme.py:478` / 接线待核实 |
| `markdown.thinking` | `grey2` | `italic #93a4b1` | `italic #778899` | — / — | `components/rich/theme.py:482` / `components/rich/markdown.py:106` |
| `markdown.thinking.tag` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:483` / `components/rich/markdown.py:105` |
| `markdown.code.border` | `grey3` | `#c4ced4` | `#545c6c` | — / — | `components/rich/theme.py:484` / `components/rich/markdown.py:123` |
| `markdown.code.fence.title` | `dim_grey1` | `#8fa2b0` | `#6e7b89` | — / — | `components/rich/theme.py:485` / `components/rich/markdown.py:117` |
| `markdown.code.block` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:487` / `components/rich/markdown.py:235` |
| `markdown.mermaid.border` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:489` / `components/rich/markdown.py:133` |
| `markdown.mermaid.node` | — | `none` | `none` | — / — | `components/rich/theme.py:490` / `components/rich/markdown.py:134` |
| `markdown.mermaid.edge` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:491` / `components/rich/markdown.py:135` |
| `markdown.mermaid.edge.label` | `grey1` | `italic #667e90` | `italic #99aabb` | — / — | `components/rich/theme.py:492` / `components/rich/markdown.py:136` |
| `markdown.mermaid.title` | `dim_grey1` | `#8fa2b0` | `#6e7b89` | — / — | `components/rich/theme.py:493` / `components/rich/markdown.py:137` |
| `markdown.heading.mark` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:495` / `components/rich/markdown.py:409` |
| `markdown.h1` | `black` | `bold reverse #101827` | `bold reverse white` | — / — | `components/rich/theme.py:496` / `components/rich/markdown.py:283` |
| `markdown.h1.border` | `grey3` | `#c4ced4` | `#545c6c` | — / — | `components/rich/theme.py:497` / 接线待核实 |
| `markdown.h2` | `bright_blue` | `bold #0070f5` | `bold #4d94ff` | — / — | `components/rich/theme.py:498` / `components/rich/markdown.py:285` |
| `markdown.h3` | `grey1` | `bold #667e90` | `bold #99aabb` | — / — | `components/rich/theme.py:499` / 接线待核实 |
| `markdown.h4` | `grey2` | `bold #93a4b1` | `bold #778899` | — / — | `components/rich/theme.py:500` / 接线待核实 |
| `markdown.hr` | `grey3` | `#c4ced4` | `#545c6c` | — / — | `components/rich/theme.py:501` / `components/rich/markdown.py:243` |
| `markdown.item.bullet` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:502` / `components/rich/markdown.py:297` |
| `markdown.item.number` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:503` / 接线待核实 |
| `markdown.link` | `blue` | `underline #2d6ba8` | `underline #5b9fd4` | — / — | `components/rich/theme.py:504` / 接线待核实 |
| `markdown.link_url` | `blue` | `underline #2d6ba8` | `underline #5b9fd4` | — / — | `components/rich/theme.py:505` / 接线待核实 |
| `markdown.image.placeholder` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:506` / `components/rich/markdown.py:360`、`renderer.py:1766` |
| `markdown.table.border` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:507` / `components/rich/markdown.py:253` |
| `markdown.checkbox.checked` | `green` | `#00875f` | `#4fb06c` | — / — | `components/rich/theme.py:508` / `components/rich/markdown.py:310` |
| `markdown.block_quote` | `cyan` | `#2a9090` | `#4db8b8` | — / — | `components/rich/theme.py:509` / 接线待核实 |

## 思考 Markdown：声明及使用入口

| Token | Palette 字段 | 浅色 Style | 深色 Style | 前/背景内对比（浅 / 深） | 声明 / 使用入口 |
|---|---|---|---|---|---|
| `thinking` | `grey2` | `italic #93a4b1` | `italic #778899` | — / — | `components/rich/theme.py:515` / `renderer.py:1162`、`components/thinking.py:38` 等（3 处） |
| `thinking.bold` | `grey1` | `italic #667e90` | `italic #99aabb` | — / — | `components/rich/theme.py:516` / 接线待核实 |
| `markdown.strong` | `grey1` | `italic #667e90` | `italic #99aabb` | — / — | `components/rich/theme.py:517` / 接线待核实 |
| `markdown.code` | `code_background`、`grey1` | `italic #667e90 on #ebebeb` | `italic #99aabb on #282c38` | 3.56 / 5.85 | `components/rich/theme.py:518` / 接线待核实 |
| `markdown.code.block` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:519` / `components/rich/markdown.py:235` |
| `markdown.code.fence.title` | `dim_grey1` | `#8fa2b0` | `#6e7b89` | — / — | `components/rich/theme.py:520` / `components/rich/markdown.py:117` |
| `markdown.code.border` | `grey3` | `#c4ced4` | `#545c6c` | — / — | `components/rich/theme.py:521` / `components/rich/markdown.py:123` |
| `markdown.mermaid.border` | `grey3` | `#c4ced4` | `#545c6c` | — / — | `components/rich/theme.py:522` / `components/rich/markdown.py:133` |
| `markdown.mermaid.node` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:523` / `components/rich/markdown.py:134` |
| `markdown.mermaid.edge` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:524` / `components/rich/markdown.py:135` |
| `markdown.mermaid.edge.label` | `grey2` | `italic #93a4b1` | `italic #778899` | — / — | `components/rich/theme.py:525` / `components/rich/markdown.py:136` |
| `markdown.mermaid.title` | `dim_grey1` | `#8fa2b0` | `#6e7b89` | — / — | `components/rich/theme.py:526` / `components/rich/markdown.py:137` |
| `markdown.thinking.tag` | `dim_grey2` | `#b0bec5` | `#576574` | — / — | `components/rich/theme.py:527` / `components/rich/markdown.py:105` |
| `markdown.heading.mark` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:528` / `components/rich/markdown.py:409` |
| `markdown.h1` | — | `bold reverse` | `bold reverse` | — / — | `components/rich/theme.py:529` / `components/rich/markdown.py:283` |
| `markdown.h1.border` | `grey3` | `#c4ced4` | `#545c6c` | — / — | `components/rich/theme.py:530` / 接线待核实 |
| `markdown.h2` | — | `bold` | `bold` | — / — | `components/rich/theme.py:532` / `components/rich/markdown.py:285` |
| `markdown.h3` | `grey1` | `bold #667e90` | `bold #99aabb` | — / — | `components/rich/theme.py:533` / 接线待核实 |
| `markdown.h4` | `grey2` | `bold #93a4b1` | `bold #778899` | — / — | `components/rich/theme.py:534` / 接线待核实 |
| `markdown.hr` | `grey3` | `#c4ced4` | `#545c6c` | — / — | `components/rich/theme.py:535` / `components/rich/markdown.py:243` |
| `markdown.item.bullet` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:536` / `components/rich/markdown.py:297` |
| `markdown.item.number` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:537` / 接线待核实 |
| `markdown.link` | `blue` | `underline #2d6ba8` | `underline #5b9fd4` | — / — | `components/rich/theme.py:538` / 接线待核实 |
| `markdown.link_url` | `blue` | `underline #2d6ba8` | `underline #5b9fd4` | — / — | `components/rich/theme.py:539` / 接线待核实 |
| `markdown.image.placeholder` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:540` / `components/rich/markdown.py:360`、`renderer.py:1766` |
| `markdown.table.border` | `grey2` | `#93a4b1` | `#778899` | — / — | `components/rich/theme.py:541` / `components/rich/markdown.py:253` |
| `markdown.checkbox.checked` | `green` | `#00875f` | `#4fb06c` | — / — | `components/rich/theme.py:542` / `components/rich/markdown.py:310` |
| `markdown.block_quote` | `grey1` | `#667e90` | `#99aabb` | — / — | `components/rich/theme.py:543` / 接线待核实 |

## prompt-toolkit：class 规则及使用入口

| Class | Palette 字段 | 浅色规则 | 深色规则 | 解析后的前/背景对比（浅 / 深） | 声明 / 使用入口 |
|---|---|---|---|---|---|
| `pointer` | `green` | `fg:#00875f` | `fg:#4fb06c` | — / — | `input/pt_theme.py:89` / `terminal/ask_user_question.py:504`、`command/provider_manager.py:172` 等（8 处） |
| `highlighted` | `green` | `fg:#00875f` | `fg:#4fb06c` | — / — | `input/pt_theme.py:90` / `terminal/ask_user_question.py:508`、`command/provider_manager.py:183` 等（14 处） |
| `msg` | — | 继承 | 继承 | — / — | `input/pt_theme.py:91` / `terminal/ask_user_question.py:537`、`command/copy_cmd.py:104` 等（22 处） |
| `meta` | `grey1` | `fg:#667e90` | `fg:#99aabb` | — / — | `input/pt_theme.py:92` / `terminal/ask_user_question.py:442`、`command/auth_selector.py:48` 等（71 处） |
| `tool.result` | `grey_green` | `fg:#96a096` | `fg:#6d8672` | — / — | `input/pt_theme.py:93` / `input/prompt_status_bar.py:80`、`input/prompt_toolkit.py:598` 等（6 处） |
| `thinking` | `grey2` | `italic fg:#93a4b1` | `italic fg:#778899` | — / — | `input/pt_theme.py:96` / `renderer.py:1619` |
| `metadata.footer` | `grey2` | `fg:#93a4b1` | `fg:#778899` | — / — | `input/pt_theme.py:97` / `input/prompt_toolkit.py:1375` |
| `text` | `grey2` | `fg:#93a4b1` | `fg:#778899` | — / — | `input/pt_theme.py:98` / `terminal/ask_user_question.py:61`、`command/fork_session_cmd.py:259` 等（21 处） |
| `question` | — | `bold` | `bold` | — / — | `input/pt_theme.py:99` / `terminal/ask_user_question.py:480`、`command/provider_manager.py:156` 等（6 处） |
| `submit_option` | — | `bold` | `bold` | — / — | `input/pt_theme.py:100` / `terminal/ask_user_question.py:663`、`command/provider_manager.py:227` 等（3 处） |
| `warning` | `yellow` | `fg:#b8860b` | `fg:#e8b040` | — / — | `input/pt_theme.py:101` / `terminal/ask_user_question.py:538` 等（4 处） |
| `frame.border` | `grey3` | `fg:#c4ced4` | `fg:#545c6c` | — / — | `input/pt_theme.py:106` / `terminal/selector.py:490` |
| `frame.label` | `grey2` | `italic fg:#93a4b1` | `italic fg:#778899` | — / — | `input/pt_theme.py:107` / 接线待核实 |
| `preview_border` | `grey3` | `fg:#c4ced4` | `fg:#545c6c` | — / — | `input/pt_theme.py:108` / `terminal/ask_user_question.py:604` 等（7 处） |
| `preview_content` | — | 继承 | 继承 | — / — | `input/pt_theme.py:109` / `terminal/ask_user_question.py:612` |
| `search_prefix` | `grey1` | `fg:#667e90` | `fg:#99aabb` | — / — | `input/pt_theme.py:111` / `terminal/selector.py:558` |
| `search_placeholder` | `grey1` | `italic fg:#667e90` | `italic fg:#99aabb` | — / — | `input/pt_theme.py:112` / `terminal/ask_user_question.py:671`、`terminal/selector.py:555` |
| `search_input` | — | 继承 | 继承 | — / — | `input/pt_theme.py:113` / `terminal/selector.py:568` |
| `search_success` | `green` | `noinherit fg:#00875f` | `noinherit fg:#4fb06c` | — / — | `input/pt_theme.py:114` / 接线待核实 |
| `search_none` | `red` | `noinherit fg:#b83838` | `noinherit fg:#d75f5f` | — / — | `input/pt_theme.py:115` / 接线待核实 |
| `question_tab_inactive` | `grey1` | `reverse fg:#667e90` | `reverse fg:#99aabb` | — / — | `input/pt_theme.py:117` / `terminal/ask_user_question.py:444`、`task_browser.py:124` 等（4 处） |
| `question_tab_active` | `green` | `reverse bold fg:#00875f` | `reverse bold fg:#4fb06c` | — / — | `input/pt_theme.py:118` / `terminal/ask_user_question.py:444`、`task_browser.py:124` 等（4 处） |
| `placeholder` | `grey1` | `italic fg:#667e90` | `italic fg:#99aabb` | — / — | `input/pt_theme.py:120` / `input/prompt_toolkit.py:177` 等（5 处） |
| `prompt-suggestion` | `grey1` | `fg:#667e90` | `fg:#99aabb` | — / — | `input/pt_theme.py:126` / `input/prompt_toolkit.py:869` |
| `placeholder-hint` | `grey2` | `fg:#93a4b1` | `fg:#778899` | — / — | `input/pt_theme.py:127` / `input/prompt_toolkit.py:870` |
| `prompt` | `magenta` | `bold fg:#9a508a` | `bold fg:#b87ab0` | — / — | `input/pt_theme.py:128` / `input/prompt_toolkit.py:104` |
| `prompt.running` | `cyan` | `bold fg:#2a9090` | `bold fg:#4db8b8` | — / — | `input/pt_theme.py:129` / `input/prompt_toolkit.py:105` |
| `prompt.bash` | `green` | `fg:#00875f` | `fg:#4fb06c` | — / — | `input/pt_theme.py:130` / `input/input_highlighter.py:160`、`input/prompt_toolkit.py:106` |
| `input.slash` | `purple` | `bold fg:#5f5fb7` | `bold fg:#9090cc` | — / — | `input/pt_theme.py:131` / `input/input_highlighter.py:162` |
| `input.at` | `purple` | `italic fg:#5f5fb7` | `italic fg:#9090cc` | — / — | `input/pt_theme.py:132` / `input/input_highlighter.py:166` |
| `input.skill` | `purple` | `bold fg:#5f5fb7` | `bold fg:#9090cc` | — / — | `input/pt_theme.py:133` / `input/input_highlighter.py:166` |
| `input.marker` | `blue` | `fg:#2d6ba8` | `fg:#5b9fd4` | — / — | `input/pt_theme.py:134` / `input/input_highlighter.py:21` |
| `input.rule.btw` | `magenta` | `fg:#9a508a` | `fg:#b87ab0` | — / — | `input/pt_theme.py:135` / `input/prompt_toolkit.py:107` |
| `user.input` | `magenta` | `fg:#9a508a` | `fg:#b87ab0` | — / — | `input/pt_theme.py:136` / `input/prompt_status_bar.py:481` |
| `user.input.rule` | `grey2` | `fg:#93a4b1` | `fg:#778899` | — / — | `input/pt_theme.py:137` / 接线待核实 |
| `completion-menu` | — | `bg:default` | `bg:default` | — / — | `input/pt_theme.py:139` / 接线待核实 |
| `completion-menu.border` | — | `bg:default` | `bg:default` | — / — | `input/pt_theme.py:140` / 接线待核实 |
| `completion-menu.completion` | — | `bg:default fg:default` | `bg:default fg:default` | — / — | `input/pt_theme.py:141` / `input/completion_menu.py:202` |
| `completion-menu.meta.completion` | `grey1` | `bg:default fg:#667e90` | `bg:default fg:#99aabb` | — / — | `input/pt_theme.py:142` / `input/completion_menu.py:203` |
| `completion-menu.completion.current` | `green` | `noreverse bg:default fg:#00875f` | `noreverse bg:default fg:#4fb06c` | — / — | `input/pt_theme.py:143` / `input/completion_menu.py:198` |
| `completion-menu.meta.completion.current` | `green` | `bg:default fg:#00875f` | `bg:default fg:#4fb06c` | — / — | `input/pt_theme.py:144` / `input/completion_menu.py:199` |
| `scrollbar.background` | — | `bg:default` | `bg:default` | — / — | `input/pt_theme.py:145` / 接线待核实 |
| `scrollbar.button` | — | `bg:default` | `bg:default` | — / — | `input/pt_theme.py:146` / 接线待核实 |
| `separator` | `grey2` | `fg:#93a4b1` | `fg:#778899` | — / — | `input/pt_theme.py:148` / `command/fork_session_cmd.py:56`、`command/rewind_cmd.py:36` 等（6 处） |
| `separator.highlighted` | `green` | `fg:#00875f` | `fg:#4fb06c` | — / — | `input/pt_theme.py:149` / 接线待核实 |
| `fork.excluded` | `grey2` | `fg:#93a4b1` | `fg:#778899` | — / — | `input/pt_theme.py:150` / `command/fork_session_cmd.py:54` |
| `fork.selected-separator` | `green` | `fg:#00875f` | `fg:#4fb06c` | — / — | `input/pt_theme.py:151` / `command/fork_session_cmd.py:57` |
| `lines` | `grey3` | `fg:#c4ced4` | `fg:#545c6c` | — / — | `input/pt_theme.py:155` / `input/prompt_toolkit.py:1333`、`terminal/selector.py:160` 等（4 处） |
| `assistant` | `blue` | `fg:#2d6ba8` | `fg:#5b9fd4` | — / — | `input/pt_theme.py:156` / `command/fork_session_cmd.py:53`、`command/rewind_cmd.py:62` 等（4 处） |
| `skill.project` | `magenta` | `fg:#9a508a` | `fg:#b87ab0` | — / — | `input/pt_theme.py:158` / `input/completers.py:54`、`input/completion_menu.py:139` |
| `skill.user` | `blue` | `fg:#2d6ba8` | `fg:#5b9fd4` | — / — | `input/pt_theme.py:159` / `input/completers.py:55`、`input/completion_menu.py:140` |
| `skill.system` | `yellow` | `fg:#b8860b` | `fg:#e8b040` | — / — | `input/pt_theme.py:160` / `input/completers.py:56`、`input/completion_menu.py:141` |
| `accent.red` | `red` | `fg:#b83838` | `fg:#d75f5f` | — / — | `input/pt_theme.py:162` / `command/provider_manager.py:180` |
| `accent.green` | `green` | `fg:#00875f` | `fg:#4fb06c` | — / — | `input/pt_theme.py:163` / `command/auth_selector.py:52`、`command/provider_manager.py:180` 等（10 处） |
| `accent.yellow` | `yellow` | `fg:#b8860b` | `fg:#e8b040` | — / — | `input/pt_theme.py:164` / `command/auth_selector.py:54`、`terminal/selector.py:155` 等（4 处） |
| `accent.blue` | `blue` | `fg:#2d6ba8` | `fg:#5b9fd4` | — / — | `input/pt_theme.py:165` / `input/prompt_toolkit.py:918`、`terminal/selector.py:180` 等（6 处） |
| `accent.cyan` | `cyan` | `fg:#2a9090` | `fg:#4db8b8` | — / — | `input/pt_theme.py:166` / 接线待核实 |
| `accent.magenta` | `magenta` | `fg:#9a508a` | `fg:#b87ab0` | — / — | `input/pt_theme.py:167` / `command/copy_cmd.py:104` |
| `accent.purple` | `purple` | `fg:#5f5fb7` | `fg:#9090cc` | — / — | `input/pt_theme.py:168` / 接线待核实 |
| `accent.orange` | `orange` | `fg:#c96542` | `fg:#e69a4a` | — / — | `input/pt_theme.py:169` / 接线待核实 |
| `picker.suggested` | `yellow_background` | `bg:#fdf0d8` | `bg:#423720` | — / — | `input/pt_theme.py:174` / `terminal/selector.py:195` |
| `picker.suggested.badge` | `yellow` | `bold fg:#b8860b` | `bold fg:#e8b040` | 2.89 / 5.96 | `input/pt_theme.py:175` / `terminal/selector.py:195` |
| `history.selected` | `grey_background` | `bg:#f0f0f0` | `bg:#383a3c` | — / — | `input/pt_theme.py:176` / `../cli/history.py:210` |

## 子代理身份：纯前景与前景配底共用同一组色

| 顺序 | Palette 字段 | 浅色 | 深色 | 前/背景内对比（浅 / 深） |
|---|---|---|---|---|
| 1 | `cyan`、`cyan_background` | `#2a9090 on #ecf7f7` | `#4db8b8 on #2c3e3e` | 3.50 / 4.75 |
| 2 | `green`、`green_sub_background` | `#00875f on #ecf7ec` | `#4fb06c on #2c4336` | 4.12 / 3.95 |
| 3 | `blue`、`blue_sub_background` | `#2d6ba8 on #ecf1f9` | `#5b9fd4 on #2c3846` | 4.90 / 4.18 |
| 4 | `purple`、`purple_background` | `#5f5fb7 on #f5ecf9` | `#9090cc on #383448` | 4.79 / 4.02 |
| 5 | `orange`、`orange_background` | `#c96542 on #f9f3ec` | `#e69a4a on #46382c` | 3.51 / 4.88 |
| 6 | `deep_blue`、`deep_blue_background` | `#244f7a on #e9eff6` | `#7c9bd1 on #29364d` | 7.33 / 4.32 |
| 7 | `yellow`、`yellow_background` | `#b8860b on #fdf0d8` | `#e8b040 on #423720` | 2.89 / 5.96 |

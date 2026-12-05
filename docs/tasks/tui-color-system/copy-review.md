# Klaude TUI 文案审查

结论：优先让提示说清楚用户按键后的结果。旧的 `Steer the main agent` 只出现在运行中的空输入框；一开始输入就消失，也没有解释 `enter` 和 `alt-enter` 的区别。

## 输入区用两种投递时机解释两个按键

- 第一版移除固定占位，普通运行态页脚显示 `enter to send at next step · alt-enter for task end`。窄屏按动作拆行，特别窄时用短文案；高度不足时提示先让位。
- 帮助补足时机：`enter` 把普通消息送到当前任务下一个可接收消息的步骤，不中断已经在运行的工具；`alt-enter` 把消息留到当前任务准备收尾时，通常接着同一任务处理。避免使用 `now` 或承诺另起任务。
- 空闲提交沿用 `send`。旁问用 `tab for a side question`、`tab back to task input` 和 `enter to ask`；队列用 `↑` 或 `alt-↑ to move messages to input`。帮助和页脚沿用小写键名。
- 普通补全优先提示 `enter to accept`，即使尚未选中候选；旁问有正文才显示 `enter to ask`。退出和其他本地命令不提示延后投递。空闲输入建议沿用原行为。
- 第一版验证：全量 TUI 测试 **1956 通过、1 跳过**，覆盖窄屏、矮屏及旁问补全优先级。实装后的 Rex 人工巡检尚未做。

## 高优先级：按键结果和恢复路径要写对

| 严重度 | 位置 | 现有文案 | 待确认文案 | 原因 |
|---|---|---|---|---|
| 高 | `src/klaude_code/tui/input/shortcut_overlay.py:29`；`src/klaude_code/tui/input/key_bindings.py:887` | `interrupt / rewind` | `interrupt current task; queued messages may continue`；双 `esc` 用 `open rewind` | 运行时中断当前任务后队列仍可继续；空闲且输入为空时，双 `esc` 只打开回退选择器。 |
| 高 | `src/klaude_code/tui/task_panel.py:154` | `Stop this task` | `Stop “{task_name}”?`；`Cancel` / `Stop task` | 当前选中后确认这一行会直接停止任务。增加确认涉及交互变更，另行确认。 |
| 高 | `src/klaude_code/tui/task_panel.py:47`；`src/klaude_code/tui/components/background_tasks.py:360` | `Refresh failed; showing last snapshot`；`Task not found in this owner session` | `Could not load task output. Retrying…`；`Task not found in this session. Run /tasks list to find the task ID.` | 输出预览读取失败不代表任务列表没刷新；找不到 ID 时可以指向实际恢复命令。 |
| 高 | `src/klaude_code/tui/runner.py:1077` | `Stop running tasks, save this session, and exit?` | `Exit Klaude and stop active work?`；说明保存会话历史，并停止当前轮次及本进程启动的后台任务。 | 原文容易让人只联想到 `/tasks`，也没有区分保存历史与保留执行进度。继续默认停留在会话。 |

## 中优先级：给旁问和空态一个下一步

| 严重度 | 位置 | 现有文案 | 待确认文案 | 原因 |
|---|---|---|---|---|
| 中 | `src/klaude_code/tui/task_browser.py:121`；`src/klaude_code/tui/terminal/selector.py:535` | `No matching tasks` / `(no match)` | `No tasks in this view. ←/→ to switch task type · tab to switch status`；搜索为空结果用 `No matches for “{query}”. esc to clear search` | 没有任务、当前类型或状态为空、搜索无匹配是不同原因。清搜索提示只用在 `esc` 确实有此绑定的选择器。 |

审计范围和验证：检查了本地英文占位、页脚、帮助、队列、任务列表、选择器和本地错误提示；这些字符串直接定义在 Python，Web 的词库不参与。任务面板、runner、禁用选项和任务渲染定向用例 **77 通过**。未审第三方错误正文、模型生成文本。表中条目不在第一版范围。
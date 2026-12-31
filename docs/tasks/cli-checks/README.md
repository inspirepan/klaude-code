# CLI 诊断与本轮检查

1. `blood/runtime/changes.blood` 按本轮起点读取文件工具记录和本会话 Shell 快照。运行时显示增量，结束后读取保存的文件摘要。无法识别的命令、复合管道和外部文件修改不计入。
2. `blood/cli/doctor.blood` 只做本地检查。凭据存在不代表远端可用。
3. `blood/headless/wait.blood` 在 stderr 输出主会话用量。耗时包括等待轮询。子会话、标题和建议不计入。
4. 本地验证通过。原生 581 项，ACP 与 runtime 85 项，`make lint` 通过。首次 Shell 存储测试超时，复跑通过。tmux 隔离目录和回环模型实测 86 列显示运行中、成功和失败，42 列下一轮清空。
5. [备用屏幕与输入](../blood-port/progress.md)整合后通过 `make lint test-blood` 和 `make check-context`。原生 596 项，ACP 与 runtime 85 项。tmux 配回环模型实测 92 和 42 列、两种屏幕、旁问延迟回填与恢复、Ctrl-O 展开、灰字接受和部分提交、两项快捷键各三次。未覆盖安装或发布。
6. 本轮用量与 recap 独立。五项界面调整后 `make lint test-blood` 通过，原生 611 项，ACP 与 runtime 85 项。Rex 浅深色配回环模型实测文件编辑、同命令失败后重跑、45 列候选、14 行草稿完整提交和下一轮清空。手动 `/recap` 仅在浅色验证，未等待自动回顾。

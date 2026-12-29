# 工具执行顺序回归

在仓库根目录使用已缓存的编译器、依赖和 Python 环境。

```sh
scripts/blood-bootstrap --offline -- test -k ReadRepeat
scripts/blood-bootstrap --offline -- test -k ToolLongRunningEvent
scripts/blood-build --offline --dev
uv run --offline --no-sync python -m pytest tests/blood/sequence/compare.py -q
```

可用 `KLAUDE_PROCESS_BINARY` 指定已编译的 CLI。差分测试使用临时 HOME、独立工作目录和回环 HTTP 服务，比较 Python 与 Blood 实际写入的工具调用 ID、状态与正文。

1. 重复读取按单次用户任务计数。检查参数键序、读区间、文件替换、输出或状态变化、跨模型步骤、未知工具及新一轮用户输入。
2. 人工挂起首条看图或搜索请求，确认后续独立请求已返回。原顺序提交，重复项等前一项提交，写入组等待上一组结束。
3. 中断时保留已完成的结果，其余标为 `aborted`，未启动的写入不能创建文件。检查子任务活动列表及最后一项工具状态。
4. 用可控时钟验证工具运行满 300 秒后只提示一次。排队、已完成和 `Agent` 调用不提示。

本地文件操作共用文件状态，按调用顺序执行。ACP 逐项审批和执行，另由 `tests/blood/acp/acp.test.mjs` 验证。搜索服务使用自定义本机端点，WebFetch 只测试无效 URL，网络下载另见 `tests/blood/retrieval/`。

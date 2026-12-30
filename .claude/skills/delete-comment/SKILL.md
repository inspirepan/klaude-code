---
name: delete-comment
description: 手动审计、清理代码注释并收紧基线。
disable-model-invocation: true
metadata:
  klaude-command: "true"
---

1. 运行 `node scripts/comments.mjs --json`，逐条核对源码和测试。保留解释器声明、许可和字面量。
2. 删掉复述与过时内容。借口先复现问题，再查重建单。把影响后续选择的理由合并到相关 ADR。按原路径、行号记录分类和去向。
3. 用反例保护行为，运行 `node scripts/comments.mjs --shrink` 和 `make lint test`。报告净删行数、问题链接和未验证项。

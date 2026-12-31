---
name: update-builtin-models
description: 从 models.dev 挑选新模型，检查已有模型差异，按需更新 Klaude 仓库的内置 YAML。仅用于仓库维护。
disable-model-invocation: true
metadata:
  klaude-command: "true"
---

# 更新内置模型

在 Klaude 仓库根目录运行。目标是 `assets/config/assets/builtin_config.yaml`。保留用户配置、凭据和无关的工作区改动。

1. 确认目标提供商和模型。用 `node scripts/builtin-models.mjs opencode-go` 列出候选和本地限制，替换示例中的提供商。若未指定模型，只列候选供选择。缺少 YAML 库时按 `docs/configuration.md` 单独安装解析器。
2. 在命令末尾加选中的模型 ID 预览。多个 ID 用空格分开，单个模型可加 `--name` 指定本地选择名。需要固定目录版本时用 `--catalog FILE` 读取同一份 models.dev v2 快照。
3. 核对提供商实际支持的协议、上下文和输出限制、视觉能力、推理档位和默认值、价格及路由。订阅和网关要单独核对可用性。目录中的基础价格不能替代峰值和阶梯计价。
4. 用户要求新增时，加 `--write` 写入选定条目。已存在的模型由脚本保护。若要求更新已有模型，核对上游差异后只编辑指定字段，检查 YAML 锚点的引用范围，保留本地别名与手调参数。
5. 检查 `git diff -- assets/config/assets/builtin_config.yaml`，运行 `node --test tests/blood/config/builtin-models.test.mjs` 和 `KLAUDE_ASSETS="$PWD/assets" klaude models --all --json`，核对模型及档位。报告改动与尚未验证的字段。按用户要求安装时运行 `make install-cli`。

# 原生升级

1. 主线在加载配置前调用 `upgrade.cli(args, command)`。args 不含命令名，command 默认为 `upgrade`，传入隐藏别名 `update` 时帮助和错误沿用该名称。版本取 `kc.version()`。返回 0 表示成功，1 表示检查或安装失败，2 表示参数错误。
2. 仅显式调用时联网。开发仓的 `--check` 只读本地 `git rev-list HEAD`，与 `inspirepan/klaude-code` 的 `main` 比较。其他安装检查 GitHub 最新稳定发行版。开发构建和非标准布局须手动重建。
3. 原生安装要求 `bin/klaude` 和 `share/klaude-code/`。用 `curl` 取同一标签下的平台包和同名 `.sha256`，Blood 验摘要，系统 `tar` 检查并解包。只允许稳定三段版本，禁止降级。替换前后均运行 `--version`。替换出错时回滚，回滚失败时保留备份并报告路径。

## 已验证

- macOS arm64，Blood 0.0.26。`scripts/blood-module upgrade` 共 11 项，含 1 项公共测试。隔离副本的 release、ASan、UBSan 同样通过。
- `node tests/blood/upgrade/check.mjs [CLI路径]` 在临时 HOME 和安装前缀内模拟 GitHub 与 Git。未传路径时编译测试入口。已用测试入口跑通 dev 和 release，覆盖两个命令、只检查、旧版、缺件、错误来源、校验失败、拒绝脚本和链接、回滚与成功替换。
- 临时旧版入口 2.43.9 已更新到 `scripts/blood-package` 本地生成的 2.44.0 包。程序、内置配置和 Web 首页逐字节核对通过，`models --all --json` 返回 47 个模型。

## 接线与验证边界

- 完整 CLI 已在 macOS arm64、Debian 13 arm64 与仿真 x86-64 上跑通模拟更新、校验与回滚。原生发布包与源代码共用 `scripts/blood-package` 布局。
- 未连接真实 GitHub 升级服务。回滚覆盖进程能捕获的错误，强制终止后需手动检查安装目录。

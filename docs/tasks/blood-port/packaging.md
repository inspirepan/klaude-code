# Blood 构建与安装

## 从干净检出构建

1. macOS arm64 需要 Xcode Command Line Tools。Linux arm64 和 x86-64 需要 Clang 16+、系统 C 开发文件和 libcurl 开发包。两端都需要 Git、curl、Node.js、pnpm 或 npm。
2. 从仓库根目录运行。首次准备工具链与依赖需要联网。

   ```sh
   make blood
   ./build/klaude --version
   ./build/klaude
   ```

   - `make blood-check test-blood` 检查清单和源码，构建 CLI，运行 Blood 原生测试和 Node.js 进程测试。
   - `make compare-blood` 使用 Python 3.13+、uv 和 tmux，在隔离目录中对照两版。固定域名拦截用例依赖 macOS 沙箱。
   - `make blood-package` 生成原生压缩包和校验文件。`make verify-blood` 跑完以上三组检查与打包。
   - `make install` 默认构建并安装 Blood 版。用 `make install-python` 切回 uv 管理的可编辑 Python 版。`make pre-push` 检查两套实现。

3. `scripts/blood-build [--dev|--release] [-o PATH]` 默认 release 到 `build/klaude`。编译成功才替换目标。
   - 自动调用 `scripts/blood-bootstrap`。首次下载 Blood 0.0.26 到 `build/toolchain`，先核对官方归档 SHA-256。已有工具链可设 `BLOOD` 指向编译器。
   - `blood pkg fetch` 校验 `blood/package.lock`。后续编译用 `--frozen`。可单独执行 `scripts/blood-bootstrap -- check` 或 `scripts/blood-bootstrap -- test`。
4. 离线重建用 `scripts/blood-build --offline` 或 `BLOOD_OFFLINE=1`。尚无 `build/toolchain` 时可通过 `BLOOD_ARCHIVE` 指定官方 tar.gz。
   - `BLOOD_CACHE_DIR` 使用仓库外的绝对路径，默认沿用编译器缓存。也可单独指定 `BLOOD_PKG_CACHE` 指向已填充的 `v1/pkgs`。
   - 镜像缓存需沿用原 `BLOOD_PKG_OFFICIAL_REPO`，本地镜像使用物理绝对路径。离线模式校验已缓存的内容与来源记录。
   - 已有完整 pnpm 缓存时，在前端安装命令加 `--offline`。已有构建好的 Web 资源时可跳过前端构建。

## 本地安装和发布包共用同一布局

从源码安装用 `make install`。默认前缀为 `~/.local`，可用 `make install PREFIX="$HOME/.local/klaude-blood"` 分开安装。

- `bin/klaude-code` 是指向 `klaude` 的相对链接。把前缀下的 `bin` 加入 PATH 即可使用两个命令。更新源码后重新运行 `make install`。
- 覆盖 uv 的入口时保留 Python 环境。uv 仍记录原来的命令路径，后续卸载 uv 工具可能移除这两个入口，重新运行 `make install` 可恢复。
- `make install-python` 使用 `uv tool install --force -e .` 恢复两个入口。设置过 `UV_TOOL_BIN_DIR` 时沿用该路径，否则写入 `PREFIX` 下的 `bin`。PyPI 继续提供 Python 版。

1. `scripts/blood-package [--binary FILE] [--output-dir DIR]` 默认使用 `build/klaude`，输出到 `dist/`。外部编译器打包时保留 `BLOOD` 以读取发行许可。
   - `klaude-code-<version>-<platform>.tar.gz` 和同名 `.tar.gz.sha256`。校验文件为 SHA-256、两个空格、归档文件名和换行。
   - 版本取自 `blood/package.blood`，须与程序 `--version` 一致。平台由 `scripts/blood-bootstrap --platform` 给出。
2. `scripts/blood-package --prefix DIR` 安装到显式前缀，重复安装覆盖同名文件，保留其他文件。升级接入时应先校验归档，再解压到新前缀，无须去掉首层目录。
   - `bin/klaude` 为原生程序。相邻的 `share/klaude-code/` 包含配置、提示词、工具说明、两项内置技能、Web 静态文件和许可。
   - 开发资源默认在 `src/klaude_code/`。可用 `KLAUDE_ASSETS` 指定同布局的资源根。安装后无需该变量、Python、Node 或 Blood。

## 已验证和待验证

1. macOS arm64 隔离 HOME 实测，官方冷启动、离线缓存及本地归档三条路径通过。相同源码的冷、暖 release 二进制一致。相同输入重复打包的 SHA-256 一致。
   - 锁定的 25 个依赖均已通过工具链校验及离线复构。
   - Node 26.11、pnpm 12.10 从空目录按锁安装，联网和离线生成的 Web 资源逐文件一致。
   - Node 26.15.1、pnpm 12.31.0 在干净源码目录离线构建，类型检查和 157 项 Web 测试通过。
2. `node tests/blood/package/check.mjs --build` 在临时副本离线构建。覆盖归档校验失败、仓内缓存、锁不匹配、缺少工具说明或 Web 入口、保留旧产物。也可传入已构建的二进制路径，只验证打包和安装。
3. 本地前缀与解压产物逐文件一致。隔离 PATH 验证模型、CLI 指南、ACP 同步技能及保留用户修改和删除。HTTP 核对 87 个 Web 文件、系统提示词和工具说明。
4. macOS 上用隔离 HOME 实测从 uv 切到 Blood、切回 Python、再次安装 Blood 和重复安装。两条命令均可用，原生安装资源与解压版逐文件相同。`tests/blood/package/install.sh` 覆盖默认路径、含空格的自定义路径、保留旧启动脚本和离开仓库后的资源加载。
5. Debian 13 ARM64 离线容器中验证发行构建、ACP、MCP、PTY、打包和模拟升级回滚。x86-64 在 OrbStack 仿真环境通过检查、原生测试、发行构建、模型列表、ACP、运行时、Web、打包及模拟升级回滚。未在物理 x86-64 机器验证，未发布。
   - x86-64 仿真中曾遇到 Blood 并行测试停止推进。使用 `BLOOD_JOBS=1 scripts/blood-bootstrap --offline -- test --engine native` 能完成全部 495 项。原因未定位。

# 安装、升级、回滚与发版指南

`sub-auto-router` 采用四目录软件化布局，将程序运行态、命令入口、用户配置与运行状态彻底分离。开发源码仓库的分支切换、拉取或清理不会影响本机已安装的 CLI 与常驻 LaunchAgent 服务。

## 四目录布局约定

| 职责 | 默认路径 | 覆写环境变量 | 升级/回滚 | 默认卸载 |
| --- | --- | --- | --- | --- |
| 程序运行态 | `~/.local/share/sub-auto-router/` | `SUB_ROUTER_INSTALL_DIR` / `XDG_DATA_HOME` | 版本化目录 + 原子软链切换 | 删除 |
| 命令入口 | `~/.local/bin/{sub-auto-router,sar}` | `SUB_ROUTER_BIN_DIR` | 软链指向 `current/.venv/bin/*` | 仅删除指向本安装目录的软链 |
| 用户配置 | `~/.config/sub-auto-router/profiles.yaml` | `SUB_ROUTER_CONFIG` | **严格保留** | **严格保留**（需 `--purge-config` 才删） |
| 运行状态 | `~/.local/state/sub-auto-router/` | `SUB_ROUTER_STATE_DIR` | **严格保留** | **严格保留**（需 `--purge-state` 才删） |

运行态目录内部结构：

```text
~/.local/share/sub-auto-router/
├── releases/
│   ├── v0.1.0/          # 完整运行资产 + VERSION + 独立 .venv/
│   └── v0.1.1/
├── current -> releases/v0.1.1   # 原子切换的当前生效版本
└── previous -> releases/v0.1.0  # 上一版本，供无参 rollback 一键回退
```

每个 `releases/<ver>/` 都包含完整的 `src/`、`config/profiles.example.yaml`、`pyproject.toml`、`uv.lock`、`scripts/`、`launchd/`、`launchd_script/`、`integrations/`、`VERSION` 与通过 `uv sync --locked --no-dev` 构建的独立 `.venv/`。即使在无关目录且没有用户配置时执行 `sub-auto-router` 或 `sar`，也能定位到该版本自带的只读示例配置。

## `install.sh` 生命周期命令

前置条件：Python `>= 3.12` 与 [`uv`](https://docs.astral.sh/uv/)。

### 安装

```bash
# 从 GitHub Releases 安装最新版本（默认下载 tarball + SHA256SUMS.txt 并校验）
./install.sh install

# 安装指定版本并同时安装/接管 macOS LaunchAgent
./install.sh install --version v0.1.0 --with-service

# 从本地源码目录安装（离线调试）
./install.sh install --from-local

# 从离线压缩包安装（同目录存在 SHA256SUMS.txt 时会自动校验）
./install.sh install --from-archive ./sub-auto-router-v0.1.0.tar.gz --checksums ./SHA256SUMS.txt
```

安装过程中若下载、SHA-256 校验、解压、`uv sync` 或冒烟检查任一步骤失败，脚本会清理临时目录，**不会切换 `current` 软链**。

### 升级

```bash
# 升级到 GitHub Releases 最新版本（已是当前版本且未传 --force 时零副作用退出）
./install.sh upgrade

# 从本地源码目录打包新版本并切换
./install.sh upgrade --from-local

# 自定义保留版本数（默认保留最近 5 个版本，永不清理 current 与 previous）
./install.sh upgrade --keep 3
```

### 回滚

```bash
# 一键回退到 previous 指向的上一版本
./install.sh rollback

# 回退到指定已安装版本
./install.sh rollback v0.1.0
```

升级与回滚在 macOS 上通过临时软链 + `mv -h -f`（Linux 上为 `mv -Tf`）原子替换 `current`，并更新 `previous`；若检测到已安装且指向 `current` 的 LaunchAgent，会自动执行 `launchctl kickstart -k` 重启生效。

### 状态查看

```bash
./install.sh status
```

输出安装目录、当前与上一版本、已安装版本列表、`sub-auto-router` / `sar` 软链状态、配置/状态目录与 LaunchAgent 状态。未安装时也会友好提示并以 `0` 退出。

### 卸载

```bash
# 默认卸载：停止并移除归属本安装目录的 LaunchAgent、命令软链与运行态目录
# 严格保留 ~/.config/sub-auto-router/profiles.yaml 与 ~/.local/state/sub-auto-router/
./install.sh uninstall

# 如需同时清除配置或状态目录，显式传入对应参数
./install.sh uninstall --purge-config --purge-state
```

## LaunchAgent 路径解耦

`launchd_script/install_and_start_service.sh` 会保留逻辑路径（例如 `~/.local/share/sub-auto-router/current`），不会用 `realpath` / `resolve()` 将其展平为某个具体 `releases/<ver>` 物理路径。因此：

- 从旧源码仓 plist 迁移时，只需执行一次：
  ```bash
  SUB_ROUTER_SERVICE_ROOT="$HOME/.local/share/sub-auto-router/current" \
    "$HOME/.local/share/sub-auto-router/current/launchd_script/install_and_start_service.sh" --replace
  ```
  或直接使用 `./install.sh install --with-service`。
- 后续每次 `upgrade` 或 `rollback` 无需重写 plist，切换 `current` 软链后重启服务即可生效。
- `scripts/run_router_foreground.sh` 会优先直接 `exec "$ROOT_DIR/.venv/bin/sub-auto-router" serve`，避免常驻启动时的 `uv` 锁检查开销；仅在开发目录尚无 `.venv/bin/sub-auto-router` 时回退到 `uv run --locked`。

## 自动化发版流程（GitHub Releases）

仓库已提供 `.github/workflows/release.yml`：

1. 更新 `pyproject.toml` 中的 `version` 并提交合入 `main`。
2. 推送匹配的 `v*` tag：
   ```bash
   git tag v0.1.1
   git push origin v0.1.1
   ```
3. GitHub Actions 自动执行：
   - 运行 `bash scripts/dev/checks.sh`；
   - 校验 tag（去掉 `v` 前缀）与 `pyproject.toml` 的 `version` 一致；
   - 打包纯净运行目录 `sub-auto-router-<tag>.tar.gz`（含 `VERSION` 文件）与 `uv build` 产物（`.whl` / `.tar.gz`）；
   - 生成 `SHA256SUMS.txt`；
   - 使用 `install.sh install --from-archive ... --checksums ...` 做一次隔离沙盒冒烟安装；
   - 创建 GitHub Release 并上传全部产物与自动生成的 Release Notes。

也可在 Actions 页面通过 `workflow_dispatch` 触发 dry-run，只验证构建与冒烟安装而不发布正式 Release。

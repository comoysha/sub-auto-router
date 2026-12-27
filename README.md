# Sub Auto Router

面向多 AI 包月订阅 CLI 的本地自动路由与额度监控工具（Python CLI + 极简本地 Web 面板）——像 Clash / Stash 管理代理节点一样，按场景优先级自动选择可用订阅并跳过耗尽或失效节点，**运行时零 AI 消耗**。

## 支持的 5 家 CLI

| 供应商 | CLI 标识 | 说明 |
| --- | --- | --- |
| **Codex** | `codex` | OpenAI Codex CLI（支持 `reasoning_effort` 参数透传） |
| **Kimi** | `kimi` | Kimi CLI |
| **Grok** | `grok` | Grok Build CLI |
| **Antigravity** | `antigravity` | Antigravity CLI |
| **Claude Code** | `claude` | Anthropic Claude Code CLI |

各供应商 Probe 与执行适配器完全隔离：单个 CLI 未安装、未登录或探测异常不会影响其他供应商与主路由流程。

## 快速安装

环境要求：Python `>= 3.12` 与 [`uv`](https://docs.astral.sh/uv/)。

### 方式一：软件化安装（推荐，与源码仓解耦）

使用仓库根目录的 `install.sh` 将运行态隔离安装到 `~/.local/share/sub-auto-router/{releases/<ver>,current}`，并在 `~/.local/bin/` 下维护 `sub-auto-router` 与 `sar` 命令入口，升级/回滚/默认卸载均严格保留用户配置与运行状态：

```bash
# 从 GitHub Releases 安装最新版本并校验 SHA-256
./install.sh install

# 或从本地源码目录离线安装（并可选接管 macOS LaunchAgent）
./install.sh install --from-local --with-service

# 常用生命周期命令
./install.sh status
./install.sh upgrade
./install.sh rollback
./install.sh uninstall
```

完整四目录布局、环境变量覆写、离线安装包校验、LaunchAgent 逻辑路径迁移及打 tag 发版流程见 [docs/release-and-install.md](docs/release-and-install.md)。

### 方式二：从源码开发运行

```bash
# 1. 克隆仓库并进入目录
git clone https://github.com/comoysha/sub-auto-router.git
cd sub-auto-router

uv sync --locked
uv run --locked python -m unittest discover -s tests -v

mkdir -p ~/.config/sub-auto-router
cp -n config/profiles.example.yaml ~/.config/sub-auto-router/profiles.yaml
uv run --locked sar profiles validate
```

## `profiles.yaml` 配置说明

默认读取 `~/.config/sub-auto-router/profiles.yaml`，也可用 `SUB_ROUTER_CONFIG` 或 `sar --config <file>` 指定。每个 profile 是一条模型链。下面是 [完整示例配置](config/profiles.example.yaml) 的节选。

```yaml
version: 1
defaults:
  profile: coding
  reserve_pct: 5
  cooldown_seconds: 900
alerts:
  feishu_enabled: false
  warn_remaining_pct: 15
  dedup_seconds: 1800

profiles:
  # 顺序回退（fallback）：严格按列表顺序选择第一个健康且未冷却的节点
  coding:
    strategy: fallback
    candidates:
      - provider: codex
        model: gpt-6.2-sol
        reasoning_effort: low
      - provider: claude
        model: claude-sonnet-5-5
        reasoning_effort: low
      - provider: antigravity
        model: gemini-4-neon
        reasoning_effort: low

  # 节奏优先（burn-first）：优先消耗即将重置或剩余比例更充裕的窗口，减少包月额度浪费
  burn-quota:
    strategy: burn-first
    candidates:
      - provider: codex
        model: gpt-6.2-astra
        reasoning_effort: low
      - provider: claude
        model: claude-opus-5-5
        reasoning_effort: low
      - provider: kimi
        model: kimi-code/k3.1-pro
        reasoning_effort: low
      - provider: grok
        model: grok-4.7
        reasoning_effort: low
      - provider: antigravity
        model: gemini-4-carbon
        reasoning_effort: low
```

- **`strategy: fallback`**：按配置顺序依次检查，遇到未安装、额度耗尽、探测异常或冷却中的节点自动跳过。
- **`strategy: burn-first`**：结合各窗口剩余比例与重置周期，优先调度最需要消耗的订阅节点。
- **`reasoning_effort`**：针对支持推理强度参数的 CLI（如 Codex）透传 `low` / `medium` / `high`。

## CLI 子命令速查

```bash
# 查看所有供应商健康状态与各窗口剩余额度
uv run sub-auto-router status

# 仅模拟路由决策（不实际执行 CLI）
uv run sar pick coding --json

# 保留原有 CLI 参数透传入口
uv run sar run coding -- "修复登录页样式问题"

# 无状态任务从标准输入传入完整 prompt
uv run sar exec reading-prep --stdin < prompt.txt

# 启动本地 Web 面板与 API 服务（默认 http://127.0.0.1:8787）
uv run sub-auto-router serve

# 执行一次巡检并按规则触发飞书告警（适合配合 cron / launchd 定时运行）
uv run sub-auto-router watch

# 发送一条飞书测试卡片验证 Webhook 连通性
uv run sub-auto-router notify test
```

## 本地 Web 面板与 Tailscale `/usage`

启动 `sub-auto-router serve` 后：

- **本地 Web 面板**：浏览器打开 `http://127.0.0.1:8787`，查看各订阅节点健康度、窗口剩余额度、冷却状态与最近切换记录。支持浏览器标签页图标与 iOS 主屏幕图标。
- **状态 API**：`GET /api/status` 返回完整 JSON 状态（供 Web 面板与 SwiftBar 插件消费）。
- **移动端精简接口**：`GET /usage` 返回轻量汇总数据，适合配合 **Tailscale** 在局域网/手机端（如 iPhone 快捷指令）随时查询。

若通过 Tailscale 暴露到非本机网络，建议配置环境变量启用 Bearer 鉴权：

```bash
export SUB_ROUTER_TOKEN="replace-with-random-secret"
uv run sub-auto-router serve --host 0.0.0.0 --port 8787
```

请求时携带请求头：`Authorization: Bearer <SUB_ROUTER_TOKEN>`。

## 业务调用契约

### 管理模型链

在面板的「模型链」区域新建唯一链名，添加或移除候选，编辑订阅、模型及推理强度，再用上移和下移调整顺序。保存后，链会出现在「已保存的链」下拉框，刷新页面后仍可选择和编辑。预览使用最近一次保存的配置。按声明顺序执行的业务链使用 `fallback`。

示例配置包含 `reading-prep`（阅读准备）、`digest-cheap`（筛选和 frontmatter 共用）及 `digest-writer`（正文生成）。调用方在自己的配置中保存链名。每次回退都留在本次请求的链中，整条链耗尽会返回失败。候选模型需要在实际执行账户上可用。

### 非交互执行

M2 worker 以自身运行账户启动进程，并保证能找到装有依赖的路由器和供应商 CLI。可用 `uv run --locked sar exec reading-prep --stdin`，也可直接调用路由器 checkout 中的 `.venv/bin/sar exec reading-prep --stdin`。命令和 HTTP 常驻服务使用相同的 `SUB_ROUTER_CONFIG` 与 `SUB_ROUTER_STATE_DIR`，共享冷却及事件。默认状态目录为 `~/.local/state/sub-auto-router`。

| 项目 | 契约 |
| --- | --- |
| 输入 | UTF-8 文本写入 stdin 后关闭输入。长输入通过管道传递。供应商仍有各自的上下文长度限制。 |
| stdout 与 stderr | 默认 stdout 仅输出成功的最终文本。失败时 stdout 为空，stderr 提供诊断。成功时供应商也可能向 stderr 写进度。调用方按任务自己的 Markdown 或结构化格式校验内容。 |
| 退出状态 | `0` 表示获得非空回复，非零表示失败。`124` 表示执行超时，`126/127` 表示 CLI 无法启动，`1` 常见于未知链、链耗尽和空回复；也可能保留供应商的非零退出码。 |
| 回退 | 默认最多回退一次，可用 `--max-retries 0` 禁用。配额耗尽、限流和鉴权失效会写冷却并排除该供应商的所有候选。非交互执行超时后，可在剩余重试次数内切换到同链的下一供应商。超时只在本次执行内排除该供应商。其他普通执行错误直接返回。 |
| 超时 | 每次供应商执行默认 300 秒，可用 `--timeout SECONDS` 调整。外层任务需要为探测和可能的第二次尝试预留时间。 |
| 诊断 | `--json` 返回包含选路、执行尝试、输出及退出码的对象。日常业务使用默认纯文本；事件可通过 `GET /api/events` 或状态目录中的 `events.jsonl` 核验。 |
| 凭据 | 子进程清除常见的供应商 API 密钥、部分 API 地址覆盖和路由器服务令牌，复用执行账户的本地 CLI 登录配置。 |

Codex 与 Claude 使用官方单次执行入口。Grok 通过 `--prompt-file /dev/stdin`，Antigravity 通过 [stream-json](https://antigravity.google/docs/cli/headless/)，Kimi 通过 [ACP](https://moonshotai.github.io/kimi-code/en/reference/kimi-acp) 接收输入。Kimi ACP 的候选可配模型及供应商支持的推理档位，额外 CLI 参数只适用于支持它们的执行入口。路由器负责进程与选路，供应商 CLI 自行管理登录和会话。

### Prompt Delivery Transport Plugins

某些订阅 CLI 在单条消息上存在字节数硬上限，超出时会静默截断提示词尾部。路由器通过 `src/sub_auto_router/transports/` 提供可插拔的交付策略层，按字符编码、字节上限与模型族 glob 模式声明控制（内置 `passthrough` 与 `stream_json_chunked`）：

```yaml
providers:
  antigravity:
    enabled: true
    binary: agy
    reserve_pct: 5.0
    prompt_delivery:
      strategy: stream_json_chunked
      enabled: true
      encoding: utf-8
      max_input_bytes: 150000
      chunk_bytes: 150000
      models:
        - "*"
```

- **默认开箱策略**：未显式配置 `prompt_delivery` 时，`antigravity` 默认对全部模型（`"*"`）启用 `stream_json_chunked`（UTF-8 `150,000` 字节上限）；其他供应商保持 `passthrough` 不变。
- **按模型族配置与覆盖**：`prompt_delivery` 支持单条对象或按顺序匹配的规则列表（支持 `fnmatch` glob，如 `"gemini-*"`）。显式配置 `enabled: false` 会覆盖供应商默认策略并退回单轮 `passthrough`。
- **扩展自定义插件**：实现 `PromptTransport` 后调用 `sub_auto_router.transports.register_transport()` 即可注册新交付策略，并被 `validate_config()` 自动识别。

### 外部执行的 HTTP API

- `GET /api/pick?profile=reading-prep` 或 `POST /api/pick`，JSON 正文例如 `{"profile":"reading-prep","refresh":false}`。响应保留 `selected` 和 `skipped`，并在 `execution.orca` 提供受支持的 `agent`、`model` 与可选 `effort`。未选中时 `selected` 与 `execution` 均为 `null`，HTTP 仍返回 200。未知链返回 404。
- 失败后再次选路时，在查询参数或 POST 正文传 `exclude_provider`，例如 `{"profile":"reading-prep","exclude_provider":"codex"}`。该排除仅作用于本次选路。调用方保持链名，并自行限制这一类重试次数。
- `POST /api/report` 使用 `Content-Type: application/json`。必填 `profile`、`provider` 与 `outcome`，可选 `model` 与 `retry_after_seconds`，例如 `{"profile":"reading-prep","provider":"codex","outcome":"rate_limit","retry_after_seconds":60}`。反馈提供 `outcome`、`cooldown` 与 `notified`。供应商和模型必须属于该链。
- `quota_exhausted`、`rate_limit`（含 HTTP 429）、`auth_expired` 会设置供应商级冷却，影响使用该供应商的所有链。有现成更长冷却时沿用它。时长使用配置默认值，或使用调用方给出的 1 到 604800 秒。启用 `alerts.feishu_enabled` 且设置 Webhook 时发送去重告警。
- `success` 与 `execution_error` 仅记录事件。反馈正文只接收结构化字段。直接调用 `sar exec` 时，路由器已经自行反馈并选择是否回退，调用方可用事件核验。

## macOS launchd 常驻

在要运行供应商 CLI 的 macOS 登录账户内执行，确认端口空闲并使用绝对的本地配置路径。下面以 M2 使用的 checkout 为例，安装模板会生成用户级 LaunchAgent，并以北京时间（Asia/Shanghai，UTC+8）启动。

```bash
uv sync --locked
export SUB_ROUTER_CONFIG="$HOME/.config/sub-auto-router/profiles.yaml"
export SUB_ROUTER_STATE_DIR="$HOME/.local/state/sub-auto-router"
export SUB_ROUTER_PORT=8787
lsof -nP -iTCP:"$SUB_ROUTER_PORT" -sTCP:LISTEN
./launchd_script/install_and_start_service.sh
./launchd_script/status_service.sh
curl -fsS "http://127.0.0.1:$SUB_ROUTER_PORT/api/profiles"
```

用 `SUB_ROUTER_HOST` 更改监听地址，用 `SUB_ROUTER_SERVICE_LABEL` 区分同一台机器上的安装实例。已有同名服务或端口占用时，安装脚本会拒绝覆盖。若要为常驻进程配置令牌或飞书 Webhook，可通过 `SUB_ROUTER_SERVICE_ENV_FILE` 指向权限为 600 的本地 shell 环境文件，写入 `SUB_ROUTER_TOKEN` 与 `FEISHU_NOTIFY_WEBHOOK`。日志位于 `$SUB_ROUTER_STATE_DIR/logs/<label>/`。卸载使用 `./launchd_script/uninstall_and_stop_service.sh`。

## Orca 派发

运行路由器的 HTTP 服务后，用 `sar orca <profile>` 从链中选择候选并启动 Orca Agent。默认使用本机 Orca、当前工作区和 `http://127.0.0.1:8787`。路由器与 Orca CLI 分开运行。启用了 HTTP 鉴权时，通过 `SUB_ROUTER_TOKEN` 传入令牌。

```bash
uv run --locked sar orca coding --worktree current --prompt "检查最近一次提交"
uv run --locked sar orca coding --mode worker --worktree current --stdin < brief.md
uv run --locked sar orca coding --mode worker --environment paired-host \
  --worktree name:project-worktree --router-url https://router.example.com --stdin < brief.md
```

- 默认调用 `orca agent launch`。`--mode worker` 调用 `orca orchestration worker-start`，新任务可从 stdin 读取完整 spec。普通 Agent 的 Orca 原生命令通过 argv 接收短 prompt。字幕等无状态任务请使用 `sar exec`。
- 配对环境使用该执行主机自己的路由器 URL 与 Orca 工作区选择器，确保探测与执行对应同一台主机。worker 用 Orca 的 `--on` 选择执行主机，任务归属当前协调端。可用 `--orca-bin` 或 `ORCA_CLI_COMMAND` 指定 Orca CLI。
- 派发按 `POST /api/pick` 的 `execution: "orca"` 过滤无法在 Orca 启动时指定模型的候选。本版本使用 Codex、Claude、Grok 和 Antigravity 的模型参数。Kimi 仍可由 `sar exec` 执行。
- Orca 确认候选不可启动时，桥接写反馈并在同一链排除该供应商，最多再选一次。HTTP 报告中的额度、429 和登录失效会触发冷却。启动确认后 stdout 返回 JSON 回执，退出 0 表示 Orca 启动已确认，任务后续状态以 Orca 为准。启动结果不明确时保留回执并退出非零，操作员可据回执返回的 ID 核对。
- 运行中若由上层确认失败，先通过 `/api/report` 反馈，再传相同链名和 `--exclude-provider <provider>` 选路。已完成失败确认的受管 worker 可再传 `--task <task-id> --retry-of <failed-dispatch-id>`，继续在原 Orca Task 上重试。

## SwiftBar 菜单栏插件安装

本仓库提供极薄 SwiftBar 插件脚本 [`integrations/swiftbar/sub-auto-router.1m.sh`](integrations/swiftbar/sub-auto-router.1m.sh)，仅通过 `curl` 读取本地 `/api/status` 并用 `python3` 渲染菜单栏，不重复探测任何凭据：

```bash
# 将插件软链接到你的 SwiftBar 插件目录（示例路径请按实际目录替换）
ln -s "$(pwd)/integrations/swiftbar/sub-auto-router.1m.sh" "<YOUR_SWIFTBAR_PLUGINS_DIR>/sub-auto-router.1m.sh"
```

可选环境变量：
- `SUB_ROUTER_URL`：本地服务地址，默认 `http://127.0.0.1:8787`。
- `SUB_ROUTER_TOKEN`：若服务端启用了 Bearer 鉴权，设置相同 Token 即可。

当本地服务未启动时，菜单栏会优雅显示 `⚡ 离线`，不会报错刷屏。

## 飞书 Webhook 通知配置

1. 在飞书群中添加「自定义机器人」，复制生成的 Webhook URL。
2. 在进程环境或 LaunchAgent 读取的本地环境文件中配置：

```bash
export FEISHU_NOTIFY_WEBHOOK="https://open.feishu.cn/open-apis/bot/v2/hook/<your-webhook-id>"
```

3. 通知模块特性：
   - 显式禁用代理（`ProxyHandler({})`）直连飞书，超时 5 秒。
   - 失败永不抛出异常，且日志中严禁输出完整 Webhook URL。
   - 支持额度预警（`remaining_pct <= warn_remaining_pct`）、巡检异常（已安装供应商 `healthy=False`）以及执行反馈告警，并通过状态目录下的 `alert_state.json` 按 `dedup_seconds` 自动去重。

## 凭据只读安全声明

- **全程只读**：所有供应商 Probe 仅以只读方式读取本机客户端状态或额度信息，**绝不写入**官方客户端数据库或配置文件。
- **不消费刷新令牌**：绝不调用会触发轮换失效的 `refresh_token` 流程，避免导致官方 CLI 登录态掉线。
- **不记录明文凭据**：严禁在标准输出、错误日志、Web 面板或通知卡片中打印 Token、Cookie、JWT 或完整 Webhook URL。
- **零 AI 运行时**：路由决策、额度探测、冷却熔断、Web 面板、SwiftBar 插件与飞书通知全部为确定性代码，运行时不调用任何大模型。

## 开源协议

MIT License — 详见 [LICENSE](LICENSE)。

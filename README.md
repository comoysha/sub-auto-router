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

```bash
# 1. 克隆仓库并进入目录
git clone <your-repo-url> sub-auto-router
cd sub-auto-router

# 2. 准备环境变量（可选，用于飞书通知与远程访问鉴权）
cp .env.example .env

# 3. 同步依赖
uv sync

# 4. 运行单元测试验证环境
uv run python -m unittest discover -s tests -v
```

## `profiles.yaml` 配置说明

在项目根目录或用户配置目录创建 `profiles.yaml`，定义不同任务场景的路由策略、候选节点顺序与告警阈值：

```yaml
server:
  host: "127.0.0.1"
  port: 8787
  token_env: "SUB_ROUTER_TOKEN" # 可选：远程访问时的 Bearer Token 环境变量名

alerts:
  enabled: true
  warn_remaining_pct: 15        # 任一激活窗口剩余额度 <= 15% 时触发预警
  dedup_seconds: 3600           # 同一告警键在 1 小时内不重复推送
  webhook_env: "FEISHU_NOTIFY_WEBHOOK"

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
uv run sub-auto-router route --profile coding

# 按指定场景自动选择可用 CLI 并执行任务（遇限流/失败自动冷却并切换）
uv run sub-auto-router run --profile coding -- "修复登录页样式问题"

# 启动本地 Web 面板与 API 服务（默认 http://127.0.0.1:8787）
uv run sub-auto-router serve

# 执行一次巡检并按规则触发飞书告警（适合配合 cron / launchd 定时运行）
uv run sub-auto-router watch

# 发送一条飞书测试卡片验证 Webhook 连通性
uv run sub-auto-router notify test
```

## 本地 Web 面板与 Tailscale `/usage`

启动 `sub-auto-router serve` 后：

- **本地 Web 面板**：浏览器打开 `http://127.0.0.1:8787`，查看各订阅节点健康度、窗口剩余额度、冷却状态与最近切换记录。
- **状态 API**：`GET /api/status` 返回完整 JSON 状态（供 Web 面板与 SwiftBar 插件消费）。
- **移动端精简接口**：`GET /usage` 返回轻量汇总数据，适合配合 **Tailscale** 在局域网/手机端（如 iPhone 快捷指令）随时查询。

若通过 Tailscale 暴露到非本机网络，建议配置环境变量启用 Bearer 鉴权：

```bash
export SUB_ROUTER_TOKEN="replace-with-random-secret"
uv run sub-auto-router serve --host 0.0.0.0 --port 8787
```

请求时携带请求头：`Authorization: Bearer <SUB_ROUTER_TOKEN>`。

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
2. 在环境变量或 `.env` 中配置：

```bash
export FEISHU_NOTIFY_WEBHOOK="https://open.feishu.cn/open-apis/bot/v2/hook/<your-webhook-id>"
```

3. 通知模块特性：
   - 显式禁用代理（`ProxyHandler({})`）直连飞书，超时 5 秒。
   - 失败永不抛出异常，且日志中严禁输出完整 Webhook URL。
   - 支持额度预警（`remaining_pct <= warn_remaining_pct`）、巡检异常（已安装供应商 `healthy=False`）与故障切换通知，并通过状态目录下的 `alert_state.json` 按 `dedup_seconds` 自动去重。

## 凭据只读安全声明

- **全程只读**：所有供应商 Probe 仅以只读方式读取本机客户端状态或额度信息，**绝不写入**官方客户端数据库或配置文件。
- **不消费刷新令牌**：绝不调用会触发轮换失效的 `refresh_token` 流程，避免导致官方 CLI 登录态掉线。
- **不记录明文凭据**：严禁在标准输出、错误日志、Web 面板或通知卡片中打印 Token、Cookie、JWT 或完整 Webhook URL。
- **零 AI 运行时**：路由决策、额度探测、冷却熔断、Web 面板、SwiftBar 插件与飞书通知全部为确定性代码，运行时不调用任何大模型。

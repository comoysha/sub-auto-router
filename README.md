# Sub Auto Router

面向多 AI 包月订阅 CLI 的本地自动路由与额度监控工具（Python CLI + 极简本地 Web 面板）——像 Clash / Stash 管理代理节点一样，按场景优先级自动选择可用订阅并跳过耗尽或失效节点，运行时零 AI 消耗。

## 首批支持的 CLI

- **Codex**
- **Kimi**
- **Grok**（Grok Build）
- **Antigravity**
- **Claude Code**

## 核心能力规划（V1）

- **场景库与自动跳过**：按任务场景配置「供应商 + 模型」优先级序列，结合安装状态、实时额度与运行态冷却自动切换下一个可用节点（支持顺序回退 `fallback` 与节奏优先 `burn-first`）。
- **极简本地 Web 面板**：查看各订阅节点健康度与窗口用量、管理场景序列与切换记录。
- **SwiftBar 菜单栏集成**：提供极薄菜单栏插件，直接读取本地路由服务展示实时用量与当前命中节点。
- **飞书通知**：支持额度预警、故障切换与巡检异常推送。
- **Tailscale 移动端查询接口**：暴露轻量 `/usage` 接口，方便在手机（iPhone 快捷指令等）随时查看汇总用量。

## 快速开始

```bash
# 1. 准备环境变量（可选）
cp .env.example .env

# 2. 同步环境
uv sync

# 3. 运行测试
uv run python -m unittest discover -s tests -v
```

环境变量说明见 [.env.example](.env.example)。

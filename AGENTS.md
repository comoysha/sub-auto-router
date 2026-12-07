# Sub Auto Router — 协作约定

本仓库为**公开开源仓库**，面向多 AI 包月订阅 CLI 的本地自动路由与额度监控工具（Python CLI + 极简本地 Web 面板）。

## 核心原则

- **公开仓库卫生**：严禁提交任何个人路径（如 `/Users/<name>`）、私有域名、账号邮箱、Token/Cookie/JWT、Webhook URL 或运行时快照文件。示例配置统一使用占位符和相对路径。
- **凭据只读红线**：所有供应商 Probe 读取本机登录态或额度时，**必须全程只读**——不写入官方客户端数据库/配置文件，不消费会触发轮换失效的 `refresh_token`，不打印或记录任何凭据明文。
- **零 AI 运行时**：路由引擎、额度探测、冷却熔断、Web 面板、SwiftBar 插件、飞书推送与移动端接口全部为确定性代码，运行时不调用大模型。
- **技术栈约束**：后端与 CLI 使用 Python + `uv`；前端 Web 面板保持极简轻量（单页静态 HTML/JS 或轻量服务端渲染，不引入重型前端构建链）。
- **适配器隔离**：各供应商（Codex、Kimi、Grok、Antigravity、Claude Code）的探测与执行适配相互隔离；单个供应商失效不得影响其他供应商与路由主流程。
- **测试先行**：新增或修改探测/路由/熔断/通知逻辑必须补充不依赖本机真实状态文件的单元测试，确保在干净的 GitHub Actions 环境中 `uv run pytest` 或 `python3 -m unittest` 稳定通过。

## 研发底座协作（dev-platform）

- 本项目已接入 `~/dev-platform` 底座，项目配置见仓库根 `dev-platform.json`。
- 任务开发在隔离 worktree 中进行，提交验收前运行 `~/dev-platform/tools/merge/gate.py prepare` 执行全量检查。
- 外部贡献者未安装 `~/dev-platform` 时，可直接通过 `uv sync --locked` 与 `uv run --locked python -m unittest discover -s tests -v` 独立运行与测试，不强依赖底座。

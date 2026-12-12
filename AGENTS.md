# AGENTS.md — 东南亚跨境副业 SKU 长期利润筛选系统

任何 AI Agent（Antigravity、Codex、Claude Code、Cursor、Gemini CLI、Windsurf 等）进入本仓库操作选品、利润核算、Apify 采集、货源反查或本地工作台前，请先阅读并遵循标准 Skill：

- **上游机会发现 Skill（免费发现 / 差评微创新 / 每日简报）**：[.agents/skills/sea-product-discovery/SKILL.md](.agents/skills/sea-product-discovery/SKILL.md)
- **下游核价拿样主 Skill（选品全流程 / 利润核算 / 6 项硬门禁）**：[.agents/skills/sea-sku-screener/SKILL.md](.agents/skills/sea-sku-screener/SKILL.md)
- **核源核价与旺旺 SOP**：[.agents/skills/sea-sku-screener/references/sourcing-and-verify-sop.md](.agents/skills/sea-sku-screener/references/sourcing-and-verify-sop.md)
- **实战排坑与调用速查**：[.agents/skills/sea-sku-screener/references/pitfalls-and-audit.md](.agents/skills/sea-sku-screener/references/pitfalls-and-audit.md)
- **CLI / REST API / 测试速查**：[.agents/skills/sea-sku-screener/references/cli-and-api.md](.agents/skills/sea-sku-screener/references/cli-and-api.md)

> **双 Skill 分工路由**：寻找新品线索、抓取美/日亚 Movers、第三方 CSV 导入、云端零主号风险列表初筛（`discovery-fetch-apify`，共享 7 天缓存且新耗额度前须 `--dry-run` 获用户确认）、人工慢速浏览时 `browser-helper` 被动读 1–3 星差评、100 分评审与微创新简报走 `sea-product-discovery`（**永久禁止 Chrome DevTools 自动刷个人 Shopee 主号**、零付费 LLM API、假设严格隔离于 `discovery_*` 表）；人工审批执行 `discovery-promote` 后，交由 `sea-sku-screener` 完成 1688 以图搜款、实测变体价与 6 项拿样硬门禁。

## 目录边界（文档 / 代码 / 数据三分离）

- `docs/`：仅保留 3 份核心活文档（`需求说明书.md`、`架构与使用指南.md`、`选品结果报告.md`），历史过程稿统一归档于 `docs/archive/`。
- `sku-screener/`：纯 Python 3.10+ 标准库代码、费率与 Actor 配置、浏览器核价扩展及单元测试（零 `pip`/`npm` 依赖）。
- `sku-screener-data/`：运行期 SQLite 数据库、密钥与导入导出目录（已被 `.gitignore` 忽略）。

## 必守红线

1. **运行方式**：Windows 一律使用 `.\sku-screener\scripts\run.ps1 <subcommand>`（禁止裸 `python`）；macOS/Linux 使用 `PYTHONPATH=sku-screener python3 -B -X utf8 -m sku_screener <subcommand>`。
2. **数据隔离**：执行测试、验证或演示命令时，务必通过 `SKU_SCREENER_DATA_DIR=<临时目录>` 隔离，避免污染 `sku-screener-data/sku_workbench.sqlite3`。
3. **密钥保密**：严禁读取、打印或提交 `sku-screener-data/secrets.json`、`llm_secrets.json` 或浏览器配对 Token。
4. **费用与破坏性操作**：默认先走免费通道（导入 / 7 天缓存 / 离线反推）；新耗 Apify 额度前须先汇报本月余额与预估费用并获用户确认（软上限 \$4.50/月，未经要求勿传 `--refresh`）；未经确认严禁执行 `db-clear --yes`。
5. **核源与利润诚实**：拿样前必做 1688 以图搜款实核同款，核价须存独立变体记录且不得覆盖原采集行；严禁把假设采购价、未核实挂牌价、区间价或反查比价当作实测拿样利润，也严禁把累计销量或评价条数当作真实月销。
6. **面向用户汇报**：优先使用通俗中文与海外/1688 双链接呈现结果，避免堆砌英文内部状态码。

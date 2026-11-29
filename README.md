# 东南亚跨境电商轻小件选品与全链路核利 (Agent-Ready Toolkit)

面向 **菲律宾 `PH`、马来西亚 `MY`、新加坡 `SG`、泰国 `TH`、越南 `VN`** 五大跨境直邮市场，专为 **OpenAI Codex / Claude Code / Cursor 等本地 AI Agent** 设计的选品调研、义乌购 & 1688 寻源与 2026 全链路利润核算工具包（纯 Python 3.10+ 标准库实现，**零第三方 `pip` 依赖**，Windows / macOS / Linux 开箱即跑）。

## 目录导航

- **通用 Agent 选品 Skill**：[sea-product-opportunity/SKILL.md](sea-product-opportunity/SKILL.md)
  - [CLI 运行与命令速查](sea-product-opportunity/references/runtime.md)
  - [2026 东南亚五国税费、物流与个体户入驻速查](sea-product-opportunity/references/sea-market-playbook-2026.md)
- **核心代码与算账引擎**：[sea-product-research/README.md](sea-product-research/README.md)
  - [2026 五国双平台默认费率与藏价配置库](sea-product-research/configs/sea_rate_cards_2026.json)
  - [浏览器手动补采扩展（可选辅助）](sea-product-research/browser-helper/README.md)

---

## 30 秒快速体验（Windows PowerShell / Codex）

```powershell
# 1. 一键运行内置轻小件 vs 泡货对比样例，生成五国×双平台核利排名报告
.\sea-product-research\scripts\research.ps1 quick-screen `
  --input sea-product-research\examples\quick-screen-lightweight-demo.json `
  --out reports/demo

# 2. 免建文件，直接速算任意一款 1688/义乌购轻小件在东南亚五国的达标售价与利润
.\sea-product-research\scripts\research.ps1 calc-sku `
  --name "不锈钢防飞溅宠物指甲剪" --cost-cny 3.80 --weight-g 88 --dims 15x8x2.2 --supplier-province 浙江
```

## 交给本地 Codex 直接运行的推荐提示词

将本仓库拉取到本地后，在 Codex 中挂载 `sea-product-opportunity` Skill（或直接让 Agent 阅读 `sea-product-opportunity/SKILL.md`），输入：

> 请阅读 `sea-product-opportunity/SKILL.md`，帮我针对东南亚跨境直邮五国（重点看 PH、MY、SG、TH）找 5 款适合小资金起步的黄金轻小件（实重 < 300g、无强认证门槛），去义乌购和 1688 核对源头拿货价，并用 `quick-screen` 算清义乌/东莞集运仓运费、跨境藏价、2026 税费、平台佣金、广告与退货损耗，输出可试卖清单和淘汰原因。

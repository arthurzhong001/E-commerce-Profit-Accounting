# 东南亚跨境电商轻小件选品、全网工厂比价与全链路核利 (Agent-Ready Toolkit)

面向 **菲律宾 `PH`、马来西亚 `MY`、新加坡 `SG`、泰国 `TH`、越南 `VN`** 五大跨境直邮市场，专为 **OpenAI Codex / Claude Code / Cursor 等本地 AI Agent** 设计的选品调研、国内多平台源头厂比价（**1688 + 百度爱采购[搜好货/慧聪/工厂直供] + 义乌购**）与 2026 全链路利润核算工具包（纯 Python 3.10+ 标准库实现，**零第三方 `pip` 依赖**，Windows / macOS / Linux 开箱即跑）。

## 目录导航

- **通用 Agent 选品 Skill**：[sea-product-opportunity/SKILL.md](sea-product-opportunity/SKILL.md)
  - [CLI 运行、多平台比价与诊断速查](sea-product-opportunity/references/runtime.md)
  - [2026 东南亚五国税费、物流与个体户入驻速查](sea-product-opportunity/references/sea-market-playbook-2026.md)
- **核心代码与算账引擎**：[sea-product-research/README.md](sea-product-research/README.md)
  - [2026 五国双平台默认费率与藏价配置库](sea-product-research/configs/sea_rate_cards_2026.json)
  - [浏览器手动补采扩展（可选辅助）](sea-product-research/browser-helper/README.md)

---

## 30 秒快速体验（Windows PowerShell / Codex）

```powershell
# 1. 国内多平台源头厂比价（同步检索 1688 + 百度爱采购全国工厂库 + 义乌购，找最低进货价与低起订）
.\sea-product-research\scripts\research.ps1 search-suppliers `
  --keyword "蓬松美发梳套装" --out reports/suppliers-demo

# 2. 一键运行五国×双平台全链路核利、逐项算账公式拆解与无利润死因归因报告
.\sea-product-research\scripts\research.ps1 quick-screen `
  --input sea-product-research\examples\quick-screen-lightweight-demo.json `
  --out reports/demo

# 3. 查看各平台采集连通性与异常诊断日志
.\sea-product-research\scripts\research.ps1 diagnostics --since-minutes 180
```

## 交给本地 Codex 直接运行的推荐提示词

将本仓库 `git pull` 到本地后，可以先运行一次 `.\sea-product-research\scripts\research.ps1 browser-open --port 9222` 在弹出的浏览器里扫码登录好 1688（及常用 Shopee/TikTok 站点），然后对本地 Codex 输入：

> 请阅读 `sea-product-opportunity/SKILL.md` 并严格按四步 SOP 执行：
> 1. 避开海运标品耗材（如眼罩/纸品）和强认证/航空特货（如美白美妆/带电液体），针对东南亚跨境直邮五国（重点看 SG、MY、PH、TH 的 TikTok Shop 与 Shopee）筛选 4~5 款 30g~200g 的非标轻小件；
> 2. 用 `search-suppliers` 同步抓取 1688、百度爱采购（搜好货/慧聪/源头厂）和义乌购比价，找出同规格最低进货单价和低起订货源；
> 3. 用 `browser-capture` 提取海外竞品真实同规格变体价（若遇滑块验证请提醒我在已打开的浏览器窗口完成），再用 `quick-screen` 核算全链路利润；
> 4. 最终向我清晰汇报：抓了哪些平台、哪些平台没走通及原因、每款商品的完整计算公式、为什么有利润或为什么亏损。

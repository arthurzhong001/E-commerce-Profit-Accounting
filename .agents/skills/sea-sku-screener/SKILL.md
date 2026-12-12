---
name: sea-sku-screener
description: >-
  End-to-end Southeast Asia cross-border SKU profit screening and sourcing SOP
  for Shopee and TikTok Shop (SG/MY/PH/TH/VN). Use whenever the user asks to
  find or evaluate profitable products, scrape listings via Apify, import
  CSV/TSV/JSON lists, compute max supplier piece price, run 1688 visual image
  search, verify live variant prices, audit margins, or operate the local
  sku-screener workbench. 适用于东南亚跨境选品全流程、利润核算、Apify 采集、
  1688 以图搜款、变体核价与本地工作台操作。
---

# 东南亚跨境 SKU 选品与利润筛选 SOP（`sea-sku-screener`）

面向纯 Python 3.10+ 标准库 + SQLite 引擎 `sku-screener/`（零 `pip`/`npm` 依赖），覆盖东南亚 5 国（`SG / MY / PH / TH / VN`，不含 `ID`）× 双平台（`shopee` / `tiktok`），优先聚焦 **`MY + SG`**。

## 1. 当前筛选门槛与 6 项拿样硬条件

- **默认初筛门槛**（可通过 `settings --set` 调整并重算）：
  1. **常态净利率 ≥ 10%**（`target_net_margin=0.10`，模型已内置按站点 2.5%–9% 的货到付款失败及退货预期损失（易碎品加 3 个百分点）、2% 汇损、广告与联盟佣金预留（Shopee 默认 10%，TikTok Shop 默认 15%）与 ¥2.00 贴单包材）
  2. **单件常态净利 ≥ ¥3.00**（`min_profit_cny=3.00`）
  3. **首批库存资金参考线 ≤ ¥5,000（弱约束）**（`max_trial_cash_cny=5000.00`、`strict_capital_gate=false` 默认不因资金拦截；仅含 `max(batch_sets * pieces_per_selling_unit, MOQ)` 货款 + 国内整批运费 + 25% 缓冲）
  4. **真实月销 30–1,500**（`min_monthly_sales=30`, `max_monthly_sales=1500`）；**仅当缺少真实月销时**用累计销量 `≥ 300`（`min_cumulative_sales=300`）兜底初筛
  5. **计费重（实重与体积重取大值）30–300g**（`min_weight_g=30`, `max_weight_g=300`），避开带电、液体、磁吸、自发热、食品、化妆品、医疗和疑似仿牌商品。
- **「已核实可拿样」6 项硬条件（缺一不可，且须来自同一份快照绑定的站点挂牌与报价）**：
  - ① 初筛通过且未淘汰；② 独立核价主力变体价（`verified_variant`，须具备有效商品链接与变体标识）；③ 已确认实测克重且录满 3 维包装尺寸，整单计费重在 `30–300g`；④ 近 30 天真实月销达标（累计销量与评价条数不可替代）；⑤ 报价经人工独立确认同款规格（`confirmed_same` 且规格指纹未失效）；⑥ 起订量不超试水批量，且国内运费已标为**已确认**（非估算/页面起价）并绑定当前试水件数与中转收货仓。
  - 利润过线但缺任一项，一律标为 **「利润初筛通过（待补终审证据）」** 并列出缺失项。

## 2. 端到端 6 步选品与利润判定主流程

### Step 0：环境、汇率与额度自检
- Windows 一律使用 `.\sku-screener\scripts\run.ps1 <subcommand>`（macOS/Linux 用 `PYTHONPATH=sku-screener python3 -B -X utf8 -m sku_screener <subcommand>`）。
- 刷新实时汇率：`.\sku-screener\scripts\run.ps1 fetch-fx`；先查看本月 Apify 剩余额度（`GET /api/apify/status` 或库内账本）。

### Step 1：获取海外候选（免费优先，花额度前必确认）
- **优先免费通道**：导入第三方 CSV/TSV/JSON（`db-import`）、复用 7 天本地缓存，或已有国内货源先跑 `¥0` 离线反推（`reverse-lookup`）。
- **如需新耗 Apify 额度**：先向用户汇报**本月已用/剩余额度与预估花费**，获确认后再按小批量（`--limit 10`）抓取；优先 `MY + SG`，TH/VN 须用泰语/越南语词；严禁未经要求传 `--refresh`。

### Step 2：全链路扣费算拿货上限与初筛
- 跑 `db-rescore` 或查询 `GET /api/skus?bucket=needs_sourcing&markets=MY,SG`，按当前站点范围筛掉敏感品、无销量或低销量的已观测商品，以及现有报价按当前售价测算亏损的 SKU。批量寻源跳过自动淘汰项，超出计费重门槛的方案无法通过利润初筛。
- **承接上游 `sea-product-discovery` 晋升品**：通过 `discovery-promote` 建档的 SKU 初始仅有 `skus` 记录（`stage='sourcing'`、0 条 `market_listings`），带 `markets=MY,SG` 筛选会被隐藏；查看此类候选请运行 `db-list --stage sourcing`（勿带 `--market`）、调用 `GET /api/skus?bucket=needs_sourcing`（不带 `markets=`）或在 Web 工作台将市场筛选切至 **「全部五国」**，并优先读取 `notes` 中的 `[HYPOTHESIS - NOT VERIFIED]` 与 `1688 搜款词` 完成海外核价与 1688 实核。
- 重点读取每个候选的**单件裸货上限**（`max_piece_price_cny`，已扣默认国内运费估算；缺实重时看 `50g / 150g / 250g` 区间上限）。多件组合装必须同时检查**计费重是否超过 300g**。

### Step 3：两步国内核源（拿样前必做 1688 以图搜款）
- 先看海外原图填准材质与结构，再跑免费初筛（百度爱采购 + 义乌购）；**任何拟推荐候选拿样前必须在 1688 以图搜款**，点进 `detail.1688.com` 逐项核实外观、材质、配件、裸货单价、MOQ、运费与实重（详操作与防坑见 [references/sourcing-and-verify-sop.md](./references/sourcing-and-verify-sop.md)）。
- 遇到登录二维码或滑块验证码，**一律暂停交由用户在可见浏览器手动完成**。

### Step 4：海外详情页独立核价与销量核验
- 打开 Shopee / TikTok Shop 详情页核实单份件数、主力变体真实售价（多档价保守取低档入库）与近 30 天评价活跃度。
- 通过浏览器扩展或 `POST /api/skus/<id>/listings` 写入**独立核价主记录**（旧采集行降为非主保留历史，严禁直接覆盖原采集行）。

### Step 5：同源快照终审与通俗中文交付
- 终审表必须从**同一份利润快照**读取售价、运费口径（标明页面起价 / 模型估算 / 工厂实付）、净利、单价上限与 15 套库存资金，避免列表与详情口径混用。
- 向用户汇报时用**通俗中文**（少堆砌英文内部状态码），直接给出**海外链接 + 1688 链接**、同源实算净利与待补项。

## 3. 副链路与本地工作台常用入口

- **国内货源 `¥0` 离线反推**：`.\sku-screener\scripts\run.ps1 reverse-lookup --title "品名" --piece-price-cny 6.50 --weight-g 80 --moq 1`（确认有空间后再按需加 `--search`）。
- **启动本地 Web 工作台**（`127.0.0.1:8765`，3 标签页：推荐结果 / 待查 1688 / 已淘汰）：`.\sku-screener\scripts\run.ps1 workbench --port 8765`。
- **查看/调整门槛并重算**：`.\sku-screener\scripts\run.ps1 settings --show` / `settings --set target_net_margin=0.10 --set min_profit_cny=3.00`。

## 4. 必守安全与诚实红线

1. **隔离测试**：验证或演示必须设 `SKU_SCREENER_DATA_DIR=<临时目录>`，不得污染正式库。
2. **密钥保密**：严禁读取、打印或提交 `secrets.json`、`llm_secrets.json` 或浏览器配对 Token。
3. **禁止破坏性操作**：未经明确确认严禁执行 `db-clear --yes` 或 `POST /api/reset-data`。
4. **利润与销量诚实**：严禁把假设采购价、`unverified_listing`、`unverified_range`、`simulated_target` 或 `apify_reverse` 当作已核实拿样利润；严禁把累计销量或评价条数当作真实月销。

## 5. 按需加载参考文档

- 1688 以图搜款、独立核价、补月销与旺旺话术：[references/sourcing-and-verify-sop.md](./references/sourcing-and-verify-sop.md)
- 实战排坑案例、审计规范与工程调用避坑：[references/pitfalls-and-audit.md](./references/pitfalls-and-audit.md)
- CLI 子命令、REST API 路由与测试命令：[references/cli-and-api.md](./references/cli-and-api.md)
- 项目核心文档：[需求说明书](../../../docs/需求说明书.md) · [架构与使用指南](../../../docs/架构与使用指南.md) · [选品结果报告](../../../docs/选品结果报告.md)

---
name: sea-product-discovery
description: Upstream free product discovery, review pain-point mining, 100-point rubric scoring, and zero-tooling micro-innovation workflow for Southeast Asia (MY/SG TikTok Shop & Shopee) home cleaning and pet supplies. Use whenever the user asks to discover new product ideas, fetch Amazon Movers & Shakers, process browser-captured Shopee/TikTok lists or 1-3 star reviews, generate a daily discovery brief, or promote approved ideas into sea-sku-screener.
---

# `sea-product-discovery` — 东南亚跨境上游免费选品发现 SOP

本 Skill 是 `sea-sku-screener` 的**上游机会发现漏斗**，面向个人副业（MY/SG TikTok Shop 主战、Shopee 参考），聚焦 `home_cleaning`（家居清洁）与 `pet_supplies`（宠物用品），强调**桌拍出片 + 差评微创新 + 零模具组合装**。

## 六条不可违背红线

1. **假设严格隔离**：发现层价格、克重与组合成本仅存于 `discovery_*` 表（强制 `is_hypothesis = 1`），严禁写入下游 `market_listings` / `supplier_quotes`，严禁当作拿样利润。
2. **单号零风控红线（严禁 CDP 自动化刷个人 Shopee 主号）**：**永久禁止**使用 Chrome DevTools / Puppeteer / Playwright 等自动化脚本在登录了个人 Shopee 账号的浏览器中批量翻页、滚动抓搜索列表或自动点击 `1–3 星` 评价筛选标签（会触发 `Rating.PC / crawler_item` 风控并危及唯一主号）。
3. **云端额度透明可控**：广度发现优先免费公开源（美/日亚 Movers + 第三方平台/Shopee 官方后台 CSV 导入）；需要 Shopee/TikTok 规模化列表初筛时，统一走云端 `discovery-fetch-apify`（完全不碰个人主号与本机 IP，共享 7 天缓存与 \$4.50/月软上限），**每次新耗额度前必须先运行 `--dry-run` 汇报本月余额与预估费用并获用户确认**。
4. **零外部付费 LLM API**：100 分评分与微创新构思一律由当前对话中的执行 Agent 通过 CLI JSON 回环完成。
5. **先硬过滤再评审**：必须先运行 `discovery-filter` 剔除违禁/带电/长杆大件/跨类污染/低价红海并反推成本红线，再由 Agent 评审 `passed` / `bundle_only` 项。
6. **晋升须人工审批**：每日简报后必须先向用户汇报并获得明确批准，再运行 `discovery-promote <candidate_id>`。

## 目标口径与阈值

- **过滤层宽进**：`MY RM25–75` / `SG SGD 12–35` → `passed`；`MY RM8–24.99` / `SG SGD 4–11.99` → `bundle_only`；美亚 `\$12–\$40` / 日亚 `¥1,200–¥4,500` 直接 `passed`；TikTok 无标价视频按假设锚定 `passed`；其余 `rejected`。
- **评审甜区与反推底线**：TikTok 理想售价甜区 `MY RM28–65` / `SG SGD 12–30`；普货目标 `<= 150g`（硬上限 `<= 300g`）；默认按 TikTok MY/SG（15% 广告/达人佣金预留）、单件稳态净利 `>= ¥6.00` 且净利率 `>= 15%` 倒推 `60g / 100g / 150g` 最高拿货价（美/日亚、`bundle_only` 与 TikTok 无标价视频标量列落保守档 RM32 / SGD 14，明细附双档对照）。

## 6 步标准执行流程

Windows 统一通过 `.\sku-screener\scripts\run.ps1 <subcommand>` 执行（macOS/Linux 用 `PYTHONPATH=sku-screener python3 -B -X utf8 -m sku_screener <subcommand>`）。

### Step 1 — 零主号风险广度采集（3 条安全通道）
- **通道 A（免费公开源 + 第三方 CSV 导入）**：
  - 美/日亚 Movers & Shakers：`discovery-fetch-amazon --category all`（遇 CAPTCHA/503 改用 `--from-html <路径>`）。
  - 第三方选品平台（Kalodata / FastMoss / 卖家精灵）或 Shopee 卖家后台导出 CSV/TSV：`discovery-import-csv --file <路径> --category <home_cleaning|pet_supplies> --source <source_type> --keyword <词>`。
- **通道 B（云端托管初筛，0 个人主号风险）**：
  - 先对目标词运行 `discovery-fetch-apify --market <MY|SG> --platform <shopee|tiktok> --keyword "<词>" --category <类目> --dry-run` 确认 7 天缓存状态与本月余额；获用户确认后再去掉 `--dry-run` 执行（只写入 `discovery_candidates`，不碰个人账号与下游表）。
- **通道 C（人工正常浏览 + `browser-helper` 被动读 DOM）**：仅在用户日常慢速浏览时按需点击扩展抓取当前页（内置 Shopee 0 结果「猜你喜欢」自动拦截）；**严禁**用 Chrome DevTools 脚本自动连刷 Shopee。

### Step 2 — 硬过滤与赛道 6 项硬指标量化初筛
```powershell
.\sku-screener\scripts\run.ps1 discovery-filter --min-profit-cny 6.00 --min-margin 0.15
.\sku-screener\scripts\run.ps1 discovery-niche-report --category all
```
- `discovery-niche-report` 自动剔除带电/长杆大件/跨类污染等非轻小漂移项后计算 **6 项硬指标**（动销店铺数、Top-5 销量中位数、CR3 垄断度、跨境店存活率、甜区中位价与占比、100g/150g 拿货上限），直接淘汰伪需求/本地巨头垄断/低价红海/品类漂移词（若遇脏词可用 `discovery-purge-keyword --keyword "<词>" --yes` 定向清理），并输出过线赛道的 `top_pdp_targets`。
- **差评深挖（永久禁止 DevTools 自动点击 Shopee 评价区）**：仅针对真过线的 **Top 1–2 赛道**，优先参考美/日亚同款 1–3 星差评；如需补充 Shopee MY/SG 本土差评，仅由用户像正常买家一样慢速浏览 3–5 条头部链接、手动切到 `1–3 星` 后点击 `browser-helper`「抓取当前商品 1–3 星差评」（纯被动读取当前 DOM，不发额外爬虫请求）。

### Step 3 — 导出待评审候选
```powershell
.\sku-screener\scripts\run.ps1 discovery-export-pending --limit 20 --json
```

### Step 4 — 对话内 Agent 100 分评审（v2：65% 硬数据 + 35% 桌拍履约）与微创新构思
逐条参照 `references/scoring-rubric.md` 与 `references/micro-innovation-playbook.md` 按 **v2 五维**打分（`demand_velocity` 30、`competition_pricing` 20、`pain_point_density` 15、`visual_desk_shoot` 20、`fulfillment_margin` 15；同时兼容 v1 旧键）：
- `top_pick`（>=75）、`watch`（60–74）、`reject`（<60）；触发硬否决（`demand_velocity < 10`、`visual_desk_shoot < 8` 或 `fulfillment_margin < 5`）必须标 `reject`。
- `bundle_only` 若非 `reject`，必须给出至少 1 个零模具组合升级方案达到 `>= RM28`（或 `>= SGD 12`）且总重 `<= 150g`。
- 为 `top_pick` / `watch` 提炼差评痛点、1–2 个微创新方案、2–3 个带材质/工艺词的 1688 中文搜款词及 1 条 3 秒桌拍 TikTok Hook。

### Step 5 — 校验并落库评审 JSON
将 JSON 数组写入 `sku-screener-data/tmp/eval_batch.json`，每条必含 `candidate_id`、`is_hypothesis: true`、`rubric_scores`、`total_score`、`verdict`、`pain_points`、`upgrade_proposals`、`sourcing_1688_queries`、`tiktok_hook_idea`。其中 `upgrade_proposals` 为**对象数组**（`bundle_only` 必填字段如下）：
```json
{
  "proposal": "双头缝隙刷+收纳挂钩 3件套",
  "assumed_weight_g": 100,
  "target_price_myr": 32.0,
  "max_cost_cny": 11.5
}
```
（SG 市场用 `target_price_sgd >= 12.0` 或 `target_price_local` + `target_currency: "SGD"`；兼容 `title`/`max_bundle_cost_cny` 别名）。随后运行：
```powershell
.\sku-screener\scripts\run.ps1 discovery-save-eval --file .\sku-screener-data\tmp\eval_batch.json
```
后端将强制校验 5 维求和、一票否决与 `bundle_only` 升级红线，并按 `candidate_id` 幂等覆盖更新。

### Step 6 — 生成每日简报与人工审批晋升
```powershell
.\sku-screener\scripts\run.ps1 discovery-brief --top 5
```
默认输出至 `sku-screener-data/exports/discovery_brief_YYYY-MM-DD.md`（支持 `--out`）。向用户汇报漏斗统计与 Top 3–5 机会卡，**获得用户明确批准后再执行**：
```powershell
.\sku-screener\scripts\run.ps1 discovery-promote <candidate_id>
```
晋升仅在下游 `skus` 表建档（`stage='sourcing'`、`weight_status='estimated'`），**不写入 `market_listings` / `supplier_quotes`**。查看晋升品请运行 `db-list --stage sourcing`（勿带 `--market`），或在 Web 工作台将市场筛选切至「全部五国」；随后交接给 `sea-sku-screener` 执行 1688 以图搜款、实测变体价与 6 项拿样硬门禁。

## 按需参考手册
- 100 分评分与一票否决细则：`references/scoring-rubric.md`
- 零模具微创新与 1688 工艺搜词：`references/micro-innovation-playbook.md`
- Shopee MY/SG 与 TikTok 搜索种子词：`references/seed-queries.md`

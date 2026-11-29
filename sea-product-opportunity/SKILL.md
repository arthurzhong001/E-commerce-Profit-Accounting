---
name: sea-product-opportunity
description: 面向东南亚跨境直邮五国（泰 TH、马 MY、越 VN、菲 PH、新 SG）的小资金轻小件选品、国内全网工厂比价（1688 + 百度爱采购[搜好货/慧聪/工厂直供] + 义乌购）与 2026 全链路利润核算 Skill。内置单标签页复用与底层 XHR 变体价格提取、交互式人工验证等待、运行诊断日志、逐项算账公式拆解与无利润死因归因。
---

# 东南亚跨境选品、全网工厂比价与全链路核利（通用 Agent 执行指南）

## 1. 定位项目与跨平台命令入口

先读 [运行与命令手册](references/runtime.md) 和 [2026 东南亚五国市场与个体户入驻速查](references/sea-market-playbook-2026.md)。

在仓库内定位 `sea-product-research` 目录（零第三方 `pip` 依赖，Python 3.10+ 开箱即用）：
- **Windows PowerShell / Codex**：`.\sea-product-research\scripts\research.ps1 <子命令> ...`
- **Windows CMD**：`sea-product-research\scripts\research.cmd <子命令> ...`
- **macOS / Linux / WSL / Git Bash**：`./sea-product-research/scripts/research.sh <子命令> ...`
- **通用 Python 入口**：`PYTHONPATH=sea-product-research python -m commerce_research <子命令> ...`

所有输出报告与运行诊断日志（`logs/agent-runs.jsonl`）默认保存在同级 `sea-product-research-data/`（自动创建），也可通过 `--out` 指定路径。

---

## 2. 选品前置铁律（算账前先排雷，避开必亏坑）

针对**小资金起步、不做重资产海外本土仓、支持个体工商户/个人小卖家跨境直邮**的场景，选品立项阶段必须严格执行以下四条红线：

1. **锁定跨境直邮五国**：聚焦 **菲律宾 `PH`、马来西亚 `MY`、新加坡 `SG`、泰国 `TH`、越南 `VN`**，主攻 **TikTok Shop 跨境 POP** 与 **Shopee 跨境直邮 (SLS)**。**自动排除印尼 `ID`**（严控跨境直邮且强制 SNI/BPOM/Halal 认证）。
2. **锁定 30g–250g 非标视觉痛点轻小件，严禁碰“海运标品耗材”**：
   - **优先靶心**：含包装实重 **30g–250g**（放宽上限 <= 600g）、无电无液体无强磁、包装扁平紧凑（体积重 `长×宽×高/6000` <= 实重 1.35 倍）、国内源头厂拿货 **¥2–¥15** 且海外能卖到货值 **4.5 倍–8 倍** 的**非标功能小工具/组合套装**（如：无电美发造型配件套组、宠物非食品美容/清洁配件、车载卡扣收纳小件、缝纫手作工具包、箱包鞋履改良配件、桌面精密理线/支架）。
   - **必亏黑名单 A（海运整柜标品耗材）**：抽纸、湿巾、蒸汽眼罩、垃圾袋、洗脸巾、一次性口罩、普通衣架、大塑料收纳箱。此类商品货值低、抛重大，早已被海外本土仓整柜海运大卖压到极致低价，跨境空陆直邮单件运费占比超 40%，**必亏无疑，选品时直接跳过**。
3. **避开 FDA/HSA/TISI 强监管与航空敏感特货**：
   - **必拒黑名单 B（强监管准入）**：美白牙贴、祛斑防晒涂抹护肤美妆（涉东盟化妆品指令 ACD / 新加坡 HSA / 各国 FDA 成分备案）、入口食品/保健品/宠物粮、美瞳隐形眼镜、母婴奶嘴入口件、220V 带插头强电小家电（泰 TISI / 马 SIRIM）。
   - **必拒黑名单 C（航空禁限与高运费特货）**：自发热铁粉包（蒸汽眼罩/暖宝宝）、纯电池/充电宝、压缩喷雾/香水/胶水。
4. **区分真实近期动销与引流低价变体**：多变体商品常把“单只替换配件”挂最低价引流，核价必须对齐**同规格完整销售套**的可购变体价，绝不能拿配件引流价或未核实的价格区间直接当盈利依据。

---

## 3. 标准四步执行 SOP

### Step 1：浏览器预热与东南亚在售竞品/变体价采集

1. **本机持久化浏览器预热（推荐首次执行）**：
   - 运行 `browser-open --port 9222` 启动或附着本机 Chrome / Edge（独立持久化目录 `sea-product-research-data/browser-profile`，登录一次长期有效）。
   - 若同时有 Kalodata / FastMoss / Shopdora 导出 CSV，优先用 `import` 与 `discover-skus` 批量导入。
2. **采集 Shopee / TikTok 搜索页与商品详情真实变体价**：
   - 搜索页：`browser-capture --search-platform tiktok --market SG --keyword "hair styling comb set" --out captures/sg-tiktok-search.json`
   - 详情页（自动拦截 Shopee `/api/v4/pdp/get_pc` 底层 XHR 与 TikTok 路由数据，直接在返回 JSON 的 `extracted_product.variants` 输出每个 SKU 的精确售价、库存和销量）：
     `browser-capture --url "https://shopee.sg/product/270410948/26300113608" --out captures/sg-shopee-pdp.json`
   - **登录与人机验证合规处理**：`browser-capture` 默认开启 `--wait-for-human 90` 且复用单一标签页。若触发登录或人机滑块，脚本会自动激活本机浏览器窗口并静默等待最多 90 秒供用户本人手动完成，完成后自动继续提取。**严禁任何自动点击/破解/绕过验证码行为**；若超时未完成，如实记录为异常平台并告知用户。

### Step 2：国内全网源头工厂比价（严禁只抓单一平台！）

**核心原则**：绝不能只看义乌购一家（义乌商贸城档口常有 100–200 套高起订或二批价）。对每个候选品类，**必须执行 `search-suppliers` 横扫全网源头工厂，比出最低单价与最低起批门槛**：

```powershell
.\sea-product-research\scripts\research.ps1 search-suppliers `
  --keyword "蓬松造型梳套装" "美发梳子发夹套装" `
  --include-pattern "梳|发夹" `
  --out sourcing/comb-suppliers
```

- 该命令一次性同步采集并去重比价三大国内货源池：
  1. **1688 源头厂/跨境专供**（通过本机 Chrome/Edge CDP，支持一件代发与 2 件起批源头厂；若无图形界面才加 `--skip-1688` 并必须在报告说明）；
  2. **百度爱采购全国工厂库**（免浏览器免验证直连，聚合**搜好货、卓采汇、慧聪网、一呼百应、找商网**及全国产业带源头工厂直供价与起订量）；
  3. **义乌购 (yiwugo.com)**（自动握手 CSRF JSON 搜索接口 + 自动点进前排详情补抓真实起订量与 SKU 价）。
- 自动剔除低于同批中位价 35% 的**疑似配件/样品引流价**，同时输出 **《全网最低进货单价榜》** 与 **《小资金最低起批门槛榜》**（`suppliers-comparison.md` / `.csv`），从中挑选**同规格单价最低**和**首批起订金最低（优选 <= ¥300）**的货源进入下一步算账。

### Step 3：五国 × 双平台全链路核利与死因拆解（`quick-screen` / `calc-sku`）

1. 将多平台最低工厂报价与海外实测竞品价写入候选 JSON/CSV（注意如实标注 `price_confidence`：已核变体单价填 `"verified_variant"`，仅抓到挂牌区间填 `"unverified_range"`，无实测价留空由系统反推），执行：
   ```powershell
   .\sea-product-research\scripts\research.ps1 quick-screen `
     --input my-candidates.json --live-fx --simulate-missing --out reports/round-01
   ```
2. 如需排查本次运行中各平台接口耗时、拦截或报错明细，随时运行：
   ```powershell
   .\sea-product-research\scripts\research.ps1 diagnostics --since-minutes 180
   ```

### Step 4：向用户输出结构化调研结论（四大必报模块，缺一不可）

每次跑完向用户汇报时，必须清晰、透明地包含以下四部分（可直接依据 `suppliers-comparison.md` 与 `quick-screen.md`）：

1. **平台采集覆盖与异常情况汇报**：
   - 明确列出**国内抓了哪些货源平台（1688 / 百度爱采购[含搜好货等] / 义乌购）、各抓到多少条有效报价**；
   - 明确列出**海外抓了哪些国家与平台（Shopee / TikTok）、哪些站点未走通（如触发人机验证超时、未登录、无变体数据）及具体异常原因与解决建议**。
2. **国内多平台比价结论**：
   - 对比同一商品在 1688、爱采购工厂与义乌购的价格差与起订量差，指出**最低进货价货源**与**最低试错起批金货源**（附带链接）。
3. **怎么计算的（全链路逐项算账公式）**：
   - 严禁只报一个净利数字！必须展示明晰算式：
     `当地售价(折¥) − 进口税(注明SG/MY结账另收或TH清关代扣) − 平台2026全费率(佣金+手续费+5%技术费) − 广告达人预留 − 2%提现汇损 = 跨境回款净额`
     `回款净额 − [工厂拿货价 + 国内集运仓快递摊销(义乌仓/东莞仓) + ¥2代贴单包材 + 跨境直邮藏价(按实重/体积重及特货系数) + COD拒收退货损耗] = 常态单套净利（并附新店免佣期净利与达标最低售价）`。
   - 严格区分**已核实变体价试算结果**与**倒推达标售价（模拟值）**，绝不将模拟倒推行混同为已验证盈利商品。
4. **为什么有利润 / 为什么没有利润（量化死因归因）**：
   - 对亏损或暂缓商品，逐条给出具体原因（例如：海外挂牌价较 18% 净利达标线低 X%、跨境履约运费吃掉售价 X%、起订量 200 套压货 ¥900+ 过高、命中自发热航空特货上浮 30% 运费、或命中美白/美妆 FDA/HSA 准入风险）。

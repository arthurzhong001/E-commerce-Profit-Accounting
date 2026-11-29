---
name: sea-product-opportunity
description: 面向东南亚跨境直邮五国（泰 TH、马 MY、越 VN、菲 PH、新 SG）的小资金轻小件选品、国内全网工厂比价（1688 + 百度爱采购[搜好货/慧聪/工厂直供] + 义乌购）与 2026 全链路利润核算 Skill。支持按国家逐站引导切换代理节点集中慢速采集、连续受限自动熔断降级、单规格 1688 阶梯价提取、逐项公式拆解与自动导出运行诊断。
---

# 东南亚跨境选品、全网工厂比价与分国顺序采集 SOP（通用 Agent 执行指南）

## 1. 定位项目与跨平台命令入口

先读 [运行与命令手册](references/runtime.md) 和 [2026 东南亚五国市场与个体户入驻速查](references/sea-market-playbook-2026.md)。

在仓库内定位 `sea-product-research` 目录（零第三方 `pip` 依赖，Python 3.10+ 开箱即用）：
- **Windows PowerShell / Codex**：`.\sea-product-research\scripts\research.ps1 <子命令> ...`
- **Windows CMD**：`sea-product-research\scripts\research.cmd <子命令> ...`
- **macOS / Linux / WSL / Git Bash**：`./sea-product-research/scripts/research.sh <子命令> ...`
- **通用 Python 入口**：`PYTHONPATH=sea-product-research python -m commerce_research <子命令> ...`

所有输出报告与运行诊断日志（`logs/agent-runs.jsonl`）默认保存在同级 `sea-product-research-data/`（自动创建）。

---

## 2. 选品前置铁律（算账前先排雷，避开必亏坑）

针对**小资金起步、不做重资产海外本土仓、支持个体工商户/个人小卖家跨境直邮**的场景，严格执行四条红线：

1. **锁定跨境直邮五国**：聚焦 **菲律宾 `PH`、马来西亚 `MY`、新加坡 `SG`、泰国 `TH`、越南 `VN`**，主攻 **TikTok Shop 跨境 POP** 与 **Shopee 跨境直邮 (SLS)**。**自动排除印尼 `ID`**。
2. **锁定 30g–200g 非标工具/痛点配件，严禁碰“海运标品耗材”**：
   - **优先靶心**：含包装实重 **30g–200g**（放宽上限 <= 500g）、无电无液体无强磁、包装扁平紧凑（体积重 <= 实重 1.35 倍）、国内源头厂拿货 **¥2–¥15** 且海外能卖到货值 **4.5 倍–8 倍** 的**非标功能小工具/精密配件**（如：桌夹式金属挂架、拼布制带器/缝纫辅料工具、车载卡扣配件、宠物非食品美容小工具、箱包鞋履改良五金件）。
   - **必亏黑名单 A（海运标品耗材）**：抽纸、湿巾、蒸汽眼罩、垃圾袋、洗脸巾、一次性口罩、已被海运大卖卷穿的普通塑料梳套装。
3. **避开 FDA/HSA/TISI 强监管与航空敏感特货**：
   - **必拒黑名单 B（强监管准入）**：美白牙贴、祛斑防晒涂抹护肤美妆（涉东盟 ACD / HSA / FDA 备案）、入口食品保健品宠粮、美瞳、母婴奶嘴、220V 插头强电小家电。
   - **必拒黑名单 C（航空禁限与高运费特货）**：自发热铁粉包（蒸汽眼罩/暖贴）、纯电池/充电宝、压缩喷雾/香水/胶水。
4. **注意克重敏感度**：跨境空运每重 `40g` 新加坡/菲律宾藏价运费就增加约 `¥2.2–¥2.5`，比货源单价时必须同时核对 1688「包装信息」里的真实单件毛重！

---

## 3. 标准四步执行 SOP（国内直连全扫 → 海外按国家顺序逐站切节点集中抓）

> **铁律：严禁把不同国家的 Shopee/TikTok 链接混在一起交替狂刷，也严禁拆成几十次单条 `browser-capture` 耗尽命令自动审批额度！** 必须按下方分阶段、按国家用 `browser-capture-batch` 集中执行。

### Step 1：国内全网源头工厂比价与 1688 详情批量核实（无需外网节点，一次收齐）

1. 先运行 `browser-open --port 9222` 确保本机持久化浏览器就绪。
2. **全网工厂比价（必做）**：对每个候选商品执行 `search-suppliers`（内置 `ProxyHandler({})` 强制国内直连绕过系统代理 + 9222 Chrome 兜底，自动横扫 **1688 + 百度爱采购[搜好货/卓采汇/慧聪/工厂直供] + 义乌购**，并自动隔离件数不符的少件套与单件配件）：
   ```powershell
   .\sea-product-research\scripts\research.ps1 search-suppliers `
     --keyword "桌夹式铝合金耳机挂架" "桌面金属折叠耳机架" `
     --out sourcing/clamp-hanger
   ```
3. **1688 入选货源详情一次批量提取**：把各候选挑出的 Top 1–2 个 1688 详情链接合入**一条**批量命令 `--market CN` 执行，直接读取 `extracted_supplier`（含多规格价、单规格阶梯价、真实起订量 MOQ、一件代发标识、单件包重 `packed_weight_g` 与外包三边 `dimensions_cm`）：
   ```powershell
   .\sea-product-research\scripts\research.ps1 browser-capture-batch `
     --market CN `
     --urls "https://detail.1688.com/offer/828474800640.html" "https://detail.1688.com/offer/736582088953.html" `
     --out captures/cn-1688-details
   ```

### Step 2：海外竞品按国家顺序「逐站提醒切节点 → 单国一次抓完 → 失败自动降级进下一国」

因为 TikTok Shop 严格按出口 IP 锁区（美国/香港 IP 会被强制跳美区），且跨国高频乱跳极易触发 Shopee 流控，**海外采集必须严格按国家顺序一国一国执行**（例如：`TH` 泰国 → `MY` 马来西亚 → `PH` 菲律宾 → `SG` 新加坡）：

1. **在跑某一个国家（例如泰国 `TH`）之前**：
   - 把**所有候选商品在泰国站**的 TikTok 搜索词、Shopee 搜索词和已知详情页 URL 归拢成**同一条** `browser-capture-batch --market TH` 命令；
   - 先提示用户（或在命令运行时由脚本自动在终端弹窗提醒）：**“即将集中抓取【泰国 TH】，请将代理切到泰国节点”**；
   - 执行命令（脚本会自动通过 Cloudflare Trace 校验 9222 浏览器出口 IP 是否已在 `TH`，最多等待 `--wait-for-node 120` 秒，一检测到切换成功立刻以 `5.5s` 拟人随机间隔慢速抓完泰国站全部任务）：
     ```powershell
     .\sea-product-research\scripts\research.ps1 browser-capture-batch `
       --market TH `
       --tiktok-keywords "headphone desk clamp hanger" "bias tape maker set" `
       --shopee-keywords "headphone desk clamp hanger" "bias tape maker 4pcs" `
       --urls "https://shopee.co.th/product/474645430/13196567493" `
       --wait-for-node 120 --delay-seconds 5.5 --circuit-breaker 2 `
       --out captures/market-TH
     ```
2. **中途节点不稳或平台流控的自动熔断与降级规则**：
   - 若该国节点不稳定、超时未切过去、或同一平台连续 `2` 次返回 `platform_access_unavailable` / `region_ip_mismatch`，`browser-capture-batch` 会**自动熔断该国该平台**并写入 `batch-summary.md`，**绝不死磕重试**！
   - 一旦某国某平台熔断，Agent 立即采取**降级补数方案**（使用公开检索到的同市场商品挂牌价并如实标记 `price_confidence: "unverified_listing"` 或 `"unverified_range"`，或读取用户提供的 Shopdora/Kalodata CSV），**然后立刻推进下一个国家（如提醒用户切马来西亚 `MY`，执行 `--market MY`）**！

### Step 3：一键五国 × 双平台全链路核利（自动同步导出正式诊断文件）

汇总各商品国内最低同规格报价与海外各站实测价，执行：
```powershell
.\sea-product-research\scripts\research.ps1 quick-screen `
  --input my-candidates.json --live-fx --simulate-missing --out reports/round-final
```
> 注：`quick-screen` 与 `search-suppliers` 现已**在输出目录内自动生成独立的 `diagnostics.md` 与 `diagnostics.json`**，无需再额外消耗一次命令配额去单独运行 `diagnostics`。

### Step 4：向用户输出结构化调研结论（四大必报模块）

1. **平台与节点采集覆盖及异常清单**：逐站说明国内三渠道（1688 / 百度爱采购 / 义乌购）与海外各国（TH / MY / PH / SG 的 TikTok & Shopee）哪些抓通、哪些因节点/流控触发熔断并改用了何种降级方式。
2. **国内多平台比价与真实包重/起订量结论**：给出同规格最低单价货源与最低首批起订金货源（附链接与实测包重）。
3. **怎么计算的（全链路三步透明公式）**：完整展示每款商品从当地售价到人民币净利的加减乘除算式，严格区分 `实测同规格变体价`、`公开挂牌价(变体未核)`、`区间挂牌价(变体未核)` 与 `反推达标售价`。
4. **为什么有利润 / 为什么没有利润（量化死因归因）**：逐条说明达标空间或亏损死因，给出明确的「优先小批拿货测款 / 仅补核某一个变体价 / 直接淘汰」行动建议。

---
name: sea-product-opportunity
description: 面向东南亚跨境直邮五国（泰 TH、马 MY、越 VN、菲 PH、新 SG）的小资金轻小件选品与全链路利润核算 Skill。支持从 Shopee、TikTok Shop（及 Kalodata/FastMoss/Shopdora 导出或本机 Chrome/Edge CDP）发现动销商品，去义乌购和 1688 匹配源头工厂报价，自动按实重/体积重、义乌仓与东莞深圳仓国内段、跨境藏价运费、2026 各国进口税费、平台佣金（常态全费率 vs 新店免佣期）、广告达人及 COD 退货损耗筛出真正有利润的商品。
---

# 东南亚跨境选品与全链路核利（通用 Agent 执行指南）

## 1. 定位项目与跨平台命令入口

先读 [运行与命令手册](references/runtime.md) 和 [2026 东南亚五国市场与个体户入驻速查](references/sea-market-playbook-2026.md)。

在仓库内定位 `sea-product-research` 目录（零第三方 pip 依赖，Python 3.10+ 开箱即用）：
- **Windows PowerShell / Codex**：`.\sea-product-research\scripts\research.ps1 <子命令> ...`
- **Windows CMD**：`sea-product-research\scripts\research.cmd <子命令> ...`
- **macOS / Linux / WSL / Git Bash**：`./sea-product-research/scripts/research.sh <子命令> ...`
- **任意环境通用 Python 入口**：`PYTHONPATH=sea-product-research python -m commerce_research <子命令> ...`

所有输出报告默认保存在同级 `sea-product-research-data/`（自动创建），也可通过 `--out` 传入任意绝对路径，或设置 `SEA_RESEARCH_DATA_DIR`。

---

## 2. 选品前置铁律（算账前先排雷）

针对**小资金起步、不做重资产海外本土仓、支持个体工商户/中小卖家跨境直邮**的场景，严格执行四条过滤红线：

1. **锁定跨境直邮五国**：聚焦 **菲律宾 `PH`、马来西亚 `MY`、新加坡 `SG`、泰国 `TH`、越南 `VN`**，主攻 **TikTok Shop 跨境 POP** 与 **Shopee 跨境直邮 (SLS)**。**自动排除印尼 `ID`**（印尼严控跨境直邮且强制 SNI/BPOM/Halal 认证）。
2. **严选黄金轻小件，淘汰大泡货**：
   - 优先筛选 **含包装实重 <= 300g（放宽上限 <= 800g）**、包装紧凑（体积重 `长×宽×高/6000` 不超过实重 1.4 倍）、国内拿货价 ¥2–¥25 且海外零售价可达人民币货值 **4 倍–7 倍** 的细分刚需/痛点改良款。
   - 遇到收纳柜、多层塑料架、大体积家纺等“大泡货”，跨境空陆运按体积重计费必亏，直接淘汰（留给海运整柜本土店）。
3. **避开新手高危认证与禁限品**：优先做普通百货、宠物非食品配件、车载小配件、桌面收纳、手工文具、服饰配饰、五金小工具；避开带插头强电小家电（泰国 TISI / 马来 SIRIM）、入口食品保健品与涂抹美妆（各国 FDA）、纯电池/充电宝及航空禁运液体喷雾；带磁/内置纽扣小电池/膏体必须勾选特货标识（运费上浮约 30%）。
4. **区分真实近期动销与累计老爆款**：优先找近 7–30 天内多家店铺有真实增量成交、或差评集中反映某个具体规格缺陷（如尺寸偏小、易断、缺配件）的细分款，避免只看累计几万销量的红海低价引流款。

---

## 3. 标准四步执行 SOP

### Step 1：采集东南亚在售卖家、价格带与需求线索

按当前环境具备的条件按优先级选用（可组合）：

- **方式 A（有选品软件导出表时优先，最快最准）**：读取用户提供的 Kalodata、FastMoss、Shopdora（虾朵拉）或卖家中心导出的 CSV/TSV：
  - 运行 `import --source kalodata|fastmoss-csv|shopdora|tiktok-products|tiktok-keywords` 归档标准快照；
  - 或运行 `discover-skus --market <TH|MY|VN|PH|SG> --platform <tiktok|shopee> --input <导出表.csv>` 自动聚合各店同规格近期动销与可购价格四分位（P25/中位数/P75）。
- **方式 B（本机 Chrome / Microsoft Edge 自动 CDP 采集，无需装 Playwright）**：
  - 先运行 `browser-open --port 9222` 调起本机持久化研究浏览器；
  - 运行 `browser-capture --search-platform tiktok --market PH --keyword "<当地搜索词>" --out captures/ph-search.json`（或传入具体商品详情 `--url`）自动抓取搜索卡片、售价、销量与变体 SKU。
  - **合规边界**：若返回 `login_required` 或 `verification_required`，**严禁尝试自动破解验证码或绕过风控**；直接告知用户在已打开的本机浏览器窗口完成登录或滑块验证，确认恢复后再重跑 `browser-capture`。
- **方式 C（快速探索）**：若仅做早期品类空间试算，可先用公开检索获取目标市场主流零售价区间，并在下一步用 `--simulate-missing` 反推五国达标售价。

### Step 2：在义乌购与 1688 寻找源头工厂同款并核对采购规格

1. **义乌购免浏览器直连检索（零门槛首选）**：
   - 搜索工厂货源：`search-yiwugo --keyword "宠物 指甲剪" --limit 15 --out sourcing/yiwugo-search.json`
   - 读取具体商品真实 SKU 阶梯价、起订量与库存：`fetch-yiwugo --target <商品URL或编号> --out sourcing/yiwugo-detail.json`
2. **1688 搜索与详情提取**：
   - 使用 1–3 个简短精准的中文工厂词（如 `"不锈钢宠物指甲剪"`、`"车载出风口手机支架"`），运行 `browser-capture --search-platform 1688 --keyword "..."` 获取去重排优后的货源链接，再对入选详情页运行 `browser-capture --url https://detail.1688.com/offer/<货号>.html`。
3. **关键规格对齐（必做）**：
   - 核对海外售卖的一套包含几个采购件（`pieces_per_selling_unit`，例如海外按“3个装”卖而 1688 按“单个”报价，则填 `3`）。
   - 记录或合理估算单件**含包装实重 `weight_g`**、**外包装三边 `dimensions_cm` `[长, 宽, 高]`**、**起订量 `moq_pieces`**、以及**发货省份 `supplier_province`**（江浙沪货源系统自动走**义乌集运仓**，广东/福建货源自动走**东莞/深圳集运仓**）。

### Step 3：一键全链路五国双平台核利初筛（`calc-sku` / `quick-screen`）

- **单品即席速算（免建文件）**：
  ```powershell
  .\sea-product-research\scripts\research.ps1 calc-sku --name "防飞溅宠物指甲剪" --cost-cny 3.80 --weight-g 90 --dims 15x8x2.2 --supplier-province 浙江
  ```
  省略 `--market` 与 `--retail-price` 时，直接输出该单品在 **5 国 × 2 平台（共 10 个渠道）达到 18% 净利率所需的最低当地售价、跨境藏价运费与首批备货金**；传入 `--market PH --platform tiktok --retail-price 189` 则精确核算该竞品售价下的真实净利。

- **多品批量对比出报告（主力推荐）**：
  参照 `sea-product-research/examples/quick-screen-lightweight-demo.json` 或极简表格 `sea-product-research/examples/quick-screen-candidates.template.csv` 写入候选商品、1688/义乌购报价及实测竞品价，执行：
  ```powershell
  .\sea-product-research\scripts\research.ps1 quick-screen --input my-candidates.json --live-fx --simulate-missing --out reports/batch-01
  ```
  打开生成的 `quick-screen.md` 与 `quick-screen.csv`，向用户清晰汇报：
  1. **哪些「商品 × 站点 × 平台」入选 `优先试卖`**（同时展示**常态全费率净利**与**新店前 3 个月免佣期净利**）；
  2. **优选国内集运仓**（义乌仓 vs 东莞/深圳仓）及每套成本拆解（拿货价 + 国内运费 + ¥2 代贴单包材 + 跨境藏价运费 + 各国进口税/VAT/LVG + 平台佣金/技术支持费/手续费 + 达人广告预留 + COD 拒收损耗 + 2% 提现汇损）；
  3. **经营风控指标**：每单最高可承受获客成本（`Max CPA`）、保本 `ROAS`、能接受的最高工厂拿货价上限、以及按起订量算出的**首批拿货启动资金（人民币）**；
  4. 被淘汰商品的具体死因（如体积重泡货亏损、Shopee 常态费率过高仅免佣期微利、印尼政策拦截等）。

### Step 4：进货试卖前的精算核验（可选进阶 `inquiry` / `evaluate`）

当用户从 Step 3 初筛榜中挑中 1–3 款准备真金白银小批拿货试卖时：
- 向供应商确认准确的整批实付运费及外箱/单件实测克重；
- 如需留存严格证据链并做保守/基准/乐观三档压力测试或试卖后真实结算单复盘，使用 `inquiry` 和 `evaluate`（详见 `sea-product-research/README.md` 与 `sea-product-research/references/action-decisions.md`）。

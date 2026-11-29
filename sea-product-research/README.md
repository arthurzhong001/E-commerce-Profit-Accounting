# 东南亚选品、国内多平台工厂比价与全链路核利引擎 (`sea-product-research`)

本目录提供零外部依赖（Python 3.10+ 标准库）的东南亚跨境选品采集、国内多平台工厂寻源比价（**1688 + 百度爱采购 + 义乌购**）、运行诊断与单品贡献毛利精算工具。支持 Windows（`scripts\research.ps1` / `scripts\research.cmd`）、macOS / Linux（`scripts/research.sh`）以及 `python -m commerce_research`。

默认可变数据与诊断日志（`logs/agent-runs.jsonl`）输出至仓库同级的 `sea-product-research-data/`（自动按需创建，也可通过 `SEA_RESEARCH_DATA_DIR` 或 `--out` 指定）。

---

## 一、 核心能力一览

### 1. 国内多平台源头工厂比价 (`search-suppliers`) —— 压低拿货成本与起批门槛
- 同步聚合三大货源池：**1688 源头厂/一件代发**（本机 Chrome/Edge CDP）+ **百度爱采购全国工厂库**（免登录聚合搜好货、卓采汇、慧聪网、一呼百应、找商网及工厂直供）+ **义乌购**（自动 CSRF JSON 搜索接口 + 详情真实起订量补抓）。
- 自动识别并隔离低于同批中位价 35% 的**疑似单只配件/样品引流低价**，同时输出 **全网最低单价榜**、**小资金最低起批金榜** 与 **各货源平台连通性诊断表**。

```powershell
.\scripts\research.ps1 search-suppliers --keyword "蓬松美发梳套装" "造型梳发夹" --out reports/suppliers-comb
```

### 2. 全链路五国双平台算账、公式追踪与无利润死因归因 (`quick-screen` & `calc-sku`)
- 读取 [2026 东南亚费率与物流藏价库](configs/sea_rate_cards_2026.json)，自动完成：
  - **轻小件泡重比与高危雷区自动预警**：自动计算体积重（`长×宽×高/6000`），并从品名自动识别**自发热/液体/带电航空特货**（自动上浮 30% 特货藏价运费）、**FDA/HSA/TISI 强监管类目**以及**海运整柜标品耗材陷阱**；
  - **义乌仓 vs 东莞/深圳仓自动择优**及 ¥2/单代贴单包材核算；
  - **2026 精准税费与佣金口径**：校准新加坡（9% OVR GST 买家结账另收）与马来西亚（10% LVG 买家结账另收）不重复扣减卖家税前挂牌价，保留泰国 1 泰铢起清关代扣关税+7% VAT、Shopee 2026 新增 5% 技术支持费、广告达人预留、COD 拒收损耗与 2% 提现汇损；
  - **售价证据分级 + 逐项计算公式 + 死因归因**：严格区分 `实测同规格变体价`、`区间挂牌价(变体未核)` 与 `反推达标售价`，每款商品输出完整三步计算公式与亏损/暂缓原因清单。

```powershell
.\scripts\research.ps1 quick-screen --input examples/quick-screen-lightweight-demo.json --out reports/demo
.\scripts\research.ps1 calc-sku --name "无电美发造型梳10件套" --cost-cny 3.20 --weight-g 110 --market SG --platform tiktok --retail-price 6.70
```

### 3. 单标签页复用 + 底层 XHR 变体直提 + 交互式人工验证等待 (`browser-capture` & `diagnostics`)
- 复用单一持久化浏览器标签页，在 `Page.navigate` 前开启 CDP `Network.enable`，直接截获 Shopee `/api/v4/pdp/get_pc`、`/api/v4/search/search_items` 与 TikTok 详情路由 JSON，顶层输出 `extracted_product.variants`（精确到每个变体的价格、库存与销量）。
- 遇到登录或人机验证时，绝不破解或绕过，自动激活浏览器窗口并静默等待人工完成（默认 `--wait-for-human 90` 秒），所有成功/拦截/报错自动写入结构化日志，可通过 `diagnostics` 一键查看。

```powershell
.\scripts\research.ps1 browser-open --port 9222
.\scripts\research.ps1 browser-capture --url "https://shopee.sg/product/270410948/26300113608" --out captures/sg-pdp.json
.\scripts\research.ps1 diagnostics --since-minutes 180
```

---

## 二、 运行单元测试

```powershell
python -B -m unittest discover -s tests -t . -v
node --test browser-helper/*.test.cjs browser-helper/tests/*.test.cjs
```

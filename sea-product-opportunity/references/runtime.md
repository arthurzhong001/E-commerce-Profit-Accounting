# 运行环境、多平台采集与 CLI 命令速查手册

## 1. 目录与环境约定

- 代码目录：`sea-product-research/`（纯 Python 3.10+ 标准库实现，**零 `pip` 第三方依赖**，Windows / macOS / Linux 开箱即跑）。
- 默认数据与日志目录：同级 `sea-product-research-data/`（自动创建；运行诊断日志自动写入 `sea-product-research-data/logs/agent-runs.jsonl`）。
- 自定义 Python 解释器：若机器有多个 Python，可设置环境变量 `SEA_RESEARCH_PYTHON`；Windows 下 `scripts\research.ps1` 与 `scripts\research.cmd` 会自动探测 `py -3`、`python` 及 Codex 内置 Python。

---

## 2. 核心命令一览（以 Windows PowerShell 为例）

在仓库根目录执行时加前缀 `.\sea-product-research\`：

### A. 国内全网源头工厂比价（找最低进货价 & 最低起订量）

1. **一键横扫 1688 + 百度爱采购（搜好货/卓采汇/慧聪/工厂直供）+ 义乌购**：
   ```powershell
   .\sea-product-research\scripts\research.ps1 search-suppliers `
     --keyword "蓬松美发梳套装" "造型梳发夹套装" `
     --include-pattern "梳" `
     --out sourcing/hair-comb-compare
   ```
   - 输出：`suppliers-comparison.md`（含各渠道连通性表、全网最低单价榜、小资金最低起批金榜、疑似配件引流低价隔离区）、`suppliers-comparison.csv`、`suppliers-comparison.json`。
   - 若当前环境无桌面浏览器，可加 `--skip-1688` 先跑免登录的**百度爱采购 + 义乌购**双渠道比价。

2. **单独调用百度爱采购或义乌购免浏览器接口**：
   ```powershell
   .\sea-product-research\scripts\research.ps1 search-baidu-b2b --keyword "不锈钢宠物指甲剪" --limit 25 --out sourcing/b2b-clipper.json
   .\sea-product-research\scripts\research.ps1 search-yiwugo --keyword "宠物指甲剪" --limit 20 --out sourcing/yiwugo-clipper.json
   .\sea-product-research\scripts\research.ps1 fetch-yiwugo --target https://www.yiwugo.com/product/detail/987508422.html --out sourcing/yiwugo-987508422.json
   ```

### B. 本机 Chrome / Edge 持久化采集（支持底层 XHR 变体直提与人工验证等待）

```powershell
# 1) 启动或附着本机持久化研究浏览器（默认端口 9222，建议首次先手动扫码登录 1688 与目标站点）
.\sea-product-research\scripts\research.ps1 browser-open --port 9222

# 2) 采集 Shopee / TikTok / 1688 搜索页或详情页（自动复用单标签页并拦截底层 XHR JSON）
.\sea-product-research\scripts\research.ps1 browser-capture --search-platform tiktok --market SG --keyword "hair styling comb set" --out captures/tiktok-sg-comb.json
.\sea-product-research\scripts\research.ps1 browser-capture --url "https://shopee.sg/product/270410948/26300113608" --wait-for-human 90 --out captures/shopee-sg-pdp.json
.\sea-product-research\scripts\research.ps1 browser-capture --search-platform 1688 --keyword "美发造型梳套装" --wait-for-human 90 --out captures/1688-comb.json
```
- **详情页变体直出**：Shopee 与 TikTok 详情页采集成功后，返回 JSON 顶层直接包含 `extracted_product.variants`（每个变体的 `sku_id`、`name`、`price_local`、`stock`、`in_stock`），无需手工翻 HTML。
- **人机验证等待**：遇到登录框或人机滑块时，`browser-capture` 会自动置顶浏览器窗口并静默轮询最多 `--wait-for-human 90` 秒供用户手动滑块或扫码，通过后自动继续采集。

### C. 全链路五国双平台算账与诊断排查

1. **批量核利、公式拆解与死因归因报告（`quick-screen`）**：
   ```powershell
   .\sea-product-research\scripts\research.ps1 quick-screen `
     --input sea-product-research/examples/quick-screen-lightweight-demo.json `
     --live-fx --simulate-missing --out reports/demo-screen
   ```
   生成的 `quick-screen.md` 包含：
   - 第一节：**各平台采集覆盖与异常情况清单**（自动汇总哪些平台抓通、哪些未覆盖或被拦截）；
   - 第二节：**五国×双平台核算排名总表**（标注售价可信度：实测变体价 / 区间待核价 / 反推达标价）；
   - 第三节：**逐款三步计算公式明细与亏损/暂缓核心原因归因**。

2. **免建文件命令行单品速算（`calc-sku`）**：
   ```powershell
   .\sea-product-research\scripts\research.ps1 calc-sku --name "无电美发造型梳10件套" --cost-cny 3.20 --weight-g 110 --dims 22x12x2.5 --market SG --platform tiktok --retail-price 6.70
   ```

3. **查看平台运行诊断与异常排查日志（`diagnostics`）**：
   ```powershell
   .\sea-product-research\scripts\research.ps1 diagnostics --since-minutes 180
   ```

---

## 3. 费率与税制配置维护

默认费率、跨境物流首重续重藏价表、各国进口税规则（含 SG 9% OVR GST / MY 10% LVG 买家结账另收口径、TH 10%关税+7%VAT清关代扣口径）位于：
`sea-product-research/configs/sea_rate_cards_2026.json`

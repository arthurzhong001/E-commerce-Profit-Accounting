# 运行环境与 CLI 命令速查手册

## 1. 目录与环境约定

- 代码目录：`sea-product-research/`（纯 Python 3.10+ 标准库实现，**零 `pip` 第三方依赖**，Windows / macOS / Linux 开箱即跑）。
- 默认数据目录：同级 `sea-product-research-data/`（首次写入时自动创建；也可通过环境变量 `SEA_RESEARCH_DATA_DIR` 修改，或在 `--out` 直接传绝对路径）。
- 自定义 Python 解释器：若机器有多个 Python，可设置环境变量 `SEA_RESEARCH_PYTHON` 指向 Python 3.10+ 可执行文件；Windows 下 `scripts\research.ps1` 与 `scripts\research.cmd` 会自动探测 `py -3`、`python` 及 Codex 内置 Python。

---

## 2. 核心命令一览（以 Windows PowerShell 为例）

在 `sea-product-research` 目录执行（在仓库根目录执行时加前缀 `.\sea-product-research\`）：

### A. 算账与批量选品初筛（最常用）

1. **无需建文件，直接速算单品在东南亚五国 × 双平台的售价与利润矩阵**：
   ```powershell
   .\scripts\research.ps1 calc-sku --name "不锈钢宠物指甲剪" --cost-cny 3.80 --weight-g 88 --dims 15x8x2.2 --supplier-province 浙江
   ```
   指定单一市场和实测售价核算真实净利：
   ```powershell
   .\scripts\research.ps1 calc-sku --name "不锈钢宠物指甲剪" --cost-cny 3.80 --weight-g 88 --market PH --platform tiktok --retail-price 189
   ```

2. **批量核利初筛（支持 JSON 或 CSV 输入，输出 Markdown + CSV + JSON 报告）**：
   ```powershell
   # 跑内置四款样本（含3款轻小件与1款反面泡货对比）
   .\scripts\research.ps1 quick-screen --input examples/quick-screen-lightweight-demo.json --out reports/demo-screen

   # 跑极简 CSV 表格输入并联网拉取实时汇率、自动反推未填站点的建议售价
   .\scripts\research.ps1 quick-screen --input examples/quick-screen-candidates.template.csv --live-fx --simulate-missing --out reports/csv-screen
   ```

3. **单独更新五国实时汇率缓存**：
   ```powershell
   .\scripts\research.ps1 fetch-fx --out fx/latest
   ```

### B. 义乌购与本机浏览器自动采集

1. **义乌购免浏览器搜索与详情 SKU 提取**：
   ```powershell
   .\scripts\research.ps1 search-yiwugo --keyword "硅胶理线器" --limit 15 --out sourcing/yiwugo-clips.json
   .\scripts\research.ps1 fetch-yiwugo --target https://www.yiwugo.com/product/detail/984173327.html --out sourcing/yiwugo-984173327.json
   ```

2. **本机 Chrome / Microsoft Edge CDP 自动页面采集（免装 Playwright）**：
   ```powershell
   # 1) 启动或附着本机持久化研究浏览器（默认端口 9222，保留登录态）
   .\scripts\research.ps1 browser-open --port 9222

   # 2) 自动打开并采集 TikTok Shop / Shopee / 1688 搜索页或商品详情页
   .\scripts\research.ps1 browser-capture --search-platform tiktok --market PH --keyword "pet nail clipper" --out captures/tiktok-ph-clipper.json
   .\scripts\research.ps1 browser-capture --search-platform 1688 --keyword "不锈钢宠物指甲剪" --out captures/1688-clipper.json
   .\scripts\research.ps1 browser-capture --url "https://detail.1688.com/offer/770100202.html" --out captures/1688-detail.json
   ```
   > 若站点弹出登录框或人工验证，`browser-capture` 会返回 `login_required` 或 `verification_required` 并保留该浏览器标签页。由用户本人在浏览器窗口手动登录后，Agent 再次运行同一命令即可继续。

### C. 第三方选品表导入与试卖前严苛核验

- `import`：导入 `kalodata`、`fastmoss-csv`、`shopdora`、`tiktok-products`、`tiktok-keywords` 的 CSV/TSV 导出表。
- `discover-skus`：从多店观察样本聚合近期真实动销规格与 P25/中位数价格带（支持 `TH`、`MY`、`VN`、`PH`、`SG`、`ID`）。
- `inquiry` / `evaluate`：基于完整证据链做保守/基准/乐观三档试卖审批与试卖后已结清订单逐单对账。

---

## 3. 费率配置维护位置

默认费率、跨境物流首重续重藏价表、各国进口税率及义乌仓/东莞仓国内快递参数位于：
`sea-product-research/configs/sea_rate_cards_2026.json`

当平台调整某类目佣金或货代更新贴单费时，可直接复制该文件修改并通过 `--rate-cards <自定义路径.json>` 传入。

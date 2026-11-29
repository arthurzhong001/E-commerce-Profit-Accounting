# 东南亚选品与全链路核利引擎 (`sea-product-research`)

本目录提供零外部依赖（Python 3.10+ 标准库）的东南亚跨境选品采集、义乌购/1688 寻源比价与单品贡献毛利精算工具。支持 Windows（`scripts\research.ps1` / `scripts\research.cmd`）、macOS / Linux（`scripts/research.sh`）以及 `python -m commerce_research`。

默认可变数据输出至仓库同级的 `sea-product-research-data/`（自动按需创建，也可通过 `SEA_RESEARCH_DATA_DIR` 或 `--out` 绝对路径指定）。

---

## 一、 核心功能与两阶段选品漏斗

### 阶段 1：快速批量找品核利 (`quick-screen` & `calc-sku`) —— 前期调研主力

无需手工查表填每一笔运费和税率，引擎直接读取 [2026 东南亚费率与物流藏价库](configs/sea_rate_cards_2026.json)，输入 **1688/义乌购拿货价 + 克重 + 包装尺寸 + 竞品售价（可选）**，自动完成：

1. **轻小件适售度与泡货陷阱识别**：自动比较实重与体积重（`长×宽×高/6000`），分级为 `A 黄金轻小件 (<=300g)`、`B 标准可售小件`、`C 偏重/特货谨慎件`、`D 大件/泡货劝退`；特货（带电/液体膏体/带磁）自动按特货渠道上浮 30% 跨境运费。
2. **义乌集运仓 vs 东莞/深圳集运仓自动择优**：根据供应商省份（如义乌购/江浙沪自动走义乌仓，广东/福建自动走东莞/深圳仓）自动估算整批国内快递费 + 货代代贴单与包材耗材费（默认 ¥2.00/单，可改）。
3. **2026 五国双平台全费率 vs 新店免佣期双轨核算**：
   - 覆盖 **菲律宾 `PH`、马来西亚 `MY`、新加坡 `SG`、泰国 `TH`、越南 `VN`** 五大跨境直邮站点（自动拦截限制直邮的印尼 `ID`）；
   - 同时计算 **TikTok Shop 跨境 POP** 与 **Shopee 跨境 SLS**（已含 2026 年 Shopee 新增的 5% 技术支持费、泰国取消 1500 泰铢免税额后的进口关税+7% VAT、马来 10% LVG、新加坡 9% GST、菲律宾 10,000 比索免税红利及越南 20% 平台扣点）；
   - 自动计入 **达人佣金/站内广告预留（TikTok 默认 15%、Shopee 默认 10%）**、**各国 COD 拒收与退货不可回收损耗** 以及 **2% 跨境提现结汇汇损**。

```powershell
# 运行内置 JSON 样例（输出 quick-screen.md / quick-screen.csv / quick-screen.json）
.\scripts\research.ps1 quick-screen --input examples/quick-screen-lightweight-demo.json --out reports/demo

# 运行 CSV 表格模板并自动补算全部五国建议售价
.\scripts\research.ps1 quick-screen --input examples/quick-screen-candidates.template.csv --simulate-missing --live-fx --out reports/csv-demo

# 命令行免文件单品速算
.\scripts\research.ps1 calc-sku --name "硅胶眼镜鼻托10对装" --cost-cny 1.80 --weight-g 35 --dims 8x6x2 --supplier-platform yiwugo
```

---

### 阶段 2：自动化数据采集 (`search-yiwugo` / `browser-capture` / `import`)

1. **义乌购免浏览器直连采集**：
   ```powershell
   .\scripts\research.ps1 search-yiwugo --keyword "宠物 指甲剪" --limit 15 --out sourcing/yiwugo-list.json
   .\scripts\research.ps1 fetch-yiwugo --target 984173327 --out sourcing/yiwugo-984173327.json
   ```
2. **本机 Chrome / Microsoft Edge CDP 自动采集（免装 Playwright）**：
   直接调用 Windows/macOS/Linux 本机自带的 Chrome 或 Edge，使用独立持久化目录保留登录态，自动抓取 Shopee、TikTok Shop 与 1688 搜索页及详情页：
   ```powershell
   .\scripts\research.ps1 browser-open --port 9222
   .\scripts\research.ps1 browser-capture --search-platform tiktok --market PH --keyword "pet nail clipper" --out captures/ph-tiktok.json
   .\scripts\research.ps1 browser-capture --search-platform 1688 --keyword "不锈钢宠物指甲剪" --out captures/1688-search.json
   ```
3. **第三方选品库 CSV/TSV 导入与多店动销规格聚合**：
   支持导入 `kalodata`、`fastmoss-csv`、`shopdora`、`tiktok-products`、`tiktok-keywords`（表头映射见 [discovery-column-mapping.json](examples/discovery-column-mapping.json)）：
   ```powershell
   .\scripts\research.ps1 import --source kalodata --market PH --observed-on 2026-11-28 --period "近30天" --input my-kalodata.csv --out imports/kalodata-ph.json
   .\scripts\research.ps1 discover-skus --market PH --platform tiktok --input examples/seller-observations.csv --observed-on 2026-11-28 --out reports/discovery-ph
   ```

---

### 阶段 3：小批进货前的严苛核验与实单复盘 (`inquiry` / `evaluate`)

针对初筛胜出的 Top 3 款式，在下单备货前可用 [询价模板](examples/sourcing-inquiry.template.json) 与 [成本核验模板](examples/opportunity-costs-th.template.json) 进行保守/基准/乐观三档压力测试，并在试卖结清后按订单对账实际利润（详见 [行动分级与实单对账说明](references/action-decisions.md)）。

---

## 二、 运行单元测试

```powershell
python -B -m unittest discover -s tests -t . -v
node --test browser-helper/*.test.cjs browser-helper/tests/*.test.cjs
```

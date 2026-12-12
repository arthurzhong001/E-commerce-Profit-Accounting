# Shopee MY/SG 与 TikTok 搜索种子词与抓包指引（`seed-queries.md`）

运行 `.\sku-screener\scripts\run.ps1 discovery-seeds --category all` 可直接打印完整 URL 列表。

## 一、推荐种子词（按类目）

### 1. 家居清洁（`home_cleaning`）
- **Shopee MY**（默认过滤 `minPrice=25&maxPrice=65`）：
  - `berus celah tingkap`（窗槽缝隙刷）
  - `silicone sink splash guard`（水槽硅胶挡水板）
  - `microfiber window blind brush`（百叶窗超细纤维刷）
  - `drain hair catcher silicone`（硅胶地漏防堵网）
- **Shopee SG**（默认过滤 `minPrice=12&maxPrice=35`）：
  - `crevice cleaning brush`、`kitchen silicone squeegee`、`lint roller reusable`、`gap dust cleaner`
- **TikTok 网页搜索/标签**：
  - `racuntiktok cleaning`、`barangviral rumah`、`kitchen cleaning hack malaysia`、`window groove brush`

### 2. 宠物用品（`pet_supplies`）
- **Shopee MY**（`minPrice=25&maxPrice=65`）：
  - `sikat bulu kucing`（猫咪梳毛刷）
  - `pet hair remover roller`（宠物粘毛滚筒）
  - `silicone pet lick mat`（宠物硅胶舔食垫）
  - `cat grooming glove`（猫咪除毛手套）
- **Shopee SG**（`minPrice=12&maxPrice=35`）：
  - `pet fur remover brush`、`cat deshedding comb`、`dog paw cleaner silicone`、`pet slow feeder mat`
- **TikTok 网页搜索/标签**：
  - `racuntiktok kucing`、`pet hair remover viral`、`kucing malaysia`、`cat grooming hack`

## 二、安全采集通道说明（严禁 DevTools 自动刷个人 Shopee 主号）

1. **云端批量初筛（推荐，0 主号风险）**：使用 `discovery-fetch-apify --market MY --platform shopee --keyword "<词>" --category <类目> --dry-run` 先查 7 天缓存与本月余额，经确认后去掉 `--dry-run` 采集并自动写入假设池。
2. **免费第三方 CSV/TSV 导入**：从 Kalodata / FastMoss / 卖家精灵 / Shopee 卖家后台导出的选品表，可直接运行 `discovery-import-csv --file <路径> --category <类目> --source <source_type> --keyword "<词>"` 入库。
3. **人工正常浏览 + `browser-helper` 被动读 DOM（仅限 Top 1–2 过线赛道）**：
   - 确认本地工作台已在 `127.0.0.1:8765` 运行，并在扩展弹窗完成 43 位配对码绑定。
   - **严禁**使用 Chrome DevTools 脚本自动连刷 Shopee 搜索页或自动点击 1–3 星标签。仅在您正常人工慢速浏览过线头部商品时，手动切到 **1–3 星差评** 标签页，点击**「抓取当前商品 1–3 星差评」**（纯被动读取当前 DOM，自动按 `review_hash` 去重；列表抓取亦已内置 Shopee 0 结果「猜你喜欢」拦截）。

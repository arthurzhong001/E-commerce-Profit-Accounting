# CLI、REST API 与测试参考手册

本文件是 [`../SKILL.md`](../SKILL.md) 的详细速查附录，严格对应 `sku-screener/sku_screener/__main__.py` 与 `server.py` 当前实现。

## 1. CLI 子命令总表

Windows 前缀：`.\sku-screener\scripts\run.ps1 <子命令>`
macOS / Linux 前缀：`PYTHONPATH=sku-screener python3 -B -X utf8 -m sku_screener <子命令>`

| 子命令 | 必填参数 | 可选参数与默认值 | 作用 |
| --- | --- | --- | --- |
| `workbench` | 无 | `--port 8765`, `--no-open` | 启动 `127.0.0.1` 本地 Web 工作台 |
| `fetch-fx` | 无 | `--no-rescore` | 拉取实时 CNY→SEA 汇率写入 `sku-screener-data/fx/`，默认自动重算 |
| `apify-search` | `--market SG\|MY\|PH\|TH\|VN`, `--platform shopee\|tiktok`, `--keyword "..."` | `--limit 25`（上限 50；Shopee `gio21` 最低 10）, `--refresh` | Apify 实时采集（默认走 7 天 SQLite 缓存与 \$4.50/月软上限） |
| `reverse-lookup` | `--piece-price-cny X`, `--weight-g Y`, `--moq Z`（别名 `--moq-pieces`） | `--title "..."`, `--supplier-url "..."`, `--search MKT PLAT KW`（可重复，3 参数一组）, `--limit 10` | 省略 `--search` 为 ¥0 离线 10 通道反推；传 `--search` 额外反查对应海外通道 |
| `db-import` | `<path>` | `--market`, `--platform`, `--source`, `--no-rescore` | 幂等导入 CSV/TSV（UTF-8/GBK/UTF-16）或 JSON，默认重算 |
| `db-list` | 无 | `--stage`, `--market`, `--pass-only`, `--search`, `--limit 100`, `--json` | 按条件列出并排序 SKU |
| `db-detail` | `<id-or-slug>` | `--json` | 查看单个 SKU 的全部国内报价与 5×2 通道核算快照 |
| `db-rescore` | 无 | 无 | 按当前 `settings` 与最新汇率重算全库 SKU |
| `settings` | 无 | `--show`, `--set KEY=VAL`（每个配置项各用一次） | 查看或更新筛选门槛（更新后自动全量重算） |
| `db-clear` | `--yes` | 无 | 清空当前库全部 SKU 与 Apify 缓存，保留设置与月度额度账本（**危险，需用户确认**） |
| `discovery-fetch-amazon` | 无 | `--category all\|home_cleaning\|pet_supplies`, `--site all\|us\|jp`, `--from-html <路径>`, `--refresh`（别名 `--no-cache`） | 抓取美/日亚 Movers & Shakers 榜单入库（支持离线 HTML，24h 缓存） |
| `discovery-filter` | 无 | `--min-profit-cny 6.00`, `--min-margin 0.15`, `--rescan` | 对上游发现池运行风控过滤与 60g/100g/150g 成本红线反推 |
| `discovery-export-pending` | 无 | `--limit 20`, `--json` | 导出已过硬过滤且未评估的发现候选（含差评与成本红线） |
| `discovery-save-eval` | `--file <path>` | 无 | 校验并落库 Agent 100 分评审与微创新方案 JSON 数组 |
| `discovery-brief` | 无 | `--top 5`, `--out <path>` | 生成每日上游机会发现简报 Markdown（默认 `sku-screener-data/exports/discovery_brief_YYYY-MM-DD.md`） |
| `discovery-promote` | `<candidate_id>` | `--proposal-index 0`, `--name-zh "..."` | 将人工批准的发现候选单向晋升至下游 `skus`（仅写 `skus`，`stage=sourcing`） |
| `discovery-seeds` | 无 | `--category all\|home_cleaning\|pet_supplies`, `--json` | 输出 Shopee MY/SG 与 TikTok 网页搜索种子链接 |
| `discovery-ingest-json` | `--file <path>` | 无 | 批量入库离线脚本或手动导出的列表/差评 JSON（支持 `list`/`reviews`/`batch`） |
| `discovery-fetch-apify` | `--market MY\|SG`, `--platform shopee\|tiktok`, `--keyword <kw>`, `--category home_cleaning\|pet_supplies` | `--limit 30`, `--refresh`, `--dry-run` | 通过 Apify 云端零主号风险抓取发现列表（共享 7 天缓存与 \$4.50 月软上限，严格 `is_hypothesis=1`） |
| `discovery-import-csv` | `--file <path>`, `--category home_cleaning\|pet_supplies`, `--source <source_type>` | `--keyword <kw>` | 导入第三方选品平台或官方后台 CSV/TSV 至上游发现假设池（兼容 UTF-8/GB18030 与中英文表头） |
| `discovery-niche-report` | 无 | `--category all\|home_cleaning\|pet_supplies`, `--source all`, `--min-samples 3`, `--json`, `--out <path>` | 按细分关键词聚合计算 6 项市场与竞争硬指标（自动排除电动/长杆/跨类污染项），输出过线赛道与头部链接 |
| `discovery-purge-keyword` | `--keyword <kw>`, `--yes` | `--source <source_type>` | 按关键词安全清理未晋升的污染/脏数据候选（自动保护已晋升记录） |

## 2. 本机 HTTP REST API 路由表（`127.0.0.1:8765`）

鉴权与安全机制（注意：`server.py` **不校验** `X-Requested-With`）：
- **工作台读取**：校验本机 Host 和请求来源，拒绝浏览器标记的跨站 API 请求。读接口使用只读数据库事务。
- **工作台接口（Workbench check）**：校验 `Host` 为 `127.0.0.1` 或 `localhost`（含端口）、若携带 `Origin` 则须等于 `http://{host}`；写接口额外要求 `Content-Type: application/json`。
- **浏览器扩展接口（Ext check + Bearer）**：要求来源 IP `127.0.0.1`、`Host` 为 `127.0.0.1:<port>`、`Origin`（如携带）匹配 `chrome-extension://[a-p]{32}`，并携带 `Authorization: Bearer <pairing_token>`。

| 方法与路径 | 校验级别 | 作用 |
| --- | --- | --- |
| `GET /`, `/index.html`, `/static/<file>` | Workbench | 静态前端资源 |
| `GET /api/skus`, `GET /api/skus/<target>` | Workbench | SKU 列表（支持 `?bucket=recommended\|needs_sourcing\|rejected&markets=MY,SG` 返回同源上限、`verify_tier` 与 `bucket_counts`）与详情 |
| `GET /api/settings`, `GET /api/export` | Workbench | 读取门槛设置或下载 CSV/Markdown 附件（`?format=csv\|md&stage=...`） |
| `GET /api/apify/status`, `GET /api/llm/settings`, `GET /api/browser-pairing` | Workbench | 查看 Apify 预算状态、LLM 配置状态、扩展配对信息 |
| `GET /api/skus/<id>/source-domestic/<job_id>` | Workbench | 轮询异步国内免费寻源任务状态 |
| `POST /api/skus/<id>/source-domestic` | Workbench + JSON | 启动百度爱采购 + 义乌购异步免费寻源 |
| `POST /api/pipeline/source-batch`, `GET /api/pipeline/source-batch/<job_id>` | Workbench（POST 需 JSON） | 启动并轮询批量免费初筛寻源队列 |
| `POST /api/skus`, `PATCH /api/skus/<target>`, `DELETE /api/skus/<target>` | Workbench（POST/PATCH 需 JSON） | 新增、更新并重算、删除单个 SKU |
| `POST /api/skus/<target>/quotes`, `PATCH /api/skus/<target>/quotes/<quote_id>`, `POST /api/skus/<target>/listings` | Workbench + JSON | 新增或选定国内报价。PATCH 可更新运费、人工规格核验，以及当前报价的含包装克重 `packed_weight_g`、三维包装尺寸 `package_dimensions_cm` 和称重确认状态 `weight_status`。新增海外观测时，确认变体价须提供有效链接、变体和正售价，同一手工挂牌变体只改售价时保留原销量 |
| `POST /api/apify/search`, `POST /api/translate` | Workbench + JSON | Apify 可用 `auto_source: true` 为本次入库商品排队寻源。寻源条数默认沿用采集 `limit`，可用 `source_limit` 单独设置。翻译支持本地词表和 LLM |
| `POST /api/reverse-lookup/estimate`, `POST /api/reverse-lookup/search` | Workbench + JSON | 离线反推试算；按选定通道触发海外反查 |
| `POST /api/simulate`, `POST /api/import`, `POST /api/reset-data` | Workbench + JSON | 单条利润试算；CSV/TSV/JSON 上传导入（可选 `auto_source: true`）；清空数据（需 `{"confirm": true}`） |
| `PUT /api/settings`, `PUT /api/apify/config`, `PUT /api/llm/settings` | Workbench + JSON | 更新筛选门槛、Apify Token/Actor 配置、LLM 配置 |
| `POST /api/browser-pairing` | Workbench + JSON | 显示或轮换浏览器扩展配对码 |
| `GET /api/ingest/browser/skus`, `POST /api/ingest/browser` | Ext + Bearer（POST 需 JSON） | 浏览器扩展搜索 SKU 并推送实测变体价/采购预览 |
| `POST /api/discovery/ingest` | Ext + Bearer + JSON | 浏览器扩展推送 Shopee MY/SG 列表、1–3 星差评与 TikTok 搜索线索至上游发现池（`discovery_*` 表，与下游隔离） |

## 3. 环境变量、枚举与导入规则

- **环境变量**：
  - `SKU_SCREENER_DATA_DIR`：覆盖默认数据目录 `../sku-screener-data`。连接本地数据库的测试和演示使用临时目录。
  - `APIFY_API_TOKEN`：Apify API Token（优先级高于 `sku-screener-data/secrets.json`）。
  - `APIFY_PROXY_MODE`：`direct`（默认，直连 `api.apify.com` 规避代理 TLS EOF）或 `system`（走系统代理）。
- **SKU 阶段枚举（`stage`）**：`inbox`、`sourcing`、`verifying`、`shortlist`、`sampling`、`rejected`。
- **常用 `settings` 键**：`target_net_margin`、`min_profit_cny`、`max_trial_cash_cny`、`strict_capital_gate`、`batch_sets`、`min_monthly_sales`、`max_monthly_sales`、`min_cumulative_sales`、`min_weight_g`、`max_weight_g`、`markets`、`platforms`。
- **CSV/TSV 导入要点**：
  - 示例表头：`name_zh,market,platform,retail_price_local,currency,monthly_sales,url`
  - 售价须为对应站点本币的单一数值；区间价、模拟价或非本币报价不会当作确认利润。
  - 仅明确月销/近 30 天销量列计入 `monthly_sales`；`sold`/`sales`/`销量` 等周期不明列标记为 `unverified_period`。

## 4. 自动化测试验证命令

在仓库根目录执行（纯标准库，无需激活虚拟环境）：

```powershell
# 1. Python 单元测试（入口自动隔离正式库）
.\sku-screener\scripts\run.ps1 test -v

# 2. 浏览器扩展 Node 测试使用本地样例
node --test .\sku-screener\browser-helper\*.test.cjs .\sku-screener\browser-helper\tests\*.test.cjs
```

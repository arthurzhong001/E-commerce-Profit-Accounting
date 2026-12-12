# 东南亚跨境上游选品发现引擎（`sea-product-discovery`）落地规划书

> **用途**：可直接交给编码 Agent（Claude Code / Codex / Cursor / Gemini CLI 等）按阶段实施的产品与技术设计方案。  
> **定位**：作为现有 `sku-screener`（下游核价与终审系统）的上游发现漏斗，专攻**个人个体户起步、TikTok Shop 东南亚（MY/SG 优先）主卖、Shopee 参照、家居收纳清洁 & 宠物用品、书桌实拍 + AI 内容放大**的选品场景。

---

## 一、目标边界与系统铁律

在写第一行代码前，编码 Agent 必须严格遵守以下约束，确保新模块完全融入现有仓库的工程纪律：

*   **零新增第三方依赖**：延续现有架构，后端仅用 Python 3.10+ 标准库 + SQLite，扩展与前端仅用原生 JS/HTML/CSS，不引入任何 `pip` 或 `npm` 依赖，本地服务仅监听 `127.0.0.1`。
*   **假说与终审绝对隔离（诚实红线）**：上游发现阶段产生的目标售价、估算克重、微创新套装成本均属于**选品假说（`hypothesis`）**，只能写入独立的 `discovery_*` 数据表，严禁混入现有正式库的挂牌主记录、供应商实核报价或拿样终审快照；晋升至下游 `sea-sku-screener` 后必须按正常流程重新完成 6 项拿样硬条件核验。
*   **零 Apify 额度消耗**：上游发现链路禁止自动触发 Apify，保护本月剩余的 \$1.43 预算，所有数据均通过公开页面轻量抓取、本地浏览器扩展人工触发捕获或手工导入获取。
*   **“80% 自动 + 20% 轻触发”反爬策略**：不对 Shopee / TikTok 强风控页面编写易失效的无头爬虫；改由已有 `browser-helper` 扩展在用户正常登录态下“一键捕获当前列表/差评”，把开发精力集中在规则排雷、财务倒推和 Agent 评审上。
*   **向后兼容**：不破坏现有 `sku_workbench.sqlite3` 数据与已有接口，原有 Python 单元测试与浏览器扩展 Node 测试必须全部保持通过。

---

## 二、目录与文件变更规划

遵循仓库现有的**文档 / 代码 / 数据三分离**边界，所有新增与修改文件路径如下：

```text
marketResearch/
├── AGENTS.md                                      # [修改] 增加上游 discovery Skill 路由说明
├── .agents/skills/
│   ├── sea-sku-screener/                          # [不变] 原有下游核价与终审 SOP
│   └── sea-product-discovery/                     # [新增] 上游选品发现 Skill
│       ├── SKILL.md                               # 端到端发现工作流、调用顺序与输出规范
│       └── references/
│           ├── scoring-rubric.md                  # 60秒快筛与100分视觉/溢价打分细则
│           ├── micro-innovation-playbook.md       # 差评转改良、减重、轻套装方案与1688寻源词规范
│           └── seed-queries.md                    # 家居收纳清洁 & 宠物用品的马/新/美/日搜索种子库
├── sku-screener/
│   ├── sku_screener/
│   │   ├── db.py                                  # [修改] Schema v10 → v11，新增 discovery_* 表与迁移逻辑
│   │   ├── discovery_sources.py                   # [新增] 美亚/日亚飙升榜抓取(带本地缓存与HTML导入兜底)
│   │   ├── discovery_pipeline.py                  # [新增] 规则硬排雷、财务倒推上限、候选晋升与每日简报生成
│   │   ├── server.py                              # [修改] 新增 /api/discovery/* 本机接口
│   │   └── __main__.py                            # [修改] 新增 discovery-* 系列 CLI 子命令
│   ├── browser-helper/
│   │   ├── content_discovery.js                   # [新增] Shopee/TikTok 搜索列表与 Shopee 1-3星差评提取器
│   │   ├── popup.html / popup.js                  # [修改] 增加「捕获搜索列表」「捕获商品差评」两个按钮
│   │   └── tests/discovery_extract.test.cjs       # [新增] 提取器离线 DOM 样本单元测试
│   └── tests/
│       └── test_discovery_pipeline.py             # [新增] Schema迁移、排雷、财务倒推、简报与晋升单元测试
└── sku-screener-data/
    └── exports/
        └── discovery_brief_YYYY-MM-DD.md          # [运行期产物] 每日 Top 5 候选机会简报（不入 Git）
```

---

## 三、数据库设计（SQLite v10 → v11）

在 `db.py` 中新增 v11 迁移脚本，建立 3 张完全独立的发现层数据表，避免污染现有表结构：

### 1. `discovery_candidates`（上游候选池）
存储从各矿源捕获的原始信号与确定性初筛结果：
*   `id` (INTEGER PRIMARY KEY)
*   `dedupe_key` (TEXT UNIQUE)：按 `source_type + canonical_url`（或标题标准化指纹）去重
*   `source_type` (TEXT)：枚举值 `amazon_us_movers` / `amazon_jp_movers` / `shopee_my_list` / `shopee_sg_list` / `tiktok_my_video` / `tiktok_sg_video` / `manual_1688`
*   `category_bucket` (TEXT)：首期固定为 `home_cleaning`（家居收纳清洁）或 `pet_supplies`（宠物用品）
*   `source_url` (TEXT)、`title` (TEXT)、`thumbnail_url` (TEXT)
*   `observed_price_local` (REAL)、`observed_currency` (TEXT)：原始页面观测价（仅作发现参考）
*   `observed_sales_hint` (TEXT)：如 `"320 sold/month"` / `"58k views"`（原样保留，严禁冒充真实月销）
*   `rating_score` (REAL)、`review_count` (INTEGER)、`is_local_seller_hint` (INTEGER)
*   `hard_filter_status` (TEXT)：`pending` / `passed` / `rejected` / `bundle_only`
*   `hard_filter_reason` (TEXT)：如命中敏感品词、超重、低客单（MY < RM25 标记为 `bundle_only` 而非直接丢弃，供微套装改造）
*   `max_cost_cny_60g` / `max_cost_cny_100g` / `max_cost_cny_150g` (REAL)：调用现有 `scoring.py` 引擎按 TikTok MY/SG 费率卡倒推的单件拿货上限
*   `status` (TEXT)：`new` / `filtered` / `evaluated` / `shortlisted` / `promoted` / `archived`
*   `promoted_sku_id` (INTEGER NULL)：晋升到正式库后的关联 ID
*   `captured_at` (TEXT)、`raw_payload_json` (TEXT)

### 2. `discovery_reviews`（差评原始语料表）
存储从 Shopee 竞品捕获的 1–3 星差评，专门喂给 Agent 做微改造与脚本钩子：
*   `id` (INTEGER PRIMARY KEY)
*   `candidate_id` (INTEGER, FK → `discovery_candidates.id`)
*   `star_rating` (INTEGER)：限定存储 1–3 星为主
*   `review_text` (TEXT)、`review_lang` (TEXT)、`review_date` (TEXT)
*   `captured_at` (TEXT)

### 3. `discovery_evaluations`（Agent 评审与微改造方案表）
显式标记 `is_hypothesis = 1`，保存 LLM Agent 结构化打分与溢价改造方案：
*   `id` (INTEGER PRIMARY KEY)
*   `candidate_id` (INTEGER, FK → `discovery_candidates.id`)
*   `is_hypothesis` (INTEGER DEFAULT 1 NOT NULL)
*   `rubric_scores_json` (TEXT)：分项得分（见第四节评分表）
*   `total_score` (INTEGER)：0–100 分
*   `verdict` (TEXT)：`top_pick`（≥75 分）/ `watch`（60–74 分）/ `reject`（<60 分）
*   `pain_points_json` (TEXT)：从差评/标题提炼的 Top 3 痛点
*   `upgrade_proposals_json` (TEXT)：1–2 个零开模微改造方案（换材质/配色、减重包装、或 ≤150g 轻量场景套装），包含假设目标售价（RM/SGD）、假设套装重量、倒推成本红线
*   `sourcing_1688_queries_json` (TEXT)：升级款中文 1688 搜索词数组（而非原版通货词）
*   `tiktok_hook_idea` (TEXT)：1 句书桌实拍前 3 秒视觉钩子构想
*   `evaluated_at` (TEXT)

---

## 四、四大核心模块详细设计

### 模块 1：数据捕获层（80% 自动 + 20% 扩展轻触发）

#### A. 全自动时间差矿源（`discovery_sources.py`）
*   **抓取目标**：Amazon US 和 Amazon JP 的 Movers & Shakers（飙升榜）下的 `Home & Kitchen` 与 `Pet Supplies` 子榜。
*   **实现规范**：
    *   纯 `urllib.request` + `html.parser` 实现，带随机 UA、请求间隔（≥3 秒）与 **24 小时本地文件缓存**（存放在 `sku-screener-data/cache/discovery/`）。
    *   内置价格过滤：仅保留美亚 `$12–$40`、日亚 `¥1,200–¥4,500` 的轻小非标工具候选。
    *   **兜底机制**：若遇到 Amazon 临时验证码拦截，脚本不报错崩溃，而是记录诊断日志并支持 `--from-html <本地保存的网页文件>` 离线解析同一套逻辑，确保链路永不断裂。

#### B. 浏览器扩展轻触发捕获（升级 `browser-helper`）
在现有配对码与本机安全校验体系上，在扩展弹窗增加 2 个按钮，调用本机 `POST http://127.0.0.1:8765/api/discovery/ingest`：
1.  **「捕获当前搜索列表」**：
    *   适配站点：Shopee MY/SG 搜索页、TikTok 网页版标签/搜索页（如 `#racuntiktok`、`#barangviral`）。
    *   提取字段：最多抓取当前已加载的前 20–30 张商品/视频卡片（标题、链接、价格、销量/播放量文本、评分、缩略图 URL、是否显示 Local 标签）。
    *   **防 DOM 变更设计**：采用“多备选选择器 + 文本正则兜底（如匹配 `RM\s?\d+`、`S\$\s?\d+`、`\d+\s?sold`）”，避免平台改一次 class 名就彻底失效。
2.  **「捕获当前商品 1–3 星差评」**：
    *   适配站点：Shopee MY/SG 商品详情页（用户手动点到 1–3 星评价标签页后点击按钮）。
    *   提取当前页可见的星级、评论正文与日期，自动按当前页面 URL 关联到 `discovery_candidates` 对应记录（若候选尚未入库，自动顺带创建候选记录）。

---

### 模块 2：Python 确定性排雷与财务倒推层（`discovery_pipeline.py`）

**设计原则**：所有能用确定性代码算清的事情，全部交给 Python 在 1 秒内跑完，**绝不浪费 LLM Token 去过滤明显不合格的废品**。

1.  **复用合规排雷引擎**：调用现有敏感品与风控识别逻辑，直接将带电、液体、膏体、粉末、强磁、自发热、食品、化妆品、医疗器械、易碎玻璃陶瓷、大体积家具与疑似大牌仿品标为 `rejected`。
2.  **客单价与套装分流**：
    *   Shopee/TikTok 观测价在 **MY RM25–75** 或 **SG SGD 12–35** 之间 → 标为 `passed`（直接可做单品/升级款）。
    *   观测价偏低（如 MY RM8–24.99）但非敏感品 → 标为 `bundle_only`（提示 Agent 必须通过“轻量微套装”把客单拉到 RM28+ 才允许通过，否则淘汰）。
3.  **财务倒推安全线（复用 `scoring.py`）**：
    *   针对每条过筛候选，自动调用现有 2026 费率卡与本地汇率缓存，以 **TikTok Shop MY（15% 广告/联盟预留）** 为基准通道，按 **发现阶段安全净利门槛（默认单件净利 ≥ ¥6.00、净利率 ≥ 15%，独立于下游的 ¥3.00 / 10% 门槛）**，倒推出 **60g / 100g / 150g** 三个典型重量档位下的 `max_cost_cny`（最高可承受的 1688 含套装采购上限）。
    *   对于来自美亚/日亚的时间差候选（尚无东南亚价格），按“美亚价 × 0.35–0.45 换算马币，锚定 RM32 / RM45 两档假设售价”试算参考上限，明确标注为假说。

---

### 模块 3：AI Agent 评审与微改造层（`.agents/skills/sea-product-discovery/`）

通过 CLI 形成 **“Python 吐出待评 JSON → Agent 严格按 Rubric 评审与构思 → Python 回写结果并生成简报”** 的解耦闭环。

#### A. 60 秒快筛与 100 分打分细则（写入 `references/scoring-rubric.md`）

| 评估维度 | 满分 | 评分标准（紧扣“书桌实拍 + AI 放大 + 轻小高溢价”） | 一票否决红线 |
| :--- | :---: | :--- | :--- |
| **1. 3 秒视觉反差与痛点直观度** | **25 分** | 静音状态下能否 3 秒看懂“脏→净 / 乱→齐 / 烦→爽”？无需长文字解释得 20–25 分；需口播解释得 ≤10 分 | 得分 < 10 分直接 `reject` |
| **2. 书桌单人实拍友好度** | **20 分** | 一张书桌 + 手机单手即可拍完（含宠物毛模拟布料演示），无需真人出镜/复杂外景/真宠配合得 16–20 分 | 必须室外大场景或强依赖真宠高难度配合 → `reject` |
| **3. 感知溢价与去标品潜力** | **25 分** | 材质（液态硅胶/磨砂合金/精密结构件）或微套装形态能否支撑 3.5 倍以上倍率？一眼看出地摊 2 元货得 ≤8 分 | 无法通过换材质或微套装摆脱 RM15 以下价格战 → `reject` |
| **4. 供给与内容信息差** | **15 分** | 美日已起势但马新稀缺，或 Shopee 有稳定销量但主图丑/无视频、且非 Local 卖家低价霸榜得 12–15 分 | 马来西亚本土店已泛滥且卖 RM9.90 包邮 → 扣至 0 分 |
| **5. 物理履约友好度（轻/耐摔/无尺码）** | **15 分** | 预计含包装 ≤150g、耐摔不易损、无尺码/色差退货纠纷得 12–15 分 | 明显易碎、超 300g 或强尺码依赖 → `reject` |

*   **裁决线**：总分 **≥ 75 分**且未触发任一红线 → `top_pick`；**60–74 分** → `watch`；**< 60 分** → `reject`。

#### B. 强制“微改造 / 去标品化”生成器（写入 `references/micro-innovation-playbook.md`）
对每一个进入 `top_pick` 或 `watch` 的候选，Agent **禁止**只建议“去 1688 搜原品”，必须至少给出 **1–2 套零开模改良提案**：
1.  **差评补丁法**（若 `discovery_reviews` 有语料）：直接针对高频 1–3 星差评给出物理替换方案（如“差评吐槽背胶易掉 → 1688 指定搜 3M/水洗纳米无痕胶升级款”）。
2.  **轻量化套装法**（`bundle_only` 候选强制触发）：设计 `核心主品 + 1–2 个 ≤¥3 的强关联轻小配件 + 轻质磨砂自封袋`，确保总重 **≤150g**、目标售价拉到 **RM29–55**，并用 Python 算出的 `max_cost_cny_100g / 150g` 反向校验套餐采购预算是否合理。
3.  **包装减重法**：显式提示去除无意义的厚重彩盒、改用轻质中性包装以压低计费重区间。
4.  **自动生成 1688 升级搜索词**：输出 2–3 个带材质/工艺限定词的中文词（例如不是搜“理线器”，而是搜“液态硅胶 按扣 理线绑带 跨境 磨砂”）。

#### C. 搜索种子库（写入 `references/seed-queries.md`）
预置首批 **家居收纳清洁** 与 **宠物用品** 的高频查询链接模板（自动拼接 `minPrice=25&maxPrice=65` 等 URL 参数），每天 Agent 直接把当天要逛的 3–5 个链接推给用户点开捕获，避免漫无目的乱刷：
*   **家居收纳清洁**：`gap cleaning brush set`、`window track cleaner`、`silicone cable organizer`、`no drill bathroom organizer`、`kitchen sink drain hair catcher`、`reusable food sealing clip` 等（含 Shopee MY/SG 价格过滤链接与 TikTok `#racuntiktok home` 标签链接）。
*   **宠物用品**：`reusable pet hair remover`、`collapsible silicone pet bowl with lid`、`cat grooming glove silicone`、`pet lick mat slow feeder`、`portable dog poop bag dispenser`、`cat brush self cleaning` 等（含马来语词 `kucing`）。

---

## 五、CLI 契约、每日简报与晋升机制

在 `__main__.py` 新增 7 个极简子命令，让用户和 Agent 都能一条命令跑完流程：

```powershell
# 1. 拉取美亚/日亚飙升榜（家居+宠物，自动缓存与去重）
.\sku-screener\scripts\run.ps1 discovery-fetch-amazon --category all

# 2. 对所有未筛选候选跑确定性硬排雷 + 财务倒推拿货上限
.\sku-screener\scripts\run.ps1 discovery-filter --min-profit-cny 6.00 --min-margin 0.15

# 3. 导出待 Agent 评审的候选（附带关联的 1-3 星差评与成本上限）为 JSON
.\sku-screener\scripts\run.ps1 discovery-export-pending --limit 20 --json

# 4. Agent 完成打分与微改造方案后，回写评估结果 JSON（强制校验 schema）
.\sku-screener\scripts\run.ps1 discovery-save-eval --file .\sku-screener-data\tmp\eval_batch.json

# 5. 生成每日《Top 5 候选机会简报》Markdown（按总分排序，附带一键核价/搜索链接）
.\sku-screener\scripts\run.ps1 discovery-brief --top 5 --out .\sku-screener-data\exports\discovery_brief_today.md

# 6. 人工审阅简报后，把看中的 1-2 个候选正式晋升进下游 sku-screener（状态为「待查 1688」）
.\sku-screener\scripts\run.ps1 discovery-promote <candidate_id>

# 7. 查看今日推荐浏览器捕获种子链接（用户点开后用扩展一键捕获）
.\sku-screener\scripts\run.ps1 discovery-seeds --category all
```

**每日简报（`discovery_brief_YYYY-MM-DD.md`）固定输出结构**：
1. **今日漏斗概览**：新增入池数 → 硬排雷淘汰数 → Agent 评审数 → Top Pick 数（一目了然看到信噪比）。
2. **Top 5 候选机会卡片**（每个候选一页内看完）：
   *   总分与五维得分拆解 + 来源链接 + 目标类目（家居 / 宠物）。
   *   **为什么能卖**：核心痛点（含捕获的 Shopee 差评原文摘要）+ 1 句 3 秒书桌实拍视频钩子。
   *   **怎么改才赚钱**：Agent 设计的 1–2 个微改造/轻套装方案 + 假设目标价（RM/SGD）+ `60g / 100g / 150g` 对应的 1688 总采购上限（¥）。
   *   **一键行动链接**：Shopee MY 验证链接（带 RM25–65 过滤）+ TikTok 关键词验证链接 + 1688 升级材质中文词。
   *   **晋升命令**：直接给出可复制执行的 `discovery-promote <id>`。

---

## 六、分阶段实施路线（给 Coding Agent 的执行指令）

请编码 Agent 严格按以下 4 个阶段推进，**每完成一个阶段必须跑通全部新旧测试后再进入下一阶段**：

| 阶段 | 核心交付物 | 预计工作量 | 阶段验收标准 |
| :--- | :--- | :--- | :--- |
| **Phase 1：数据底座 + 排雷倒推引擎** | `db.py`（v10→v11 迁移）、`discovery_pipeline.py`、`__main__.py` 核心子命令、`test_discovery_pipeline.py` | 约 2–3 小时 | 在隔离临时库上自动升级 v10→v11 无损；模拟导入 10 条含敏感品/低价品/高价品样本，能准确分流 `rejected` / `bundle_only` / `passed` 并输出三档克重拿货上限；`discovery-promote` 能干净写入下游且不伪造终审字段 |
| **Phase 2：浏览器扩展列表与差评捕获** | `server.py` 新增 `/api/discovery/ingest`、`browser-helper` 新增捕获按钮与提取器、`discovery_extract.test.cjs` | 约 2–3 小时 | 使用离线 Shopee 搜索页、Shopee 差评页、TikTok 搜索页 HTML 夹具跑通 Node 单元测试；实机在 Chrome 加载扩展后能将当前页列表/差评正确推入本地 SQLite 且自动去重 |
| **Phase 3：美/日亚飙升榜自动抓手** | `discovery_sources.py`、`discovery-fetch-amazon` 命令及对应离线 HTML 夹具单测 | 约 1.5 小时 | 支持 24 小时本地缓存、价格带过滤与 `--from-html` 兜底模式；网络异常或触发反爬时优雅降级且不破坏已有数据 |
| **Phase 4：Skill 文档 + 端到端试跑** | `.agents/skills/sea-product-discovery/` 全套 4 份文档、更新 `AGENTS.md`、真实跑通 1 轮家居+宠物简报 | 约 1.5 小时 | 全量运行 `.\sku-screener\scripts\run.ps1 test -v` 和 `node --test` 全部绿灯；以首批真实抓取/捕获样本成功产出一份格式完整的《Top 5 候选机会简报》 |

---

## 七、给 Coding Agent 的防跑偏红线清单

把这份规划交给编码 Agent 时，务必附带以下 5 条硬核验收提醒：

1.  **禁止修改现有 `scoring.py` 的核心扣费公式与 `sea-sku-screener` 的 6 项拿样硬条件**，上游只做只读复用，绝不放宽下游风控。
2.  **禁止引入 `requests`、`beautifulsoup4`、`playwright`、`selenium` 或任何 `npm` 运行时包**，坚持零外部依赖原则。
3.  **禁止在代码中内置任何直接调用 LLM 付费 API Key 的逻辑**：推理与打分完全交由当前运行 Skill 的外部 AI Agent 通过 `discovery-export-pending` / `discovery-save-eval` 读写 JSON 完成，真正保持 ¥0 额外 API 费用。
4.  **禁止在单测中触碰真实 `sku-screener-data/` 目录**：所有新增 Python 测试必须通过 `SKU_SCREENER_DATA_DIR` 指向临时目录，所有外部网页抓取测试必须使用本地固定 HTML 夹具，确保离线可稳定复现。
5.  **先做 CLI + Markdown 简报，首期不改 Web 工作台 UI**：等这套发现漏斗真实跑出一两周、确认确实筛出能出单的品之后，再按需决定要不要在本地 Web 工作台加第四个标签页。
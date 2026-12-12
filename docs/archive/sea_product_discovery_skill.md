---
name: sea-product-discovery
description: 东南亚跨境上游选品发现 Skill。专攻个人个体户起步、TikTok Shop 东南亚（MY/SG 优先）主卖、Shopee 参照、家居收纳清洁与宠物用品赛道，执行“矿源捕获 → 确定性排雷与财务倒推 → 60秒视觉/溢价评审 → 零开模微改造 → 每日 Top 5 简报”端到端工作流。
---

# 东南亚跨境上游选品发现 SOP（`sea-product-discovery`）

## 1. 定位与绝对红线

本 Skill 是下游核价终审 Skill（`sea-sku-screener`）的**上游发现引擎**，负责从海量商品中筛出“**3 秒书桌实拍有视觉反差 + 具备微改造高溢价空间 + 轻小普货**”的 Top 5 候选机会。执行时必须严守以下 5 条红线：

1. **假说隔离红线**：本 Skill 产生的所有目标售价、估算克重、套装成本与评分均为**选品假说（`is_hypothesis = 1`）**，只允许写入 `discovery_*` 表，**严禁**直接写入或修改下游正式库的挂牌主记录、供应商实核报价或拿样终审快照。
2. **零 Apify 消耗红线**：上游发现阶段严禁调用任何消耗 Apify 额度的采集动作，仅允许使用免费自动抓手、浏览器扩展人工触发捕获或本地导入。
3. **无付费 API 依赖**：所有语义打分、差评提炼与微改造构思均由当前执行本 Skill 的 AI Agent 直接完成，通过 CLI 读写本地 JSON 交互，不依赖外部付费 LLM API。
4. **先排雷、后评审**：必须先运行 Python 确定性硬排雷（敏感品/违禁品/低客单分流/财务倒推上限），再由 Agent 评审过筛候选，避免浪费上下文。
5. **人工拍板晋升**：Agent 仅负责生成《每日 Top 5 候选机会简报》，**未经用户明确指令，不得自动执行 `discovery-promote`** 将候选晋升至下游库。

---

## 2. 目标赛道与核心画像

- **主攻平台与站点**：TikTok Shop 东南亚（马来西亚 MY、新加坡 SG 优先），Shopee MY/SG 作为需求与价格带参照。
- **首期锁定类目**：
  - `home_cleaning`：家居收纳与物理清洁小工具（死磕“脏→净 / 乱→齐”3 秒强反差）。
  - `pet_supplies`：宠物用品（死磕“免耗材除毛 / 便携出行 / 情绪共鸣”）。
- **物理与财务安全线（发现阶段）**：
  - 普货无电、无液、无磁、无粉、非易碎、无尺码纠纷；目标含包装计费重 **≤ 150g**（极限 ≤ 300g）。
  - 目标客单价：**MY RM28–65** / **SG SGD 12–30**；单件试算安全净利 **≥ ¥6.00**、净利率 **≥ 15%**（基准通道：TikTok Shop MY，含 15% 广告/联盟预留）。

---

## 3. 端到端执行步骤（SOP）

> Windows 环境统一使用 `.\sku-screener\scripts\run.ps1 <子命令>`；macOS/Linux 使用 `PYTHONPATH=sku-screener python3 -B -X utf8 -m sku_screener <子命令>`。

### Step 1：拉取自动矿源并确认人工捕获状态
1. 运行美亚/日亚飙升榜自动抓手（内置 24 小时缓存与去重）：
   ```powershell
   .\sku-screener\scripts\run.ps1 discovery-fetch-amazon --category all
   ```
   *(若触发临时反爬验证码，提醒用户可手动另存页面后通过 `--from-html` 离线导入，不中断后续流程。)*
2. 如需补充 Shopee/TikTok 本土信号，输出今日推荐种子链接供用户在已登录浏览器中使用 `browser-helper` 扩展一键捕获列表或 1–3 星差评：
   ```powershell
   .\sku-screener\scripts\run.ps1 discovery-seeds --category all
   ```

### Step 2：运行确定性硬排雷与财务倒推上限
对所有 `status = new` 的候选执行敏感品拦截、客单价分流（`passed` / `bundle_only` / `rejected`）以及 60g / 100g / 150g 三档 1688 拿货成本上限倒推：
```powershell
.\sku-screener\scripts\run.ps1 discovery-filter --min-profit-cny 6.00 --min-margin 0.15
```

### Step 3：导出待评审候选池
导出通过硬排雷（含 `passed` 与 `bundle_only`）且尚未评审的候选，附带关联的 Shopee 1–3 星差评语料与三档拿货上限：
```powershell
.\sku-screener\scripts\run.ps1 discovery-export-pending --limit 20 --json
```

### Step 4：Agent 逐条执行 100 分评审与微改造构思
严格参照 `references/scoring-rubric.md` 与 `references/micro-innovation-playbook.md` 对导出的每条候选进行结构化评审：

1. **五维打分（总分 100 分）**：
   - `visual_contrast`（0–25 分）：静音 3 秒内能否一眼看懂“脏→净 / 乱→齐 / 烦→爽”？**< 10 分直接否决**。
   - `desk_shootability`（0–20 分）：一张书桌 + 手机单手能否拍出完整演示？**强依赖室外大场景或真宠高难度配合直接否决**。
   - `perceived_value`（0–25 分）：材质质感或微套装形态能否支撑 3.5 倍以上倍率？**无法摆脱 RM15 以下通货价格战直接否决**。
   - `info_gap`（0–15 分）：是否存在欧美/日亚时间差，或 Shopee 主图粗糙/无视频的供给缝隙？**马来西亚 Local 本土店已 RM9.90 泛滥直接扣至 0 分**。
   - `fulfillment_fit`（0–15 分）：预计 ≤150g、耐摔、无尺码色差纠纷？**明显易碎或超 300g 直接否决**。
2. **裁决标准**：
   - `top_pick`：总分 **≥ 75** 且未触发任何一票否决红线。
   - `watch`：总分 **60–74** 且未触发红线。
   - `reject`：总分 **< 60** 或触发任一红线。
3. **强制微改造（针对 `top_pick` 与 `watch`）**：
   - **禁止**只建议“去 1688 找完全同款”。必须结合差评（如有）或品类通病，输出 **1–2 套零开模改良方案**（换液态硅胶/磨砂材质、砍冗余彩盒减重、或 ≤150g 轻量场景微套装）。
   - 对于 `hard_filter_status = bundle_only` 的低价品，**必须**给出能把客单价拉升至 RM28+ 且总重 ≤150g 的套装方案，否则一律判 `reject`。
   - 为每条过审候选生成 **2–3 个带材质/工艺限定词的 1688 中文搜索词**，以及 **1 句 3 秒书桌实拍视频钩子**。

### Step 5：回写结构化评审结果
将评审结果保存为本地临时 JSON 文件（如 `sku-screener-data/tmp/eval_batch.json`），严格遵循下方 Schema，并调用 CLI 回写数据库：
```powershell
.\sku-screener\scripts\run.ps1 discovery-save-eval --file .\sku-screener-data\tmp\eval_batch.json
```

**回写 JSON Schema 规范**：
```json
[
  {
    "candidate_id": 101,
    "is_hypothesis": 1,
    "rubric_scores": {
      "visual_contrast": 22,
      "desk_shootability": 18,
      "perceived_value": 21,
      "info_gap": 12,
      "fulfillment_fit": 14
    },
    "total_score": 87,
    "verdict": "top_pick",
    "pain_points": [
      "竞品差评反馈普通硬塑料卡槽容易刮伤数据线",
      "背胶粘性差，两天就从桌边脱落"
    ],
    "upgrade_proposals": [
      {
        "mode": "material_upgrade_and_bundle",
        "title": "液态硅胶5孔底座 + 6条按扣理线带桌面套装",
        "target_price_myr": 32.9,
        "assumed_weight_g": 85,
        "max_bundle_cost_cny": 10.2,
        "rationale": "换亲肤液态硅胶与可水洗纳米背胶，加按扣绑带脱离单件RM10价格战"
      }
    ],
    "sourcing_1688_queries": [
      "液态硅胶 桌面理线器 无痕水洗背胶 跨境",
      "按扣式硅胶理线带 莫兰迪色 套装"
    ],
    "tiktok_hook_idea": "前2秒拍桌边一团缠死掉落的充电线，第3秒一刀剪断旧扎带，清脆卡入硅胶槽并演示拔插不滑落"
  }
]
```

### Step 6：生成每日《Top 5 候选机会简报》并汇报
1. 运行简报生成命令：
   ```powershell
   .\sku-screener\scripts\run.ps1 discovery-brief --top 5 --out .\sku-screener-data\exports\discovery_brief_today.md
   ```
2. 向用户简明汇报：
   - 本轮漏斗数据（新增入池 → 硬排雷淘汰 → Agent 评审 → Top Pick 数量）。
   - 展示 Top 3–5 候选的核心卖点、微改造方案、拿货成本上限与一键验证链接。
   - 询问用户是否对其中某款执行晋升：
     ```powershell
     .\sku-screener\scripts\run.ps1 discovery-promote <candidate_id>
     ```
   - 晋升成功后，转交下游 `sea-sku-screener` Skill 执行 1688 以图搜款、浏览器独立变体核价与 6 项拿样硬条件终审。
# 实战排坑记录与工程审计避坑速查

本文件吸收并提炼了历史 `实战排坑与问题修复记录.md` 的全部核心教训与 2026-12 审计规范，供所有 AI Agent 在采集、核算与写脚本前速查。

---

## 1. 核心业务与数据排坑（已修复的真实事故）

| 编号 | 事故案例 | 必守防坑规范 |
|---|---|---|
| **P0-1 材质冲突** | `#96` 全铜弹跳地漏芯被自动匹配 7 条橡胶/硅胶报价（¥1–¥3），算出虚假 90 分高利润 | 寻源前先填 `spec_material`/`spec_structure`；冲突报价自动标红拦截且 `side_hustle_pass = 0` |
| **P0-2 僵尸链接** | 0 销量/低销量虚高标价链接霸榜 shortlist | 优先校验真实月销（`30–1,500`）；**仅当 `monthly_sales` 为空时**，才用 `sales_raw ≥ 300` 兜底初筛，无销量或 `< 300` 直接判 `low_demand_reject` |
| **P1-3 进程缓存** | 升级代码或 SQLite Schema 后旧 `8765` 进程拒开库 | 每次改后端代码后必须重启 `workbench --port 8765` 进程并强制刷新浏览器 |
| **P1-5 键名与组合装** | 脚本误读不存在的 `net_profit_cny` 归零；多件装未传 `pieces_per_selling_unit` | 组合装须显式传单件 `weight_g` + `pieces_per_selling_unit`；采购件数按 `max(batch_sets * pieces_per_selling_unit, moq_pieces)` 计算 |
| **P1-6 爱采购误配** | `#215/#214` 消费级耳塞被百度爱采购配成工业劳保耳塞，假设 ¥5 成本造出 5/5 假达标 | 拿样前必须走 1688 以图搜款实核同款，清理误配报价，严禁假设成本充当实利 |

---

## 2. 2026-12 利润审计 5 项硬规范

1. **6 项拿样硬条件（缺一不可）**：
   - 同一份快照通过利润初筛，且 SKU 未淘汰。
   - 当前挂牌具备有效商品链接和已核实的具体变体价，价格观测时效默认 30 天。
   - 当前采购报价已绑定含包装实重和长、宽、高，测量确认仍有效，整单计费重在 30–300g。
   - 近期真实月销达标，统计截止日或观测日的时效默认 30 天。累计销量和评价数量只作参考。
   - 当前挂牌与采购报价已经人工核为同规格，并且读取时核对的指纹与原确认一致。
   - 起订量在试水批量内，当前快照实际采用了绑定采购件数和中转仓的已确认国内运费。
   - 利润过线但缺上述任一项，一律标为 **「利润初筛通过（待补终审证据）」** 并列出缺失项。
2. **独立核价防覆盖**：`apify_ingest_listings` 与 `upsert_market_listing` 禁止将已有 `verified_variant` 记录降级覆盖；手工/浏览器核价必须写独立 `external_key`。
3. **运费与单价上限同源**：有报价快照时，列表与报告直接复用同一份快照的 `max_piece_price_cny`、净利与运费口径；须注明报价运费是「页面起价」「模型估算」还是「工厂已确认实付」。无报价估算上限实际已扣默认国内运费估算，勿写成「不含国内运费」。
4. **组合装必须并列计费重与门禁结论**：例如 `#259`（TH 120g/件）3 件装在 `THB 365` 时净利达标，但计费重 `360g > 300g`，综合筛选**仍不通过**。
5. **套装口径显式披露**：初筛池与报价单凡涉及多件装/套装（如 2 件换洗装、6 件套），必须标明采购价、克重与 `MOQ` 按**单件**还是**整套（N件）**填写。

---

## 3. 工程与脚本调用避坑速查

- **Windows PowerShell 5.1**：
  - 禁止裸 `python`、`&&`、`||`；CLI 一律用 `.\sku-screener\scripts\run.ps1 <subcommand>`；
  - 跑内联 Python 脚本禁止 `& $py -c @'...'@`（PS 5.1 会吞引号），一律通过 stdin 管道：`@'...'@ | & $py -B -X utf8 -`。
- **`rates.evaluate_cross_border_case()` 精确签名**：
  - `platform` 只能是 `"tiktok"` 或 `"shopee"`（**不是** `"tiktok_shop"`）；
  - 售价参数是 `retail_price_local`（**不是** `selling_price_local`），汇率覆盖是 `fx_per_cny_override`；
  - 仅测拿货上限时不可传 `supplier_piece_price_cny=Decimal('0')`，传 `Decimal('1.00')` 读取 `res['limits']['max_supplier_piece_price_cny']`；
  - 返回值核心键：`steady_state['profit_cny']`、`steady_state['net_margin_pct']`、`limits['max_supplier_piece_price_cny']`、`batch['trial_inventory_cash_cny']`、`batch['batch_domestic_freight_cny']`、`parcel['chargeable_weight_g']`。
- **SQLite 真实列名与汇率获取**：
  - `supplier_quotes` 单价列是 `piece_price_cny`（非 `unit_price_cny`）；
  - `profit_snapshots` 单价上限列是 `max_piece_price_cny`；
  - 库内无 `fx_rates` 表，实时汇率通过 `fx.load_live_fx_map()` 读取；
  - 合法 `price_confidence` 枚举仅有 4 个：`verified_variant`、`unverified_listing`、`unverified_range`、`simulated_target`（不存在 `manual_verified` / `browser_verified`）。
- **Apify 采集策略提醒**：TikTok Actor 默认按 `relevance` 排序易抓回低销量僵尸链；采集 TH/VN 须用泰语/越南语本地词；单月免费软上限 \$4.50（含成功与失败计费，排除取消）。

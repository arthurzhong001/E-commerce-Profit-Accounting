# 从核价到试卖

在成本文件的同一个 case 下填写 `scenarios`。下面是一条已有基准价格和成本的写法，示意金额及来源需替换为该 SKU 的实际记录。

```json
{
  "fulfillment_route": "domestic_warehouse",
  "route_evidence_ref": "evidence/该规格包重及交仓价卡.pdf",
  "scenarios": {
    "conservative": {
      "basis": "同平台同规格有货卖家的低档常态价",
      "retail_price": {"value":"90","status":"verified","evidence_ref":"evidence/低档成交记录.csv"}
    },
    "base": {"basis": "沿用该核价条目记录的常态售价和费用"},
    "optimistic": {
      "basis": "同规格有成交依据的较高售价",
      "retail_price": {"value":"110","status":"verified","evidence_ref":"evidence/高档成交记录.csv"}
    }
  }
}
```

三档共享货源、SKU、采购量、每套件数和履约路线。每档可覆盖 `retail_price`、`fx_market_per_cny` 和 `costs` 中的每销售套费用；覆盖时给完整金额记录或费率公式。按比例计收的税费随售价重算。改变货源、套装或路线请另建一条核价记录。广告和售后允许使用有 `basis`、`evidence_ref` 的 `estimate` 预算，其他试卖成本需要经过核验。候选的同市场需求记录用 `platform` 标出 `tiktok` 或 `shopee`，也可沿用平台渠道名 `tiktok_shop` 或 `shopee`。

| 行动 | 判断和读法 |
|---|---|
| 淘汰 | 采用有来源的有利售价和费用，已核货款加已核整批运费仍超过达标上限。参考仓费不会抬高判定用的采购下限。降价、可实现售价或履约条件变化后可重算。已结清批次贡献为零或负数也会提示暂停。 |
| 优先补证 | 有达标空间且只剩一两项待核，或完整情景在保守与乐观条件下跨越达标线。看行动列的核实事项及临界值。 |
| 可小批试卖 | 同市场同平台需求、两端 SKU 匹配、可实现售价、按量报价、履约路线和各项成本都有依据，保守贡献同时达到金额和比例门槛。 |
| 实单验证盈利 | 自己的已结清订单逐笔对账后，整批贡献为正。实际贡献率低于目标时，行动列仍提示暂停扩大投放。 |

资料缺口较多、缺少三档或没有足够证据下判断时，保留为「资料不足，待分级」。金额均按贡献口径，固定经营费用另计。每套获准的售后损失与每单获客上限分别在保持其他录入金额的前提下反推，两项共同消耗同一笔余额。未定费用及上限口径可在 `results.json` 对应情景的 `economics.inquiry` 中核对。

试卖行的首批采购支出为货款加国内运费，单位为人民币。首批售完预计变动支出按当地币列示，包含获客和售后预算。实际峰值资金占用还取决于备货、回款和退款时间。

## 已结清订单

在 case 的 `actual_orders_file` 填入相对成本文件的 JSON 路径。一个文件对应同市场、同货源、同规格和同履约路线的一批完整订单。选择退货期已结束、退款和投放费用已归集的批次。负贡献及全额退款订单都纳入。

```json
{
  "schema_version":"closed-order-cohort-v1", "closed":true,
  "market":"TH", "currency":"THB", "retail_platform":"tiktok", "retail_sku_id":"零售SKU",
  "supplier_platform":"1688", "supplier_offer_id":"货号", "supplier_sku_id":"供货SKU",
  "pieces_per_selling_unit":2, "fulfillment_route":"domestic_warehouse",
  "evidence":{
    "settlement":"settlement.csv", "acquisition":"ads.csv",
    "returns":"returns.csv", "goods_and_fulfillment":"costs.csv"
  }
}
```

四份 UTF-8 CSV 相对该 JSON 解析。每表每个订单一行，均包含 `order_id,retail_sku_id,currency`。可将原单多条流水按订单汇总，保留原账单供复查。每张表的订单集合须相同，无额外支出的订单明确填 0。

| 表 | 其余列与金额口径 |
|---|---|
| 结算 | `sales,selling_units,settlement` 分别为商品销售额、售出套数及平台实际净结算。全退订单保留原售出套数，销售额统一用卖家优惠后、退款前商品金额作为贡献率分母，净结算允许负数。 |
| 获客 | `acquisition` 填该订单分摊的额外广告及达人支出。 |
| 售后 | `returns` 填未体现在净结算的额外售后损失。 |
| 采购履约 | `goods_and_fulfillment` 填该单货品、仓配、物流及其他未从净结算扣除的变动支出，按实付汇率统一为当地币。 |

实单贡献等于净结算减后三项。已在结算中扣除的费用只记一次。系统核对订单号、币种、零售 SKU 和记录完整性，保存逐单及批次贡献。订单归因、套装归属和费用分摊依据由整理账单的人核实。

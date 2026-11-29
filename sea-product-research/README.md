# 东南亚选品研究

项目脚本、扩展和模板在本目录。数据目录是同级的 `sea-product-research-data`。导出原件放 `inputs/`，导入快照放 `imports/`，采集批次放 `studies/`，筛选和核价报告放 `reports/`。运行命令的相对输出路径都从数据目录解析。

## 从卖家数据发现候选规格

在本项目目录运行。下面的命令可直接重放两家泰国 TikTok 封箱器店铺的留存样本。

```powershell
$samples = '..\sea-product-research-data\studies\packing-tools-th'
.\scripts\research.ps1 discover-skus --market TH --platform tiktok --as-of 2026-11-28 --input "$samples\20261121T130529Z-280c36c1\state.json" "$samples\20261123T122108Z-e031acad\state.json" --out reports/seller-discovery-th-tape-2026-11-28
```

研究新类目时，将参数 `--input` 换为一个或多个 CSV、TSV、商品导出快照或采集批次 state.json。可复制[卖家观察表头](examples/seller-observations.csv)。一行对应一个观察日的一条商品或变体记录，长编号按文本导入 Excel。日期填 `YYYY-MM-DD`，原表缺日期列时用 `--observed-on` 指定。省略 `--as-of` 时以样本中最后一个观察日为截止日。

- **规格**　同款各店使用同一 `spec_key`，要包含关键结构、尺寸、材料和销售套数。也可分别填写 `product_type, structure, material, dimensions, pack_quantity`，系统按五个完整字段归并。不同单位和别称需先统一。只有标题或颜色的行进入补证表。
- **销量**　`sales_scope` 填 `sku` 或 `product`，`sales_period` 填 `30d` 或 `lifetime`。销量取明确整数；1K+ 等模糊值留作原文。以距截止日不超过 7 天的最新销量观察识别动销；累计差需要近 30 天内的同口径基线，回落或冲突保留待核。JSON 含动销区间与观测来源。
- **价格**　只将同币种、有货且 `price_verified=true` 的常态可购价放入价格带。每家店取该规格各变体最新记录中最低的可购价，各店等权计算中位数和四分位数。物流字段填写发货地和预计到货时间；店铺数按平台店铺 ID 去重。
- **结果**　`candidates.csv` 按可比规格汇总。至少两家店在同一规格上各有 SKU 动销和可购价时标为 `multi_shop_activity`；至少两店有相同的已核买家问题时标为 `buyer_feedback_lead`，请将评价证据写进 `evidence_ref`。其余已归并规格标为 `needs_evidence`。上述状态均用于安排后续调研。
- **补证**　`review-queue.csv` 保留待核商品的原始标识、销量口径和证据。复制到 inputs，在原观察日补写有凭据的规格或价格条件。新观察请另起一行填写新日期。仅分析补证表时结果范围限于表中样本；完整批次请先在一份输入中合并已核行，避免同日同 SKU 的旧值与修正值冲突。完整明细与来源保存在 `discovery.json`。

## 从候选售价反推询价与获客上限

用 [询价模板](examples/sourcing-inquiry.template.json) 按市场、平台、履约方式和实际销售规格建情景。每个成本金额填 `{"value":"10","status":"estimate","evidence_ref":"证据位置","basis":"卖家承担的费用及计费口径"}`。保守售价 `retail_price` 按卖家优惠后、仍待扣本表费用的每套商品收入填写。也可以省略该字段，通过 `--discovery` 传入第一步的 discovery.json，按完全相同的 spec_key 取可购价 P25 用作估算。JSON 会记录样本店数。规格没有价格带时，补证后重算。

```powershell
.\scripts\research.ps1 inquiry --input '..\sea-product-research-data\inputs\tape-dispenser-inquiry-th-2026-11-28.json' --out reports/sourcing-inquiry-th-2026-11-28
```

- **询价前**　目标贡献按每套最低金额与售价乘目标贡献率中的较高者。售价扣除目标贡献、各项卖家变动成本和获客预算，再除以汇率（当地币/CNY），得到货款加国内采购运费的上限。未询得货价也可计算。
- **有报价后**　每套到仓价等于人民币每套货价加整批国内运费除以采购销售套数。将售价扣除目标贡献、到仓成本与获客以外的卖家变动成本，再乘每笔成交的销售套数，即每单广告与达人佣金的合计上限。采购套数和每笔消费者订单的套数分别填写。每单两套时须先按两套分摊固定费用和包裹费用。
- **费用录入**　跨境、尾程卖家净额、包材及仓内处理（含贴单和交接）、平台及支付、税费、获客预算、售后准备金均以当地币每销售套计。收款或某项成本中已抵扣的费用只列一次。税费和平台费可直接填总额，也可参照封箱器样例：`included_rates` 逐层还原含税价；每项比例费用指定 `sale`、`sale_less_tax` 或 `explicit`（另填 `base_per_unit`）基数，另支持 `cap_per_unit` 和每单固定费 `fixed_per_order`。费率的适用日期和账户条件随证据留存。
- **读表**　查看 inquiry.csv 的上限、报价及待扣项目。费用未知留空，所得数字是未计费用共同占用的余额；明确为零也要附依据。负数表示达到目标贡献还有缺口。金额上限向下取整到分；负数不能用作投放金额。inquiry.json 保存公式输入与依据。现有 evaluate 输出也会增加这两项上限。

## 把多个国内货源放到同一张核价表

在项目目录运行下面的命令，可以重算一款泰国封箱器的两条义乌购货源和一条 1688 货源。三条情景共用同一零售参照价和成本假设。

```powershell
$inputs = '..\sea-product-research-data\inputs'
.\scripts\research.ps1 evaluate --input "$inputs\tape-supplier-comparison-th-opportunity.json" --cases "$inputs\tape-supplier-comparison-th-costs.json" --out reports/supplier-comparison-th-2026-11-28
```

- **定位货源**　候选的 `supplier_targets` 放 1688 链接，`purchase_targets` 放义乌购链接。只核义乌购也可以运行 `prepare`。成本情景的 `study_dir` 指向零售批次，采购证据在另一批次时填写 `purchase_study_dir`，路径相对成本文件。每个货源单列一个情景，填写 `supplier_platform`（默认 `1688`，也支持 `yiwugo`）、`supplier_offer_id` 及实际选项。优先填真实 `supplier_sku_id`，只有选项文字时填 `supplier_option_name`。义乌购同量同款有多次预览时用 `purchase_capture_id` 选定一条。留存截图可用采购批次 evidence 目录内带图片摘要的 `manual_preview_file` 绑定，参照样例里的博诚记录。
- **件、套和单**　`purchase_quantity` 是向供应商购买的件数，库存和起订量按件核对。`pieces_per_selling_unit` 是一套含多少采购件，`order_quantity` 是整批完整可售套数，`selling_units_per_order` 是一个消费者订单买几套。后两种套数分别用于整批采购成本、逐单费用的分摊。例如购入 21 把、两把一套，得到 10 套和 1 把余件，全部货款及整批运费分到 10 套。
- **贴单和交仓**　`fulfillment_route` 可选国内仓处理 `domestic_warehouse` 或供应商逐单发货 `supplier_dispatch`。两条路线都在 `warehouse_handling` 和 `domestic_handoff` 记录处理费、交仓费。供应商报价已含某项费用时，可凭报价填该项额外支出为零。按消费者订单收费的项目放 `parcel_costs`，以当地币录入，按销售套收费的放 `costs`。分列处理费时，包材项仅填材料成本。批量送仓和逐单交仓应各取对应报价。供应商逐单发货还需留存逐单贴单能力的依据。
- **供货条件**　`supplier_facts` 可录 `supplier_name`、`role`、`moq_pieces`、`dispatch_days`、`can_label_orders`、`packed_weight_g`、`package_dimensions_cm`。每项写 `value`、`status`（`verified` 或 `estimate`）和 `evidence_ref`。包重和三边对应实际消费者包裹。工厂或贸易商身份按来源填写，待查字段留空。
- **读表**　先看 `supplier-quotes.csv` 的规格核对、运费口径、目的地区和每套到仓价。参考仓报价供询价时比较，运费待议时到仓价留空。再看 `cost-cases.csv` 的贡献、达标上限及缺项，具体依据在 `results.json`。通过的规格进入 `shortlist.csv`。

## 用行动清单决定要不要试卖

运行上面的 `evaluate` 命令后打开 `decisions.csv`，每条货源都有下一步动作和目标价格。封箱器成本样例含保守、基准、乐观三档，分别重算平台费、税费和贡献。同一个国内报价随三档保留，保守情景决定试卖资格。`shortlist.csv` 使用通过资格核验的保守数字；单独一条历史试算可继续查看上限和证据缺项。

有利情景仍超预算时淘汰当前报价，差一两项可改变结论的凭据时优先补证。可试卖条目列首批采购支出、获客上限和停止条件。试卖后可按订单对上自己的结算、获客、售后和采购履约支出，再判断是否盈利及达标。[情景、行动分级和实单对账格式](references/action-decisions.md)

## 1. 导入市场证据

在项目目录用 PowerShell 运行。需要 Python 3.10 或更新版本。可直接使用本机 Python，也可以用 `.\scripts\research.ps1 setup` 在数据目录建立独立环境。

```powershell
$researchData = '..\sea-product-research-data'
.\scripts\research.ps1 import --source shopdora --market TH --observed-on 2026-11-21 --period '截至导出日近30天' --input "$researchData\inputs\shopdora.csv" --out imports/shopdora-th.json
.\scripts\research.ps1 attach --input "$researchData\inputs\opportunities-th.json" --snapshot imports/shopdora-th.json --id thick-shelf-clip-basket --rows 1 3 --relevance '同用途的泰国销售样本，夹口尺寸待核' --out inputs/opportunities-th-reviewed.json
.\scripts\research.ps1 screen --input "$researchData\inputs\opportunities-th-reviewed.json" --out reports/rental-th/screen
```

`--source` 支持 `shopdora`、`tiktok-keywords`、`tiktok-products`。把表格导出为 UTF-8 CSV 或 TSV，SKU 和商品编号用文本保留。拿到 XLSX 时先另存为 CSV。不同版本的表头可复制 [列映射模板](examples/discovery-column-mapping.json) 到数据目录调整，用 `--mapping` 指向副本。`--period` 填导出文件实际口径。缺统计窗口的记录只作为待核线索。快照中的 `row_number` 是数据记录编号，从 1 起，不含表头。`attach` 只使用显式选择的行，把市场证据和能核对的商品链接挂到候选上。

## 2. 补采指定页面

```powershell
.\scripts\research.ps1 prepare --input "$researchData\inputs\opportunities-th-reviewed.json" --id thick-shelf-clip-basket --base-config examples/rack-th-top10.json --out inputs/rental-th-target.json
.\scripts\research.ps1 study --config "$researchData\inputs\rental-th-target.json" --serve
```

扩展通过脚本生成的 `浏览器连接文件.json` 连接本机批次。参考 [补采操作](browser-helper/README.md)。自己打开已列入任务的页面，再点扩展的采集按钮。打开一个标签页或读入连接文件只准备当前任务。遇平台访问门槛，保留脱敏状态供后续批次使用。平时通过 `state.json`、`acceptance.json` 和 `report.html` 查看结果。

已经有 1688 原商品链接时，可以在候选里通过 `supplier_targets` 直接排详情补采。没有可用的 Shopee／TikTok 链接时，也可以单独建 1688 批次；零售侧证据和报价验收仍可后续补入。

1688 可配置 1–3 个 `supplier_keywords`。从报告打开并补采该商品的各个搜索页后，脚本按货号去重，再根据推广标识、标题相关度、跨搜索词出现次数及页面位置挑选候选。报告列出入选原因。可以用 `supplier_include_title_pattern` 和 `supplier_exclude_title_pattern` 过滤不合用的品型，用 `supplier_priority_title_pattern` 优先核查某个结构或规格。搜索卡片价只留作线索。

进入入选的 1688 详情页，等规格区加载后，点击补采。脚本按同一货号下的真实 SKU 编号合并页面规格数据和可见 SKU 行，保留明确对应的规格、挂牌价、库存和起订量。单项证据缺失或冲突时显示待核。

```powershell
.\scripts\research.ps1 access list --market TH
# 已手工确认相应入口正常后，才清除持久暂停
.\scripts\research.ps1 access confirm-recovered --platform shopee --market TH
# 按批次自带的配置接续，扩展选择本次生成的新连接文件
.\scripts\research.ps1 study --resume 'studies/替换为批次目录' --serve
```

## 3. 保留 SKU 与报价的证据口径

导出展示价、SKU 可见价、同规格核验、按数量和地区绑定的采购报价各有独立口径。前两项用于筛查。核价时用实际采购量的货价和国内段运费，以及仓库、跨境和尾程报价，按账号费率和实际可实现售价填写 [成本模板](examples/opportunity-costs-th.template.json)。`study_dir`、`study_config` 和可选的 `quote_batch` 相对成本文件解析。

在 1688 商品详情选定一个规格、数量和收货地址，待订购汇总显示金额后，用扩展的「采集订单运费」保存页面证据。可在批次报告核对运费和待核项，证据齐备的常规报价可导出到 `reviewed-quotes.json`。 [扩展操作](browser-helper/README.md#采集-1688-订单运费)

拿到有效的供应商书面报价或订单预览时，在核价条目填 `reviewed_quote_file`，按 [报价录入说明](examples/reviewed-quote.md) 绑定货号、SKU、数量和地区。只有核实的分配仓可以用于正式国内运费核价。

缺成本时，`evaluate` 可显示已录成本扣除后、达到目标利润还可用于其余成本的单件预算。`reference_supplier_unit_price_cny` 可录公开同类采购价格作试算，填写 `value`、`evidence_ref` 和 `basis`。该值仅用于初筛。核价结果仍会标注缺项。

```powershell
.\scripts\research.ps1 evaluate --input "$researchData\inputs\opportunities-th-reviewed.json" --cases "$researchData\inputs\opportunity-costs-th.json" --out reports/rental-th/final
```

原 `thai-storage-rack-study` 保留历史采集和报告。日常使用新版入口从本目录开始。

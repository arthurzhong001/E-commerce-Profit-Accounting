# 采购报价记录

在同级 `sea-product-research-data` 保留供应商书面报价或授权订单预览的原件。复制 [报价模板](reviewed-quote.template.json) 到数据目录。每条记录只对应一个 1688 商品、一个 SKU、一个采购数量和一个收货地区。表格里填写对应的商品编号、SKU 编号、采购件数和人民币货品总金额。

- `source_type` 按原件填写 `supplier_written_quote` 或 `authorized_order_preview`。`source` 填原件里的供应商、报价单号或订单预览来源。
- `destination` 依次填写报价确认的省、市和区。只有与已核实的本店分配仓地区一致时，国内运费才进入正式成本。其他地区的费用仅供参考。
- `shipping_fee_cny` 是整批人民币运费。只有原件明确该数量到该目的地免运费时才填 `0`。运费或库存未知时保留 `null`。
- `evidence_path` 可用相对于报价文件的路径，指向同级数据目录或本次研究目录内的原件。可用 PowerShell 的 `Get-FileHash -Algorithm SHA256` 计算 `evidence_sha256`。
- `captured_at` 必须包含时区。日期示例为 `2026-11-21T20:00:00+08:00`。有有效期限时填 `expires_on`，按中国时间的自然日计算。

在核价文件的相关条目加入 `reviewed_quote_file`，路径相对于核价文件。此条目使用明确指定的书面报价文件，同款核验、零售 SKU、1688 SKU 详情和其余成本仍由各自的证据提供。

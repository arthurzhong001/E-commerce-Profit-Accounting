# 浏览器手动补采扩展（可选辅助）

默认情况下，本地 AI Agent 可直接通过命令行 `search-yiwugo`、`browser-open` + `browser-capture` 或导入选品表完成自动化调研。若你希望在自己日常浏览商品详情页或下单确认页时手动点选补采证据，可加载本 Chrome / Edge 扩展（版本 `0.4.0`）。

## 1. 加载与连接

1. 打开 Chrome 或 Edge 扩展管理页（`chrome://extensions` 或 `edge://extensions`），开启「开发者模式」，点击「加载已解压的扩展程序」并选择本 `browser-helper` 目录。
2. 在 `sea-product-research` 目录启动本机接力：
   ```powershell
   .\scripts\research.ps1 study --config <研究配置.json> --serve
   ```
3. 点击浏览器扩展图标，选择命令行提示生成的 `浏览器连接文件.json`。

## 2. 支持站点与集运仓范围

- **海外零售端**：Shopee 与 TikTok Shop 东南亚站点（`TH`、`MY`、`VN`、`PH`、`SG`、`ID`）搜索页与商品详情页。
- **国内货源端**：
  - **1688**：搜索结果页、商品详情规格区及底部订购汇总运费预览（参考 [报价录入说明](../examples/reviewed-quote.md)）。
  - **义乌购**：商品详情页规格计算器及提交前的确认订单页（`immediateOrderConfirm.html`），支持 **义乌仓（浙江省金华市义乌市）**、**东莞/深圳仓（广东省东莞市/深圳市）**、泉州仓、上海仓等任意国内集运收货地址自动识别，且自动剔除收件人姓名与手机号等隐私信息。

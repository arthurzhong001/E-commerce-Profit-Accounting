# 运行环境、分国节点顺序采集与 CLI 命令速查手册

## 1. 目录与环境约定

- 代码目录：`sea-product-research/`（纯 Python 3.10+ 标准库实现，**零 `pip` 第三方依赖**，Windows / macOS / Linux 开箱即跑）。
- 默认数据与日志目录：同级 `sea-product-research-data/`（自动创建；运行诊断日志自动写入 `sea-product-research-data/logs/agent-runs.jsonl`，并在每次跑 `quick-screen` / `search-suppliers` 时自动导出 `diagnostics.md` 与 `diagnostics.json`）。
- 国内直连防 `403`：百度爱采购与义乌购采集器已内置 `ProxyHandler({})` 绕过系统代理 + 9222 浏览器兜底，即使 Windows 开着海外代理也不会触发百度 `403`。

---

## 2. 标准推荐执行命令流（以 Windows PowerShell 为例）

### 阶段 A：启动持久化浏览器 + 国内全网源头厂比价（无需切海外节点）

```powershell
# 1) 启动本机持久化研究浏览器（首次扫码登录一次 1688，后续持久复用）
.\sea-product-research\scripts\research.ps1 browser-open --port 9222

# 2) 国内三大货源池（1688 + 百度爱采购[搜好货/慧聪/工厂直供] + 义乌购）同步比价，自动剔除少件套与单件配件
.\sea-product-research\scripts\research.ps1 search-suppliers `
  --keyword "桌夹式铝合金耳机挂架" "桌面金属耳机架" `
  --out sourcing/clamp-hanger

# 3) 一次性批量提取所有入选 1688 详情页（读取单规格阶梯价、真实起订量、代发标识、单件包重与三边尺寸）
.\sea-product-research\scripts\research.ps1 browser-capture-batch `
  --market CN `
  --urls "https://detail.1688.com/offer/828474800640.html" "https://detail.1688.com/offer/736582088953.html" `
  --out captures/cn-1688
```

### 阶段 B：海外按国家顺序「逐站提醒切节点 → 单国一次抓完 → 失败自动熔断进下一国」

切忌多国链接混刷！按 **泰国 `TH` → 马来西亚 `MY` → 菲律宾 `PH` → 新加坡 `SG`** 顺序，一国一条批量命令跑完：

```powershell
# 单独检测或等待人工切换节点（可选，browser-capture-batch 已自动内置该步骤）
.\sea-product-research\scripts\research.ps1 check-node --market TH --wait-seconds 120

# 第 1 站：集中抓泰国 TH（若当前非泰国 IP 会自动提醒人工切泰国节点，就绪后按 ~5.5s 拟人间隔慢速抓完；若连续 2 次流控则自动熔断跳过）
.\sea-product-research\scripts\research.ps1 browser-capture-batch `
  --market TH `
  --tiktok-keywords "headphone desk clamp hanger" "bias tape maker 4pcs" `
  --shopee-keywords "headphone desk clamp hanger" "bias tape maker 4pcs" `
  --urls "https://shopee.co.th/product/474645430/13196567493" `
  --wait-for-node 120 --delay-seconds 5.5 --circuit-breaker 2 `
  --out captures/TH

# 第 2 站：集中抓马来西亚 MY（提醒切马来节点 -> 一次抓完马来全部任务）
.\sea-product-research\scripts\research.ps1 browser-capture-batch `
  --market MY `
  --tiktok-keywords "headphone desk clamp hanger" "bias tape maker 4pcs" `
  --urls "https://shopee.com.my/product/230109821/10109432520" `
  --wait-for-node 120 --delay-seconds 5.5 --circuit-breaker 2 `
  --out captures/MY

# 第 3 站：菲律宾 PH -> 第 4 站：新加坡 SG（以此类推）
```

> **中途节点不稳/报错时的兜底机制**：
> - 若某国节点连不上，等待超时或连续 2 次触发流控后，命令会自动写入 `batch-summary.md` 并正常退出（不会卡死）。
> - 对熔断未取到变体的渠道，既可用公开标价填入 `quick-screen`（设 `"price_confidence": "unverified_listing"`），也可导入 Shopdora / Kalodata CSV（`import --source shopdora|kalodata ...`），随后继续下一个国家。

### 阶段 C：全链路核利、逐项公式拆解与诊断自动导出

```powershell
.\sea-product-research\scripts\research.ps1 quick-screen `
  --input my-candidates.json --live-fx --simulate-missing --out reports/round-03
```
输出目录内一次性生成 5 个文件：
- `quick-screen.md`（平台覆盖清单 + 排名总表 + 逐款三步计算公式 + 亏损/暂缓原因归因）
- `quick-screen.csv`（Excel 可直接打开的全字段明细表）
- `quick-screen.json`（完整结构化数据）
- `diagnostics.md` & `diagnostics.json`（自动导出的正式平台运行诊断清单，无需再单独跑 `diagnostics` 命令）

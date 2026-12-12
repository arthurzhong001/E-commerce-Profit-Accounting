# 东南亚跨境副业 SKU 长期利润筛选系统

一套面向个人小资金副业、**¥0 固定月费起步、零第三方依赖（纯 Python 3.10+ 标准库 + SQLite + 原生前端）** 的本地 SKU 利润筛选与核源工作台。覆盖东南亚 5 国（`SG / MY / PH / TH / VN`，不含 `ID`）× 双平台（`Shopee` + `TikTok Shop`），优先聚焦 `MY + SG`。

## 核心文档导航（极简 3 份）

- **业务需求与门槛**：[docs/需求说明书.md](docs/需求说明书.md)（v2.0：当前默认 `¥3.00 / 10% / ¥5,000 弱约束`、`30–300g`、6 项拿样硬条件与诚实红线）
- **架构与使用指南**：[docs/架构与使用指南.md](docs/架构与使用指南.md)（项目作用、三分离目录、模块架构、Web/CLI/扩展/Agent 四种用法与测试命令）
- **当前选品结论**：[docs/选品结果报告.md](docs/选品结果报告.md)（人工核对正式库及重算快照后整理，含 `#187`、`#215` 的双链接、利润指标与待补项）
- *历史过程稿、早期报告与 51 品初筛全池已统一归档至 `docs/archive/`。*

## 目录结构（文档 / 代码 / 数据三分离）

```text
marketResearch/
├── AGENTS.md                        # 跨 AI Agent 通用入口与红线
├── .agents/skills/sea-product-discovery/ # 上游免费机会发现 Skill（SKILL.md + 3 份 references/）
├── .agents/skills/sea-sku-screener/      # 下游核价拿样 SOP Skill（SKILL.md + 3 份 references/）
├── docs/                            # 仅留 3 份核心活文档（历史稿在 docs/archive/）
│   ├── 需求说明书.md
│   ├── 架构与使用指南.md
│   └── 选品结果报告.md
├── sku-screener/                    # 纯代码目录（零 pip/npm 依赖）
│   ├── configs/                     # 五国×双平台 2026 费率卡、Apify Actor 预设
│   ├── scripts/run.ps1              # Windows 一键启动脚本
│   ├── sku_screener/                # 费率/汇率/计分/寻源/发现管线/SQLite v11/本地工作台
│   ├── browser-helper/              # 浏览器扩展，独立变体核价回传工作台
│   └── tests/                       # 自动化单元测试
└── sku-screener-data/               # 纯运行数据目录（.gitignore 忽略，不入 Git）
```

## 快速开始

### 1. 启动本地 Web 工作台（仅监听 `127.0.0.1:8765`）
```powershell
.\sku-screener\scripts\run.ps1 workbench --port 8765
```
访问 `http://127.0.0.1:8765/`，默认进入结果优先的 **3 标签页**（`推荐结果` / `待查 1688` / `已淘汰`）。

### 2. 常用 CLI 命令（Windows 用 `run.ps1`，macOS/Linux 用 `PYTHONPATH=sku-screener python3 -B -X utf8 -m sku_screener`）
```powershell
# 刷新实时汇率并重算全库
.\sku-screener\scripts\run.ps1 fetch-fx

# 导入第三方 CSV/TSV/JSON 商品表
.\sku-screener\scripts\run.ps1 db-import .\sku-screener-data\imports\items.csv --market MY --platform tiktok

# 国内货源 ¥0 离线反推 10 通道最低售价
.\sku-screener\scripts\run.ps1 reverse-lookup --title "硅胶睡眠耳塞" --piece-price-cny 6.50 --weight-g 80 --moq 1

# 查看或调整筛选门槛（默认：净利 ≥ ¥3.00、净利率 ≥ 10%、首批库存资金参考线 ¥5,000 弱约束）
.\sku-screener\scripts\run.ps1 settings --show
```

### 3. 交给任意 AI Agent 自动选品
Antigravity、Codex、Claude Code、Cursor、Gemini CLI 等打开本仓库后，直接遵循以下标准入口即可端到端完成数据获取、算上限、1688 以图搜款、独立变体核价与利润终审：
- 通用入口：[AGENTS.md](AGENTS.md)
- 上游机会发现 Skill：[.agents/skills/sea-product-discovery/SKILL.md](.agents/skills/sea-product-discovery/SKILL.md)
- 下游端到端核价 Skill：[.agents/skills/sea-sku-screener/SKILL.md](.agents/skills/sea-sku-screener/SKILL.md)
- 核源核价与旺旺 SOP：[.agents/skills/sea-sku-screener/references/sourcing-and-verify-sop.md](.agents/skills/sea-sku-screener/references/sourcing-and-verify-sop.md)
- 排坑速查与 CLI/API：[.agents/skills/sea-sku-screener/references/pitfalls-and-audit.md](.agents/skills/sea-sku-screener/references/pitfalls-and-audit.md) · [.agents/skills/sea-sku-screener/references/cli-and-api.md](.agents/skills/sea-sku-screener/references/cli-and-api.md)

## 浏览器核价扩展与 Apify 预算保护

- **独立核价不覆盖**：安装 [sku-screener/browser-helper/README.md](sku-screener/browser-helper/README.md) 扩展配对后，推送海外主力变体价会保存为独立主记录，保留原采集历史且不被后续采集覆盖。
- **Apify 免费额度保护**：Free Plan 含 \$5/月额度，本地默认 7 天缓存与 \$4.50/月软上限；先走免费导入/缓存/离线反推，新耗额度前先核对本月余额。

## 运行隔离单元测试

Windows 在仓库根目录运行下列命令。Python 测试入口自动创建并清理临时数据目录，扩展的 Node 测试直接使用测试样例。macOS 和 Linux 的命令见 [架构与使用指南](docs/架构与使用指南.md#4-当前项目进度与测试验证)。

```powershell
.\sku-screener\scripts\run.ps1 test -v
node --test .\sku-screener\browser-helper\*.test.cjs .\sku-screener\browser-helper\tests\*.test.cjs
```

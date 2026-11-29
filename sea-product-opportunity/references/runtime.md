# 项目位置和运行入口

用 `SEA_OPPORTUNITY_PROJECT_ROOT` 指定项目目录，或在工作区找 `sea-product-research`。确认有 `scripts/research.ps1`。数据目录固定在同级的 `sea-product-research-data`。跨机器交接时保留这两个同级名称，接力连接文件留在文件生成的本机。

先看项目 `README.md`。Windows 在项目目录用 `scripts/research.ps1` 运行。机器已有 Python 3.10 或更新版本时可直接使用，需要独立环境时运行 `setup`。也可将 `SEA_RESEARCH_PYTHON` 指向本机 Python 的绝对路径。

- `discover-skus` 从同市场、同平台的卖家观察生成规格候选表与补证队列。可运行的泰国留存样例在项目 README 中。
- `inquiry` 读取询价情景及可选的发现报告，输出 inquiry.csv 和 inquiry.json，用于比较供应报价及每成交单获客预算。
- `import` 将市场导出归档为数据快照，`attach` 关联指定候选与指定记录，`screen` 生成初筛。
- `prepare` 生成定向采集配置。`study --serve` 提供本机连接文件和任务进度。由用户在 Chrome 扩展中触发页面补采。中断后给出同配置和 `--resume` 继续。
- `access list --market TH` 检查采集暂停状态。用户确认站点恢复后再执行 `access confirm-recovered`。
- `evaluate` 将同一候选的 1688 与义乌购证据汇总到 `supplier-quotes.csv`。先读 `decisions.csv` 确定补证、淘汰或试卖动作，再看成本明细。三档情景及实单对账格式见项目 `references/action-decisions.md`。封箱器重放命令见项目 README。

命令的相对输出路径从数据目录解释。输出报告和连线状态不放入脚本目录。`thai-storage-rack-study` 是历史工程与归档位置。

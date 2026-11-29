"""Cross-platform CLI dispatcher (`python -m commerce_research <command>`)."""

import sys
from pathlib import Path

# Ensure tools/ and package root are importable regardless of invocation directory
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ('-h', '--help'):
        print(
            'Usage: python -m commerce_research <command> [options]\n\n'
            'Core Agent Commands (Zero-Setup):\n'
            '  search-suppliers       国内全网源头厂比价（直连免代理抓百度爱采购+义乌购 + CDP 1688，找最低进货价与低起订）\n'
            '  browser-capture-batch  按国家顺序集中慢速采集（自动提醒切对应国代理节点、拟人防封停顿、连续受限自动熔断降级）\n'
            '  check-node             检测 9222 浏览器当前出口 IP 归属国，或引导人工切换到目标国节点\n'
            '  quick-screen           批量测算五国(TH/MY/VN/PH/SG)×双平台全链路利润、公式拆解与无利润归因（自动导出诊断）\n'
            '  calc-sku               命令行免建文件直接速算单品在五国双平台的建议售价、藏价运费、税费、公式与净利\n'
            '  search-baidu-b2b       免代理直连+9222兜底搜索百度爱采购全国工厂货源\n'
            '  search-yiwugo          免代理直连搜索义乌购商贸城档口货源\n'
            '  fetch-yiwugo           免浏览器读取义乌购商品详情、真实 SKU 阶梯价、起订量与库存\n'
            '  browser-open           启动或连接本机持久化 Chrome/Edge 调试浏览器（无需安装 Playwright）\n'
            '  browser-capture        通过本机 Chrome/Edge CDP 单页采集 Shopee/TikTok/1688 数据\n'
            '  diagnostics            查看近期各平台采集成功/拦截/异常排查汇总日志\n'
            '  fetch-fx               拉取人民币兑东南亚各国最新参考汇率\n\n'
            'Discovery & Strict Pre-Trial Audit Commands:\n'
            '  discover-skus    从卖家样本/导出表发现近期多店动销规格与可购价格带\n'
            '  import           导入 Kalodata / FastMoss / Shopdora / TikTok 市场导出 CSV/TSV\n'
            '  attach           关联导出行到研究候选\n'
            '  screen           初筛市场需求与供给缺口\n'
            '  inquiry          反推人民币国内到仓上限与每单获客 CPA 上限\n'
            '  prepare          生成定向补采配置\n'
            '  study            启动浏览器手动扩展补采接力或生成对照报告\n'
            '  access           查询或恢复平台访问暂停状态\n'
            '  confirm-quote    绑定用户确认的复购运费记录\n'
            '  evaluate         严苛证据核验与三档情景试卖立项表\n'
        )
        return 0

    cmd = args[0]
    rest = args[1:]
    if cmd == 'study':
        from tools import run_product_study
        sys.argv = ['run_product_study.py', *rest]
        return run_product_study.main()
    if cmd == 'access':
        from tools import study_access
        return study_access.main(rest)
    if cmd == 'confirm-quote':
        from tools import confirm_purchase_quote
        sys.argv = ['confirm_purchase_quote.py', *rest]
        return confirm_purchase_quote.main()

    from tools import opportunity_study
    return opportunity_study.main(args)


if __name__ == '__main__':
    raise SystemExit(main())

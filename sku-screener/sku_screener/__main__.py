"""CLI entry point (`python -m sku_screener <command>`)."""

from __future__ import annotations

import argparse
import json
import sys
from decimal import InvalidOperation
from typing import Any

from .collectors.apify_client import DEFAULT_LIMIT, MARKET_CURRENCIES, PLATFORMS, ApifyError, apify_search
from .db import (
    DEFAULT_SETTINGS,
    VALID_STAGES,
    clear_all_sku_data,
    get_settings,
    get_sku_detail,
    init_db,
    list_skus,
    update_settings,
)
from .importer import VALID_CSV_PRESETS, import_file
from .reverse_lookup import DEFAULT_REVERSE_LIMIT, ReverseLookupError, estimate_reverse_lookup, search_reverse_lookup
from .scoring import rescore_all
from .server import serve_workbench


def _parse_setting_value(key: str, raw: str) -> Any:
    if key not in DEFAULT_SETTINGS:
        raise ValueError(f'不支持的配置项：{key}，可选：{", ".join(DEFAULT_SETTINGS.keys())}')
    sample = DEFAULT_SETTINGS[key]
    if isinstance(sample, bool):
        low = raw.strip().lower()
        if low in ('1', 'true', 'yes', 'on'):
            return True
        if low in ('0', 'false', 'no', 'off'):
            return False
        raise ValueError(f'{key} 必须是布尔值 (true/false/1/0)，收到：{raw!r}')
    if isinstance(sample, int):
        return int(raw)
    if isinstance(sample, list):
        return [item.strip() for item in raw.split(',') if item.strip()]
    return raw.strip()


def _print_sku_table(rows: list[dict[str, Any]]) -> None:
    if not rows:
        print('（当前库中无匹配 SKU）')
        return
    print(f'{"ID":>3}  {"Slug":<18} {"阶段":<9} {"最佳通道":<10} {"常态净利":>8} {"净利率":>7} {"评分":>5} {"达标通道":>4}  名称')
    print('-' * 96)
    for r in rows:
        ch = f"{r['best_market']}/{r['best_platform']}" if r.get('best_market') else (r.get('best_verdict') or '-')
        profit = f"¥{r['best_profit_cny']:.2f}" if r.get('best_profit_cny') is not None else '-'
        margin = f"{r['best_net_margin'] * 100:.1f}%" if r.get('best_net_margin') is not None else '-'
        score = f"{r['best_score']:.1f}" if r.get('best_score') is not None else '-'
        print(
            f"{r['id']:>3}  {str(r['slug'])[:18]:<18} {str(r['stage']):<9} {ch:<10} "
            f"{profit:>8} {margin:>7} {score:>5} {int(r.get('pass_channels') or 0):>4}  {r['name_zh']}"
        )


def _print_sku_detail(detail: dict[str, Any]) -> None:
    sku = detail['sku']
    print(f"SKU #{sku['id']} [{sku['slug']}] {sku['name_zh']}")
    print(f"阶段: {sku['stage']} | 类目: {sku['category']} | 克重: {sku['weight_g']}g | 最佳: {sku['best_market']}/{sku['best_platform']} ({sku['best_verdict']}, 评分 {sku['best_score']})")
    print(f"国内报价 ({len(detail['quotes'])}):")
    for q in detail['quotes']:
        mark = '*' if q['is_selected'] else ' '
        print(f"  {mark} [{q['platform']}] ¥{q['piece_price_cny']} (MOQ {q['moq_pieces']}, {q['province'] or '未知省'}) {q['supplier_name'] or ''}")
    print(f"五国×双平台测算快照 ({len(detail['snapshots'])}):")
    for s in detail['snapshots']:
        flag = 'PASS' if s['side_hustle_pass'] else 'FAIL'
        profit = f"¥{s['steady_profit_cny']:.2f}" if s['steady_profit_cny'] is not None else '-'
        margin = f"{s['steady_net_margin'] * 100:.1f}%" if s['steady_net_margin'] is not None else '-'
        cash = f"¥{s['trial_inventory_cash_cny']:.2f}" if s['trial_inventory_cash_cny'] is not None else '-'
        reasons = '；'.join((s.get('gate_flags') or {}).get('reasons') or [])
        print(
            f"  [{flag}] {s['market']}/{s['platform']:<6} 售价={s['retail_price_local']} (达标>={s['recommended_min_price_local']}) "
            f"净利={profit} ({margin}) 首批资金={cash} 评分={s['side_hustle_score']:.1f} | {s['verdict_label']}"
        )
        batch = (s.get('result') or {}).get('batch') or {}
        if batch.get('trial_cash_reserve_cny') is not None:
            reserve_pct = float(batch['trial_cash_reserve_rate']) * 100
            print(
                f"         货款 ¥{batch['purchase_goods_cny']} + 国内运费 ¥{batch['batch_domestic_freight_cny']} "
                f"+ 包材及退货损耗缓冲 ¥{batch['trial_cash_reserve_cny']}（{reserve_pct:g}%）"
            )
        if reasons:
            print(f"         门禁说明: {reasons}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='sku-screener', description='东南亚副业 SKU 长期利润筛选工具')
    sub = parser.add_subparsers(dest='command', required=True)

    p_imp = sub.add_parser('db-import', help='导入 quick-screen JSON / 第三方 CSV/TSV 到 SQLite 并自动重算')
    p_imp.add_argument('path', help='待导入文件路径 (.json / .csv / .tsv)')
    p_imp.add_argument('--market', help='默认站点 (SG/MY/PH/TH/VN)')
    p_imp.add_argument('--platform', help='默认平台 (shopee/tiktok)')
    p_imp.add_argument('--source', help='来源标识')
    p_imp.add_argument('--preset', default='auto', choices=VALID_CSV_PRESETS, help='第三方 CSV/TSV 表头预设（默认 auto）')
    p_imp.add_argument('--no-rescore', action='store_true', help='仅导入，暂不重算')

    p_apify = sub.add_parser('apify-search', help='采集 Apify 海外商品并入库')
    p_apify.add_argument('--market', required=True, type=str.upper, choices=MARKET_CURRENCIES)
    p_apify.add_argument('--platform', required=True, type=str.lower, choices=PLATFORMS)
    p_apify.add_argument('--keyword', required=True)
    p_apify.add_argument('--limit', type=int, default=DEFAULT_LIMIT, help='单次采集条数（默认 25，上限 50）')
    p_apify.add_argument('--refresh', action='store_true', help='跳过缓存，重新发起远程采集')

    p_reverse = sub.add_parser('reverse-lookup', help='本地反推五国两平台底价，可按需选通道查询 Apify')
    p_reverse.add_argument('--title', help='国内商品名称')
    p_reverse.add_argument('--supplier-url', help='1688 或义乌购商品链接')
    p_reverse.add_argument('--piece-price-cny', required=True, help='人民币进货单价')
    p_reverse.add_argument('--weight-g', required=True, help='单件克重')
    p_reverse.add_argument('--moq', '--moq-pieces', dest='moq_pieces', required=True, type=int, help='起订件数')
    p_reverse.add_argument(
        '--search', action='append', nargs=3, metavar=('MARKET', 'PLATFORM', 'KEYWORD'),
        help='确认后查询指定站点和平台，可重复填写。省略则只离线试算',
    )
    p_reverse.add_argument('--limit', type=int, default=DEFAULT_REVERSE_LIMIT, help='反查每通道条数，默认 10')

    p_list = sub.add_parser('db-list', help='列出库中 SKU 排行与稳健副业档筛选结果')
    p_list.add_argument('--stage', choices=VALID_STAGES, help='按阶段过滤')
    p_list.add_argument('--market', help='按国家站点过滤 (SG/MY/PH/TH/VN)')
    p_list.add_argument('--pass-only', action='store_true', help='仅看通过稳健副业档的 SKU')
    p_list.add_argument('--search', help='按名称/slug/备注模糊搜索')
    p_list.add_argument('--limit', type=int, default=100, help='返回条数上限')
    p_list.add_argument('--json', action='store_true', dest='as_json', help='输出 JSON')

    p_det = sub.add_parser('db-detail', help='查看单个 SKU 的国内报价与五国×双平台明细')
    p_det.add_argument('target', help='SKU ID 或 slug')
    p_det.add_argument('--json', action='store_true', dest='as_json', help='输出 JSON')

    sub.add_parser('db-rescore', help='按当前稳健副业档参数全库重算')

    p_set = sub.add_parser('settings', help='查看或修改稳健副业档筛选参数')
    p_set.add_argument('--show', action='store_true', help='打印当前全部配置')
    p_set.add_argument('--set', dest='updates', action='append', default=[], metavar='KEY=VAL', help='更新配置项（可多次指定）')

    p_wb = sub.add_parser('workbench', help='启动本地轻量 Web 选品工作台 (仅监听 127.0.0.1)')
    p_wb.add_argument('--port', type=int, default=8765, help='监听端口（默认 8765）')
    p_wb.add_argument('--no-open', action='store_true', help='启动时不自动打开浏览器')

    p_fx = sub.add_parser('fetch-fx', help='拉取人民币兑东南亚五国最新参考汇率并缓存（默认自动重算）')
    p_fx.add_argument('--no-rescore', action='store_true', help='仅刷新汇率，不立即重算全库')

    p_clr = sub.add_parser('db-clear', help='清空所有测试 SKU 数据（保留稳健副业档配置）')
    p_clr.add_argument('--yes', action='store_true', required=True, help='确认清空')

    p_da = sub.add_parser('discovery-fetch-amazon', help='抓取美/日亚 Movers & Shakers 榜单入库（支持 --from-html 离线兜底）')
    p_da.add_argument('--category', default='all', choices=['all', 'home_cleaning', 'pet_supplies'])
    p_da.add_argument('--site', default='all', choices=['all', 'us', 'jp'])
    p_da.add_argument('--from-html', dest='from_html', default=None, help='本地保存的榜单 HTML 文件路径')
    p_da.add_argument('--refresh', '--no-cache', dest='no_cache', action='store_true', help='忽略 24 小时本地缓存')

    p_df = sub.add_parser('discovery-filter', help='对上游发现池运行确定性风控与 60g/100g/150g 成本上限反推')
    p_df.add_argument('--min-profit-cny', default='6.00', help='最低单件稳态净利（默认 6.00）')
    p_df.add_argument('--min-margin', default='0.15', help='最低稳态净利率（默认 0.15）')
    p_df.add_argument('--rescan', action='store_true', help='重新过滤所有未晋升候选')

    p_de = sub.add_parser('discovery-export-pending', help='导出通过硬过滤且未评估的候选项（含差评与成本红线）')
    p_de.add_argument('--limit', type=int, default=20)
    p_de.add_argument('--json', action='store_true', dest='as_json', help='输出 JSON')

    p_ds = sub.add_parser('discovery-save-eval', help='校验并批量落库 Agent 100 分评审与微创新方案 JSON')
    p_ds.add_argument('--file', required=True, help='评估 JSON 数组文件路径')

    p_db = sub.add_parser('discovery-brief', help='生成每日 Top N 机会发现简报 Markdown')
    p_db.add_argument('--top', type=int, default=5)
    p_db.add_argument('--out', default=None, help='输出路径（默认 sku-screener-data/exports/discovery_brief_YYYY-MM-DD.md）')

    p_dp = sub.add_parser('discovery-promote', help='将人工批准的发现候选项单向晋升至下游 skus（待查 1688）')
    p_dp.add_argument('candidate_id', type=int)
    p_dp.add_argument('--proposal-index', type=int, default=0)
    p_dp.add_argument('--name-zh', default=None)

    p_dq = sub.add_parser('discovery-seeds', help='输出 Shopee MY/SG 与 TikTok 网页搜索种子链接')
    p_dq.add_argument('--category', default='all', choices=['all', 'home_cleaning', 'pet_supplies'])
    p_dq.add_argument('--json', action='store_true', dest='as_json')

    p_di = sub.add_parser('discovery-ingest-json', help='从 JSON 文件批量入库列表/差评（供离线脚本或手动导出使用）')
    p_di.add_argument('--file', required=True, help='入库 JSON 文件路径（支持 list / reviews / batch）')

    p_dn = sub.add_parser('discovery-niche-report', help='按细分关键词输出 6 项硬指标赛道量化报告及待深挖差评头部链接')
    p_dn.add_argument('--category', default='all', choices=['all', 'home_cleaning', 'pet_supplies'])
    p_dn.add_argument('--source', default='all', help='限定来源类型（默认 all）')
    p_dn.add_argument('--min-samples', type=int, default=3, help='赛道最小样本条数（默认 3）')
    p_dn.add_argument('--json', action='store_true', dest='as_json', help='输出 JSON 格式')
    p_dn.add_argument('--out', default=None, help='可选保存 Markdown/JSON 报告路径')

    p_dap = sub.add_parser('discovery-fetch-apify', help='通过 Apify 云端零主号风险抓取 MY/SG Shopee 或 TikTok 发现列表（严格 is_hypothesis=1，共享 7 天缓存）')
    p_dap.add_argument('--market', required=True, choices=['MY', 'SG'])
    p_dap.add_argument('--platform', required=True, choices=['shopee', 'tiktok'])
    p_dap.add_argument('--keyword', required=True, help='搜索关键词')
    p_dap.add_argument('--category', required=True, choices=['home_cleaning', 'pet_supplies'])
    p_dap.add_argument('--limit', type=int, default=30, help='单次条数（默认 30，最多 50）')
    p_dap.add_argument('--refresh', action='store_true', help='忽略 7 天缓存强制刷新（会重新计费）')
    p_dap.add_argument('--dry-run', action='store_true', dest='dry_run', help='仅查本月余额、缓存状态与预估费用，不发起请求')

    p_dc = sub.add_parser('discovery-import-csv', help='导入第三方选品平台或官方后台导出的 CSV/TSV 至上游发现假设池')
    p_dc.add_argument('--file', required=True, help='CSV/TSV 文件路径')
    p_dc.add_argument('--category', required=True, choices=['home_cleaning', 'pet_supplies'])
    p_dc.add_argument('--source', required=True, help='来源类型（如 shopee_my_list / shopee_sg_list / tiktok_my_video）')
    p_dc.add_argument('--keyword', default=None, help='可选统一搜索关键词标签')
    p_dc.add_argument('--preset', default='auto', choices=VALID_CSV_PRESETS, help='第三方 CSV/TSV 表头预设（默认 auto）')

    p_dpk = sub.add_parser('discovery-purge-keyword', help='按关键词定向清理未晋升的污染/脏数据候选（自动保护已晋升记录）')
    p_dpk.add_argument('--keyword', required=True, help='待清理的 search_keyword')
    p_dpk.add_argument('--source', default=None, help='可选限定 source_type')
    p_dpk.add_argument('--yes', action='store_true', required=True, help='确认清理')
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == 'workbench':
        serve_workbench(port=args.port, open_browser=not args.no_open)
        return 0

    conn = init_db()
    try:
        if args.command == 'reverse-lookup':
            product = {
                'title': args.title, 'supplier_url': args.supplier_url,
                'piece_price_cny': args.piece_price_cny, 'weight_g': args.weight_g, 'moq_pieces': args.moq_pieces,
            }
            try:
                if args.search:
                    product['queries'] = [
                        {'market': market, 'platform': platform, 'keyword': keyword, 'limit': args.limit}
                        for market, platform, keyword in args.search
                    ]
                    res = search_reverse_lookup(conn, product)
                else:
                    res = estimate_reverse_lookup(conn, product)
            except ReverseLookupError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return int(bool(args.search and not res['summary']['completed']))

        if args.command == 'apify-search':
            try:
                res = apify_search(
                    conn, market=args.market, platform=args.platform, keyword=args.keyword,
                    limit=args.limit, refresh=args.refresh,
                )
            except ApifyError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == 'db-clear':
            removed = clear_all_sku_data(conn)
            print(json.dumps({'cleared_skus': removed}, ensure_ascii=False))
            return 0

        if args.command == 'db-import':
            res = import_file(
                conn,
                args.path,
                default_market=args.market,
                default_platform=args.platform,
                source_label=args.source,
                rescore=not args.no_rescore,
                preset=args.preset,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == 'db-list':
            from .pipeline import enrich_sku_summaries

            if args.limit < 0:
                raise ValueError('limit 须为大于等于 0 的整数')
            raw_rows = list_skus(
                conn,
                stage=args.stage,
                market=None,
                pass_only=False,
                search=args.search,
                limit=None if (args.market or args.pass_only) else args.limit,
            )
            markets_arg = [args.market.upper()] if args.market else None
            rows = enrich_sku_summaries(conn, raw_rows, get_settings(conn), markets=markets_arg)
            if args.pass_only:
                rows = [r for r in rows if int(r.get('pass_channels') or 0) > 0]
            rows = rows[:args.limit]
            if args.as_json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            else:
                _print_sku_table(rows)
            return 0

        if args.command == 'db-detail':
            detail = get_sku_detail(conn, args.target)
            if detail is None:
                print(f'未找到 SKU：{args.target}', file=sys.stderr)
                return 1
            if args.as_json:
                print(json.dumps(detail, ensure_ascii=False, indent=2))
            else:
                _print_sku_detail(detail)
            return 0

        if args.command == 'db-rescore':
            res = rescore_all(conn)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == 'fetch-fx':
            from .fx import refresh_all
            from .paths import data_path
            rec = refresh_all(data_path('fx'))
            rescore_info = rescore_all(conn) if not args.no_rescore else None
            print(json.dumps({'fx': rec, 'rescore': rescore_info}, ensure_ascii=False, indent=2))
            return 0

        if args.command == 'settings':
            if args.updates:
                patch: dict[str, Any] = {}
                for item in args.updates:
                    if '=' not in item:
                        raise ValueError(f'--set 参数格式应为 KEY=VAL，收到：{item}')
                    k, v = item.split('=', 1)
                    patch[k.strip()] = _parse_setting_value(k.strip(), v)
                updated = update_settings(conn, patch)
                rescore_info = rescore_all(conn)
                print(json.dumps({'settings': updated, 'rescore': rescore_info}, ensure_ascii=False, indent=2))
            else:
                print(json.dumps(get_settings(conn), ensure_ascii=False, indent=2))
            return 0

        if args.command == 'discovery-fetch-amazon':
            from .discovery_sources import fetch_amazon_movers

            res = fetch_amazon_movers(
                conn, category=args.category, site=args.site,
                from_html=args.from_html, use_cache=not args.no_cache,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == 'discovery-filter':
            from .discovery_pipeline import filter_pending_candidates

            res = filter_pending_candidates(
                conn, min_profit_cny=args.min_profit_cny, min_margin=args.min_margin, rescan=args.rescan,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == 'discovery-export-pending':
            from .discovery_pipeline import export_pending_candidates

            rows = export_pending_candidates(conn, limit=args.limit)
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0

        if args.command == 'discovery-save-eval':
            from pathlib import Path
            from .discovery_pipeline import save_discovery_evaluations

            raw_items = json.loads(Path(args.file).read_text(encoding='utf-8-sig'))
            res = save_discovery_evaluations(conn, raw_items)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == 'discovery-brief':
            from .discovery_pipeline import generate_discovery_brief

            out_file, _ = generate_discovery_brief(conn, top=args.top, out_path=args.out)
            print(json.dumps({'brief_path': str(out_file)}, ensure_ascii=False, indent=2))
            return 0

        if args.command == 'discovery-promote':
            from .discovery_pipeline import promote_discovery_candidate

            res = promote_discovery_candidate(
                conn, args.candidate_id, proposal_index=args.proposal_index, name_zh=args.name_zh,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == 'discovery-seeds':
            from .discovery_pipeline import build_seed_queries

            seeds = build_seed_queries(category=args.category)
            if args.as_json:
                print(json.dumps(seeds, ensure_ascii=False, indent=2))
            else:
                for s in seeds:
                    print(f"[{s['category_bucket']}][{s['source_type']}] {s['keyword']} -> {s['url']}")
            return 0

        if args.command == 'discovery-ingest-json':
            from pathlib import Path
            from .discovery_pipeline import ingest_discovery_payload

            raw_payload = json.loads(Path(args.file).read_text(encoding='utf-8-sig'))
            res = ingest_discovery_payload(conn, raw_payload)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == 'discovery-niche-report':
            from pathlib import Path
            from . import io as io_mod
            from .discovery_pipeline import compute_niche_report, format_niche_report_md

            rep = compute_niche_report(
                conn, category=args.category, source_type=args.source, min_samples=args.min_samples,
            )
            out_text = json.dumps(rep, ensure_ascii=False, indent=2) if args.as_json else format_niche_report_md(rep)
            if args.out:
                with io_mod.atomic_text(Path(args.out)) as handle:
                    handle.write(out_text)
            print(out_text)
            return 0

        if args.command == 'discovery-fetch-apify':
            from .discovery_pipeline import fetch_discovery_apify

            res = fetch_discovery_apify(
                conn, market=args.market, platform=args.platform,
                keyword=args.keyword, category_bucket=args.category,
                limit=args.limit, refresh=args.refresh, dry_run=args.dry_run,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == 'discovery-import-csv':
            from .discovery_pipeline import import_discovery_csv

            res = import_discovery_csv(
                conn, args.file, category_bucket=args.category,
                source_type=args.source, search_keyword=args.keyword,
                preset=args.preset,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == 'discovery-purge-keyword':
            from . import db as db_mod

            res = db_mod.delete_discovery_candidates_by_keyword(
                conn, args.keyword, source_type=args.source,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
    except (ValueError, KeyError, FileNotFoundError, OSError, json.JSONDecodeError, InvalidOperation, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

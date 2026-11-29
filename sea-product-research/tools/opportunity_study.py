"""Unified CLI for SEA cross-border product discovery, sourcing, quick profit screening, and strict audit."""

import argparse
import csv
import json
import os
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.request import Request, urlopen

from commerce_research.io import atomic_text, csv_escape, json_file
from commerce_research.study.data_paths import PROJECT_ROOT, data_path
from commerce_research.study.opportunity import (
    DISCOVERY_MARKETS, evaluate_cases, load_opportunities, prepare_config, read_json, screen, write_json,
)
from commerce_research.study.rules import SHOPEE_HOSTS


FASTMOSS_ENDPOINT = 'https://openapi.fastmoss.com/product/v1/rank/newListed'
ALL_MARKETS = tuple(SHOPEE_HOSTS.keys())


def collect_fastmoss(args):
    api_key = os.environ.get('FASTMOSS_API_KEY', '').strip()
    if not api_key:
        raise ValueError('缺 FASTMOSS_API_KEY。可使用 Kalodata/Shopdora 导出 CSV，或用 browser-capture 直接采集。')
    filters = {'region': args.region, 'date_info': {'type': 'day', 'value': args.date.isoformat()}}
    if args.category_id is not None:
        filters['category_id'] = args.category_id
    payload = {'filter': filters, 'orderby': [{'field': 'day3_units_sold', 'order': 'desc'}],
               'page': 1, 'pagesize': args.limit}
    request = Request(FASTMOSS_ENDPOINT, data=json.dumps(payload).encode('utf-8'),
                      headers={'Content-Type': 'application/json'}, method='POST')
    request.add_unredirected_header('Authorization', f'Bearer {api_key}')
    with urlopen(request, timeout=30) as response:
        raw = json.load(response)
    if raw.get('code') != 0 or not isinstance(raw.get('data', {}).get('list'), list):
        raise ValueError('FastMoss 未返回可用商品列表，请检查账号权限、接口额度或查询参数。')

    raw_path = args.out / 'fastmoss-response.json'
    rows = []
    for product in raw['data']['list']:
        product_id = str(product.get('product_id', ''))
        if product.get('region') != args.region or not product_id.isascii() or not product_id.isdigit():
            continue
        rows.append({
            'product_id': product_id, 'market': args.region, 'channel': 'tiktok_shop',
            'title': product.get('title'), 'category': product.get('category'),
            'period': f'FastMoss 新品榜 {args.date.isoformat()} · 近3天',
            'units_sold_3d': product.get('day3_units_sold'), 'reported_price': product.get('real_price'),
            'currency': product.get('currency'), 'evidence_ref': str(raw_path.resolve()) + '#' + product_id,
        })
    write_json(raw_path, {'request': payload, 'observed_at': datetime.now(timezone.utc).isoformat(), 'response': raw})
    write_json(args.out / 'fastmoss-leads.json', {'source': FASTMOSS_ENDPOINT, 'leads': rows})
    return {'leads': len(rows), 'output': str(args.out.resolve())}


def export_csv(path, headers, rows):
    with atomic_text(path) as output:
        output.write('\ufeff')
        writer = csv.writer(output)
        writer.writerow(headers)
        writer.writerows([csv_escape(value)[0] for value in row] for row in rows)


def csv_amount(value):
    return Decimal(value) if value is not None else None


def discover_skus(args):
    from commerce_research.study.seller_import import load_seller_snapshots
    from commerce_research.study.seller_discovery import discover_seller_skus

    snapshots = []
    for path in dict.fromkeys(path.resolve() for path in args.input):
        snapshots.extend(load_seller_snapshots(path, market=args.market, platform=args.platform, observed_on=args.observed_on))
    report = discover_seller_skus(snapshots, market=args.market, platform=args.platform, as_of=args.as_of)
    fields = ('spec_key', 'status', 'shop_count', 'listing_count', 'active_shop_count',
              'purchasable_active_shop_count', 'product_signal_shop_count', 'price_shop_count',
              'price_min', 'price_p25', 'price_median', 'price_p75', 'price_max')
    headers = ('可比规格', '发现状态', '独立店铺', '商品数', 'SKU近期动销店铺', '同变体有价且动销店铺',
               '商品级近期动销店铺', '可购价店铺', '最低价', 'P25', '中位价', 'P75', '最高价')
    export_csv(args.out / 'candidates.csv', headers,
               ([row.get(field) for field in fields] for row in report['candidates']))
    queue = list(report['unmatched'])
    for group in report['candidates']:
        if group['status'] == 'needs_evidence':
            queue.extend(dict(row, reason='核对同规格近期动销、独立店铺和常态可购价') for row in group['observations'])
    review_fields = ('market', 'platform', 'observed_on', 'shop_id', 'product_id', 'sku_id', 'url', 'title', 'spec_key',
                     'variant', 'product_type', 'structure', 'pack_quantity', 'material', 'dimensions', 'price', 'currency',
                     'in_stock', 'price_verified', 'sales_count', 'sales_scope', 'sales_period', 'shop_location',
                     'delivery_time', 'buyer_problem', 'evidence_ref', 'sales_raw', 'source_ref', 'reason')
    export_csv(args.out / 'review-queue.csv', review_fields,
               ([dict(row, market=args.market, platform=args.platform).get(field) for field in review_fields] for row in queue))
    write_json(args.out / 'discovery.json', report)
    return {**report['summary'], 'output': str(args.out)}


INQUIRY_HEADERS = ('国内到仓上限CNY/销售套', '到仓上限口径', '录入到仓CNY/销售套', '到仓价来源状态',
                   '报价超过当前上限', '获客上限当地币/成交单', '获客上限口径', '每单销售套数')
INQUIRY_LABELS = {
    'retail_price': '保守售价', 'fx_market_per_cny': '汇率', 'order_quantity': '采购销售套数',
    'supplier_unit_price_cny': '绑定套价', 'china_freight_cny': '整批国内运费',
    'selling_units_per_order': '每单套数', 'international_freight': '跨境段', 'last_mile': '尾程净额',
    'packaging': '包材及仓内处理', 'duties_and_tax': '税费', 'platform_and_payment': '平台及支付费',
    'advertising': '广告及达人获客', 'returns_allowance': '售后损失',
    'warehouse_handling': '仓内分拣贴单', 'domestic_handoff': '送交分拨',
}


def limit_note(cap):
    if not cap:
        return '不适用'
    labels = {'unavailable': '资料不足', 'shared_ceiling': '共用余额', 'estimate': '情景估算', 'documented': '已录凭据'}
    parts = [labels[cap['status']]]
    for field, prefix in [('missing_required', '缺'), ('unpriced_costs', '还需扣'), ('unverified_inputs', '待核')]:
        if cap[field]:
            parts.append(prefix + ' ' + '、'.join(INQUIRY_LABELS[k] for k in cap[field]))
    return '；'.join(parts)


def inquiry_columns(limits):
    if limits is None:
        return (None, '不适用', None, None, None, None, '不适用', None)
    landed, acquisition = limits['landed_cap_cny'], limits['acquisition_cap_per_order']
    exceeds = {True: '是', False: '否', None: None}[limits['quote_exceeds_ceiling']]
    quote_status = {'documented': '已录凭据', 'estimate': '情景估算', 'unavailable': '待询价'}
    return (csv_amount(landed['value']), limit_note(landed), csv_amount(limits['quoted_landed_cny']), quote_status[limits['landed_quote_status']],
            exceeds, csv_amount(acquisition['value']), limit_note(acquisition), limits['selling_units_per_order'])


def cost_row(case):
    evidence = case['evidence']
    economics = case['economics']
    scenario = case['scenario']
    reference_supplier = case.get('reference_supplier') or {}
    return (
        case['candidate_id'], case['name'], case['id'], case['status'], case['market_screen'],
        scenario['currency'], scenario['order_quantity'], scenario['moq'],
        economics['inputs'].get('retail_price', {}).get('value'), csv_amount(economics['total_cost_per_unit']),
        csv_amount(economics['profit_per_unit']), csv_amount(economics['margin']),
        csv_amount(economics['max_supplier_unit_price_cny']), (economics['remaining_cost_budget'] or {}).get('value'),
        (evidence.get('retail') or {}).get('url') or (scenario.get('retail_price') or {}).get('evidence_ref'),
        scenario['retail_sku_id'], case['supplier_url'],
        scenario['supplier_sku_id'], (evidence.get('quote') or {}).get('evidence_ref'),
        reference_supplier.get('value'), reference_supplier.get('evidence_ref'),
        ' / '.join([*case['blockers'],
                    *(f"{record['field']} {record['reason']}" for record in economics['blockers'])]),
    ) + inquiry_columns(economics['inquiry']) + (case['supplier_platform'], scenario['purchase_quantity'],
            scenario['pieces_per_selling_unit'], scenario['leftover_pieces'], case['supplier_option_name'],
            case['decision']['label'], (case['decision']['trial'] or {}).get('inventory_cash_cny'),
            (case['decision']['trial'] or {}).get('stop'))


def supplier_row(case):
    scenario = case['scenario']
    supplier = case['evidence'].get('supplier') or {}
    quote = case['evidence'].get('quote') or {}
    facts = case['supplier_facts']

    def fact(name):
        item = facts.get(name, {})
        return f"{item['value']} ({item['status']})" if item.get('value') is not None else None

    region = quote.get('destination') or {}
    freight = quote.get('shipping_fee_cny')
    role = supplier.get('factory_role') or fact('role') or '待核'
    comparison = case['evidence'].get('comparable')
    match_status = {True: '已核相符', False: '已核不符', None: '待核'}[comparison]
    return (case['candidate_id'], case['target_spec'], match_status, case['id'], case['supplier_platform'], fact('supplier_name'), case['supplier_url'],
            scenario['supplier_offer_id'], scenario['supplier_sku_id'], case['supplier_option_name'], role,
            supplier.get('factory_evidence') or (facts.get('role') or {}).get('evidence_ref'),
            scenario.get('moq_pieces'), scenario['purchase_quantity'], scenario['pieces_per_selling_unit'],
            scenario['order_quantity'], scenario['selling_units_per_order'], scenario['leftover_pieces'],
            quote.get('goods_amount_cny'), freight if freight is not None else quote.get('reference_shipping_fee_cny'),
            '已分配仓' if freight is not None else '参考仓' if quote.get('reference_shipping_fee_cny') is not None else '待核',
            quote.get('delivery_region') or ' '.join(str(region.get(k) or '') for k in ('province', 'city', 'district')).strip(),
            (case['economics']['inquiry'] or {}).get('quoted_landed_cny'), fact('packed_weight_g'), fact('package_dimensions_cm'),
            fact('dispatch_days'), fact('can_label_orders'), case['fulfillment_route'], quote.get('captured_at'),
            quote.get('evidence_ref'), quote.get('original_evidence'), ' / '.join(case['blockers']))


def decision_row(case):
    decision = case['decision']
    limits = decision.get('trial') or {}
    actual = decision.get('actual') or {}
    profits = [csv_amount(p['economics']['profit_per_unit']) for p in case['scenarios'].values()]
    caps = case['scenarios'].get('conservative', case)['economics']['inquiry'] or {}
    return (case['candidate_id'], case['id'], case['supplier_url'], decision['label'], decision['action'],
            case['scenario']['currency'], *(profits or [None] * 3), csv_amount(decision['landed_cap_cny']),
            csv_amount(decision['favorable_landed_cap_cny']), csv_amount(decision['acquisition_cap_per_order']), csv_amount(decision['returns_cap_per_unit']),
            limit_note(caps.get('landed_cap_cny')), limit_note(caps.get('acquisition_cap_per_order')), limit_note(caps.get('returns_cap_per_unit')), limits.get('purchase_pieces'),
            limits.get('sellable_sets'), limits.get('inventory_cash_cny'), limits.get('batch_variable_outlay'), limits.get('stop'), actual.get('orders'),
            csv_amount(actual.get('profit')), csv_amount(actual.get('margin')), ' / '.join(decision['blockers']))


def _handle_quick_screen(args):
    from commerce_research.quick_screen import export_quick_screen, run_quick_screen
    from commerce_research.study.fx import refresh_all

    fx_overrides = {}
    if args.live_fx:
        try:
            fx_data = refresh_all(data_path('fx'))
            fx_overrides = fx_data.get('rates_per_cny') or {}
        except Exception:
            pass
    report = run_quick_screen(
        args.input,
        markets=args.markets,
        platforms=args.platforms,
        preferred_warehouse=args.warehouse,
        simulate_missing_markets=True if args.simulate_missing else None,
        fx_overrides=fx_overrides,
        rate_card_path=args.rate_cards,
    )
    return export_quick_screen(report, data_path(args.out))


def _handle_calc_sku(args):
    from commerce_research.quick_screen import _parse_dimensions
    from commerce_research.sea_rates import DIRECT_MAIL_MARKETS, PLATFORMS, evaluate_cross_border_case, load_rate_cards

    cards = load_rate_cards(args.rate_cards)
    dims = _parse_dimensions(args.dims)
    markets = [args.market.upper()] if args.market else list(DIRECT_MAIL_MARKETS)
    platforms = [args.platform.lower()] if args.platform else list(PLATFORMS)
    rows = []
    for mkt in markets:
        for plat in platforms:
            price = args.retail_price if (args.market and args.platform and args.retail_price is not None) else (
                args.retail_price if args.market and args.retail_price is not None else None
            )
            res = evaluate_cross_border_case(
                market=mkt,
                platform=plat,
                supplier_piece_price_cny=args.cost_cny,
                weight_g=args.weight_g,
                retail_price_local=price,
                price_confidence=args.price_confidence,
                product_name=args.name,
                dimensions_cm=dims,
                pieces_per_selling_unit=args.pack_pieces,
                selling_units_per_order=args.units_per_order,
                moq_pieces=args.moq,
                supplier_platform=args.supplier_platform,
                supplier_province=args.supplier_province,
                preferred_warehouse=args.warehouse,
                has_battery=args.has_battery,
                is_liquid_or_paste=args.is_liquid,
                target_net_margin=args.target_margin,
                rate_cards=cards,
            )
            rows.append(res)
    result = {'name': args.name, 'cost_cny': str(args.cost_cny), 'weight_g': args.weight_g, 'results': rows}
    if args.out:
        out_path = data_path(args.out)
        json_file(out_path, result)
        result['output'] = str(out_path)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)

    # 1. Core Agent commands: quick-screen, calc-sku, search-suppliers, search-baidu-b2b, search-yiwugo, fetch-yiwugo, browser-open, browser-capture, diagnostics, fetch-fx
    qs = commands.add_parser('quick-screen', help='一键批量测算五国(TH/MY/VN/PH/SG)×双平台(TikTok/Shopee)全链路跨境利润、公式拆解与无利润归因')
    qs.add_argument('--input', type=Path, required=True, help='quick-screen-v1 JSON 或候选商品 CSV/TSV')
    qs.add_argument('--out', type=Path, required=True, help='输出报告目录')
    qs.add_argument('--markets', nargs='+', choices=ALL_MARKETS, help='限定测算的国家站点')
    qs.add_argument('--platforms', nargs='+', choices=('tiktok', 'shopee'), help='限定测算的平台')
    qs.add_argument('--warehouse', choices=('auto', 'yiwu', 'dongguan'), default=None, help='国内集运仓偏好（默认自动择优义乌仓/东莞深圳仓）')
    qs.add_argument('--simulate-missing', action='store_true', help='对未录入竞品售价的站点自动反推达标建议售价')
    qs.add_argument('--live-fx', action='store_true', help='联网拉取最新实时汇率（离线自动回退内置参考汇率）')
    qs.add_argument('--rate-cards', type=Path, help='自定义费率配置文件路径')

    calc = commands.add_parser('calc-sku', help='无需建文件，命令行直接速算单品在东南亚五国双平台的售价、藏价运费、税费、计算公式与净利')
    calc.add_argument('--name', default='待测选品', help='商品名称（同时用于自动识别特货/FDA认证/标品耗材风险）')
    calc.add_argument('--cost-cny', required=True, help='1688/爱采购/义乌购单件拿货价(CNY)')
    calc.add_argument('--weight-g', type=float, required=True, help='单件含包装实重(克)')
    calc.add_argument('--dims', help='单件包装长x宽x高(厘米)，如 15x10x4')
    calc.add_argument('--market', choices=ALL_MARKETS, help='指定单一国家（省略则一次横评五国）')
    calc.add_argument('--platform', choices=('tiktok', 'shopee'), help='指定单一平台（省略则同时对比 TikTok 与 Shopee）')
    calc.add_argument('--retail-price', help='当地币种实测竞品售价或区间（省略则自动反推达到目标净利率的最低售价）')
    calc.add_argument('--price-confidence', choices=('verified_variant', 'unverified_listing', 'unverified_range', 'simulated_target'), help='售价证据可信度')
    calc.add_argument('--pack-pieces', type=int, default=1, help='每销售套含几个采购件')
    calc.add_argument('--units-per-order', type=int, default=1, help='每笔买家订单平均购买套数')
    calc.add_argument('--moq', type=int, default=10, help='供应商起订件数')
    calc.add_argument('--supplier-platform', choices=('1688', 'baidu_b2b', 'yiwugo'), default='1688')
    calc.add_argument('--supplier-province', help='供应商所在省份（如 浙江 / 广东，用于自动匹配义乌仓或东莞仓国内运费）')
    calc.add_argument('--warehouse', choices=('auto', 'yiwu', 'dongguan'), default='auto')
    calc.add_argument('--has-battery', action='store_true', help='含电特货')
    calc.add_argument('--is-liquid', action='store_true', help='液体/膏体特货')
    calc.add_argument('--target-margin', default='0.18', help='目标净利率（默认 0.18 即 18%%）')
    calc.add_argument('--rate-cards', type=Path)
    calc.add_argument('--out', type=Path, help='可选保存 JSON 结果路径')

    sup_all = commands.add_parser('search-suppliers', help='国内全网工厂比价（直连免代理抓百度爱采购+义乌购 + CDP 1688，自动过滤少件套/配件并输出最低价与低起订榜）')
    sup_all.add_argument('--keyword', nargs='+', required=True, help='1~3 个中文工厂采购关键词')
    sup_all.add_argument('--out', type=Path, required=True, help='输出比价报告目录（生成 suppliers-comparison.md/.csv/.json 及 diagnostics.md）')
    sup_all.add_argument('--include-pattern', help='标题必含正则（如 套装|10件）')
    sup_all.add_argument('--exclude-pattern', help='标题排除正则（如 定制专拍|定金）')
    sup_all.add_argument('--max-price', type=float, default=150.0, help='最高合理单价上限 CNY（排除大型机械）')
    sup_all.add_argument('--min-price', type=float, help='最低合理单价下限 CNY（低于此值归入疑似配件引流区）')
    sup_all.add_argument('--limit', type=int, default=20, help='每个货源平台抓取条数上限')
    sup_all.add_argument('--skip-1688', action='store_true', help='跳过本机浏览器 1688 抓取，仅跑免登录的百度爱采购+义乌购')
    sup_all.add_argument('--port', type=int, default=9222, help='本机 Chrome/Edge CDP 端口')
    sup_all.add_argument('--wait-for-human', type=int, default=90, help='1688 需扫码登录时等待人工操作秒数')

    b2b_search = commands.add_parser('search-baidu-b2b', help='免代理直连+9222兜底检索百度爱采购全国源头工厂报价（聚合搜好货/卓采汇/慧聪/找商网）')
    b2b_search.add_argument('--keyword', required=True, help='中文采购搜索词')
    b2b_search.add_argument('--page', type=int, default=1)
    b2b_search.add_argument('--limit', type=int, default=25)
    b2b_search.add_argument('--out', type=Path, help='可选输出 JSON 路径')

    yw_search = commands.add_parser('search-yiwugo', help='免代理直连检索义乌购工厂货源与起批价（自动获取 CSRF JSON 接口）')
    yw_search.add_argument('--keyword', required=True, help='中文采购搜索词')
    yw_search.add_argument('--page', type=int, default=1)
    yw_search.add_argument('--limit', type=int, default=20)
    yw_search.add_argument('--out', type=Path, help='可选输出 JSON 路径')

    yw_detail = commands.add_parser('fetch-yiwugo', help='免浏览器读取义乌购商品详情、真实规格 SKU 价格、起订量与库存')
    yw_detail.add_argument('--target', required=True, help='义乌购商品详情 URL 或数字编号')
    yw_detail.add_argument('--out', type=Path, help='可选输出 JSON 路径')

    b_open = commands.add_parser('browser-open', help='启动或连接本机持久化 Chrome/Edge 调试浏览器（无需安装 Playwright）')
    b_open.add_argument('--port', type=int, default=9222)
    b_open.add_argument('--browser', help='可选指定 chrome.exe / msedge.exe 路径')
    b_open.add_argument('--headless', action='store_true')
    b_open.add_argument('--url', help='启动时打开的初始网址')

    node_cmd = commands.add_parser('check-node', help='检测本机 9222 浏览器当前出口代理 IP 所属国家，或提示并等待人工切换到目标东南亚节点')
    node_cmd.add_argument('--market', choices=(*ALL_MARKETS, 'CN'), help='若指定目标站点（如 TH/MY/PH/SG/VN），自动检测并提示人工切换节点')
    node_cmd.add_argument('--wait-seconds', type=int, default=120, help='等待人工切换代理节点的最长秒数')
    node_cmd.add_argument('--port', type=int, default=9222)

    b_batch = commands.add_parser('browser-capture-batch', help='按国家分站集中慢速采集（自动提醒切对应国代理节点、5~7秒拟人间隔、连续流控自动熔断降级）')
    b_batch.add_argument('--market', choices=(*ALL_MARKETS, 'CN'), required=True, help='本批次目标国家代码（如 TH -> MY -> PH -> SG，或 CN 批量抓 1688 详情）')
    b_batch.add_argument('--urls', nargs='*', default=[], help='本国待采集的一组详情页或搜索页 URL（一次命令跑完，节省审批配额）')
    b_batch.add_argument('--tiktok-keywords', nargs='*', default=[], help='本国待搜索的 TikTok 关键词列表（自动支持 /k/ 词条页兜底）')
    b_batch.add_argument('--shopee-keywords', nargs='*', default=[], help='本国待搜索的 Shopee 关键词列表')
    b_batch.add_argument('--out', type=Path, required=True, help='本国批次输出目录（生成 batch-summary.md/.json 与各页结果）')
    b_batch.add_argument('--port', type=int, default=9222)
    b_batch.add_argument('--wait-for-node', type=int, default=120, help='出口 IP 不在目标国时等待人工切换代理节点的秒数（设 0 不等待）')
    b_batch.add_argument('--wait-for-human', type=int, default=90, help='遇到登录或滑块时等待人工完成秒数')
    b_batch.add_argument('--delay-seconds', type=float, default=5.5, help='页面间基准拟人停顿秒数（自动加 ±30%% 随机抖动防流控）')
    b_batch.add_argument('--circuit-breaker', type=int, default=2, help='同一平台连续受限几次后自动熔断跳过并启用兜底方案')
    b_batch.add_argument('--max-cards', type=int, default=30)

    b_cap = commands.add_parser('browser-capture', help='通过本机 Chrome/Edge CDP 复用单标签页并拦截底层 XHR 提取单页 Shopee/TikTok/1688 数据')
    b_cap.add_argument('--url', help='直接指定目标页面 URL')
    b_cap.add_argument('--search-platform', choices=('shopee', 'tiktok', 'tiktok_seo', '1688'), help='或按平台+关键词自动拼装搜索 URL')
    b_cap.add_argument('--market', choices=(*ALL_MARKETS, 'CN'), help='市场代码（TH/MY/VN/PH/SG/CN）')
    b_cap.add_argument('--keyword', help='搜索关键词')
    b_cap.add_argument('--port', type=int, default=9222)
    b_cap.add_argument('--wait-seconds', type=float, default=4.5)
    b_cap.add_argument('--wait-for-human', type=int, default=90, help='遇到登录或安全验证时等待人工在浏览器窗口完成的最长秒数（设 0 则立即返回）')
    b_cap.add_argument('--max-cards', type=int, default=40)
    b_cap.add_argument('--out', type=Path, help='保存采集结果 JSON 路径')

    diag_cmd = commands.add_parser('diagnostics', help='查看近期各平台抓取成功/失败/拦截诊断汇总与排查日志')
    diag_cmd.add_argument('--limit', type=int, default=50)
    diag_cmd.add_argument('--since-minutes', type=int, default=180)
    diag_cmd.add_argument('--out', type=Path, help='可选保存诊断 JSON 路径')

    fx_cmd = commands.add_parser('fetch-fx', help='拉取人民币兑东南亚各国货币最新参考汇率')
    fx_cmd.add_argument('--out', type=Path, default=Path('fx/latest'))

    # 2. Existing discovery, inquiry & strict-audit commands (upgraded for 5+1 SEA markets)
    inquiry = commands.add_parser('inquiry', help='反推每销售套到仓价和每成交单获客成本上限')
    inquiry.add_argument('--input', type=Path, required=True)
    inquiry.add_argument('--discovery', type=Path, help='取同市场平台、同规格的可购价 P25 试算')
    inquiry.add_argument('--out', type=Path, required=True)

    discover = commands.add_parser('discover-skus', help='按同市场卖家样本、规格与动销发现候选')
    discover.add_argument('--input', type=Path, nargs='+', required=True)
    discover.add_argument('--market', choices=ALL_MARKETS, required=True)
    discover.add_argument('--platform', choices=('shopee', 'tiktok'), required=True)
    discover.add_argument('--as-of', type=date.fromisoformat)
    discover.add_argument('--observed-on', type=date.fromisoformat, help='原表没有日期列时使用的真实观察日')
    discover.add_argument('--out', type=Path, required=True)

    from commerce_research.study.discovery_import import DISCOVERY_SOURCES, attach_discovery, import_discovery

    ingest = commands.add_parser('import', help='导入 Kalodata / FastMoss / Shopdora / TikTok 市场导出表')
    ingest.add_argument('--input', required=True, type=Path, help='CSV or TSV export')
    ingest.add_argument('--source', required=True, choices=sorted(DISCOVERY_SOURCES))
    ingest.add_argument('--market', required=True, choices=sorted(DISCOVERY_MARKETS))
    ingest.add_argument('--observed-on', required=True, type=date.fromisoformat, help='YYYY-MM-DD')
    ingest.add_argument('--mapping', type=Path, default=PROJECT_ROOT / 'examples/discovery-column-mapping.json')
    ingest.add_argument('--period', help='Observation window of the imported metric')
    ingest.add_argument('--out', type=Path)

    attach = commands.add_parser('attach', help='Attach selected discovery rows to one research candidate')
    attach.add_argument('--input', required=True, type=Path, help='Existing opportunities JSON')
    attach.add_argument('--snapshot', required=True, type=Path)
    attach.add_argument('--id', required=True)
    attach.add_argument('--rows', required=True, type=int, nargs='+')
    attach.add_argument('--relevance', required=True)
    attach.add_argument('--out', required=True, type=Path)

    fastmoss = commands.add_parser('collect-fastmoss', help='Fetch one page of official FastMoss new listings')
    fastmoss.add_argument('--region', choices=sorted(DISCOVERY_MARKETS), required=True)
    fastmoss.add_argument('--date', type=date.fromisoformat, default=(datetime.now(timezone(timedelta(hours=8))) - timedelta(days=3)).date())
    fastmoss.add_argument('--category-id', type=int)
    fastmoss.add_argument('--limit', type=int, choices=range(1, 101), default=20, metavar='1..100')
    fastmoss.add_argument('--out', required=True, type=Path)

    screening = commands.add_parser('screen', help='Screen a normalized market opportunity file')
    prepare = commands.add_parser('prepare', help='Generate a targeted browser study configuration')
    evaluate = commands.add_parser('evaluate', help='Join study evidence with costs and export the strict shortlist')
    for command in (screening, prepare, evaluate):
        command.add_argument('--input', required=True, type=Path)
        command.add_argument('--out', required=True, type=Path)
    prepare.add_argument('--id', required=True)
    prepare.add_argument('--base-config', required=True, type=Path)
    evaluate.add_argument('--cases', required=True, type=Path)

    args = parser.parse_args(argv)
    try:
        if args.command == 'quick-screen':
            result = _handle_quick_screen(args)
        elif args.command == 'calc-sku':
            result = _handle_calc_sku(args)
        elif args.command == 'search-suppliers':
            from commerce_research.collectors.supplier_aggregator import export_suppliers_comparison, search_all_suppliers
            sup_report = search_all_suppliers(
                args.keyword,
                include_pattern=args.include_pattern,
                exclude_pattern=args.exclude_pattern,
                max_unit_price_cny=args.max_price,
                min_credible_price_cny=args.min_price,
                limit_per_platform=args.limit,
                include_1688=(not args.skip_1688),
                cdp_port=args.port,
                wait_for_human_seconds=args.wait_for_human,
            )
            result = export_suppliers_comparison(sup_report, data_path(args.out))
        elif args.command == 'search-baidu-b2b':
            from commerce_research.collectors.baidu_b2b_client import search_baidu_b2b
            result = search_baidu_b2b(args.keyword, page=args.page, limit=args.limit)
            if args.out:
                out_p = data_path(args.out)
                json_file(out_p, result)
                result = {'keyword': args.keyword, 'count': result['count'], 'output': str(out_p), 'items': result['items'][:5]}
        elif args.command == 'search-yiwugo':
            from commerce_research.collectors.yiwugo_client import search_yiwugo
            result = search_yiwugo(args.keyword, page=args.page, limit=args.limit)
            if args.out:
                out_p = data_path(args.out)
                json_file(out_p, result)
                result = {'keyword': args.keyword, 'count': result['count'], 'output': str(out_p), 'items': result['items'][:5]}
        elif args.command == 'fetch-yiwugo':
            from commerce_research.collectors.yiwugo_client import fetch_yiwugo_detail
            result = fetch_yiwugo_detail(args.target)
            if args.out:
                out_p = data_path(args.out)
                json_file(out_p, result)
                result['output'] = str(out_p)
        elif args.command == 'browser-open':
            from commerce_research.collectors.browser_cdp import ensure_local_browser
            result = ensure_local_browser(port=args.port, browser_executable=args.browser, headless=args.headless, start_url=args.url)
        elif args.command == 'check-node':
            from commerce_research.collectors.browser_cdp import detect_browser_exit_country, wait_for_market_node
            if args.market:
                result = wait_for_market_node(args.market, port=args.port, wait_seconds=args.wait_seconds)
            else:
                result = detect_browser_exit_country(port=args.port)
        elif args.command == 'browser-capture-batch':
            from commerce_research.collectors.browser_cdp import capture_market_batch
            if not (args.urls or args.tiktok_keywords or args.shopee_keywords):
                raise ValueError('请至少提供 --urls、--tiktok-keywords 或 --shopee-keywords 之一')
            result = capture_market_batch(
                market=args.market,
                urls=args.urls,
                shopee_keywords=args.shopee_keywords,
                tiktok_keywords=args.tiktok_keywords,
                out_dir=data_path(args.out),
                port=args.port,
                wait_for_node_seconds=args.wait_for_node,
                wait_for_human_seconds=args.wait_for_human,
                delay_seconds=args.delay_seconds,
                circuit_breaker_limit=args.circuit_breaker,
                max_cards=args.max_cards,
            )
        elif args.command == 'browser-capture':
            from commerce_research.collectors.browser_cdp import build_search_url, capture_url_via_cdp
            target_url = args.url
            if not target_url:
                if not (args.search_platform and args.keyword):
                    raise ValueError('请提供 --url，或同时提供 --search-platform 与 --keyword')
                if args.search_platform in ('shopee', 'tiktok', 'tiktok_seo') and not args.market:
                    raise ValueError('Shopee/TikTok 搜索需指定 --market (如 TH/MY/VN/PH/SG)')
                target_url = build_search_url(args.search_platform, args.market or 'CN', args.keyword)
            result = capture_url_via_cdp(
                target_url,
                market=args.market if args.market != 'CN' else None,
                port=args.port,
                wait_seconds=args.wait_seconds,
                wait_for_human_seconds=args.wait_for_human,
                max_cards=args.max_cards,
            )
            if args.out:
                out_p = data_path(args.out)
                json_file(out_p, result)
                cards_count = len((result.get('capture') or {}).get('cards') or [])
                summary_out = {
                    'status': (result.get('capture') or {}).get('status') or result.get('status'),
                    'platform': result.get('platform'),
                    'market': result.get('market'),
                    'cards_captured': cards_count,
                    'output': str(out_p),
                }
                if result.get('extracted_product'):
                    summary_out['extracted_product'] = result['extracted_product']
                if result.get('extracted_supplier'):
                    summary_out['extracted_supplier'] = result['extracted_supplier']
                if result.get('action_required'):
                    summary_out['action_required'] = result['action_required']
                result = summary_out
        elif args.command == 'diagnostics':
            from commerce_research.diagnostics import summarize_diagnostics
            result = summarize_diagnostics(limit=args.limit, since_minutes=args.since_minutes)
            if args.out:
                out_p = data_path(args.out)
                json_file(out_p, result)
                result = {
                    'log_file': result['log_file'],
                    'events_analyzed': result['events_analyzed'],
                    'platforms': result['platforms'],
                    'output': str(out_p),
                }
        elif args.command == 'fetch-fx':
            from commerce_research.study.fx import refresh_all
            out_dir = data_path(args.out)
            fx_res = refresh_all(out_dir)
            result = {'reference_date': fx_res['reference_date'], 'rates_per_cny': fx_res['rates_per_cny'], 'output': str(out_dir)}
        else:
            if args.command == 'import' and args.out is None:
                suffix = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
                args.out = Path('imports') / f'{args.source}-{args.market}-{suffix}.json'
            args.out = data_path(args.out)
            if args.command == 'inquiry':
                from commerce_research.study.inquiry import inquiry_batch
                report = inquiry_batch(args.input, args.discovery)
                write_json(args.out / 'inquiry.json', report)
                headers = ('情景', '规格', '市场', '平台', '履约', '币种', '参考售价', *INQUIRY_HEADERS)
                export_csv(args.out / 'inquiry.csv', headers, (
                    (c['id'], c['spec_key'], report['market'], report['platform'], report['fulfillment'],
                     c['scenario']['currency'], (c['scenario'].get('retail_price') or {}).get('value'),
                     *inquiry_columns(c['inquiry'])) for c in report['cases']))
                result = {'cases': len(report['cases']), 'output': str(args.out)}
            elif args.command == 'discover-skus':
                result = discover_skus(args)
            elif args.command == 'import':
                if args.out.exists():
                    raise ValueError('导入快照已存在，请使用新路径。')
                snapshot = import_discovery(args.input, source=args.source, market=args.market,
                                            observed_on=args.observed_on, mapping_path=args.mapping, period=args.period)
                write_json(args.out, snapshot)
                result = {'rows': len(snapshot['rows']), 'output': str(args.out)}
            elif args.command == 'attach':
                if args.out.exists():
                    raise ValueError('候选输出已存在，请使用新路径。')
                document = read_json(args.input)
                for candidate in document.get('candidates', []):
                    for reference in candidate.get('fastmoss_refs', []):
                        reference['snapshot'] = str((args.input.resolve().parent / reference['snapshot']).resolve())
                snapshot_path = data_path(args.snapshot)
                updated = attach_discovery(document, read_json(snapshot_path), candidate_id=args.id,
                                           row_numbers=args.rows, evidence_path=snapshot_path, relevance=args.relevance)
                write_json(args.out, updated)
                result = {'candidate': args.id, 'records': len(set(args.rows)), 'output': str(args.out)}
            elif args.command == 'collect-fastmoss':
                result = collect_fastmoss(args)
            else:
                source = load_opportunities(args.input)
                rows = screen(source)
                if args.command == 'screen':
                    write_json(args.out / 'screen.json', {'market': source['market'], 'rows': list(rows.values())})
                    export_csv(args.out / 'screen.csv', ('候选编号', '名称', '买家问题', '目标规格', '状态', '需求证据数', '待补项'), (
                        (key, row['candidate']['name'], row['candidate']['buyer_problem'], row['candidate']['target_spec'],
                         row['status'], row['accepted_demand_signals'], ' / '.join(row['blockers']))
                        for key, row in rows.items()
                    ))
                    result = {'market': source['market'], 'candidate_statuses': dict(Counter(row['status'] for row in rows.values()))}
                elif args.command == 'prepare':
                    config = prepare_config(read_json(args.base_config), source['market'], rows[args.id])
                    if args.out.exists():
                        raise ValueError('配置输出已存在，请使用新路径保留原研究记录。')
                    write_json(args.out, config)
                    result = {'config': str(args.out.resolve()), **{field: config[field] for field in
                               ('retail_targets', 'supplier_targets', 'purchase_targets') if field in config}}
                else:
                    summary = evaluate_cases(rows, source['market'], read_json(args.cases), args.cases.resolve().parent)
                    write_json(args.out / 'results.json', summary)
                    headers = ('候选编号', '商品', '核价编号', '状态', '市场初筛', '币种', '首批数量', 'MOQ', '拟售价',
                               '单件变动成本', '单件贡献利润', '贡献率', '最高采购单价CNY', '未录成本剩余预算', '零售链接', '零售SKU',
                               '货源链接', '货源SKU', '报价证据', '外部参照单价CNY', '外部参照来源', '待补项', *INQUIRY_HEADERS,
                               '采购平台', '采购件数', '每套采购件数', '余件', '采购选项', '行动分级', '首批货款及国内运费CNY', '试卖停止条件')
                    export_csv(args.out / 'supplier-quotes.csv',
                        ('候选', '目标销售规格', '规格核对', '核价情景', '平台', '供应商', '货源链接', '货号', 'SKU', '选项', '货源身份', '身份依据', '起订采购件数', '采购件数',
                         '每套采购件数', '可售套数', '每单套数', '余件', '整批货款CNY', '整批国内运费CNY', '运费口径', '目的地区',
                         '每套到仓CNY', '单包毛重g', '包装三边cm', '交期天', '逐单贴单', '履约路线', '报价时间', '报价证据', '原件', '待补项'),
                        map(supplier_row, summary['cases']))
                    export_csv(args.out / 'cost-cases.csv', headers, map(cost_row, summary['cases']))
                    export_csv(args.out / 'shortlist.csv', headers, map(cost_row, summary['shortlist']))
                    export_csv(args.out / 'decisions.csv',
                        ('候选', '货源情景', '商品链接', '行动分级', '下一步或重算条件', '当地币', '保守贡献/套', '基准贡献/套',
                         '乐观贡献/套', '保守或当前到仓上限CNY/套', '有利到仓上限CNY/套', '获客上限当地币/单', '售后损失上限当地币/套',
                         '到仓上限口径', '获客上限口径', '售后上限口径', '首批采购件数', '可售套数', '首批货款及国内运费CNY', '首批售完预计变动支出当地币', '停止条件', '已结清订单数', '实单贡献合计',
                         '实单贡献率', '待核项'), map(decision_row, summary['cases']))
                    result = {'cases': len(summary['cases']), 'ready': len(summary['shortlist']),
                              'decisions': dict(Counter(row['decision']['label'] for row in summary['cases'])), 'output': str(args.out.resolve())}
    except (KeyError, OSError, TypeError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

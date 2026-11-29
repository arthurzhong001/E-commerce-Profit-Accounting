"""One-command batch screening across 5 SEA direct-mail markets and 2 platforms.

Outputs:
- Platform coverage & failure ledger (which domestic & SEA platforms were captured, gated, or missing)
- Full-chain profit ranking table (separating verified variant prices, unverified price ranges, and target simulations)
- Step-by-step calculation formulas and root-cause loss attribution for every SKU
"""

from __future__ import annotations

import csv
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from .diagnostics import render_diagnostics_markdown, summarize_diagnostics
from .io import atomic_text, csv_file, json_file
from .sea_rates import (
    DIRECT_MAIL_MARKETS,
    PLATFORMS,
    evaluate_cross_border_case,
    load_rate_cards,
)


CONFIDENCE_LABELS = {
    'verified_variant': '实测同规格变体价',
    'unverified_listing': '公开挂牌价(变体未核)',
    'unverified_range': '区间挂牌价(变体未核)',
    'simulated_target': '反推达标售价(缺实测价)',
}


def _parse_dimensions(raw: Any) -> list[float] | None:
    if not raw:
        return None
    if isinstance(raw, (list, tuple)):
        return [float(x) for x in raw]
    text = str(raw).strip().lower().replace('cm', '').replace('×', 'x').replace('*', 'x')
    parts = [p.strip() for p in text.split('x') if p.strip()]
    if not parts:
        return None
    if len(parts) != 3:
        raise ValueError(f'尺寸格式应为 长x宽x高（厘米），收到：{raw!r}')
    return [float(p) for p in parts]


def _parse_bool(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw or '').strip().lower() in {'1', 'true', 'yes', 'y', '是', '有'}


def _load_candidates_from_csv(path: Path) -> dict[str, Any]:
    delimiter = '\t' if path.suffix.lower() == '.tsv' else ','
    raw = path.read_text(encoding='utf-8-sig')
    reader = csv.DictReader(raw.splitlines(), delimiter=delimiter)
    grouped: dict[str, dict[str, Any]] = {}
    for idx, row in enumerate(reader, 1):
        if not any((v or '').strip() for v in row.values()):
            continue
        cid = (row.get('id') or row.get('candidate_id') or f'item-{idx}').strip()
        cand = grouped.setdefault(cid, {
            'id': cid,
            'name': (row.get('name') or row.get('title') or cid).strip(),
            'category': (row.get('category') or 'general').strip() or 'general',
            'weight_g': float(row['weight_g']),
            'dimensions_cm': _parse_dimensions(row.get('dimensions_cm')),
            'pieces_per_selling_unit': int(row.get('pieces_per_selling_unit') or 1),
            'selling_units_per_order': int(row.get('selling_units_per_order') or 1),
            'has_battery': _parse_bool(row.get('has_battery')),
            'is_liquid_or_paste': _parse_bool(row.get('is_liquid_or_paste')),
            'is_magnetic': _parse_bool(row.get('is_magnetic')),
            'fragile': _parse_bool(row.get('fragile')),
            'regulated_category': (row.get('regulated_category') or '').strip() or None,
            'suppliers': [],
            'market_observations': [],
        })
        sup_key = (
            (row.get('supplier_platform') or '1688').strip().lower(),
            (row.get('supplier_url') or '').strip(),
            str(row['supplier_price_cny']).strip(),
        )
        if not any((s['platform'], s.get('url', ''), str(s['piece_price_cny'])) == sup_key for s in cand['suppliers']):
            cand['suppliers'].append({
                'id': (row.get('supplier_id') or f"sup-{len(cand['suppliers']) + 1}").strip(),
                'name': (row.get('supplier_name') or sup_key[0]).strip(),
                'platform': sup_key[0],
                'url': sup_key[1] or None,
                'piece_price_cny': str(row['supplier_price_cny']).strip(),
                'moq_pieces': int(row.get('moq_pieces') or 1),
                'province': (row.get('supplier_province') or '').strip() or None,
                'batch_freight_cny': (row.get('batch_freight_cny') or '').strip() or None,
            })
        market = (row.get('market') or '').strip().upper()
        platform = (row.get('platform') or '').strip().lower()
        price_raw = (row.get('retail_price_local') or '').strip()
        if market and platform:
            cand['market_observations'].append({
                'market': market,
                'platform': platform,
                'retail_price_local': price_raw if price_raw else None,
                'price_confidence': (row.get('price_confidence') or '').strip() or None,
                'retail_url': (row.get('retail_url') or '').strip() or None,
                'sales_note': (row.get('sales_note') or '').strip() or None,
            })
    return {'schema_version': 'quick-screen-v1', 'candidates': list(grouped.values())}


def load_quick_screen_input(path: Path) -> dict[str, Any]:
    path = Path(path)
    if path.suffix.lower() in ('.csv', '.tsv'):
        return _load_candidates_from_csv(path)
    doc = json.loads(path.read_text(encoding='utf-8-sig'))
    if doc.get('schema_version') != 'quick-screen-v1' or not isinstance(doc.get('candidates'), list):
        raise ValueError('需要 schema_version 为 quick-screen-v1 的 JSON 或标准候选 CSV')
    return doc


def run_quick_screen(
    input_path: Path,
    *,
    markets: tuple[str, ...] | list[str] | None = None,
    platforms: tuple[str, ...] | list[str] | None = None,
    preferred_warehouse: str | None = None,
    simulate_missing_markets: bool | None = None,
    fx_overrides: dict[str, str] | None = None,
    rate_card_path: Path | None = None,
    diagnostics_minutes: int = 180,
) -> dict[str, Any]:
    """Run batch cross-border screening and return structured summary with diagnostics & loss reasons."""
    doc = load_quick_screen_input(input_path)
    cards = load_rate_cards(rate_card_path)
    defaults = doc.get('settings') or {}

    target_markets = [m.upper() for m in (markets or defaults.get('markets') or DIRECT_MAIL_MARKETS)]
    target_platforms = [p.lower() for p in (platforms or defaults.get('platforms') or PLATFORMS)]
    wh_pref = preferred_warehouse or defaults.get('preferred_warehouse', 'auto')
    sim_missing = (
        simulate_missing_markets
        if simulate_missing_markets is not None
        else bool(defaults.get('simulate_missing_markets', False))
    )
    target_margin = defaults.get('target_net_margin', '0.18')
    min_profit_cny = defaults.get('min_profit_cny', '3.00')
    batch_sets = defaults.get('batch_sets')
    prep_fee_cny = defaults.get('prep_and_pack_cny_per_order')
    fx_map = {**(defaults.get('fx_per_cny') or {}), **(fx_overrides or {})}

    evaluations: list[dict[str, Any]] = []
    blocked_notices: list[dict[str, Any]] = []
    supplier_platforms_used: set[str] = set()

    for cand in doc['candidates']:
        cid = cand['id']
        cname = cand.get('name', cid)
        suppliers = cand.get('suppliers') or []
        if not suppliers:
            raise ValueError(f'候选商品 {cid} 至少需要一条国内工厂供货报价')

        obs_map: dict[tuple[str, str], dict[str, Any]] = {}
        for obs in cand.get('market_observations') or []:
            key = (obs['market'].upper(), obs['platform'].lower())
            obs_map[key] = obs
        for mkt, plat_dict in (cand.get('market_prices') or {}).items():
            if isinstance(plat_dict, dict):
                for plat, val in plat_dict.items():
                    key = (mkt.upper(), plat.lower())
                    if isinstance(val, dict):
                        obs_map[key] = {'market': key[0], 'platform': key[1], **val}
                    else:
                        obs_map[key] = {'market': key[0], 'platform': key[1], 'retail_price_local': val}

        pairs_to_run: list[tuple[str, str, dict[str, Any] | None]] = []
        if obs_map and not sim_missing and not markets and not platforms:
            for (mkt, plat), obs in obs_map.items():
                pairs_to_run.append((mkt, plat, obs))
        else:
            for mkt in target_markets:
                for plat in target_platforms:
                    obs = obs_map.get((mkt, plat))
                    if obs is not None or sim_missing or not obs_map:
                        pairs_to_run.append((mkt, plat, obs))

        for sup_idx, sup in enumerate(suppliers, 1):
            sup_id = sup.get('id') or f'sup-{sup_idx}'
            sup_platform = (sup.get('platform') or '1688').lower()
            supplier_platforms_used.add(sup_platform)
            for mkt, plat, obs in pairs_to_run:
                res = evaluate_cross_border_case(
                    market=mkt,
                    platform=plat,
                    supplier_piece_price_cny=sup['piece_price_cny'],
                    weight_g=cand['weight_g'],
                    retail_price_local=(obs or {}).get('retail_price_local'),
                    price_confidence=(obs or {}).get('price_confidence'),
                    seller_price_includes_tax=bool((obs or {}).get('seller_price_includes_tax', False)),
                    product_name=cname,
                    dimensions_cm=_parse_dimensions(cand.get('dimensions_cm')),
                    pieces_per_selling_unit=int(cand.get('pieces_per_selling_unit', 1)),
                    selling_units_per_order=int(cand.get('selling_units_per_order', 1)),
                    batch_sets=int(cand.get('batch_sets') or batch_sets) if (cand.get('batch_sets') or batch_sets) else None,
                    moq_pieces=int(sup.get('moq_pieces', 1)),
                    supplier_platform=sup_platform,
                    supplier_province=sup.get('province'),
                    preferred_warehouse=sup.get('preferred_warehouse') or wh_pref,
                    explicit_batch_freight_cny=sup.get('batch_freight_cny') if sup.get('batch_freight_cny') not in (None, '') else None,
                    prep_and_pack_cny_per_order=cand.get('prep_and_pack_cny_per_order', prep_fee_cny),
                    ad_and_affiliate_rate=cand.get('ad_and_affiliate_rate'),
                    return_rate_override=cand.get('return_rate'),
                    fx_per_cny_override=fx_map.get(cards['markets'].get(mkt, {}).get('currency', ''), fx_map.get(mkt)),
                    category=cand.get('category', 'general'),
                    has_battery=bool(cand.get('has_battery', False)),
                    is_liquid_or_paste=bool(cand.get('is_liquid_or_paste', False)),
                    is_magnetic=bool(cand.get('is_magnetic', False)),
                    fragile=bool(cand.get('fragile', False)),
                    regulated_category=cand.get('regulated_category'),
                    target_net_margin=cand.get('target_net_margin', target_margin),
                    min_profit_cny=cand.get('min_profit_cny', min_profit_cny),
                    rate_cards=cards,
                )
                if not res.get('supported'):
                    blocked_notices.append({'candidate_id': cid, 'candidate_name': cname, **res})
                    continue
                evaluations.append({
                    'candidate_id': cid,
                    'candidate_name': cname,
                    'supplier_id': sup_id,
                    'supplier_name': sup.get('name') or sup_platform,
                    'supplier_platform': sup_platform,
                    'supplier_url': sup.get('url'),
                    'supplier_piece_price_cny': str(sup['piece_price_cny']),
                    'retail_url': (obs or {}).get('retail_url'),
                    'sales_note': (obs or {}).get('sales_note'),
                    **res,
                })

    verdict_rank = {
        'recommended_trial': 0,
        'conditional_trial': 1,
        'verify_variant_price': 2,
        'price_simulation': 3,
        'thin_margin_negotiate': 4,
        'reject_unprofitable': 5,
        'reject_bulky_or_loss': 6,
        'reject_prohibited_shipping': 7,
    }
    evaluations.sort(key=lambda r: (
        verdict_rank.get(r['verdict'], 9),
        -Decimal(r['steady_state']['profit_cny']),
        -Decimal(r['steady_state']['net_margin']),
        r['candidate_id'],
    ))

    winners = [r for r in evaluations if r['verdict'] in ('recommended_trial', 'conditional_trial')]
    expected_domestic = {'1688', 'baidu_b2b', 'yiwugo'}
    missing_domestic = sorted(expected_domestic - supplier_platforms_used)

    diag_summary = summarize_diagnostics(limit=60, since_minutes=diagnostics_minutes)

    return {
        'schema_version': 'quick-screen-report-v1',
        'source_file': str(Path(input_path).resolve()),
        'settings': {
            'target_net_margin': str(target_margin),
            'min_profit_cny': str(min_profit_cny),
            'preferred_warehouse': wh_pref,
            'simulate_missing_markets': sim_missing,
        },
        'coverage_audit': {
            'supplier_platforms_included': sorted(supplier_platforms_used),
            'supplier_platforms_missing': missing_domestic,
            'verified_variant_price_rows': sum(r['price_confidence'] == 'verified_variant' for r in evaluations),
            'unverified_range_price_rows': sum(r['price_confidence'] in ('unverified_range', 'unverified_listing') for r in evaluations),
            'simulated_target_price_rows': sum(r['price_confidence'] == 'simulated_target' for r in evaluations),
            'explicit_collection_notes': doc.get('collection_status') or [],
            'runtime_diagnostics': diag_summary,
        },
        'summary': {
            'total_evaluations': len(evaluations),
            'recommended_trials': sum(r['verdict'] == 'recommended_trial' for r in evaluations),
            'conditional_trials': sum(r['verdict'] == 'conditional_trial' for r in evaluations),
            'verify_variant_rows': sum(r['verdict'] == 'verify_variant_price' for r in evaluations),
            'simulated_pricing_rows': sum(r['verdict'] == 'price_simulation' for r in evaluations),
            'rejected_rows': sum(r['verdict'].startswith('reject_') for r in evaluations),
            'blocked_markets': len(blocked_notices),
        },
        'winners': winners,
        'evaluations': evaluations,
        'blocked_markets': blocked_notices,
        'onboarding_summary': cards['onboarding_summary'],
    }


CSV_COLUMNS = [
    'verdict_label', 'candidate_id', 'candidate_name', 'market', 'market_name', 'platform',
    'price_confidence_label', 'currency', 'retail_price_local', 'retail_price_cny', 'recommended_min_price_local',
    'supplier_platform', 'supplier_name', 'supplier_piece_price_cny', 'markup_over_goods',
    'warehouse_name', 'chargeable_weight_g', 'lightweight_badge',
    'landed_domestic_cny', 'cross_border_shipping_cny', 'tax_cny', 'platform_fee_steady_cny',
    'ad_and_affiliate_cny', 'return_and_cod_loss_cny', 'fx_spread_loss_cny',
    'steady_profit_cny', 'steady_net_margin_pct', 'waiver_profit_cny', 'waiver_net_margin_pct',
    'max_cpa_order_cny', 'breakeven_roas', 'max_supplier_piece_price_cny', 'trial_inventory_cash_cny',
    'formula_summary', 'loss_reasons', 'sales_note', 'retail_url', 'supplier_url', 'warnings',
]


def _flat_csv_row(row: dict[str, Any]) -> dict[str, Any]:
    cb = row['cost_breakdown_cny']
    st = row['steady_state']
    wv = row['new_seller_waiver']
    ft = row['formula_trace']
    return {
        'verdict_label': row['verdict_label'],
        'candidate_id': row['candidate_id'],
        'candidate_name': row['candidate_name'],
        'market': row['market'],
        'market_name': row['market_name'],
        'platform': row['platform'],
        'price_confidence_label': CONFIDENCE_LABELS.get(row['price_confidence'], row['price_confidence']),
        'currency': row['currency'],
        'retail_price_local': row['retail_price_local'],
        'retail_price_cny': row['retail_price_cny'],
        'recommended_min_price_local': row['recommended_min_price_local'],
        'supplier_platform': row['supplier_platform'],
        'supplier_name': row['supplier_name'],
        'supplier_piece_price_cny': row['supplier_piece_price_cny'],
        'markup_over_goods': row['markup_over_goods'] + 'x',
        'warehouse_name': row['warehouse']['name'],
        'chargeable_weight_g': row['parcel']['chargeable_weight_g'],
        'lightweight_badge': f"{row['parcel']['grade']}·{row['parcel']['badge']}",
        'landed_domestic_cny': cb['landed_domestic_per_set_cny'],
        'cross_border_shipping_cny': cb['cross_border_shipping_per_set_cny'],
        'tax_cny': cb['tax_per_set_cny'],
        'platform_fee_steady_cny': cb['platform_fee_steady_cny'],
        'ad_and_affiliate_cny': cb['ad_and_affiliate_cny'],
        'return_and_cod_loss_cny': cb['return_and_cod_loss_cny'],
        'fx_spread_loss_cny': cb['fx_spread_loss_cny'],
        'steady_profit_cny': st['profit_cny'],
        'steady_net_margin_pct': st['net_margin_pct'],
        'waiver_profit_cny': wv['profit_cny'],
        'waiver_net_margin_pct': wv['net_margin_pct'],
        'max_cpa_order_cny': st['max_cpa_order_cny'],
        'breakeven_roas': st['breakeven_roas'],
        'max_supplier_piece_price_cny': row['limits']['max_supplier_piece_price_cny'],
        'trial_inventory_cash_cny': row['batch']['trial_inventory_cash_cny'],
        'formula_summary': f"{ft['step1_net_payout_cny']} ｜ {ft['step2_hard_cost_cny']} ｜ {ft['step3_net_profit_cny']}",
        'loss_reasons': '；'.join(row.get('loss_reasons') or []),
        'sales_note': row.get('sales_note'),
        'retail_url': row.get('retail_url'),
        'supplier_url': row.get('supplier_url'),
        'warnings': '；'.join(row['parcel']['warnings']),
    }


def render_markdown_report(report: dict[str, Any]) -> str:
    s = report['summary']
    cov = report['coverage_audit']
    lines = [
        '# 东南亚跨境直邮选品 · 全链路核利与归因报告',
        '',
        f"- **总测算组合数**：`{s['total_evaluations']}` 条 ｜ **优先试卖**：`{s['recommended_trials']}` 条 ｜ **有条件试卖**：`{s['conditional_trials']}` 条 ｜ **待核变体价**：`{s['verify_variant_rows']}` 条 ｜ **仅反推达标价**：`{s['simulated_pricing_rows']}` 条 ｜ **亏损/高危淘汰**：`{s['rejected_rows']}` 条",
        f"- **目标门槛**：常态净利率 >= `{Decimal(report['settings']['target_net_margin'])*100:.0f}%` 且单套净利 >= `¥{report['settings']['min_profit_cny']}`（含国内运费 + ¥2代贴单包材 + 跨境藏价 + 进口税 + 平台2026全费率 + 广告达人预留 + COD退货损耗 + 2%提现汇损）",
        '',
        '## 一、 平台采集覆盖与异常情况清单（抓了哪些 / 哪些未走通）',
        '',
        f"- **已纳入核价的国内货源平台**：`{', '.join(cov['supplier_platforms_included']) or '无'}`",
    ]
    if cov['supplier_platforms_missing']:
        lines.append(
            f"- **⚠️ 尚未纳入比价的国内货源渠道**：`{', '.join(cov['supplier_platforms_missing'])}` —— 建议执行 `search-suppliers --keyword \"<品名>\"` 同时横扫 **1688 + 百度爱采购(搜好货/慧聪/工厂直供) + 义乌购**，找出全网最低出厂价与低起订货源后再做定案。"
        )
    lines.append(
        f"- **海外售价证据结构**：实测同规格变体价 `{cov['verified_variant_price_rows']}` 条 ｜ 挂牌价格区间(变体未核) `{cov['unverified_range_price_rows']}` 条 ｜ 缺海外实测价(仅反推达标售价) `{cov['simulated_target_price_rows']}` 条"
    )

    if cov.get('explicit_collection_notes'):
        lines.append('')
        for note in cov['explicit_collection_notes']:
            if isinstance(note, dict):
                lines.append(f"- **[{note.get('platform', '平台')}]** `{note.get('status', '')}`：{note.get('detail', '')}")
            else:
                lines.append(f"- {note}")

    diag = cov.get('runtime_diagnostics') or {}
    if diag.get('platforms'):
        lines.extend(['', '### 近期本机采集运行诊断记录（自动读取 `logs/agent-runs.jsonl`）', '', render_diagnostics_markdown(diag)])

    lines.extend([
        '',
        '## 二、 核算排名总表（按结论与常态人民币净利排序）',
        '',
        '| 结论 | 商品 | 站点·平台 | 售价可信度 | 轻小件评级 | 优选集运仓 | 拿货单价 | 海外售价(折¥) | 国内到仓+贴单 | 跨境藏价 | 税+平台费 | 广告+退货+汇损 | 常态净利(净利率) | 新店免佣净利 | 首批备货金 |',
        '| :--- | :--- | :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |',
    ])
    for r in report['evaluations']:
        cb = r['cost_breakdown_cny']
        st = r['steady_state']
        wv = r['new_seller_waiver']
        tax_pf = Decimal(cb['tax_per_set_cny']) + Decimal(cb['platform_fee_steady_cny'])
        ad_ret_fx = Decimal(cb['ad_and_affiliate_cny']) + Decimal(cb['return_and_cod_loss_cny']) + Decimal(cb['fx_spread_loss_cny'])
        conf_short = CONFIDENCE_LABELS.get(r['price_confidence'], r['price_confidence'])
        lines.append(
            f"| **{r['verdict_label']}** | {r['candidate_name']} (`{r['supplier_platform']}`) "
            f"| {r['market_name']} `{r['market']}` · `{r['platform']}` "
            f"| {conf_short} "
            f"| `{r['parcel']['grade']}` {r['parcel']['badge']} ({r['parcel']['chargeable_weight_g']}g) "
            f"| {r['warehouse']['name']} "
            f"| ¥{r['supplier_piece_price_cny']} "
            f"| {r['retail_price_local']} {r['currency']} (¥{r['retail_price_cny']}) "
            f"| ¥{cb['landed_domestic_per_set_cny']} "
            f"| ¥{cb['cross_border_shipping_per_set_cny']} "
            f"| ¥{tax_pf:.2f} "
            f"| ¥{ad_ret_fx:.2f} "
            f"| **¥{st['profit_cny']} ({st['net_margin_pct']})** "
            f"| ¥{wv['profit_cny']} ({wv['net_margin_pct']}) "
            f"| ¥{r['batch']['trial_inventory_cash_cny']} |"
        )

    lines.extend([
        '',
        '## 三、 逐款计算公式明细与为什么盈利/无利润深度拆解',
        '',
    ])
    # Group evaluations by candidate_id so every candidate gets clear formula + loss root-cause breakdown
    by_cand: dict[str, list[dict[str, Any]]] = {}
    for r in report['evaluations']:
        by_cand.setdefault(r['candidate_id'], []).append(r)

    for cid, rows in by_cand.items():
        cname = rows[0]['candidate_name']
        lines.append(f"### 商品：`{cname}` (`{cid}`)")
        # Pick observed rows first (up to 3), plus best simulated row if no observed rows exist
        observed_rows = [x for x in rows if x['price_source'] == 'observed_market_price']
        showcase = observed_rows[:4] if observed_rows else rows[:2]
        for r in showcase:
            ft = r['formula_trace']
            lines.append(
                f"- **[{r['market_name']} `{r['market']}` · `{r['platform']}` · {r['verdict_label']}]**（货源：`{r['supplier_platform']}` ¥{r['supplier_piece_price_cny']}/件，{CONFIDENCE_LABELS.get(r['price_confidence'])}）"
            )
            lines.append(f"  1. **收入回款计算**：{ft['step1_net_payout_cny']}")
            lines.append(f"  2. **履约硬成本计算**：{ft['step2_hard_cost_cny']}")
            lines.append(f"  3. **净利与达标门槛**：{ft['step3_net_profit_cny']}")
            if r.get('loss_reasons'):
                lines.append('  4. **亏损 / 暂缓备货核心原因**：')
                for reason in r['loss_reasons']:
                    lines.append(f"     - {reason}")
        lines.append('')

    if report['blocked_markets']:
        lines.extend(['## 四、 自动拦截站点提示', ''])
        for b in report['blocked_markets']:
            lines.append(f"- **{b['candidate_name']} · {b['market_name']} (`{b['market']}`)**：{b['reason']}")
        lines.append('')

    lines.extend([
        '## 五、 小资金/个人起步平台入驻备忘（2026最新口径）',
        '',
    ])
    for key in ('tiktok', 'shopee', 'lazada_reference'):
        info = report['onboarding_summary'].get(key)
        if info:
            lines.append(f"- **{info['display_name']}**：{info['license_note']}")

    lines.append('')
    return '\n'.join(lines)


def export_quick_screen(report: dict[str, Any], out_dir: Path) -> dict[str, Any]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    json_file(out_dir / 'quick-screen.json', report)
    csv_file(
        out_dir / 'quick-screen.csv',
        [_flat_csv_row(r) for r in report['evaluations']],
        CSV_COLUMNS,
        bom=True,
    )
    md = render_markdown_report(report)
    with atomic_text(out_dir / 'quick-screen.md') as handle:
        handle.write(md)
    diag = report['coverage_audit'].get('runtime_diagnostics') or {}
    json_file(out_dir / 'diagnostics.json', diag)
    with atomic_text(out_dir / 'diagnostics.md') as handle:
        handle.write('# 全链路运行诊断与平台连通性清单\n\n' + render_diagnostics_markdown(diag) + '\n')

    return {
        **report['summary'],
        'coverage_audit': {
            'supplier_platforms_included': report['coverage_audit']['supplier_platforms_included'],
            'supplier_platforms_missing': report['coverage_audit']['supplier_platforms_missing'],
            'verified_variant_price_rows': report['coverage_audit']['verified_variant_price_rows'],
            'unverified_range_price_rows': report['coverage_audit']['unverified_range_price_rows'],
            'simulated_target_price_rows': report['coverage_audit']['simulated_target_price_rows'],
        },
        'output': str(out_dir.resolve()),
        'markdown': str((out_dir / 'quick-screen.md').resolve()),
        'csv': str((out_dir / 'quick-screen.csv').resolve()),
        'json': str((out_dir / 'quick-screen.json').resolve()),
        'diagnostics_markdown': str((out_dir / 'diagnostics.md').resolve()),
        'diagnostics_json': str((out_dir / 'diagnostics.json').resolve()),
    }

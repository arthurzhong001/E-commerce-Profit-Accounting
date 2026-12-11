"""Five-country x two-platform profit scoring & '稳健副业档' gate evaluation."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from .db import (
    get_quote_spec_status,
    get_settings,
    load_quote_spec_verifications,
    replace_profit_snapshots,
    resolve_quote_weight_evidence,
    sales_calendar_date,
    with_collected_listing_sales,
)
from .fx import load_live_fx_map
from .importer import is_non_monthly_period, parse_sales_count
from .rates import detect_product_risks, evaluate_cross_border_case, load_rate_cards
from .spec_match import build_sku_spec_profile, evaluate_quote_match, parse_quote_metadata

CONFIDENCE_RANK = {
    'verified_variant': 4,
    'unverified_listing': 3,
    'unverified_range': 2,
    'simulated_target': 1,
}


def is_monthly_sales_stale(
    observed_at: Any,
    *,
    sales_window_end: Any = None,
    raw_json: Any = None,
    max_age_days: int = 30,
    as_of: datetime | None = None,
) -> tuple[bool, int | None, str | None]:
    """Return (is_stale, age_days, ref_timestamp) for a 30-day monthly sales observation."""
    ref_raw: Any = sales_window_end if sales_window_end not in (None, '') else None
    if not ref_raw:
        if isinstance(raw_json, dict):
            ref_raw = raw_json.get('sales_window_end') or raw_json.get('sales_as_of')
        elif isinstance(raw_json, str) and raw_json.strip():
            try:
                parsed = json.loads(raw_json)
                if isinstance(parsed, dict):
                    ref_raw = parsed.get('sales_window_end') or parsed.get('sales_as_of')
            except ValueError:
                pass
    ref_text = str(ref_raw or observed_at or '').strip()
    if not ref_text:
        return True, None, None
    try:
        dt_date = sales_calendar_date(ref_text)
    except ValueError:
        return True, None, ref_text
    now_date = sales_calendar_date(as_of or datetime.now(timezone.utc))
    age_days = (now_date - dt_date).days
    if dt_date > now_date:
        return True, age_days, ref_text
    if ref_raw and observed_at not in (None, ''):
        try:
            obs_date = sales_calendar_date(str(observed_at))
            if dt_date > obs_date:
                return True, age_days, ref_text
        except ValueError:
            pass
    return age_days > max(1, int(max_age_days)), age_days, ref_text


def is_price_observation_stale(
    price_observed_at: Any,
    *,
    max_age_days: int = 30,
    as_of: datetime | None = None,
) -> tuple[bool, int | None, str | None]:
    """Return (is_stale, age_days, ref_timestamp) for a retail price observation."""
    ref_text = str(price_observed_at or '').strip()
    if not ref_text:
        return True, None, None
    try:
        dt_date = sales_calendar_date(ref_text)
    except ValueError:
        return True, None, ref_text
    now_date = sales_calendar_date(as_of or datetime.now(timezone.utc))
    age_days = (now_date - dt_date).days
    if dt_date > now_date:
        return True, age_days, ref_text
    return age_days > max(1, int(max_age_days)), age_days, ref_text


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(Decimal(str(value)))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _pick_active_quote(
    quotes: list[sqlite3.Row],
    spec_profile: dict[str, Any] | None = None,
) -> tuple[sqlite3.Row | None, dict[str, Any] | None]:
    status_rank = {'matched': 0, 'unverified': 1, 'mismatch': 2}
    valid: list[tuple[int, int, float, sqlite3.Row, dict[str, Any] | None]] = []
    for q in quotes:
        price = _to_float(q['piece_price_cny'])
        if price is None or price <= 0:
            continue
        match = None
        rank = 1
        manual_sv = str(q['spec_verified_status'] or 'unverified') if 'spec_verified_status' in q.keys() else 'unverified'
        if spec_profile is not None:
            meta = parse_quote_metadata(q)
            match = evaluate_quote_match(
                spec_profile,
                meta['text'],
                quote_attrs=meta['attributes'],
                quote_supplier=meta['supplier'],
            )
            rank = status_rank.get(match['status'], 1)
        if manual_sv == 'confirmed_same':
            rank = -1
        elif manual_sv == 'mismatch':
            rank = 3
        valid.append((0 if q['is_selected'] else 1, rank, price, q, match))
    if not valid:
        return None, None
    valid.sort(key=lambda item: (item[0], item[1], item[2], int(item[3]['id'])))
    return valid[0][3], valid[0][4]


def _browser_quote_evidence(quote: sqlite3.Row) -> dict[str, Any] | None:
    if not str(quote['external_key']).startswith('browser:'):
        return None
    try:
        evidence = json.loads(quote['raw_json'] or '{}')
    except (ValueError, TypeError):
        return {}
    return evidence if isinstance(evidence, dict) else {}


def _quote_scope_warning(evidence: dict[str, Any] | None, purchase_pieces: int) -> str | None:
    if evidence is None:
        return None
    if evidence.get('promotion'):
        return '当前采购报价含促销，常态货价待核'
    quantity = evidence.get('quote_quantity')
    if type(quantity) is not int or quantity <= 0:
        return '当前浏览器报价缺少可核数量，请重新核价'
    if quantity != purchase_pieces:
        return f'采购价仅核实 {quantity} 件，当前测款需 {purchase_pieces} 件，请按测款数量重新核价'
    return None


def _pick_best_listing(listings: list[dict[str, Any]], expected_currency: str | None = None) -> dict[str, Any] | None:
    if not listings:
        return None

    def rank_key(row: dict[str, Any]) -> tuple[int, int, int, int, int, str]:
        conf_str = str(row['price_confidence'] or '')
        has_price = 1 if (
            row['price_local'] is not None
            and str(row['price_local']).strip()
            and conf_str != 'simulated_target'
        ) else 0
        row_cur = str(row['currency'] or '').strip().upper()
        cur_ok = 1 if (not expected_currency or not row_cur or row_cur == expected_currency.upper()) else 0
        primary = 1 if row['is_primary'] else 0
        conf = CONFIDENCE_RANK.get(conf_str, 0)
        return (cur_ok, has_price, primary, int(row['source'] != 'apify_reverse'), conf, str(row['observed_at'] or ''))

    return max(listings, key=rank_key)


def sku_risk_reason(sku: Any, listing_title: str | None = None) -> str | None:
    """Apply the same product policy even when a SKU has no quote or weight."""
    fields = dict(sku)
    title = ' / '.join(filter(None, (fields.get('name_zh'), fields.get('name_en'), listing_title)))
    return detect_product_risks(
        title, fields.get('category') or 'general', has_battery=bool(fields.get('has_battery')),
        is_liquid_or_paste=bool(fields.get('is_liquid_or_paste')), is_magnetic=bool(fields.get('is_magnetic')),
        regulated_category=fields.get('regulated_category'),
    )['screening_block']


def listing_sales_evidence(
    listing: Any, max_age_days: int,
) -> tuple[int | None, bool, int | None, str | None]:
    if listing is None or listing['monthly_sales'] is None or is_non_monthly_period(listing['sales_period']):
        return None, False, None, None
    sales_stale, sales_age_days, sales_observed_at = is_monthly_sales_stale(
        listing['sales_observed_at'] if 'sales_observed_at' in listing.keys() else listing['observed_at'],
        sales_window_end=listing['sales_window_end'] if 'sales_window_end' in listing.keys() else None,
        raw_json=listing['raw_json'], max_age_days=max_age_days,
    )
    return listing['monthly_sales'], sales_stale, sales_age_days, sales_observed_at


def get_demand_status(monthly_sales: int | None, cumulative_sales: int | None, settings: dict[str, Any], *, stale: bool) -> str:
    if monthly_sales is not None:
        if monthly_sales < int(settings['min_monthly_sales']):
            return 'low_demand'
        if monthly_sales > int(settings['max_monthly_sales']):
            return 'red_ocean'
        return 'stale_monthly' if stale else 'pass'
    if not cumulative_sales or cumulative_sales < 0:
        return 'no_sales'
    return 'low_demand' if cumulative_sales < int(settings.get('min_cumulative_sales', 300)) else 'cumulative_ok'


def _apply_demand_verdict(result: dict[str, Any], demand: str) -> None:
    if result['price_source'] != 'observed_market_price' or result['verdict'] not in (
        'recommended_trial', 'conditional_trial', 'verify_variant_price', 'verify_supplier_quote',
    ):
        return
    if demand in ('no_sales', 'low_demand'):
        result['verdict'], result['verdict_label'] = 'low_demand_reject', '无销量/销量不足，已剔除'
    elif demand == 'red_ocean':
        result['verdict'], result['verdict_label'] = 'high_demand_reject', '月销超过筛选上限'


def _evaluate_gates_and_score(
    result: dict[str, Any],
    *,
    weight_g: float,
    monthly_sales: int | None,
    settings: dict[str, Any],
    sales_raw: str | None = None,
    comparable_only: bool = False,
    quote_scope_warning: str | None = None,
    currency_warning: str | None = None,
    spec_mismatch_warning: str | None = None,
    spec_advisory_warning: str | None = None,
    spec_match_status: str = 'unverified',
    sales_stale: bool = False,
    sales_age_days: int | None = None,
    sales_observed_at: str | None = None,
    sales_freshness_days: int = 30,
) -> tuple[bool, float, dict[str, Any]]:
    min_w = float(settings['min_weight_g'])
    max_w = float(settings['max_weight_g'])
    max_cash = float(Decimal(str(settings['max_trial_cash_cny'])))
    min_sales = int(settings['min_monthly_sales'])
    max_sales = int(settings['max_monthly_sales'])
    min_cum_sales = int(settings.get('min_cumulative_sales', 300))

    price_source = result['price_source']
    price_conf = result['price_confidence']
    steady = result['steady_state']
    profit_cny = _to_float(steady['profit_cny']) or 0.0
    net_margin = _to_float(steady['net_margin']) or 0.0
    trial_cash = _to_float(result['batch']['trial_inventory_cash_cny']) or 0.0

    screening_block = (result.get('parcel') or {}).get('screening_block')
    safety_ok = result['verdict'] not in ('reject_prohibited_shipping', 'reject_sourcing_risk')
    weight_ok = min_w <= weight_g <= max_w
    profit_ok = (
        price_source == 'observed_market_price'
        and price_conf != 'unverified_range'
        and bool(steady['meets_target'])
        and not comparable_only
        and quote_scope_warning is None
        and currency_warning is None
        and spec_mismatch_warning is None
    )
    capital_ok = trial_cash <= max_cash

    raw_sales_count = parse_sales_count(sales_raw) if sales_raw not in (None, '') else None
    demand_status = get_demand_status(monthly_sales, raw_sales_count, settings, stale=sales_stale)

    strict_cap = bool(settings.get('strict_capital_gate', False))
    side_hustle_pass = (
        safety_ok
        and weight_ok
        and profit_ok
        and (capital_ok or not strict_cap)
        and demand_status in ('pass', 'cumulative_ok', 'stale_monthly')
    )

    gate_reasons: list[str] = []
    if not safety_ok:
        gate_reasons.append(screening_block or '采购合规门槛未通过')
    if not weight_ok:
        gate_reasons.append(f'计费克重 {weight_g:g}g 超出轻小件甜区 ({min_w:g}~{max_w:g}g)')
    if currency_warning:
        gate_reasons.append(currency_warning)
    if price_source != 'observed_market_price':
        gate_reasons.append('缺海外实测价（当前仅反推模拟）')
    elif not steady['meets_target']:
        gate_reasons.append(
            f"常态未达标（净利 ¥{profit_cny:.2f} / 净利率 {net_margin * 100:.1f}%）"
        )
    if not capital_ok:
        if strict_cap:
            gate_reasons.append(f'首批库存资金 ¥{trial_cash:.2f} 超出上限 ¥{max_cash:.0f}')
        else:
            gate_reasons.append(f'首批库存资金 ¥{trial_cash:.2f} 高于参考线 ¥{max_cash:.0f}（弱约束提示，不阻断通过）')
    if demand_status == 'no_sales':
        gate_reasons.append('无销量数据或销量为 0（不考虑，已剔除达标资格）')
    elif demand_status == 'low_demand':
        if monthly_sales is not None:
            gate_reasons.append(f'月销 {monthly_sales} 件低于下限 {min_sales}')
        else:
            gate_reasons.append(f'累计/原始销量 {raw_sales_count} 件低于下限 {min_cum_sales} 件（已剔除达标资格）')
    elif demand_status == 'red_ocean':
        gate_reasons.append(f'月销 {monthly_sales} 件超过筛选上限 {max_sales} 件')
    elif demand_status == 'cumulative_ok':
        gate_reasons.append(f'累计/原始销量 {raw_sales_count} 件达到初筛门槛（≥ {min_cum_sales}），拿样前仍须核实近 30 天真实月销')
    elif demand_status == 'stale_monthly':
        if sales_age_days is not None and (sales_age_days < 0 or sales_age_days <= sales_freshness_days):
            gate_reasons.append(f'月销 {monthly_sales} 件统计截止日晚于观测日/当前日期，拿样前需重核近 30 天真实月销')
        elif sales_age_days is not None:
            gate_reasons.append(
                f'月销 {monthly_sales} 件观测已过 {sales_age_days} 天（超过 {sales_freshness_days} 天统计窗口），拿样前需重核近 30 天真实月销'
            )
        else:
            gate_reasons.append(f'月销 {monthly_sales} 件缺少有效观测/截止日期，拿样前需重核近 30 天真实月销')
    if price_conf in ('unverified_listing', 'unverified_range'):
        gate_reasons.append('海外挂牌价未绑定具体同规格变体')
    if comparable_only:
        gate_reasons.append('反查结果仅供比价，核对同规格并录入实测价后再判断是否达标')
    if quote_scope_warning:
        gate_reasons.append(quote_scope_warning)
    if spec_mismatch_warning:
        gate_reasons.append(spec_mismatch_warning)
    elif spec_advisory_warning:
        gate_reasons.append(spec_advisory_warning)

    gate_flags = {
        'safety_ok': safety_ok,
        'screening_block': screening_block,
        'weight_ok': weight_ok,
        'profit_ok': profit_ok,
        'quote_scope_warning': quote_scope_warning,
        'capital_ok': capital_ok,
        'strict_capital_gate': strict_cap,
        'demand_status': demand_status,
        'monthly_sales': monthly_sales,
        'sales_raw_count': raw_sales_count,
        'sales_stale': bool(sales_stale),
        'sales_age_days': sales_age_days,
        'sales_observed_at': sales_observed_at,
        'sales_freshness_days': sales_freshness_days,
        'price_confidence': price_conf,
        'needs_sales_check': demand_status != 'pass',
        'needs_variant_verify': price_conf != 'verified_variant',
        'spec_match_status': spec_match_status,
        'needs_spec_verify': spec_match_status != 'matched',
        'reasons': gate_reasons,
    }

    if not safety_ok:
        score = 0.0
    elif price_source != 'observed_market_price':
        score = (6.0 if weight_ok else 2.0) + (6.0 if capital_ok else 2.0)
    else:
        margin_pts = max(0.0, min(30.0, (net_margin / 0.30) * 30.0)) if net_margin > 0 else 0.0
        profit_pts = max(0.0, min(25.0, (profit_cny / 20.0) * 25.0)) if profit_cny > 0 else 0.0
        cap_pts = 15.0 if capital_ok else max(0.0, 15.0 * (max_cash / max(trial_cash, 1.0)))
        wt_pts = 10.0 if weight_ok else (4.0 if weight_g <= max_w * 1.5 else 0.0)
        demand_pts = {
            'pass': 12.0,
            'cumulative_ok': 6.0,
            'stale_monthly': 6.0,
            'red_ocean': 2.0,
            'low_demand': 0.0,
            'no_sales': 0.0,
        }[demand_status]
        conf_pts = {'verified_variant': 8.0, 'unverified_listing': 4.0, 'unverified_range': 2.0}.get(price_conf, 0.0)
        score = margin_pts + profit_pts + cap_pts + wt_pts + demand_pts + conf_pts
        if profit_cny <= 0:
            score = min(score, 15.0)
        elif not profit_ok:
            score = min(score, 55.0)
        if demand_status == 'no_sales':
            score = min(score, 25.0)
        elif demand_status == 'low_demand':
            score = min(score, 40.0)

    return side_hustle_pass, round(max(0.0, min(100.0, score)), 1), gate_flags


def score_sku(
    conn: sqlite3.Connection,
    sku_id: int,
    *,
    rate_cards: dict[str, Any] | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Recompute 5-country x 2-platform profit snapshots and update SKU summary."""
    sku = conn.execute('SELECT * FROM skus WHERE id = ?', (sku_id,)).fetchone()
    if sku is None:
        raise ValueError(f'未找到 SKU id={sku_id}')

    settings = get_settings(conn)
    all_listings = with_collected_listing_sales([
        dict(row) for row in conn.execute('SELECT * FROM market_listings WHERE sku_id = ? ORDER BY id', (sku_id,))
    ])
    spec_profile = build_sku_spec_profile(sku, all_listings)
    quotes = conn.execute('SELECT * FROM supplier_quotes WHERE sku_id = ?', (sku_id,)).fetchall()
    active_quote, active_spec_match = _pick_active_quote(quotes, spec_profile)
    if active_quote is None:
        summary = {
            'best_market': None,
            'best_platform': None,
            'best_profit_cny': None,
            'best_net_margin': None,
            'best_verdict': 'needs_supplier',
            'best_score': 0.0,
        }
        replace_profit_snapshots(conn, sku_id, [], summary, commit=commit)
        return {'sku_id': sku_id, 'snapshots': 0, **summary}

    has_other_confirmed_w = any(
        'weight_status' in q.keys()
        and str(q['weight_status'] or '').strip().lower() == 'confirmed'
        and int(q['id']) != int(active_quote['id'])
        for q in quotes
    )
    weight_ev = resolve_quote_weight_evidence(sku, active_quote, has_other_confirmed_quote=has_other_confirmed_w)
    weight_g = weight_ev['weight_g']
    if weight_g is None or float(weight_g) <= 0:
        summary = {
            'best_market': None,
            'best_platform': None,
            'best_profit_cny': None,
            'best_net_margin': None,
            'best_verdict': 'missing_weight',
            'best_score': 0.0,
        }
        replace_profit_snapshots(conn, sku_id, [], summary, commit=commit)
        return {'sku_id': sku_id, 'snapshots': 0, **summary}

    cards = rate_cards or load_rate_cards()
    dims = weight_ev['dimensions_cm']
    batch_sets = int(sku['batch_sets']) if sku['batch_sets'] else int(settings['batch_sets'])
    quote_evidence = _browser_quote_evidence(active_quote)
    manual_sv = (
        str(active_quote['spec_verified_status'] or 'unverified')
        if 'spec_verified_status' in active_quote.keys()
        else 'unverified'
    )
    spec_match_status = (active_spec_match or {}).get('status') or 'unverified'
    spec_mismatch_warning = (
        ('；'.join(active_spec_match['reasons']) or '国内货源材质/结构与海外商品不一致')
        if active_spec_match and spec_match_status == 'mismatch' else None
    )
    has_explicit_spec = bool(
        spec_profile.get('explicit_material')
        or spec_profile.get('explicit_structure')
        or spec_profile.get('explicit_size')
    )
    spec_advisory_warning = (
        '；'.join(active_spec_match['reasons'])
        if active_spec_match and spec_match_status == 'unverified' and has_explicit_spec and active_spec_match.get('reasons')
        else None
    )
    active_quote_dict = dict(active_quote)
    active_quote_dict['spec_verifications'] = load_quote_spec_verifications(
        conn, [int(active_quote['id'])],
    ).get(int(active_quote['id']), [])
    base_spec_match_status = spec_match_status
    base_spec_mismatch_warning = spec_mismatch_warning
    base_spec_advisory_warning = spec_advisory_warning

    grouped_listings: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in all_listings:
        key = (str(row['market']).upper(), str(row['platform']).lower())
        grouped_listings.setdefault(key, []).append(row)

    live_fx = load_live_fx_map()
    snapshots: list[dict[str, Any]] = []
    overweight = False
    for market in settings['markets']:
        m_code = str(market).upper()
        m_cfg = (cards.get('markets') or {}).get(m_code) or {}
        expected_cur = m_cfg.get('currency')
        fx_override = live_fx.get(expected_cur) if expected_cur else None
        for platform in settings['platforms']:
            p_code = str(platform).lower()
            best_listing = _pick_best_listing(grouped_listings.get((m_code, p_code), []), expected_currency=expected_cur)
            risk_context = ' / '.join(filter(None, (sku['name_en'], best_listing['title'] if best_listing else None)))
            currency_warning = None
            retail_price_arg = None
            price_conf_arg = None
            if best_listing is not None:
                row_cur = str(best_listing['currency'] or '').strip().upper()
                if expected_cur and row_cur and row_cur != expected_cur:
                    currency_warning = f'海外观测币种 ({row_cur}) 与 {m_code} 站点本币 ({expected_cur}) 不符，未采用该售价'
                elif str(best_listing['price_confidence'] or '') != 'simulated_target':
                    retail_price_arg = best_listing['price_local']
                    price_conf_arg = best_listing['price_confidence']
            try:
                res = evaluate_cross_border_case(
                    market=m_code,
                    platform=p_code,
                    product_name=sku['name_zh'],
                    risk_context=risk_context,
                    supplier_piece_price_cny=active_quote['piece_price_cny'],
                    weight_g=float(weight_g),
                    dimensions_cm=dims,
                    pieces_per_selling_unit=int(sku['pieces_per_selling_unit'] or 1),
                    selling_units_per_order=int(sku['selling_units_per_order'] or 1),
                    moq_pieces=int(active_quote['moq_pieces'] or 1),
                    batch_sets=batch_sets,
                    supplier_platform=active_quote['platform'] or '1688',
                    supplier_province=active_quote['province'],
                    explicit_batch_freight_cny=active_quote['batch_freight_cny'],
                    explicit_freight_warehouse_id=active_quote['freight_warehouse_id'] if 'freight_warehouse_id' in active_quote.keys() else None,
                    explicit_freight_status=active_quote['freight_status'] if 'freight_status' in active_quote.keys() else None,
                    explicit_freight_quantity=active_quote['freight_quantity'] if 'freight_quantity' in active_quote.keys() else None,
                    retail_price_local=retail_price_arg,
                    price_confidence=price_conf_arg,
                    fx_per_cny_override=fx_override,
                    category=sku['category'] or 'general',
                    has_battery=bool(sku['has_battery']),
                    is_liquid_or_paste=bool(sku['is_liquid_or_paste']),
                    is_magnetic=bool(sku['is_magnetic']),
                    fragile=bool(sku['fragile']),
                    regulated_category=sku['regulated_category'],
                    target_net_margin=settings['target_net_margin'],
                    min_profit_cny=settings['min_profit_cny'],
                    max_trial_cash_cny=settings['max_trial_cash_cny'],
                    rate_cards=cards,
                )
            except ValueError as exc:
                currency_warning = str(exc)
                res = evaluate_cross_border_case(
                    market=m_code,
                    platform=p_code,
                    product_name=sku['name_zh'],
                    risk_context=risk_context,
                    supplier_piece_price_cny=active_quote['piece_price_cny'],
                    weight_g=float(weight_g),
                    dimensions_cm=dims,
                    pieces_per_selling_unit=int(sku['pieces_per_selling_unit'] or 1),
                    selling_units_per_order=int(sku['selling_units_per_order'] or 1),
                    moq_pieces=int(active_quote['moq_pieces'] or 1),
                    batch_sets=batch_sets,
                    supplier_platform=active_quote['platform'] or '1688',
                    supplier_province=active_quote['province'],
                    explicit_batch_freight_cny=active_quote['batch_freight_cny'],
                    explicit_freight_warehouse_id=active_quote['freight_warehouse_id'] if 'freight_warehouse_id' in active_quote.keys() else None,
                    explicit_freight_status=active_quote['freight_status'] if 'freight_status' in active_quote.keys() else None,
                    explicit_freight_quantity=active_quote['freight_quantity'] if 'freight_quantity' in active_quote.keys() else None,
                    retail_price_local=None,
                    price_confidence='simulated_target',
                    fx_per_cny_override=fx_override,
                    category=sku['category'] or 'general',
                    has_battery=bool(sku['has_battery']),
                    is_liquid_or_paste=bool(sku['is_liquid_or_paste']),
                    is_magnetic=bool(sku['is_magnetic']),
                    fragile=bool(sku['fragile']),
                    regulated_category=sku['regulated_category'],
                    target_net_margin=settings['target_net_margin'],
                    min_profit_cny=settings['min_profit_cny'],
                    max_trial_cash_cny=settings['max_trial_cash_cny'],
                    rate_cards=cards,
                )
            if not res.get('supported'):
                overweight |= res.get('verdict') == 'reject_overweight'
                continue

            sales_freshness_days = max(1, int(settings.get('sales_freshness_days', 30)))
            monthly_sales, sales_stale, sales_age_days, sales_observed_at = listing_sales_evidence(
                best_listing, sales_freshness_days,
            )
            quote_scope_warning = _quote_scope_warning(quote_evidence, res['batch']['purchase_pieces'])
            if quote_scope_warning and res['verdict'] in ('recommended_trial', 'conditional_trial'):
                res['verdict'] = 'verify_supplier_quote'
                res['verdict_label'] = '待核采购价'
            ch_sv_status, valid_confirmed_sv, stale_sv, ch_sv_note = get_quote_spec_status(
                sku, active_quote_dict, best_listing,
            )
            ch_spec_match_status = base_spec_match_status
            ch_spec_mismatch = None if valid_confirmed_sv else base_spec_mismatch_warning
            ch_spec_advisory = None if valid_confirmed_sv else base_spec_advisory_warning
            if ch_sv_status == 'mismatch':
                ch_spec_match_status = 'mismatch'
                ch_spec_mismatch = ch_sv_note or '人工核验已标记该货源与目标规格不符'
                ch_spec_advisory = None
            elif stale_sv and not ch_spec_mismatch:
                ch_spec_advisory = '目标或货源规格已变更，旧的同款确认已失效，需重新核验'
            if ch_spec_mismatch and res['verdict'] in (
                'recommended_trial', 'conditional_trial', 'verify_variant_price',
            ):
                res['verdict'] = 'verify_supplier_quote'
                res['verdict_label'] = '材质/规格不符，待重寻货源'
            chargeable_g = float(res['parcel'].get('order_chargeable_weight_g', res['parcel']['chargeable_weight_g']))
            sh_pass, sh_score, gate_flags = _evaluate_gates_and_score(
                res,
                weight_g=chargeable_g,
                monthly_sales=monthly_sales,
                settings=settings,
                sales_raw=best_listing['sales_raw'] if best_listing is not None else None,
                comparable_only=best_listing is not None and best_listing['source'] == 'apify_reverse',
                quote_scope_warning=quote_scope_warning,
                currency_warning=currency_warning,
                spec_mismatch_warning=ch_spec_mismatch,
                spec_advisory_warning=ch_spec_advisory,
                spec_match_status=ch_spec_match_status,
                sales_stale=sales_stale,
                sales_age_days=sales_age_days,
                sales_observed_at=sales_observed_at,
                sales_freshness_days=sales_freshness_days,
            )
            if best_listing is not None and 'sales_evidence_listing_id' in best_listing:
                gate_flags['sales_evidence_listing_id'] = best_listing['sales_evidence_listing_id']
                gate_flags['sales_evidence_source'] = best_listing['sales_evidence_source']
            gate_flags['spec_verified_status'] = 'confirmed_same' if valid_confirmed_sv else ('stale' if stale_sv else ch_sv_status)
            gate_flags['weight_status'] = weight_ev['weight_status']
            gate_flags['weight_stale'] = bool(weight_ev['weight_stale'])
            gate_flags['weight_bound_quote_id'] = weight_ev['bound_quote_id']
            if weight_ev['weight_stale'] and weight_ev['status_reason']:
                gate_flags['reasons'].append(weight_ev['status_reason'])
            price_freshness_days = max(1, int(settings.get('price_freshness_days', 30)))
            if best_listing is not None and best_listing['price_local'] not in (None, ''):
                bl_keys = best_listing.keys()
                price_ts = (
                    best_listing['price_observed_at']
                    if 'price_observed_at' in bl_keys
                    else best_listing['observed_at']
                )
                p_stale, p_age, p_ref = is_price_observation_stale(price_ts, max_age_days=price_freshness_days)
                gate_flags['price_stale'] = p_stale
                gate_flags['price_age_days'] = p_age
                gate_flags['price_observed_at'] = p_ref
                gate_flags['price_freshness_days'] = price_freshness_days
                if p_stale:
                    if p_age is None:
                        gate_flags['reasons'].append('售价缺少有效观测日期，拿样前需复核当前售价')
                    elif p_age < 0:
                        gate_flags['reasons'].append('售价观测日期晚于当前日期，拿样前需复核当前售价')
                    else:
                        gate_flags['reasons'].append(
                            f'售价观测已过 {p_age} 天（超 {price_freshness_days} 天窗口），拿样前需复核当前售价'
                        )
            if res.get('warehouse', {}).get('freight_fallback_reason'):
                gate_flags['reasons'].append(res['warehouse']['freight_fallback_reason'])
            if dims is None and chargeable_g >= 200:
                gate_flags['reasons'].append('缺包装尺寸，当前按估重试算，待核体积重（包装体积 > 1,800 cm³ 将超 300g 计费重门槛）')
            _apply_demand_verdict(res, gate_flags['demand_status'])
            snapshots.append({
                'market': m_code,
                'platform': p_code,
                'supplier_quote_id': int(active_quote['id']),
                'market_listing_id': int(best_listing['id']) if best_listing else None,
                'price_source': res['price_source'],
                'price_confidence': res['price_confidence'],
                'retail_price_local': res['retail_price_local'],
                'recommended_min_price_local': res['recommended_min_price_local'],
                'steady_profit_cny': _to_float(res['steady_state']['profit_cny']),
                'steady_net_margin': _to_float(res['steady_state']['net_margin']),
                'waiver_profit_cny': _to_float(res['new_seller_waiver']['profit_cny']),
                'trial_inventory_cash_cny': _to_float(res['batch']['trial_inventory_cash_cny']),
                'max_piece_price_cny': _to_float(res['limits']['max_supplier_piece_price_cny']),
                'verdict': res['verdict'],
                'verdict_label': res['verdict_label'],
                'side_hustle_pass': sh_pass,
                'side_hustle_score': sh_score,
                'gate_flags': gate_flags,
                'result': res,
            })

    if snapshots:
        from .pipeline import select_display_snapshot

        best = select_display_snapshot(
            dict(sku), snapshots, {int(active_quote['id']): active_quote_dict},
            {int(row['id']): dict(row) for row in all_listings}, settings,
            {int(q['id']) for q in quotes if q['weight_status'] == 'confirmed'},
        )
        summary = {
            'best_market': best['market'],
            'best_platform': best['platform'],
            'best_profit_cny': best['steady_profit_cny'],
            'best_net_margin': best['steady_net_margin'],
            'best_verdict': best['verdict'],
            'best_score': best['side_hustle_score'],
        }
    else:
        summary = {
            'best_market': None,
            'best_platform': None,
            'best_profit_cny': None,
            'best_net_margin': None,
            'best_verdict': 'reject_overweight' if overweight else 'no_supported_channel',
            'best_score': 0.0,
        }

    replace_profit_snapshots(conn, sku_id, snapshots, summary, commit=commit)
    return {'sku_id': sku_id, 'snapshots': len(snapshots), **summary}


def rescore_all(
    conn: sqlite3.Connection, *, rate_cards: dict[str, Any] | None = None, commit: bool = True,
) -> dict[str, Any]:
    """Recompute profit snapshots for every SKU in the database."""
    cards = rate_cards or load_rate_cards()
    ids = [int(r['id']) for r in conn.execute('SELECT id FROM skus ORDER BY id ASC').fetchall()]
    pass_count = 0
    for sid in ids:
        score_sku(conn, sid, rate_cards=cards, commit=commit)
        has_pass = conn.execute(
            'SELECT 1 FROM profit_snapshots WHERE sku_id = ? AND side_hustle_pass = 1 LIMIT 1',
            (sid,),
        ).fetchone()
        if has_pass:
            pass_count += 1
    return {'rescored_skus': len(ids), 'skus_with_pass_channel': pass_count}


def evaluate_single_simulation(
    payload: dict[str, Any],
    settings: dict[str, Any],
    *,
    rate_cards: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Stateless single-channel profit + 6-gate simulation for live workbench tuning."""
    cards = rate_cards or load_rate_cards()
    market = str(payload.get('market') or 'SG').strip().upper()
    platform = str(payload.get('platform') or 'shopee').strip().lower()
    if payload.get('weight_g') in (None, '') or payload.get('supplier_piece_price_cny') in (None, ''):
        raise ValueError('试算需要有效的克重 (weight_g) 与国内单价 (supplier_piece_price_cny)')
    weight_g = float(payload['weight_g'])
    if weight_g <= 0:
        raise ValueError('weight_g 必须大于 0')
    pieces = int(payload.get('pieces_per_selling_unit') or 1)
    units_per_order = int(payload.get('selling_units_per_order') or 1)
    moq = int(payload.get('moq_pieces') or 1)
    batch_sets = int(payload.get('batch_sets') or settings['batch_sets'])
    if pieces < 1 or units_per_order < 1 or moq < 1 or batch_sets < 1:
        raise ValueError('每套件数、每单套数、起订量与测款套数均须 >= 1')
    retail_raw = payload.get('retail_price_local')
    retail_val = None if retail_raw in (None, '') else str(retail_raw).strip()
    expected_cur = ((cards.get('markets') or {}).get(market) or {}).get('currency')
    fx_override = load_live_fx_map().get(expected_cur) if expected_cur else None

    exp_bf_raw = payload.get('explicit_batch_freight_cny')
    exp_bf = None if exp_bf_raw in (None, '') else exp_bf_raw
    exp_wh = payload.get('explicit_freight_warehouse_id') or payload.get('freight_warehouse_id') or None
    exp_fs = payload.get('explicit_freight_status') or payload.get('freight_status') or None
    raw_fq = (
        payload.get('explicit_freight_quantity')
        if 'explicit_freight_quantity' in payload
        else payload.get('freight_quantity')
    )
    exp_fq = int(raw_fq) if raw_fq not in (None, '') else None
    if exp_fq is not None and exp_fq < 1:
        raise ValueError('explicit_freight_quantity 必须 >= 1')
    pref_wh = str(payload.get('preferred_warehouse') or 'auto').strip().lower() or 'auto'

    res = evaluate_cross_border_case(
        market=market,
        platform=platform,
        product_name=str(payload.get('product_name') or '试算商品'),
        supplier_piece_price_cny=str(payload['supplier_piece_price_cny']),
        weight_g=weight_g,
        dimensions_cm=payload.get('dimensions_cm'),
        pieces_per_selling_unit=pieces,
        selling_units_per_order=units_per_order,
        moq_pieces=moq,
        batch_sets=batch_sets,
        supplier_platform=str(payload.get('supplier_platform') or '1688'),
        supplier_province=payload.get('supplier_province'),
        preferred_warehouse=pref_wh,
        explicit_batch_freight_cny=exp_bf,
        explicit_freight_warehouse_id=exp_wh,
        explicit_freight_status=exp_fs,
        explicit_freight_quantity=exp_fq,
        retail_price_local=retail_val,
        price_confidence=payload.get('price_confidence') or ('verified_variant' if retail_val else None),
        fx_per_cny_override=fx_override,
        category=str(payload.get('category') or 'general'),
        has_battery=bool(payload.get('has_battery')),
        is_liquid_or_paste=bool(payload.get('is_liquid_or_paste')),
        is_magnetic=bool(payload.get('is_magnetic')),
        fragile=bool(payload.get('fragile')),
        regulated_category=payload.get('regulated_category'),
        target_net_margin=settings['target_net_margin'],
        min_profit_cny=settings['min_profit_cny'],
        max_trial_cash_cny=settings['max_trial_cash_cny'],
        rate_cards=cards,
    )
    if not res.get('supported'):
        return {'supported': False, 'result': res, 'side_hustle_pass': False, 'side_hustle_score': 0.0, 'gate_flags': {}}

    raw_sales = payload.get('monthly_sales')
    monthly_sales = parse_sales_count(raw_sales) if raw_sales not in (None, '') else None
    sales_freshness_days = max(1, int(settings.get('sales_freshness_days', 30)))
    sales_stale = False
    sales_age_days: int | None = None
    sales_observed_at: str | None = None
    sim_sales_obs = (
        payload.get('sales_observed_at')
        if payload.get('sales_observed_at') not in (None, '')
        else payload.get('observed_at')
    )
    sim_sales_cutoff = payload.get('sales_window_end') or payload.get('sales_as_of')
    if monthly_sales is not None and (
        sim_sales_obs not in (None, '') or sim_sales_cutoff not in (None, '')
    ):
        sales_stale, sales_age_days, sales_observed_at = is_monthly_sales_stale(
            sim_sales_obs,
            sales_window_end=sim_sales_cutoff,
            raw_json={'sales_window_end': sim_sales_cutoff} if sim_sales_cutoff else None,
            max_age_days=sales_freshness_days,
        )
    chargeable_g = float(res['parcel'].get('order_chargeable_weight_g', res['parcel']['chargeable_weight_g']))
    sh_pass, sh_score, gate_flags = _evaluate_gates_and_score(
        res,
        weight_g=chargeable_g,
        monthly_sales=monthly_sales,
        settings=settings,
        sales_raw=payload.get('sales_raw'),
        sales_stale=sales_stale,
        sales_age_days=sales_age_days,
        sales_observed_at=sales_observed_at,
        sales_freshness_days=sales_freshness_days,
    )
    if res.get('warehouse', {}).get('freight_fallback_reason'):
        gate_flags['reasons'].append(res['warehouse']['freight_fallback_reason'])
    _apply_demand_verdict(res, gate_flags['demand_status'])
    if not payload.get('dimensions_cm') and chargeable_g >= 200:
        gate_flags['reasons'].append('缺包装尺寸，当前按估重试算，待核体积重（包装体积 > 1,800 cm³ 将超 300g 计费重门槛）')
    return {
        'supported': True,
        'side_hustle_pass': sh_pass,
        'side_hustle_score': sh_score,
        'gate_flags': gate_flags,
        'result': res,
    }

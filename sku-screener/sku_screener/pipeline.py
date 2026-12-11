"""Result-first SKU enrichment, bucket classification, and batch domestic sourcing."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import closing
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from . import fx, rates, translator
from .collectors.domestic_sourcing import (
    CJK_RE,
    DomesticSourcingError,
    _clean_keyword,
    _source_into_db,
)
from .db import (
    get_quote_spec_status,
    get_settings,
    init_db,
    load_quote_spec_verifications,
    resolve_quote_weight_evidence,
    with_collected_listing_sales,
)
from .diagnostics import record_event
from .importer import MARKET_CURRENCIES, parse_sales_count
from .paths import get_db_path
from .scoring import (
    _pick_best_listing,
    get_demand_status,
    is_monthly_sales_stale,
    is_price_observation_stale,
    listing_sales_evidence,
    sku_risk_reason,
)

PRIORITY_MARKETS = ('MY', 'SG')
WEIGHT_RANGE_GRAMS = (50, 150, 250)
MAX_BATCH_LIMIT = 60
MAX_RETAINED_BATCH_JOBS = 12


def _parse_sales_int(monthly_sales: Any, sales_raw: Any) -> int:
    if monthly_sales is not None:
        try:
            return max(0, int(monthly_sales))
        except (TypeError, ValueError):
            pass
    text = str(sales_raw or '').strip().replace(',', '')
    m = re.search(r'(\d+(?:\.\d+)?)\s*([kKmMwW万])?', text)
    if not m:
        return 0
    num = float(m.group(1))
    unit = (m.group(2) or '').lower()
    if unit == 'k':
        num *= 1000
    elif unit in ('w', '万'):
        num *= 10000
    elif unit == 'm':
        num *= 1_000_000
    return int(num)


def _normalize_platform(platform: str | None) -> str:
    val = str(platform or 'tiktok').strip().lower()
    if val in ('tiktok_shop', 'tiktok'):
        return 'tiktok'
    if val in ('shopee',):
        return 'shopee'
    return 'tiktok'


def _suggest_zh_keyword(sku: dict[str, Any], primary_listing: dict[str, Any] | None) -> tuple[str, str]:
    title = (primary_listing or {}).get('title') or sku.get('name_zh') or sku.get('name_en') or ''
    if not str(title).strip():
        return '', translator.IMAGE_SEARCH_URL
    try:
        tr = translator.translate_title(str(title), target_language='zh', use_llm=False)
        kw = str(tr.get('keyword') or '').strip()
        if CJK_RE.search(kw):
            return kw[:80], str(tr.get('keyword_search_url') or translator.IMAGE_SEARCH_URL)
    except Exception:
        pass
    name_zh = str(sku.get('name_zh') or '').strip()
    if CJK_RE.search(name_zh):
        cjk_terms = list(dict.fromkeys(re.findall(r'[\u3400-\u9fff]+', name_zh)))
        kw = ' '.join(cjk_terms[:5])[:80]
        if kw:
            try:
                tr = translator.translate_title(kw, target_language='zh', keyword=kw, use_llm=False)
                return kw, str(tr.get('keyword_search_url') or translator.IMAGE_SEARCH_URL)
            except Exception:
                return kw, translator.IMAGE_SEARCH_URL
    return '', translator.IMAGE_SEARCH_URL


def _compute_max_piece_price(
    sku: dict[str, Any],
    listing: dict[str, Any] | None,
    settings: dict[str, Any],
    rate_cards: dict[str, Any],
    fx_map: dict[str, Decimal],
    *,
    quote: dict[str, Any] | None = None,
) -> tuple[float | None, dict[str, float] | None, bool]:
    """Return (max_piece_price_cny, max_piece_price_range, weight_estimated)."""
    weight = resolve_quote_weight_evidence(sku, quote)
    raw_w = weight['weight_g']
    has_real_weight = raw_w is not None and float(raw_w) > 0
    if not listing or listing.get('price_local') in (None, ''):
        return None, None, not has_real_weight
    mkt = str(listing.get('market') or '').upper()
    if mkt not in MARKET_CURRENCIES:
        return None, None, not has_real_weight
    plat = _normalize_platform(listing.get('platform'))
    cur = MARKET_CURRENCIES[mkt]
    if str(listing.get('currency') or cur).strip().upper() != cur:
        return None, None, not has_real_weight
    try:
        price, confidence, _ = rates._parse_retail_price_input(
            listing['price_local'], listing.get('price_confidence') or 'unverified_listing', expected_currency=cur,
        )
    except (InvalidOperation, ValueError):
        return None, None, not has_real_weight
    if price is None:
        return None, None, not has_real_weight
    rate_val = fx_map.get(cur) or fx.FALLBACK_RATES_PER_CNY.get(cur)
    if not rate_val:
        return None, None, not has_real_weight

    target_margin = Decimal(str(settings.get('target_net_margin', '0.10')))
    min_profit = Decimal(str(settings.get('min_profit_cny', '3.00')))
    max_cash = Decimal(str(settings.get('max_trial_cash_cny', '5000.00')))
    batch_sets = int(sku.get('batch_sets') or settings.get('batch_sets', 15))
    pieces = max(1, int(sku.get('pieces_per_selling_unit') or 1))
    units_per_order = max(1, int(sku.get('selling_units_per_order') or 1))

    def _eval_at(weight_val: Decimal) -> float:
        res = rates.evaluate_cross_border_case(
            market=mkt,
            platform=plat,
            supplier_piece_price_cny=Decimal('1.00'),
            weight_g=weight_val,
            dimensions_cm=weight['dimensions_cm'],
            retail_price_local=price,
            price_confidence=confidence,
            pieces_per_selling_unit=pieces,
            selling_units_per_order=units_per_order,
            batch_sets=batch_sets,
            moq_pieces=1,
            fx_per_cny_override=Decimal(str(rate_val)),
            target_net_margin=target_margin,
            min_profit_cny=min_profit,
            max_trial_cash_cny=max_cash,
            has_battery=bool(sku.get('has_battery')),
            is_liquid_or_paste=bool(sku.get('is_liquid_or_paste')),
            is_magnetic=bool(sku.get('is_magnetic')),
            fragile=bool(sku.get('fragile')),
            regulated_category=sku.get('regulated_category'),
            rate_cards=rate_cards,
        )
        return round(float(res['limits']['max_supplier_piece_price_cny']), 2)

    try:
        if has_real_weight:
            return _eval_at(Decimal(str(raw_w))), None, False
        rng = {f'w{g}': _eval_at(Decimal(str(g))) for g in WEIGHT_RANGE_GRAMS}
        return None, rng, True
    except Exception:
        return None, None, not has_real_weight


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def automatic_rejection_reason(
    sku: dict[str, Any], listings: list[dict[str, Any]], snapshots: list[dict[str, Any]],
    settings: dict[str, Any], *, markets: set[str] | None = None,
    quote: Any = None, rate_cards: dict[str, Any] | None = None,
) -> str | None:
    """Reject a product risk or when all observed channels in scope fail screening."""
    product_risk = sku_risk_reason(sku)
    if product_risk:
        return product_risk
    if listings and all(l.get('market') not in MARKET_CURRENCIES for l in listings):
        return '挂牌站点不在当前支持的五国范围内'

    enabled_markets = set(settings['markets'])
    if markets:
        enabled_markets &= markets
    enabled_platforms = set(settings['platforms'])
    weight = resolve_quote_weight_evidence(sku, quote)
    if weight['weight_g'] is not None and weight['weight_g'] > 0 and enabled_markets:
        cards = rate_cards or rates.load_rate_cards()
        limits = [int(cards['markets'][market]['shipping_seller_cny']['max_weight_g'])
                  for market in enabled_markets if market in cards['markets']]
        parcel = rates.assess_order_parcel(
            weight['weight_g'], weight['dimensions_cm'],
            pieces_per_selling_unit=max(1, int(sku.get('pieces_per_selling_unit') or 1)),
            selling_units_per_order=max(1, int(sku.get('selling_units_per_order') or 1)),
            volumetric_divisor=int(cards['volumetric_divisor_cm3_per_kg']),
        )
        grams = parcel['order_chargeable_weight_g']
        if limits and grams > max(limits):
            return f'整单计费重 {grams:g}g 超过筛选范围内的直邮上限 {max(limits):g}g'
    channels: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for listing in listings:
        market, platform = listing['market'], listing['platform']
        if market not in enabled_markets or platform not in enabled_platforms:
            continue
        if listing['source'] == 'apify_reverse' or listing['price_confidence'] == 'simulated_target':
            continue
        channels.setdefault((market, platform), []).append(listing)

    snapshots_by_listing = {s['market_listing_id']: s for s in snapshots if s['price_source'] == 'observed_market_price'}
    reasons: list[str] = []
    sales_days = int(settings.get('sales_freshness_days', 30))
    price_days = int(settings.get('price_freshness_days', 30))
    for (market, _), candidates in channels.items():
        listing = _pick_best_listing(candidates, expected_currency=MARKET_CURRENCIES.get(market))
        risk = sku_risk_reason(sku, listing['title'])
        if risk:
            reasons.append(risk)
            continue
        monthly_sales, stale, _, _ = listing_sales_evidence(listing, sales_days)
        demand = get_demand_status(monthly_sales, parse_sales_count(listing['sales_raw']), settings, stale=stale)
        if not stale and demand in ('low_demand', 'no_sales'):
            reasons.append('缺销量或销量低于门槛')
            continue
        snap = snapshots_by_listing.get(listing['id'])
        if snap and snap['price_confidence'] in ('verified_variant', 'unverified_listing'):
            flags = snap.get('gate_flags') or _parse_json_dict(snap.get('gate_flags_json'))
            price_stale, _, _ = is_price_observation_stale(listing['price_observed_at'], max_age_days=price_days)
            if (snap['supplier_quote_id'] is not None and snap['steady_profit_cny'] is not None
                    and snap['steady_profit_cny'] < 0 and not price_stale
                    and flags.get('spec_match_status') != 'mismatch' and not flags.get('quote_scope_warning')):
                reasons.append('现有报价按当前售价测算亏损')
                continue
        return None

    return '；'.join(dict.fromkeys(reasons)) or None


def _build_reason_summary(
    sku: dict[str, Any],
    bucket: str,
    verify_tier: str | None,
    active_quote: dict[str, Any] | None,
    max_cny: float | None,
    max_range: dict[str, float] | None,
    missing_checks: list[str] | None = None,
) -> str:
    if bucket == 'rejected':
        if sku.get('auto_rejection_reason'):
            return f"已淘汰（{sku['auto_rejection_reason']}）"
        if sku.get('is_liquid_or_paste') or sku.get('has_battery') or sku.get('is_magnetic'):
            return '已淘汰（含液体/带电/带磁敏感属性）'
        if sku.get('best_verdict') == 'low_demand_reject':
            return '已淘汰（销量未达门槛）'
        return '已淘汰（低销量或不满足合规条件）'

    if bucket == 'recommended':
        p = sku.get('best_profit_cny')
        m = sku.get('best_net_margin')
        p_txt = f'¥{float(p):.2f}' if p is not None else '-'
        m_txt = f'{float(m) * 100:.1f}%' if m is not None else '-'
        if verify_tier == 'verified_sample':
            return f'终审证据齐全，净利 {p_txt}（{m_txt}），可拿样'
        gaps = '、'.join(missing_checks or [])
        if gaps:
            return f'利润初筛通过，净利 {p_txt}（{m_txt}），待补：{gaps}'
        return f'利润初筛通过，净利 {p_txt}（{m_txt}），待补终审证据'

    # needs_sourcing
    if sku.get('best_verdict') == 'high_demand_reject':
        return '当前渠道月销超过筛选上限'
    weight_limits = ' / '.join(f'{g}g ¥{max_range[f"w{g}"]:.2f}' for g in WEIGHT_RANGE_GRAMS) if max_range else ''
    if active_quote is not None:
        q_price = float(active_quote['piece_price_cny'])
        if max_cny is not None:
            return f'现有最低报价 ¥{q_price:.2f} 高于拿货上限 ¥{max_cny:.2f}，建议去 1688 压价'
        if weight_limits:
            return f'现有报价 ¥{q_price:.2f} 未过门槛（各估重拿货上限 {weight_limits}），待补实重'
        return f'现有报价 ¥{q_price:.2f} 未达利润门槛，待核实规格与售价'

    if max_cny is not None:
        w = float(sku['weight_g'])
        if max_cny > 0:
            return f'暂无国内报价，按 {w:g}g 最高可承受裸货单价 ¥{max_cny:.2f}（已扣默认国内运费估算）'
        return f'暂无国内报价，当前挂牌价扣费后空间为负（¥{max_cny:.2f}）'
    if weight_limits:
        return f'缺实重且无国内报价，各估重拿货上限 {weight_limits}，待测重查 1688'
    return '暂无海外挂牌价或国内报价，待补充信息'


def _has_valid_http_url(url: Any) -> bool:
    return bool(url and re.match(r'^https?://\S+', str(url).strip(), re.I))


def _has_variant_evidence(listing: dict[str, Any] | None) -> bool:
    if not listing or not _has_valid_http_url(listing.get('url')):
        return False
    raw = _parse_json_dict(listing.get('raw_json'))
    for key in ('variant', 'variant_id', 'variant_name', 'unit_spec', 'variant_tiers', 'variants'):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            return True
        if isinstance(val, (list, dict)) and len(val) > 0:
            return True
    return False


def _has_complete_3d_dims(sku_row: dict[str, Any]) -> bool:
    dims = sku_row.get('dimensions_cm')
    if dims is None and sku_row.get('dimensions_json'):
        try:
            dims = json.loads(sku_row['dimensions_json'])
        except (TypeError, ValueError):
            dims = None
    if not isinstance(dims, list) or len(dims) != 3:
        return False
    try:
        return all(float(x) > 0 for x in dims)
    except (TypeError, ValueError):
        return False


def evaluate_sample_readiness(
    sku_row: dict[str, Any],
    snap: dict[str, Any] | None,
    quote: dict[str, Any] | None,
    listing: dict[str, Any] | None,
    settings: dict[str, Any],
    *,
    has_other_confirmed_quote: bool = False,
) -> tuple[str | None, list[str]]:
    """Compute sample verification tier and missing checks strictly from one snapshot and its bound quote/listing."""
    if not snap or int(snap.get('side_hustle_pass') or 0) != 1 or sku_row.get('stage') == 'rejected':
        return None, []
    if sku_risk_reason(sku_row, (listing or {}).get('title')):
        return None, []
    weight_ev = resolve_quote_weight_evidence(
        sku_row, quote, has_other_confirmed_quote=has_other_confirmed_quote,
    )
    has_real_weight = weight_ev['weight_g'] is not None and float(weight_ev['weight_g']) > 0
    gate_flags = (
        snap.get('gate_flags')
        if isinstance(snap.get('gate_flags'), dict)
        else _parse_json_dict(snap.get('gate_flags_json'))
    )
    missing_checks: list[str] = []
    pass_conf = snap.get('price_confidence') or (listing or {}).get('price_confidence')
    if pass_conf != 'verified_variant':
        missing_checks.append('主力变体价')
    elif not _has_variant_evidence(listing):
        missing_checks.append('主力变体价(缺商品链接或变体标识)')
    else:
        from .browser_ingest import BrowserIngestError, validate_overseas_product_url

        try:
            validate_overseas_product_url(
                (listing or {}).get('url'),
                (listing or {}).get('platform') or snap.get('platform'),
                (listing or {}).get('market') or snap.get('market'),
            )
        except BrowserIngestError:
            missing_checks.append('主力变体价(商品链接与平台/站点不匹配或非详情页)')
        price_freshness_days = max(1, int(settings.get('price_freshness_days', 30)))
        listing_dict = listing or {}
        price_ts = (
            listing_dict.get('price_observed_at')
            if 'price_observed_at' in listing_dict
            else listing_dict.get('observed_at')
        )
        price_stale, price_age, _ = is_price_observation_stale(
            price_ts,
            max_age_days=price_freshness_days,
        )
        if price_stale:
            if price_age is not None and price_age < 0:
                missing_checks.append('主力变体售价待复核(售价观测日期晚于当前日期)')
            elif price_age is not None:
                missing_checks.append(f'主力变体售价待复核(观测已过{price_age}天，超过{price_freshness_days}天窗口)')
            else:
                missing_checks.append('主力变体售价待复核(缺有效观测日期)')
    if not (has_real_weight and gate_flags.get('weight_ok') is True):
        missing_checks.append('实重/30-300g计费重')
    elif weight_ev['weight_stale']:
        missing_checks.append('实测克重(已切换报价或包装变更，需复核当前报价实重)')
        missing_checks.append('包装尺寸(已切换报价或包装变更，需复核当前报价体积重)')
    else:
        if weight_ev['weight_status'] != 'confirmed':
            missing_checks.append('实测克重(当前仅估重)')
        if not _has_complete_3d_dims({'dimensions_cm': weight_ev['dimensions_cm']}):
            missing_checks.append('包装尺寸(体积重待核)')
    freshness_days = max(1, int(settings.get('sales_freshness_days', 30)))
    sales_ts = (
        listing.get('sales_observed_at')
        if listing and 'sales_observed_at' in listing
        else (listing.get('observed_at') if listing else None)
    )
    live_stale, live_age, _ = (
        is_monthly_sales_stale(
            sales_ts,
            sales_window_end=listing.get('sales_window_end'),
            raw_json=listing.get('raw_json'),
            max_age_days=freshness_days,
        )
        if listing and gate_flags.get('needs_sales_check') is False
        else (False, None, None)
    )
    if gate_flags.get('needs_sales_check') is not False or live_stale:
        if gate_flags.get('sales_stale') or live_stale:
            age = gate_flags.get('sales_age_days') if gate_flags.get('sales_stale') else live_age
            if age is not None and (age < 0 or age <= freshness_days):
                detail = '截止日晚于观测日/当前日期'
            elif age is not None:
                detail = f'观测已过{age}天，超过{freshness_days}天窗口'
            else:
                detail = '缺有效观测日期'
            missing_checks.append(f'30天真实月销({detail}，需重核)')
        else:
            missing_checks.append('30天真实月销')
    quote_verified_source = bool(
        quote and (str(quote.get('platform') or '').lower() == '1688' or int(quote.get('is_selected') or 0) == 1)
    )
    spec_verified, valid_sv, stale_sv, _ = (
        get_quote_spec_status(sku_row, quote, listing)
        if quote
        else ('unverified', False, False, None)
    )
    if spec_verified == 'mismatch':
        missing_checks.append('同规格报价(已标错规格)')
    elif stale_sv:
        missing_checks.append('同规格报价(目标或货源规格已变更，需重新核验)')
    elif not valid_sv or not quote_verified_source:
        missing_checks.append('同规格报价')
    target_batch_sets = max(1, int(sku_row.get('batch_sets') or settings.get('batch_sets') or 15))
    pieces_per_unit = max(1, int(sku_row.get('pieces_per_selling_unit') or 1))
    target_batch_pieces = target_batch_sets * pieces_per_unit
    moq_pieces = int((quote or {}).get('moq_pieces') or 1)
    if moq_pieces > target_batch_pieces:
        missing_checks.append(f'起订量({moq_pieces})高于试水批量({target_batch_pieces})')

    rj = (
        snap.get('result')
        if isinstance(snap.get('result'), dict)
        else _parse_json_dict(snap.get('result_json'))
    )
    required_batch_pieces = int((rj.get('batch') or {}).get('purchase_pieces') or target_batch_pieces)
    snap_wh = rj.get('warehouse') or {}
    snap_wh_id = str(snap_wh.get('id') or '').strip().lower() or None
    q_bf = (quote or {}).get('batch_freight_cny')
    q_fs = str((quote or {}).get('freight_status') or 'estimated').strip().lower()
    q_qty = (quote or {}).get('freight_quantity')
    q_wh = str((quote or {}).get('freight_warehouse_id') or '').strip().lower() or None
    if not quote or q_bf in (None, ''):
        missing_checks.append('实付国内运费')
    elif q_fs == 'starting_from':
        missing_checks.append('实付国内运费(当前仅页面起价)')
    elif q_fs != 'confirmed':
        missing_checks.append('实付国内运费(当前仅估算，未确认)')
    elif q_qty is None or int(q_qty) != required_batch_pieces:
        missing_checks.append(f'实付国内运费(已核件数{q_qty if q_qty is not None else "未填"}与试水{required_batch_pieces}件不符)')
    elif not q_wh or (snap_wh_id and q_wh != snap_wh_id):
        missing_checks.append(f'实付国内运费(收货仓{q_wh or "未填"}与中转仓{snap_wh_id or ""}不符)')
    elif snap_wh.get('basis') != 'explicit_supplier_quote' or snap_wh.get('freight_status') != 'confirmed':
        missing_checks.append('实付国内运费(当前测算尚未使用已确认运费)')
    verify_tier = 'verified_sample' if not missing_checks else 'prelim_profitable'
    return verify_tier, missing_checks


def select_display_snapshot(
    sku: dict[str, Any],
    snapshots: list[dict[str, Any]],
    quotes_by_id: dict[int, dict[str, Any]],
    listings_by_id: dict[int, dict[str, Any]],
    settings: dict[str, Any],
    confirmed_weight_quote_ids: set[int],
    *,
    markets: set[str] | None = None,
) -> dict[str, Any] | None:
    """Use one ranking for calculated summaries and displayed channel snapshots."""
    for snap in snapshots:
        quote_id = snap.get('supplier_quote_id')
        quote = quotes_by_id.get(quote_id)
        listing = listings_by_id.get(snap.get('market_listing_id'))
        tier, missing = evaluate_sample_readiness(
            sku, snap, quote, listing, settings,
            has_other_confirmed_quote=bool(confirmed_weight_quote_ids - {quote_id}),
        )
        snap['verify_tier'] = tier
        snap['missing_sample_checks'] = missing

    scoped = sorted(
        (s for s in snapshots if not markets or s['market'] in markets),
        key=lambda s: (
            -int(s.get('side_hustle_pass') or 0),
            -float(s.get('side_hustle_score') or 0.0),
            -float(s['steady_profit_cny']) if s.get('steady_profit_cny') is not None else float('inf'),
            s['market'], s['platform'],
        ),
    )
    observed = [s for s in scoped if s['price_source'] == 'observed_market_price']
    if observed:
        return next((s for s in observed if s['verify_tier'] == 'verified_sample'), observed[0])
    return scoped[0] if scoped else None


def enrich_sku_summaries(
    conn: sqlite3.Connection,
    items: list[dict[str, Any]],
    settings: dict[str, Any],
    *,
    markets: set[str] | list[str] | tuple[str, ...] | None = None,
    rate_cards: dict[str, Any] | None = None,
    fx_map: dict[str, Decimal] | None = None,
) -> list[dict[str, Any]]:
    """Attach snapshot-aligned listing, quote, real ceiling (no fake cost), bucket, and reason."""
    if not items:
        return []

    # Stay under SQLite's parameter limit even on older Windows builds.
    if len(items) > 500:
        cards = rate_cards or rates.load_rate_cards()
        live_fx = fx_map if fx_map is not None else fx.load_live_fx_map()
        rows = [
            row
            for offset in range(0, len(items), 500)
            for row in enrich_sku_summaries(
                conn, items[offset:offset + 500], settings, markets=markets, rate_cards=cards, fx_map=live_fx,
            )
        ]
        if markets:
            rows.sort(key=lambda r: (float(r.get('best_score') or 0), r.get('updated_at') or '', int(r['id'])), reverse=True)
        return rows

    from .scoring import _pick_active_quote
    from .spec_match import build_sku_spec_profile

    market_filter = {str(m).strip().upper() for m in (markets or ()) if str(m).strip()}
    sku_ids = [int(row['id']) for row in items]
    placeholders = ','.join('?' for _ in sku_ids)

    listings_by_id: dict[int, dict[str, Any]] = {}
    listings_by_sku: dict[int, list[dict[str, Any]]] = {}
    listing_rows = conn.execute(
        f"""
        SELECT id, sku_id, market, platform, title, url, currency, price_local, source,
               price_confidence, monthly_sales, sales_raw, sales_period, observed_at,
               price_observed_at, sales_observed_at, sales_window_end, is_primary, raw_json
        FROM market_listings
        WHERE sku_id IN ({placeholders})
        ORDER BY sku_id ASC, is_primary DESC, id ASC
        """,
        sku_ids,
    )
    for d in with_collected_listing_sales([dict(row) for row in listing_rows]):
        listings_by_id[int(d['id'])] = d
        listings_by_sku.setdefault(int(d['sku_id']), []).append(d)

    quotes_by_id: dict[int, dict[str, Any]] = {}
    quotes_by_sku: dict[int, list[sqlite3.Row]] = {}
    for row in conn.execute(
        f"""
        SELECT *
        FROM supplier_quotes
        WHERE sku_id IN ({placeholders})
        ORDER BY sku_id ASC, is_selected DESC, CAST(piece_price_cny AS REAL) ASC, id ASC
        """,
        sku_ids,
    ):
        d = dict(row)
        quotes_by_id[int(d['id'])] = d
        quotes_by_sku.setdefault(int(d['sku_id']), []).append(row)

    verif_map = load_quote_spec_verifications(conn, list(quotes_by_id.keys()))
    for qid, qd in quotes_by_id.items():
        qd['spec_verifications'] = verif_map.get(qid, [])

    obs_snaps_by_sku: dict[int, list[dict[str, Any]]] = {}
    snap_sql = (
        f"""
        SELECT id, sku_id, market, platform, supplier_quote_id, market_listing_id,
               price_source, price_confidence, retail_price_local, steady_profit_cny, steady_net_margin,
               max_piece_price_cny, verdict, side_hustle_pass, side_hustle_score,
               gate_flags_json, result_json
        FROM profit_snapshots
        WHERE sku_id IN ({placeholders}) AND price_source = 'observed_market_price'
        """
    )
    snap_params: list[Any] = list(sku_ids)
    if market_filter:
        m_ph = ','.join('?' for _ in market_filter)
        snap_sql += f' AND UPPER(market) IN ({m_ph})'
        snap_params.extend(sorted(market_filter))
    snap_sql += ' ORDER BY sku_id ASC, side_hustle_pass DESC, side_hustle_score DESC, COALESCE(steady_profit_cny, -1000000000.0) DESC, id DESC'

    for row in conn.execute(snap_sql, snap_params):
        d = dict(row)
        obs_snaps_by_sku.setdefault(int(d['sku_id']), []).append(d)

    cards = rate_cards or rates.load_rate_cards()
    live_fx = fx_map if fx_map is not None else fx.load_live_fx_map()

    enriched: list[dict[str, Any]] = []
    for base in items:
        row = dict(base)
        sid = int(row['id'])
        sku_listings = listings_by_sku.get(sid, [])
        scoped_listings = (
            [l for l in sku_listings if str(l.get('market') or '').upper() in market_filter]
            if market_filter
            else sku_listings
        )
        obs_snaps = obs_snaps_by_sku.get(sid, [])
        if market_filter and not obs_snaps and not scoped_listings:
            continue
        stage = str(row.get('stage') or '')

        q_rows = quotes_by_sku.get(sid, [])
        confirmed_weight_qids = {
            int(q['id']) for q in q_rows if str(q['weight_status'] or '').strip().lower() == 'confirmed'
        }
        active_snap = select_display_snapshot(
            row, obs_snaps, quotes_by_id, listings_by_id, settings, confirmed_weight_qids,
        )
        pass_snaps = [s for s in obs_snaps if int(s.get('side_hustle_pass') or 0) == 1]

        listing: dict[str, Any] | None = None
        quote: dict[str, Any] | None = None
        if active_snap is not None:
            lid = active_snap.get('market_listing_id')
            qid = active_snap.get('supplier_quote_id')
            if lid is not None:
                listing = listings_by_id.get(int(lid))
            if listing is None:
                snap_mkt = str(active_snap.get('market') or '').upper()
                snap_plat = str(active_snap.get('platform') or '').lower()
                for cand_l in scoped_listings:
                    if str(cand_l.get('market') or '').upper() == snap_mkt and str(cand_l.get('platform') or '').lower() == snap_plat:
                        listing = cand_l
                        break
            if qid is not None:
                quote = quotes_by_id.get(int(qid))
            row['best_market'] = active_snap.get('market')
            row['best_platform'] = active_snap.get('platform')
            row['retail_price_local'] = active_snap.get('retail_price_local')
            row['best_profit_cny'] = active_snap.get('steady_profit_cny')
            row['best_net_margin'] = active_snap.get('steady_net_margin')
            row['best_score'] = float(active_snap.get('side_hustle_score') or 0.0)
            if active_snap.get('verdict'):
                row['best_verdict'] = active_snap.get('verdict')
            row['pass_channels'] = len(pass_snaps)
            row['active_snapshot_id'] = active_snap.get('id')
        else:
            listing = scoped_listings[0] if scoped_listings else None
            if q_rows:
                spec_profile = build_sku_spec_profile(row, sorted(sku_listings, key=lambda listing: listing['id']))
                picked_q, _ = _pick_active_quote(q_rows, spec_profile)
                quote = dict(picked_q) if picked_q is not None else dict(q_rows[0])
            if market_filter:
                row['best_market'] = listing.get('market') if listing else None
                row['best_platform'] = listing.get('platform') if listing else None
                row['best_profit_cny'] = None
                row['best_net_margin'] = None
                row['best_verdict'] = None
                row['best_score'] = 0.0
                row['pass_channels'] = 0
            row['active_snapshot_id'] = None

        rejection = automatic_rejection_reason(
            row, sku_listings, obs_snaps, settings, markets=market_filter, quote=quote, rate_cards=cards,
        )
        row['auto_rejection_reason'] = rejection

        snap_for_ceiling = (
            active_snap
            if active_snap is not None and active_snap.get('max_piece_price_cny') is not None
            else None
        )

        has_real_weight = row.get('weight_g') is not None and float(row['weight_g']) > 0
        batch_freight_cny: float | None = None
        freight_basis = 'estimated_default'
        freight_status = 'estimated'
        if snap_for_ceiling is not None:
            max_cny: float | None = round(float(snap_for_ceiling['max_piece_price_cny']), 2)
            max_range: dict[str, float] | None = None
            weight_est = not has_real_weight
            rj = _parse_json_dict(snap_for_ceiling.get('result_json'))
            raw_bf = (rj.get('batch') or {}).get('batch_domestic_freight_cny')
            if raw_bf not in (None, ''):
                try:
                    batch_freight_cny = round(float(raw_bf), 2)
                except (TypeError, ValueError):
                    batch_freight_cny = None
            wh = rj.get('warehouse') or {}
            wh_src = wh.get('basis') or wh.get('freight_source')
            if wh_src == 'explicit_supplier_quote':
                freight_basis = 'explicit_supplier_quote'
                freight_status = str(wh.get('freight_status') or (quote or {}).get('freight_status') or 'estimated')
            else:
                freight_basis = 'snapshot_estimated'
                freight_status = 'estimated'
        elif stage == 'rejected' or rejection:
            max_cny, max_range, weight_est = None, None, not has_real_weight
        else:
            max_cny, max_range, weight_est = _compute_max_piece_price(row, listing, settings, cards, live_fx, quote=quote)

        suggested_kw, url_1688 = _suggest_zh_keyword(row, listing)

        quote_count = int(row.get('quote_count') or 0)
        missing_checks: list[str] = []

        if stage == 'rejected' or rejection:
            bucket = 'rejected'
            verify_tier = None
            row['pass_channels'] = 0
        elif quote_count > 0 and pass_snaps:
            bucket = 'recommended'
            verify_tier = active_snap['verify_tier']
            missing_checks = active_snap['missing_sample_checks']
        else:
            bucket = 'needs_sourcing'
            verify_tier = None

        row['primary_listing'] = listing
        row['active_quote'] = quote
        row['max_piece_price_cny'] = max_cny
        row['max_piece_price_range'] = max_range
        row['weight_estimated'] = weight_est
        row['batch_freight_cny'] = batch_freight_cny
        row['freight_basis'] = freight_basis
        row['freight_status'] = freight_status
        row['result_bucket'] = bucket
        row['verify_tier'] = verify_tier
        row['missing_sample_checks'] = missing_checks
        row['suggested_zh_keyword'] = suggested_kw
        row['search_1688_url'] = url_1688
        row['reason_summary'] = _build_reason_summary(
            row, bucket, verify_tier, quote, max_cny, max_range, missing_checks
        )
        enriched.append(row)
    if market_filter:
        enriched.sort(key=lambda r: (float(r.get('best_score') or 0), r.get('updated_at') or '', int(r['id'])), reverse=True)
    return enriched


def compute_bucket_counts(enriched_rows: list[dict[str, Any]]) -> dict[str, int]:
    counts = {
        'recommended': 0,
        'verified_sample': 0,
        'prelim_profitable': 0,
        'needs_sourcing': 0,
        'rejected': 0,
        'total': len(enriched_rows),
    }
    for row in enriched_rows:
        bucket = row.get('result_bucket')
        if bucket == 'recommended':
            counts['recommended'] += 1
            tier = row.get('verify_tier')
            if tier in ('verified_sample', 'prelim_profitable'):
                counts[tier] += 1
        elif bucket == 'needs_sourcing':
            counts['needs_sourcing'] += 1
        elif bucket == 'rejected':
            counts['rejected'] += 1
    return counts


class BatchSourcingJobs:
    """Single-worker background batch domestic sourcing queue (Baidu B2B + Yiwugo)."""

    def __init__(self, source_fn: Callable[[Path, int, str], dict[str, Any]] | None = None) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._source_fn = source_fn or _source_into_db

    def start(
        self,
        db_path: str | Path | None,
        *,
        sku_ids: list[int] | None = None,
        markets: list[str] | None = None,
        limit: int = 25,
        only_missing_quotes: bool = True,
    ) -> dict[str, Any]:
        target = Path(db_path).resolve() if db_path else get_db_path()
        safe_limit = max(1, min(int(limit or 25), MAX_BATCH_LIMIT))
        mkt_set = {m.strip().upper() for m in (markets or []) if m and m.strip()}

        with self._lock:
            running = [j for j in self._jobs.values() if j['status'] == 'running']
            if running:
                raise DomesticSourcingError('已有批量国内寻源任务正在运行，请等待完成。', 429)

        with closing(init_db(target)) as conn:
            plan_items = self._select_targets(
                conn, sku_ids=sku_ids, markets=mkt_set, limit=safe_limit, only_missing_quotes=only_missing_quotes,
            )

        with self._lock:
            if len(self._jobs) >= MAX_RETAINED_BATCH_JOBS:
                finished = [k for k, v in self._jobs.items() if v['status'] != 'running']
                if finished:
                    del self._jobs[finished[0]]
            job_id = uuid4().hex
            job: dict[str, Any] = {
                'job_id': job_id,
                'status': 'completed' if not plan_items else 'running',
                'total': len(plan_items),
                'done': 0,
                'current_sku_id': None,
                'imported_total': 0,
                'passed_count': 0,
                'skipped_count': 0,
                'results': [],
            }
            self._jobs[job_id] = job
            if plan_items:
                threading.Thread(target=self._run, args=(target, job_id, plan_items), daemon=True).start()
            return self._snapshot(job)

    def status(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return self._snapshot(job) if job is not None else None

    @staticmethod
    def _snapshot(job: dict[str, Any]) -> dict[str, Any]:
        snap = dict(job)
        snap['results'] = list(job['results'])
        return snap

    @staticmethod
    def _select_targets(
        conn: sqlite3.Connection,
        *,
        sku_ids: list[int] | None,
        markets: set[str],
        limit: int,
        only_missing_quotes: bool,
    ) -> list[dict[str, Any]]:
        if sku_ids == []:
            return []
        if sku_ids is not None:
            ordered = [int(x) for x in dict.fromkeys(sku_ids)]
            ph = ','.join('?' for _ in ordered)
            rows = conn.execute(
                f"""
                SELECT s.*,
                       (SELECT COUNT(*) FROM supplier_quotes q WHERE q.sku_id = s.id) AS quote_count
                FROM skus s WHERE s.id IN ({ph}) AND s.stage != 'rejected'
                """,
                ordered,
            ).fetchall()
            by_id = {int(r['id']): dict(r) for r in rows}
            selected = [by_id[i] for i in ordered if i in by_id]
        else:
            selected = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT s.*,
                           (SELECT COUNT(*) FROM supplier_quotes q WHERE q.sku_id = s.id) AS quote_count
                    FROM skus s WHERE s.stage != 'rejected'
                    ORDER BY s.best_score DESC, s.id DESC
                    """
                ).fetchall()
            ]

        if only_missing_quotes:
            selected = [sku for sku in selected if not sku['quote_count']]
        eligible = enrich_sku_summaries(conn, selected, get_settings(conn), markets=markets)
        filtered: list[dict[str, Any]] = []
        for s in eligible:
            if s['result_bucket'] == 'rejected':
                continue
            listing = s['primary_listing']
            mkt = str((listing or {}).get('market') or '').upper()
            if markets and mkt not in markets:
                continue
            filtered.append({
                'sku_id': int(s['id']),
                'market': mkt,
                'sales': _parse_sales_int((listing or {}).get('monthly_sales'), (listing or {}).get('sales_raw')),
                'keyword': s['suggested_zh_keyword'],
            })

        if sku_ids:
            order = {sid: i for i, sid in enumerate(dict.fromkeys(sku_ids))}
            filtered.sort(key=lambda item: order[item['sku_id']])
        else:
            filtered.sort(key=lambda item: (0 if item['market'] in PRIORITY_MARKETS else 1, -item['sales'], item['sku_id']))
        return filtered[:limit]

    def _run(self, db_path: Path, job_id: str, plan_items: list[dict[str, Any]]) -> None:
        for item in plan_items:
            sid = item['sku_id']
            kw = item['keyword']
            with self._lock:
                self._jobs[job_id]['current_sku_id'] = sid
            if not kw or not CJK_RE.search(kw):
                entry = {'sku_id': sid, 'keyword': kw, 'status': 'skipped', 'imported': 0, 'passed': False, 'hint': '无法自动生成中文关键词，请去 1688 以图搜款。'}
                with self._lock:
                    self._jobs[job_id]['done'] += 1
                    self._jobs[job_id]['skipped_count'] += 1
                    self._jobs[job_id]['results'].append(entry)
                continue
            try:
                clean_kw = _clean_keyword(kw)
                res = self._source_fn(db_path, sid, clean_kw)
                imported = int(res.get('imported') or 0)
                score = res.get('score') or {}
                passed = int(score.get('pass_channels') or 0) > 0
                entry = {
                    'sku_id': sid,
                    'keyword': clean_kw,
                    'status': 'completed',
                    'imported': imported,
                    'passed': passed,
                    'hint': res.get('hint'),
                    'channels': res.get('channels') or [],
                }
            except Exception as exc:
                record_event(
                    stage='batch_domestic_sourcing',
                    platform='aggregator',
                    action=f'sku_{sid}',
                    status='error',
                    keyword=kw,
                    error_type=type(exc).__name__,
                    reason=str(exc)[:300],
                )
                imported = 0
                passed = False
                entry = {'sku_id': sid, 'keyword': kw, 'status': 'failed', 'imported': 0, 'passed': False, 'hint': str(exc)[:200]}
            with self._lock:
                self._jobs[job_id]['done'] += 1
                self._jobs[job_id]['imported_total'] += imported
                if passed:
                    self._jobs[job_id]['passed_count'] += 1
                self._jobs[job_id]['results'].append(entry)

        with self._lock:
            self._jobs[job_id]['current_sku_id'] = None
            self._jobs[job_id]['status'] = 'completed'

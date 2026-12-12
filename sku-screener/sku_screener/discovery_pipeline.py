"""Upstream free product discovery pipeline (hypothesis-isolated from sku-screener)."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import statistics
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote_plus, unquote_plus, urlsplit, urlunsplit

from . import db, fx, importer, io, paths, rates

FALLBACK_EXTRA_FX_PER_CNY: dict[str, Decimal] = {
    'USD': Decimal('0.138'),
    'JPY': Decimal('21.0'),
}

RUBRIC_MAX_SCORES: dict[str, int] = {
    'visual_contrast': 25,
    'desk_shootability': 20,
    'perceived_value': 25,
    'info_gap': 15,
    'fulfillment_fit': 15,
}

RUBRIC_MAX_SCORES_V2: dict[str, int] = {
    'demand_velocity': 30,
    'competition_pricing': 20,
    'pain_point_density': 15,
    'visual_desk_shoot': 20,
    'fulfillment_margin': 15,
}

HYPOTHESIS_DISCLAIMER = (
    '本简报中价格、克重与组合成本均为假设（is_hypothesis=1），禁止直接用于拿样决策；'
    '晋升后须走 sea-sku-screener 1688 以图搜款 + 6 项硬门禁核实。'
)

_GLASS_EXEMPT_RE = re.compile(
    r'(?:window\s+glass|glass\s+(?:squeegee|wiper|cleaner|scraper|brush|cloth)|'
    r'擦玻璃|玻璃刮|玻璃清洁|洗玻璃)',
    re.I,
)
_FURNITURE_EXEMPT_RE = re.compile(
    r'(?:(?:for|on)\s+(?:sofa|couch|cabinet|wardrobe|desk|furniture)|'
    r'(?:sofa|couch|cabinet|wardrobe|desk|desktop)\s+(?:cleaner|cleaning|hair|fur|lint|brush|roller|organizer|hook|rack|gap|door|cover)|'
    r'under\s+cabinet|沙发(?:除毛|清洁|刷|粘毛)|书桌(?:收纳|理线|清洁)|衣柜(?:收纳|挂钩|除湿)|橱柜(?:挂钩|收纳|清洁))',
    re.I,
)

_NON_ELECTRIC_EXEMPT_RE = re.compile(
    r'(?:无电|非电动|不带电|无需充电|不用充电|免充电|无需电池|不含电池|\b(?:non[- ]?electric|battery[- ]?free|manual)\b)',
    re.I,
)
_PRICE_ONLY_REJECT_REASONS = frozenset({
    'price_below_floor', 'price_above_ceiling', 'missing_price', 'non_positive_max_cost',
})

_EXTENDED_RISK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('powder', re.compile(r'(?:粉末|洗衣粉|除臭粉|清洁粉|去污粉|苏打粉|粉剂|パウダー|\bpowder\b|\bgranules?\b)', re.I)),
    ('fragile_glass_ceramic', re.compile(r'(?:玻璃|陶瓷|瓷器|水晶|搪瓷|ガラス|セラミック|陶器|磁器|\bglass\b|\bceramic\b|\bporcelain\b|\bcrystal\b)', re.I)),
    ('bulky_furniture', re.compile(r'(?:家具|衣柜|书桌|餐桌|沙发|落地架|鞋柜|床垫|猫爬架|\bwardrobe\b|\bsofa\b|\bcabinet\b|\bfurniture\b|\bmattress\b|\bcat\s+tree\b)', re.I)),
    ('electric_motorized_tool', re.compile(
        r'(?:电动|旋转刷|吹风梳|宠物吹风机|吹水机|电推剪|无线清洁刷|\b(?:electric\s+spin\s+scrubber|spin\s+scrubber|'
        r'cordless\s+(?:spin\s+|cleaning\s+|handheld\s+)?(?:scrubber|brush|cleaner)|electric\s+(?:cleaning\s+|anti[- ]?lice\s+)?(?:brush|comb|scrubber)|'
        r'pet\s+(?:hair\s+)?dryer|hair\s+blower|power\s+brush|rechargeable\s+(?:cordless|wireless|cat|dog|pet)|'
        r'\d{3,4}\s*mah|ipx7\s+waterproof)\b)',
        re.I,
    )),
    ('oversize_long_pole', re.compile(
        r'(?:伸缩杆|加长杆|魔术扫把|落地拖把|长柄扫把|\b(?:extendable|telescopic)\s+(?:extension\s+)?(?:pole|rod|ceiling\s+fan\s+duster|duster|handle)|'
        r'\b(?:1[0-9]{2}|2[0-9]{2}|[5-9]\d)\s*cm\s+(?:long\s+handle|extendable|retractable|magic\s+broom|duster|mop|floor)|'
        r'\b(?:floor\s+scrub\s+brush\s+with\s+long\s+handle|long\s+handle\s+(?:floor|bathroom|toilet)\s+(?:scrub\s+)?brush|'
        r'magic\s+(?:silicone\s+)?broom|aluminum\s+(?:alloy\s+)?strip\s+brush)\b)',
        re.I,
    )),
    ('off_category_pollution', re.compile(
        r'(?:\b(?:skincare|skin\s*care|sunscreen|foundation|relief\s+cream|moisturizer|barrier\s+repair|niacinamide|'
        r'jelly\s+pad|skin\s+tint|seluar|balloon\s+pants|short\s+sleeve|t-?shirt|chocolate\s+malt|milo)\b|'
        r'防晒霜|粉底液|保湿霜|面霜|精华液|修护霜|T恤|休闲裤)',
        re.I,
    )),
    ('jp_hazardous', re.compile(r'(?:バッテリー|リチウム|充電式|電池|磁石|マグネット|スプレー|液体|クリーム|オイル|ジェル)', re.I)),
    ('suspected_counterfeit', re.compile(r'(?:仿牌|大牌同款|平替大牌|\bdyson\b|\bxiaomi\b|\bnike\b|\badidas\b|\bapple\b|\bmuji\b|\blego\b|\bdisney\b|\bsanrio\b|\bhello\s+kitty\b|\bpokemon\b)', re.I)),
)

_AMAZON_ASIN_RE = re.compile(r'/(?:dp|gp/product)/([A-Z0-9]{10})(?:[/?]|$)', re.I)
_SHOPEE_IDS_RE = re.compile(r'(?:-i\.|/product/)(\d+)[./](\d+)$', re.I)
_TIKTOK_VIDEO_RE = re.compile(r'/(?:@[^/]+/(?:video|photo)|v)/(\d+)', re.I)


def canonicalize_source_url(source_type: str, url: str | None) -> str | None:
    if not url or not str(url).strip():
        return None
    raw = str(url).strip()
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    host = (parts.hostname or '').lower()
    if parts.scheme.lower() not in ('http', 'https') or not host:
        return None
    canon_host = re.sub(r'^(?:www|m)\.', '', host)
    clean_path = (parts.path or '/').rstrip('/') or '/'
    if source_type in ('amazon_us_movers', 'amazon_jp_movers'):
        m = _AMAZON_ASIN_RE.search(clean_path)
        if m:
            return f'https://{canon_host}/dp/{m.group(1).upper()}'
    elif source_type in ('shopee_my_list', 'shopee_sg_list'):
        m = _SHOPEE_IDS_RE.search(clean_path)
        if m:
            return f'https://{canon_host}/product/{m.group(1)}/{m.group(2)}'
    elif source_type in ('tiktok_my_video', 'tiktok_sg_video'):
        m = _TIKTOK_VIDEO_RE.search(clean_path)
        if m:
            return f'https://{canon_host}/video/{m.group(1)}'
    query = parts.query if '/search' in clean_path.lower() else ''
    return urlunsplit(('https', canon_host, clean_path, query, ''))


_SALES_NUM_RE = re.compile(
    r'(?:(?:近?30[天日](?:销量|出单量?)|每月售出|已售(?:出)?|月销(?:量)?|累计销量|总销量)\s*[:：]?\s*)?'
    r'(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:[.,]\d+)?)\s*(万|千|rb|w|k|m)?\+?',
    re.I,
)
_SHOPEE_SHOP_RE = re.compile(r'(?:-i\.|/product/)(\d+)[./](\d+)', re.I)
_TIKTOK_HANDLE_RE = re.compile(r'/@([^/?#]+)/video/', re.I)
_TIKTOK_TAG_RE = re.compile(r'/tag/([^/?#]+)', re.I)


def parse_sales_count_est(hint: str | None) -> int | None:
    """Parse observed_sales_hint (e.g. 已售出571 / 1.2万 / 1.2k sold / 10rb+ terjual / 1,200) to int."""
    raw = str(hint or '').strip()
    if not raw:
        return None
    m = _SALES_NUM_RE.search(raw)
    if not m:
        return None
    num_str = m.group(1)
    unit = (m.group(2) or '').lower()
    if ',' in num_str and '.' not in num_str:
        parts = num_str.split(',')
        if unit in ('rb', 'k', 'm', 'w', '万', '千') or (len(parts) == 2 and len(parts[1]) <= 2):
            num_str = num_str.replace(',', '.')
        else:
            num_str = num_str.replace(',', '')
    else:
        num_str = num_str.replace(',', '')
    try:
        val = float(num_str)
    except ValueError:
        return None
    if not math.isfinite(val) or val < 0:
        return None
    mult = {'k': 1_000, 'rb': 1_000, '千': 1_000, 'w': 10_000, '万': 10_000, 'm': 1_000_000}.get(unit, 1)
    return int(round(val * mult))


def extract_shop_id(source_type: str, url: str | None) -> str | None:
    """Extract seller/creator identifier for deduplicated breadth & CR3 metrics."""
    raw = str(url or '').strip()
    if not raw:
        return None
    if source_type in ('shopee_my_list', 'shopee_sg_list'):
        m = _SHOPEE_SHOP_RE.search(raw)
        return f'shopee:{m.group(1)}' if m else None
    if source_type in ('tiktok_my_video', 'tiktok_sg_video'):
        m = _TIKTOK_HANDLE_RE.search(raw)
        return f'tiktok:{m.group(1).lower()}' if m else None
    return None


def extract_search_keyword(page_url: str | None) -> str | None:
    """Extract normalized search keyword from Shopee ?keyword= or TikTok ?q= / /tag/ URLs."""
    raw = str(page_url or '').strip()
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    qs = parse_qs(parts.query)
    for key in ('keyword', 'q', 'k'):
        vals = qs.get(key)
        if vals and vals[0].strip():
            return ' '.join(unquote_plus(vals[0]).split()).strip().lower()[:120]
    m_tag = _TIKTOK_TAG_RE.search(parts.path or '')
    if m_tag:
        return ' '.join(unquote_plus(m_tag.group(1)).split()).strip().lower()[:120]
    return None


def make_dedupe_key(source_type: str, url: str | None, title: str) -> str:
    canon = canonicalize_source_url(source_type, url)
    if canon:
        return f'{source_type}|{canon}'
    norm_title = re.sub(r'\s+', ' ', str(title or '').strip().lower())
    digest = hashlib.sha1(norm_title.encode('utf-8')).hexdigest()[:16]
    return f'{source_type}|title:{digest}'


def detect_discovery_risks(title: str, category_bucket: str = 'home_cleaning') -> tuple[bool, str | None]:
    """Run rates.detect_product_risks() plus discovery-only extended blocklist (D3)."""
    text = title or ''
    base = rates.detect_product_risks(text, category=category_bucket)
    if base.get('aviation_ban_risk'):
        return True, 'aviation_ban_risk'
    if base.get('screening_block'):
        return True, str(base['screening_block'])
    for code, pattern in _EXTENDED_RISK_PATTERNS:
        target_text = text
        if code == 'fragile_glass_ceramic':
            target_text = _GLASS_EXEMPT_RE.sub(' ', target_text)
        elif code == 'bulky_furniture':
            target_text = _FURNITURE_EXEMPT_RE.sub(' ', target_text)
        elif code == 'electric_motorized_tool' and _NON_ELECTRIC_EXEMPT_RE.search(target_text):
            continue
        if pattern.search(target_text):
            return True, f'discovery_{code}'
    return False, None


def _load_discovery_fx_map() -> dict[str, Decimal]:
    """Load MYR/SGD from fx.py and USD/JPY from cached open-er-cny.json (fallback safe)."""
    live = fx.load_live_fx_map()
    out: dict[str, Decimal] = {}
    for cur in ('MYR', 'SGD'):
        raw = live.get(cur) or fx.FALLBACK_RATES_PER_CNY[cur]
        out[cur] = Decimal(str(raw))
    for cur, fallback in FALLBACK_EXTRA_FX_PER_CNY.items():
        out[cur] = fallback
    cache_file = paths.data_path('fx') / 'open-er-cny.json'
    if cache_file.exists():
        try:
            payload = json.loads(cache_file.read_text(encoding='utf-8'))
            raw_rates = payload.get('rates') if isinstance(payload, dict) else None
            base_ok = isinstance(payload, dict) and payload.get('base_code') in (None, 'CNY')
            if base_ok and isinstance(raw_rates, dict):
                for cur in ('USD', 'JPY'):
                    val = raw_rates.get(cur)
                    if val is not None and not isinstance(val, bool):
                        dec_val = Decimal(str(val))
                        if dec_val.is_finite() and dec_val > 0:
                            out[cur] = dec_val
        except (OSError, ValueError, InvalidOperation, json.JSONDecodeError):
            pass
    return out


def route_candidate_price(
    source_type: str,
    price_local: float | None,
    currency: str | None,
) -> tuple[str, str | None]:
    """Classify candidate into passed / bundle_only / rejected per D2."""
    cur = (currency or '').strip().upper()
    if source_type == 'manual_1688' or cur == 'CNY':
        if price_local is None:
            return 'passed', 'manual_1688_cny_hypothetical'
        p_cny = Decimal(str(price_local))
        if not p_cny.is_finite() or p_cny <= 0:
            return 'rejected', 'non_positive_price'
        return 'passed', 'manual_1688_cny_hypothetical'
    if price_local is None:
        if source_type in ('tiktok_my_video', 'tiktok_sg_video'):
            return 'passed', 'tiktok_video_no_price_hypothetical'
        return 'rejected', 'missing_observed_price'
    p = Decimal(str(price_local))
    if not p.is_finite() or p <= 0:
        return 'rejected', 'non_positive_price'
    if source_type == 'amazon_us_movers' or cur == 'USD':
        return ('passed', None) if Decimal('12') <= p <= Decimal('40') else ('rejected', f'usd_out_of_band:{p}')
    if source_type == 'amazon_jp_movers' or cur == 'JPY':
        return ('passed', None) if Decimal('1200') <= p <= Decimal('4500') else ('rejected', f'jpy_out_of_band:{p}')
    if source_type in ('shopee_sg_list', 'tiktok_sg_video') or cur == 'SGD':
        if Decimal('12') <= p <= Decimal('35'):
            return 'passed', None
        if Decimal('4') <= p < Decimal('12'):
            return 'bundle_only', f'sgd_low_price_bundle_only:{p}'
        return 'rejected', f'sgd_out_of_band:{p}'
    # Default MY / MYR
    if Decimal('25') <= p <= Decimal('75'):
        return 'passed', None
    if Decimal('8') <= p < Decimal('25'):
        return 'bundle_only', f'myr_low_price_bundle_only:{p}'
    return 'rejected', f'myr_out_of_band:{p}'


def _solve_max_cost_triplet(
    *,
    market: str,
    retail_price_local: Decimal,
    fx_per_cny: Decimal,
    min_profit_cny: Decimal,
    min_margin: Decimal,
    rate_cards: dict[str, Any],
) -> dict[int, float | None]:
    result: dict[int, float | None] = {}
    for w in (60, 100, 150):
        res = rates.evaluate_cross_border_case(
            market=market,
            platform='tiktok',
            supplier_piece_price_cny='1.00',
            weight_g=w,
            retail_price_local=str(retail_price_local),
            product_name=None,
            ad_and_affiliate_rate='0.15',
            target_net_margin=str(min_margin),
            min_profit_cny=str(min_profit_cny),
            fx_per_cny_override=str(fx_per_cny),
            rate_cards=rate_cards,
        )
        limits = res.get('limits') if isinstance(res, dict) else None
        raw_max = limits.get('max_supplier_piece_price_cny') if isinstance(limits, dict) else None
        result[w] = float(Decimal(str(raw_max))) if raw_max is not None else None
    return result


def compute_reverse_cost_ceilings(
    candidate: dict[str, Any],
    *,
    route_status: str,
    min_profit_cny: Decimal | str = Decimal('6.00'),
    min_margin: Decimal | str = Decimal('0.15'),
    fx_map: dict[str, Decimal] | None = None,
    rate_cards: dict[str, Any] | None = None,
) -> tuple[dict[int, float | None], dict[str, Any]]:
    """Solve 60g/100g/150g max piece cost (CNY) via rates.evaluate_cross_border_case()."""
    fx_data = fx_map or _load_discovery_fx_map()
    cards = rate_cards or rates.load_rate_cards()
    mp = Decimal(str(min_profit_cny))
    mm = Decimal(str(min_margin))
    src = str(candidate.get('source_type') or '')
    cur = str(candidate.get('observed_currency') or '').strip().upper()
    obs_price = candidate.get('observed_price_local')

    is_sg = src in ('shopee_sg_list', 'tiktok_sg_video') or (cur == 'SGD' and src not in ('shopee_my_list', 'tiktok_my_video'))
    is_amazon = src in ('amazon_us_movers', 'amazon_jp_movers') or cur in ('USD', 'JPY')
    is_manual_1688 = src == 'manual_1688' or cur == 'CNY'

    meta: dict[str, Any] = {
        'is_hypothesis': True,
        'min_profit_cny': str(mp),
        'min_margin': str(mm),
        'ad_and_affiliate_rate': '0.15',
    }

    if is_sg and not is_amazon:
        mkt, mkt_cur = 'SG', 'SGD'
        fx_rate = fx_data['SGD']
        if route_status == 'passed' and obs_price is not None:
            scalar_price = Decimal(str(obs_price))
            meta.update({'market': mkt, 'pricing_basis': 'observed_sgd', 'anchor_price_local': float(scalar_price), 'currency': mkt_cur})
            tri = _solve_max_cost_triplet(market=mkt, retail_price_local=scalar_price, fx_per_cny=fx_rate, min_profit_cny=mp, min_margin=mm, rate_cards=cards)
            return tri, meta
        # SG bundle_only or TikTok SG without price -> conservative SGD 14 + dual-tier SGD 14 / 20
        t1 = _solve_max_cost_triplet(market=mkt, retail_price_local=Decimal('14'), fx_per_cny=fx_rate, min_profit_cny=mp, min_margin=mm, rate_cards=cards)
        t2 = _solve_max_cost_triplet(market=mkt, retail_price_local=Decimal('20'), fx_per_cny=fx_rate, min_profit_cny=mp, min_margin=mm, rate_cards=cards)
        meta.update({'market': mkt, 'pricing_basis': 'hypothetical_dual_tier_sgd', 'currency': mkt_cur, 'scalar_anchor_local': 14.0, 'tiers': {'SGD14': t1, 'SGD20': t2}})
        return t1, meta

    mkt, mkt_cur = 'MY', 'MYR'
    fx_rate = fx_data['MYR']
    if not is_amazon and not is_manual_1688 and route_status == 'passed' and obs_price is not None:
        scalar_price = Decimal(str(obs_price))
        meta.update({'market': mkt, 'pricing_basis': 'observed_myr', 'anchor_price_local': float(scalar_price), 'currency': mkt_cur})
        tri = _solve_max_cost_triplet(market=mkt, retail_price_local=scalar_price, fx_per_cny=fx_rate, min_profit_cny=mp, min_margin=mm, rate_cards=cards)
        return tri, meta

    # Amazon US/JP, MY bundle_only, or TikTok MY without price -> conservative RM32 scalar + RM32/RM45 dual-tier
    t32 = _solve_max_cost_triplet(market=mkt, retail_price_local=Decimal('32'), fx_per_cny=fx_rate, min_profit_cny=mp, min_margin=mm, rate_cards=cards)
    t45 = _solve_max_cost_triplet(market=mkt, retail_price_local=Decimal('45'), fx_per_cny=fx_rate, min_profit_cny=mp, min_margin=mm, rate_cards=cards)
    if is_amazon and obs_price is not None:
        p = Decimal(str(obs_price))
        if cur == 'USD' or src == 'amazon_us_movers':
            fx_to_myr = fx_data['MYR'] / fx_data['USD']
            meta['fx_estimated_myr'] = round(float(p * fx_to_myr * Decimal('0.40')), 2)
        elif cur == 'JPY' or src == 'amazon_jp_movers':
            fx_to_myr = fx_data['MYR'] / fx_data['JPY']
            meta['fx_estimated_myr'] = round(float(p * fx_to_myr * Decimal('0.50')), 2)
    meta.update({'market': mkt, 'pricing_basis': 'hypothetical_dual_tier_myr', 'currency': mkt_cur, 'scalar_anchor_local': 32.0, 'tiers': {'RM32': t32, 'RM45': t45}})
    return t32, meta


def filter_pending_candidates(
    conn: sqlite3.Connection,
    *,
    min_profit_cny: str | Decimal = '6.00',
    min_margin: str | Decimal = '0.15',
    rescan: bool = False,
) -> dict[str, int]:
    """Run deterministic risk + price + reverse-cost filter on pending candidates."""
    mp = Decimal(str(min_profit_cny))
    mm = Decimal(str(min_margin))
    if not mp.is_finite() or mp < 0:
        raise ValueError(f'min_profit_cny 必须为非负有限数，实际: {min_profit_cny}')
    if not mm.is_finite() or mm < 0 or mm >= 1:
        raise ValueError(f'min_margin 必须在 [0, 1) 范围内，实际: {min_margin}')
    rows = db.list_discovery_candidates(
        conn, status=None if rescan else 'new', limit=100000,
    )
    fx_map = _load_discovery_fx_map()
    rate_cards = rates.load_rate_cards()
    counts = {'processed': 0, 'passed': 0, 'bundle_only': 0, 'rejected': 0}

    with conn:
        for cand in rows:
            if rescan and cand.get('status') == 'promoted':
                continue
            counts['processed'] += 1
            blocked, risk_reason = detect_discovery_risks(
                str(cand.get('title') or ''),
                str(cand.get('category_bucket') or 'home_cleaning'),
            )
            if blocked:
                db.update_discovery_filter(
                    conn, int(cand['id']),
                    hard_filter_status='rejected', hard_filter_reason=risk_reason,
                    max_cost_cny_60g=None, max_cost_cny_100g=None, max_cost_cny_150g=None,
                    status='archived', commit=False,
                )
                counts['rejected'] += 1
                continue

            route_status, route_reason = route_candidate_price(
                str(cand.get('source_type') or ''),
                cand.get('observed_price_local'),
                cand.get('observed_currency'),
            )
            if route_status == 'rejected':
                db.update_discovery_filter(
                    conn, int(cand['id']),
                    hard_filter_status='rejected', hard_filter_reason=route_reason,
                    max_cost_cny_60g=None, max_cost_cny_100g=None, max_cost_cny_150g=None,
                    status='archived', commit=False,
                )
                counts['rejected'] += 1
                continue

            tri, meta = compute_reverse_cost_ceilings(
                cand, route_status=route_status,
                min_profit_cny=mp, min_margin=mm,
                fx_map=fx_map, rate_cards=rate_cards,
            )
            if tri.get(60) is not None and tri[60] <= 0:
                db.update_discovery_filter(
                    conn, int(cand['id']),
                    hard_filter_status='rejected', hard_filter_reason='non_positive_max_cost',
                    max_cost_cny_60g=tri[60], max_cost_cny_100g=tri[100], max_cost_cny_150g=tri[150],
                    status='archived', commit=False,
                )
                counts['rejected'] += 1
                continue
            raw_obj: dict[str, Any] = {}
            if cand.get('raw_payload_json'):
                try:
                    parsed = json.loads(str(cand['raw_payload_json']))
                    if isinstance(parsed, dict):
                        raw_obj = parsed
                except json.JSONDecodeError:
                    raw_obj = {'raw_text': str(cand['raw_payload_json'])}
            raw_obj['reverse_cost_meta'] = meta
            next_status = (
                str(cand.get('status'))
                if rescan and cand.get('status') in ('evaluated', 'shortlisted')
                else 'filtered'
            )
            db.update_discovery_filter(
                conn, int(cand['id']),
                hard_filter_status=route_status, hard_filter_reason=route_reason,
                max_cost_cny_60g=tri[60], max_cost_cny_100g=tri[100], max_cost_cny_150g=tri[150],
                status=next_status, raw_payload_json=json.dumps(raw_obj, ensure_ascii=False),
                commit=False,
            )
            counts[route_status] += 1
    return counts


def export_pending_candidates(conn: sqlite3.Connection, *, limit: int = 20) -> list[dict[str, Any]]:
    """Export filtered (passed + bundle_only) unevaluated candidates with reviews & cost meta."""
    if int(limit) < 1:
        raise ValueError(f'limit 必须 >= 1，实际: {limit}')
    rows = db.list_discovery_candidates(
        conn,
        status='filtered',
        hard_filter_status=('passed', 'bundle_only'),
        unevaluated_only=True,
        limit=limit,
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        detail = db.get_discovery_candidate(conn, int(row['id']))
        if detail is None:
            continue
        raw_obj: dict[str, Any] = {}
        if detail.get('raw_payload_json'):
            try:
                parsed = json.loads(str(detail['raw_payload_json']))
                if isinstance(parsed, dict):
                    raw_obj = parsed
            except json.JSONDecodeError:
                pass
        out.append({
            'candidate_id': int(detail['id']),
            'source_type': detail['source_type'],
            'category_bucket': detail['category_bucket'],
            'source_url': detail['source_url'],
            'title': detail['title'],
            'thumbnail_url': detail['thumbnail_url'],
            'observed_price_local': detail['observed_price_local'],
            'observed_currency': detail['observed_currency'],
            'observed_sales_hint': detail['observed_sales_hint'],
            'rating_score': detail['rating_score'],
            'review_count': detail['review_count'],
            'is_local_seller_hint': detail['is_local_seller_hint'],
            'hard_filter_status': detail['hard_filter_status'],
            'hard_filter_reason': detail['hard_filter_reason'],
            'max_cost_cny_60g': detail['max_cost_cny_60g'],
            'max_cost_cny_100g': detail['max_cost_cny_100g'],
            'max_cost_cny_150g': detail['max_cost_cny_150g'],
            'reverse_cost_meta': raw_obj.get('reverse_cost_meta'),
            'reviews': [
                {
                    'star_rating': r['star_rating'],
                    'review_text': r['review_text'],
                    'review_lang': r['review_lang'],
                    'review_date': r['review_date'],
                }
                for r in detail.get('reviews') or []
            ],
        })
    return out


def _safe_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _normalize_proposal(prop: dict[str, Any]) -> dict[str, Any]:
    out = dict(prop)
    if not out.get('proposal') and out.get('title'):
        out['proposal'] = str(out['title']).strip()
    if out.get('max_cost_cny') is None and out.get('max_bundle_cost_cny') is not None:
        out['max_cost_cny'] = out['max_bundle_cost_cny']
    return out


def _proposal_meets_bundle_floor(prop: dict[str, Any], *, is_sg: bool = False) -> bool:
    weight = _safe_finite_float(prop.get('assumed_weight_g'))
    if weight is None or weight <= 0 or weight > 150:
        return False
    cur = str(prop.get('target_currency') or '').strip().upper()
    local = _safe_finite_float(prop.get('target_price_local'))
    if is_sg:
        sgd = _safe_finite_float(prop.get('target_price_sgd'))
        if sgd is not None and sgd >= 12.0:
            return True
        if local is not None and cur in ('', 'SGD', 'S$') and local >= 12.0:
            return True
        return False
    myr = _safe_finite_float(prop.get('target_price_myr'))
    if myr is not None and myr >= 28.0:
        return True
    if local is not None and cur in ('', 'MYR', 'RM') and local >= 28.0:
        return True
    return False


def _validate_eval_item(conn: sqlite3.Connection, item: dict[str, Any]) -> tuple[int, dict[str, Any], str]:
    if not isinstance(item, dict):
        raise ValueError('评估记录必须是 JSON 对象')
    raw_cid = item.get('candidate_id')
    if isinstance(raw_cid, bool):
        raise ValueError('candidate_id 无效')
    cid = int(raw_cid or 0)
    cand = db.get_discovery_candidate(conn, cid)
    if cand is None:
        raise ValueError(f'candidate_id={cid} 不存在')
    if cand.get('hard_filter_status') not in ('passed', 'bundle_only'):
        raise ValueError(f"candidate_id={cid} 当前硬过滤状态为 {cand.get('hard_filter_status')}，不可写入评估")
    if cand.get('promoted_sku_id') is not None:
        raise ValueError(f'candidate_id={cid} 已晋升至下游 SKU，禁止覆盖评估')
    if item.get('is_hypothesis') not in (True, 1):
        raise ValueError(f'candidate_id={cid} 必须显式声明 is_hypothesis=true')

    scores = item.get('rubric_scores')
    if not isinstance(scores, dict):
        raise ValueError(f'candidate_id={cid} rubric_scores 必须是对象')
    keys = set(scores.keys())
    if keys == set(RUBRIC_MAX_SCORES_V2.keys()):
        active_rubric = RUBRIC_MAX_SCORES_V2
        is_v2 = True
    elif keys == set(RUBRIC_MAX_SCORES.keys()):
        active_rubric = RUBRIC_MAX_SCORES
        is_v2 = False
    else:
        raise ValueError(
            f'candidate_id={cid} rubric_scores 必须精确包含 v2 键 {sorted(RUBRIC_MAX_SCORES_V2.keys())} '
            f'或 v1 键 {sorted(RUBRIC_MAX_SCORES.keys())}'
        )
    clean_scores: dict[str, int] = {}
    for k, max_v in active_rubric.items():
        if isinstance(scores[k], bool):
            raise ValueError(f'candidate_id={cid} 维度 {k} 不能为布尔值')
        val = int(scores[k])
        if val < 0 or val > max_v:
            raise ValueError(f'candidate_id={cid} 维度 {k}={val} 超出范围 [0, {max_v}]')
        clean_scores[k] = val

    expected_total = sum(clean_scores.values())
    raw_total = item.get('total_score', -1)
    if isinstance(raw_total, bool):
        raise ValueError(f'candidate_id={cid} total_score 不能为布尔值')
    total_score = int(raw_total)
    if total_score != expected_total:
        raise ValueError(f'candidate_id={cid} total_score={total_score} 与 5 维求和 {expected_total} 不一致')

    verdict = str(item.get('verdict') or '').strip()
    if verdict not in db.VALID_DISCOVERY_VERDICTS:
        raise ValueError(f'candidate_id={cid} 无效 verdict: {verdict}')

    if is_v2:
        if clean_scores['demand_velocity'] < 10 and verdict != 'reject':
            raise ValueError(f'candidate_id={cid} 触发需求动销一票否决 (demand_velocity<10)，verdict 必须为 reject')
        if clean_scores['visual_desk_shoot'] < 8 and verdict != 'reject':
            raise ValueError(f'candidate_id={cid} 触发视觉与桌拍一票否决 (visual_desk_shoot<8)，verdict 必须为 reject')
        if clean_scores['fulfillment_margin'] < 5 and verdict != 'reject':
            raise ValueError(f'candidate_id={cid} 触发履约与成本一票否决 (fulfillment_margin<5)，verdict 必须为 reject')
    elif clean_scores['visual_contrast'] < 10 and verdict != 'reject':
        raise ValueError(f'candidate_id={cid} 触发视觉反差一票否决 (<10)，verdict 必须为 reject')
    if verdict == 'top_pick' and total_score < 75:
        raise ValueError(f'candidate_id={cid} total_score={total_score} < 75，不可标为 top_pick')
    if verdict == 'watch' and not (60 <= total_score <= 74):
        raise ValueError(f'candidate_id={cid} watch 需满足 60..74，实际 {total_score}')

    raw_proposals = item.get('upgrade_proposals') or []
    if not isinstance(raw_proposals, list):
        raise ValueError(f'candidate_id={cid} upgrade_proposals 必须是数组')
    proposals = [_normalize_proposal(p) if isinstance(p, dict) else p for p in raw_proposals]
    is_sg = str(cand.get('source_type') or '') in ('shopee_sg_list', 'tiktok_sg_video') or str(cand.get('observed_currency') or '').upper() == 'SGD'
    if cand['hard_filter_status'] == 'bundle_only' and verdict != 'reject':
        if not any(isinstance(p, dict) and _proposal_meets_bundle_floor(p, is_sg=is_sg) for p in proposals):
            raise ValueError(
                f'candidate_id={cid} 为 bundle_only，非 reject 评估必须至少含 1 个 >=RM28/SGD12 且 <=150g 的升级方案'
            )

    clean_payload = {
        'rubric_scores': clean_scores,
        'total_score': total_score,
        'verdict': verdict,
        'pain_points': list(item.get('pain_points') or []),
        'upgrade_proposals': proposals,
        'sourcing_1688_queries': list(item.get('sourcing_1688_queries') or []),
        'tiktok_hook_idea': str(item.get('tiktok_hook_idea') or '').strip(),
    }
    status_map = {'top_pick': 'shortlisted', 'watch': 'evaluated', 'reject': 'archived'}
    return cid, clean_payload, status_map[verdict]


def save_discovery_evaluations(conn: sqlite3.Connection, items: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate and upsert batch Agent evaluations into discovery_evaluations."""
    if not isinstance(items, list) or not items:
        raise ValueError('评估文件必须是非空 JSON 数组')
    deduped: dict[int, tuple[int, dict[str, Any], str]] = {}
    for it in items:
        entry = _validate_eval_item(conn, it)
        deduped[entry[0]] = entry
    counts = {'saved': 0, 'top_pick': 0, 'watch': 0, 'reject': 0}
    with conn:
        for cid, payload, cand_status in deduped.values():
            db.upsert_discovery_evaluation(conn, cid, payload, candidate_status=cand_status, commit=False)
            counts['saved'] += 1
            counts[payload['verdict']] += 1
    return counts


def _md_clean(value: Any) -> str:
    return ' '.join(str(value or '').replace('`', "'").split()).strip()


def _fmt_cny(value: Any) -> str:
    return f'¥{value}' if value is not None else '—'


def generate_discovery_brief(
    conn: sqlite3.Connection,
    *,
    top: int = 5,
    out_path: str | Path | None = None,
) -> tuple[Path, str]:
    """Generate daily discovery Markdown brief atomically and return (path, content)."""
    if int(top) < 1:
        raise ValueError(f'top 必须 >= 1，实际: {top}')
    today_str = date.today().isoformat()
    target = Path(out_path) if out_path else (paths.data_path('exports') / f'discovery_brief_{today_str}.md')
    stats = db.get_discovery_funnel_stats(conn)

    rows = conn.execute(
        """SELECT c.*, e.rubric_scores_json, e.total_score, e.verdict,
                  e.pain_points_json, e.upgrade_proposals_json,
                  e.sourcing_1688_queries_json, e.tiktok_hook_idea, e.evaluated_at
           FROM discovery_candidates c
           JOIN discovery_evaluations e ON e.candidate_id = c.id
           WHERE e.verdict IN ('top_pick', 'watch')
             AND c.hard_filter_status != 'rejected'
             AND c.status NOT IN ('archived', 'promoted')
           ORDER BY CASE e.verdict WHEN 'top_pick' THEN 0 ELSE 1 END, e.total_score DESC, c.id ASC
           LIMIT ?""",
        (int(top),),
    ).fetchall()

    lines: list[str] = [
        f'# 东南亚跨境上游机会发现简报（{today_str}）',
        '',
        f'> ⚠️ **假设声明**：{HYPOTHESIS_DISCLAIMER}',
        '',
        '## 1. 漏斗统计',
        f"- 总候选池：**{stats['total_candidates']}** 条 | 差评库：**{stats['reviews_total']}** 条",
        f"- 硬过滤结果：`passed` {stats['by_filter']['passed']} / `bundle_only` {stats['by_filter']['bundle_only']} / `rejected` {stats['by_filter']['rejected']} / `pending` {stats['by_filter']['pending']}",
        f"- 评审结论：`top_pick` {stats['by_verdict']['top_pick']} / `watch` {stats['by_verdict']['watch']} / `reject` {stats['by_verdict']['reject']} | 已晋升下游：{stats['by_status']['promoted']}",
        '',
    ]
    niche_rows = compute_niche_report(conn, min_samples=3)[:8]
    if niche_rows:
        lines.append('## 1.5 赛道需求与竞争量化总览（Top 赛道）')
        lines.append('')
        lines.extend(format_niche_report_md(niche_rows).splitlines()[2:])
        lines.append('')
    lines.extend([
        f'## 2. Top {len(rows)} 推荐机会卡',
        '',
    ])
    if not rows:
        lines.append('_暂无可推荐的 `top_pick` 或 `watch` 候选项，请先运行抓取、过滤与 Agent 评审。_')
    for idx, r in enumerate(rows, 1):
        pain_points = json.loads(r['pain_points_json'] or '[]')
        proposals = json.loads(r['upgrade_proposals_json'] or '[]')
        queries = json.loads(r['sourcing_1688_queries_json'] or '[]')
        lines.append(f"### #{idx} [ID:{r['id']}] {_md_clean(r['title'])}（{r['total_score']}分 · `{r['verdict']}`）")
        lines.append(f"- **来源 / 类目**：`{r['source_type']}` / `{r['category_bucket']}` | 过滤标签：`{r['hard_filter_status']}`")
        if r['source_url']:
            lines.append(f"- **来源链接**：{r['source_url']}")
        obs = f"{r['observed_price_local']} {r['observed_currency'] or ''}".strip() if r['observed_price_local'] is not None else '无标价（假设锚定）'
        lines.append(f"- **观察参考价 / 销量线索**：{obs} | {_md_clean(r['observed_sales_hint']) or '无'}")
        lines.append(f"- **成本红线（假设 60g / 100g / 150g）**：{_fmt_cny(r['max_cost_cny_60g'])} / {_fmt_cny(r['max_cost_cny_100g'])} / {_fmt_cny(r['max_cost_cny_150g'])}")
        raw_meta = {}
        if r['raw_payload_json']:
            try:
                raw_meta = (json.loads(r['raw_payload_json']) or {}).get('reverse_cost_meta') or {}
            except (ValueError, TypeError):
                raw_meta = {}
        tiers = raw_meta.get('tiers') if isinstance(raw_meta, dict) else None
        if isinstance(tiers, dict) and tiers:
            tier_parts = [f"{k}(100g≤¥{v.get('100', v.get(100))})" for k, v in tiers.items() if isinstance(v, dict)]
            fx_ref = f" | 汇率折算参考 RM{raw_meta['fx_estimated_myr']}" if raw_meta.get('fx_estimated_myr') else ''
            lines.append(f"- **假设双档对照**：{' / '.join(tier_parts)}{fx_ref}")
        if pain_points:
            lines.append(f"- **差评/结构痛点**：{'；'.join(str(p) for p in pain_points)}")
        for pi, prop in enumerate(proposals):
            if isinstance(prop, dict):
                p_norm = _normalize_proposal(prop)
                tp = p_norm.get('target_price_myr') or p_norm.get('target_price_sgd') or p_norm.get('target_price_local')
                tp_str = str(tp) if tp is not None else '—'
                w_str = f"{p_norm.get('assumed_weight_g')}g" if p_norm.get('assumed_weight_g') is not None else '—'
                cost_str = _fmt_cny(p_norm.get('max_cost_cny'))
                lines.append(f"- **微创新方案 {pi + 1}**：{_md_clean(p_norm.get('proposal', ''))}（目标价 `{tp_str}`，假设 `{w_str}`，成本红线 `{cost_str}`）")
        if queries:
            lines.append(f"- **1688 搜款词**：{' / '.join(_md_clean(q) for q in queries)}")
        if r['tiktok_hook_idea']:
            lines.append(f"- **TikTok 桌拍 3 秒 Hook**：{_md_clean(r['tiktok_hook_idea'])}")
        lines.append(f"- **晋升命令**：`discovery-promote {r['id']}`")
        lines.append('')

    content = '\n'.join(lines) + '\n'
    with io.atomic_text(target) as handle:
        handle.write(content)
    return target, content


def promote_discovery_candidate(
    conn: sqlite3.Connection,
    candidate_id: int,
    *,
    proposal_index: int = 0,
    name_zh: str | None = None,
) -> dict[str, Any]:
    """Promote an evaluated, approved discovery candidate into downstream `skus` (D5)."""
    detail = db.get_discovery_candidate(conn, int(candidate_id))
    if detail is None:
        raise ValueError(f'candidate_id={candidate_id} 不存在')
    if detail.get('promoted_sku_id') is not None:
        sku_exists = conn.execute('SELECT 1 FROM skus WHERE id = ?', (int(detail['promoted_sku_id']),)).fetchone()
        if sku_exists is not None:
            return {
                'already_promoted': True,
                'candidate_id': int(detail['id']),
                'sku_id': int(detail['promoted_sku_id']),
                'stage': 'sourcing',
            }
    if detail.get('hard_filter_status') not in ('passed', 'bundle_only') or detail.get('status') == 'archived':
        raise ValueError(f"candidate_id={candidate_id} 当前状态不可晋升（hard_filter={detail.get('hard_filter_status')}, status={detail.get('status')}）")
    ev = detail.get('evaluation')
    if ev is None:
        raise ValueError(f'candidate_id={candidate_id} 尚未完成 Agent 评估，禁止晋升')
    if ev.get('verdict') == 'reject':
        raise ValueError(f'candidate_id={candidate_id} 评估结论为 reject，禁止晋升')

    proposals = json.loads(ev.get('upgrade_proposals_json') or '[]')
    chosen_prop: dict[str, Any] = {}
    if isinstance(proposals, list) and proposals:
        if proposal_index < 0 or proposal_index >= len(proposals):
            raise ValueError(f'proposal_index={proposal_index} 越界（共 {len(proposals)} 个方案）')
        if isinstance(proposals[proposal_index], dict):
            chosen_prop = _normalize_proposal(proposals[proposal_index])

    pain_points = json.loads(ev.get('pain_points_json') or '[]')
    queries_1688 = json.loads(ev.get('sourcing_1688_queries_json') or '[]')
    raw_w = chosen_prop.get('assumed_weight_g')
    parsed_w = _safe_finite_float(raw_w)
    if parsed_w is None and raw_w is not None:
        mw = re.search(r'(\d+(?:\.\d+)?)', str(raw_w))
        parsed_w = float(mw.group(1)) if mw else None
    weight_g = int(parsed_w) if parsed_w is not None and 10 <= parsed_w <= 300 else 100

    title = str(detail['title']).strip()
    resolved_name_zh = (name_zh or '').strip() or str(chosen_prop.get('proposal') or title)[:80]
    slug = importer._make_slug(f"disc-{detail['id']}", title)

    notes_lines = [
        '[HYPOTHESIS - NOT VERIFIED] 来自上游 sea-product-discovery 晋升，价格/克重/成本均为假设，须先走 1688 以图搜款 + 变体核价 + 6 项硬门禁。',
        f"来源类型: {detail['source_type']} | 候选 ID: {detail['id']} | 评分: {ev['total_score']} ({ev['verdict']})",
        f"来源链接: {detail.get('source_url') or '无'}",
        f"观察参考价: {detail.get('observed_price_local')} {detail.get('observed_currency') or ''} | 销量线索: {detail.get('observed_sales_hint') or '无'}",
        f"假设成本红线 (60g/100g/150g): ¥{detail.get('max_cost_cny_60g')} / ¥{detail.get('max_cost_cny_100g')} / ¥{detail.get('max_cost_cny_150g')}",
        f"选定微创新方案 (#{proposal_index}): {chosen_prop.get('proposal') or '无'}",
        f"差评/痛点: {'；'.join(str(p) for p in pain_points) or '无'}",
        f"1688 搜款词: {' / '.join(str(q) for q in queries_1688) or '无'}",
        f"TikTok 桌拍 Hook: {ev.get('tiktok_hook_idea') or '无'}",
    ]
    tags = ['discovery', str(detail['category_bucket']), str(ev['verdict'])] + [str(q) for q in queries_1688[:3]]

    with conn:
        sku_id = db.upsert_sku(
            conn,
            {
                'slug': slug,
                'name_zh': resolved_name_zh,
                'name_en': title[:200],
                'category': str(detail['category_bucket']),
                'stage': 'sourcing',
                'source_channel': f"discovery:{detail['source_type']}",
                'weight_g': weight_g,
                'weight_status': 'estimated',
                'image_url': detail.get('thumbnail_url'),
                'notes': '\n'.join(notes_lines),
                'tags': tags,
            },
            commit=False,
        )
        db.mark_discovery_promoted(conn, int(detail['id']), sku_id, commit=False)

    return {
        'already_promoted': False,
        'candidate_id': int(detail['id']),
        'sku_id': int(sku_id),
        'slug': slug,
        'stage': 'sourcing',
        'note': '已建档至 skus（stage=sourcing），未写入 market_listings/supplier_quotes；Web 工作台查看请将市场切至「全部五国」或运行 db-list --stage sourcing（不带 --market）。',
    }


SEED_KEYWORDS: dict[str, dict[str, list[str]]] = {
    'home_cleaning': {
        'shopee_my': ['berus celah tingkap', 'silicone sink splash guard', 'microfiber window blind brush', 'drain hair catcher silicone'],
        'shopee_sg': ['crevice cleaning brush', 'kitchen silicone squeegee', 'lint roller reusable', 'gap dust cleaner'],
        'tiktok': ['racuntiktok cleaning', 'barangviral rumah', 'kitchen cleaning hack malaysia', 'window groove brush'],
    },
    'pet_supplies': {
        'shopee_my': ['sikat bulu kucing', 'pet hair remover roller', 'silicone pet lick mat', 'cat grooming glove'],
        'shopee_sg': ['pet fur remover brush', 'cat deshedding comb', 'dog paw cleaner silicone', 'pet slow feeder mat'],
        'tiktok': ['racuntiktok kucing', 'pet hair remover viral', 'kucing malaysia', 'cat grooming hack'],
    },
}


def build_seed_queries(category: str = 'all') -> list[dict[str, str]]:
    cats = list(db.VALID_DISCOVERY_CATEGORIES) if category == 'all' else [category]
    for c in cats:
        if c not in db.VALID_DISCOVERY_CATEGORIES:
            raise ValueError(f'无效 category: {c}')
    seeds: list[dict[str, str]] = []
    for c in cats:
        bucket = SEED_KEYWORDS[c]
        for kw in bucket['shopee_my']:
            q = quote_plus(kw)
            seeds.append({
                'category_bucket': c,
                'source_type': 'shopee_my_list',
                'keyword': kw,
                'url': f'https://shopee.com.my/search?keyword={q}&minPrice=25&maxPrice=65',
            })
        for kw in bucket['shopee_sg']:
            q = quote_plus(kw)
            seeds.append({
                'category_bucket': c,
                'source_type': 'shopee_sg_list',
                'keyword': kw,
                'url': f'https://shopee.sg/search?keyword={q}&minPrice=12&maxPrice=35',
            })
        for kw in bucket['tiktok']:
            q = quote_plus(kw)
            seeds.append({
                'category_bucket': c,
                'source_type': 'tiktok_my_video',
                'keyword': kw,
                'url': f'https://www.tiktok.com/search?q={q}',
            })
    return seeds


_ISO_DATE_RE = re.compile(r'\b(20\d{2}-\d{2}-\d{2})\b')


def summarize_review_recency(reviews: list[dict[str, Any]], *, today: date | None = None) -> tuple[int | None, str | None]:
    """Return (recent_30d_count, latest_iso_date) from review_date strings."""
    ref = today or date.today()
    cutoff = ref - timedelta(days=30)
    dates: list[date] = []
    for rev in reviews:
        if not isinstance(rev, dict):
            continue
        m = _ISO_DATE_RE.search(str(rev.get('review_date') or ''))
        if not m:
            continue
        try:
            dates.append(date.fromisoformat(m.group(1)))
        except ValueError:
            continue
    if not dates:
        return None, None
    latest = max(dates)
    recent_30d = sum(1 for d in dates if d >= cutoff)
    return recent_30d, latest.isoformat()


def _opt_nonneg_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        n = int(float(s))
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def ingest_discovery_payload(conn: sqlite3.Connection, payload: dict[str, Any] | list[dict[str, Any]]) -> dict[str, Any]:
    """Unified JSON ingestion for CLI/Chrome DevTools (supports list, reviews, or batch array)."""
    if isinstance(payload, list):
        total = {'mode': 'batch', 'batches': 0, 'inserted': 0, 'deduped': 0, 'reviews_inserted': 0, 'reviews_deduped': 0, 'candidate_ids': []}
        for entry in payload:
            res = ingest_discovery_payload(conn, entry)
            total['batches'] += 1
            for k in ('inserted', 'deduped', 'reviews_inserted', 'reviews_deduped'):
                total[k] += int(res.get(k, 0))
            total['candidate_ids'].extend(res.get('candidate_ids') or [])
        return total
    if not isinstance(payload, dict):
        raise ValueError('发现入库 JSON 必须是对象或对象数组')
    mode = str(payload.get('mode') or '').strip()
    if mode == 'batch':
        entries = payload.get('batches') or payload.get('items')
        if not isinstance(entries, list) or not entries:
            raise ValueError('batch 模式需要非空 batches 数组')
        return ingest_discovery_payload(conn, entries)
    if mode not in ('list', 'reviews'):
        raise ValueError(f'无效 mode: {mode}（仅支持 list / reviews / batch）')
    category_bucket = str(payload.get('category_bucket') or '').strip()
    if category_bucket not in db.VALID_DISCOVERY_CATEGORIES:
        raise ValueError(f'无效 category_bucket: {category_bucket}')

    search_kw = ' '.join(str(payload.get('search_keyword') or '').split()).strip().lower()[:120] or extract_search_keyword(payload.get('page_url'))
    inserted = deduped = reviews_inserted = reviews_deduped = 0
    candidate_ids: list[int] = []

    if mode == 'list':
        items = payload.get('items')
        if not isinstance(items, list) or not items:
            raise ValueError('list 模式需要非空 items 数组')
        default_src = str(payload.get('source_type') or '').strip()
        with conn:
            for item in items:
                if not isinstance(item, dict):
                    continue
                src = str(item.get('source_type') or default_src).strip()
                title = ' '.join(str(item.get('title') or '').split()).strip()
                if not title or src not in db.VALID_DISCOVERY_SOURCE_TYPES:
                    continue
                src_url = io.safe_http_url(item.get('source_url')) if item.get('source_url') else None
                thumb = io.safe_http_url(item.get('thumbnail_url')) if item.get('thumbnail_url') else None
                sales_hint = str(item.get('observed_sales_hint') or '').strip()[:80] or None
                item_kw = ' '.join(str(item.get('search_keyword') or '').split()).strip().lower()[:120] or search_kw
                cid, was_ins = db.upsert_discovery_candidate(
                    conn,
                    {
                        'dedupe_key': make_dedupe_key(src, src_url, title),
                        'source_type': src, 'category_bucket': category_bucket,
                        'source_url': canonicalize_source_url(src, src_url) or src_url,
                        'title': title[:300], 'thumbnail_url': thumb,
                        'observed_price_local': _safe_finite_float(item.get('observed_price_local')),
                        'observed_currency': str(item.get('observed_currency') or '').strip().upper() or None,
                        'observed_sales_hint': sales_hint,
                        'rating_score': _safe_finite_float(item.get('rating_score')),
                        'review_count': _opt_nonneg_int(item.get('review_count')),
                        'is_local_seller_hint': int(bool(item['is_local_seller_hint'])) if item.get('is_local_seller_hint') is not None else None,
                        'search_keyword': item_kw,
                        'shop_id': str(item.get('shop_id') or '').strip() or extract_shop_id(src, src_url),
                        'sales_count_est': _opt_nonneg_int(item.get('sales_count_est')) if item.get('sales_count_est') is not None else parse_sales_count_est(sales_hint),
                        'recent_30d_reviews': _opt_nonneg_int(item.get('recent_30d_reviews')),
                        'latest_review_date': str(item.get('latest_review_date') or '').strip()[:20] or None,
                        'raw_payload_json': item,
                    },
                    commit=False,
                )
                candidate_ids.append(cid)
                inserted += 1 if was_ins else 0
                deduped += 0 if was_ins else 1
        if not candidate_ids:
            raise ValueError('list 模式未包含任何有效候选项')
    else:
        product = payload.get('product') or {}
        reviews = payload.get('reviews') or []
        if not isinstance(product, dict) or not isinstance(reviews, list):
            raise ValueError('reviews 模式需要 product 对象与 reviews 数组')
        src = str(product.get('source_type') or payload.get('source_type') or '').strip()
        title = ' '.join(str(product.get('title') or '').split()).strip()
        src_url = io.safe_http_url(product.get('source_url') or payload.get('page_url'))
        if src not in db.VALID_DISCOVERY_SOURCE_TYPES or not title or not src_url:
            raise ValueError('reviews 模式缺少合法的 source_type / title / source_url')
        rec_30d, latest_dt = summarize_review_recency(reviews)
        if product.get('recent_30d_reviews') is not None:
            rec_30d = _opt_nonneg_int(product.get('recent_30d_reviews'))
        if product.get('latest_review_date'):
            latest_dt = str(product.get('latest_review_date')).strip()[:20]
        sales_hint = str(product.get('observed_sales_hint') or '').strip()[:80] or None
        with conn:
            cid, was_ins = db.upsert_discovery_candidate(
                conn,
                {
                    'dedupe_key': make_dedupe_key(src, src_url, title),
                    'source_type': src, 'category_bucket': category_bucket,
                    'source_url': canonicalize_source_url(src, src_url) or src_url,
                    'title': title[:300],
                    'thumbnail_url': io.safe_http_url(product.get('thumbnail_url')) if product.get('thumbnail_url') else None,
                    'observed_price_local': _safe_finite_float(product.get('observed_price_local')),
                    'observed_currency': str(product.get('observed_currency') or '').strip().upper() or None,
                    'observed_sales_hint': sales_hint,
                    'search_keyword': search_kw,
                    'shop_id': str(product.get('shop_id') or '').strip() or extract_shop_id(src, src_url),
                    'sales_count_est': _opt_nonneg_int(product.get('sales_count_est')) if product.get('sales_count_est') is not None else parse_sales_count_est(sales_hint),
                    'recent_30d_reviews': rec_30d,
                    'latest_review_date': latest_dt,
                },
                commit=False,
                preserve_existing_listing=True,
            )
            candidate_ids.append(cid)
            inserted, deduped = (1, 0) if was_ins else (0, 1)
            reviews_inserted, reviews_deduped = db.insert_discovery_reviews(conn, cid, reviews[:200], commit=False)
    return {
        'mode': mode, 'inserted': inserted, 'deduped': deduped,
        'reviews_inserted': reviews_inserted, 'reviews_deduped': reviews_deduped,
        'candidate_ids': candidate_ids,
    }


def compute_niche_report(
    conn: sqlite3.Connection,
    *,
    category: str | None = None,
    source_type: str | None = None,
    min_samples: int = 3,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Aggregate candidates by (source_type, category_bucket, search_keyword) and score 6 hard metrics."""
    clauses: list[str] = []
    params: list[Any] = []
    if category and category != 'all':
        clauses.append('c.category_bucket = ?')
        params.append(category)
    if source_type and source_type != 'all':
        clauses.append('c.source_type = ?')
        params.append(source_type)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ''
    rows = conn.execute(
        f"""SELECT c.*, (SELECT COUNT(*) FROM discovery_reviews r WHERE r.candidate_id = c.id) AS rev_cnt
            FROM discovery_candidates c {where_sql} ORDER BY c.id ASC""",
        params,
    ).fetchall()
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for r in rows:
        d = dict(r)
        kw = str(d.get('search_keyword') or '').strip() or '(未标关键词)'
        groups.setdefault((str(d['source_type']), str(d['category_bucket']), kw), []).append(d)

    ref_day = today or date.today()
    report: list[dict[str, Any]] = []
    for (src, cat, kw), items in groups.items():
        if len(items) < int(min_samples):
            continue
        is_sg = src in ('shopee_sg_list', 'tiktok_sg_video')
        sweet_lo, sweet_hi, low_cut = (12.0, 30.0, 8.0) if is_sg else (28.0, 65.0, 18.0)

        # Exclude product-risk/drift-rejected items from demand & competition metrics
        eligible_items = [
            it for it in items
            if not (
                it.get('hard_filter_status') == 'rejected'
                and str(it.get('hard_filter_reason') or '') not in _PRICE_ONLY_REJECT_REASONS
            )
        ]
        eligible_count = len(eligible_items)

        # Shop-level sales aggregation for breadth & CR3 (non-risk items only)
        shop_sales: dict[str, int] = {}
        shop_local: dict[str, int | None] = {}
        for it in eligible_items:
            sid = str(it.get('shop_id') or f"item:{it['id']}")
            s_val = it.get('sales_count_est')
            if s_val is None:
                s_val = parse_sales_count_est(it.get('observed_sales_hint'))
            s_int = int(s_val) if s_val is not None else 0
            shop_sales[sid] = shop_sales.get(sid, 0) + s_int
            if sid not in shop_local or it.get('is_local_seller_hint') is not None:
                shop_local[sid] = it.get('is_local_seller_hint')

        active_shops_ge50 = sum(1 for v in shop_sales.values() if v >= 50)
        sorted_sales = sorted([v for v in shop_sales.values() if v > 0], reverse=True)
        top5_sales_median = round(statistics.median(sorted_sales[:5]), 1) if sorted_sales else 0.0
        max_sales = sorted_sales[0] if sorted_sales else 0
        total_sales = sum(sorted_sales)
        ranked_shops = sorted(shop_sales.items(), key=lambda kv: kv[1], reverse=True)
        cr3_share = round(sum(v for _, v in ranked_shops[:3]) / total_sales, 3) if total_sales > 0 else None
        top3_all_local = len(ranked_shops) >= 3 and all(shop_local.get(sid) == 1 for sid, _ in ranked_shops[:3])

        # Cross-border share among top-15 selling non-risk items with known local hint
        top15 = sorted(eligible_items, key=lambda x: int(x.get('sales_count_est') or 0), reverse=True)[:15]
        known_loc = [x for x in top15 if x.get('is_local_seller_hint') is not None]
        cb_share = round(sum(1 for x in known_loc if int(x['is_local_seller_hint']) == 0) / len(known_loc), 3) if known_loc else None

        # Price health (weighted to selling non-risk items, keeping price-band rejects so low_price_war fires)
        priced_selling = [float(x['observed_price_local']) for x in eligible_items if x.get('observed_price_local') is not None and int(x.get('sales_count_est') or 0) > 0]
        priced_all = priced_selling or [float(x['observed_price_local']) for x in eligible_items if x.get('observed_price_local') is not None]
        median_price = round(statistics.median(priced_all), 2) if priced_all else None
        sweet_share = round(sum(1 for p in priced_all if sweet_lo <= p <= sweet_hi) / len(priced_all), 3) if priced_all else None
        low_share = round(sum(1 for p in priced_all if p < low_cut) / len(priced_all), 3) if priced_all else None

        # Cost ceilings among non-rejected items
        c100_list = [float(x['max_cost_cny_100g']) for x in items if x.get('hard_filter_status') != 'rejected' and x.get('max_cost_cny_100g') is not None]
        c150_list = [float(x['max_cost_cny_150g']) for x in items if x.get('hard_filter_status') != 'rejected' and x.get('max_cost_cny_150g') is not None]
        med_c100 = round(statistics.median(c100_list), 2) if c100_list else None
        med_c150 = round(statistics.median(c150_list), 2) if c150_list else None

        # Depth & freshness
        text_revs = sum(int(x.get('rev_cnt') or 0) for x in items)
        rec30_vals = [int(x['recent_30d_reviews']) for x in items if x.get('recent_30d_reviews') is not None]
        max_rec30 = max(rec30_vals) if rec30_vals else None
        latest_dates = [str(x['latest_review_date'])[:10] for x in items if x.get('latest_review_date')]
        latest_dt = max(latest_dates) if latest_dates else None
        days_since_latest = None
        if latest_dt:
            try:
                days_since_latest = (ref_day - date.fromisoformat(latest_dt)).days
            except ValueError:
                days_since_latest = None

        # Hard vetoes & 50-point deterministic market score (30 demand + 20 competition/pricing)
        vetoes: list[str] = []
        if eligible_count < int(min_samples):
            vetoes.append('category_drift_or_risk_filtered')
        if src.startswith('shopee'):
            if active_shops_ge50 < 3 or max_sales < 100:
                vetoes.append('pseudo_demand_low_sales')
            if cr3_share is not None and cr3_share > 0.75 and top3_all_local:
                vetoes.append('local_monopoly_cr3')
            if median_price is not None and median_price < low_cut and (low_share or 0) > 0.70:
                vetoes.append('low_price_war')
        if med_c100 is not None and med_c100 < 8.0:
            vetoes.append('cost_ceiling_below_8cny')
        if days_since_latest is not None and days_since_latest > 60 and (max_rec30 or 0) < 3:
            vetoes.append('stale_demand_over_60d')

        demand_pts = 0
        demand_pts += 10 if active_shops_ge50 >= 5 else (5 if active_shops_ge50 >= 3 else 0)
        demand_pts += 10 if (top5_sales_median >= 200 and max_sales >= 500) else (6 if top5_sales_median >= 100 else 0)
        demand_pts += 10 if (max_rec30 or 0) >= 10 else (5 if (max_rec30 is None and max_sales >= 200) or (max_rec30 or 0) >= 4 else 0)

        comp_pts = 0
        if cr3_share is not None:
            comp_pts += 7 if 0.30 <= cr3_share <= 0.65 else (4 if cr3_share < 0.75 else 0)
        if cb_share is not None:
            comp_pts += 6 if cb_share >= 0.20 else (3 if cb_share >= 0.10 else 0)
        if median_price is not None:
            comp_pts += 7 if (median_price >= sweet_lo and (sweet_share or 0) >= 0.40) else (4 if median_price >= sweet_lo else 0)

        market_score_50 = demand_pts + comp_pts
        if vetoes:
            verdict = 'reject'
        elif market_score_50 >= 32 and (med_c100 is None or med_c100 >= 12.0):
            verdict = 'pass_ready' if text_revs >= 15 and (max_rec30 or 0) >= 10 else 'pass_needs_reviews'
        else:
            verdict = 'watch'

        pdp_candidates = [
            x for x in items
            if x.get('hard_filter_status') != 'rejected' and x.get('source_url') and int(x.get('rev_cnt') or 0) < 5
        ]
        pdp_candidates.sort(key=lambda x: int(x.get('sales_count_est') or 0), reverse=True)
        top_pdp_targets = [
            {'candidate_id': int(x['id']), 'sales_count_est': x.get('sales_count_est'), 'price': x.get('observed_price_local'), 'url': x['source_url']}
            for x in pdp_candidates[:5]
        ]

        report.append({
            'source_type': src, 'category_bucket': cat, 'search_keyword': kw,
            'sample_count': len(items),
            'eligible_count': eligible_count,
            'active_shops_ge50': active_shops_ge50,
            'top5_sales_median': top5_sales_median,
            'max_sales': max_sales,
            'cr3_share': cr3_share,
            'crossborder_share_top15': cb_share,
            'sweet_spot_median_price': median_price,
            'sweet_spot_share': sweet_share,
            'median_max_cost_100g': med_c100,
            'median_max_cost_150g': med_c150,
            'text_reviews_total': text_revs,
            'max_recent_30d_reviews': max_rec30,
            'latest_review_date': latest_dt,
            'demand_score_30': demand_pts,
            'competition_score_20': comp_pts,
            'market_score_50': market_score_50,
            'vetoes': vetoes,
            'verdict': verdict,
            'top_pdp_targets': top_pdp_targets,
        })

    order_map = {'pass_ready': 0, 'pass_needs_reviews': 1, 'watch': 2, 'reject': 3}
    report.sort(key=lambda x: (order_map.get(x['verdict'], 9), -x['market_score_50'], -x['active_shops_ge50']))
    return report


def format_niche_report_md(report: list[dict[str, Any]]) -> str:
    lines = [
        '# 赛道需求与竞争量化报告（Niche Demand Scorecard）',
        '',
        '| 赛道关键词 | 来源 / 品类 | 样本 | 动销店(≥50) | Top5中位/最高 | CR3 | 跨境占比 | 中位价(甜区占比) | 100g/150g上限 | 差评数/30d新评 | 市场硬分(/50) | 结论 |',
        '| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |',
    ]
    if not report:
        lines.append('| _暂无达到最小样本量的赛道_ | — | 0 | — | — | — | — | — | — | — | — | — |')
        return '\n'.join(lines) + '\n'
    for r in report:
        cr3 = f"{r['cr3_share']*100:.0f}%" if r['cr3_share'] is not None else '—'
        cb = f"{r['crossborder_share_top15']*100:.0f}%" if r['crossborder_share_top15'] is not None else '—'
        sw = f"{r['sweet_spot_median_price']} ({r['sweet_spot_share']*100:.0f}%)" if r['sweet_spot_median_price'] is not None and r['sweet_spot_share'] is not None else '—'
        cost = f"¥{r['median_max_cost_100g']}/¥{r['median_max_cost_150g']}" if r['median_max_cost_100g'] is not None else '—'
        revs = f"{r['text_reviews_total']} / {r['max_recent_30d_reviews'] if r['max_recent_30d_reviews'] is not None else '待抓'}"
        lines.append(
            f"| `{_md_clean(r['search_keyword'])}` | `{r['source_type']}` / `{r['category_bucket']}` | {r['sample_count']} | "
            f"{r['active_shops_ge50']} | {r['top5_sales_median']}/{r['max_sales']} | {cr3} | {cb} | {sw} | {cost} | {revs} | **{r['market_score_50']}** | `{r['verdict']}` |"
        )
    return '\n'.join(lines) + '\n'


_APIFY_SOURCE_MAP: dict[tuple[str, str], str] = {
    ('MY', 'shopee'): 'shopee_my_list',
    ('SG', 'shopee'): 'shopee_sg_list',
    ('MY', 'tiktok'): 'tiktok_my_video',
    ('SG', 'tiktok'): 'tiktok_sg_video',
}

_CSV_COL_ALIASES: dict[str, tuple[str, ...]] = {
    'title': ('title', 'name', 'product_title', 'product_name', 'product name', 'item name', 'listing title', '商品标题', '商品名称', '产品标题', '产品名称', '标题'),
    'url': ('source_url', 'url', 'product_url', 'product url', 'item url', 'listing url', 'link', 'shopee链接', '商品链接', '产品链接', '详情页链接', '详情链接', '链接'),
    'image_url': ('thumbnail_url', 'image_url', 'image url', 'image', 'thumbnail', '主图', '商品主图', '商品图片', '图片链接'),
    'price_local': (
        'observed_price_local', '当地售价', '折后价', '折扣价', '现价', '促销价', '最低价',
        'selling price', 'local price', 'sale_price', 'price_local', 'price', '售价', '商品售价', '价格', '单价',
        'original price', '原价',
    ),
    'currency': ('observed_currency', 'currency', '币种', '货币'),
    'monthly_sales': (
        '近30天销量', '30天销量', '月销量', '近30日销量', '30日销量', '近30天出单量', '月售', '30天出单',
        'monthly_sales', 'monthly sales', 'monthly sold', 'sold (30d)', '30-day sales', 'units sold (last 30 days)',
        'observed_sales_hint', 'sales_count_est', '月销', 'sales', 'sold', '销量', '已售',
    ),
    'cumulative_sales': ('总销量', '累计销量', '历史销量', '历史总销量', 'historical sold', 'total sold', 'cumulative sales'),
    'seller_type': ('店铺类型', '卖家类型', '本土/跨境', 'shop type', 'seller type', 'is_local_seller_hint', 'is_local', '本土'),
    'location': ('发货地', '所在地', '货源地', 'ship from', 'ship_from', 'location', 'origin'),
    'keyword': ('search_keyword', 'keyword', '关键词', '搜索词'),
    'shop_id': ('shop_id', 'shop id', 'seller_id', '店铺id', '卖家id'),
}
_LOCAL_WAREHOUSE_OR_SHOP_RE = re.compile(r'(?:海外仓|本土仓|本地仓|本土店|本地店)', re.I)
_OVERSEAS_LOC_RE = re.compile(
    r'(?:跨境店|跨境|中国大陆|中国发货|中国台湾|海外|cross[-_\s]?border|overseas|mainland|\bchina\b)',
    re.I,
)
_LOCAL_LOC_RE = re.compile(
    r'(?:本土|本地|马来西亚|新加坡|雪兰莪|吉隆坡|槟城|柔佛|\b(?:local|domestic|malaysia|selangor|kuala\s*lumpur|penang|pulau\s*pinang|johor|singapore)\b)',
    re.I,
)


def fetch_discovery_apify(
    conn: sqlite3.Connection,
    *,
    market: str,
    platform: str,
    keyword: str,
    category_bucket: str,
    limit: int = 30,
    refresh: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Fetch Shopee/TikTok MY/SG discovery list via cloud Apify (zero personal account risk)."""
    from .collectors.apify_client import apify_fetch_discovery_items

    if category_bucket not in db.VALID_DISCOVERY_CATEGORIES:
        raise ValueError(f'无效 category_bucket: {category_bucket}')
    mkt, plat = str(market).strip().upper(), str(platform).strip().lower()
    src_type = _APIFY_SOURCE_MAP.get((mkt, plat))
    if not src_type:
        raise ValueError(f'上游发现暂不支持 {mkt}/{plat}（仅支持 MY/SG 的 shopee 或 tiktok）')
    res = apify_fetch_discovery_items(
        conn, market=mkt, platform=plat, keyword=keyword,
        limit=limit, refresh=refresh, dry_run=dry_run,
    )
    if dry_run:
        return {**res, 'source_type': src_type, 'category_bucket': category_bucket}
    raw_items = res.get('items') or []
    discovery_items = []
    for it in raw_items:
        sales_val = it.get('monthly_sales')
        sales_hint = str(it.get('sales_raw') or (f'月销 {sales_val}' if sales_val is not None else '')).strip() or None
        discovery_items.append({
            'source_type': src_type,
            'source_url': it.get('url'),
            'title': it.get('title'),
            'thumbnail_url': it.get('image_url'),
            'observed_price_local': _safe_finite_float(it.get('price_local')),
            'observed_currency': it.get('currency'),
            'observed_sales_hint': sales_hint,
            'sales_count_est': int(sales_val) if sales_val is not None else parse_sales_count_est(sales_hint),
        })
    ingest_res = {'inserted': 0, 'deduped': 0, 'candidate_ids': []}
    if discovery_items:
        ingest_res = ingest_discovery_payload(conn, {
            'mode': 'list',
            'category_bucket': category_bucket,
            'source_type': src_type,
            'search_keyword': ' '.join(str(keyword).split()).strip().lower()[:120],
            'items': discovery_items,
        })
    return {
        'dry_run': False,
        'market': mkt,
        'platform': plat,
        'source_type': src_type,
        'category_bucket': category_bucket,
        'keyword': res.get('keyword'),
        'cache_hit': res.get('cache_hit'),
        'items_returned': res.get('items_returned'),
        'used_usd': res.get('used_usd'),
        'limit_usd': res.get('limit_usd'),
        'remaining_usd': res.get('remaining_usd'),
        'inserted': ingest_res['inserted'],
        'deduped': ingest_res['deduped'],
    }


def _parse_local_flag(val: Any) -> bool | None:
    s = str(val or '').strip()
    if not s:
        return None
    low = s.lower()
    if low in ('1', 'true', 'yes', 'y', '是', '本土', '本土店', '本地', '本地店', '本地仓', '海外仓', 'local', 'domestic'):
        return True
    if low in ('0', 'false', 'no', 'n', '否', '跨境', '跨境店', '海外', 'overseas', 'cross-border', 'crossborder'):
        return False
    if _LOCAL_WAREHOUSE_OR_SHOP_RE.search(s):
        return True
    if _OVERSEAS_LOC_RE.search(s):
        return False
    if _LOCAL_LOC_RE.search(s):
        return True
    return None


def import_discovery_csv(
    conn: sqlite3.Connection,
    file_path: str | Path,
    *,
    category_bucket: str,
    source_type: str,
    search_keyword: str | None = None,
    preset: str = 'auto',
) -> dict[str, Any]:
    """Import third-party/seller-center CSV or TSV into discovery_candidates (is_hypothesis=1)."""
    import csv

    if category_bucket not in db.VALID_DISCOVERY_CATEGORIES:
        raise ValueError(f'无效 category_bucket: {category_bucket}')
    if source_type not in db.VALID_DISCOVERY_SOURCE_TYPES:
        raise ValueError(f'无效 source_type: {source_type}')
    path = Path(file_path)
    text = importer._decode_text(path.read_bytes())
    lines = text.splitlines()
    if not lines:
        raise ValueError('CSV/TSV 文件为空')
    delim = '\t' if path.suffix.lower() == '.tsv' or '\t' in lines[0] else ','
    reader = csv.DictReader(lines, delimiter=delim)
    if not reader.fieldnames:
        raise ValueError('CSV/TSV 文件缺少表头')
    col_map, detected_preset = importer.resolve_csv_headers(
        list(reader.fieldnames), preset=preset, base_aliases=_CSV_COL_ALIASES,
    )
    if 'title' not in col_map:
        raise ValueError('CSV/TSV 缺少标题列（支持 title / name / 商品标题 / 产品名称）')
    default_cur = 'SGD' if source_type in ('shopee_sg_list', 'tiktok_sg_video') else ('MYR' if source_type in ('shopee_my_list', 'tiktok_my_video') else None)
    price_header_cur = importer.extract_currency_from_text(col_map.get('price_local') or '')
    items: list[dict[str, Any]] = []
    for row in reader:
        title = str(row.get(col_map['title']) or '').strip()
        if not title:
            continue
        raw_price_cell = str(row.get(col_map.get('price_local', '')) or '').strip()
        parsed_price_dec, price_sym_cur = importer.parse_price_local(raw_price_cell)
        observed_price = float(parsed_price_dec) if parsed_price_dec is not None else None
        observed_cur = (
            str(row.get(col_map.get('currency', '')) or '').strip().upper()
            or price_sym_cur
            or price_header_cur
            or default_cur
        )
        raw_sales = (
            str(row.get(col_map.get('monthly_sales', '')) or '').strip()
            or str(row.get(col_map.get('cumulative_sales', '')) or '').strip()
        )
        local_flag = _parse_local_flag(row.get(col_map.get('seller_type', '')))
        if local_flag is None:
            local_flag = _parse_local_flag(row.get(col_map.get('location', '')))
        items.append({
            'source_type': source_type,
            'source_url': str(row.get(col_map.get('url', '')) or '').strip() or None,
            'title': title,
            'thumbnail_url': str(row.get(col_map.get('image_url', '')) or '').strip() or None,
            'observed_price_local': observed_price,
            'observed_currency': observed_cur,
            'observed_sales_hint': raw_sales or None,
            'sales_count_est': parse_sales_count_est(raw_sales),
            'is_local_seller_hint': local_flag,
            'search_keyword': str(row.get(col_map.get('keyword', '')) or '').strip() or search_keyword,
            'shop_id': str(row.get(col_map.get('shop_id', '')) or '').strip() or None,
        })
    if not items:
        raise ValueError('CSV/TSV 中未读取到有效候选商品行')
    res = ingest_discovery_payload(conn, {
        'mode': 'list',
        'category_bucket': category_bucket,
        'source_type': source_type,
        'search_keyword': search_keyword,
        'items': items,
    })
    res['detected_preset'] = detected_preset
    return res

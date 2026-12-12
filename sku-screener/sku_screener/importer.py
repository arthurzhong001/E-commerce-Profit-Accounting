"""Idempotent importer for quick-screen JSON, discovery snapshots, and 3rd-party CSV/TSV."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
import sqlite3
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .db import upsert_market_listing, upsert_sku, upsert_supplier_quote
from .paths import PROJECT_ROOT
from .rates import PRICE_CONFIDENCE_VALUES

MARKET_CURRENCIES = {'SG': 'SGD', 'MY': 'MYR', 'PH': 'PHP', 'TH': 'THB', 'VN': 'VND'}
CURRENCY_TO_MARKET = {cur: mkt for mkt, cur in MARKET_CURRENCIES.items()}
CSV_PRESETS_PATH = PROJECT_ROOT / 'configs' / 'csv_vendor_presets.json'
VALID_CSV_PRESETS = ('auto', 'zhixia', 'dianba', 'xiapu', 'shopee_seller', 'kalodata', 'fastmoss')
_CSV_PRESETS_CACHE: dict[str, dict[str, Any]] | None = None

PLATFORM_ALIASES = {
    'shopee': 'shopee',
    '虾皮': 'shopee',
    'tiktok': 'tiktok',
    'tiktok_shop': 'tiktok',
    'tiktok shop': 'tiktok',
    'tt': 'tiktok',
}

MARKET_ALIASES = {
    'SG': 'SG', 'SINGAPORE': 'SG', '新加坡': 'SG',
    'MY': 'MY', 'MALAYSIA': 'MY', '马来西亚': 'MY', '马来': 'MY',
    'PH': 'PH', 'PHILIPPINES': 'PH', '菲律宾': 'PH',
    'TH': 'TH', 'THAILAND': 'TH', '泰国': 'TH',
    'VN': 'VN', 'VIETNAM': 'VN', '越南': 'VN',
    'ID': 'ID', 'INDONESIA': 'ID', '印尼': 'ID',
}

COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    'slug': (
        'id', 'candidate_id', 'sku_id', 'slug', 'product_id', 'item_id', 'item id', 'itemid',
        '商品id', '产品id', '商品编号', '产品编号', '候选编号',
    ),
    'title': (
        'name', 'name_zh', 'title', 'product name', 'product title', 'item name', 'listing title',
        '商品名', '商品名称', '商品标题', '产品标题', '产品名称', '名称',
    ),
    'name_en': ('name_en', 'english_title', '英文名', '英文标题'),
    'category': ('category', '三级类目', '一级类目', '类目', '商品分类', '分类'),
    'market': (
        'market', 'market code', 'site', 'marketplace', 'region', 'region code', 'country',
        '国家', '国家/地区', '国家站点', '所属站点', '站点', '国家站点代码',
    ),
    'platform': ('platform', 'channel', '平台', '渠道'),
    'price_local': (
        'retail_price_local', '当地售价', '折后价', '折扣价', '现价', '促销价', '最低价',
        'selling price', 'local price', 'real price', 'product price', 'display_price',
        'avg. unit price', 'unit price', 'price', '售价', '展示价', '商品价格', '商品售价',
        '成交均价', '价格', 'original price', '原价',
    ),
    'price_confidence': ('price_confidence', '价格置信度'),
    'currency': ('currency', '币种', '货币'),
    'monthly_sales': (
        'monthly_sales', 'monthly sales', 'monthly sold', 'sold (30d)', '30-day sales',
        'sales (30 days)', 'sold/month', 'units sold (last 30 days)',
        '近30天销量', '30天销量', '月销量', '近30日销量', '30日销量', '近30天出单量', '月售', '30天出单',
        'units sold', 'items sold', 'sales volume', 'sales', 'sold', '销量', '成交件数',
    ),
    'cumulative_sales': (
        '总销量', '累计销量', '历史销量', '历史总销量',
        'historical sold', 'total sold', 'cumulative sales', 'total_sold', 'historical_sold',
    ),
    'sales_period': ('period', 'sales_period', 'date range', '统计周期', '时间范围', '周期', '统计窗'),
    'observed_at': (
        'observed_at', 'observed date', 'observe_date', 'observation_date', 'date',
        'captured_at', 'scraped_at', 'snapshot_date',
        '观测时间', '观测日期', '采集时间', '采集日期', '记录日期', '数据日期',
    ),
    'price_observed_at': (
        'price_observed_at', 'price_date', 'price observed at', 'price observation date',
        'price_captured_at', '售价观测时间', '售价观测日期', '价格观测时间', '价格观测日期',
        '售价日期', '价格日期',
    ),
    'sales_observed_at': (
        'sales_observed_at', 'sales_date', 'sales observed at', 'sales observation date',
        'sales_captured_at', '销量观测时间', '销量观测日期', '月销观测时间', '月销观测日期',
        '销量日期', '月销日期',
    ),
    'sales_window_end': (
        'sales_window_end', 'sales_as_of', 'window_end', 'sales cutoff', 'sales_cutoff',
        'cutoff_date', '销量截止日', '销量截止日期', '销量统计截止日', '统计截止日',
        '统计截止日期', '月销截止日',
    ),
    'url': (
        'retail_url', 'product_url', 'product url', 'item url', 'listing url', 'product link',
        'tiktok link', 'url', 'shopee链接', '商品链接', '产品链接', '详情页链接', '详情链接', '链接',
    ),
    'image_url': ('image_url', 'image url', 'image', 'img', 'thumbnail', '主图', '商品主图', '商品图片', '图片链接', '图片'),
    'shop_name': ('shop_name', 'shop name', 'shop', 'seller', 'store', '小店名称', '店铺名称', '店铺名', '卖家名称', '店铺'),
    'rating': ('rating', 'item rating', 'score', '商品评分', '评分', '星级'),
    'weight_g': ('weight_g', 'weight', '克重', '重量', '单件克重'),
    'dimensions_cm': ('dimensions_cm', 'dimensions', '尺寸'),
    'pieces_per_selling_unit': ('pieces_per_selling_unit', '每套件数'),
    'selling_units_per_order': ('selling_units_per_order', '每单套数'),
    'supplier_price_cny': ('supplier_price_cny', 'piece_price_cny', 'cost_cny', '进货价', '拿货价', '采购价'),
    'supplier_platform': ('supplier_platform', '货源平台'),
    'supplier_name': ('supplier_name', '供应商'),
    'supplier_url': ('supplier_url', '货源链接'),
    'moq_pieces': ('moq_pieces', 'moq', '起订量'),
    'supplier_province': ('supplier_province', 'province', '发货省', '产地'),
    'batch_freight_cny': ('batch_freight_cny', '国内运费'),
    'notes': ('notes', 'sales_note', '备注'),
}


EXPLICIT_MONTHLY_HEADERS = {
    'monthly_sales', 'monthly sales', 'monthly sold', 'sold (30d)', '30-day sales',
    'sales (30 days)', 'sold/month', 'units sold (last 30 days)',
    '月销量', '近30天销量', '30天销量', '近30日销量', '30日销量', '近30天出单量', '月售', '30天出单',
}
NON_MONTHLY_PERIOD_RE = re.compile(
    r'(?i)\b(?:total|all|all[-_\s]?time|cumulative|historical|lifetime|ever|7d|7\s*days?|14d|90d|180d|365d|year|annual|weekly|daily)\b|累计|历史|总销|总计|近7天|7天|90天|年销'
)
MONTHLY_PERIOD_RE = re.compile(
    r'(?i)\b(?:month|monthly|30d|28d|30\s*days?|last\s*30\s*days?|per\s*month)\b|月销|近30天|30天|近28天|每月'
)


def is_non_monthly_period(period: Any) -> bool:
    text = str(period or '').strip()
    return bool(text and NON_MONTHLY_PERIOD_RE.search(text))


def is_explicit_monthly_period(period: Any) -> bool:
    text = str(period or '').strip()
    return bool(text and MONTHLY_PERIOD_RE.search(text) and not NON_MONTHLY_PERIOD_RE.search(text))


def parse_sales_count(raw: Any) -> int | None:
    """Parse human-readable sales counts like '1.2k', '1,2k', '500+', '1.5万件', '1.2k sold' into int."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        if not math.isfinite(raw) or raw < 0:
            return None
        return int(round(raw))
    text = str(raw).strip().lower()
    if not text or text.startswith('-'):
        return None
    # Reject range strings like '100-200'
    if re.search(r'\d\s*[-–—~～至]\s*\d', text):
        return None
    # Normalize Vietnamese/European decimal comma before multiplier (e.g. '1,2k' -> '1.2k')
    compact = re.sub(r'(\d),(\d+)\s*(k|m|tr|rb|w|万)', r'\1.\2\3', text, flags=re.IGNORECASE)
    compact = compact.replace(',', '')
    m = re.search(r'(?<![0-9.-])(\d+(?:\.\d+)?)\s*(万|w|k|m|tr|rb)?\+?', compact, re.IGNORECASE)
    if not m:
        return None
    num = float(m.group(1))
    if not math.isfinite(num) or num < 0:
        return None
    unit = (m.group(2) or '').lower()
    mult = {'': 1, 'k': 1_000, 'rb': 1_000, 'w': 10_000, '万': 10_000, 'm': 1_000_000, 'tr': 1_000_000}[unit]
    val = int(round(num * mult))
    return val if val <= 2_147_483_647 else None


def _stored_sales_period(period: Any, monthly: int | None, raw: Any) -> str | None:
    if is_non_monthly_period(period) or is_explicit_monthly_period(period):
        return str(period)
    if monthly is not None:
        return 'monthly'
    return 'unverified_period' if raw not in (None, '') else None


def _quick_screen_sales(obs: dict[str, Any]) -> tuple[int | None, Any, str | None]:
    period = obs.get('sales_period')
    raw = obs.get('sales_raw')
    explicit_monthly = obs.get('monthly_sales')
    monthly = None
    if not is_non_monthly_period(period):
        if explicit_monthly not in (None, ''):
            monthly = parse_sales_count(explicit_monthly)
        elif is_explicit_monthly_period(period):
            monthly = parse_sales_count(raw)
    if raw in (None, ''):
        raw = obs.get('sales_note')
    return monthly, raw, _stored_sales_period(period, monthly, raw)


def _discovery_sales(row: dict[str, Any]) -> tuple[int | None, Any, str | None]:
    count = row.get('count')
    period = row.get('sales_period')
    if isinstance(count, dict):
        period = count.get('period') or period
        lower_bound = count.get('lower_bound')
        raw = count.get('raw')
    else:
        lower_bound = raw = count
    if raw in (None, ''):
        raw = lower_bound
    if lower_bound in (None, ''):
        lower_bound = raw
    monthly = parse_sales_count(lower_bound) if is_explicit_monthly_period(period) else None
    return monthly, raw, _stored_sales_period(period, monthly, raw)


def repair_legacy_json_sales(conn: sqlite3.Connection) -> None:
    """Clear confirmed legacy JSON parser overclaims using the original import evidence."""
    rows = conn.execute(
        "SELECT id, source, sales_period, monthly_sales, raw_json FROM market_listings "
        "WHERE source IN ('quick_screen', 'discovery_json') "
        'AND monthly_sales IS NOT NULL AND raw_json IS NOT NULL'
    ).fetchall()
    for row in rows:
        if is_explicit_monthly_period(row['sales_period']):
            continue
        try:
            payload = json.loads(row['raw_json'])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if row['source'] == 'quick_screen':
            if 'sales_raw' not in payload or payload.get('monthly_sales') is not None:
                continue
            if is_non_monthly_period(payload.get('sales_period')):
                continue
            legacy_monthly = parse_sales_count(payload['sales_raw'])
            monthly, raw, period = _quick_screen_sales(payload)
        else:
            count = payload.get('count')
            legacy_monthly = count.get('lower_bound') if isinstance(count, dict) else parse_sales_count(count)
            monthly, raw, period = _discovery_sales(payload)
        try:
            legacy_monthly = int(legacy_monthly)
        except (TypeError, ValueError, OverflowError):
            continue
        if monthly is not None or legacy_monthly != row['monthly_sales']:
            continue
        conn.execute(
            'UPDATE market_listings SET monthly_sales=NULL, sales_raw=COALESCE(sales_raw, ?), '
            'sales_period=? WHERE id=?', (raw, period, row['id']),
        )


def _norm_market(raw: Any, fallback: str | None = None) -> str | None:
    text = str(raw or '').strip()
    if text:
        mapped = MARKET_ALIASES.get(text.upper()) or MARKET_ALIASES.get(text)
        if mapped:
            return mapped
    fallback_text = str(fallback or '').strip()
    return MARKET_ALIASES.get(fallback_text.upper()) or MARKET_ALIASES.get(fallback_text)


def _is_indonesia_listing(market: str | None, url: Any) -> bool:
    if market == 'ID':
        return True
    try:
        link = urlsplit(str(url or ''))
        host = (link.hostname or '').lower()
    except ValueError:
        return False
    if host == 'shopee.co.id' or host.endswith('.shopee.co.id') or host == 'shop-id.tiktok.com':
        return True
    if host not in ('shop.tiktok.com', 'www.tiktok.com', 'm.tiktok.com', 'tiktok.com') and not re.fullmatch(r'shop-[a-z]{2}\.tiktok\.com', host):
        return False
    path = link.path.lower().rstrip('/')
    regions = parse_qs(link.query).get('region', [])
    return bool(re.match(r'^/(?:shop/)?id(?:/|$)', path)) or any(value.strip().upper() == 'ID' for value in regions)


def _norm_platform(raw: Any, url: str | None = None, fallback: str | None = None) -> str | None:
    text = str(raw or '').strip().lower()
    if text in PLATFORM_ALIASES:
        return PLATFORM_ALIASES[text]
    if url:
        low_url = url.lower()
        if 'shopee.' in low_url:
            return 'shopee'
        if 'tiktok.com' in low_url:
            return 'tiktok'
    fb = str(fallback or '').strip().lower()
    return PLATFORM_ALIASES.get(fb)


def _make_slug(explicit: str | None, fallback_seed: str) -> str:
    if explicit and explicit.strip():
        raw = explicit.strip()
        cleaned = re.sub(r'[^a-zA-Z0-9_-]+', '-', raw).strip('-').lower()
        if cleaned:
            if not raw.isascii():
                h = hashlib.sha1(raw.encode('utf-8')).hexdigest()[:6]
                return f'{cleaned[:57]}-{h}'
            return cleaned[:64]
    digest = hashlib.sha1(fallback_seed.encode('utf-8')).hexdigest()[:12]
    return f'sku-{digest}'


def _parse_dimensions(raw: Any) -> list[float] | None:
    if not raw:
        return None
    try:
        if isinstance(raw, (list, tuple)):
            vals = [float(x) for x in raw]
            return vals if len(vals) == 3 and all(math.isfinite(v) and v > 0 for v in vals) else None
        cleaned = str(raw).strip().lower().replace('cm', '').replace('×', 'x').replace('*', 'x')
        parts = [p.strip() for p in cleaned.split('x') if p.strip()]
        if len(parts) != 3:
            return None
        vals = [float(p) for p in parts]
        return vals if all(math.isfinite(v) and v > 0 for v in vals) else None
    except (TypeError, ValueError):
        return None


def _parse_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    s = re.sub(r'^[¥￥\s]+', '', str(raw).strip().replace(',', ''))
    m = re.match(r'^(\d+(?:\.\d+)?)', s)
    return Decimal(m.group(1)) if m else None


def _parse_float(raw: Any) -> float | None:
    value = _parse_decimal(raw)
    return float(value) if value is not None else None


def _decode_text(raw_bytes: bytes) -> str:
    if raw_bytes.startswith((b'\xff\xfe', b'\xfe\xff')):
        return raw_bytes.decode('utf-16')
    for enc in ('utf-8-sig', 'gb18030'):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode('utf-8', errors='replace')


_OBS_DATE_RE = re.compile(
    r'^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[T\s](\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?))?$'
)


def _parse_obs_date_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    m = _OBS_DATE_RE.match(text)
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        date(y, mo, d)
    except ValueError:
        return None
    date_part = f'{y:04d}-{mo:02d}-{d:02d}'
    time_part = m.group(4)
    if not time_part:
        return date_part
    iso_text = f'{date_part}T{time_part}'
    try:
        datetime.fromisoformat(iso_text.replace('Z', '+00:00'))
    except ValueError:
        return date_part
    return iso_text


def _first_parsed_date(*values: Any) -> str | None:
    for v in values:
        parsed = _parse_obs_date_text(v)
        if parsed:
            return parsed
    return None


def _import_quick_screen(conn: sqlite3.Connection, doc: dict[str, Any], source_label: str) -> tuple[set[int], int, int, int]:
    sku_ids: set[int] = set()
    listings_n = 0
    quotes_n = 0
    skipped = 0

    for idx, cand in enumerate(doc.get('candidates') or [], 1):
        if not isinstance(cand, dict):
            skipped += 1
            continue
        observations = [obs for obs in (cand.get('market_observations') or []) if isinstance(obs, dict)]
        supported_observations = [
            obs for obs in observations if not _is_indonesia_listing(_norm_market(obs.get('market')), obs.get('retail_url'))
        ]
        if observations and not supported_observations:
            skipped += 1
            continue
        slug = _make_slug(cand.get('id'), f"qs:{cand.get('name') or idx}")
        sid = upsert_sku(conn, {
            'slug': slug,
            'name_zh': cand.get('name') or slug,
            'name_en': cand.get('name_en'),
            'category': cand.get('category') or 'general',
            'source_channel': source_label or 'quick_screen',
            'weight_g': _parse_float(cand.get('weight_g')),
            'dimensions_cm': _parse_dimensions(cand.get('dimensions_cm')),
            'pieces_per_selling_unit': int(cand.get('pieces_per_selling_unit') or 1),
            'selling_units_per_order': int(cand.get('selling_units_per_order') or 1),
            'batch_sets': cand.get('batch_sets'),
            'has_battery': bool(cand.get('has_battery')),
            'is_liquid_or_paste': bool(cand.get('is_liquid_or_paste')),
            'is_magnetic': bool(cand.get('is_magnetic')),
            'fragile': bool(cand.get('fragile')),
            'regulated_category': cand.get('regulated_category'),
            'image_url': cand.get('image_url'),
            'notes': cand.get('notes') or '',
        })
        sku_ids.add(sid)

        for sup in cand.get('suppliers') or []:
            if not isinstance(sup, dict) or sup.get('piece_price_cny') in (None, ''):
                continue
            upsert_supplier_quote(conn, sid, {
                'platform': sup.get('platform') or '1688',
                'external_key': sup.get('id') or sup.get('url'),
                'supplier_name': sup.get('name') or sup.get('supplier_name'),
                'url': sup.get('url'),
                'image_url': sup.get('image_url'),
                'piece_price_cny': str(sup['piece_price_cny']),
                'moq_pieces': int(sup.get('moq_pieces') or 1),
                'province': sup.get('province'),
                'batch_freight_cny': sup.get('batch_freight_cny'),
                'raw': sup,
            })
            quotes_n += 1

        for obs in supported_observations:
            market = _norm_market(obs.get('market'))
            platform = _norm_platform(obs.get('platform'), obs.get('retail_url'))
            if not market or not platform:
                continue
            monthly, sales_raw, sales_period = _quick_screen_sales(obs)
            raw_conf = str(obs.get('price_confidence') or 'unverified_listing').strip()
            conf = raw_conf if raw_conf in PRICE_CONFIDENCE_VALUES else 'unverified_listing'
            obs_cur = str(obs.get('currency') or '').strip().upper() or None
            price_val = None if conf == 'simulated_target' else obs.get('retail_price_local')
            if obs_cur and MARKET_CURRENCIES.get(market) and obs_cur != MARKET_CURRENCIES[market]:
                price_val = None
                obs_cur = None
            obs_ts = _first_parsed_date(
                obs.get('observed_at'), obs.get('captured_at'), cand.get('observed_at'),
                doc.get('observed_at'), doc.get('generated_at'),
            )
            price_ts = _first_parsed_date(obs.get('price_observed_at'), obs.get('price_date'), obs_ts)
            sales_ts = _first_parsed_date(obs.get('sales_observed_at'), obs.get('sales_date'), obs_ts)
            sales_cutoff = _first_parsed_date(obs.get('sales_window_end'), obs.get('sales_as_of')) if monthly is not None else None
            upsert_market_listing(conn, sid, {
                'market': market,
                'platform': platform,
                'external_key': obs.get('retail_url') or f'{platform}:{market}:{slug}',
                'title': obs.get('title') or cand.get('name'),
                'url': obs.get('retail_url'),
                'image_url': obs.get('image_url'),
                'currency': obs_cur,
                'price_local': price_val,
                'price_confidence': conf,
                'monthly_sales': monthly,
                'sales_raw': sales_raw,
                'sales_period': sales_period,
                'observed_at': obs_ts,
                'price_observed_at': price_ts,
                'sales_observed_at': sales_ts,
                'sales_window_end': sales_cutoff,
                'source': source_label or 'quick_screen',
                'raw': obs,
            }, replace_sales=True, default_evidence_dates=False)
            listings_n += 1

    return sku_ids, listings_n, quotes_n, skipped


def _import_discovery_json(
    conn: sqlite3.Connection,
    doc: dict[str, Any],
    default_market: str | None,
    default_platform: str | None,
    source_label: str,
) -> tuple[set[int], int, int, int]:
    sku_ids: set[int] = set()
    listings_n = 0
    skipped = 0
    doc_market = _norm_market(doc.get('market'), default_market)
    doc_platform = _norm_platform(doc.get('platform'), None, default_platform)

    for idx, row in enumerate(doc.get('rows') or [], 1):
        if not isinstance(row, dict):
            skipped += 1
            continue
        product = row.get('product') or {}
        title = row.get('title') or row.get('keyword')
        url = product.get('url') or row.get('product_url')
        if not (title or url):
            skipped += 1
            continue
        market = _norm_market(row.get('market'), doc_market)
        if _is_indonesia_listing(market, url):
            skipped += 1
            continue
        platform = _norm_platform(row.get('platform'), url, doc_platform)
        slug = _make_slug(product.get('product_key') or product.get('product_id'), f'disc:{url or title or idx}')
        sid = upsert_sku(conn, {
            'slug': slug,
            'name_zh': str(title or slug),
            'source_channel': source_label or str(doc.get('source') or 'discovery_json'),
        })
        sku_ids.add(sid)
        if market and platform:
            monthly, sales_raw, sales_period = _discovery_sales(row)
            obs_ts = _first_parsed_date(
                row.get('observed_at'), row.get('captured_at'), doc.get('observed_at'),
                doc.get('captured_at'), doc.get('generated_at'),
            )
            price_ts = _first_parsed_date(row.get('price_observed_at'), row.get('price_date'), obs_ts)
            sales_ts = _first_parsed_date(row.get('sales_observed_at'), row.get('sales_date'), obs_ts)
            sales_cutoff = _first_parsed_date(row.get('sales_window_end'), row.get('sales_as_of')) if monthly is not None else None
            upsert_market_listing(conn, sid, {
                'market': market,
                'platform': platform,
                'external_key': url or slug,
                'title': title,
                'url': url,
                'currency': row.get('currency'),
                'price_local': row.get('display_price'),
                'price_confidence': 'unverified_listing',
                'monthly_sales': monthly,
                'sales_raw': sales_raw,
                'sales_period': sales_period,
                'observed_at': obs_ts,
                'price_observed_at': price_ts,
                'sales_observed_at': sales_ts,
                'sales_window_end': sales_cutoff,
                'source': source_label or str(doc.get('source') or 'discovery_json'),
                'raw': row,
            }, replace_sales=True, default_evidence_dates=False)
            listings_n += 1
    return sku_ids, listings_n, 0, skipped


_HEADER_PARENS_RE = re.compile(r'[\(\（\[【]\s*[^\)\）\]】]+?\s*[\)\）\]】]')
_PRICE_RANGE_SPLIT_RE = re.compile(r'\s*(?:[-–—~～至]|(?<=\d)\s+to\s+(?=\D*\d))\s*', re.I)
_PRICE_CURRENCY_STRIP_RE = re.compile(r'(?i)(?:MYR|SGD|PHP|THB|VND|USD|CNY|RMB|SG\$|S\$|RM|[₱฿₫¥￥$])')
_CURRENCY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r'(?i)\bMYR\b|(?:^|[^A-Za-z])RM(?=\s*[\d\)\）\]】]|$)'), 'MYR'),
    (re.compile(r'(?i)\bSGD\b|SG\$|S\$'), 'SGD'),
    (re.compile(r'(?i)\bPHP\b|₱'), 'PHP'),
    (re.compile(r'(?i)\bTHB\b|฿'), 'THB'),
    (re.compile(r'(?i)\bVND\b|₫'), 'VND'),
)


def load_csv_vendor_presets() -> dict[str, dict[str, Any]]:
    global _CSV_PRESETS_CACHE
    if _CSV_PRESETS_CACHE is None:
        if CSV_PRESETS_PATH.is_file():
            raw = json.loads(CSV_PRESETS_PATH.read_text(encoding='utf-8'))
            _CSV_PRESETS_CACHE = dict(raw.get('presets') or {})
        else:
            _CSV_PRESETS_CACHE = {}
    return _CSV_PRESETS_CACHE


def _normalize_header(h: str) -> str:
    return ' '.join(str(h or '').lstrip('\ufeff').strip().split()).casefold()


def _strip_header_unit(h: str) -> str:
    norm = _normalize_header(h)
    return ' '.join(_HEADER_PARENS_RE.sub('', norm).split()).strip()


def extract_currency_from_text(text: Any) -> str | None:
    s = str(text or '').strip()
    if not s:
        return None
    for pat, cur in _CURRENCY_PATTERNS:
        if pat.search(s):
            return cur
    return None


def parse_price_local(raw: Any) -> tuple[Decimal | None, str | None]:
    """Parse single or range local price ('RM29.90 - RM45.00', 'S$15.80') into conservative lower-bound Decimal + currency."""
    if raw is None or isinstance(raw, bool):
        return None, None
    s = str(raw).strip()
    if not s:
        return None, None
    cur = extract_currency_from_text(s)
    if s.startswith('-'):
        return None, cur
    vals: list[Decimal] = []
    for seg in _PRICE_RANGE_SPLIT_RE.split(s):
        cleaned = _PRICE_CURRENCY_STRIP_RE.sub('', seg).strip().replace(',', '')
        m = re.match(r'^(\d+(?:\.\d+)?)', cleaned)
        if not m:
            continue
        try:
            dec = Decimal(m.group(1))
        except Exception:
            continue
        if dec.is_finite() and dec > 0:
            vals.append(dec)
    return (min(vals) if vals else None), cur


def detect_csv_preset(headers: list[str], preset: str = 'auto') -> str:
    presets = load_csv_vendor_presets()
    req = str(preset or 'auto').strip().lower()
    if req != 'auto':
        if req not in presets:
            raise ValueError(f'不支持的 CSV 预设：{preset}（可选：{", ".join(VALID_CSV_PRESETS)}）')
        return req
    tokens: set[str] = set()
    for h in headers:
        if not h or not str(h).strip():
            continue
        norm = _normalize_header(h)
        tokens.add(norm)
        stripped = _strip_header_unit(norm)
        if stripped:
            tokens.add(stripped)
    best_name = 'generic'
    best_hits = 0
    for name, cfg in presets.items():
        detect_set = {_normalize_header(x) for x in (cfg.get('detect_headers') or []) if x}
        hits = len(tokens & detect_set)
        if hits >= 2 and hits > best_hits:
            best_hits = hits
            best_name = name
    return best_name


def resolve_csv_headers(
    headers: list[str],
    *,
    preset: str = 'auto',
    base_aliases: dict[str, tuple[str, ...] | list[str]] | None = None,
    extra_aliases: dict[str, tuple[str, ...] | list[str]] | None = None,
) -> tuple[dict[str, str], str]:
    detected = detect_csv_preset(headers, preset=preset)
    presets = load_csv_vendor_presets()
    preset_aliases = (presets.get(detected) or {}).get('aliases') or {}
    exact_map: dict[str, str] = {}
    stripped_map: dict[str, str] = {}
    for h in headers:
        if not h or not str(h).strip():
            continue
        norm = _normalize_header(h)
        exact_map.setdefault(norm, h)
        stripped = _strip_header_unit(norm)
        if stripped:
            stripped_map.setdefault(stripped, h)
    base = base_aliases if base_aliases is not None else COLUMN_ALIASES
    extra = extra_aliases or {}
    fields = list(dict.fromkeys([*preset_aliases.keys(), *base.keys(), *extra.keys()]))
    mapped: dict[str, str] = {}
    for field in fields:
        ordered = [*(preset_aliases.get(field) or ()), *(base.get(field) or ()), *(extra.get(field) or ())]
        seen: set[str] = set()
        for alias in ordered:
            an = _normalize_header(alias)
            if not an or an in seen:
                continue
            seen.add(an)
            if an in exact_map:
                mapped[field] = exact_map[an]
                break
            if an in stripped_map:
                mapped[field] = stripped_map[an]
                break
    return mapped, detected


def _infer_market_from_url(url: str | None) -> str | None:
    if not url:
        return None
    low = str(url).lower()
    for host, mkt in (
        ('shopee.com.my', 'MY'), ('shopee.sg', 'SG'), ('shopee.ph', 'PH'),
        ('shopee.co.th', 'TH'), ('shopee.vn', 'VN'),
        ('shop-my.tiktok.com', 'MY'), ('shop-sg.tiktok.com', 'SG'),
        ('shop-ph.tiktok.com', 'PH'), ('shop-th.tiktok.com', 'TH'), ('shop-vn.tiktok.com', 'VN'),
    ):
        if host in low:
            return mkt
    return None


def _map_headers(headers: list[str], preset: str = 'auto') -> dict[str, str]:
    mapped, _ = resolve_csv_headers(headers, preset=preset)
    return mapped


def _import_delimited(
    conn: sqlite3.Connection,
    path: Path,
    default_market: str | None,
    default_platform: str | None,
    source_label: str,
    preset: str = 'auto',
) -> tuple[set[int], int, int, int, str]:
    text = _decode_text(path.read_bytes())
    first_line = text.splitlines()[0] if text.splitlines() else ''
    delimiter = '\t' if path.suffix.lower() == '.tsv' or '\t' in first_line else ','
    reader = csv.DictReader(io.StringIO(text, newline=''), delimiter=delimiter)
    if not reader.fieldnames:
        raise ValueError(f'空 CSV/TSV 文件：{path}')
    col, detected_preset = resolve_csv_headers(list(reader.fieldnames), preset=preset)
    if not ({'title', 'url', 'slug'} & set(col)):
        raise ValueError(f'无法识别表头，至少需要商品名/链接/ID 列；当前表头：{reader.fieldnames}')
    preset_cfg = load_csv_vendor_presets().get(detected_preset) or {}
    preset_platform = preset_cfg.get('default_platform')
    price_header_cur = extract_currency_from_text(col.get('price_local') or '')

    sku_ids: set[int] = set()
    listings_n = 0
    quotes_n = 0
    skipped = 0

    for idx, row in enumerate(reader, 1):
        def val(field: str) -> str:
            h = col.get(field)
            return (row.get(h) or '').strip() if h else ''

        title = val('title')
        url = val('url')
        raw_slug = val('slug')
        if not (title or url or raw_slug):
            skipped += 1
            continue

        market = _norm_market(val('market'), default_market)
        if _is_indonesia_listing(market, url):
            skipped += 1
            continue
        raw_price_local = val('price_local')
        parsed_price_dec, price_symbol_cur = parse_price_local(raw_price_local)
        row_cur = (val('currency') or '').strip().upper() or price_symbol_cur or price_header_cur or None
        if not market:
            market = _infer_market_from_url(url) or (CURRENCY_TO_MARKET.get(row_cur) if row_cur else None)
            if _is_indonesia_listing(market, url):
                skipped += 1
                continue
        platform = _norm_platform(val('platform'), url, default_platform or preset_platform)
        slug = _make_slug(raw_slug, f'{platform or ""}:{market or ""}:{url or title or idx}')

        sku_data: dict[str, Any] = {
            'slug': slug,
            'name_zh': title or slug,
            'name_en': val('name_en') or None,
            'category': val('category') or 'general',
            'source_channel': source_label or 'csv_import',
            'image_url': val('image_url') or None,
            'notes': val('notes'),
        }
        wt = _parse_float(val('weight_g'))
        if wt is not None:
            sku_data['weight_g'] = wt
        dims = _parse_dimensions(val('dimensions_cm'))
        if dims:
            sku_data['dimensions_cm'] = dims
        if val('pieces_per_selling_unit').isdigit() and int(val('pieces_per_selling_unit')) >= 1:
            sku_data['pieces_per_selling_unit'] = int(val('pieces_per_selling_unit'))
        if val('selling_units_per_order').isdigit() and int(val('selling_units_per_order')) >= 1:
            sku_data['selling_units_per_order'] = int(val('selling_units_per_order'))

        sid = upsert_sku(conn, sku_data)
        sku_ids.add(sid)

        sup_price = _parse_decimal(val('supplier_price_cny'))
        if sup_price is not None and sup_price > 0:
            whole, _, fraction = format(sup_price, 'f').partition('.')
            price_text = whole + '.' + fraction.rstrip('0').ljust(2, '0')
            sup_plat = (val('supplier_platform') or '1688').lower()
            sup_url = val('supplier_url') or None
            bf = _parse_float(val('batch_freight_cny'))
            upsert_supplier_quote(conn, sid, {
                'platform': sup_plat,
                'external_key': sup_url or (f'{sup_plat}:{price_text}' if not val('supplier_name') else None),
                'supplier_name': val('supplier_name') or sup_plat,
                'url': sup_url,
                'piece_price_cny': price_text,
                'moq_pieces': max(1, int(_parse_float(val('moq_pieces')) or 1)),
                'province': val('supplier_province') or None,
                'batch_freight_cny': f'{bf:.2f}' if bf is not None else None,
            })
            quotes_n += 1

        monthly_raw = val('monthly_sales')
        cum_raw = val('cumulative_sales')
        sales_header_norm = _normalize_header(col.get('monthly_sales') or '')
        sales_period = val('sales_period') or None
        is_monthly_col = bool(
            sales_header_norm
            and (
                sales_header_norm in EXPLICIT_MONTHLY_HEADERS
                or _strip_header_unit(sales_header_norm) in EXPLICIT_MONTHLY_HEADERS
            )
        )
        if monthly_raw:
            if is_non_monthly_period(sales_period):
                monthly_val = None
            elif is_monthly_col or is_explicit_monthly_period(sales_period):
                monthly_val = parse_sales_count(monthly_raw)
            else:
                monthly_val = None
            sales_raw = monthly_raw
        else:
            monthly_val = None
            sales_raw = cum_raw
            if cum_raw and not sales_period:
                sales_period = 'cumulative'

        raw_conf = val('price_confidence') or 'unverified_listing'
        conf = raw_conf if raw_conf in PRICE_CONFIDENCE_VALUES else 'unverified_listing'
        effective_price = None if conf == 'simulated_target' else (
            format(parsed_price_dec, 'f') if parsed_price_dec is not None else None
        )
        if row_cur and market and MARKET_CURRENCIES.get(market) and row_cur != MARKET_CURRENCIES[market]:
            effective_price = None
            row_cur = None

        if market and platform and (effective_price or raw_price_local or sales_raw or url):
            row_obs = _parse_obs_date_text(val('observed_at'))
            price_obs = _first_parsed_date(val('price_observed_at'), row_obs)
            sales_obs = _first_parsed_date(val('sales_observed_at'), row_obs)
            sales_cutoff = _parse_obs_date_text(val('sales_window_end')) if monthly_val is not None else None
            upsert_market_listing(conn, sid, {
                'market': market,
                'platform': platform,
                'external_key': url or f'{platform}:{market}:{slug}',
                'title': title or None,
                'url': url or None,
                'image_url': val('image_url') or None,
                'currency': row_cur,
                'price_local': effective_price,
                'price_confidence': conf,
                'monthly_sales': monthly_val,
                'sales_raw': sales_raw or None,
                'sales_period': sales_period,
                'rating': _parse_float(val('rating')),
                'shop_name': val('shop_name') or None,
                'observed_at': row_obs,
                'price_observed_at': price_obs,
                'sales_observed_at': sales_obs,
                'sales_window_end': sales_cutoff,
                'source': source_label or 'csv_import',
                'raw': dict(row),
            }, default_evidence_dates=False)
            listings_n += 1

    return sku_ids, listings_n, quotes_n, skipped, detected_preset


def import_file(
    conn: sqlite3.Connection,
    path: str | Path,
    *,
    default_market: str | None = None,
    default_platform: str | None = None,
    source_label: str | None = None,
    rescore: bool = True,
    preset: str = 'auto',
) -> dict[str, Any]:
    """Auto-detect file format, idempotently upsert into SQLite, and optionally rescore."""
    file_path = Path(path).resolve()
    if not file_path.is_file():
        raise FileNotFoundError(f'文件不存在：{file_path}')

    suffix = file_path.suffix.lower()
    detected_preset: str | None = None
    if suffix == '.json':
        doc = json.loads(_decode_text(file_path.read_bytes()))
        if doc.get('schema_version') == 'quick-screen-v1' and isinstance(doc.get('candidates'), list):
            fmt = 'quick-screen-v1'
            sku_ids, listings_n, quotes_n, skipped = _import_quick_screen(conn, doc, source_label or 'quick_screen')
        elif isinstance(doc.get('rows'), list):
            fmt = 'discovery-json'
            sku_ids, listings_n, quotes_n, skipped = _import_discovery_json(
                conn, doc, default_market, default_platform, source_label or 'discovery_json'
            )
        else:
            raise ValueError('仅支持 quick-screen-v1 JSON 或包含 rows 的导入快照 JSON')
    elif suffix in ('.csv', '.tsv'):
        fmt = suffix.lstrip('.')
        sku_ids, listings_n, quotes_n, skipped, detected_preset = _import_delimited(
            conn, file_path, default_market, default_platform, source_label or 'csv_import', preset=preset
        )
    else:
        raise ValueError(f'不支持的文件格式：{suffix}（仅支持 .json / .csv / .tsv）')

    if rescore:
        from .scoring import score_sku
        for sid in sorted(sku_ids):
            score_sku(conn, sid)

    result: dict[str, Any] = {
        'file': str(file_path),
        'format': fmt,
        'imported_skus': len(sku_ids),
        'sku_ids': sorted(sku_ids),
        'listings_upserted': listings_n,
        'quotes_upserted': quotes_n,
        'skipped': skipped,
        'rescored': rescore,
    }
    if detected_preset is not None:
        result['detected_preset'] = detected_preset
    return result

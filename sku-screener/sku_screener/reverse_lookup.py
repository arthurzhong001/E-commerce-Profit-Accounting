"""Estimate a domestic product locally, then attach selected overseas comparisons."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .collectors.apify_client import MAX_ITEMS, MARKET_CURRENCIES, PLATFORMS, ApifyError, apify_search
from .db import get_settings, get_sku_detail, select_supplier_quote, upsert_sku, upsert_supplier_quote
from .rates import load_rate_cards
from .scoring import evaluate_single_simulation, score_sku
from .translator import translate_catalog

DEFAULT_REVERSE_LIMIT = 10
MARKET_LANGUAGES = {'SG': 'en', 'MY': 'ms', 'PH': 'en', 'TH': 'th', 'VN': 'vi'}
SOURCE_NAMES = {'1688': '1688', 'yiwugo': '义乌购'}


class ReverseLookupError(ValueError):
    pass


def _supplier_link(value: Any) -> tuple[str | None, str, str]:
    if value is None or value == '':
        return None, '1688', ''
    if not isinstance(value, str) or len(value) > 2048:
        raise ReverseLookupError('请填入有效的 1688 或义乌购商品链接。')
    try:
        parts = urlsplit(value.strip())
        host = parts.hostname or ''
        if parts.port not in (None, 80, 443):
            raise ValueError
    except ValueError:
        raise ReverseLookupError('请填入有效的 1688 或义乌购商品链接。') from None
    platform = next(
        (platform for domain, platform in [('1688.com', '1688'), ('yiwugo.com', 'yiwugo')]
         if host == domain or host.endswith(f'.{domain}')),
        None,
    )
    path = parts.path.rstrip('/')
    parameters = [
        (key, val) for key, val in parse_qsl(parts.query)
        if key.lower() in {'id', 'offerid', 'offer_id', 'productid', 'product_id', 'itemid', 'item_id'}
    ]
    if (
        platform is None or parts.scheme not in ('https', 'http') or parts.username is not None
        or parts.password is not None or not (path or parameters)
    ):
        raise ReverseLookupError('请填入有效的 1688 或义乌购商品链接。')
    query = urlencode(sorted(parameters))
    reference = urlunsplit((parts.scheme, host, path, query, ''))
    product_id = re.search(r'(?:/|_)(\d{5,})(?:\.html?)?$', path, re.IGNORECASE)
    if product_id:
        identity = f'{platform}:{product_id.group(1)}'
    elif parameters:
        identity = f'{platform}:{query}'
    else:
        identity = f'{host}{path}'
    return reference, platform, identity


def _positive_decimal(value: Any, field: str) -> Decimal:
    try:
        number = Decimal(str(value))
        if number.is_finite() and number > 0 and -9 <= number.adjusted() <= 9:
            return number
    except InvalidOperation:
        pass
    raise ReverseLookupError(f'{field}必须是有效的正数。')


def _product(payload: dict[str, Any]) -> dict[str, Any]:
    raw_title = payload.get('title') or ''
    if not isinstance(raw_title, str):
        raise ReverseLookupError('请填入商品名称。')
    title = ' '.join(unicodedata.normalize('NFKC', raw_title).split())
    reference, platform, url_identity = _supplier_link(payload.get('supplier_url'))
    if not title and reference is None:
        raise ReverseLookupError('请填写商品名称或 1688／义乌购商品链接。')
    if len(title) > 240:
        raise ReverseLookupError('商品名称须在 240 字以内。')
    price = _positive_decimal(payload.get('piece_price_cny'), '进货单价')
    weight = _positive_decimal(payload.get('weight_g'), '克重')
    moq = _positive_decimal(payload.get('moq_pieces'), '起订量')
    if moq != moq.to_integral_value():
        raise ReverseLookupError('起订量必须是正整数。')
    identity = url_identity or title.casefold()
    digest = hashlib.sha256(identity.encode('utf-8')).hexdigest()[:24]
    return {
        'title': title,
        'display_title': title or f'{SOURCE_NAMES[platform]} 商品 {url_identity.rsplit(":", 1)[-1]}',
        'slug': f'reverse-{digest}',
        'supplier_url': reference,
        'supplier_platform': platform,
        'piece_price_cny': format(price.normalize(), 'f'),
        'weight_g': float(weight),
        'moq_pieces': int(moq),
    }


def estimate_reverse_lookup(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    """Use existing rate cards and thresholds without writes or remote calls."""
    product = _product(payload)
    settings = get_settings(conn)
    rates = load_rate_cards()
    common = {
        'product_name': product['display_title'],
        'supplier_piece_price_cny': product['piece_price_cny'],
        'supplier_platform': product['supplier_platform'],
        'weight_g': product['weight_g'],
        'moq_pieces': product['moq_pieces'],
    }
    channels = []
    for market, currency in MARKET_CURRENCIES.items():
        for platform in PLATFORMS:
            try:
                simulation = evaluate_single_simulation(
                    {**common, 'market': market, 'platform': platform}, settings, rate_cards=rates,
                )
            except ValueError as exc:
                raise ReverseLookupError(str(exc)) from None
            result = simulation['result']
            batch = result.get('batch', {})
            channels.append({
                'market': market, 'platform': platform, 'currency': currency,
                'supported': simulation['supported'],
                'recommended_min_price_local': result.get('recommended_min_price_local'),
                'trial_inventory_cash_cny': batch.get('trial_inventory_cash_cny'),
                'batch': batch,
                'capital_ok': simulation['gate_flags'].get('capital_ok'),
                'verdict_label': result.get('verdict_label') or result.get('reason'),
            })
    translated = {}
    if product['title']:
        translated = translate_catalog(
            product['title'], target_languages=list(dict.fromkeys(MARKET_LANGUAGES.values())), use_llm=False,
        )
    market_keywords = {
        market: translated.get(language, {}).get('keyword', '')
        for market, language in MARKET_LANGUAGES.items()
    }
    return {
        'product': product,
        'channels': channels,
        'market_keywords': market_keywords,
        'target_net_margin': settings['target_net_margin'],
        'min_profit_cny': settings['min_profit_cny'],
        'max_trial_cash_cny': settings['max_trial_cash_cny'],
    }


def _queries(payload: dict[str, Any]) -> list[dict[str, Any]]:
    raw_queries = payload.get('queries')
    if not isinstance(raw_queries, list) or not raw_queries:
        raise ReverseLookupError('请先选中至少一个站点与平台。')
    seen = set()
    queries = []
    for raw in raw_queries:
        if not isinstance(raw, dict):
            raise ReverseLookupError('每条反查须指定站点、平台和搜索词。')
        market = str(raw.get('market') or '').strip().upper()
        platform = str(raw.get('platform') or '').strip().lower()
        if market not in MARKET_CURRENCIES or platform not in PLATFORMS:
            raise ReverseLookupError('反查包含不支持的站点或平台。')
        if (market, platform) in seen:
            raise ReverseLookupError('同一站点和平台只需选择一次。')
        seen.add((market, platform))
        keyword = raw.get('keyword')
        if not isinstance(keyword, str):
            raise ReverseLookupError(f'{market} / {platform} 缺少搜索词。')
        keyword = ' '.join(unicodedata.normalize('NFKC', keyword).split())
        if not 1 <= len(keyword) <= 200:
            raise ReverseLookupError(f'{market} / {platform} 搜索词须为 1 至 200 字。')
        limit = raw.get('limit', DEFAULT_REVERSE_LIMIT)
        if type(limit) is not int or not 1 <= limit <= MAX_ITEMS:
            raise ReverseLookupError(f'单通道反查只支持 1 至 {MAX_ITEMS} 条。')
        queries.append({'market': market, 'platform': platform, 'keyword': keyword, 'limit': limit})
    return queries


def _save_product(conn: sqlite3.Connection, product: dict[str, Any]) -> int:
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        existing = conn.execute('SELECT name_zh FROM skus WHERE slug = ?', (product['slug'],)).fetchone()
        name = product['title'] or (existing['name_zh'] if existing else product['display_title'])
        sku_id = upsert_sku(conn, {
            'slug': product['slug'], 'name_zh': name, 'stage': 'verifying',
            'source_channel': 'reverse_lookup', 'weight_g': product['weight_g'],
        }, commit=False)
        quote_id = upsert_supplier_quote(conn, sku_id, {
            'platform': product['supplier_platform'], 'external_key': product['slug'],
            'supplier_name': '反查手录报价', 'url': product['supplier_url'],
            'piece_price_cny': product['piece_price_cny'], 'moq_pieces': product['moq_pieces'],
        }, commit=False)
        select_supplier_quote(conn, sku_id, quote_id, commit=False)
        score_sku(conn, sku_id, commit=False)
    return sku_id


def search_reverse_lookup(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    product = _product(payload)
    queries = _queries(payload)
    sku_id = _save_product(conn, product)
    results = []
    for query in queries:
        try:
            found = apify_search(conn, target_sku_id=sku_id, **query)
        except ApifyError as exc:
            results.append({**query, 'error': str(exc), 'status': exc.status})
            continue
        results.append({
            **query,
            'cache_hit': found['cache_hit'],
            'items_returned': found['items_returned'],
            'imported': found['observations_imported'],
            'skipped': found['skipped'],
        })
    return {
        'sku_id': sku_id,
        'results': results,
        'summary': {
            'completed': sum('error' not in entry for entry in results),
            'failed': sum('error' in entry for entry in results),
            'observations': sum(entry.get('imported', 0) for entry in results),
        },
        'detail': get_sku_detail(conn, sku_id),
    }

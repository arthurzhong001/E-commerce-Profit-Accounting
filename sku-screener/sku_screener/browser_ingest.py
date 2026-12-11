"""Pair the local browser helper and store confirmed variant prices."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import unicodedata
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qs, urlsplit, urlunsplit

from .collectors.apify_client import MARKET_CURRENCIES, SHOPEE_DOMAINS
from .db import FREIGHT_STARTING_RE, get_sku_detail, select_supplier_quote, upsert_market_listing, upsert_sku, upsert_supplier_quote
from .scoring import score_sku

TOKEN_HEADER = re.compile(r'Bearer ([A-Za-z0-9_-]{43})', re.IGNORECASE | re.ASCII)
BROWSER_SOURCE = 'browser_helper'
QUOTE_SOURCES = {'supplier_detail_order_summary', 'checkout_order_preview'}
SUPPLIER_NAMES = {'1688': '1688', 'yiwugo': '义乌购'}


class BrowserIngestError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _current_token(conn: sqlite3.Connection) -> str | None:
    row = conn.execute('SELECT token FROM browser_pairing WHERE id = 1').fetchone()
    return row['token'] if row else None


def browser_pairing(conn: sqlite3.Connection, port: int, action: str = 'status') -> dict[str, Any]:
    if action not in ('status', 'reveal', 'rotate'):
        raise BrowserIngestError('请选择显示或更换配对码。')
    token = _current_token(conn)
    if action == 'status':
        return {'port': port, 'token_masked': f'****{token[-4:]}' if token else None, 'paired': token is not None}
    if action == 'rotate':
        token = secrets.token_urlsafe(32)
        with conn:
            conn.execute(
                'INSERT INTO browser_pairing (id, token) VALUES (1, ?) '
                'ON CONFLICT(id) DO UPDATE SET token = excluded.token',
                (token,),
            )
    elif token is None:
        with conn:
            conn.execute('INSERT OR IGNORE INTO browser_pairing (id, token) VALUES (1, ?)', (secrets.token_urlsafe(32),))
            token = _current_token(conn)
    return {'port': port, 'token_masked': f'****{token[-4:]}', 'paired': True, 'token': token}


def require_browser_token(conn: sqlite3.Connection, authorization: str | None) -> None:
    bearer = TOKEN_HEADER.fullmatch(authorization or '')
    token = _current_token(conn)
    if not bearer or not token or not hmac.compare_digest(bearer[1], token):
        raise BrowserIngestError('配对码缺失或已失效。请在工作台重新复制配对码。', 401)


def _text(value: Any, label: str, maximum: int, *, optional: bool = False) -> str | None:
    if optional and value in (None, ''):
        return None
    if not isinstance(value, str) or len(value) > maximum or '\x00' in value:
        raise BrowserIngestError(f'{label}须为 1 至 {maximum} 字的文本。')
    normalized = ' '.join(unicodedata.normalize('NFKC', value).split())
    if not normalized or len(normalized) > maximum:
        raise BrowserIngestError(f'{label}须为 1 至 {maximum} 字的文本。')
    return normalized


def _integer(value: Any, label: str, *, minimum: int = 1) -> int:
    if type(value) is not int or not minimum <= value <= 2_147_483_647:
        raise BrowserIngestError(f'{label}必须是有效整数。')
    return value


def _decimal(value: Any, label: str, *, decimals: int = 6, zero: bool = False) -> Decimal:
    if type(value) not in (str, int, float) or len(str(value)) > 32:
        raise BrowserIngestError(f'{label}必须是有效金额或重量。')
    try:
        number = Decimal(str(value))
        if number.is_finite() and (number > 0 or (zero and number == 0)) and number <= 1_000_000_000:
            rounded = number.quantize(Decimal(1).scaleb(-decimals))
            if number == rounded:
                return rounded.normalize()
    except InvalidOperation:
        pass
    raise BrowserIngestError(f'{label}必须是有效的单值，最多 {decimals} 位小数。')


def _product_url(value: Any, platform: str) -> tuple[str, str, str | None]:
    value = _text(value, '当前商品链接', 2048)
    try:
        parts = urlsplit(value)
        host = parts.hostname or ''
        if parts.scheme != 'https' or parts.port not in (None, 443) or parts.username is not None or parts.password is not None:
            raise ValueError
    except ValueError:
        raise BrowserIngestError('请从受支持平台的 HTTPS 商品页提交核价。') from None

    path = parts.path.rstrip('/')
    market = None
    identity = None
    query = ''
    if platform == 'shopee':
        storefront = re.sub(r'^(?:www|m)\.', '', host)
        market = next((code for code, domain in SHOPEE_DOMAINS.items() if domain == storefront), None)
        direct = re.fullmatch(r'/product/(\d+)/(\d+)', path)
        pretty = re.fullmatch(r'/[^/]+-i\.(\d+)\.(\d+)', path)
        if market in MARKET_CURRENCIES and (match := direct or pretty):
            identity = f'{market}:{match[1]}:{match[2]}'
    elif platform == 'tiktok':
        tiktok_path = ''
        host_market = None
        m_sub = re.fullmatch(r'shop-([a-z]{2})\.tiktok\.com', host)
        if m_sub:
            host_market = m_sub.group(1).upper()
            tiktok_path = path
        elif host == 'shop.tiktok.com':
            tiktok_path = path
        elif host in ('www.tiktok.com', 'm.tiktok.com') and path.startswith('/shop/'):
            tiktok_path = path[5:]
        match = re.fullmatch(
            r'/(?:(?P<market>[a-z]{2})/)?(?:pdp/(?:[^/]+/|[^/]*-)?|view/product/)(?P<id>\d+)',
            tiktok_path, re.IGNORECASE,
        )
        if match:
            path_market = (match.groupdict().get('market') or '').upper() or None
            query_regions = {v.strip().upper() for v in parse_qs(parts.query, keep_blank_values=True).get('region', [])}
            markets = query_regions | {value for value in (path_market, host_market) if value}
            if len(markets) > 1 or markets - MARKET_CURRENCIES.keys():
                raise BrowserIngestError('商品链接的域名、路径或 region 站点冲突或无效，请核对后重试。')
            market = next(iter(markets), None)
            if query_regions:
                query = f'region={market}'
            if market is None or market in MARKET_CURRENCIES:
                identity = match['id']
    elif platform == '1688' and host == 'detail.1688.com':
        if match := re.fullmatch(r'/offer/(\d+)\.html', path):
            identity = match[1]
    elif platform == 'yiwugo' and host in ('www.yiwugo.com', 'yiwugo.com'):
        if match := re.fullmatch(r'/product/detail/(\d+)\.html', path):
            identity = match[1]
    if identity is None:
        raise BrowserIngestError('当前链接与提交的平台不匹配，或不是支持的商品详情页。')
    return urlunsplit(('https', host, path, query, '')), identity, market


def validate_overseas_product_url(url: Any, platform: str, market: str) -> tuple[str, str | None]:
    """Validate an overseas PDP URL against platform and market using browser-helper rules."""
    p_code = str(platform or '').strip().lower()
    m_code = str(market or '').strip().upper()
    if p_code not in ('shopee', 'tiktok'):
        raise BrowserIngestError(f'不支持的海外平台：{platform}（仅支持 shopee / tiktok）。')
    if m_code not in MARKET_CURRENCIES:
        raise BrowserIngestError(f'不支持的海外站点：{market}（仅支持 {", ".join(sorted(MARKET_CURRENCIES))}）。')
    clean_url, _identity, inferred_market = _product_url(url, p_code)
    if inferred_market and inferred_market != m_code:
        raise BrowserIngestError(
            f'商品链接属于 {inferred_market} 站点，与当前观测站点 {m_code} 不一致，请选择一致的海外站点或更正链接。'
        )
    return clean_url, inferred_market


def _stable_key(*fields: Any) -> str:
    raw = json.dumps(fields, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:32]


def _observation(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get('confirmed') is not True:
        raise BrowserIngestError('请先在扩展里确认当前规格和实际可购价格。')
    kind = payload.get('kind')
    platform = payload.get('platform')
    if kind not in ('overseas', 'supplier') or platform not in (
        ('shopee', 'tiktok') if kind == 'overseas' else ('1688', 'yiwugo')
    ):
        raise BrowserIngestError('请选择支持的海外商品或国内核价来源。')
    url, identity, inferred_market = _product_url(payload.get('url'), platform)
    title = _text(payload.get('title'), '商品标题', 1000)
    variant = _text(payload.get('variant'), '已核商品规格', 300)
    variant_id = _text(payload.get('variant_id'), '规格编号', 100, optional=True)
    variant_key = variant_id or variant.casefold()
    base = {'kind': kind, 'platform': platform, 'url': url, 'title': title}
    raw = {'source': BROWSER_SOURCE, 'variant': variant, 'variant_id': variant_id}

    if kind == 'overseas':
        market = str(payload.get('market') or '').strip().upper()
        if market not in MARKET_CURRENCIES or (inferred_market and inferred_market != market):
            raise BrowserIngestError('请选择与商品链接一致的海外站点。')
        currency = MARKET_CURRENCIES[market]
        reported_currency = payload.get('currency')
        if reported_currency and reported_currency != currency:
            raise BrowserIngestError('所填币种与所选站点不一致。')
        price = _decimal(payload.get('price_local'), '实测当地售价', decimals=0 if currency == 'VND' else 2)
        monthly_sales = payload.get('monthly_sales')
        if monthly_sales is not None:
            if payload.get('monthly_sales_confirmed') is not True:
                raise BrowserIngestError('只有确认统计周期为月度时才能提交月销量。')
            monthly_sales = _integer(monthly_sales, '月销量', minimum=0)
        product_key = _stable_key(platform, market, identity, variant_key)
        return {
            **base, 'product_key': product_key, 'external_key': f'browser:{product_key}',
            'market': market, 'currency': currency, 'price_local': format(price, 'f'),
            'monthly_sales': monthly_sales, 'raw': raw,
        }

    quantity = _integer(payload.get('quote_quantity'), '本次核价数量')
    moq = _integer(payload.get('moq_pieces'), '可购起订量')
    quote_source = payload.get('quote_source')
    if (
        moq > quantity or not isinstance(quote_source, str) or quote_source not in QUOTE_SOURCES
        or (quote_source == 'checkout_order_preview' and platform != 'yiwugo')
    ):
        raise BrowserIngestError('采购数量须覆盖起订量，并来自可核对规格与数量的采购预览。')
    moq_basis = payload.get('moq_basis')
    if moq_basis not in ('operator_confirmed', 'quoted_quantity') or (moq_basis == 'quoted_quantity' and moq != quantity):
        raise BrowserIngestError('未另行核实起订量时，请以本次已核采购数量为准。')
    price = _decimal(payload.get('piece_price_cny'), '人民币采购单价')
    goods = _decimal(payload.get('goods_amount_cny'), '采购预览货款', decimals=2)
    if price * quantity != goods:
        raise BrowserIngestError('采购单价乘数量必须等于当前规格的预览货款。')
    raw.update({
        'quote_quantity': quantity, 'goods_amount_cny': format(goods, 'f'), 'quote_source': quote_source,
        'moq_basis': moq_basis, 'title': title,
    })
    freight_text = payload.get('quote_freight_text')
    if isinstance(freight_text, str) and freight_text.strip():
        freight_text = ' '.join(freight_text.split())[:120]
        raw['quote_freight_text'] = freight_text
    else:
        freight_text = None
    dest_text = payload.get('quote_destination')
    if isinstance(dest_text, str) and dest_text.strip():
        dest_text = ' '.join(dest_text.split())[:120]
        raw['quote_destination'] = dest_text
    else:
        dest_text = None
    explicit_free = payload.get('quote_explicit_free_shipping') is True
    if explicit_free:
        raw['quote_explicit_free_shipping'] = True
    batch_freight_cny: str | None = None
    freight_status: str | None = None
    freight_quantity: int | None = None
    freight_warehouse_id: str | None = None
    if payload.get('quote_freight_cny') is not None:
        freight = _decimal(payload['quote_freight_cny'], '预览运费', decimals=2, zero=True)
        raw['quote_freight_cny'] = format(freight, 'f')
        batch_freight_cny = format(freight.quantize(Decimal('0.01')), 'f')
    elif explicit_free:
        raw['quote_freight_cny'] = '0'
        batch_freight_cny = '0.00'
    if batch_freight_cny is not None:
        freight_quantity = quantity
        if dest_text:
            if '义乌' in dest_text:
                freight_warehouse_id = 'yiwu'
            elif '东莞' in dest_text or '深圳' in dest_text:
                freight_warehouse_id = 'dongguan'
        if freight_text and FREIGHT_STARTING_RE.search(freight_text):
            freight_status = 'starting_from'
        elif freight_warehouse_id is not None and (Decimal(batch_freight_cny) > 0 or explicit_free):
            freight_status = 'confirmed'
        else:
            freight_status = 'estimated'
    if payload.get('promotion'):
        raw['promotion'] = True
    product_key = _stable_key(platform, identity, variant_key)
    return {
        **base, 'product_key': product_key, 'external_key': f'browser:{_stable_key(product_key, quantity)}',
        'piece_price_cny': format(price, 'f'), 'moq_pieces': moq, 'raw': raw,
        'batch_freight_cny': batch_freight_cny,
        'freight_status': freight_status,
        'freight_quantity': freight_quantity,
        'freight_warehouse_id': freight_warehouse_id,
        'freight_destination_text': dest_text,
        'select_quote': payload.get('select_quote') is True,
    }


def _sku_target(payload: dict[str, Any], observation: dict[str, Any]) -> tuple[int | None, dict[str, Any] | None]:
    sku_id, new_sku = payload.get('sku_id'), payload.get('new_sku')
    if (sku_id is None) == (new_sku is None):
        raise BrowserIngestError('请选择一个已有 SKU 或新建一个 SKU。')
    if sku_id is not None:
        return _integer(sku_id, 'SKU 编号'), None
    if not isinstance(new_sku, dict):
        raise BrowserIngestError('新 SKU 的字段格式无效。')
    name = _text(new_sku.get('name_zh'), '新 SKU 名称', 240)
    weight = new_sku.get('weight_g')
    weight = float(_decimal(weight, '单件克重', decimals=3)) if weight not in (None, '') else None
    slug = f'browser-{_stable_key(observation["product_key"], name.casefold())}'
    return None, {
        'slug': slug, 'name_zh': name, 'weight_g': weight, 'source_channel': BROWSER_SOURCE,
        'stage': 'sourcing' if observation['kind'] == 'overseas' else 'verifying',
    }


def ingest_browser_observation(
    conn: sqlite3.Connection, payload: dict[str, Any], authorization: str | None,
) -> dict[str, Any]:
    """Attach one confirmed observation, then recompute within the same write transaction."""
    require_browser_token(conn, authorization)
    if not isinstance(payload, dict):
        raise BrowserIngestError('请求体必须为 JSON 对象。', 400)
    observation = _observation(payload.get('observation'))
    sku_id, new_sku = _sku_target(payload, observation)
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        require_browser_token(conn, authorization)
        observed_at = datetime.now(timezone.utc).isoformat(timespec='microseconds')
        if new_sku is not None:
            existing = conn.execute('SELECT id FROM skus WHERE slug = ?', (new_sku['slug'],)).fetchone()
            sku_id = int(existing['id']) if existing else upsert_sku(conn, new_sku, commit=False)
        elif conn.execute('SELECT 1 FROM skus WHERE id = ?', (sku_id,)).fetchone() is None:
            raise BrowserIngestError('所选 SKU 不存在，请刷新列表或新建。', 404)

        if observation['kind'] == 'overseas':
            params = (sku_id, observation['market'], observation['platform'])
            conn.execute('UPDATE market_listings SET is_primary = 0 WHERE sku_id=? AND market=? AND platform=? AND is_primary = 1', params)
            sales = observation['monthly_sales']
            if sales is None:
                conn.execute(
                    'UPDATE market_listings SET monthly_sales=NULL, sales_raw=NULL, sales_period=NULL, '
                    'sales_observed_at=NULL, sales_window_end=NULL '
                    'WHERE sku_id=? AND market=? AND platform=? AND external_key=?',
                    (*params, observation['external_key']),
                )
            observation_id = upsert_market_listing(conn, sku_id, {
                **observation, 'price_confidence': 'verified_variant', 'is_primary': True,
                'source': BROWSER_SOURCE, 'observed_at': observed_at,
                'sales_period': 'monthly' if sales is not None else None,
                'sales_raw': str(sales) if sales is not None else None,
            }, commit=False)
        else:
            raw = observation['raw']
            notes = f'浏览器核价 · {raw["variant"]} · 已核 {raw["quote_quantity"]} 件的货款'
            if raw['moq_basis'] == 'quoted_quantity':
                notes += ' · 较低起订量待核'
            if raw.get('promotion'):
                notes += ' · 含促销，常态货价待核'
            if 'quote_freight_cny' in raw:
                notes += f' · 本次预览运费 ¥{raw["quote_freight_cny"]}'
            platform = observation['platform']
            has_quote = conn.execute('SELECT 1 FROM supplier_quotes WHERE sku_id = ? LIMIT 1', (sku_id,)).fetchone()
            observation_id = upsert_supplier_quote(conn, sku_id, {
                **observation, 'supplier_name': f'{SUPPLIER_NAMES[platform]} 浏览器核价',
                'observed_at': observed_at, 'notes': notes,
            }, commit=False, replace_freight=True)
            if observation['select_quote'] or has_quote is None:
                select_supplier_quote(conn, sku_id, observation_id, commit=False)
        score_sku(conn, sku_id, commit=False)
        detail = get_sku_detail(conn, sku_id)
    return {
        'sku_id': sku_id, 'kind': observation['kind'], 'observation_id': observation_id,
        'workbench_path': f'/?sku={sku_id}', 'detail': detail,
    }

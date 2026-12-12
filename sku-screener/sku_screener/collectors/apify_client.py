"""Fetch public marketplace listings within a local Apify spending budget."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import ssl
import tempfile
import threading
import unicodedata
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from ..db import (
    apify_finish_run,
    apify_get_cache,
    apify_ingest_listings,
    apify_log_cache_hit,
    apify_reserve_run,
    apify_usage,
)
from ..diagnostics import track_platform_call
from ..importer import parse_sales_count
from ..paths import PROJECT_ROOT, data_path
from ..rates import load_rate_cards
from ..scoring import score_sku

DEFAULT_LIMIT = 25
MAX_ITEMS = 50
DEFAULT_MONTHLY_LIMIT = Decimal('4.50')
CACHE_TTL = timedelta(days=7)
ACTOR_TIMEOUT = 150
HTTP_TIMEOUT = 180
MAX_RESPONSE_BYTES = 8 * 1024 * 1024

MARKET_CURRENCIES = {'SG': 'SGD', 'MY': 'MYR', 'PH': 'PHP', 'TH': 'THB', 'VN': 'VND'}
PLATFORMS = ('shopee', 'tiktok')
ACTOR_ID_RE = re.compile(r'[A-Za-z0-9._-]+(?:[~/][A-Za-z0-9._-]+)?')
TOKEN_RE = re.compile(r'[A-Za-z0-9_-]{1,512}')
CONFIG_LOCK = threading.Lock()

FIELD_ALIASES = {
    'product_id': ('product_id', 'productId', 'item_id', 'itemId', 'itemid', 'id'),
    'title': ('title', 'name', 'product_title', 'productTitle', 'productName'),
    'url': ('url', 'product_url', 'productUrl', 'productLink', 'link'),
    'image': ('image', 'thumbnail', 'image_url', 'imageUrl', 'imageUrls.0', 'images.0'),
    'country': ('country', 'country_code', 'countryCode', 'storefront', 'market', 'region'),
    'currency': ('currency', 'currency_code', 'currencyCode'),
    'price': ('price_local', 'price', 'sale_price', 'salePrice', 'currentPrice'),
    'price_min': ('price_min', 'min_price', 'priceMin', 'minPrice'),
    'price_max': ('price_max', 'max_price', 'priceMax', 'maxPrice'),
    'monthly_sales': ('monthly_sales', 'monthlySales', 'sales_30d', 'sales30d', 'last30DaysSales'),
    'sales_raw': ('sold', 'historical_sold', 'historicalSold', 'sales', 'soldCount', 'soldText'),
    'sales_period': ('sales_period', 'salesPeriod'),
}
MARKET_NAMES = {
    'singapore': 'SG',
    'malaysia': 'MY',
    'philippines': 'PH',
    'thailand': 'TH',
    'vietnam': 'VN',
    'indonesia': 'ID',
}
CURRENCY_MARKS = {
    'SGD': ('SGD', 'SG$', 'S$'),
    'MYR': ('MYR', 'RM'),
    'PHP': ('PHP', '₱', 'P'),
    'THB': ('THB', '฿', 'บาท'),
    'VND': ('VND', 'VNĐ', 'VND₫', '₫', 'đ'),
}
SHOPEE_DOMAINS = {
    'SG': 'shopee.sg', 'MY': 'shopee.com.my', 'PH': 'shopee.ph',
    'TH': 'shopee.co.th', 'VN': 'shopee.vn', 'ID': 'shopee.co.id',
}
KNOWN_CURRENCIES = {*MARKET_CURRENCIES.values(), 'USD', 'IDR', 'EUR', 'CNY', 'GBP'}
PRICE_AMOUNTS = re.compile(r'([0-9][0-9.,]*)(?:\s*(?:[-–—~]|至)\s*([0-9][0-9.,]*))?')
SALES_COUNT_RE = re.compile(r'\d+(?:[.,]\d+)?(?:万|w|k|m|tr|rb)?\+?', re.IGNORECASE)


class ApifyError(ValueError):
    def __init__(self, message: str, status: int = 400, *, unbilled: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.unbilled = unbilled


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _HandshakeDisconnected(OSError):
    """The TLS handshake closed before the origin HTTP request was sent."""


class _ApifyHTTPSConnection(HTTPSConnection):
    def connect(self) -> None:
        try:
            super().connect()
        except ssl.SSLEOFError as exc:
            raise _HandshakeDisconnected('TLS handshake closed unexpectedly') from exc


class _ApifyHTTPSHandler(HTTPSHandler):
    def https_open(self, request):
        return self.do_open(_ApifyHTTPSConnection, request, context=self._context)


class _ApifyTransport:
    """Builds a fresh urllib opener per call, defaulting to direct (no-proxy) for api.apify.com."""

    def open(self, request: Request, timeout: float = HTTP_TIMEOUT):
        mode = os.environ.get('APIFY_PROXY_MODE', 'direct').strip().lower()
        proxy_handler = ProxyHandler() if mode == 'system' else ProxyHandler({})
        opener = build_opener(proxy_handler, _NoRedirects(), _ApifyHTTPSHandler())
        return opener.open(request, timeout=timeout)


_OPENER = _ApifyTransport()


def _open_run_request(request: Request):
    try:
        return _OPENER.open(request, timeout=HTTP_TIMEOUT)
    except URLError as exc:
        if not isinstance(exc.reason, _HandshakeDisconnected):
            raise
    # The connection never sent the Actor POST. Reopening cannot start a duplicate run.
    return _OPENER.open(request, timeout=HTTP_TIMEOUT)


def _read_error_type(response: HTTPError) -> str | None:
    try:
        with response:
            error_type = json.loads(response.read(16384))['error']['type']
    except (ValueError, KeyError, TypeError, OSError, HTTPException):
        return None
    return error_type if isinstance(error_type, str) else None


def _read_settings(path: Path, *, optional: bool = False) -> dict[str, Any]:
    try:
        content = json.loads(path.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        if optional:
            return {}
        raise ApifyError(f'找不到 Apify 配置文件 {path.name}。', 500) from None
    except (OSError, UnicodeError, ValueError):
        raise ApifyError(f'无法读取 Apify 配置文件 {path.name}，请检查 JSON 格式。', 500) from None
    if not isinstance(content, dict):
        raise ApifyError(f'Apify 配置文件 {path.name} 必须为 JSON 对象。', 500)
    return content


def _write_settings(path: Path, data: dict[str, Any]) -> None:
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode='w', dir=path.parent, encoding='utf-8', delete=False
        ) as temporary:
            temp_path = temporary.name
            json.dump(data, temporary, ensure_ascii=False, indent=2, allow_nan=False)
            temporary.write('\n')
        os.replace(temp_path, path)
    except (OSError, ValueError):
        raise ApifyError(f'无法保存 Apify 配置文件 {path.name}。', 500) from None
    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)


def _money(raw: Any, field: str, maximum: Decimal) -> Decimal:
    try:
        amount = Decimal(str(raw))
        if amount.is_finite() and 0 < amount <= maximum and amount == amount.quantize(Decimal('0.01')):
            return amount
    except InvalidOperation:
        pass
    raise ApifyError(f'{field}须大于 $0、最多两位小数，且不得超过 {maximum} 美元。')


def _load_config() -> tuple[dict[str, Any], Decimal]:
    defaults = _read_settings(PROJECT_ROOT / 'configs' / 'apify_actors.json')
    local = _read_settings(data_path('apify_settings.json'), optional=True)
    overrides = local.get('platforms', {})
    if not isinstance(overrides, dict):
        raise ApifyError('apify_settings.json 的 platforms 必须为 JSON 对象。')
    monthly_limit = _money(local.get('monthly_limit_usd', DEFAULT_MONTHLY_LIMIT), '月度额度', Decimal('5.00'))
    platforms = {}
    for platform in PLATFORMS:
        config, override = defaults.get(platform, {}), overrides.get(platform, {})
        if not isinstance(config, dict) or not isinstance(override, dict):
            raise ApifyError('Apify 平台配置必须为 JSON 对象。')
        merged = {**config, **override}
        # A replacement Actor needs its own schema. Use generic aliases unless it has
        # a local output mapping, and never reuse an Actor-specific price divisor.
        if 'actor_id' in override and override['actor_id'] != config.get('actor_id'):
            for key in ('output_mapping', 'price_divisor', 'supported_markets'):
                if key not in override:
                    merged.pop(key, None)
        platforms[platform] = merged
    return platforms, monthly_limit


def _get_token() -> str:
    env_token = os.environ.get('APIFY_API_TOKEN', '').strip()
    if env_token:
        return env_token
    secrets = _read_settings(data_path('secrets.json'), optional=True)
    return str(secrets.get('apify_api_token') or secrets.get('APIFY_API_TOKEN') or '').strip()


def _masked_token(token: str) -> str | None:
    if not token:
        return None
    return 'apify_api_****' + token[-4:] if len(token) > 8 else '****'


def _actor_estimate(config: dict[str, Any]) -> Decimal:
    return _money(config.get('estimate_usd', '0.25'), '单次额度预留', Decimal('5.00'))


def _status(conn: sqlite3.Connection, platforms: dict[str, Any], monthly_limit: Decimal, token: str) -> dict[str, Any]:
    month_key = datetime.now(timezone.utc).strftime('%Y-%m')
    used = apify_usage(conn, month_key)
    return {
        'month_key': month_key,
        'used_usd': float(used),
        'limit_usd': float(monthly_limit),
        'remaining_usd': float(max(Decimal('0'), monthly_limit - used)),
        'token_masked': _masked_token(token),
        'platforms': {
            platform: {
                'actor_id': config.get('actor_id', ''),
                'input_mapping': config.get('input_mapping', {}),
                'estimate_usd': float(_actor_estimate(config)),
                'supported_markets': config.get('supported_markets', list(MARKET_CURRENCIES)),
            }
            for platform, config in platforms.items()
        },
    }


def apify_status(conn: sqlite3.Connection) -> dict[str, Any]:
    platforms, monthly_limit = _load_config()
    return _status(conn, platforms, monthly_limit, _get_token())


def update_apify_config(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    token = payload.get('token')
    if 'token' in payload and (not isinstance(token, str) or (token.strip() and not TOKEN_RE.fullmatch(token.strip()))):
        raise ApifyError('Apify Token 格式无效。')

    platform = payload.get('platform')
    actor_id = payload.get('actor_id')
    input_mapping = payload.get('input_mapping')
    if any(key in payload for key in ('platform', 'actor_id', 'input_mapping')):
        if platform not in PLATFORMS:
            raise ApifyError('请选择 Shopee 或 TikTok Shop。')
        if not isinstance(actor_id, str) or (actor_id.strip() and not ACTOR_ID_RE.fullmatch(actor_id.strip())):
            raise ApifyError('Actor ID 格式应为 Actor ID 或 owner/name。')
        if not isinstance(input_mapping, dict):
            raise ApifyError('Actor 输入映射必须为 JSON 对象。')
        if actor_id.strip():
            _actor_input(input_mapping, '', 'SG', platform, DEFAULT_LIMIT)
        try:
            input_mapping = json.loads(json.dumps(input_mapping, allow_nan=False))
        except (TypeError, ValueError):
            raise ApifyError('Actor 输入映射不是有效的 JSON。') from None

    with CONFIG_LOCK:
        if platform in PLATFORMS:
            path = data_path('apify_settings.json')
            config = _read_settings(path, optional=True)
            overrides = config.setdefault('platforms', {})
            if not isinstance(overrides, dict):
                raise ApifyError('apify_settings.json 的 platforms 必须为 JSON 对象。')
            current = overrides.get(platform, {})
            if not isinstance(current, dict):
                raise ApifyError('Apify 平台配置必须为 JSON 对象。')
            actor_id = actor_id.strip().replace('/', '~')
            if 'actor_id' in current and current['actor_id'] != actor_id:
                for key in ('output_mapping', 'price_divisor', 'supported_markets'):
                    current.pop(key, None)
            overrides[platform] = {**current, 'actor_id': actor_id, 'input_mapping': input_mapping}
            _write_settings(path, config)
        if token is not None:
            path = data_path('secrets.json')
            secrets = _read_settings(path, optional=True)
            secrets.pop('APIFY_API_TOKEN', None)
            token = token.strip()
            if token:
                secrets['apify_api_token'] = token
            else:
                secrets.pop('apify_api_token', None)
            _write_settings(path, secrets)
        return apify_status(conn)


def _actor_input(mapping: dict[str, Any], keyword: str, market: str, platform: str, limit: int) -> dict[str, Any]:
    if platform == 'shopee':
        search_url = f'https://{SHOPEE_DOMAINS[market]}/search?{urlencode({"keyword": keyword})}'
    else:
        search_url = f'https://shop.tiktok.com/{market.lower()}/s?{urlencode({"q": keyword})}'
    values = {
        '$keyword': keyword, '$market': market, '$market_lower': market.lower(),
        '$limit': limit, '$search_url': search_url,
    }
    used = set()

    def substitute(value):
        if isinstance(value, str) and value in values:
            used.add(value)
            return values[value]
        if isinstance(value, list):
            return [substitute(item) for item in value]
        if isinstance(value, dict):
            return {key: substitute(item) for key, item in value.items()}
        return value

    result = substitute(mapping)
    if '$search_url' not in used and ('$keyword' not in used or not {'$market', '$market_lower'} & used):
        raise ApifyError('Actor 输入映射须包含关键词和站点占位符，或使用 $search_url。')
    if '$limit' not in used:
        raise ApifyError('Actor 输入映射须包含 $limit，以限制采集条数。')
    return result


def _fetch_items(
    actor_id: str,
    actor_input: dict[str, Any],
    token: str,
    limit: int,
    estimate: Decimal,
    *,
    force_permission_level: str | None = None,
    market: str = '',
    platform: str = 'apify',
) -> list[Any]:
    query_params: dict[str, Any] = {
        'limit': limit,
        'maxItems': limit,
        'maxTotalChargeUsd': format(estimate, '.2f'),
        'timeout': ACTOR_TIMEOUT,
        'restartOnError': 'false',
    }
    if force_permission_level:
        query_params['forcePermissionLevel'] = force_permission_level
    params = urlencode(query_params)
    url = f'https://api.apify.com/v2/actors/{quote(actor_id, safe="~")}/run-sync-get-dataset-items?{params}'
    request = Request(url, method='POST', data=json.dumps(actor_input, allow_nan=False).encode('utf-8'), headers={
        'Authorization': f'Bearer {token}',
        'Content-Type': 'application/json',
        'Accept': 'application/json',
    })
    with track_platform_call('apify', platform, market=market or None, action=actor_id, url=url) as trace:
        try:
            with _open_run_request(request) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                raise ApifyError('Apify 返回数据过大，请减少采集条数后重试。', 502)
            items = json.loads(body)
            if not isinstance(items, list):
                raise ApifyError('Apify 返回的数据格式不是商品列表。', 502)
            trace['items_count'] = min(len(items), limit)
            return items[:limit]
        except HTTPError as exc:
            code = exc.code
            error_type = _read_error_type(exc)
            trace['extra'] = {'http_status': code, 'error_type': error_type}
            if error_type in ('run-failed', 'actor-run-failed'):
                raise ApifyError('Apify Actor 已启动，但执行失败。请查看该次运行日志。', 502) from None
            if error_type in ('run-timeout-exceeded', 'actor-run-timeout-exceeded'):
                raise ApifyError('Apify Actor 已启动，但执行超时。请查看该次运行状态。', 502) from None
            if code in (401, 403):
                raise ApifyError('Apify 拒绝访问，请检查 Token 和 Actor 权限。', 502, unbilled=True) from None
            if code in (400, 402, 422):
                raise ApifyError('Apify 拒绝启动 Actor，请检查输入映射、单次费用上限和账户额度。', 502, unbilled=True) from None
            if code == 404:
                raise ApifyError('Apify 找不到此 Actor，请检查 Actor ID。', 502, unbilled=True) from None
            if code in (408, 504):
                raise ApifyError('Apify 采集超时，远程任务可能仍在运行。', 502) from None
            raise ApifyError(f'Apify 采集失败（HTTP {code}）。', 502) from None
        except (URLError, OSError, HTTPException) as exc:
            reason = getattr(exc, 'reason', exc)
            if isinstance(reason, _HandshakeDisconnected):
                raise ApifyError(
                    '与 Apify 的 TLS 握手中断，重连后仍失败。请检查本机网络或 APIFY_PROXY_MODE 配置。',
                    502,
                    unbilled=True,
                ) from None
            if isinstance(reason, ssl.SSLError):
                raise ApifyError('与 Apify 的 TLS 连接异常。请先核对已有运行，再决定是否重试。', 502) from None
            raise ApifyError('连接 Apify 失败或超时，远程任务可能已启动。', 502) from None
        except (UnicodeError, json.JSONDecodeError):
            raise ApifyError('Apify 返回了无法读取的 JSON。', 502) from None


def _field(row: dict[str, Any], mapping: dict[str, Any], name: str) -> Any:
    candidates = dict.fromkeys([*(mapping.get(name) or ()), *FIELD_ALIASES.get(name, ())])
    for field in candidates:
        value = row
        for key in field.split('.'):
            if isinstance(value, dict):
                value = value.get(key)
            elif isinstance(value, list) and key.isdigit() and int(key) < len(value):
                value = value[int(key)]
            else:
                value = None
                break
        if value is not None and value != '':
            return value
    return None


def _web_url(raw: Any) -> str | None:
    if not isinstance(raw, str) or len(raw) > 2048:
        return None
    try:
        result = urlsplit(raw.strip())
        if result.scheme in ('https', 'http') and result.hostname and not result.username and not result.password:
            return urlunsplit((result.scheme, result.netloc, result.path, result.query, ''))
    except ValueError:
        pass
    return None


def _url_market(url: str) -> str | None:
    parsed = urlsplit(url)
    host = (parsed.hostname or '').lower()
    for market, domain in SHOPEE_DOMAINS.items():
        if host == domain or host.endswith('.' + domain):
            return market
    m_sub = re.fullmatch(r'shop-([a-z]{2})\.tiktok\.com', host)
    if m_sub:
        code = m_sub.group(1).upper()
        if code in MARKET_CURRENCIES or code == 'ID':
            return code
    if host in ('shop.tiktok.com', 'www.tiktok.com', 'm.tiktok.com'):
        parts = [p for p in parsed.path.split('/') if p]
        if parts and parts[0].lower() == 'shop':
            parts = parts[1:]
        if parts:
            market = parts[0].upper()
            if market in MARKET_CURRENCIES or market == 'ID':
                return market
    return None


def _url_identity(url: str) -> str:
    parsed = urlsplit(url)
    params = [
        (key, value) for key, value in parse_qsl(parsed.query)
        if not key.lower().startswith('utm_') and key.lower() not in {'fbclid', 'gclid', 'spm', 'share_id'}
    ]
    query = '?' + urlencode(sorted(params)) if params else ''
    return f'{parsed.hostname}{parsed.path.rstrip("/")}{query}'


def _price(raw: Any, currency: str, divisor: Decimal) -> tuple[Decimal | None, Decimal | None]:
    if isinstance(raw, dict):
        for k in ('value', 'amount', 'price', 'current', 'sale_price', 'min'):
            if raw.get(k) not in (None, ''):
                raw = raw[k]
                break
        else:
            return None, None
    if raw is None or isinstance(raw, bool):
        return None, None
    if isinstance(raw, (int, float)):
        amount = Decimal(str(raw)) / divisor
        return (amount, None) if amount.is_finite() and 0 < amount < Decimal('1e12') else (None, None)
    if not isinstance(raw, str) or len(raw) > 100:
        return None, None
    text = unicodedata.normalize('NFKC', raw).strip()
    marks = (*CURRENCY_MARKS[currency], '$') if currency == 'SGD' else CURRENCY_MARKS[currency]
    for mark in sorted(marks, key=len, reverse=True):
        text = re.sub(re.escape(mark), '', text, flags=re.IGNORECASE)
    values = PRICE_AMOUNTS.fullmatch(text.strip())
    if values is None:
        return None, None
    amounts: list[Decimal | None] = []
    for value in values.groups():
        if value is None:
            amounts.append(None)
            continue
        if currency == 'VND' and re.fullmatch(r'\d{1,3}(?:\.\d{3})+', value):
            value = value.replace('.', '')
        if re.fullmatch(r'\d{1,3}(?:,\d{3})+(?:\.\d+)?', value):
            value = value.replace(',', '')
        if not re.fullmatch(r'\d+(?:\.\d+)?', value):
            return None, None
        amount = Decimal(value) / divisor
        if not 0 < amount < Decimal('1e12'):
            return None, None
        amounts.append(amount)
    return amounts[0], amounts[1]


def _normalize_items(
    rows: list[Any], config: dict[str, Any], market: str, platform: str, observed_at: str,
) -> list[dict[str, Any]]:
    mapping = config.get('output_mapping', {})
    divisor = Decimal(str(config.get('price_divisor', 1)))
    currency = MARKET_CURRENCIES[market]
    items = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        title = _field(row, mapping, 'title')
        if not isinstance(title, str) or not title.strip():
            continue
        country = str(_field(row, mapping, 'country') or '').strip()
        country_code = MARKET_NAMES.get(country.casefold(), country.upper())
        if country and country_code != market:
            continue
        url = _web_url(_field(row, mapping, 'url'))
        url_market = _url_market(url) if url else None
        if url_market and url_market != market:
            continue
        product_id = _field(row, mapping, 'product_id')
        if isinstance(product_id, (str, int)) and not isinstance(product_id, bool) and str(product_id).strip():
            identity = str(product_id).strip()
        elif url:
            identity = _url_identity(url)
        else:
            continue
        short_id = hashlib.sha256(identity.encode('utf-8')).hexdigest()[:24]
        slug = f'apify-{market.lower()}-{platform}-{short_id}'
        if slug in items:
            continue

        currency_value = str(_field(row, mapping, 'currency') or '').strip().upper()
        if currency_value in KNOWN_CURRENCIES and currency_value != currency:
            continue
        allowed_marks = {currency, *(mark.upper() for mark in CURRENCY_MARKS[currency])}
        if currency == 'SGD':
            allowed_marks.add('$')
        price, range_end = None, None
        minimum_only = False
        if not currency_value or currency_value in allowed_marks:
            price, range_end = _price(_field(row, mapping, 'price'), currency, divisor)
            if price is None:
                price, range_end = _price(_field(row, mapping, 'price_min'), currency, divisor)
                minimum_only = price is not None
            maximum, _ = _price(_field(row, mapping, 'price_max'), currency, divisor)
            range_end = range_end or maximum
            if range_end is not None and price is not None and range_end < price:
                price, range_end = range_end, price
        has_range = price is not None and ((range_end is not None and price != range_end) or (minimum_only and range_end is None))
        confidence = 'unverified_range' if has_range else 'unverified_listing'

        period = str(_field(row, mapping, 'sales_period') or '').strip().lower()
        raw_monthly = _field(row, mapping, 'monthly_sales')
        raw_sales = _field(row, mapping, 'sales_raw')
        if raw_monthly is None and period in {'month', 'monthly', '30d', 'last 30 days', '近30天', '月销'}:
            raw_monthly = raw_sales
        sales = None
        if isinstance(raw_monthly, (str, int, float)) and not isinstance(raw_monthly, bool):
            sales_text = str(raw_monthly).strip().replace(' ', '')
            if re.fullmatch(r'\d+,\d+(?:k|m|tr|rb|w|万)\+?', sales_text, re.IGNORECASE):
                sales_text = sales_text.replace(',', '.')
            else:
                sales_text = sales_text.replace(',', '')
            if len(sales_text) <= 18 and SALES_COUNT_RE.fullmatch(sales_text):
                if sales_text.lower().rstrip('+').endswith('rb'):
                    sales_text = re.sub(r'rb(\+?)$', r'k\1', sales_text, flags=re.IGNORECASE)
                sales = parse_sales_count(sales_text)
                if sales is not None and sales > 2_147_483_647:
                    sales = None
        sales_raw = raw_monthly if raw_monthly is not None else raw_sales
        raw_meta: dict[str, Any] = {}
        for rk in ('description', 'material', 'attributes', 'variants', 'specifications', 'specs'):
            val = row.get(rk)
            if val not in (None, '', [], {}):
                raw_meta[rk] = val
        if raw_meta:
            encoded = json.dumps(raw_meta, ensure_ascii=False)
            if len(encoded.encode('utf-8')) > 4096:
                raw_meta = {'description': str(raw_meta.get('description') or '')[:1000]} if raw_meta.get('description') else {}
        items[slug] = {
            'slug': slug, 'external_key': f'apify:{short_id}',
            'market': market, 'platform': platform, 'title': title.strip()[:1000], 'url': url,
            'image_url': _web_url(_field(row, mapping, 'image')), 'currency': currency,
            'price_local': format(price, 'f') if price is not None else None,
            'price_confidence': confidence,
            'monthly_sales': sales,
            'sales_raw': str(sales_raw)[:200] if isinstance(sales_raw, (int, float, str)) else None,
            'observed_at': observed_at,
            **({'raw': raw_meta} if raw_meta else {}),
        }
    return list(items.values())


def apify_search(
    conn: sqlite3.Connection, *, market: str, platform: str, keyword: str,
    limit: int = DEFAULT_LIMIT, refresh: bool = False, target_sku_id: int | None = None,
) -> dict[str, Any]:
    market, platform = str(market).strip().upper(), str(platform).strip().lower()
    if market not in MARKET_CURRENCIES or platform not in PLATFORMS:
        raise ApifyError('请选择支持的东南亚站点和平台。')
    if not isinstance(keyword, str):
        raise ApifyError('请填写 1 至 200 字的搜索关键词。')
    keyword = ' '.join(unicodedata.normalize('NFKC', keyword).split())
    if not 1 <= len(keyword) <= 200:
        raise ApifyError('请填写 1 至 200 字的搜索关键词。')
    if type(limit) is not int or not 1 <= limit <= MAX_ITEMS:
        raise ApifyError(f'单次条数须为 1 至 {MAX_ITEMS} 的整数。')
    if not isinstance(refresh, bool):
        raise ApifyError('强制刷新须为布尔值。')
    if target_sku_id is not None and conn.execute('SELECT 1 FROM skus WHERE id = ?', (target_sku_id,)).fetchone() is None:
        raise ApifyError('待反查的 SKU 已移除。', 404)

    platforms, monthly_limit = _load_config()
    config = platforms[platform]
    actor_id = str(config.get('actor_id') or '').replace('/', '~')
    mapping = config.get('input_mapping')
    if not ACTOR_ID_RE.fullmatch(actor_id) or not isinstance(mapping, dict):
        raise ApifyError('请先配置该平台的 Apify Actor ID 和输入映射。')
    if market not in config.get('supported_markets', MARKET_CURRENCIES):
        raise ApifyError('当前 Actor 未配置此站点，请更换 Actor 或通过 CSV 导入。')
    output_mapping = config.get('output_mapping', {})
    if not isinstance(output_mapping, dict) or any(
        not isinstance(fields, list) or any(not isinstance(field, str) for field in fields)
        for fields in output_mapping.values()
    ):
        raise ApifyError('Actor 输出映射须为由字段名数组组成的 JSON 对象。')
    try:
        divisor = Decimal(str(config.get('price_divisor', 1)))
        if not divisor.is_finite() or not 0 < divisor <= Decimal('1e9'):
            raise InvalidOperation
    except InvalidOperation:
        raise ApifyError('Actor 价格除数必须为正数且不得超过 1e9。') from None
    min_items = max(1, int(config.get('min_items') or 1))
    req_limit = min(MAX_ITEMS, max(limit, min_items))
    actor_input = _actor_input(mapping, keyword, market, platform, req_limit)
    estimate = _actor_estimate(config)
    token = _get_token()
    fingerprint = json.dumps([platform, market, keyword.casefold(), limit, config], sort_keys=True, ensure_ascii=False)
    cache_key = hashlib.sha256(fingerprint.encode('utf-8')).hexdigest()
    now = datetime.now(timezone.utc)
    created_at, month_key = now.isoformat(), now.strftime('%Y-%m')
    items = None if refresh else apify_get_cache(conn, cache_key, created_at)
    skipped = 0
    if items is None:
        if not TOKEN_RE.fullmatch(token):
            raise ApifyError('请先在工作台保存有效的 Apify Token，或设置 APIFY_API_TOKEN。')
        run_id = apify_reserve_run(
            conn, month_key, platform, market, actor_id, keyword, estimate, monthly_limit, created_at, cache_key,
            refresh=refresh,
        )
        if run_id == 'cache_ready':
            items = apify_get_cache(conn, cache_key, created_at)
            if items is None:
                raise ApifyError('采集缓存刚发生变化，请重新提交查询。', 409)
        elif run_id == 'in_flight':
            raise ApifyError('这组关键词正在采集，请稍后查看结果。', 409)
        elif run_id is None:
            raise ApifyError('本次额度预留将超过月度上限，请下月再试或通过 CSV 导入。', 429)

    cache_hit = items is not None
    if cache_hit:
        apify_log_cache_hit(conn, month_key, platform, market, actor_id, keyword, cache_key, len(items), created_at)
    else:
        try:
            raw_items = _fetch_items(
                actor_id,
                actor_input,
                token,
                req_limit,
                estimate,
                force_permission_level=config.get('force_permission_level'),
                market=market,
                platform=platform,
            )[:limit]
            finished_at = datetime.now(timezone.utc)
            items = _normalize_items(raw_items, config, market, platform, finished_at.isoformat())
            skipped = len(raw_items) - len(items)
        except Exception as exc:
            apify_finish_run(
                conn,
                run_id,
                items=None,
                finished_at=datetime.now(timezone.utc).isoformat(),
                unbilled=bool(getattr(exc, 'unbilled', False)),
            )
            raise
        apify_finish_run(
            conn, run_id, items=items, finished_at=finished_at.isoformat(),
            expires_at=(finished_at + CACHE_TTL).isoformat(),
            cache_empty=False,
        )

    try:
        imported_ids = apify_ingest_listings(conn, items, target_sku_id=target_sku_id)
    except sqlite3.IntegrityError:
        if target_sku_id is not None and conn.execute('SELECT 1 FROM skus WHERE id = ?', (target_sku_id,)).fetchone() is None:
            raise ApifyError('待反查的 SKU 已移除。', 404) from None
        raise
    if imported_ids:
        rate_cards = load_rate_cards()
        for sku_id in imported_ids:
            with conn:
                conn.execute('BEGIN IMMEDIATE')
                score_sku(conn, sku_id, rate_cards=rate_cards, commit=False)
    return {
        **_status(conn, platforms, monthly_limit, token),
        'cache_hit': cache_hit,
        'items_returned': len(items) + skipped,
        'imported': len(imported_ids),
        'sku_ids': sorted(imported_ids),
        'observations_imported': len(items),
        'skipped': skipped,
    }


def apify_fetch_discovery_items(
    conn: sqlite3.Connection,
    *,
    market: str,
    platform: str,
    keyword: str,
    limit: int = 30,
    refresh: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Fetch public Shopee/TikTok MY/SG items via Apify for upstream discovery only.

    Shares 7-day cache and $4.50/month soft cap with apify_search, never touches
    user browser cookies or downstream skus/market_listings tables.
    """
    market, platform = str(market).strip().upper(), str(platform).strip().lower()
    if market not in ('MY', 'SG') or platform not in PLATFORMS:
        raise ApifyError('上游发现云端采集仅支持 MY / SG 站点的 shopee 或 tiktok。')
    if not isinstance(keyword, str):
        raise ApifyError('请填写 1 至 200 字的搜索关键词。')
    keyword = ' '.join(unicodedata.normalize('NFKC', keyword).split())
    if not 1 <= len(keyword) <= 200:
        raise ApifyError('请填写 1 至 200 字的搜索关键词。')
    if type(limit) is not int or not 1 <= limit <= MAX_ITEMS:
        raise ApifyError(f'单次条数须为 1 至 {MAX_ITEMS} 的整数。')
    if not isinstance(refresh, bool) or not isinstance(dry_run, bool):
        raise ApifyError('refresh 与 dry_run 必须为布尔值。')

    platforms, monthly_limit = _load_config()
    config = platforms[platform]
    actor_id = str(config.get('actor_id') or '').replace('/', '~')
    mapping = config.get('input_mapping')
    if not ACTOR_ID_RE.fullmatch(actor_id) or not isinstance(mapping, dict):
        raise ApifyError('请先配置该平台的 Apify Actor ID 和输入映射。')
    if market not in config.get('supported_markets', MARKET_CURRENCIES):
        raise ApifyError('当前 Actor 未配置此站点，请更换 Actor 或通过 CSV 导入。')
    min_items = max(1, int(config.get('min_items') or 1))
    req_limit = min(MAX_ITEMS, max(limit, min_items))
    actor_input = _actor_input(mapping, keyword, market, platform, req_limit)
    estimate = _actor_estimate(config)
    token = _get_token()
    fingerprint = json.dumps([platform, market, keyword.casefold(), limit, config], sort_keys=True, ensure_ascii=False)
    cache_key = hashlib.sha256(fingerprint.encode('utf-8')).hexdigest()
    now = datetime.now(timezone.utc)
    created_at, month_key = now.isoformat(), now.strftime('%Y-%m')
    cached_items = None if refresh else apify_get_cache(conn, cache_key, created_at)

    if dry_run:
        status = _status(conn, platforms, monthly_limit, token)
        return {
            **status,
            'dry_run': True,
            'market': market,
            'platform': platform,
            'keyword': keyword,
            'limit': limit,
            'cache_hit': cached_items is not None,
            'cached_count': len(cached_items) if cached_items is not None else 0,
            'estimate_usd': 0.0 if cached_items is not None else float(estimate),
            'token_configured': bool(TOKEN_RE.fullmatch(token)),
            'items': [],
        }

    items = cached_items
    skipped = 0
    if items is None:
        if not TOKEN_RE.fullmatch(token):
            raise ApifyError('请先在工作台保存有效的 Apify Token，或设置 APIFY_API_TOKEN。')
        run_id = apify_reserve_run(
            conn, month_key, platform, market, actor_id, keyword, estimate, monthly_limit, created_at, cache_key,
            refresh=refresh,
        )
        if run_id == 'cache_ready':
            items = apify_get_cache(conn, cache_key, created_at)
            if items is None:
                raise ApifyError('采集缓存刚发生变化，请重新提交查询。', 409)
        elif run_id == 'in_flight':
            raise ApifyError('这组关键词正在采集，请稍后查看结果。', 409)
        elif run_id is None:
            raise ApifyError('本次额度预留将超过月度上限，请下月再试或通过 CSV 导入。', 429)

    cache_hit = items is not None
    if cache_hit:
        apify_log_cache_hit(conn, month_key, platform, market, actor_id, keyword, cache_key, len(items), created_at)
    else:
        try:
            raw_items = _fetch_items(
                actor_id, actor_input, token, req_limit, estimate,
                force_permission_level=config.get('force_permission_level'),
                market=market, platform=platform,
            )[:limit]
            finished_at = datetime.now(timezone.utc)
            items = _normalize_items(raw_items, config, market, platform, finished_at.isoformat())
            skipped = len(raw_items) - len(items)
        except Exception as exc:
            apify_finish_run(
                conn, run_id, items=None,
                finished_at=datetime.now(timezone.utc).isoformat(),
                unbilled=bool(getattr(exc, 'unbilled', False)),
            )
            raise
        apify_finish_run(
            conn, run_id, items=items, finished_at=finished_at.isoformat(),
            expires_at=(finished_at + CACHE_TTL).isoformat(),
            cache_empty=False,
        )

    return {
        **_status(conn, platforms, monthly_limit, token),
        'dry_run': False,
        'market': market,
        'platform': platform,
        'keyword': keyword,
        'cache_hit': cache_hit,
        'items_returned': len(items) + skipped,
        'skipped': skipped,
        'items': items,
    }

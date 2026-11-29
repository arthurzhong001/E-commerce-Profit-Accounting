"""Zero-browser Yiwugo (义乌购) public SSR search and product detail parser/collector."""

from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)


def canonical_yiwugo_detail(url_or_id: str) -> tuple[str, str]:
    text = str(url_or_id).strip()
    if re.fullmatch(r'\d{5,22}', text):
        return f'https://www.yiwugo.com/product/detail/{text}.html', text
    parsed = urlsplit(text)
    match = re.fullmatch(r'/product/detail/(\d{5,22})\.html', parsed.path)
    if parsed.scheme not in ('http', 'https') or parsed.hostname not in ('yiwugo.com', 'www.yiwugo.com') or not match:
        raise ValueError(f'请提供有效的义乌购商品编号或详情链接：{url_or_id!r}')
    pid = match.group(1)
    return f'https://www.yiwugo.com/product/detail/{pid}.html', pid


def _fetch_html(url: str, timeout: int = 20) -> str:
    req = Request(url, headers={
        'User-Agent': USER_AGENT,
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
    })
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read(6_000_000)
    return raw.decode('utf-8', errors='replace')


def _strip_tags(fragment: str) -> str:
    cleaned = re.sub(r'<[^>]+>', ' ', fragment)
    return ' '.join(html.unescape(cleaned).split())


def parse_yiwugo_search_html(page_html: str, *, keyword: str = '', limit: int = 20) -> list[dict[str, Any]]:
    """Extract product cards from Yiwugo search HTML (SSR state or anchor cards)."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    # 1. Check for SSR __INITIAL_STATE__ search list if present
    state_match = re.search(r'window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*;\s*</script>', page_html, re.S)
    if state_match:
        try:
            state = json.loads(state_match.group(1))
            candidates = (
                state.get('search', {}).get('productList')
                or state.get('productList')
                or state.get('products', {}).get('list')
                or []
            )
            for row in candidates:
                if not isinstance(row, dict):
                    continue
                pid = str(row.get('id') or row.get('productId') or '').strip()
                if not re.fullmatch(r'\d{5,22}', pid) or pid in seen:
                    continue
                seen.add(pid)
                raw_price = row.get('sellPrice') or row.get('price')
                price_cny = None
                if raw_price is not None:
                    try:
                        p = Decimal(str(raw_price))
                        # Yiwugo SSR often stores prices in fen (integer cents) when >= 100 and integer
                        if isinstance(raw_price, int) and p >= 50:
                            price_cny = format(p / Decimal('100'), '.2f')
                        else:
                            price_cny = format(p, '.2f')
                    except Exception:
                        price_cny = str(raw_price)
                items.append({
                    'platform': 'yiwugo',
                    'offer_id': pid,
                    'url': f'https://www.yiwugo.com/product/detail/{pid}.html',
                    'title': _strip_tags(str(row.get('title') or row.get('productName') or '')),
                    'price_cny': price_cny,
                    'moq': row.get('startNumber') or row.get('startNum') or 1,
                    'shop_name': row.get('shopName') or row.get('companyName'),
                    'supplier_province': '浙江省',
                    'keyword': keyword,
                })
                if len(items) >= limit:
                    return items
        except json.JSONDecodeError:
            pass

    # 2. Fallback: parse rendered HTML product links & surrounding card blocks
    pattern = re.compile(
        r'<a[^>]+href=["\'](?:https?://(?:www\.)?yiwugo\.com)?/product/detail/(\d{5,22})\.html[^"\']*["\'][^>]*>(.*?)</a>',
        re.I | re.S,
    )
    for match in pattern.finditer(page_html):
        pid = match.group(1)
        if pid in seen:
            continue
        title = _strip_tags(match.group(2))
        if len(title) < 3:
            # Look slightly wider around the link for title/price context
            start = max(0, match.start() - 400)
            end = min(len(page_html), match.end() + 800)
            window = page_html[start:end]
            title_attr = re.search(r'title=["\']([^"\']{4,160})["\']', window)
            title = html.unescape(title_attr.group(1)).strip() if title_attr else _strip_tags(window)[:120]
        if not title:
            continue
        start = max(0, match.start() - 300)
        end = min(len(page_html), match.end() + 900)
        snippet = _strip_tags(page_html[start:end])
        price_m = re.search(r'[¥￥]\s*(\d+(?:\.\d{1,2})?)', snippet)
        moq_m = re.search(r'(\d+)\s*[个件套包双只把片]\s*起批', snippet)
        seen.add(pid)
        items.append({
            'platform': 'yiwugo',
            'offer_id': pid,
            'url': f'https://www.yiwugo.com/product/detail/{pid}.html',
            'title': title[:160],
            'price_cny': price_m.group(1) if price_m else None,
            'moq': int(moq_m.group(1)) if moq_m else None,
            'shop_name': None,
            'supplier_province': '浙江省',
            'keyword': keyword,
        })
        if len(items) >= limit:
            break
    return items


def parse_yiwugo_detail_html(page_html: str, url: str) -> dict[str, Any]:
    """Extract SKUs, price tiers, MOQ, and attributes from Yiwugo product detail HTML."""
    canonical_url, pid = canonical_yiwugo_detail(url)
    title_m = re.search(r'<h1[^>]*>(.*?)</h1>', page_html, re.I | re.S) or re.search(r'<title>(.*?)</title>', page_html, re.I | re.S)
    title = _strip_tags(title_m.group(1)).replace('-义乌购', '').strip() if title_m else None
    skus: list[dict[str, Any]] = []
    tiers: list[dict[str, Any]] = []
    moq = None
    shop_name = None

    state_match = re.search(r'window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*;?\s*</script>', page_html, re.S)
    if state_match:
        try:
            state = json.loads(state_match.group(1))
            products = state.get('products') or {}
            detail = products.get('productDetailVO') or {}
            if detail.get('title'):
                title = _strip_tags(str(detail['title']))
            if detail.get('startNum') or detail.get('startNumber'):
                moq = int(detail.get('startNum') or detail.get('startNumber'))
            shop_info = state.get('shopInfo') or products.get('shopInfo') or {}
            shop_name = shop_info.get('shopName') or shop_info.get('companyName')
            for t in products.get('priceList') or detail.get('priceList') or []:
                if isinstance(t, dict) and t.get('sellPrice') is not None:
                    tiers.append({
                        'min_quantity': int(t.get('startNumber') or t.get('startNum') or 1),
                        'unit_price_cny': format(Decimal(str(t['sellPrice'])) / Decimal('100'), '.2f'),
                    })
            for row in products.get('productPropertySkuBoList') or []:
                if not isinstance(row, dict):
                    continue
                raw_cents = row.get('price')
                price_cny = format(Decimal(str(raw_cents)) / Decimal('100'), '.2f') if raw_cents is not None else None
                stock = row.get('stockNum', row.get('num'))
                skus.append({
                    'sku_id': str(row.get('id')) if row.get('id') is not None else None,
                    'option_name': str(row.get('propertyValues') or '').strip() or '默认规格',
                    'unit_price_cny': price_cny,
                    'stock': int(stock) if isinstance(stock, int) else None,
                })
        except (json.JSONDecodeError, ValueError, TypeError):
            pass

    if not skus:
        # Fallback regex for visible price & MOQ on detail page
        text = _strip_tags(page_html)
        prices = [m.group(1) for m in re.finditer(r'[¥￥]\s*(\d+\.\d{2})', text)]
        moq_m = re.search(r'(\d+)\s*[个件套包双只把片]\s*起批', text)
        if moq_m and moq is None:
            moq = int(moq_m.group(1))
        if prices:
            skus.append({
                'sku_id': None,
                'option_name': '页面可见起步价(待选规格)',
                'unit_price_cny': prices[0],
                'stock': None,
            })

    return {
        'schema_version': 'yiwugo-detail-v1',
        'captured_at': datetime.now(timezone.utc).isoformat(),
        'platform': 'yiwugo',
        'offer_id': pid,
        'url': canonical_url,
        'title': title,
        'shop_name': shop_name,
        'supplier_province': '浙江省',
        'recommended_warehouse': 'yiwu',
        'moq_pieces': moq or 1,
        'price_tiers': tiers,
        'skus': skus,
    }


def search_yiwugo(keyword: str, *, page: int = 1, limit: int = 20) -> dict[str, Any]:
    keyword = keyword.strip()
    if not keyword:
        raise ValueError('请提供义乌购中文搜索关键词')
    search_url = f'https://www.yiwugo.com/search/s.html?q={quote(keyword)}&cpage={page}'
    page_html = _fetch_html(search_url)
    items = parse_yiwugo_search_html(page_html, keyword=keyword, limit=limit)
    return {
        'schema_version': 'yiwugo-search-v1',
        'captured_at': datetime.now(timezone.utc).isoformat(),
        'keyword': keyword,
        'search_url': search_url,
        'count': len(items),
        'items': items,
    }


def fetch_yiwugo_detail(url_or_id: str) -> dict[str, Any]:
    url, _ = canonical_yiwugo_detail(url_or_id)
    page_html = _fetch_html(url)
    return parse_yiwugo_detail_html(page_html, url)

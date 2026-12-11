"""Zero-browser Yiwugo (义乌购) CSRF JSON search and SSR detail SKU/MOQ collector."""

from __future__ import annotations

import html
import http.cookiejar
import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import quote, urlsplit
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener, urlopen

from ..diagnostics import track_platform_call
from .baidu_b2b_client import _infer_province

USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)


def _direct_first_openers(cj: http.cookiejar.CookieJar | None = None) -> list[Any]:
    handlers = [HTTPCookieProcessor(cj)] if cj is not None else []
    return [
        build_opener(ProxyHandler({}), *handlers),
        build_opener(*handlers),
    ]


def canonical_yiwugo_detail(url_or_id: str) -> tuple[str, str]:
    text = str(url_or_id).strip()
    if re.fullmatch(r'\d{5,22}', text):
        return f'https://www.yiwugo.com/product/detail/{text}.html', text
    parsed = urlsplit(text)
    match = (
        re.fullmatch(r'/product/detail/(\d{5,22})\.html', parsed.path)
        or re.fullmatch(r'/products/(\d{5,22})/?', parsed.path)
    )
    if parsed.scheme not in ('http', 'https') or parsed.hostname not in ('yiwugo.com', 'www.yiwugo.com', 'wap.yiwugo.com') or not match:
        raise ValueError(f'请提供有效的义乌购商品编号或详情链接：{url_or_id!r}')
    pid = match.group(1)
    return f'https://www.yiwugo.com/product/detail/{pid}.html', pid


def _fetch_html(url: str, timeout: int = 20) -> str:
    headers = {
        'User-Agent': USER_AGENT,
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
    }
    last_exc: Exception | None = None
    for opener in _direct_first_openers():
        try:
            with opener.open(Request(url, headers=headers), timeout=timeout) as resp:
                raw = resp.read(6_000_000)
            return raw.decode('utf-8', errors='replace')
        except Exception as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


def _strip_tags(fragment: str) -> str:
    cleaned = re.sub(r'<[^>]+>', ' ', str(fragment or ''))
    return ' '.join(html.unescape(cleaned).split())


def _cents_to_cny(raw_price: Any) -> str | None:
    if raw_price is None or isinstance(raw_price, bool) or raw_price == '':
        return None
    try:
        d = Decimal(str(raw_price))
        if not d.is_finite() or d <= 0:
            return None
        # Yiwugo API/SSR stores prices in integer fen (cents), e.g., 455 -> 4.55 CNY, 35 -> 0.35 CNY
        if isinstance(raw_price, int) or re.fullmatch(r'\d+', str(raw_price).strip()):
            return format(d / Decimal('100'), '.2f')
        return format(d, '.2f')
    except Exception:
        return None


def _extract_initial_state(page_html: str) -> dict[str, Any] | None:
    m = re.search(r'window\.__INITIAL_STATE__\s*=\s*', page_html)
    if not m:
        return None
    pos = m.end()
    while pos < len(page_html) and page_html[pos] in ' \t\r\n':
        pos += 1
    try:
        obj, _ = json.JSONDecoder().raw_decode(page_html, pos)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def _normalize_image_url(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get('url') or value.get('picUrl') or value.get('picture') or value.get('imgUrl')
    if not isinstance(value, str):
        return None
    s = value.strip()
    if s.startswith('//'):
        s = 'https:' + s
    if s.startswith(('http://', 'https://')) and len(s) <= 2048:
        return s
    return None


def parse_yiwugo_api_prslist(prslist: list[dict[str, Any]], *, keyword: str = '', limit: int = 20) -> list[dict[str, Any]]:
    """Parse product records from Yiwugo /api/search/s.html content.prslist."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in prslist:
        if not isinstance(row, dict):
            continue
        pid = str(row.get('id') or '').strip()
        if not re.fullmatch(r'\d{5,22}', pid) or pid in seen:
            continue
        seen.add(pid)
        price_cny = _cents_to_cny(row.get('sellPrice'))
        moq_raw = row.get('startNum') or row.get('startNumber')
        moq = int(moq_raw) if isinstance(moq_raw, int) and not isinstance(moq_raw, bool) and moq_raw > 0 else (
            int(moq_raw) if isinstance(moq_raw, str) and moq_raw.strip().isdigit() and int(moq_raw.strip()) > 0 else None
        )
        image_url = _normalize_image_url(
            row.get('picture') or row.get('picUrl') or row.get('imageUrl') or row.get('picture2')
        )
        items.append({
            'platform': 'yiwugo',
            'source_channel': '义乌购商贸城档口',
            'offer_id': pid,
            'url': f'https://www.yiwugo.com/product/detail/{pid}.html',
            'image_url': image_url,
            'title': _strip_tags(row.get('title')),
            'price_cny': price_cny,
            'unit': row.get('metric') or '件',
            'moq': moq,
            'shop_name': _strip_tags(row.get('shopName')) or None,
            'location': _strip_tags(row.get('factoryAddress') or row.get('marketinfo') or '浙江义乌'),
            'supplier_province': '浙江省',
            'online_order_supported': str(row.get('onlineOrderFlag', '')) == '1',
            'keyword': keyword,
        })
        if len(items) >= limit:
            break
    return items


def parse_yiwugo_search_html(page_html: str, *, keyword: str = '', limit: int = 20) -> list[dict[str, Any]]:
    """Extract product cards from Yiwugo search HTML (SSR state or anchor cards)."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    state = _extract_initial_state(page_html) or {}
    candidates = (
        (state.get('c') or {}).get('prslist')
        or (state.get('search') or {}).get('productList')
        or state.get('productList')
        or (state.get('products') or {}).get('list')
        or []
    )
    parsed_api = parse_yiwugo_api_prslist(candidates, keyword=keyword, limit=limit)
    if parsed_api:
        return parsed_api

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
        moq_m = re.search(r'(\d+)\s*[个件套包双只把片盒]\s*起批', snippet)
        seen.add(pid)
        items.append({
            'platform': 'yiwugo',
            'source_channel': '义乌购商贸城档口',
            'offer_id': pid,
            'url': f'https://www.yiwugo.com/product/detail/{pid}.html',
            'title': title[:160],
            'price_cny': price_m.group(1) if price_m else None,
            'unit': '件',
            'moq': int(moq_m.group(1)) if moq_m else None,
            'shop_name': None,
            'location': '浙江义乌',
            'supplier_province': '浙江省',
            'keyword': keyword,
        })
        if len(items) >= limit:
            break
    return items


def parse_yiwugo_detail_html(page_html: str, url: str) -> dict[str, Any]:
    """Extract SKUs, price tiers, MOQ, packing specs, and shop info from Yiwugo detail HTML.

    Supports both live SSR layout (`window.__INITIAL_STATE__.c.detail`) and hydrated client
    store layout (`window.__INITIAL_STATE__.products`).
    """
    canonical_url, pid = canonical_yiwugo_detail(url)
    title_m = re.search(r'<h1[^>]*>(.*?)</h1>', page_html, re.I | re.S) or re.search(r'<title>(.*?)</title>', page_html, re.I | re.S)
    title = _strip_tags(title_m.group(1)).replace('-义乌购', '').replace('_义乌购', '').strip() if title_m else None
    skus: list[dict[str, Any]] = []
    tiers: list[dict[str, Any]] = []
    attributes: dict[str, str] = {}
    packing_info: dict[str, Any] = {}
    moq = None
    sell_price_cny = None
    unit = '件'
    shop_name = None
    delivery_place = '浙江省金华市义乌市'
    fixed_quote = None

    state = _extract_initial_state(page_html)
    if state is not None:
        try:
            c_node = state.get('c') if isinstance(state.get('c'), dict) else {}
            # Live SSR puts detail under state['c']['detail']; hydrated store may use state['products']
            container = c_node.get('detail') if isinstance(c_node.get('detail'), dict) else (state.get('products') or {})
            detail = container.get('productDetailVO') or {}

            if detail.get('title'):
                title = _strip_tags(detail['title'])
            if detail.get('metric'):
                unit = str(detail['metric']).strip() or '件'
            if detail.get('placeOfDelivery'):
                delivery_place = str(detail['placeOfDelivery']).strip()

            raw_moq = detail.get('startNumber') or detail.get('startNum')
            if isinstance(raw_moq, int) and not isinstance(raw_moq, bool) and raw_moq > 0:
                moq = raw_moq
            elif isinstance(raw_moq, str) and raw_moq.strip().isdigit() and int(raw_moq.strip()) > 0:
                moq = int(raw_moq.strip())

            sell_price_cny = _cents_to_cny(detail.get('sellPrice'))

            shop_info = c_node.get('shop') or state.get('shopInfo') or container.get('shopInfo') or {}
            if isinstance(shop_info, dict):
                shop_name = shop_info.get('shopName') or shop_info.get('companyName') or shop_info.get('contacter')

            # Tiered prices: sdiProductsPriceList or priceList
            raw_tiers = container.get('sdiProductsPriceList') or container.get('priceList') or detail.get('priceList') or []
            tier_quantities_known = True
            for t in raw_tiers:
                if not isinstance(t, dict):
                    tier_quantities_known = False
                    continue
                t_price = _cents_to_cny(t.get('sellPrice') or t.get('price'))
                raw_tier_min = t.get('startNumber') or t.get('startNum') or t.get('minNum')
                raw_tier_str = str(raw_tier_min).strip() if raw_tier_min is not None else ''
                if not re.fullmatch(r'[0-9]+', raw_tier_str) or int(raw_tier_str) <= 0:
                    tier_quantities_known = False
                    continue
                if t_price is not None:
                    tiers.append({'min_quantity': int(raw_tier_str), 'unit_price_cny': t_price})
            if tiers and moq is None:
                moq = min(t['min_quantity'] for t in tiers)

            # Variant SKUs: productPropertySkuBoList
            raw_skus = container.get('productPropertySkuBoList') or []
            for row in raw_skus:
                if not isinstance(row, dict):
                    continue
                price_cny = _cents_to_cny(row.get('price') if row.get('price') is not None else row.get('sellPrice'))
                raw_stock = row.get('stockNum', row.get('stock', row.get('num')))
                parsed_stock: int | None = None
                if isinstance(raw_stock, int) and not isinstance(raw_stock, bool):
                    parsed_stock = raw_stock
                elif isinstance(raw_stock, str) and re.fullmatch(r'[0-9]+', raw_stock.strip()):
                    parsed_stock = int(raw_stock.strip())
                # Yiwugo uses 99999999999 as placeholder "unlimited/abundant stock"
                stock = parsed_stock if (parsed_stock is not None and parsed_stock < 9_000_000_000) else None
                stock_unlimited = parsed_stock is not None and parsed_stock >= 9_000_000_000
                skus.append({
                    'sku_id': str(row.get('id')) if row.get('id') is not None else None,
                    'option_name': str(row.get('propertyValues') or '').strip() or '默认规格',
                    'unit_price_cny': price_cny or sell_price_cny,
                    'stock': stock,
                    'in_stock': True if stock_unlimited else (stock > 0 if stock is not None else True),
                })

            # Extended attributes & packing info
            for ext in container.get('productExtendList') or []:
                if isinstance(ext, dict) and ext.get('name') and ext.get('value'):
                    attributes[str(ext['name']).strip()] = str(ext['value']).strip()
            pack_bo = container.get('productPackingBo')
            if isinstance(pack_bo, dict):
                packing_info = {k: v for k, v in pack_bo.items() if v not in (None, '', 0)}
            img_list = container.get('productImgList') or []
            detail_image = _normalize_image_url(
                detail.get('picture') or detail.get('picture2') or (img_list[0] if img_list else None)
            )

            # Keep an exact MOQ/price pair for the workbench. Search-card prices,
            # fallback MOQ, and the cheapest higher-volume tier can misstate costs.
            if moq and not isinstance(moq, bool) and detail.get('metric') and tier_quantities_known:
                unit_price = None
                variant = None
                tier_price = None
                if raw_tiers and len(tiers) == len(raw_tiers):
                    eligible = [tier for tier in tiers if tier['min_quantity'] <= moq]
                    if eligible:
                        threshold = max(tier['min_quantity'] for tier in eligible)
                        prices = {tier['unit_price_cny'] for tier in eligible if tier['min_quantity'] == threshold}
                        if len(prices) == 1:
                            tier_price = prices.pop()
                if not raw_skus:
                    unit_price = tier_price if raw_tiers else sell_price_cny
                elif len(raw_skus) == len(skus):
                    in_stock_skus = [s for s in skus if s['in_stock'] and s.get('unit_price_cny')]
                    sku_prices = {s['unit_price_cny'] for s in in_stock_skus}
                    if len(sku_prices) == 1:
                        only_sku_price = sku_prices.pop()
                        if not raw_tiers or tier_price == only_sku_price:
                            unit_price = only_sku_price
                            if len(in_stock_skus) == 1:
                                variant = in_stock_skus[0]['option_name']
                if unit_price:
                    fixed_quote = {'price_cny': unit_price, 'moq': moq, 'unit': unit, 'variant': variant}
        except (json.JSONDecodeError, ValueError, TypeError):
            pass

    if not skus and sell_price_cny is not None:
        skus.append({
            'sku_id': None,
            'option_name': '默认统规',
            'unit_price_cny': sell_price_cny,
            'stock': None,
            'in_stock': True,
        })

    if not skus:
        text = _strip_tags(page_html)
        prices = [m.group(1) for m in re.finditer(r'[¥￥]\s*(\d+\.\d{2})', text)]
        moq_m = re.search(r'(\d+)\s*[个件套包双只把片盒]\s*起批', text)
        if moq_m and moq is None:
            moq = int(moq_m.group(1))
        if prices:
            sell_price_cny = prices[0]
            skus.append({
                'sku_id': None,
                'option_name': '页面可见起步价',
                'unit_price_cny': prices[0],
                'stock': None,
                'in_stock': True,
            })

    sku_prices = [Decimal(s['unit_price_cny']) for s in skus if s.get('unit_price_cny')]
    tier_prices = [Decimal(t['unit_price_cny']) for t in tiers if t.get('unit_price_cny')]
    all_prices = sku_prices + tier_prices + ([Decimal(sell_price_cny)] if sell_price_cny else [])
    min_price_cny = format(min(all_prices), '.2f') if all_prices else None
    max_price_cny = format(max(all_prices), '.2f') if all_prices else None

    return {
        'schema_version': 'yiwugo-detail-v2',
        'captured_at': datetime.now(timezone.utc).isoformat(),
        'platform': 'yiwugo',
        'offer_id': pid,
        'url': canonical_url,
        'image_url': locals().get('detail_image'),
        'title': title,
        'shop_name': shop_name,
        'delivery_place': delivery_place,
        'supplier_province': _infer_province(delivery_place),
        'recommended_warehouse': 'yiwu',
        'unit': unit,
        'moq_pieces': moq or 1,
        'fixed_quote': fixed_quote,
        'min_unit_price_cny': min_price_cny,
        'max_unit_price_cny': max_price_cny,
        'price_tiers': tiers,
        'skus': skus,
        'attributes': attributes,
        'packing_info': packing_info,
    }


def search_yiwugo(keyword: str, *, page: int = 1, limit: int = 20) -> dict[str, Any]:
    keyword = keyword.strip()
    if not keyword:
        raise ValueError('请提供义乌购中文搜索关键词')
    landing_url = f'https://www.yiwugo.com/search/s.html?q={quote(keyword)}&cpage={page}'
    api_url = f'https://www.yiwugo.com/api/search/s.html?q={quote(keyword)}&cpage={page}'

    with track_platform_call('sourcing', 'yiwugo', action='search', url=landing_url, keyword=keyword) as diag:
        items: list[dict[str, Any]] = []
        total_found = None
        last_exc: Exception | None = None
        for bypass_proxy in (True, False):
            cj = http.cookiejar.CookieJar()
            handlers = [HTTPCookieProcessor(cj)]
            if bypass_proxy:
                handlers.insert(0, ProxyHandler({}))
            opener = build_opener(*handlers)
            try:
                req_html = Request(landing_url, headers={'User-Agent': USER_AGENT, 'Accept-Language': 'zh-CN,zh;q=0.9'})
                with opener.open(req_html, timeout=18) as resp:
                    page_html = resp.read(4_000_000).decode('utf-8', errors='replace')

                csrf = (_extract_initial_state(page_html) or {}).get('csrf')

                if csrf:
                    req_api = Request(
                        api_url,
                        headers={
                            'User-Agent': USER_AGENT,
                            'Referer': landing_url,
                            'Accept': 'application/json, text/plain, */*',
                            'x-csrf-token': str(csrf),
                            'X-Requested-With': 'XMLHttpRequest',
                        },
                    )
                    with opener.open(req_api, timeout=18) as api_resp:
                        api_payload = json.loads(api_resp.read(4_000_000).decode('utf-8', errors='replace'))
                    content = api_payload.get('content') or {}
                    total_found = content.get('numfound')
                    items = parse_yiwugo_api_prslist(content.get('prslist') or [], keyword=keyword, limit=limit)

                if not items:
                    items = parse_yiwugo_search_html(page_html, keyword=keyword, limit=limit)
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
        if last_exc is not None and not items:
            raise last_exc

        diag['items_count'] = len(items)
        if not items:
            diag['status'] = 'empty'
            diag['reason'] = '义乌购未返回匹配商品（可能是搜索词过于生僻或接口受限）'

        return {
            'schema_version': 'yiwugo-search-v2',
            'captured_at': datetime.now(timezone.utc).isoformat(),
            'keyword': keyword,
            'search_url': landing_url,
            'total_found': total_found,
            'count': len(items),
            'items': items,
        }


def fetch_yiwugo_detail(url_or_id: str) -> dict[str, Any]:
    url, _ = canonical_yiwugo_detail(url_or_id)
    with track_platform_call('sourcing', 'yiwugo', action='detail', url=url) as diag:
        page_html = _fetch_html(url)
        result = parse_yiwugo_detail_html(page_html, url)
        diag['items_count'] = len(result['skus'])
        if not result.get('min_unit_price_cny'):
            diag['status'] = 'partial'
            diag['reason'] = '义乌购详情页未解析出明确人民币单价（可能为价格面议）'
        return result

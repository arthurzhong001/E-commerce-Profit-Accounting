"""Zero-login national factory aggregator via Baidu AiCaigou (百度爱采购 b2b.baidu.com).

Aggregates wholesale factory quotes across 搜好货, 卓采汇, 慧聪网, 一呼百应, 找商网, 中国制造网,
and direct industrial-belt manufacturers across Guangdong, Zhejiang, Hebei, Jiangsu, Shandong, etc.

Resilience against Windows VPN/Proxy 403s:
1. Bypasses Windows system proxy (`ProxyHandler({})`) + warms up `b2b.baidu.com` cookies so domestic
   requests do not exit through US/overseas proxy IPs (which Baidu WAF blocks with HTTP 403).
2. If direct HTTP still receives 403 or a security challenge (e.g. TUN-mode global VPN), automatically
   falls back to the local 9222 Chrome/Edge research browser via CDP (`window.data.productList`).
"""

from __future__ import annotations

import html
import http.cookiejar
import json
import re
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

from ..diagnostics import track_platform_call

USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)

BROWSER_HEADERS = {
    'User-Agent': USER_AGENT,
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
    'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
    'Referer': 'https://b2b.baidu.com/',
    'Sec-Fetch-Dest': 'document',
    'Sec-Fetch-Mode': 'navigate',
    'Sec-Fetch-Site': 'same-origin',
    'Upgrade-Insecure-Requests': '1',
}

PROVINCE_PREFIXES = (
    '黑龙江', '内蒙古', '广东', '广西', '浙江', '江苏', '福建', '江西', '湖南', '湖北',
    '河南', '河北', '山东', '山西', '陕西', '甘肃', '青海', '四川', '云南', '贵州',
    '安徽', '辽宁', '吉林', '海南', '宁夏', '新疆', '西藏', '北京', '上海', '天津', '重庆',
)


def _infer_province(location: str | None) -> str | None:
    text = (location or '').strip()
    if not text:
        return None
    for p in PROVINCE_PREFIXES:
        if text.startswith(p):
            if p in ('北京', '上海', '天津', '重庆'):
                return p + '市'
            if p in ('广西', '内蒙古', '宁夏', '新疆', '西藏'):
                return p
            return p + '省'
    return None


def _parse_cny_price(raw_price: Any, currency: str | None) -> str | None:
    if raw_price is None:
        return None
    s = str(raw_price).strip().replace(',', '')
    curr = str(currency or '元').strip()
    if not s or '面议' in s or '询价' in s:
        return None
    multiplier = Decimal('1')
    if '万' in s or '万' in curr:
        multiplier = Decimal('10000')
        s = s.replace('万', '').strip()
    m = re.match(r'^(\d+(?:\.\d+)?)', s)
    if not m:
        return None
    try:
        val = Decimal(m.group(1)) * multiplier
        return format(val, '.2f') if val > 0 and val.is_finite() else None
    except InvalidOperation:
        return None


def _extract_landing_url(jump_url: str | None) -> str | None:
    if not jump_url:
        return None
    try:
        qs = parse_qs(urlsplit(jump_url).query)
        if qs.get('url'):
            return unquote(qs['url'][0])
    except Exception:
        pass
    return jump_url


def parse_baidu_b2b_data(data: dict[str, Any], *, keyword: str = '', limit: int = 30) -> list[dict[str, Any]]:
    """Extract structured factory quotes from Baidu B2B `window.data` dictionary."""
    if not isinstance(data, dict):
        return []
    raw_list = data.get('productList') or (data.get('pageData') or {}).get('productList') or []
    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for row in raw_list:
        if not isinstance(row, dict):
            continue
        oid = str(row.get('id') or '').strip()
        if not oid or oid in seen_ids:
            continue
        title = html.unescape(re.sub(r'<[^>]+>', '', str(row.get('fullName') or ''))).strip()
        if not title:
            continue
        price_cny = _parse_cny_price(row.get('price'), row.get('pCurrency'))
        if price_cny is None:
            continue
        seen_ids.add(oid)
        min_val = row.get('minValue')
        moq = int(min_val) if isinstance(min_val, int) and min_val > 0 else (
            int(min_val) if isinstance(min_val, str) and min_val.isdigit() and int(min_val) > 0 else 1
        )
        loc = str(row.get('location') or row.get('fhLocation') or '').strip()
        upstream = str(row.get('from') or '百度爱采购').strip()
        provider = str(row.get('fullProviderName') or (row.get('shop') or {}).get('name') or '').strip() or None
        url = _extract_landing_url(row.get('jumpUrl') or row.get('jUrl'))
        items.append({
            'platform': 'baidu_b2b',
            'source_channel': f'爱采购·{upstream}',
            'offer_id': oid,
            'url': url,
            'title': title[:180],
            'price_cny': price_cny,
            'unit': str(row.get('unit') or '件').strip() or '件',
            'moq': moq,
            'shop_name': provider,
            'location': loc or None,
            'supplier_province': _infer_province(loc),
            'category_path': row.get('category'),
            'is_ad': bool(row.get('advert') or row.get('adnew')),
            'keyword': keyword,
        })
        if len(items) >= limit:
            break
    return items


def parse_baidu_b2b_html(page_html: str, *, keyword: str = '', limit: int = 30) -> list[dict[str, Any]]:
    """Extract structured factory quotes from Baidu B2B search HTML (`window.data`)."""
    m = re.search(r'window\.data\s*=\s*(\{.*?\})\s*;\s*(?:window\.|</script>)', page_html, re.S)
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError:
        return []
    return parse_baidu_b2b_data(data, keyword=keyword, limit=limit)


def _fetch_baidu_b2b_via_http(url: str, *, bypass_proxy: bool) -> str:
    cj = http.cookiejar.CookieJar()
    handlers = [HTTPCookieProcessor(cj)]
    if bypass_proxy:
        handlers.insert(0, ProxyHandler({}))
    opener = build_opener(*handlers)
    # Warm up session cookies on homepage (fast, avoids bare deep-link WAF 403)
    try:
        with opener.open(Request('https://b2b.baidu.com/', headers=BROWSER_HEADERS), timeout=8) as warm:
            warm.read(65536)
    except Exception:
        pass
    with opener.open(Request(url, headers=BROWSER_HEADERS), timeout=16) as resp:
        return resp.read(5_000_000).decode('utf-8', errors='replace')


def _fetch_baidu_b2b_via_cdp(url: str, *, port: int = 9222, wait_for_human_seconds: int = 45) -> dict[str, Any] | None:
    """Fallback to the real Chrome/Edge browser on port 9222 when Python urllib hits Baidu 403."""
    from .browser_cdp import CDPController, _get_or_create_research_tab, ensure_local_browser

    ensure_local_browser(port=port)
    tab, _ = _get_or_create_research_tab(port, reuse_tab=True)
    ws_url = tab.get('webSocketDebuggerUrl')
    if not ws_url:
        return None
    cdp = CDPController(ws_url)
    try:
        cdp.call('Page.enable')
        cdp.call('Runtime.enable')
        cdp.call('Page.navigate', {'url': url})
        time.sleep(3.2)
        check_expr = (
            "(() => ({ title: document.title, href: location.href, "
            "gated: /百度安全验证|wappass\\.baidu\\.com/i.test(document.title + ' ' + location.href), "
            "hasData: Boolean(window.data && (window.data.productList || (window.data.pageData && window.data.pageData.productList))) }))()"
        )
        chk = (cdp.call('Runtime.evaluate', {'expression': check_expr, 'returnByValue': True}).get('result') or {}).get('value') or {}
        if chk.get('gated') and wait_for_human_seconds > 0:
            try:
                cdp.call('Page.bringToFront')
            except Exception:
                pass
            deadline = time.monotonic() + wait_for_human_seconds
            while time.monotonic() < deadline:
                time.sleep(2.5)
                chk = (cdp.call('Runtime.evaluate', {'expression': check_expr, 'returnByValue': True}).get('result') or {}).get('value') or {}
                if not chk.get('gated'):
                    time.sleep(2.0)
                    break
        data_expr = 'JSON.stringify((window.data && {productList: window.data.productList || (window.data.pageData && window.data.pageData.productList)}) || null)'
        res = cdp.call('Runtime.evaluate', {'expression': data_expr, 'returnByValue': True})
        raw_json = (res.get('result') or {}).get('value')
        return json.loads(raw_json) if raw_json and raw_json != 'null' else None
    finally:
        cdp.close()


def search_baidu_b2b(
    keyword: str,
    *,
    page: int = 1,
    limit: int = 30,
    use_cdp_fallback: bool = True,
    cdp_port: int = 9222,
) -> dict[str, Any]:
    keyword = keyword.strip()
    if not keyword:
        raise ValueError('请提供中文采购搜索关键词')
    url = f'https://b2b.baidu.com/s?q={quote(keyword)}&p={page}'
    with track_platform_call('sourcing', 'baidu_b2b', action='search', url=url, keyword=keyword) as diag:
        items: list[dict[str, Any]] = []
        transport_used = 'direct_no_proxy'
        http_err: Exception | None = None

        # 1. Try direct NO_PROXY first (crucial on Windows when US/SEA VPN system proxy is active), then system proxy
        for bypass in (True, False):
            try:
                page_html = _fetch_baidu_b2b_via_http(url, bypass_proxy=bypass)
                items = parse_baidu_b2b_html(page_html, keyword=keyword, limit=limit)
                if items:
                    transport_used = 'direct_no_proxy' if bypass else 'system_proxy'
                    break
            except Exception as exc:
                http_err = exc

        # 2. If HTTP was blocked by Baidu 403 / TUN-mode overseas VPN, fall back to real Chrome CDP on port 9222
        if not items and use_cdp_fallback:
            try:
                cdp_data = _fetch_baidu_b2b_via_cdp(url, port=cdp_port)
                if cdp_data:
                    items = parse_baidu_b2b_data(cdp_data, keyword=keyword, limit=limit)
                    if items:
                        transport_used = 'chrome_cdp_fallback'
            except Exception as cdp_exc:
                if http_err is None:
                    http_err = cdp_exc

        if not items and http_err is not None:
            diag['hint'] = '百度爱采购拦截了海外代理 IP（HTTP 403）；请将 b2b.baidu.com 加入代理直连规则，或开启 9222 浏览器兜底'
            raise http_err

        diag['items_count'] = len(items)
        diag['extra'] = {'transport': transport_used}
        if not items:
            diag['status'] = 'empty'
            diag['reason'] = '百度爱采购未解析出有效标价商品（可能全为面议或触发安全验证）'
        return {
            'schema_version': 'baidu-b2b-search-v2',
            'captured_at': datetime.now(timezone.utc).isoformat(),
            'keyword': keyword,
            'search_url': url,
            'transport': transport_used,
            'count': len(items),
            'items': items,
        }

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
from urllib.parse import parse_qs, quote, urljoin, urlsplit

from ..io import safe_http_url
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


CITY_TO_PROVINCE = {
    '义乌': '浙江省', '金华': '浙江省', '宁波': '浙江省', '温州': '浙江省', '杭州': '浙江省', '台州': '浙江省', '绍兴': '浙江省',
    '深圳': '广东省', '东莞': '广东省', '广州': '广东省', '佛山': '广东省', '中山': '广东省', '汕头': '广东省', '揭阳': '广东省', '惠州': '广东省',
    '泉州': '福建省', '厦门': '福建省', '福州': '福建省', '莆田': '福建省',
    '苏州': '江苏省', '南通': '江苏省', '常州': '江苏省', '无锡': '江苏省', '南京': '江苏省',
    '青岛': '山东省', '临沂': '山东省', '济南': '山东省', '潍坊': '山东省',
    '保定': '河北省', '石家庄': '河北省', '沧州': '河北省', '郑州': '河南省', '武汉': '湖北省', '长沙': '湖南省', '成都': '四川省',
}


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
    for city, prov in CITY_TO_PROVINCE.items():
        if city in text:
            return prov
    return None


def _parse_cny_price(raw_price: Any, currency: str | None) -> str | None:
    if raw_price is None:
        return None
    s = re.sub(r'^[¥￥\s]+', '', str(raw_price).strip().replace(',', ''))
    curr = str(currency or '元').strip()
    if not s or '面议' in s or '询价' in s:
        return None
    if curr and not any(tok in curr.upper() for tok in ('元', '人民币', 'CNY', 'RMB', '¥', '￥', '万')):
        return None
    m = re.match(r'^(\d+(?:\.\d+)?)\s*(万)?', s)
    if not m:
        return None
    multiplier = Decimal('10000') if (m.group(2) == '万' or '万' in curr) else Decimal('1')
    try:
        val = Decimal(m.group(1)) * multiplier
        return format(val, '.2f') if val > 0 and val.is_finite() else None
    except InvalidOperation:
        return None


def _extract_landing_url(jump_url: str | None) -> str | None:
    if not jump_url:
        return None
    try:
        normalized = safe_http_url(urljoin('https://b2b.baidu.com/', str(jump_url).strip()))
        if normalized is None:
            return None
        qs = parse_qs(urlsplit(normalized).query)
        if qs.get('url'):
            return safe_http_url(urljoin('https://b2b.baidu.com/', qs['url'][0].strip()))
        return normalized
    except ValueError:
        return None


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
        min_text = str(min_val).strip() if min_val is not None else ''
        m_moq = re.fullmatch(r'(\d+)(?:\.0+)?\s*(?:件|个|只|套|包|盒|把|支|条|片|张|双|对|枚|台|本|瓶|根|块|卷|副|贴|罐|排|卡)?', min_text)
        moq_known = m_moq is not None and int(m_moq.group(1)) > 0
        moq = int(m_moq.group(1)) if moq_known else 1
        currency = str(row.get('pCurrency') or '元').strip().upper()
        raw_price = re.sub(r'^[¥￥\s]+', '', str(row.get('price')).strip())
        curr_base = currency.split('/', 1)[0].strip()
        fixed_price = curr_base in ('元', '人民币', 'CNY', 'RMB', '¥', '￥') and bool(
            re.fullmatch(r'(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?', raw_price),
        )
        loc = str(row.get('location') or row.get('fhLocation') or '').strip()
        upstream = str(row.get('from') or '百度爱采购').strip()
        provider = str(row.get('fullProviderName') or (row.get('shop') or {}).get('name') or '').strip() or None
        url = _extract_landing_url(row.get('jumpUrl') or row.get('jUrl'))
        img_raw = next((row.get(k) for k in ('picUrl', 'imgUrl', 'image', 'pic', 'img', 'thumb') if row.get(k)), None)
        image_url = None
        if isinstance(img_raw, str):
            img_s = img_raw.strip()
            if img_s.startswith('//'):
                img_s = 'https:' + img_s
            if img_s.startswith(('http://', 'https://')) and len(img_s) <= 2048:
                image_url = img_s
        items.append({
            'platform': 'baidu_b2b',
            'source_channel': f'爱采购·{upstream}',
            'offer_id': oid,
            'url': url,
            'image_url': image_url,
            'title': title[:180],
            'price_cny': price_cny,
            'unit': str(row.get('unit') or '件').strip() or '件',
            'moq': moq,
            'fixed_quote': fixed_price and moq_known and bool(str(row.get('unit') or '').strip()),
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
    m = re.search(r'window\.data\s*=\s*', page_html)
    if not m:
        return []
    pos = m.end()
    while pos < len(page_html) and page_html[pos] in ' \t\r\n':
        pos += 1
    try:
        data, _ = json.JSONDecoder().raw_decode(page_html, pos)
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
    try:
        from .browser_cdp import CDPController, _get_or_create_research_tab, ensure_local_browser
    except ImportError:
        return None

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
                transport_used = 'direct_no_proxy' if bypass else 'system_proxy'
                http_err = None
                break
            except Exception as exc:
                http_err = exc

        # 2. If HTTP was blocked by Baidu 403 / TUN-mode overseas VPN, fall back to real Chrome CDP on port 9222
        if http_err is not None and use_cdp_fallback:
            try:
                cdp_data = _fetch_baidu_b2b_via_cdp(url, port=cdp_port)
                if cdp_data is not None:
                    items = parse_baidu_b2b_data(cdp_data, keyword=keyword, limit=limit)
                    transport_used = 'chrome_cdp_fallback'
                    http_err = None
            except Exception:
                pass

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

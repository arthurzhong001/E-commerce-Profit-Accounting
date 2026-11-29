"""Zero-dependency Chrome / Microsoft Edge CDP automation for Windows, macOS, and Linux.

Allows any local AI Agent (e.g., OpenAI Codex on Windows) to launch or attach to a local
Chrome/Edge browser with a persistent research profile and autonomously capture Shopee,
TikTok Shop, 1688, and Yiwugo pages without installing Playwright or Node MCP servers.

Key capabilities:
- Reuses a single persistent research tab to preserve session cookies & reduce anti-bot friction.
- Attaches CDP `Network.enable` BEFORE `Page.navigate` so asynchronous Shopee (`/api/v4/pdp/get_pc`,
  `/api/v4/search/search_items`), TikTok, and 1688 XHR JSON payloads are captured reliably.
- Never solves, clicks, or bypasses CAPTCHAs or anti-bot gates: when `login_required` or
  `verification_required` is detected, activates the visible browser tab and waits passively
  (`--wait-for-human`, default 90s) for the human user to complete login or verification.
- Logs every attempt and outcome to `<data_root>/logs/agent-runs.jsonl` via `diagnostics.py`.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import time
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from ..diagnostics import record_event
from ..study.data_paths import PROJECT_ROOT, get_data_root
from ..study.rules import MARKET_PROFILES, SHOPEE_HOSTS, product_identity


COLLECT_JS_PATH = PROJECT_ROOT / 'browser-helper' / 'collect.js'


def find_browser_executable(explicit_path: str | None = None) -> str:
    """Locate Chrome or Microsoft Edge on Windows, macOS, or Linux."""
    if explicit_path:
        p = Path(explicit_path)
        if p.is_file():
            return str(p)
        raise FileNotFoundError(f'指定的浏览器路径不存在：{explicit_path}')

    env_bin = os.environ.get('SEA_RESEARCH_BROWSER', '').strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin

    candidates: list[str] = []
    if sys.platform == 'win32':
        roots = [
            os.environ.get('PROGRAMFILES', r'C:\Program Files'),
            os.environ.get('PROGRAMFILES(X86)', r'C:\Program Files (x86)'),
            os.environ.get('LOCALAPPDATA', ''),
        ]
        for root in roots:
            if not root:
                continue
            candidates.extend([
                os.path.join(root, 'Google', 'Chrome', 'Application', 'chrome.exe'),
                os.path.join(root, 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
            ])
    elif sys.platform == 'darwin':
        candidates.extend([
            '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
            '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
        ])
    else:
        for cmd in ('google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser', 'microsoft-edge'):
            found = shutil.which(cmd)
            if found:
                candidates.append(found)

    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    raise FileNotFoundError(
        '未找到 Chrome 或 Microsoft Edge。请安装 Chrome/Edge，或通过环境变量 SEA_RESEARCH_BROWSER 指定浏览器可执行文件完整路径。'
    )


class _StdlibWebSocket:
    """Minimal RFC 6455 client for local 127.0.0.1 CDP connections using pure Python stdlib."""

    def __init__(self, ws_url: str, timeout: float = 15.0):
        parsed = urlsplit(ws_url)
        if parsed.scheme != 'ws' or parsed.hostname not in ('127.0.0.1', 'localhost') or not parsed.port:
            raise ValueError(f'仅支持连接本机 127.0.0.1 CDP WebSocket：{ws_url}')
        self.sock = socket.create_connection((parsed.hostname, parsed.port), timeout=timeout)
        key = base64.b64encode(secrets.token_bytes(16)).decode('ascii')
        path = parsed.path or '/'
        if parsed.query:
            path += '?' + parsed.query
        handshake = (
            f'GET {path} HTTP/1.1\r\n'
            f'Host: {parsed.hostname}:{parsed.port}\r\n'
            'Upgrade: websocket\r\n'
            'Connection: Upgrade\r\n'
            f'Sec-WebSocket-Key: {key}\r\n'
            'Sec-WebSocket-Version: 13\r\n\r\n'
        )
        self.sock.sendall(handshake.encode('ascii'))
        header_buf = b''
        while b'\r\n\r\n' not in header_buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError('CDP WebSocket 握手意外关闭')
            header_buf += chunk
            if len(header_buf) > 65536:
                raise ValueError('CDP WebSocket 响应头过大')
        head, self._buffer = header_buf.split(b'\r\n\r\n', 1)
        status_line = head.split(b'\r\n', 1)[0].decode('latin1')
        if '101' not in status_line:
            raise ConnectionError(f'CDP WebSocket 握手失败：{status_line}')
        expected_accept = base64.b64encode(
            hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode('ascii')).digest()
        ).decode('ascii')
        if expected_accept.encode('ascii') not in head:
            raise ConnectionError('CDP WebSocket Sec-WebSocket-Accept 校验不通过')

    def _read_exact(self, n: int) -> bytes:
        while len(self._buffer) < n:
            chunk = self.sock.recv(max(65536, n - len(self._buffer)))
            if not chunk:
                raise ConnectionError('CDP WebSocket 连接已断开')
            self._buffer += chunk
        out, self._buffer = self._buffer[:n], self._buffer[n:]
        return out

    def send_json(self, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        mask = secrets.token_bytes(4)
        header = bytearray([0x81])  # FIN + text frame
        length = len(raw)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack('!H', length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack('!Q', length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(raw))
        self.sock.sendall(bytes(header) + masked)

    def recv_json(self, timeout: float = 15.0) -> dict[str, Any]:
        self.sock.settimeout(timeout)
        fragments = bytearray()
        while True:
            b1, b2 = self._read_exact(2)
            # Once frame header arrives, allow reasonable completion window so payload isn't split by short poll timeout
            self.sock.settimeout(max(timeout, 5.0))
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                (length,) = struct.unpack('!H', self._read_exact(2))
            elif length == 127:
                (length,) = struct.unpack('!Q', self._read_exact(8))
            if length > 50_000_000:
                raise ValueError('CDP 消息超过 50MB 安全限制')
            mask_key = self._read_exact(4) if masked else None
            data = self._read_exact(length)
            if mask_key:
                data = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:  # Close
                raise ConnectionError('浏览器关闭了 CDP 会话')
            if opcode == 0x9:  # Ping -> send Pong
                pong = bytearray([0x8A, 0x80 | len(data)]) + secrets.token_bytes(4)
                self.sock.sendall(bytes(pong))
                continue
            if opcode in (0x0, 0x1, 0x2):
                fragments.extend(data)
                if fin:
                    return json.loads(fragments.decode('utf-8'))

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class CDPController:
    def __init__(self, ws_url: str):
        self.ws = _StdlibWebSocket(ws_url)
        self._seq = 0
        self.events: list[dict[str, Any]] = []

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 20.0) -> dict[str, Any]:
        self._seq += 1
        req_id = self._seq
        self.ws.send_json({'id': req_id, 'method': method, 'params': params or {}})
        deadline = time.monotonic() + timeout
        while True:
            remaining = max(0.2, deadline - time.monotonic())
            msg = self.ws.recv_json(timeout=remaining)
            if msg.get('id') == req_id:
                if 'error' in msg:
                    raise RuntimeError(f"CDP {method} 错误：{msg['error'].get('message')}")
                return msg.get('result') or {}
            if 'method' in msg:
                self.events.append(msg)
            if time.monotonic() >= deadline:
                raise TimeoutError(f'CDP {method} 超时')

    def pump_events(self, duration: float) -> None:
        """Listen passively for CDP events (e.g., Network.responseReceived) for `duration` seconds."""
        deadline = time.monotonic() + max(0.05, duration)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                msg = self.ws.recv_json(timeout=min(0.4, remaining))
                if 'method' in msg:
                    self.events.append(msg)
            except (TimeoutError, socket.timeout):
                continue

    def close(self) -> None:
        self.ws.close()


def _cdp_http_json(port: int, path: str, method: str = 'GET') -> Any:
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=4)
    try:
        conn.request(method, path)
        resp = conn.getresponse()
        body = resp.read(2_097_152)
        if resp.status != 200:
            raise ConnectionError(f'CDP HTTP {path} 返回状态码 {resp.status}')
        return json.loads(body.decode('utf-8'))
    finally:
        conn.close()


def _get_or_create_research_tab(port: int, *, reuse_tab: bool = True) -> tuple[dict[str, Any], bool]:
    """Reuse a single persistent page tab to avoid opening dozens of tabs and losing anti-bot trust."""
    if reuse_tab:
        try:
            targets = _cdp_http_json(port, '/json/list')
            if isinstance(targets, list):
                for t in targets:
                    if (
                        isinstance(t, dict)
                        and t.get('type') == 'page'
                        and t.get('webSocketDebuggerUrl')
                        and not str(t.get('url') or '').startswith(('devtools://', 'chrome-extension://', 'edge://extensions'))
                    ):
                        return t, False
        except Exception:
            pass
    try:
        return _cdp_http_json(port, '/json/new?about:blank', method='PUT'), True
    except Exception:
        return _cdp_http_json(port, '/json/new?about:blank', method='GET'), True


def ensure_local_browser(
    *,
    port: int = 9222,
    profile_dir: Path | None = None,
    browser_executable: str | None = None,
    headless: bool = False,
    start_url: str | None = None,
) -> dict[str, Any]:
    """Attach to an already-running local CDP browser or launch Chrome/Edge with persistent profile."""
    try:
        version = _cdp_http_json(port, '/json/version')
        return {
            'status': 'attached_existing',
            'port': port,
            'browser': version.get('Browser'),
            'endpoint': f'http://127.0.0.1:{port}',
        }
    except Exception:
        pass

    exe = find_browser_executable(browser_executable)
    profile = Path(profile_dir) if profile_dir else (get_data_root() / 'browser-profile')
    profile.mkdir(parents=True, exist_ok=True)
    args = [
        exe,
        f'--remote-debugging-port={port}',
        '--remote-debugging-address=127.0.0.1',
        f'--user-data-dir={profile}',
        '--no-first-run',
        '--no-default-browser-check',
    ]
    if headless:
        args.append('--headless=new')
    if start_url:
        args.append(start_url)

    creationflags = getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags if sys.platform == 'win32' else 0,
        start_new_session=(sys.platform != 'win32'),
    )
    deadline = time.monotonic() + 12.0
    last_err = None
    while time.monotonic() < deadline:
        try:
            version = _cdp_http_json(port, '/json/version')
            return {
                'status': 'launched_new',
                'port': port,
                'executable': exe,
                'profile_dir': str(profile),
                'browser': version.get('Browser'),
                'endpoint': f'http://127.0.0.1:{port}',
            }
        except Exception as exc:
            last_err = exc
            time.sleep(0.4)
    raise RuntimeError(f'浏览器启动后未能连接 127.0.0.1:{port} CDP 端口：{last_err}')


def infer_capture_task(url: str, market: str | None = None, max_cards: int = 40) -> tuple[dict[str, Any], str]:
    """Infer platform, market, and task context from a Shopee, TikTok, or 1688 URL."""
    parsed = urlsplit(url)
    host = (parsed.hostname or '').lower()
    inferred_market = (market or '').upper() or None

    for code, shopee_host in SHOPEE_HOSTS.items():
        if host == shopee_host:
            inferred_market = code
            if parsed.path.rstrip('/') == '/search':
                kw = (parse_qs(parsed.query).get('keyword') or [''])[0]
                return ({
                    'kind': 'search',
                    'platform': 'shopee',
                    'url': url,
                    'context': {
                        'keyword': kw,
                        'container_selectors': ['.shopee-search-item-result__items'],
                        'max_cards': max_cards,
                    },
                }, code)
            _, _, _, canonical = product_identity('shopee', url, code)
            return ({'kind': 'detail', 'platform': 'shopee', 'url': canonical, 'context': {}}, code)

    if host == 'shop.tiktok.com':
        seg = parsed.path.strip('/').split('/')[0].upper() if parsed.path.strip('/') else ''
        if seg in SHOPEE_HOSTS:
            inferred_market = seg
        code = inferred_market or 'TH'
        if '/pdp/' in parsed.path:
            _, _, _, canonical = product_identity('tiktok', url, code)
            return ({'kind': 'detail', 'platform': 'tiktok', 'url': canonical, 'context': {}}, code)
        kw = (parse_qs(parsed.query).get('q') or [''])[0]
        return ({
            'kind': 'search',
            'platform': 'tiktok',
            'url': url,
            'context': {
                'keyword': kw,
                'container_selectors': [
                    "[data-e2e='search-product-list']",
                    "[data-testid='search-product-list']",
                    "[class*='SearchProductList']",
                ],
                'max_cards': max_cards,
            },
        }, code)

    if host == 'detail.1688.com':
        _, _, _, canonical = product_identity('1688', url, inferred_market or 'TH')
        return ({'kind': 'supplier_detail', 'platform': '1688', 'url': canonical, 'context': {}}, inferred_market or 'TH')

    if host.endswith('.1688.com') or host == '1688.com':
        return ({
            'kind': 'supplier_search',
            'platform': '1688',
            'url': url,
            'context': {'max_cards': max_cards},
        }, inferred_market or 'TH')

    raise ValueError(f'暂不支持自动识别该 URL 的平台任务：{url}（支持 Shopee / TikTok Shop / 1688）')


def build_search_url(platform: str, market: str, keyword: str) -> str:
    platform = platform.lower()
    market = market.upper()
    if platform == 'shopee':
        if market not in SHOPEE_HOSTS:
            raise ValueError(f'不支持的市场：{market}')
        return f"https://{SHOPEE_HOSTS[market]}/search?keyword={quote(keyword, safe='')}&sortBy=sales&page=0"
    if platform == 'tiktok':
        return f"https://shop.tiktok.com/{market.lower()}/s?q={quote(keyword, safe='')}"
    if platform == '1688':
        return 'https://s.1688.com/selloffer/offer_search.htm?keywords=' + quote(keyword, encoding='gbk')
    raise ValueError(f'不支持的搜索平台：{platform}')


def _fmt_shopee_money(raw_val: Any, currency: str) -> str | None:
    if raw_val is None or isinstance(raw_val, bool):
        return None
    try:
        d = Decimal(str(raw_val)) / Decimal('100000')
        if d <= 0:
            return None
        places = '1' if currency in ('VND', 'IDR') else '0.01'
        return format(d.quantize(Decimal(places), rounding=ROUND_HALF_UP), 'f')
    except Exception:
        return None


def _parse_json_or_jsonp(raw_text: str) -> Any:
    text = raw_text.strip()
    if not text:
        return None
    if text[0] in ('{', '['):
        return json.loads(text)
    m = re.match(r'^[a-zA-Z0-9_$]+\((\{.*\})\)\s*;?$', text, re.S)
    if m:
        return json.loads(m.group(1))
    return None


def _harvest_network_json_responses(cdp: CDPController, platform: str) -> list[dict[str, Any]]:
    """Fetch JSON XHR response bodies captured during navigation."""
    url_patterns = {
        'shopee': re.compile(r'/api/v4/(?:pdp/get_pc|pdp/get_rw|item/get|search/search_items)\b', re.I),
        'tiktok': re.compile(r'/api/v1/|/pdp/|/search/', re.I),
        '1688': re.compile(r'mtop\.1688\.|h5api\.m\.1688\.com|offer_search', re.I),
    }
    pat = url_patterns.get(platform)
    if not pat:
        return []

    finished_ids = {
        ev['params'].get('requestId')
        for ev in cdp.events
        if ev.get('method') == 'Network.loadingFinished' and isinstance(ev.get('params'), dict)
    }
    candidates: list[tuple[str, str]] = []
    seen_req: set[str] = set()
    for ev in cdp.events:
        if ev.get('method') != 'Network.responseReceived':
            continue
        params = ev.get('params') or {}
        req_id = params.get('requestId')
        resp = params.get('response') or {}
        resp_url = str(resp.get('url') or '')
        mime = str(resp.get('mimeType') or '').lower()
        if not req_id or req_id in seen_req:
            continue
        if pat.search(resp_url) and ('json' in mime or 'javascript' in mime or mime == ''):
            seen_req.add(req_id)
            candidates.append((req_id, resp_url))

    harvested: list[dict[str, Any]] = []
    # Prioritize requests confirmed finished, then try remaining
    ordered = sorted(candidates, key=lambda pair: (0 if pair[0] in finished_ids else 1))
    for req_id, resp_url in ordered[:12]:
        try:
            body_res = cdp.call('Network.getResponseBody', {'requestId': req_id}, timeout=3.5)
            raw_body = body_res.get('body') or ''
            if body_res.get('base64Encoded'):
                raw_body = base64.b64decode(raw_body).decode('utf-8', errors='replace')
            parsed = _parse_json_or_jsonp(raw_body)
            if isinstance(parsed, dict):
                harvested.append({'url': resp_url, 'body': parsed})
        except Exception:
            continue
    return harvested


def _extract_shopee_pdp_summary(responses: list[dict[str, Any]], market: str) -> dict[str, Any] | None:
    """Extract clean, variant-level Shopee SKU prices & stock from XHR or embedded PDP responses."""
    default_currency = MARKET_PROFILES.get(market, ('SGD',))[0]
    for entry in responses:
        body = entry.get('body')
        if not isinstance(body, dict):
            continue
        data = body.get('data') if isinstance(body.get('data'), dict) else body
        item = data.get('item') if isinstance(data.get('item'), dict) else None
        if not item:
            continue
        item_id = item.get('item_id') or item.get('itemid')
        shop_id = item.get('shop_id') or item.get('shopid')
        models = item.get('models')
        if not item_id or not isinstance(models, list) or not models:
            continue
        currency = str(item.get('currency') or default_currency).upper()
        review = data.get('product_review') if isinstance(data.get('product_review'), dict) else {}
        hist_sold = (
            item.get('historical_sold')
            if item.get('historical_sold') is not None
            else (review.get('historical_sold') or review.get('historical_sold_display') or review.get('sold_count_display'))
        )
        variants: list[dict[str, Any]] = []
        prices_dec: list[Decimal] = []
        for m in models:
            if not isinstance(m, dict):
                continue
            mid = m.get('model_id') or m.get('modelid')
            p_str = _fmt_shopee_money(m.get('price'), currency)
            orig_str = _fmt_shopee_money(m.get('price_before_discount'), currency)
            stock = m.get('stock')
            has_stock = m.get('has_stock') if isinstance(m.get('has_stock'), bool) else (stock > 0 if isinstance(stock, int) else None)
            if p_str and has_stock is not False:
                prices_dec.append(Decimal(p_str))
            variants.append({
                'sku_id': str(mid) if mid is not None else None,
                'name': m.get('name'),
                'price_local': p_str,
                'original_price_local': orig_str,
                'stock': stock,
                'in_stock': has_stock,
                'sold': m.get('sold'),
            })
        if not variants:
            continue
        return {
            'platform': 'shopee',
            'market': market,
            'shop_id': str(shop_id) if shop_id is not None else None,
            'product_id': str(item_id),
            'title': item.get('title') or item.get('name'),
            'currency': currency,
            'price_confidence': 'verified_variant',
            'in_stock_price_min_local': format(min(prices_dec), 'f') if prices_dec else None,
            'in_stock_price_max_local': format(max(prices_dec), 'f') if prices_dec else None,
            'historical_sold': hist_sold,
            'monthly_sold': item.get('sold'),
            'rating_star': review.get('rating_star') or (item.get('item_rating') or {}).get('rating_star'),
            'shop_location': item.get('shop_location'),
            'variant_count': len(variants),
            'variants': variants,
        }
    return None


def _extract_shopee_search_cards(responses: list[dict[str, Any]], market: str, max_cards: int = 40) -> list[dict[str, Any]]:
    """Fallback Shopee search extractor from `/api/v4/search/search_items` XHR when DOM selectors miss."""
    host = SHOPEE_HOSTS.get(market)
    default_currency = MARKET_PROFILES.get(market, ('SGD',))[0]
    if not host:
        return []
    cards: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for entry in responses:
        if '/search/search_items' not in str(entry.get('url') or ''):
            continue
        items = (entry.get('body') or {}).get('items')
        if not isinstance(items, list):
            continue
        for raw in items:
            if not isinstance(raw, dict):
                continue
            basic = raw.get('item_basic') if isinstance(raw.get('item_basic'), dict) else raw
            shop_id = basic.get('shopid') or basic.get('shop_id')
            item_id = basic.get('itemid') or basic.get('item_id')
            if not shop_id or not item_id:
                continue
            item_url = f'https://{host}/product/{shop_id}/{item_id}'
            if item_url in seen_urls:
                continue
            seen_urls.add(item_url)
            currency = str(basic.get('currency') or default_currency).upper()
            p_str = _fmt_shopee_money(basic.get('price'), currency)
            monthly_sold = basic.get('sold')
            hist_sold = basic.get('historical_sold')
            sold_val = monthly_sold if (isinstance(monthly_sold, int) and monthly_sold > 0) else hist_sold
            sold_period = 'monthly' if (isinstance(monthly_sold, int) and monthly_sold > 0) else 'platform_display_total'
            cards.append({
                'url': item_url,
                'title': str(basic.get('name') or '').strip()[:500],
                'position': len(cards) + 1,
                'price_raw': f'{p_str} {currency}' if p_str else None,
                'price_local': p_str,
                'currency': currency,
                'sold_raw': str(sold_val) if sold_val is not None else None,
                'sold_period': sold_period,
                'historical_sold': hist_sold,
                'monthly_sold': monthly_sold,
                'shop_location': basic.get('shop_location'),
                'is_ad': bool(raw.get('adsid') or basic.get('adsid')),
                'source_basis': 'shopee_search_items_xhr',
            })
            if len(cards) >= max_cards:
                return cards
    return cards


def _extract_tiktok_pdp_summary(product_html: str, market: str) -> dict[str, Any] | None:
    """Extract clean variant-level TikTok SKU prices & stock from captured `__MODERN_ROUTER_DATA__`."""
    if not product_html:
        return None
    m = re.search(r'<script[^>]*id="__MODERN_ROUTER_DATA__"[^>]*>(.*?)</script>', product_html, re.S)
    if not m:
        return None
    try:
        payload = json.loads(m.group(1))
    except Exception:
        return None
    default_currency = MARKET_PROFILES.get(market, ('SGD',))[0]
    for node in (payload.get('loaderData') or {}).values():
        if not isinstance(node, dict):
            continue
        comps = (node.get('page_config') or {}).get('components_map') or []
        if isinstance(comps, dict):
            comps = list(comps.values())
        for comp in comps:
            info = (comp.get('component_data') or {}).get('product_info') if isinstance(comp, dict) else None
            if not isinstance(info, dict) or not isinstance(info.get('skus'), list):
                continue
            currency = str((info.get('price') or {}).get('currency') or default_currency).upper()
            variants: list[dict[str, Any]] = []
            prices_dec: list[Decimal] = []
            for sku in info['skus']:
                if not isinstance(sku, dict):
                    continue
                p_obj = sku.get('price') or {}
                p_str = p_obj.get('sale_price_decimal') or p_obj.get('origin_price_decimal')
                props = sku.get('sku_sale_props') or []
                v_name = ' / '.join(
                    f"{p.get('prop_name')}:{p.get('prop_value')}"
                    for p in props if isinstance(p, dict) and p.get('prop_value')
                ) or '默认规格'
                stock = sku.get('stock')
                in_stock = (stock > 0) if isinstance(stock, int) else (not bool(sku.get('unavailable_info')))
                if p_str and in_stock:
                    try:
                        prices_dec.append(Decimal(str(p_str)))
                    except Exception:
                        pass
                variants.append({
                    'sku_id': str(sku.get('sku_id') or ''),
                    'name': v_name,
                    'price_local': str(p_str) if p_str is not None else None,
                    'original_price_local': p_obj.get('origin_price_decimal'),
                    'stock': stock,
                    'in_stock': in_stock,
                })
            return {
                'platform': 'tiktok',
                'market': market,
                'seller_id': str(info.get('seller_id') or ''),
                'product_id': str(info.get('product_id') or ''),
                'title': info.get('title'),
                'currency': currency,
                'price_confidence': 'verified_variant',
                'in_stock_price_min_local': format(min(prices_dec), 'f') if prices_dec else None,
                'in_stock_price_max_local': format(max(prices_dec), 'f') if prices_dec else None,
                'sold_count': info.get('sold_count'),
                'variant_count': len(variants),
                'variants': variants,
            }
    return None


def capture_url_via_cdp(
    url: str,
    *,
    market: str | None = None,
    port: int = 9222,
    wait_seconds: float = 4.5,
    wait_for_human_seconds: int = 90,
    max_cards: int = 40,
    auto_launch: bool = True,
    reuse_tab: bool = True,
) -> dict[str, Any]:
    """Open URL in the local Edge/Chrome browser over CDP and extract structured marketplace + XHR data."""
    t0 = time.monotonic()
    task, resolved_market = infer_capture_task(url, market=market, max_cards=max_cards)
    platform = task['platform']
    kind = task['kind']

    try:
        if auto_launch:
            ensure_local_browser(port=port)
        tab, created_new = _get_or_create_research_tab(port, reuse_tab=reuse_tab)
        ws_url = tab.get('webSocketDebuggerUrl')
        tab_id = tab.get('id')
        if not ws_url:
            raise RuntimeError('无法获取研究标签页的 CDP WebSocket 地址')
    except Exception as exc:
        record_event(
            stage='browser_cdp',
            platform=platform,
            market=resolved_market,
            action=kind,
            status='browser_unavailable',
            url=url,
            items_count=0,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            error_type=type(exc).__name__,
            reason=str(exc)[:300],
            hint='请确认本机已安装 Chrome 或 Microsoft Edge，或先运行 browser-open --port 9222',
        )
        raise

    collect_script = COLLECT_JS_PATH.read_text(encoding='utf-8')
    cdp = CDPController(ws_url)
    try:
        cdp.call('Page.enable')
        cdp.call('Runtime.enable')
        cdp.call('Network.enable', {'maxResourceBufferSize': 10_000_000, 'maxTotalBufferSize': 30_000_000})
        cdp.events.clear()
        cdp.call('Page.navigate', {'url': url})
        cdp.pump_events(max(1.5, wait_seconds))

        probe_expr = f'({collect_script})(null, null)'
        probe_res = cdp.call('Runtime.evaluate', {'expression': probe_expr, 'returnByValue': True})
        probe_val = probe_res.get('result', {}).get('value') or {}
        human_waited_s = 0.0

        # If a login or human security verification gate appears, NEVER attempt to solve/bypass it.
        # Bring the browser tab to front and wait passively for the human user to complete it.
        if probe_val.get('reason') in ('login_required', 'verification_required') and wait_for_human_seconds > 0:
            gate_reason = probe_val['reason']
            try:
                cdp.call('Page.bringToFront')
            except Exception:
                pass
            print(
                f"[browser-capture] 检测到 {platform} ({resolved_market}) 触发 {gate_reason}，"
                f"已激活本机浏览器标签页，等待人工完成登录/滑块（最长 {wait_for_human_seconds} 秒）...",
                file=sys.stderr,
                flush=True,
            )
            wait_start = time.monotonic()
            deadline = wait_start + wait_for_human_seconds
            while time.monotonic() < deadline:
                cdp.pump_events(2.5)
                probe_res = cdp.call('Runtime.evaluate', {'expression': probe_expr, 'returnByValue': True})
                probe_val = probe_res.get('result', {}).get('value') or {}
                if not probe_val.get('reason'):
                    human_waited_s = round(time.monotonic() - wait_start, 1)
                    # Allow post-login / post-verification XHR payloads to finish loading
                    cdp.pump_events(3.0)
                    break

        if probe_val.get('reason'):
            reason = probe_val['reason']
            hint_msg = (
                '请在本机已打开的 Chrome/Edge 窗口手动完成扫码登录或人工滑块验证，完成后重新执行该命令。'
                if reason in ('login_required', 'verification_required')
                else '站点返回访问受限或流控页，建议切换站点语言/稍后重试，或导出 Shopdora/Kalodata CSV。'
            )
            record_event(
                stage='browser_cdp',
                platform=platform,
                market=resolved_market,
                action=kind,
                status=reason,
                url=url,
                items_count=0,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                reason=f'页面停留在 {reason}（已等待人工 {wait_for_human_seconds}s）',
                hint=hint_msg,
            )
            return {
                'schema_version': 'cdp-browser-capture-v1',
                'status': reason,
                'market': resolved_market,
                'platform': platform,
                'requested_url': url,
                'observed_url': probe_val.get('url'),
                'waited_for_human_seconds': wait_for_human_seconds,
                'action_required': hint_msg,
            }

        # Gentle scroll on search pages to trigger lazy card rendering & XHRs
        if kind in ('search', 'supplier_search'):
            cdp.call('Runtime.evaluate', {'expression': 'window.scrollBy(0, 900);', 'returnByValue': True})
            cdp.pump_events(1.2)
            cdp.call('Runtime.evaluate', {'expression': 'window.scrollTo(0, 0);', 'returnByValue': True})
            cdp.pump_events(0.5)

        expected_url = probe_val.get('url')
        full_expr = f'({collect_script})({json.dumps(task, ensure_ascii=False)}, {json.dumps(expected_url)})'
        eval_res = cdp.call('Runtime.evaluate', {'expression': full_expr, 'returnByValue': True}, timeout=25.0)
        capture = eval_res.get('result', {}).get('value') or {}

        # Harvest network XHR JSON bodies (critical for Shopee v4 PDP variants & search APIs)
        xhr_responses = _harvest_network_json_responses(cdp, platform)
        extracted_product: dict[str, Any] | None = None

        if platform == 'shopee' and kind == 'detail':
            existing_resps = capture.get('responses') or []
            if xhr_responses:
                capture['responses'] = [*existing_resps, *xhr_responses]
            extracted_product = _extract_shopee_pdp_summary(capture.get('responses') or [], resolved_market)
            if extracted_product and capture.get('status') == 'product_skus_not_visible':
                capture['status'] = 'ok'
        elif platform == 'tiktok' and kind == 'detail':
            extracted_product = _extract_tiktok_pdp_summary(capture.get('product_html') or '', resolved_market)
        elif platform == 'shopee' and kind == 'search':
            if not (capture.get('cards') or []) and xhr_responses:
                xhr_cards = _extract_shopee_search_cards(xhr_responses, resolved_market, max_cards=max_cards)
                if xhr_cards:
                    capture['cards'] = xhr_cards
                    if capture.get('status') == 'scoped_search_cards_not_found':
                        capture['status'] = 'ok'

        # Close tab ONLY if reuse_tab was disabled and we opened a temporary tab
        if not reuse_tab and created_new and capture.get('status') == 'ok' and tab_id:
            try:
                _cdp_http_json(port, f'/json/close/{tab_id}')
            except Exception:
                pass

        final_status = capture.get('status') or 'unknown'
        items_count = (
            len(capture.get('cards') or [])
            if kind in ('search', 'supplier_search')
            else (
                extracted_product['variant_count']
                if extracted_product
                else len((capture.get('supplier_dom') or {}).get('sku_rows') or [])
            )
        )
        hint = None
        if final_status == 'product_skus_not_visible':
            dom_info = capture.get('retail_dom') or {}
            hint = (
                f"未截获 Shopee 变体接口（页面显示价：{dom_info.get('visible_price_text') or '未知'}，"
                f"变体按钮数：{len(dom_info.get('variant_buttons') or [])}）。确认本机浏览器已登录 Shopee 站点后重跑。"
            )
        record_event(
            stage='browser_cdp',
            platform=platform,
            market=resolved_market,
            action=kind,
            status=final_status,
            url=url,
            keyword=(task.get('context') or {}).get('keyword'),
            items_count=items_count,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            reason=None if final_status == 'ok' else f'采集状态为 {final_status}',
            hint=hint,
            extra={'human_waited_s': human_waited_s} if human_waited_s else None,
        )

        out_payload: dict[str, Any] = {
            'schema_version': 'cdp-browser-capture-v1',
            'status': final_status,
            'market': resolved_market,
            'platform': platform,
            'task': task,
            'capture': capture,
        }
        if extracted_product:
            out_payload['extracted_product'] = extracted_product
        if human_waited_s:
            out_payload['human_verified_after_seconds'] = human_waited_s
        return out_payload
    finally:
        cdp.close()

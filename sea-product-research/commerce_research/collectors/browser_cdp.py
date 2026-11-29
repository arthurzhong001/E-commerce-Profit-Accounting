"""Zero-dependency Chrome / Microsoft Edge CDP automation for Windows, macOS, and Linux.

Supports:
1. Single-tab session reuse + pre-navigation `Network.enable` XHR capture for Shopee, TikTok Shop, and 1688.
2. Country-by-country guided proxy node switching (`wait_for_market_node` via Cloudflare trace) so the user
   can switch to TH -> capture all TH tasks -> switch to MY -> capture all MY tasks -> PH -> SG cleanly.
3. Polite randomized pacing + per-platform Circuit Breaker (`capture_market_batch`) so unstable nodes or
   Shopee `/verify/traffic/error` blocks fail fast, record fallback guidance, and move to the next country.
4. Rich 1688 `extracted_supplier` synthesis (multi-SKU tables + unbound color rows + single-spec ladder prices,
   detail MOQ, dropship badge, and packing weight/dimensions).
5. Never solves, clicks, or bypasses CAPTCHAs or anti-bot challenges; waits passively for the human user.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import random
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
from ..io import atomic_text, json_file
from ..study.data_paths import PROJECT_ROOT, get_data_root
from ..study.rules import MARKET_PROFILES, SHOPEE_HOSTS, product_identity


COLLECT_JS_PATH = PROJECT_ROOT / 'browser-helper' / 'collect.js'
MARKET_NAMES_ZH = {
    'TH': '泰国',
    'MY': '马来西亚',
    'VN': '越南',
    'PH': '菲律宾',
    'SG': '新加坡',
    'ID': '印尼',
    'CN': '中国直连(1688)',
}
CIRCUIT_BREAKER_STATUSES = {
    'platform_access_unavailable',
    'region_ip_mismatch',
    'rate_limited',
    'login_required',
    'verification_required',
    'browser_unavailable',
}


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
            if opcode == 0x8:
                raise ConnectionError('浏览器关闭了 CDP 会话')
            if opcode == 0x9:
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


def _mask_ip(ip_str: str | None) -> str | None:
    if not ip_str:
        return None
    parts = ip_str.strip().split('.')
    if len(parts) == 4:
        return f'{parts[0]}.{parts[1]}.{parts[2]}.***'
    return ip_str[:10] + '***'


def detect_browser_exit_country(port: int = 9222, *, auto_launch: bool = True) -> dict[str, Any]:
    """Check the actual exit IP country of the 9222 browser via Cloudflare trace / ipinfo."""
    if auto_launch:
        ensure_local_browser(port=port)
    tab, _ = _get_or_create_research_tab(port, reuse_tab=True)
    ws_url = tab.get('webSocketDebuggerUrl')
    if not ws_url:
        return {'country': None, 'ip_masked': None, 'ok': False}
    cdp = CDPController(ws_url)
    try:
        cdp.call('Page.enable')
        cdp.call('Runtime.enable')
        cdp.call('Page.navigate', {'url': 'https://www.cloudflare.com/cdn-cgi/trace'})
        time.sleep(1.5)
        res = cdp.call('Runtime.evaluate', {'expression': 'document.body ? document.body.innerText : ""', 'returnByValue': True})
        body_text = str((res.get('result') or {}).get('value') or '')
        kv = dict(line.split('=', 1) for line in body_text.splitlines() if '=' in line)
        loc = (kv.get('loc') or '').strip().upper()
        ip_raw = (kv.get('ip') or '').strip()
        if len(loc) == 2:
            return {'country': loc, 'ip_masked': _mask_ip(ip_raw), 'colo': kv.get('colo'), 'ok': True}

        cdp.call('Page.navigate', {'url': 'https://ipinfo.io/json'})
        time.sleep(1.8)
        res2 = cdp.call('Runtime.evaluate', {'expression': 'document.body ? document.body.innerText : ""', 'returnByValue': True})
        data2 = json.loads(str((res2.get('result') or {}).get('value') or '{}'))
        loc2 = str(data2.get('country') or '').strip().upper()
        return {'country': loc2 or None, 'ip_masked': _mask_ip(data2.get('ip')), 'ok': bool(loc2)}
    except Exception as exc:
        return {'country': None, 'ip_masked': None, 'ok': False, 'error': str(exc)[:180]}
    finally:
        cdp.close()


def wait_for_market_node(
    target_market: str,
    *,
    port: int = 9222,
    wait_seconds: int = 120,
) -> dict[str, Any]:
    """Verify browser exit IP matches `target_market`, or prompt the user to switch proxy node and poll."""
    target_market = target_market.upper()
    market_zh = MARKET_NAMES_ZH.get(target_market, target_market)
    t0 = time.monotonic()
    info = detect_browser_exit_country(port=port)
    observed = info.get('country')

    if observed == target_market:
        print(
            f"[节点预检通过] 浏览器当前出口已位于【{market_zh} {target_market}】({info.get('ip_masked') or 'OK'})，开始集中采集本国任务...",
            file=sys.stderr,
            flush=True,
        )
        record_event(
            stage='node_check',
            platform='proxy_node',
            market=target_market,
            action='verify_exit_ip',
            status='ok',
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            extra={'observed_country': observed, 'ip_masked': info.get('ip_masked')},
        )
        return {'matched': True, 'target_market': target_market, 'observed_country': observed, 'waited_seconds': 0.0}

    if wait_seconds <= 0:
        record_event(
            stage='node_check',
            platform='proxy_node',
            market=target_market,
            action='verify_exit_ip',
            status='region_ip_mismatch',
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            reason=f'目标站点 {target_market}，但当前浏览器出口 IP 位于 {observed or "未知"}',
            hint=f'请在代理软件切换至【{market_zh} {target_market}】节点后再采集该国数据',
        )
        return {'matched': False, 'target_market': target_market, 'observed_country': observed, 'waited_seconds': 0.0}

    print(
        f"\n======================================================================\n"
        f"[请切换代理节点] 准备集中采集【{market_zh} {target_market}】全部任务！\n"
        f"检测到浏览器当前出口 IP 位于：{observed or '未知'} ({info.get('ip_masked') or '-'})，与目标国 {target_market} 不一致。\n"
        f"请在 Clash / v2rayN 中切换至【{market_zh} {target_market}】节点，系统每 4 秒自动检测一次（最长等待 {wait_seconds} 秒）...\n"
        f"（若该国节点确实不可用，等待结束后系统会自动记录异常并启用降级方案进入下一国家）\n"
        f"======================================================================",
        file=sys.stderr,
        flush=True,
    )
    deadline = t0 + wait_seconds
    while time.monotonic() < deadline:
        time.sleep(4.0)
        info = detect_browser_exit_country(port=port, auto_launch=False)
        observed = info.get('country')
        if observed == target_market:
            waited = round(time.monotonic() - t0, 1)
            print(
                f"[节点切换成功] 已检测到【{market_zh} {target_market}】出口 IP（耗时 {waited}s），立即开始采集！",
                file=sys.stderr,
                flush=True,
            )
            record_event(
                stage='node_check',
                platform='proxy_node',
                market=target_market,
                action='verify_exit_ip',
                status='ok',
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                extra={'observed_country': observed, 'waited_s': waited},
            )
            return {'matched': True, 'target_market': target_market, 'observed_country': observed, 'waited_seconds': waited}

    waited = round(time.monotonic() - t0, 1)
    record_event(
        stage='node_check',
        platform='proxy_node',
        market=target_market,
        action='verify_exit_ip',
        status='region_ip_mismatch',
        elapsed_ms=int((time.monotonic() - t0) * 1000),
        reason=f'等待切换 {target_market} 节点超时（{waited}s），当前出口仍为 {observed or "未知"}',
        hint=f'{market_zh}节点不可用或未切换成功；TikTok 将因锁区跳过，建议该国改用公开标价或 Shopdora/Kalodata 数据兜底',
    )
    return {'matched': False, 'target_market': target_market, 'observed_country': observed, 'waited_seconds': waited}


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
        if not kw and '/k/' in parsed.path:
            kw = parsed.path.rstrip('/').split('/k/')[-1].replace('-', ' ')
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
        return ({'kind': 'supplier_detail', 'platform': '1688', 'url': canonical, 'context': {}}, inferred_market or 'CN')

    if host.endswith('.1688.com') or host == '1688.com':
        return ({
            'kind': 'supplier_search',
            'platform': '1688',
            'url': url,
            'context': {'max_cards': max_cards},
        }, inferred_market or 'CN')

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
    if platform == 'tiktok_seo':
        slug = re.sub(r'[^a-z0-9]+', '-', keyword.strip().lower()).strip('-')
        return f"https://shop.tiktok.com/{market.lower()}/k/{slug}"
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


def _extract_1688_supplier_summary(capture: dict[str, Any], url: str) -> dict[str, Any]:
    """Synthesize multi-SKU, unbound color rows, AND single-spec ladder prices/MOQ/weight from 1688 detail."""
    dom = capture.get('supplier_dom') or {}
    ov = capture.get('supplier_overview') or {}
    models = capture.get('supplier_models') or []
    factory_info = capture.get('factory') or {}

    skus: list[dict[str, Any]] = []
    seen_sku: set[str] = set()

    # 1. Inline structured models
    inline_moq = None
    inline_tiers: list[dict[str, Any]] = []
    inline_dropship = False
    for rec in models:
        model = (rec.get('model') or {}) if isinstance(rec, dict) else {}
        trade = model.get('tradeModel') or {}
        if trade.get('beginAmount') and inline_moq is None:
            try:
                inline_moq = int(trade['beginAmount'])
            except Exception:
                pass
        if trade.get('supportOnePieceRetail'):
            inline_dropship = True
        for tier in model.get('offerPriceTiers') or []:
            if isinstance(tier, dict) and tier.get('price'):
                inline_tiers.append({'min_qty': tier.get('beginAmount'), 'price_cny': str(tier['price'])})
        for sid, row in (model.get('skuInfoMap') or {}).items():
            if not isinstance(row, dict):
                continue
            price = row.get('discountPrice') or row.get('price') or row.get('multiPrice')
            name = row.get('specAttrs') or sid
            key = f'{sid}:{name}:{price}'
            if key not in seen_sku:
                seen_sku.add(key)
                skus.append({
                    'sku_id': str(sid),
                    'name': name,
                    'price_cny': str(price) if price is not None else None,
                    'stock': row.get('canBookCount'),
                    'source': 'inline_model',
                })

    # 2. Visible bound SKU rows + unbound color order rows
    for src_name, rows in (('dom_sku', dom.get('sku_rows') or []), ('dom_color_order', dom.get('unbound_order_rows') or [])):
        for r in rows:
            if not isinstance(r, dict):
                continue
            key = f"{r.get('sku_id') or ''}:{r.get('name')}:{r.get('price_text')}"
            if key not in seen_sku:
                seen_sku.add(key)
                skus.append({
                    'sku_id': r.get('sku_id'),
                    'name': r.get('name'),
                    'price_cny': r.get('price_text'),
                    'stock': r.get('stock_text'),
                    'source': src_name,
                })

    ladder = ov.get('ladder_prices') or inline_tiers
    # 3. Single-spec fallback from wholesale ladder or headline price
    if not skus and ladder:
        skus.append({
            'sku_id': None,
            'name': '整套/单规格阶梯价',
            'price_cny': str(ladder[0].get('price_cny')),
            'stock': None,
            'source': 'wholesale_ladder',
        })
    elif not skus and ov.get('headline_price_cny'):
        skus.append({
            'sku_id': None,
            'name': '页面主标价',
            'price_cny': str(ov['headline_price_cny']),
            'stock': None,
            'source': 'headline_price',
        })

    prices_dec: list[Decimal] = []
    for s in skus:
        if s.get('price_cny'):
            try:
                prices_dec.append(Decimal(str(s['price_cny']).replace(',', '')))
            except Exception:
                pass

    moq = ov.get('moq_pieces') or inline_moq
    prod_addr = factory_info.get('production_address') or ''
    return {
        'platform': '1688',
        'url': url,
        'title': str(dom.get('title') or '').replace(' - 阿里巴巴', '').strip(),
        'company_name': factory_info.get('legal_name'),
        'business_mode': factory_info.get('business_mode'),
        'production_address': prod_addr or None,
        'moq_pieces': moq,
        'supports_dropship': bool(ov.get('supports_dropship') or inline_dropship),
        'packed_weight_g': ov.get('packed_weight_g'),
        'dimensions_cm': ov.get('dimensions_cm'),
        'price_min_cny': format(min(prices_dec), '.2f') if prices_dec else None,
        'price_max_cny': format(max(prices_dec), '.2f') if prices_dec else None,
        'ladder_prices': ladder,
        'sku_count': len(skus),
        'skus': skus[:60],
    }


def _dismiss_shopee_language_popup(cdp: CDPController) -> bool:
    """Click Shopee's benign first-visit language selection button if it covers the page."""
    expr = (
        "(() => {"
        "  const btns = [...document.querySelectorAll('.shopee-popup button, .language-selection button, [class*=\"language\"] button')];"
        "  const pick = btns.find(b => /^(English|简体中文|ไทย|Bahasa Malaysia)$/i.test((b.innerText||'').trim()));"
        "  if (pick) { pick.click(); return true; }"
        "  return false;"
        "})()"
    )
    try:
        res = cdp.call('Runtime.evaluate', {'expression': expr, 'returnByValue': True}, timeout=3.0)
        return bool((res.get('result') or {}).get('value'))
    except Exception:
        return False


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

        if platform == 'shopee' and _dismiss_shopee_language_popup(cdp):
            cdp.pump_events(2.5)

        probe_expr = f'({collect_script})(null, null)'
        probe_res = cdp.call('Runtime.evaluate', {'expression': probe_expr, 'returnByValue': True})
        probe_val = probe_res.get('result', {}).get('value') or {}
        human_waited_s = 0.0

        # Wait passively for human login or slider verification (NEVER auto-solving CAPTCHAs)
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
                    # If login redirected to homepage instead of original target URL, re-navigate to target URL!
                    obs_after = str(probe_val.get('url') or '')
                    req_path = urlsplit(url).path.rstrip('/')
                    obs_path = urlsplit(obs_after).path.rstrip('/') if obs_after else ''
                    if req_path and req_path != obs_path:
                        cdp.events.clear()
                        cdp.call('Page.navigate', {'url': url})
                        cdp.pump_events(max(3.0, wait_seconds))
                        probe_res = cdp.call('Runtime.evaluate', {'expression': probe_expr, 'returnByValue': True})
                        probe_val = probe_res.get('result', {}).get('value') or {}
                    else:
                        cdp.pump_events(3.0)
                    break

        if probe_val.get('reason'):
            reason = probe_val['reason']
            waited_note = f'（已等待人工 {human_waited_s}s）' if human_waited_s > 0 else '（未进入人工滑块页，站点直接返回拦截/流控）'
            hint_msg = (
                '请在本机已打开的 Chrome/Edge 窗口手动完成扫码登录或人工滑块验证，完成后重跑。'
                if reason in ('login_required', 'verification_required')
                else f'站点返回 {reason} 流控/访问受限（建议在 9222 浏览器先登录 {platform} 买家号、切换干净住宅节点或改用公开标价/Shopdora 兜底）。'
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
                reason=f"页面停留在 {reason}{waited_note}；实测URL={probe_val.get('url')}",
                hint=hint_msg,
                extra={'observed_url': probe_val.get('url'), 'page_title': probe_val.get('title'), 'human_waited_s': human_waited_s},
            )
            return {
                'schema_version': 'cdp-browser-capture-v1',
                'status': reason,
                'market': resolved_market,
                'platform': platform,
                'requested_url': url,
                'observed_url': probe_val.get('url'),
                'page_title': probe_val.get('title'),
                'human_waited_seconds': human_waited_s,
                'action_required': hint_msg,
            }

        if kind in ('search', 'supplier_search'):
            cdp.call('Runtime.evaluate', {'expression': 'window.scrollBy(0, 900);', 'returnByValue': True})
            cdp.pump_events(1.2)
            cdp.call('Runtime.evaluate', {'expression': 'window.scrollTo(0, 0);', 'returnByValue': True})
            cdp.pump_events(0.5)

        expected_url = probe_val.get('url')
        full_expr = f'({collect_script})({json.dumps(task, ensure_ascii=False)}, {json.dumps(expected_url)})'
        eval_res = cdp.call('Runtime.evaluate', {'expression': full_expr, 'returnByValue': True}, timeout=25.0)
        capture = eval_res.get('result', {}).get('value') or {}

        xhr_responses = _harvest_network_json_responses(cdp, platform)
        extracted_product: dict[str, Any] | None = None
        extracted_supplier: dict[str, Any] | None = None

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
        elif platform == '1688' and kind == 'supplier_detail':
            extracted_supplier = _extract_1688_supplier_summary(capture, url)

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
                else (extracted_supplier['sku_count'] if extracted_supplier else 0)
            )
        )
        reason = None
        hint = None
        if final_status == 'region_ip_mismatch':
            obs_reg = capture.get('observed_region') or '非目标区'
            reason = f'TikTok 按当前代理 IP 强制跳到了 {obs_reg} 站（目标为 {resolved_market}）'
            hint = f'请将本机代理切换至【{MARKET_NAMES_ZH.get(resolved_market, resolved_market)} {resolved_market}】节点后重试'
        elif final_status == 'product_skus_not_visible':
            dom_info = capture.get('retail_dom') or {}
            reason = f"未截获 Shopee 变体 XHR（页面标题：{capture.get('page_title') or '未知'}，可见标价：{dom_info.get('visible_price_text') or '未知'}）"
            hint = '建议在 9222 浏览器先登录一次 Shopee 买家账号，或使用公开标价+Shopdora 插件兜底'
        elif final_status != 'ok':
            reason = f"采集状态为 {final_status}（实测URL={capture.get('url')}）"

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
            reason=reason,
            hint=hint,
            extra={
                'observed_url': capture.get('url'),
                'observed_region': capture.get('observed_region'),
                'page_title': capture.get('page_title'),
                'human_waited_s': human_waited_s,
            },
        )

        out_payload: dict[str, Any] = {
            'schema_version': 'cdp-browser-capture-v2',
            'status': final_status,
            'market': resolved_market,
            'platform': platform,
            'task': task,
            'capture': capture,
        }
        if extracted_product:
            out_payload['extracted_product'] = extracted_product
        if extracted_supplier:
            out_payload['extracted_supplier'] = extracted_supplier
        if hint:
            out_payload['action_required'] = hint
        if human_waited_s:
            out_payload['human_verified_after_seconds'] = human_waited_s
        return out_payload
    finally:
        cdp.close()


def capture_market_batch(
    *,
    market: str,
    urls: list[str] | None = None,
    shopee_keywords: list[str] | None = None,
    tiktok_keywords: list[str] | None = None,
    out_dir: Path,
    port: int = 9222,
    wait_for_node_seconds: int = 120,
    wait_for_human_seconds: int = 90,
    delay_seconds: float = 5.5,
    circuit_breaker_limit: int = 2,
    max_cards: int = 30,
) -> dict[str, Any]:
    """Execute all tasks for ONE country sequentially after guiding proxy node switch, with circuit-breaker fallback."""
    market = market.upper()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ensure_local_browser(port=port)

    # 1. Pre-check / prompt user to switch proxy node to `market` (skip node prompt for CN / 1688)
    node_status: dict[str, Any] = {'matched': True, 'target_market': market, 'observed_country': 'CN', 'waited_seconds': 0.0}
    if market in SHOPEE_HOSTS:
        node_status = wait_for_market_node(market, port=port, wait_seconds=wait_for_node_seconds)

    # Build ordered task list for this country
    job_queue: list[dict[str, Any]] = []
    for kw in (tiktok_keywords or []):
        if kw.strip():
            job_queue.append({
                'label': f'tiktok-search-{kw.strip()[:24]}',
                'platform': 'tiktok',
                'url': build_search_url('tiktok', market, kw.strip()),
                'fallback_url': build_search_url('tiktok_seo', market, kw.strip()),
                'keyword': kw.strip(),
            })
    for kw in (shopee_keywords or []):
        if kw.strip():
            job_queue.append({
                'label': f'shopee-search-{kw.strip()[:24]}',
                'platform': 'shopee',
                'url': build_search_url('shopee', market, kw.strip()),
                'fallback_url': None,
                'keyword': kw.strip(),
            })
    for idx, u in enumerate(urls or [], 1):
        u = u.strip()
        if not u:
            continue
        inferred_task, _ = infer_capture_task(u, market=market, max_cards=max_cards)
        job_queue.append({
            'label': f"{inferred_task['platform']}-{inferred_task['kind']}-{idx:02d}",
            'platform': inferred_task['platform'],
            'url': u,
            'fallback_url': None,
            'keyword': None,
        })

    consecutive_failures: dict[str, int] = {}
    tripped_platforms: dict[str, str] = {}
    results_summary: list[dict[str, Any]] = []

    # If user has no working proxy node for this SEA country (e.g. still US/CN), pre-trip TikTok immediately
    # instead of wasting time on guaranteed US redirects!
    if market in SHOPEE_HOSTS and not node_status['matched']:
        obs_c = node_status.get('observed_country')
        if obs_c and obs_c != market:
            tripped_platforms['tiktok'] = (
                f"当前出口 IP 为 {obs_c}（非 {market}），TikTok 网页版必然锁区跳站，已自动熔断 TikTok 直抓；"
                f"请对该站采用公开参考价或 Kalodata/FastMoss 兜底，继续下一流程。"
            )

    for idx, job in enumerate(job_queue):
        plat = job['platform']
        slug = re.sub(r'[^a-zA-Z0-9_\u4e00-\u9fff-]+', '_', job['label']).strip('_')[:50]
        item_file = out_dir / f'{idx + 1:02d}-{slug}.json'

        if plat in tripped_platforms:
            skip_entry = {
                'index': idx + 1,
                'label': job['label'],
                'platform': plat,
                'market': market,
                'url': job['url'],
                'status': 'skipped_circuit_breaker',
                'items_count': 0,
                'fallback_advice': tripped_platforms[plat],
            }
            record_event(
                stage='browser_batch',
                platform=plat,
                market=market,
                action='batch_item',
                status='skipped',
                url=job['url'],
                items_count=0,
                reason='前序连续失败触发同站点平台熔断',
                hint=tripped_platforms[plat],
            )
            results_summary.append(skip_entry)
            continue

        # Polite human-like jitter between requests (skip sleep before very first request)
        if idx > 0 and delay_seconds > 0:
            jitter = delay_seconds * random.uniform(0.8, 1.3)
            time.sleep(jitter)

        try:
            res = capture_url_via_cdp(
                job['url'],
                market=market if market in SHOPEE_HOSTS else None,
                port=port,
                wait_for_human_seconds=wait_for_human_seconds,
                max_cards=max_cards,
            )
            st = res.get('status') or 'unknown'
            # Automatic TikTok `/k/<slug>` SEO directory fallback when `/s?q=` yields 0 cards on matching node
            if st == 'scoped_search_cards_not_found' and job.get('fallback_url'):
                time.sleep(2.0)
                res_fb = capture_url_via_cdp(
                    job['fallback_url'],
                    market=market,
                    port=port,
                    wait_for_human_seconds=0,
                    max_cards=max_cards,
                )
                if res_fb.get('status') == 'ok':
                    res = res_fb
                    st = 'ok'

            json_file(item_file, res)
            cnt = (
                len((res.get('capture') or {}).get('cards') or [])
                or (res.get('extracted_product') or {}).get('variant_count')
                or (res.get('extracted_supplier') or {}).get('sku_count')
                or 0
            )

            if st in CIRCUIT_BREAKER_STATUSES:
                consecutive_failures[plat] = consecutive_failures.get(plat, 0) + 1
                if consecutive_failures[plat] >= circuit_breaker_limit:
                    tripped_platforms[plat] = (
                        f"{MARKET_NAMES_ZH.get(market, market)} `{plat}` 连续 {consecutive_failures[plat]} 次返回 `{st}`，"
                        f"已自动熔断后续同类请求（避免死磕封号/耗尽配额），请改用公开挂牌价或 Shopdora/Kalodata 兜底并进入下一国家。"
                    )
            else:
                consecutive_failures[plat] = 0

            entry_summary: dict[str, Any] = {
                'index': idx + 1,
                'label': job['label'],
                'platform': plat,
                'market': market,
                'url': job['url'],
                'status': st,
                'items_count': cnt,
                'file': str(item_file.resolve()),
            }
            if res.get('extracted_product'):
                ep = res['extracted_product']
                entry_summary['price_range_local'] = f"{ep.get('in_stock_price_min_local')}~{ep.get('in_stock_price_max_local')} {ep.get('currency')}"
            if res.get('extracted_supplier'):
                es = res['extracted_supplier']
                entry_summary['supplier_summary'] = {
                    'price_min_cny': es.get('price_min_cny'),
                    'moq_pieces': es.get('moq_pieces'),
                    'packed_weight_g': es.get('packed_weight_g'),
                    'dimensions_cm': es.get('dimensions_cm'),
                }
            if res.get('action_required'):
                entry_summary['fallback_advice'] = res['action_required']
            results_summary.append(entry_summary)
        except Exception as exc:
            consecutive_failures[plat] = consecutive_failures.get(plat, 0) + 1
            if consecutive_failures[plat] >= circuit_breaker_limit:
                tripped_platforms[plat] = f"{plat} 连续报错 ({type(exc).__name__})，自动熔断并转入兜底方案。"
            results_summary.append({
                'index': idx + 1,
                'label': job['label'],
                'platform': plat,
                'market': market,
                'url': job['url'],
                'status': 'error',
                'items_count': 0,
                'fallback_advice': str(exc)[:200],
            })

    batch_report = {
        'schema_version': 'cdp-market-batch-v1',
        'market': market,
        'market_name': MARKET_NAMES_ZH.get(market, market),
        'node_check': node_status,
        'summary': {
            'total_jobs': len(job_queue),
            'succeeded': sum(r['status'] == 'ok' for r in results_summary),
            'gated_or_failed': sum(r['status'] not in ('ok', 'skipped_circuit_breaker') for r in results_summary),
            'skipped_by_circuit_breaker': sum(r['status'] == 'skipped_circuit_breaker' for r in results_summary),
            'tripped_platforms': tripped_platforms,
        },
        'results': results_summary,
    }
    json_file(out_dir / 'batch-summary.json', batch_report)
    md_lines = [
        f"# 【{batch_report['market_name']} `{market}`】站点集中采集批次报告",
        '',
        f"- **节点预检结果**：目标 `{market}` ｜ 实测出口 `{node_status.get('observed_country')}` ｜ 匹配：`{'是' if node_status['matched'] else '否（已启用降级保护）'}`",
        f"- **任务统计**：共 `{len(job_queue)}` 项 ｜ 成功 `{batch_report['summary']['succeeded']}` ｜ 拦截/未读出 `{batch_report['summary']['gated_or_failed']}` ｜ 熔断跳过 `{batch_report['summary']['skipped_by_circuit_breaker']}`",
        '',
        '| # | 平台 | 任务标签 | 状态 | 提取条数/变体数 | 价格/规格摘要或降级提示 |',
        '| ---: | :--- | :--- | :--- | ---: | :--- |',
    ]
    for r in results_summary:
        note = r.get('price_range_local') or (json.dumps(r['supplier_summary'], ensure_ascii=False) if r.get('supplier_summary') else None) or r.get('fallback_advice') or '正常'
        md_lines.append(f"| {r['index']} | `{r['platform']}` | {r['label']} | `{r['status']}` | {r['items_count']} | {note} |")
    md_lines.append('')
    with atomic_text(out_dir / 'batch-summary.md') as handle:
        handle.write('\n'.join(md_lines))

    return {
        'market': market,
        'node_matched': node_status['matched'],
        'observed_country': node_status.get('observed_country'),
        **batch_report['summary'],
        'output': str(out_dir.resolve()),
        'summary_markdown': str((out_dir / 'batch-summary.md').resolve()),
    }

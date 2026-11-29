"""Zero-dependency Chrome / Microsoft Edge CDP automation for Windows, macOS, and Linux.

Allows any local AI Agent (e.g., OpenAI Codex on Windows) to launch or attach to a local
Chrome/Edge browser with a persistent research profile and autonomously capture Shopee,
TikTok Shop, 1688, and Yiwugo pages without installing Playwright or Node MCP servers.
Never solves or bypasses CAPTCHAs/anti-bot gates; pauses cleanly and reports status so the
user can log in or verify manually in the visible browser window.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from ..study.data_paths import PROJECT_ROOT, get_data_root
from ..study.rules import SHOPEE_HOSTS, product_identity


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
            if time.monotonic() >= deadline:
                raise TimeoutError(f'CDP {method} 超时')

    def close(self) -> None:
        self.ws.close()


def _cdp_http_json(port: int, path: str, method: str = 'GET') -> Any:
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=4)
    try:
        conn.request(method, path)
        resp = conn.getresponse()
        body = resp.read(1_048_576)
        if resp.status != 200:
            raise ConnectionError(f'CDP HTTP {path} 返回状态码 {resp.status}')
        return json.loads(body.decode('utf-8'))
    finally:
        conn.close()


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
                from urllib.parse import parse_qs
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
        from urllib.parse import parse_qs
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


def capture_url_via_cdp(
    url: str,
    *,
    market: str | None = None,
    port: int = 9222,
    wait_seconds: float = 4.5,
    max_cards: int = 40,
    auto_launch: bool = True,
) -> dict[str, Any]:
    """Open URL in the local Edge/Chrome browser over CDP and extract structured marketplace data."""
    if auto_launch:
        ensure_local_browser(port=port)
    task, resolved_market = infer_capture_task(url, market=market, max_cards=max_cards)
    tab = _cdp_http_json(port, '/json/new?' + quote(url, safe=':/?&=%-+'), method='PUT')
    ws_url = tab.get('webSocketDebuggerUrl')
    tab_id = tab.get('id')
    if not ws_url:
        raise RuntimeError('无法获取新标签页的 CDP WebSocket 地址')

    collect_script = COLLECT_JS_PATH.read_text(encoding='utf-8')
    cdp = CDPController(ws_url)
    try:
        cdp.call('Page.enable')
        cdp.call('Runtime.enable')
        time.sleep(max(1.0, wait_seconds))
        # Scroll slightly on search pages to trigger lazy card images
        if task['kind'] in ('search', 'supplier_search'):
            cdp.call('Runtime.evaluate', {'expression': 'window.scrollBy(0, 900);', 'returnByValue': True})
            time.sleep(1.2)
            cdp.call('Runtime.evaluate', {'expression': 'window.scrollTo(0, 0);', 'returnByValue': True})
            time.sleep(0.5)

        probe_expr = f"({collect_script})(null, null)"
        probe_res = cdp.call('Runtime.evaluate', {'expression': probe_expr, 'returnByValue': True})
        probe_val = probe_res.get('result', {}).get('value') or {}
        if probe_val.get('reason'):
            # Gate / login / CAPTCHA hit: DO NOT bypass; leave tab open for the human user!
            return {
                'schema_version': 'cdp-browser-capture-v1',
                'status': probe_val['reason'],
                'market': resolved_market,
                'requested_url': url,
                'observed_url': probe_val.get('url'),
                'action_required': '当前页面需要登录或人工安全验证。已保留本机浏览器标签页，请本人在浏览器窗口完成后再让 Agent 重试。',
            }

        expected_url = probe_val.get('url')
        full_expr = f"({collect_script})({json.dumps(task, ensure_ascii=False)}, {json.dumps(expected_url)})"
        eval_res = cdp.call('Runtime.evaluate', {'expression': full_expr, 'returnByValue': True}, timeout=25.0)
        capture = eval_res.get('result', {}).get('value') or {}
        # Close temporary tab only when capture succeeded cleanly (keep open on block so user can inspect)
        if capture.get('status') == 'ok' and tab_id:
            try:
                _cdp_http_json(port, f'/json/close/{tab_id}')
            except Exception:
                pass
        return {
            'schema_version': 'cdp-browser-capture-v1',
            'market': resolved_market,
            'task': task,
            'capture': capture,
        }
    finally:
        cdp.close()

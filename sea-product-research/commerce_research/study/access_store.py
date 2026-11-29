"""Shared local record of observed access pauses and explicit recovery."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit

from .rules import SHOPEE_HOSTS


PLATFORMS = {'shopee', 'tiktok', '1688'}
ACCESS_PAUSE_REASONS = {'verification_required', 'login_required',
                        'platform_access_unavailable', 'rate_limited'}


def _validate_key(platform, market):
    if platform not in PLATFORMS or market not in SHOPEE_HOSTS:
        raise ValueError('Choose a supported platform and market')


def page_scope(url, market, *, gateway=False):
    """Identify a public page or an observed authentication gateway without navigation."""
    if not isinstance(url, str) or len(url) > 4096 or any(ord(c) < 33 for c in url):
        raise ValueError('Invalid page URL')
    page = urlsplit(url)
    host = page.hostname
    if not host or page.scheme != 'https' or page.username or page.password or page.port not in (None, 443):
        raise ValueError('Expected a public HTTPS page URL')
    if host == SHOPEE_HOSTS.get(market):
        return 'shopee', page
    if host == 'shop.tiktok.com':
        first = page.path.split('/')[1].upper() if page.path.startswith('/') else ''
        if first == market or (gateway and len(first) != 2):
            return 'tiktok', page
    if host == '1688.com' or host.endswith('.1688.com') or (gateway and host == 'login.taobao.com'):
        return '1688', page
    raise ValueError('Page is outside the configured platform and market')


def _timestamp(value=None):
    if value is None:
        return datetime.now(timezone.utc).isoformat()
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('Observation time must include a timezone')
    return parsed.astimezone(timezone.utc).isoformat()


class AccessStore:
    """Shares the same SQLite file across all research batches under the data root."""

    def __init__(self, path):
        self.path = Path(path).resolve()

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('''CREATE TABLE IF NOT EXISTS access_pause (
                platform TEXT NOT NULL, market TEXT NOT NULL, reason TEXT NOT NULL,
                observed_at TEXT NOT NULL, url TEXT NOT NULL, cleared_at TEXT,
                PRIMARY KEY (platform, market)
            )''')
            yield db

    def record(self, platform, market, reason, url, *, observed_at=None):
        _validate_key(platform, market)
        if reason not in ACCESS_PAUSE_REASONS:
            raise ValueError('Unsupported access pause reason')
        observed_platform, page = page_scope(url, market, gateway=True)
        if observed_platform != platform:
            raise ValueError('Pause page does not match platform')
        # Gate links can have identifying data in either query or path. Save only
        # the origin and known access labels where the path starts with one.
        path_head = page.path.split('/')[1].lower() if page.path.startswith('/') else ''
        gate_path = '/verify/traffic/error' if page.path.rstrip('/') == '/verify/traffic/error' else (
            '/' + path_head if path_head in {'captcha', 'login', 'punish', 'verify', 'security-check'} else '')
        safe_url = 'https://' + page.hostname + gate_path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute('''INSERT INTO access_pause(platform, market, reason, observed_at, url)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(platform, market) DO UPDATE SET
                    reason=excluded.reason, observed_at=excluded.observed_at,
                    url=excluded.url, cleared_at=NULL
                WHERE excluded.observed_at >= access_pause.observed_at
                  AND (access_pause.cleared_at IS NULL OR excluded.observed_at > access_pause.cleared_at)''',
                       (platform, market, reason, _timestamp(observed_at), safe_url))
        return self.get(platform, market)

    def get(self, platform, market):
        _validate_key(platform, market)
        if not self.path.is_file():
            return None
        with self._connect() as db:
            row = db.execute('SELECT * FROM access_pause WHERE platform=? AND market=?',
                             (platform, market)).fetchone()
            return dict(row) if row else None

    def list(self, market=None):
        if market is not None and market not in SHOPEE_HOSTS:
            raise ValueError('Choose a supported market')
        if not self.path.is_file():
            return []
        with self._connect() as db:
            rows = db.execute('''SELECT platform, market, reason, observed_at, url
                FROM access_pause WHERE cleared_at IS NULL AND (? IS NULL OR market=?)
                ORDER BY market, platform''', (market, market))
            return [dict(row) for row in rows]

    def clear(self, platform, market):
        _validate_key(platform, market)
        if not self.path.is_file():
            return False
        with self._connect() as db:
            updated = db.execute('''UPDATE access_pause SET cleared_at=?
                WHERE platform=? AND market=? AND cleared_at IS NULL''', (_timestamp(), platform, market))
            return updated.rowcount == 1

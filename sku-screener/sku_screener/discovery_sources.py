"""Amazon US/JP Movers & Shakers scraper (pure stdlib urllib + html.parser + --from-html)."""

from __future__ import annotations

import gzip
import hashlib
import html as html_mod
import json
import random
import re
import sqlite3
import time
import zlib
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from . import db, discovery_pipeline as dp, io, paths

AMAZON_MOVERS_URLS: dict[str, dict[str, str]] = {
    'us': {
        'home_cleaning': 'https://www.amazon.com/gp/movers-and-shakers/home-garden',
        'pet_supplies': 'https://www.amazon.com/gp/movers-and-shakers/pet-supplies',
    },
    'jp': {
        'home_cleaning': 'https://www.amazon.co.jp/gp/movers-and-shakers/kitchen',
        'pet_supplies': 'https://www.amazon.co.jp/gp/movers-and-shakers/pet-supplies',
    },
}

USER_AGENTS: tuple[str, ...] = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:132.0) Gecko/20100101 Firefox/132.0',
)

CACHE_TTL_SECONDS = 24 * 3600
REQUEST_DELAY_SECONDS = 3.0

_CAPTCHA_MARKERS = (
    'validatecaptcha',
    'robot check',
    'type the characters you see in this image',
    'enter the characters you see below',
    'api-services-support@amazon.com',
    "sorry, we just need to make sure you're not a robot",
    'sorry! something went wrong',
    '画像に表示されている文字',
    'ロボットではないことを確認',
)

_VOID_TAGS = frozenset({'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'})
_SKIP_TEXT_TAGS = frozenset({'script', 'style', 'noscript'})
_MOVERS_CARD_RE = re.compile(r'(?:griditemroot|zg-grid-general-faceout|p13n-sc-uncoverable-faceout|zg-item-immersion)', re.I)

_ASIN_RE = re.compile(r'/(?:dp|gp/product)/([A-Z0-9]{10})(?:[/?#]|$)', re.I)
_USD_PRICE_RE = re.compile(r'\$\s*([\d,]+(?:\.\d{1,2})?)')
_JPY_PRICE_RE = re.compile(r'[¥￥]\s*([\d,]+)')
_RATING_RE = re.compile(r'(?:([1-5](?:\.\d)?)\s*(?:out of 5|stars?)|5つ星のうち\s*([1-5](?:\.\d)?))', re.I)
_SURGE_RE = re.compile(r'(?:[+\u25b2]\s*\d[\d,]*%|\d[\d,]*%\s*(?:up|increase|上昇))', re.I)
_RANK_RE = re.compile(r'#(\d{1,3})\b')


class AmazonDiscoveryError(RuntimeError):
    """Raised when Amazon returns CAPTCHA, HTTP 503, or network errors."""


def _pick_img_url(attr_map: dict[str, str]) -> str | None:
    for key in ('data-src', 'src'):
        val = (attr_map.get(key) or '').strip()
        if val.startswith(('http://', 'https://')):
            return val
    dyn = (attr_map.get('data-a-dynamic-image') or '').strip()
    if dyn.startswith('{'):
        try:
            obj = json.loads(dyn)
            if isinstance(obj, dict):
                for url in obj.keys():
                    if isinstance(url, str) and url.startswith(('http://', 'https://')):
                        return url
        except ValueError:
            pass
    return None


class _AmazonCardParser(HTMLParser):
    """Lightweight stdlib HTMLParser extracting Movers cards & ASIN anchors."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.anchors: list[dict[str, Any]] = []
        self.cards: list[dict[str, Any]] = []
        self._cur_anchor: dict[str, Any] | None = None
        self._anchor_depth = 0
        self._cur_card: dict[str, Any] | None = None
        self._card_depth = 0
        self._skip_depth = 0
        self._all_text_chunks: list[str] = []

    def _flush_anchor(self) -> None:
        if self._cur_anchor is not None:
            self.anchors.append(self._cur_anchor)
            if self._cur_card is not None:
                self._cur_card['anchors'].append(self._cur_anchor)
            self._cur_anchor = None
            self._anchor_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or '') for k, v in attrs}
        if t in _SKIP_TEXT_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        is_void = t in _VOID_TAGS

        cls_id = f"{attr_map.get('id', '')} {attr_map.get('class', '')}"
        data_asin = attr_map.get('data-asin', '').strip().upper()
        if self._cur_card is None and (_MOVERS_CARD_RE.search(cls_id) or (len(data_asin) == 10 and data_asin.isalnum())):
            self._cur_card = {'asin': data_asin if len(data_asin) == 10 else '', 'anchors': [], 'texts': [], 'img': None, 'img_alt': ''}
            self._card_depth = 0 if is_void else 1
        elif self._cur_card is not None and not is_void:
            self._card_depth += 1

        if t == 'img':
            img_url = _pick_img_url(attr_map)
            alt = attr_map.get('alt', '').strip()
            if self._cur_anchor is not None:
                if img_url and not self._cur_anchor['img']:
                    self._cur_anchor['img'] = img_url
                if alt and not self._cur_anchor['img_alt']:
                    self._cur_anchor['img_alt'] = alt
            if self._cur_card is not None:
                if img_url and not self._cur_card['img']:
                    self._cur_card['img'] = img_url
                if alt and not self._cur_card['img_alt']:
                    self._cur_card['img_alt'] = alt
            return

        if t == 'a':
            href = attr_map.get('href', '')
            m = _ASIN_RE.search(href)
            if m:
                self._flush_anchor()
                self._cur_anchor = {
                    'asin': m.group(1).upper(),
                    'href': href,
                    'title': attr_map.get('title', '').strip(),
                    'img': None,
                    'img_alt': '',
                    'texts': [],
                    'pos': len(self._all_text_chunks),
                }
                self._anchor_depth = 1
                if self._cur_card is not None and not self._cur_card['asin']:
                    self._cur_card['asin'] = self._cur_anchor['asin']
                return
        if self._cur_anchor is not None and not is_void:
            self._anchor_depth += 1

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_TEXT_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0 or t in _VOID_TAGS:
            return
        if self._cur_anchor is not None:
            self._anchor_depth -= 1
            if self._anchor_depth <= 0 or t == 'a':
                self._flush_anchor()
        if self._cur_card is not None:
            self._card_depth -= 1
            if self._card_depth <= 0:
                if self._cur_card['asin'] or self._cur_card['anchors']:
                    self.cards.append(self._cur_card)
                self._cur_card = None
                self._card_depth = 0

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        cleaned = ' '.join(data.split()).strip()
        if not cleaned:
            return
        self._all_text_chunks.append(cleaned)
        if self._cur_anchor is not None:
            self._cur_anchor['texts'].append(cleaned)
        if self._cur_card is not None:
            self._cur_card['texts'].append(cleaned)


def detect_amazon_captcha(html: str) -> bool:
    low = html_mod.unescape(html or '').lower()
    return any(marker in low for marker in _CAPTCHA_MARKERS)


_SPLIT_USD_RE = re.compile(r'\$\s*(\d[\d,]*)\s*\.\s*(\d{2})\b')
_COUPON_PREFIX_RE = re.compile(r'(?:save|list(?:\s+price)?|coupon|shipping|delivery|off)\s*:?\s*$', re.I)


def _normalize_price_text(text: str) -> str:
    return _SPLIT_USD_RE.sub(r'$\1.\2', text)


def _extract_band_price(text: str, price_re: re.Pattern[str], min_p: Decimal, max_p: Decimal) -> Decimal | None:
    norm = _normalize_price_text(text)
    candidates: list[Decimal] = []
    for m in price_re.finditer(norm):
        prefix = norm[max(0, m.start() - 24):m.start()]
        if _COUPON_PREFIX_RE.search(prefix):
            continue
        try:
            d = Decimal(m.group(1).replace(',', ''))
        except InvalidOperation:
            continue
        candidates.append(d)
    for d in candidates:
        if min_p <= d <= max_p:
            return d
    return None


def _build_movers_item(
    *,
    asin: str,
    title: str,
    img: str | None,
    window_text: str,
    site: str,
    category_bucket: str,
    price_re: re.Pattern[str],
    min_p: Decimal,
    max_p: Decimal,
) -> dict[str, Any] | None:
    price_dec = _extract_band_price(window_text, price_re, min_p, max_p)
    if price_dec is None:
        return None
    clean_title = title.strip()
    if not clean_title:
        return None
    host = 'amazon.com' if site == 'us' else 'amazon.co.jp'
    source_type = 'amazon_us_movers' if site == 'us' else 'amazon_jp_movers'
    currency = 'USD' if site == 'us' else 'JPY'
    m_rating = _RATING_RE.search(window_text)
    rating_val = float(m_rating.group(1) or m_rating.group(2)) if m_rating else None
    m_rank = _RANK_RE.search(window_text)
    m_surge = _SURGE_RE.search(window_text)
    hint_parts = []
    if m_rank:
        hint_parts.append(f'#{m_rank.group(1)}')
    if m_surge:
        hint_parts.append(f'Movers {m_surge.group(0).strip()}')
    sales_hint = ' '.join(hint_parts) if hint_parts else 'Amazon Movers & Shakers'
    canon_url = f'https://{host}/dp/{asin}'
    return {
        'dedupe_key': dp.make_dedupe_key(source_type, canon_url, clean_title),
        'source_type': source_type,
        'category_bucket': category_bucket,
        'source_url': canon_url,
        'title': clean_title[:280],
        'thumbnail_url': img if (img or '').startswith(('http://', 'https://')) else None,
        'observed_price_local': float(price_dec),
        'observed_currency': currency,
        'observed_sales_hint': sales_hint,
        'rating_score': rating_val,
        'raw_payload_json': {'asin': asin, 'site': site, 'window_excerpt': window_text[:300]},
    }


def parse_amazon_movers_html(
    html: str,
    *,
    site: str,
    category_bucket: str,
) -> list[dict[str, Any]]:
    """Parse Amazon US/JP Movers & Shakers HTML and filter by target price band."""
    if site not in ('us', 'jp'):
        raise ValueError(f'无效 Amazon site: {site}')
    if category_bucket not in db.VALID_DISCOVERY_CATEGORIES:
        raise ValueError(f'无效 category_bucket: {category_bucket}')
    if detect_amazon_captcha(html):
        raise AmazonDiscoveryError(
            '检测到 Amazon CAPTCHA / 机器人拦截，请改用浏览器手动打开榜单页另存为 HTML 后运行 '
            f'discovery-fetch-amazon --site {site} --category {category_bucket} --from-html <文件路径>'
        )
    parser = _AmazonCardParser()
    parser.feed(html or '')
    parser._flush_anchor()
    price_re = _USD_PRICE_RE if site == 'us' else _JPY_PRICE_RE
    min_p, max_p = (Decimal('12'), Decimal('40')) if site == 'us' else (Decimal('1200'), Decimal('4500'))

    items: list[dict[str, Any]] = []
    seen_asins: set[str] = set()
    if parser.cards:
        for card in parser.cards:
            asin = card['asin'] or (card['anchors'][0]['asin'] if card['anchors'] else '')
            if not asin or asin in seen_asins:
                continue
            title = card['img_alt'] or ''
            img = card['img']
            for anc in card['anchors']:
                if anc['img'] and not img:
                    img = anc['img']
                cand_title = anc['title'] or anc['img_alt'] or ' '.join(anc['texts']).strip()
                if len(cand_title) > len(title):
                    title = cand_title
            window_text = ' '.join(card['texts'])
            built = _build_movers_item(
                asin=asin, title=title, img=img, window_text=window_text,
                site=site, category_bucket=category_bucket, price_re=price_re, min_p=min_p, max_p=max_p,
            )
            if built:
                seen_asins.add(asin)
                items.append(built)
        return items

    chunks = parser._all_text_chunks
    grouped: dict[str, dict[str, Any]] = {}
    for anc in parser.anchors:
        asin = anc['asin']
        entry = grouped.setdefault(asin, {'asin': asin, 'title': '', 'img': None, 'positions': []})
        entry['positions'].append(anc['pos'])
        if anc['img'] and not entry['img']:
            entry['img'] = anc['img']
        cand_title = anc['title'] or anc['img_alt'] or ' '.join(anc['texts']).strip()
        if len(cand_title) > len(entry['title']):
            entry['title'] = cand_title

    ordered = sorted(grouped.values(), key=lambda x: min(x['positions']))
    for idx, entry in enumerate(ordered):
        start_pos = min(entry['positions'])
        end_pos = ordered[idx + 1]['positions'][0] if idx + 1 < len(ordered) else len(chunks)
        window_text = ' '.join(chunks[start_pos:min(end_pos, start_pos + 35)])
        built = _build_movers_item(
            asin=entry['asin'], title=entry['title'], img=entry['img'], window_text=window_text,
            site=site, category_bucket=category_bucket, price_re=price_re, min_p=min_p, max_p=max_p,
        )
        if built:
            items.append(built)
    return items


def _default_fetch_html(url: str, timeout: int = 20) -> str:
    headers = {
        'User-Agent': random.choice(USER_AGENTS),
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.9,ja;q=0.8',
        'Accept-Encoding': 'gzip, deflate',
    }
    req = Request(url, headers=headers, method='GET')
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            encoding = (resp.headers.get('Content-Encoding') or '').lower()
            if 'gzip' in encoding:
                raw = gzip.decompress(raw)
            elif 'deflate' in encoding:
                try:
                    raw = zlib.decompress(raw)
                except zlib.error:
                    raw = zlib.decompress(raw, -zlib.MAX_WBITS)
            charset = resp.headers.get_content_charset() or 'utf-8'
            return raw.decode(charset, errors='replace')
    except HTTPError as exc:
        raise AmazonDiscoveryError(
            f'Amazon 返回 HTTP {exc.code}（{url}）。请改用浏览器另存为 HTML 后传入 --from-html。'
        ) from exc
    except URLError as exc:
        raise AmazonDiscoveryError(
            f'无法连接 Amazon（{exc.reason}）。请改用浏览器另存为 HTML 后传入 --from-html。'
        ) from exc


def _read_html_file(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ('utf-8-sig', 'utf-8', 'cp932'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode('utf-8', errors='replace')


def _cache_file(site: str, category_bucket: str, url: str = '') -> Path:
    suffix = hashlib.sha1(url.encode('utf-8')).hexdigest()[:8] if url else 'default'
    return paths.data_path('cache') / 'discovery' / f'amazon_{site}_{category_bucket}_{suffix}.html'


def _read_fresh_cache(path: Path, now_ts: float) -> str | None:
    if not path.exists():
        return None
    try:
        age = now_ts - path.stat().st_mtime
        if -5.0 <= age <= CACHE_TTL_SECONDS:
            text = path.read_text(encoding='utf-8', errors='replace')
            return text if text.strip() else None
    except OSError:
        return None
    return None


def _infer_site_from_html(html: str) -> str | None:
    low = (html or '').lower()
    jp_score = low.count('amazon.co.jp') * 3 + html.count('¥') + html.count('￥') + low.count('つ星のうち') * 3
    us_score = low.count('amazon.com') * 3 + html.count('$') + low.count('out of 5') * 3
    if jp_score == 0 and us_score == 0:
        return None
    return 'jp' if jp_score > us_score else 'us'


def fetch_amazon_movers(
    conn: sqlite3.Connection,
    *,
    category: str = 'all',
    site: str = 'all',
    from_html: str | Path | None = None,
    use_cache: bool = True,
    fetcher: Callable[[str], str] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Fetch Amazon US/JP Movers & Shakers (live with 24h cache or offline --from-html)."""
    summary: dict[str, Any] = {
        'fetched_sources': [],
        'parsed': 0,
        'inserted': 0,
        'deduped': 0,
        'cache_hits': 0,
        'errors': [],
    }

    if from_html is not None:
        html_text = _read_html_file(Path(from_html))
        resolved_site = site if site in ('us', 'jp') else _infer_site_from_html(html_text)
        if resolved_site not in ('us', 'jp'):
            raise ValueError('--from-html 无法自动识别站点，请显式指定 --site us 或 --site jp')
        if category not in db.VALID_DISCOVERY_CATEGORIES:
            raise ValueError('--from-html 必须显式指定具体品类：--category home_cleaning 或 pet_supplies')
        parsed_items = parse_amazon_movers_html(html_text, site=resolved_site, category_bucket=category)
        summary['fetched_sources'].append(f'from_html:{resolved_site}:{category}')
        summary['parsed'] += len(parsed_items)
        with conn:
            for item in parsed_items:
                _, was_ins = db.upsert_discovery_candidate(conn, item, commit=False)
                if was_ins:
                    summary['inserted'] += 1
                else:
                    summary['deduped'] += 1
        return summary

    sites = ['us', 'jp'] if site == 'all' else [site]
    cats = list(db.VALID_DISCOVERY_CATEGORIES) if category == 'all' else [category]
    fetch_fn = fetcher or _default_fetch_html
    live_calls = 0

    for s in sites:
        for c in cats:
            url = AMAZON_MOVERS_URLS[s][c]
            cache_path = _cache_file(s, c, url)
            html_text: str | None = _read_fresh_cache(cache_path, time.time()) if use_cache else None
            from_cache = html_text is not None
            if from_cache:
                summary['cache_hits'] += 1
            else:
                if live_calls > 0:
                    sleep_fn(REQUEST_DELAY_SECONDS)
                live_calls += 1
                try:
                    html_text = fetch_fn(url)
                except AmazonDiscoveryError as exc:
                    summary['errors'].append({'site': s, 'category': c, 'error': str(exc)})
                    continue
                if detect_amazon_captcha(html_text):
                    summary['errors'].append({
                        'site': s, 'category': c,
                        'error': f'检测到 Amazon CAPTCHA，请手动另存 HTML 后运行 --from-html（--site {s} --category {c}）。',
                    })
                    continue

            try:
                parsed_items = parse_amazon_movers_html(html_text, site=s, category_bucket=c)
            except AmazonDiscoveryError as exc:
                summary['errors'].append({'site': s, 'category': c, 'error': str(exc)})
                continue
            if not from_cache and parsed_items:
                with io.atomic_text(cache_path) as handle:
                    handle.write(html_text)
            summary['fetched_sources'].append(f'{s}:{c}')
            summary['parsed'] += len(parsed_items)
            with conn:
                for item in parsed_items:
                    _, was_ins = db.upsert_discovery_candidate(conn, item, commit=False)
                    if was_ins:
                        summary['inserted'] += 1
                    else:
                        summary['deduped'] += 1
    return summary

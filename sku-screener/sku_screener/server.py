"""Zero-dependency local HTTP + JSON API workbench server (strictly 127.0.0.1)."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import math
import re
import sqlite3
import webbrowser
from datetime import datetime, timezone
from decimal import InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .browser_ingest import (
    BrowserIngestError,
    MARKET_CURRENCIES as SUPPORTED_OVERSEAS_MARKETS,
    browser_pairing,
    ingest_browser_observation,
    require_browser_token,
    validate_overseas_product_url,
)
from .collectors.apify_client import DEFAULT_LIMIT, ApifyError, _url_market, apify_search, apify_status, update_apify_config
from .collectors.domestic_sourcing import DomesticSourcingError, DomesticSourcingJobs
from .db import (
    DEFAULT_SETTINGS,
    QuoteSelectionChangedError,
    _listing_target_identity,
    _validate_count,
    clear_all_sku_data,
    delete_sku,
    get_settings,
    get_sku_detail,
    get_stage_counts,
    init_db,
    list_skus,
    select_supplier_quote,
    update_quote_verification,
    update_settings,
    update_sku_fields,
    upsert_market_listing,
    upsert_sku,
    upsert_supplier_quote,
)
from .importer import MARKET_CURRENCIES, _make_slug, import_file
from .paths import data_path
from .pipeline import BatchSourcingJobs, compute_bucket_counts, enrich_sku_summaries
from .reverse_lookup import estimate_reverse_lookup, search_reverse_lookup
from .scoring import evaluate_single_simulation, rescore_all, score_sku
from .translator import llm_status, translate_catalog, update_llm_config

def _validate_manual_listing_url(url_text: str, p_code: str, m_code: str, price_conf: str) -> str:
    if p_code not in ('shopee', 'tiktok'):
        raise ValueError(f'不支持的海外平台：{p_code}（仅支持 shopee / tiktok）')
    if m_code not in SUPPORTED_OVERSEAS_MARKETS:
        raise ValueError(f'不支持的海外站点：{m_code}（仅支持 {", ".join(sorted(SUPPORTED_OVERSEAS_MARKETS))}）')
    if price_conf == 'verified_variant':
        try:
            clean_url, _ = validate_overseas_product_url(url_text, p_code, m_code)
        except BrowserIngestError as exc:
            raise ValueError(str(exc)) from None
        return clean_url
    if url_text:
        inferred = _url_market(url_text)
        if inferred and inferred != m_code:
            raise ValueError(
                f'商品链接属于 {inferred} 站点，与当前观测站点 {m_code} 不一致，请选择一致的海外站点或更正链接。'
            )
    return url_text


STATIC_DIR = Path(__file__).resolve().parent / 'static'
ALLOWED_HOSTS = {'127.0.0.1', 'localhost'}
MAX_BODY_BYTES = 16 * 1024 * 1024
BROWSER_PUSH_PATH = '/api/ingest/browser'
BROWSER_SKUS_PATH = f'{BROWSER_PUSH_PATH}/skus'
BROWSER_PAIRING_PATH = '/api/browser-pairing'
DISCOVERY_INGEST_PATH = '/api/discovery/ingest'
EXTENSION_ORIGIN = re.compile(r'chrome-extension://[a-p]{32}')
DOMESTIC_SOURCE_PATH = re.compile(r'/api/skus/(\d+)/source-domestic(?:/([a-f0-9-]+))?')
BATCH_SOURCE_PATH = re.compile(r'/api/pipeline/source-batch(?:/([a-f0-9-]+))?')
PROTECTED_POST_PATHS = {'/api/apify/search', '/api/translate', '/api/reverse-lookup/estimate', '/api/reverse-lookup/search'}

CONTENT_TYPES = {
    '.html': 'text/html; charset=utf-8',
    '.css': 'text/css; charset=utf-8',
    '.js': 'application/javascript; charset=utf-8',
    '.json': 'application/json; charset=utf-8',
}


_SHOPEE_PDP_URL_RE = re.compile(
    r'^https?://(?:www\.|m\.)?shopee\.(?:com\.my|sg)/(?:[^?#]*-i\.\d+\.\d+|product/\d+/\d+)(?:[/?#]|$)',
    re.I,
)


def _opt_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        num = float(s)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _opt_nonneg_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        num = int(float(s))
    except (TypeError, ValueError):
        return None
    return num if num >= 0 else None


def _handle_discovery_ingest(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    authorization: str | None = None,
) -> dict[str, Any]:
    from . import db, discovery_pipeline as dp
    from .io import safe_http_url

    mode = str(payload.get('mode') or '').strip()
    if mode not in ('list', 'reviews'):
        raise BrowserIngestError('mode 仅支持 list 或 reviews。', 400)
    category_bucket = str(payload.get('category_bucket') or '').strip()
    if category_bucket not in db.VALID_DISCOVERY_CATEGORIES:
        raise BrowserIngestError(f'无效品类：{category_bucket}', 400)

    inserted = 0
    deduped = 0
    reviews_inserted = 0
    reviews_deduped = 0
    candidate_ids: list[int] = []

    if mode == 'list':
        items = payload.get('items')
        if not isinstance(items, list) or not items:
            raise BrowserIngestError('list 模式需要非空 items 数组。', 400)
        if len(items) > 50:
            raise BrowserIngestError('单次抓取最多提交 50 条候选项。', 400)
        default_source = str(payload.get('source_type') or '').strip()
        default_kw = ' '.join(str(payload.get('search_keyword') or '').split()).strip().lower()[:120] or dp.extract_search_keyword(payload.get('page_url'))
        prepared: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            src = str(item.get('source_type') or default_source).strip()
            title = ' '.join(str(item.get('title') or '').split()).strip()
            if not title or src not in db.VALID_DISCOVERY_SOURCE_TYPES:
                continue
            src_url = safe_http_url(item.get('source_url')) if item.get('source_url') else None
            thumb = safe_http_url(item.get('thumbnail_url')) if item.get('thumbnail_url') else None
            sales_hint = str(item.get('observed_sales_hint') or '').strip()[:80] or None
            item_kw = ' '.join(str(item.get('search_keyword') or '').split()).strip().lower()[:120] or default_kw
            prepared.append({
                'dedupe_key': dp.make_dedupe_key(src, src_url, title),
                'source_type': src,
                'category_bucket': category_bucket,
                'source_url': dp.canonicalize_source_url(src, src_url) or src_url,
                'title': title[:300],
                'thumbnail_url': thumb,
                'observed_price_local': _opt_finite_float(item.get('observed_price_local')),
                'observed_currency': str(item.get('observed_currency') or '').strip().upper() or None,
                'observed_sales_hint': sales_hint,
                'rating_score': _opt_finite_float(item.get('rating_score')),
                'review_count': _opt_nonneg_int(item.get('review_count')),
                'is_local_seller_hint': int(bool(item['is_local_seller_hint'])) if item.get('is_local_seller_hint') is not None else None,
                'search_keyword': item_kw,
                'shop_id': str(item.get('shop_id') or '').strip() or dp.extract_shop_id(src, src_url),
                'sales_count_est': _opt_nonneg_int(item.get('sales_count_est')) if item.get('sales_count_est') is not None else dp.parse_sales_count_est(sales_hint),
                'recent_30d_reviews': _opt_nonneg_int(item.get('recent_30d_reviews')),
                'latest_review_date': str(item.get('latest_review_date') or '').strip()[:20] or None,
                'raw_payload_json': item,
            })
        if not prepared:
            raise BrowserIngestError('list 模式未包含任何有效候选项（缺少合法 source_type 或 title）。', 400)
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            if authorization is not None:
                require_browser_token(conn, authorization)
            for row_data in prepared:
                cid, was_ins = db.upsert_discovery_candidate(conn, row_data, commit=False)
                candidate_ids.append(cid)
                if was_ins:
                    inserted += 1
                else:
                    deduped += 1
    else:
        product = payload.get('product') or {}
        reviews = payload.get('reviews') or []
        if not isinstance(product, dict) or not isinstance(reviews, list):
            raise BrowserIngestError('reviews 模式需要 product 对象与 reviews 数组。', 400)
        src = str(product.get('source_type') or payload.get('source_type') or '').strip()
        title = ' '.join(str(product.get('title') or '').split()).strip()
        src_url = safe_http_url(product.get('source_url') or payload.get('page_url'))
        if src not in ('shopee_my_list', 'shopee_sg_list') or not title:
            raise BrowserIngestError('reviews 模式仅支持 Shopee MY/SG 商品详情页，且需提供有效 title。', 400)
        if not src_url or not _SHOPEE_PDP_URL_RE.match(src_url):
            raise BrowserIngestError('当前页面不是 Shopee 商品详情页（缺少 -i.<shop>.<item> 或 /product/<shop>/<item>），请先进入具体商品页再抓差评。', 400)
        valid_reviews = [
            r for r in reviews[:100]
            if isinstance(r, dict)
            and ' '.join(str(r.get('review_text') or '').split()).strip()
            and not isinstance(r.get('star_rating'), bool)
            and (_opt_nonneg_int(r.get('star_rating')) or 0) in (1, 2, 3)
        ]
        if not valid_reviews:
            raise BrowserIngestError('当前页面未提取到有效的 1–3 星差评，请先切换至 1–3 星筛选页并滚动加载评价后再抓取。', 400)
        dk = dp.make_dedupe_key(src, src_url, title)
        rec_30d, latest_dt = dp.summarize_review_recency(valid_reviews)
        if product.get('recent_30d_reviews') is not None:
            rec_30d = _opt_nonneg_int(product.get('recent_30d_reviews'))
        if product.get('latest_review_date'):
            latest_dt = str(product.get('latest_review_date')).strip()[:20]
        sales_hint = str(product.get('observed_sales_hint') or '').strip()[:80] or None
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            if authorization is not None:
                require_browser_token(conn, authorization)
            cid, was_ins = db.upsert_discovery_candidate(
                conn,
                {
                    'dedupe_key': dk, 'source_type': src, 'category_bucket': category_bucket,
                    'source_url': dp.canonicalize_source_url(src, src_url) or src_url,
                    'title': title[:300],
                    'thumbnail_url': safe_http_url(product.get('thumbnail_url')) if product.get('thumbnail_url') else None,
                    'observed_price_local': _opt_finite_float(product.get('observed_price_local')),
                    'observed_currency': str(product.get('observed_currency') or '').strip().upper() or None,
                    'observed_sales_hint': sales_hint,
                    'shop_id': str(product.get('shop_id') or '').strip() or dp.extract_shop_id(src, src_url),
                    'sales_count_est': _opt_nonneg_int(product.get('sales_count_est')) if product.get('sales_count_est') is not None else dp.parse_sales_count_est(sales_hint),
                    'recent_30d_reviews': rec_30d,
                    'latest_review_date': latest_dt,
                },
                commit=False,
                preserve_existing_listing=True,
            )
            candidate_ids.append(cid)
            inserted, deduped = (1, 0) if was_ins else (0, 1)
            reviews_inserted, reviews_deduped = db.insert_discovery_reviews(conn, cid, valid_reviews, commit=False)

    return {
        'ok': True, 'mode': mode,
        'inserted': inserted, 'deduped': deduped,
        'reviews_inserted': reviews_inserted, 'reviews_deduped': reviews_deduped,
        'candidate_ids': candidate_ids,
    }


def _csv_safe(value: Any) -> str:
    text = '' if value is None else str(value)
    if text and text[0] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + text
    return text


def _build_manual_listing_key(
    conn,
    sku_id: int,
    p_code: str,
    m_code: str,
    url_text: str,
    variant_text: str,
) -> str:
    if url_text or variant_text:
        wanted = _listing_target_identity({'url': url_text, 'raw_json': {'variant': variant_text}})
        identity_fields = ('listing_url', 'listing_variant', 'listing_variant_id')
        for row in conn.execute(
            "SELECT * FROM market_listings WHERE sku_id=? AND market=? AND platform=? AND source='manual' "
            'ORDER BY is_primary DESC, id DESC', (sku_id, m_code, p_code),
        ):
            existing = _listing_target_identity(row)
            if all(existing[k] == wanted[k] for k in identity_fields):
                return row['external_key']
    else:
        anonymous = [
            row for row in conn.execute(
                "SELECT * FROM market_listings WHERE sku_id=? AND market=? AND platform=? AND source='manual'",
                (sku_id, m_code, p_code),
            )
            if not any(_listing_target_identity(row)[field] for field in (
                'listing_url', 'listing_variant', 'listing_variant_id',
            ))
        ]
        if len(anonymous) == 1:
            return anonymous[0]['external_key']
        if len(anonymous) > 1:
            primary = [row for row in anonymous if row['is_primary']]
            if len(primary) == 1:
                return primary[0]['external_key']
            raise ValueError('存在多条无链接、无变体的手工挂牌，请提供要更新的 external_key')
    sig = json.dumps([p_code, m_code, url_text, variant_text], ensure_ascii=False)
    return 'manual:' + hashlib.sha1(sig.encode('utf-8')).hexdigest()[:16]


def _build_csv_export(rows: list[dict[str, Any]]) -> str:
    buf = io.StringIO()
    buf.write('\ufeff')
    writer = csv.writer(buf)
    writer.writerow([
        'ID', 'Slug', '商品名称', '阶段', '克重(g)', '最佳站点', '最佳平台',
        '常态净利(CNY)', '常态净利率(%)', '综合评分', '达标通道数', '判定', '备注',
    ])
    for r in rows:
        margin_pct = f"{r['best_net_margin'] * 100:.1f}" if r.get('best_net_margin') is not None else ''
        profit = f"{r['best_profit_cny']:.2f}" if r.get('best_profit_cny') is not None else ''
        writer.writerow([
            _csv_safe(r.get('id')),
            _csv_safe(r.get('slug')),
            _csv_safe(r.get('name_zh')),
            _csv_safe(r.get('stage')),
            _csv_safe(r.get('weight_g')),
            _csv_safe(r.get('best_market') or ''),
            _csv_safe(r.get('best_platform') or ''),
            _csv_safe(profit),
            _csv_safe(margin_pct),
            _csv_safe(r.get('best_score')),
            _csv_safe(r.get('pass_channels')),
            _csv_safe(r.get('best_verdict') or ''),
            _csv_safe(r.get('notes') or ''),
        ])
    return buf.getvalue()


def _build_md_export(rows: list[dict[str, Any]], settings: dict[str, Any]) -> str:
    def cell(value: Any) -> str:
        return ' '.join(str(value or '').splitlines()).replace('|', '/')

    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    lines = [
        f'# SKU 选品短名单导出 ({now})',
        '',
        f"- 筛选门槛：净利率 >= {float(settings['target_net_margin']) * 100:.0f}% · 单件净利 >= ¥{settings['min_profit_cny']} · 首批资金（含缓冲） <= ¥{settings['max_trial_cash_cny']} · 克重 {settings['min_weight_g']}~{settings['max_weight_g']}g",
        f'- 导出条数：{len(rows)}',
        '',
        '| ID | 商品名称 | 阶段 | 最佳通道 | 常态净利 | 净利率 | 评分 | 达标通道 | 备注 |',
        '| --- | --- | --- | --- | --- | --- | --- | --- | --- |',
    ]
    for r in rows:
        ch = f"{r['best_market']}/{r['best_platform']}" if r.get('best_market') else (r.get('best_verdict') or '-')
        profit = f"¥{r['best_profit_cny']:.2f}" if r.get('best_profit_cny') is not None else '-'
        margin = f"{r['best_net_margin'] * 100:.1f}%" if r.get('best_net_margin') is not None else '-'
        notes = cell(r.get('notes'))
        name = cell(r.get('name_zh'))
        score = f"{r['best_score']:.1f}" if r.get('best_score') is not None else '-'
        lines.append(
            f"| {r['id']} | {name} | {r['stage']} | {ch} | {profit} | {margin} | {score} | {r.get('pass_channels', 0)} | {notes} |"
        )
    return '\n'.join(lines) + '\n'


def _sanitize_settings_patch(payload: dict[str, Any]) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    for key, val in payload.items():
        if key not in DEFAULT_SETTINGS:
            continue
        sample = DEFAULT_SETTINGS[key]
        if isinstance(sample, bool):
            if isinstance(val, bool):
                patch[key] = val
            elif isinstance(val, int) and val in (0, 1):
                patch[key] = bool(val)
            else:
                low = str(val).strip().lower()
                if low in ('1', 'true', 'yes', 'on'):
                    patch[key] = True
                elif low in ('0', 'false', 'no', 'off'):
                    patch[key] = False
                else:
                    raise ValueError(f'{key} 必须是布尔值')
        elif isinstance(sample, int):
            patch[key] = val
        elif isinstance(sample, list):
            if isinstance(val, str):
                patch[key] = [x.strip() for x in val.split(',') if x.strip()]
            elif isinstance(val, list):
                patch[key] = [str(x).strip() for x in val if str(x).strip()]
        else:
            patch[key] = str(val).strip()
    return patch


def _translation_response(payload: dict[str, Any]) -> dict[str, Any]:
    translated = translate_catalog(
        payload.get('title'),
        target_languages=payload.get('target_languages', ['zh']),
        source_language=payload.get('source_language', 'auto'),
        image_url=payload.get('image_url'),
        keyword=payload.get('keyword'),
        use_llm=payload.get('use_llm', True),
    )
    primary = translated.get('zh') or next(iter(translated.values()))
    return {
        'keywords': {language: item['keyword'] for language, item in translated.items()},
        'translations': {language: item['translation'] for language, item in translated.items()},
        'specs': list(dict.fromkeys(value for item in translated.values() for value in item.get('specs', []))),
        'selling_points': list(dict.fromkeys(value for item in translated.values() for value in item.get('selling_points', []))),
        'mode': primary['method'],
        'warning': primary.get('warning'),
        'spec_warning': primary.get('spec_warning'),
        'materials': primary.get('materials') or [],
        'structures': primary.get('structures') or [],
        'links': {
            'keyword_url': primary.get('keyword_search_url'),
            'image_url': primary.get('image_search_url'),
            'source_image_url': primary.get('image_url'),
            'requires_upload': primary.get('image_search_requires_upload', False),
        },
    }


def _llm_settings_response(status: dict[str, Any]) -> dict[str, Any]:
    return {
        'base_url': status['base_url'], 'model': status['model'],
        'api_key_masked': status['token_masked'], 'enabled': status['enabled'],
    }


class WorkbenchHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], db_path: Path | None = None) -> None:
        self.db_path = db_path
        self.domestic_jobs = DomesticSourcingJobs()
        self.batch_sourcing_jobs = BatchSourcingJobs()
        super().__init__(server_address, WorkbenchHandler)


class WorkbenchHandler(BaseHTTPRequestHandler):
    server: WorkbenchHTTPServer  # type: ignore[assignment]
    _extension_origin: str | None = None

    def log_message(self, format: str, *args: Any) -> None:
        # Quiet default stderr request spam during tests and interactive use
        return

    def _send_bytes(self, status: int, body: bytes, content_type: str, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        if content_type.startswith('text/html'):
            self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' https: data:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        headers = None
        if self._extension_origin is not None and urlparse(self.path).path in (BROWSER_PUSH_PATH, BROWSER_SKUS_PATH, DISCOVERY_INGEST_PATH):
            headers = {'Access-Control-Allow-Origin': self._extension_origin, 'Vary': 'Origin'}
        self._send_bytes(status, raw, 'application/json; charset=utf-8', headers)

    def _read_json_body(self) -> dict[str, Any]:
        def reject_nonfinite(value: str) -> None:
            raise ValueError(f'JSON 请求体不支持非有限数值：{value}')

        length = int(self.headers.get('Content-Length') or '0')
        if length < 0 or length > MAX_BODY_BYTES:
            raise ValueError(f'请求体大小超限（最大 {MAX_BODY_BYTES // (1024 * 1024)} MB）')
        raw = self.rfile.read(length) if length > 0 else b'{}'
        data = json.loads(raw.decode('utf-8'), parse_constant=reject_nonfinite)
        if not isinstance(data, dict):
            raise ValueError('请求体必须为 JSON 对象')
        return data

    def _serve_static(self, filename: str) -> None:
        if '/' in filename or '\\' in filename or '..' in filename:
            self._send_json(403, {'error': 'forbidden path'})
            return
        target = (STATIC_DIR / filename).resolve()
        if not target.is_relative_to(STATIC_DIR.resolve()) or not target.is_file():
            self._send_json(404, {'error': 'file not found'})
            return
        ctype = CONTENT_TYPES.get(target.suffix.lower(), 'application/octet-stream')
        self._send_bytes(200, target.read_bytes(), ctype)

    def _open_db(self):
        return init_db(self.server.db_path)

    def _commit_scored_sku(self, conn, sid: int, status: int = 200) -> None:
        score_sku(conn, sid, commit=False)
        detail = get_sku_detail(conn, sid)
        conn.commit()
        self._send_json(status, detail)

    def _check_workbench_request(self, *, write: bool = False) -> None:
        port = self.server.server_address[1]
        hosts = {f'{host}:{port}' for host in ALLOWED_HOSTS}
        if port == 80:
            hosts.update(ALLOWED_HOSTS)
        host = self.headers.get('Host', '').lower()
        origin = self.headers.get('Origin')
        if host not in hosts or (origin and origin != f'http://{host}'):
            raise ApifyError('该操作仅接受本工作台发出的请求。', 403)
        if urlparse(self.path).path.startswith('/api/') and self.headers.get('Sec-Fetch-Site', '').lower() == 'cross-site':
            raise ApifyError('该操作仅接受本工作台发出的请求。', 403)
        if write and self.headers.get_content_type() != 'application/json':
            raise ApifyError('请求体必须为 application/json。', 415)

    def _check_extension_request(self, *, write: bool = False) -> None:
        self._extension_origin = None
        port = self.server.server_address[1]
        host = self.headers.get('Host', '').lower()
        if self.client_address[0] != '127.0.0.1' or not (
            host == f'127.0.0.1:{port}' or (port == 80 and host == '127.0.0.1')
        ):
            raise BrowserIngestError('浏览器回传仅接受 127.0.0.1 请求。', 403)
        origin = self.headers.get('Origin')
        if origin is not None and not EXTENSION_ORIGIN.fullmatch(origin):
            raise BrowserIngestError('请从已配对的浏览器扩展发起回传。', 403)
        self._extension_origin = origin
        if write and self.headers.get_content_type() != 'application/json':
            raise BrowserIngestError('回传请求体必须为 application/json。', 415)

    def do_OPTIONS(self) -> None:
        path = urlparse(self.path).path
        allowed_method = {BROWSER_PUSH_PATH: 'POST', BROWSER_SKUS_PATH: 'GET', DISCOVERY_INGEST_PATH: 'POST'}.get(path)
        if allowed_method is None:
            self._send_json(404, {'error': '未知路径。'})
            return
        try:
            self._check_extension_request()
            if self._extension_origin is None or self.headers.get('Access-Control-Request-Method') != allowed_method:
                raise BrowserIngestError('预检请求无效。', 403)
            headers = {
                'Access-Control-Allow-Origin': self._extension_origin, 'Vary': 'Origin',
                'Access-Control-Allow-Methods': allowed_method, 'Access-Control-Allow-Headers': 'Authorization, Content-Type',
            }
            if self.headers.get('Access-Control-Request-Private-Network') == 'true':
                headers['Access-Control-Allow-Private-Network'] = 'true'
            self._send_bytes(204, b'', 'text/plain', headers)
        except BrowserIngestError as exc:
            self._send_json(exc.status, {'error': str(exc)})

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        try:
            if path == BROWSER_SKUS_PATH:
                self._check_extension_request()
            else:
                self._check_workbench_request()
            if path in ('/', '/index.html'):
                self._serve_static('index.html')
                return
            if path.startswith('/static/'):
                self._serve_static(path[len('/static/'):])
                return
            if path == '/api/llm/settings':
                self._send_json(200, _llm_settings_response(llm_status()))
                return
            domestic = DOMESTIC_SOURCE_PATH.fullmatch(path)
            if domestic and domestic[2]:
                job = self.server.domestic_jobs.status(int(domestic[1]), domestic[2])
                if job is None:
                    self._send_json(404, {'error': '寻源任务不存在或已过期。'})
                else:
                    self._send_json(200, job)
                return
            batch_match = BATCH_SOURCE_PATH.fullmatch(path)
            if batch_match and batch_match[1]:
                job = self.server.batch_sourcing_jobs.status(batch_match[1])
                if job is None:
                    self._send_json(404, {'error': '批量寻源任务不存在或已过期。'})
                else:
                    self._send_json(200, job)
                return

            conn = self._open_db()
            try:
                conn.execute('PRAGMA query_only = ON')
                conn.execute('BEGIN')
                if path == BROWSER_PAIRING_PATH:
                    self._send_json(200, browser_pairing(conn, self.server.server_address[1]))
                    return
                if path == BROWSER_SKUS_PATH:
                    require_browser_token(conn, self.headers.get('Authorization'))
                    search = (qs.get('q') or [''])[0].strip()[:240]
                    if re.fullmatch(r'[0-9]{1,10}', search):
                        rows = conn.execute('SELECT id, slug, name_zh, stage FROM skus WHERE id = ?', (int(search),))
                    else:
                        rows = list_skus(conn, search=search or None, limit=50)
                    items = [{key: row[key] for key in ('id', 'slug', 'name_zh', 'stage')} for row in rows]
                    self._send_json(200, {'items': items})
                    return
                if path == '/api/apify/status':
                    self._send_json(200, apify_status(conn))
                    return

                market = (qs.get('market') or [''])[0].strip()
                markets_raw = (qs.get('markets') or [''])[0].strip()
                markets_set = {m.strip().upper() for m in markets_raw.split(',') if m.strip()}
                if market:
                    markets_set.add(market.upper())

                if path == '/api/skus':
                    stage = (qs.get('stage') or [''])[0].strip() or None
                    bucket = (qs.get('bucket') or [''])[0].strip() or None
                    pass_only = (qs.get('pass_only') or [''])[0].strip().lower() in ('1', 'true', 'yes')
                    search = (qs.get('search') or [''])[0].strip() or None
                    limit = _validate_count((qs.get('limit') or ['200'])[0], 'limit', 0)
                    raw_items = list_skus(
                        conn,
                        stage=stage,
                        market=None,
                        pass_only=False if markets_set else pass_only,
                        search=search,
                        limit=None,
                    )
                    settings = get_settings(conn)
                    enriched = enrich_sku_summaries(
                        conn, raw_items, settings, markets=markets_set or None
                    )
                    if pass_only:
                        enriched = [row for row in enriched if int(row.get('pass_channels') or 0) > 0]
                    bucket_counts = compute_bucket_counts(enriched)
                    if bucket in ('recommended', 'needs_sourcing', 'rejected'):
                        enriched = [row for row in enriched if row.get('result_bucket') == bucket]
                        if bucket == 'needs_sourcing':
                            enriched.sort(
                                key=lambda r: (
                                    0 if r.get('max_piece_price_cny') is not None else 1,
                                    -(r.get('max_piece_price_cny') if r.get('max_piece_price_cny') is not None else ((r.get('max_piece_price_range') or {}).get('w50') or -9999.0)),
                                    -int(r.get('id') or 0),
                                )
                            )
                    self._send_json(200, {
                        'items': enriched[:limit],
                        'counts': get_stage_counts(conn),
                        'bucket_counts': bucket_counts,
                        'settings': settings,
                    })
                    return

                m_sku = re.fullmatch(r'/api/skus/([^/]+)', path)
                if m_sku:
                    detail = get_sku_detail(conn, m_sku.group(1), markets=markets_set)
                    if detail is None:
                        self._send_json(404, {'error': 'SKU 不存在'})
                        return
                    self._send_json(200, detail)
                    return

                if path == '/api/settings':
                    self._send_json(200, get_settings(conn))
                    return

                if path == '/api/export':
                    fmt = ((qs.get('format') or ['csv'])[0] or 'csv').strip().lower()
                    stage = (qs.get('stage') or [''])[0].strip() or None
                    market = (qs.get('market') or [''])[0].strip() or None
                    markets_raw = (qs.get('markets') or [''])[0].strip()
                    markets_set = {m.strip().upper() for m in markets_raw.split(',') if m.strip()}
                    if market:
                        markets_set.add(market.upper())
                    search = (qs.get('search') or [''])[0].strip() or None
                    pass_only = (qs.get('pass_only') or [''])[0].strip().lower() in ('1', 'true', 'yes')
                    settings = get_settings(conn)
                    raw_rows = list_skus(conn, stage=stage, search=search, limit=None)
                    rows = enrich_sku_summaries(conn, raw_rows, settings, markets=markets_set or None)
                    if pass_only:
                        rows = [r for r in rows if int(r.get('pass_channels') or 0) > 0]
                    if fmt == 'md':
                        content = _build_md_export(rows, settings)
                        self._send_bytes(
                            200,
                            content.encode('utf-8'),
                            'text/markdown; charset=utf-8',
                            {'Content-Disposition': 'attachment; filename="sku-shortlist.md"'},
                        )
                        return
                    content = _build_csv_export(rows)
                    self._send_bytes(
                        200,
                        content.encode('utf-8'),
                        'text/csv; charset=utf-8',
                        {'Content-Disposition': 'attachment; filename="sku-shortlist.csv"'},
                    )
                    return
            finally:
                conn.close()

            self._send_json(404, {'error': f'未知路径：{path}'})
        except (ApifyError, BrowserIngestError) as exc:
            self._send_json(exc.status, {'error': str(exc)})
        except (ValueError, KeyError, InvalidOperation, json.JSONDecodeError) as exc:
            self._send_json(400, {'error': str(exc)})
        except Exception as exc:
            self._send_json(500, {'error': str(exc)})

    def do_PATCH(self) -> None:
        path = urlparse(self.path).path
        try:
            self._check_workbench_request(write=True)
            m_quote = re.fullmatch(r'/api/skus/([^/]+)/quotes/(\d+)', path)
            if m_quote:
                payload = self._read_json_body()
                conn = self._open_db()
                try:
                    conn.execute('BEGIN IMMEDIATE')
                    det = get_sku_detail(conn, m_quote.group(1))
                    if det is None:
                        self._send_json(404, {'error': 'SKU 不存在'})
                        return
                    sid = int(det['sku']['id'])
                    updated_q = update_quote_verification(conn, sid, int(m_quote.group(2)), payload, commit=False)
                    if updated_q is None:
                        self._send_json(404, {'error': '报价记录不存在'})
                        return
                    self._commit_scored_sku(conn, sid)
                finally:
                    conn.close()
                return
            m_sku = re.fullmatch(r'/api/skus/([^/]+)', path)
            if not m_sku:
                self._send_json(404, {'error': f'未知路径：{path}'})
                return
            payload = self._read_json_body()
            conn = self._open_db()
            try:
                with conn:
                    conn.execute('BEGIN IMMEDIATE')
                    updated = update_sku_fields(conn, m_sku.group(1), payload, commit=False)
                    sid = int(updated['id'])
                    score_sku(conn, sid, commit=False)
                    detail = get_sku_detail(conn, sid)
                self._send_json(200, detail)
            finally:
                conn.close()
        except QuoteSelectionChangedError as exc:
            self._send_json(409, {'error': str(exc)})
        except ApifyError as exc:
            self._send_json(exc.status, {'error': str(exc)})
        except (ValueError, KeyError, InvalidOperation, json.JSONDecodeError) as exc:
            self._send_json(400, {'error': str(exc)})
        except Exception as exc:
            self._send_json(500, {'error': str(exc)})

    def do_PUT(self) -> None:
        path = urlparse(self.path).path
        try:
            if path not in ('/api/settings', '/api/apify/config', '/api/llm/settings'):
                self._send_json(404, {'error': f'未知路径：{path}'})
                return
            self._check_workbench_request(write=True)
            payload = self._read_json_body()
            if path == '/api/llm/settings':
                patch = {key: payload[key] for key in ('base_url', 'model') if key in payload}
                if 'api_key' in payload:
                    patch['token'] = payload['api_key']
                self._send_json(200, _llm_settings_response(update_llm_config(patch)))
                return
            conn = self._open_db()
            try:
                if path == '/api/apify/config':
                    self._send_json(200, update_apify_config(conn, payload))
                    return
                patch = _sanitize_settings_patch(payload)
                updated = update_settings(conn, patch)
                rescore = rescore_all(conn)
                self._send_json(200, {'settings': updated, 'rescore': rescore})
            finally:
                conn.close()
        except ApifyError as exc:
            self._send_json(exc.status, {'error': str(exc)})
        except (ValueError, KeyError, InvalidOperation, json.JSONDecodeError) as exc:
            self._send_json(400, {'error': str(exc)})
        except Exception as exc:
            self._send_json(500, {'error': str(exc)})

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        try:
            self._check_workbench_request(write=False)
            m_sku = re.fullmatch(r'/api/skus/([^/]+)', path)
            if not m_sku:
                self._send_json(404, {'error': f'未知路径：{path}'})
                return
            conn = self._open_db()
            try:
                deleted = delete_sku(conn, m_sku.group(1))
                if not deleted:
                    self._send_json(404, {'error': 'SKU 不存在'})
                    return
                self._send_json(200, {'deleted': True, 'counts': get_stage_counts(conn)})
            finally:
                conn.close()
        except ApifyError as exc:
            self._send_json(exc.status, {'error': str(exc)})
        except Exception as exc:
            self._send_json(500, {'error': str(exc)})


    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            domestic = DOMESTIC_SOURCE_PATH.fullmatch(path)
            if path == BROWSER_PUSH_PATH:
                self._check_extension_request(write=True)
                conn = self._open_db()
                try:
                    authorization = self.headers.get('Authorization')
                    require_browser_token(conn, authorization)
                    result = ingest_browser_observation(conn, self._read_json_body(), authorization)
                    self._send_json(200, result)
                finally:
                    conn.close()
                return
            if path == DISCOVERY_INGEST_PATH:
                self._check_extension_request(write=True)
                conn = self._open_db()
                try:
                    authorization = self.headers.get('Authorization')
                    require_browser_token(conn, authorization)
                    result = _handle_discovery_ingest(conn, self._read_json_body(), authorization)
                    self._send_json(200, result)
                finally:
                    conn.close()
                return
            self._check_workbench_request(write=True)
            payload = self._read_json_body()
            if path == '/api/translate':
                self._send_json(200, _translation_response(payload))
                return
            if domestic and not domestic[2]:
                job = self.server.domestic_jobs.start(self.server.db_path, int(domestic[1]), payload.get('keyword'))
                self._send_json(202, job)
                return
            batch_match = BATCH_SOURCE_PATH.fullmatch(path)
            if batch_match and not batch_match[1]:
                raw_ids = payload.get('sku_ids')
                if 'sku_ids' in payload and not isinstance(raw_ids, list):
                    raise ValueError('sku_ids 须为商品 ID 数组')
                sku_ids = [int(x) for x in raw_ids] if raw_ids is not None else None
                raw_mkts = payload.get('markets')
                markets_list = [str(m).strip().upper() for m in raw_mkts if str(m).strip()] if isinstance(raw_mkts, list) else None
                job = self.server.batch_sourcing_jobs.start(
                    self.server.db_path,
                    sku_ids=sku_ids,
                    markets=markets_list,
                    limit=int(payload.get('limit') or 25),
                    only_missing_quotes=bool(payload.get('only_missing_quotes', True)),
                )
                self._send_json(202, job)
                return
            conn = self._open_db()
            try:
                if path == BROWSER_PAIRING_PATH:
                    action = payload.get('action')
                    if action not in ('reveal', 'rotate'):
                        raise BrowserIngestError('请选择显示或更换配对码。')
                    self._send_json(200, browser_pairing(conn, self.server.server_address[1], action))
                    return
                if path == '/api/reverse-lookup/estimate':
                    self._send_json(200, estimate_reverse_lookup(conn, payload))
                    return
                if path == '/api/reverse-lookup/search':
                    self._send_json(200, search_reverse_lookup(conn, payload))
                    return
                if path == '/api/apify/search':
                    auto_source = payload.get('auto_source') is True
                    source_limit = _validate_count(
                        payload.get('source_limit', payload.get('limit', DEFAULT_LIMIT)), '自动寻源条数', 1,
                    ) if auto_source else None
                    result = apify_search(
                        conn,
                        market=payload.get('market', ''),
                        platform=payload.get('platform', ''),
                        keyword=payload.get('keyword', ''),
                        **{key: payload[key] for key in ('limit', 'refresh') if key in payload},
                    )
                    if auto_source and result['sku_ids']:
                        try:
                            result['sourcing_job'] = self.server.batch_sourcing_jobs.start(
                                self.server.db_path, sku_ids=result['sku_ids'],
                                markets=[payload['market'].strip().upper()], limit=source_limit, only_missing_quotes=True,
                            )
                        except DomesticSourcingError as exc:
                            result['sourcing_warning'] = str(exc)
                    self._send_json(200, result)
                    return

                if path == '/api/skus':
                    conn.execute('BEGIN IMMEDIATE')
                    name = payload.get('name_zh', payload.get('name'))
                    if not isinstance(name, str) or not name.strip():
                        raise ValueError('商品名称不能为空')
                    for key in ('notes', 'category'):
                        if key in payload and not isinstance(payload[key], str):
                            raise ValueError(f'{key} 须为文本')
                    name_zh = name.strip()
                    slug = _make_slug(payload.get('slug'), f'manual:{name_zh}:{datetime.now(timezone.utc).isoformat()}')
                    sid = upsert_sku(conn, {
                        'slug': slug,
                        'name_zh': name_zh,
                        'name_en': payload.get('name_en'),
                        'category': payload.get('category') or 'general',
                        'stage': payload.get('stage') or 'inbox',
                        'source_channel': 'manual',
                        'weight_g': payload.get('weight_g'),
                        'dimensions_cm': payload.get('dimensions_cm'),
                        'pieces_per_selling_unit': payload.get('pieces_per_selling_unit', 1),
                        'selling_units_per_order': payload.get('selling_units_per_order', 1),
                        'batch_sets': payload.get('batch_sets'),
                        'has_battery': bool(payload.get('has_battery')),
                        'is_liquid_or_paste': bool(payload.get('is_liquid_or_paste')),
                        'is_magnetic': bool(payload.get('is_magnetic')),
                        'fragile': bool(payload.get('fragile')),
                        'regulated_category': payload.get('regulated_category') or None,
                        'spec_material': payload.get('spec_material') or None,
                        'spec_structure': payload.get('spec_structure') or None,
                        'spec_size': payload.get('spec_size') or None,
                        'image_url': payload.get('image_url') or None,
                        'notes': payload.get('notes') or '',
                    }, commit=False)
                    if payload.get('supplier_price_cny') not in (None, ''):
                        raw_bf = payload.get('batch_freight_cny')
                        upsert_supplier_quote(conn, sid, {
                            'platform': payload.get('supplier_platform') or '1688',
                            'supplier_name': payload.get('supplier_name') or '手工录入',
                            'url': payload.get('supplier_url') or None,
                            'piece_price_cny': str(payload['supplier_price_cny']),
                            'moq_pieces': payload.get('moq_pieces'),
                            'province': payload.get('supplier_province') or None,
                            'batch_freight_cny': None if raw_bf in (None, '') else raw_bf,
                            'freight_status': payload.get('freight_status') or None,
                            'freight_quantity': payload.get('freight_quantity'),
                            'freight_warehouse_id': payload.get('freight_warehouse_id') or None,
                            'is_selected': True,
                        }, commit=False)
                    if payload.get('market') and payload.get('platform') and payload.get('retail_price_local') not in (None, ''):
                        m_code = str(payload['market']).strip().upper()
                        p_code = str(payload['platform']).strip().lower()
                        price_conf = str(payload.get('price_confidence') or 'unverified_listing').strip()
                        retail_url = str(payload.get('retail_url') or '').strip()
                        retail_url = _validate_manual_listing_url(retail_url, p_code, m_code, price_conf)
                        price_local_str = str(payload['retail_price_local']).strip()
                        variant_init = str(payload.get('variant') or payload.get('unit_spec') or '').strip()
                        if price_conf == 'verified_variant' and not variant_init:
                            raise ValueError('确认变体售价时必须提供变体标识')
                        upsert_market_listing(conn, sid, {
                            'market': m_code,
                            'platform': p_code,
                            'external_key': _build_manual_listing_key(
                                conn, sid, p_code, m_code, retail_url, variant_init,
                            ),
                            'currency': payload.get('currency') or SUPPORTED_OVERSEAS_MARKETS[m_code],
                            'price_local': price_local_str,
                            'price_confidence': price_conf,
                            'monthly_sales': payload.get('monthly_sales'),
                            'sales_window_end': payload.get('sales_window_end') or payload.get('sales_as_of') or None,
                            'url': retail_url or None,
                            'raw': {'variant': variant_init} if variant_init else None,
                            'source': 'manual',
                            'is_primary': True,
                        }, commit=False)
                    self._commit_scored_sku(conn, sid, 201)
                    return

                m_quote = re.fullmatch(r'/api/skus/([^/]+)/quotes', path)
                if m_quote:
                    conn.execute('BEGIN IMMEDIATE')
                    det = get_sku_detail(conn, m_quote.group(1))
                    if det is None:
                        self._send_json(404, {'error': 'SKU 不存在'})
                        return
                    sid = int(det['sku']['id'])
                    if payload.get('select_quote_id') is not None:
                        ok = select_supplier_quote(conn, sid, int(payload['select_quote_id']), commit=False)
                        if not ok:
                            self._send_json(404, {'error': '报价记录不存在'})
                            return
                    else:
                        if payload.get('piece_price_cny') in (None, ''):
                            raise ValueError('缺少国内进货单价 piece_price_cny')
                        raw_bf = payload.get('batch_freight_cny')
                        quote_payload: dict[str, Any] = {
                            'platform': payload.get('platform') or '1688',
                            'supplier_name': payload.get('supplier_name') or '手工录入',
                            'url': payload.get('url') or None,
                            'piece_price_cny': str(payload['piece_price_cny']),
                            'moq_pieces': payload.get('moq_pieces'),
                            'province': payload.get('province') or None,
                            'batch_freight_cny': None if raw_bf in (None, '') else raw_bf,
                            'freight_status': payload.get('freight_status') or None,
                            'freight_quantity': payload.get('freight_quantity'),
                            'freight_warehouse_id': payload.get('freight_warehouse_id') or None,
                            'freight_destination_text': payload.get('freight_destination_text') or None,
                            'spec_verified_status': payload.get('spec_verified_status') or None,
                            'spec_verified_note': payload.get('spec_verified_note') or None,
                            'market_listing_id': payload.get('market_listing_id'),
                            'observation_id': payload.get('observation_id'),
                            'listing_id': payload.get('listing_id'),
                            'market': payload.get('market'),
                            'target_market': payload.get('target_market'),
                            'listing_market': payload.get('listing_market'),
                            'target_platform': payload.get('target_platform'),
                            'listing_platform': payload.get('listing_platform'),
                            'observation_platform': payload.get('observation_platform'),
                            'notes': payload.get('notes') or None,
                        }
                        for w_key in (
                            'packed_weight_g', 'weight_g', 'package_dimensions_cm',
                            'dimensions_cm', 'weight_status', 'weight_verified_note', 'confirm_weight_change',
                        ):
                            if w_key in payload:
                                quote_payload[w_key] = payload.get(w_key)
                        qid = upsert_supplier_quote(conn, sid, quote_payload, commit=False)
                        if payload.get('is_selected'):
                            select_supplier_quote(conn, sid, qid, commit=False)
                    self._commit_scored_sku(conn, sid)
                    return

                m_list = re.fullmatch(r'/api/skus/([^/]+)/listings', path)
                if m_list:
                    conn.execute('BEGIN IMMEDIATE')
                    det = get_sku_detail(conn, m_list.group(1))
                    if det is None:
                        self._send_json(404, {'error': 'SKU 不存在'})
                        return
                    sid = int(det['sku']['id'])
                    if not payload.get('market') or not payload.get('platform'):
                        raise ValueError('缺少站点 market 或平台 platform')
                    m_code = str(payload['market']).strip().upper()
                    p_code = str(payload['platform']).strip().lower()
                    is_primary = bool(payload.get('is_primary', True))
                    price_conf = str(payload.get('price_confidence') or 'unverified_listing').strip()
                    url_text = str(payload.get('url') or '').strip()
                    variant_text = str(payload.get('variant') or payload.get('unit_spec') or '').strip()
                    if p_code not in ('shopee', 'tiktok'):
                        raise ValueError(f'不支持的海外平台：{p_code}（仅支持 shopee / tiktok）')
                    if m_code not in SUPPORTED_OVERSEAS_MARKETS:
                        raise ValueError(f'不支持的海外站点：{m_code}（仅支持 {", ".join(sorted(SUPPORTED_OVERSEAS_MARKETS))}）')
                    expected_cur = SUPPORTED_OVERSEAS_MARKETS[m_code]
                    reported_cur = str(payload.get('currency') or '').strip().upper()
                    if reported_cur and reported_cur != expected_cur:
                        raise ValueError(f'所填币种 {reported_cur} 与站点 {m_code} ({expected_cur}) 不一致')
                    if price_conf == 'verified_variant':
                        if not variant_text:
                            raise ValueError(
                                '标记为实测同规格变体价(verified_variant)必须同时提供有效的商品链接 url 与目标变体标识 variant'
                            )
                        url_text = _validate_manual_listing_url(url_text, p_code, m_code, price_conf)
                    elif url_text:
                        url_text = _validate_manual_listing_url(url_text, p_code, m_code, price_conf)
                    price_local_val = (
                        str(payload['price_local']).strip()
                        if payload.get('price_local') not in (None, '')
                        else None
                    )
                    raw_obj = dict(payload.get('raw')) if isinstance(payload.get('raw'), dict) else {}
                    if variant_text:
                        raw_obj['variant'] = variant_text
                    if 'notes' in payload:
                        notes = payload['notes']
                        if notes is not None and not isinstance(notes, str):
                            raise ValueError('挂牌备注须为文本')
                        raw_obj['notes'] = (notes or '').strip()
                    raw_src = str(payload.get('source') or '').strip().lower()
                    if raw_src and raw_src != 'manual':
                        raise ValueError('手工核价接口仅支持 source=manual，禁止伪造采集/导入来源')
                    ext_key = str(payload.get('external_key') or '').strip()
                    if ext_key:
                        if not (ext_key.startswith('manual:') and len(ext_key) > 7):
                            raise ValueError(
                                '人工核价不可沿用采集/导入记录键覆盖原行，请留空 external_key 由系统生成独立 manual: 记录'
                            )
                        existing_l = conn.execute(
                            'SELECT source FROM market_listings WHERE sku_id=? AND market=? AND platform=? AND external_key=?',
                            (sid, m_code, p_code, ext_key),
                        ).fetchone()
                        if existing_l is not None and str(existing_l['source'] or '').strip().lower() != 'manual':
                            raise ValueError('人工核价不可覆盖原始采集/导入观测行')
                    else:
                        ext_key = _build_manual_listing_key(
                            conn, sid,
                            p_code,
                            m_code,
                            url_text,
                            variant_text,
                        )
                    listing_data = {
                        'market': m_code,
                        'platform': p_code,
                        'external_key': ext_key,
                        'currency': payload.get('currency') or MARKET_CURRENCIES.get(m_code),
                        'title': payload.get('title') or det['sku']['name_zh'],
                        'url': url_text or None,
                        'price_local': price_local_val,
                        'price_confidence': price_conf,
                        'monthly_sales': payload.get('monthly_sales'),
                        'sales_raw': payload.get('sales_raw') or None,
                        'sales_window_end': payload.get('sales_window_end') or payload.get('sales_as_of') or None,
                        'source': 'manual',
                        'is_primary': is_primary,
                        'raw': raw_obj or None,
                    }
                    if is_primary:
                        conn.execute(
                            'UPDATE market_listings SET is_primary = 0 WHERE sku_id=? AND market=? AND platform=? AND is_primary = 1',
                            (sid, m_code, p_code),
                        )
                    upsert_market_listing(conn, sid, listing_data, commit=False)
                    self._commit_scored_sku(conn, sid)
                    return

                if path == '/api/simulate':
                    sim = evaluate_single_simulation(payload, get_settings(conn))
                    self._send_json(200, sim)
                    return

                if path == '/api/import':
                    filename = Path(str(payload.get('filename') or 'upload.csv')).name
                    content_b64 = payload.get('content_base64')
                    content = payload.get('content')
                    raw_bytes: bytes | None = None
                    if isinstance(content_b64, str) and content_b64.strip():
                        raw_bytes = base64.b64decode(content_b64)
                    elif isinstance(content, str) and content.strip():
                        raw_bytes = content.encode('utf-8')
                    if not raw_bytes:
                        raise ValueError('导入文件内容不能为空')
                    suffix = Path(filename).suffix.lower()
                    if suffix not in ('.csv', '.tsv', '.json'):
                        raise ValueError('仅支持 .csv / .tsv / .json 文件')
                    ts = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
                    safe_name = re.sub(r'[^a-zA-Z0-9._-]+', '_', filename)
                    imports_dir = data_path('imports')
                    imports_dir.mkdir(parents=True, exist_ok=True)
                    saved = imports_dir / f'{ts}-{safe_name}'
                    saved.write_bytes(raw_bytes)
                    summary = import_file(
                        conn,
                        saved,
                        default_market=payload.get('default_market') or None,
                        default_platform=payload.get('default_platform') or None,
                        source_label=payload.get('source') or 'web_import',
                        rescore=True,
                    )
                    resp: dict[str, Any] = {'summary': summary, 'counts': get_stage_counts(conn)}
                    if payload.get('auto_source') is True and summary['sku_ids']:
                        try:
                            resp['sourcing_job'] = self.server.batch_sourcing_jobs.start(
                                self.server.db_path,
                                sku_ids=summary['sku_ids'],
                                limit=int(payload.get('source_limit') or 25),
                                only_missing_quotes=True,
                            )
                        except DomesticSourcingError as exc:
                            resp['sourcing_warning'] = str(exc)
                    self._send_json(200, resp)
                    return

                if path == '/api/reset-data':
                    if payload.get('confirm') is not True:
                        raise ValueError('清空测试数据必须传入 {"confirm": true}')
                    removed = clear_all_sku_data(conn)
                    self._send_json(200, {'cleared_skus': removed, 'counts': get_stage_counts(conn)})
                    return
            finally:
                conn.close()

            self._send_json(404, {'error': f'未知路径：{path}'})
        except (ApifyError, BrowserIngestError, DomesticSourcingError) as exc:
            self._send_json(exc.status, {'error': str(exc)})
        except (ValueError, KeyError, InvalidOperation, json.JSONDecodeError) as exc:
            self._send_json(400, {'error': str(exc)})
        except Exception as exc:
            self._send_json(500, {'error': str(exc)})


def create_server(host: str = '127.0.0.1', port: int = 8765, db_path: str | Path | None = None) -> WorkbenchHTTPServer:
    """Create a localhost-only threaded HTTP workbench server."""
    if host not in ALLOWED_HOSTS:
        raise ValueError(f'出于安全原因仅允许绑定本机地址 ({ALLOWED_HOSTS})，拒绝：{host}')
    resolved_db = Path(db_path).resolve() if db_path else None
    init_db(resolved_db).close()
    return WorkbenchHTTPServer((host, int(port)), db_path=resolved_db)


def serve_workbench(port: int = 8765, *, open_browser: bool = True, db_path: str | Path | None = None) -> None:
    """Start the local workbench server until interrupted with Ctrl+C."""
    srv = create_server(host='127.0.0.1', port=port, db_path=db_path)
    actual_port = srv.server_address[1]
    url = f'http://127.0.0.1:{actual_port}/'
    print(f'SKU 选品利润工作台已启动：{url} （仅本机可访问，按 Ctrl+C 停止）', flush=True)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\n工作台已安全停止。')
    finally:
        srv.server_close()

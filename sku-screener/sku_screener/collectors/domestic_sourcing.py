"""Search domestic suppliers and add usable quotes to a workbench SKU."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import unicodedata
from contextlib import closing
from decimal import Decimal, ROUND_CEILING
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from ..db import get_settings, init_db, upsert_supplier_quote
from ..diagnostics import record_event
from ..paths import get_db_path
from ..rates import calculate_trial_cash, load_rate_cards, select_transit_warehouse
from ..scoring import score_sku
from ..spec_match import build_sku_spec_profile, evaluate_quote_match
from .supplier_aggregator import _parse_pack_ints, search_all_suppliers

CHANNELS = ('baidu_b2b', 'yiwugo')
SINGLE_UNITS = frozenset((
    '件', '个', '只', '把', '支', '条', '片', '张', '双', '对', '枚', '台', '本',
    '瓶', '根', '块', '卷', '副', '贴', '罐', '排', '卡',
))
PACK_UNITS = frozenset(('套', '包', '盒', '组', '袋'))
PACK_PHRASE = re.compile(r'(?:\d+|[一二两三四五六七八九十]+)\s*(?:件套|件装|套件|个装|把装|支装|片装|合[一1]|pcs?\b)', re.I)
BAIT_TEXT = re.compile(r'定金|引流|专拍|补差价|起售价|起步价|仅配件|仅包装')
CJK_RE = re.compile(r'[\u3400-\u9fff]')
PURE_CJK_RE = re.compile(r'^[\u3400-\u9fff]+$')
COMPOUND_PREFIXES = (
    '不锈钢', '铝合金', '锌合金', '太空铝', '免打孔', '可折叠', '可裁剪', '可伸缩',
    '防蟑螂', '防反味', '水龙头', '卫生间', '深水封',
    '全铜', '纯铜', '精铜', '黄铜', '铜芯', '硅胶', '橡胶', '碳钢', '金属', '塑料',
    '亚克力', '陶瓷', '玻璃', '实木', '竹制', '尼龙', '涤纶',
    '弹跳', '按压', '重力', '翻板', '磁吸', '吸盘',
    '加厚', '自粘', '背胶', '折叠', '便携',
    '防水', '防滑', '防臭', '防虫', '隔音', '防风', '防尘', '厨房', '浴室',
    '卧室', '桌面', '桌边', '门底', '门缝', '书包', '家用', '通用', '重型',
)
MAX_OFFERS = 12
MAX_RUNNING_JOBS = 2
MAX_RETAINED_JOBS = 24


class DomesticSourcingError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _clean_keyword(value: Any) -> str:
    if not isinstance(value, str):
        raise DomesticSourcingError('采购关键词须为文本。')
    keyword = ' '.join(unicodedata.normalize('NFKC', value).split())
    if not 1 <= len(keyword) <= 120:
        raise DomesticSourcingError('请填写 1 至 120 字的采购关键词。')
    terms = re.split(r'[\s,，、/；;+]+', PACK_PHRASE.sub(' ', keyword.casefold()))
    if not any(any(char.isalnum() for char in term) for term in terms):
        raise DomesticSourcingError('采购关键词须包含商品名称。')
    return keyword


def _safe_url(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parts = urlsplit(value.strip())
        if parts.scheme in ('http', 'https') and parts.hostname and not (parts.username or parts.password):
            return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ''))
    except ValueError:
        return None
    return None


def _term_matches(term: str, description: str) -> bool:
    if term in description:
        return True
    if len(term) < 5 or not PURE_CJK_RE.match(term):
        return False
    parts: list[str] = []
    rest = term
    while len(rest) >= 4:
        matched = next((p for p in COMPOUND_PREFIXES if rest.startswith(p) and len(rest) - len(p) >= 2), None)
        if not matched:
            break
        parts.append(matched)
        rest = rest[len(matched):]
    if not parts or len(rest) < 2:
        return False
    parts.append(rest)
    return all(part in description for part in parts)


def _candidate_quotes(
    report: dict[str, Any], keyword: str, sku: sqlite3.Row, settings: dict[str, Any], cards: dict[str, Any],
    stats: dict[str, int] | None = None,
    target_profile: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    def bump(key: str) -> None:
        if stats is not None:
            stats[key] = stats.get(key, 0) + 1

    profile = target_profile if target_profile is not None else build_sku_spec_profile(sku, (), keyword)
    terms = [
        term for term in re.split(r'[\s,，、/；;+]+', PACK_PHRASE.sub(' ', keyword.casefold()))
        if any(char.isalnum() for char in term)
    ]
    expected_packs = _parse_pack_ints(keyword)
    if len(expected_packs) > 1:
        return []
    pieces_per_unit = int(sku['pieces_per_selling_unit'])
    expected_pack = expected_packs[0] if expected_packs else pieces_per_unit
    if pieces_per_unit > 1 and pieces_per_unit != expected_pack:
        return []
    trial_pieces = int(sku['batch_sets'] or settings['batch_sets']) * pieces_per_unit
    max_cash = Decimal(str(settings['max_trial_cash_cny']))
    weight = Decimal(str(sku['weight_g'] or 0))
    quotes = []

    for offer in report['all_credible_offers']:
        platform = offer.get('platform')
        if platform not in CHANNELS or not offer.get('fixed_quote') or offer.get('suspect_bait_or_accessory'):
            bump('non_fixed_or_bait')
            continue
        title = str(offer.get('title') or '').strip()
        attrs = offer.get('attributes') if isinstance(offer.get('attributes'), dict) else None
        attr_text = ' '.join(f'{k}:{v}' for k, v in attrs.items()) if attrs else ''
        description = unicodedata.normalize('NFKC', f"{title} {offer.get('variant') or ''} {attr_text}").casefold()
        if not title or not all(_term_matches(term, description) for term in terms) or BAIT_TEXT.search(description):
            bump('title_mismatch')
            continue
        spec_match = evaluate_quote_match(
            profile,
            f"{title} {offer.get('variant') or ''}",
            quote_attrs=attrs,
            quote_supplier=str(offer.get('shop_name') or ''),
        )
        if spec_match['status'] == 'mismatch':
            bump('material_or_spec_mismatch')
            continue
        pack_counts = _parse_pack_ints(description)
        unit = str(offer.get('unit') or '').strip()
        if expected_pack > 1:
            # A piece price for a title saying "set" can be the cost of just one component.
            if pack_counts != [expected_pack] or unit not in PACK_UNITS:
                bump('unit_or_pack')
                continue
        elif any(count != 1 for count in pack_counts) or unit not in SINGLE_UNITS:
            bump('unit_or_pack')
            continue
        raw_price = str(offer.get('price_cny') or '').strip()
        raw_moq = str(offer.get('moq') or '').strip()
        if not re.fullmatch(r'\d{1,6}(?:\.\d{1,4})?', raw_price) or not re.fullmatch(r'[0-9]{1,8}', raw_moq):
            bump('invalid_price_or_moq')
            continue
        price = Decimal(raw_price)
        moq = int(raw_moq) * pieces_per_unit
        if price <= 0 or moq <= 0:
            bump('invalid_price_or_moq')
            continue
        if pieces_per_unit > 1:
            price = (price / pieces_per_unit).quantize(Decimal('0.0001'), rounding=ROUND_CEILING)
        required_pieces = max(trial_pieces, moq)
        goods_cost = price * required_pieces
        if goods_cost > max_cash:
            bump('over_budget')
            continue
        province = str(offer.get('supplier_province') or '').strip()[:40] or None
        freight = None
        if weight.is_finite() and weight > 0:
            freight = select_transit_warehouse(
                cards, supplier_platform=platform, supplier_province=province,
                batch_weight_kg=weight * required_pieces / 1000,
            )['batch_domestic_freight_cny']
        _, trial_cash = calculate_trial_cash(goods_cost, freight if freight is not None else Decimal('0'))
        if trial_cash > max_cash:
            bump('over_budget')
            continue
        url = _safe_url(offer.get('url'))
        offer_id = str(offer.get('offer_id') or '').strip()
        if not url or not offer_id or len(offer_id) > 2048:
            bump('missing_link')
            continue
        quotes.append({
            'platform': platform, 'offer_id': offer_id, 'external_key': f'domestic:{offer_id}',
            'supplier_name': str(offer.get('shop_name') or title)[:180], 'title': title[:180], 'url': url,
            'image_url': _safe_url(offer.get('image_url')),
            'variant': str(offer.get('variant') or '').strip()[:120] or None,
            'attributes': attrs,
            'spec_match_status': spec_match['status'],
            'piece_price_cny': format(price, 'f'), 'moq_pieces': moq, 'province': province,
            'trial_cash_cny': format(trial_cash, 'f'),
            'includes_estimated_freight': freight is not None,
        })
    return sorted(
        quotes,
        key=lambda q: (
            0 if q.get('spec_match_status') == 'matched' else 1,
            Decimal(q['trial_cash_cny']),
            q['moq_pieces'],
            Decimal(q['piece_price_cny']),
        ),
    )


def _is_collected_quote(row: sqlite3.Row) -> bool:
    try:
        raw = json.loads(row['raw_json'] or '{}')
    except ValueError:
        return False
    return isinstance(raw, dict) and raw.get('source') == 'domestic_sourcing'


def _source_into_db(db_path: Path, sku_id: int, keyword: str) -> dict[str, Any]:
    with closing(init_db(db_path)) as pre_conn:
        pre_sku = pre_conn.execute('SELECT * FROM skus WHERE id = ?', (sku_id,)).fetchone()
        if pre_sku is None:
            raise DomesticSourcingError('该 SKU 已删除。', 404)
    report = search_all_suppliers(
        keyword, include_1688=False, strict_quotes=True, limit_per_platform=20, enrich_yiwugo_top=4,
    )
    channels = [
        {'platform': entry['platform'], 'status': entry['status'], 'offers': entry['offers_captured']}
        for entry in report['channel_status'] if entry['platform'] in CHANNELS
    ]
    if channels and all(entry['status'] == 'error' for entry in channels):
        raise DomesticSourcingError('百度爱采购和义乌购目前均无法访问，请稍后重试。', 502)

    cards = load_rate_cards()
    candidates: list[dict[str, Any]] = []
    imported = 0
    score = None
    filter_stats: dict[str, int] = {}
    target_profile: dict[str, Any] = {}
    with closing(init_db(db_path)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        sku = conn.execute('SELECT * FROM skus WHERE id = ?', (sku_id,)).fetchone()
        if sku is None:
            raise DomesticSourcingError('该 SKU 已删除。', 404)
        listings = conn.execute('SELECT * FROM market_listings WHERE sku_id = ?', (sku_id,)).fetchall()
        target_profile = build_sku_spec_profile(sku, listings, keyword)
        quotes = _candidate_quotes(
            report, keyword, sku, get_settings(conn), cards,
            stats=filter_stats, target_profile=target_profile,
        )
        existing = conn.execute(
            'SELECT * FROM supplier_quotes WHERE sku_id = ? ORDER BY is_selected DESC', (sku_id,),
        ).fetchall()
        seen: set[str] = set()
        for quote in quotes:
            if quote['url'] in seen:
                continue
            if len(candidates) >= MAX_OFFERS:
                break
            seen.add(quote['url'])
            match = next((row for row in existing if (
                _safe_url(row['url']) == quote['url'] or (
                    row['platform'] == quote['platform']
                    and row['external_key'] in (quote['external_key'], quote['offer_id'])
                )
            )), None)
            preserve = match is not None and (
                match['platform'] != quote['platform'] or match['is_selected'] or not _is_collected_quote(match)
            )
            if preserve:
                quote_id = match['id']
            else:
                if match is not None:
                    quote['external_key'] = match['external_key']
                raw_payload: dict[str, Any] = {
                    'source': 'domestic_sourcing',
                    'title': quote['title'],
                    'keyword': keyword,
                }
                if quote.get('variant'):
                    raw_payload['variant'] = quote['variant']
                if quote.get('attributes'):
                    raw_payload['attributes'] = quote['attributes']
                quote_id = upsert_supplier_quote(conn, sku_id, {
                    **quote, 'raw': raw_payload,
                    'observed_at': report.get('captured_at'),
                }, commit=False)
                imported += 1
            candidates.append({**quote, 'quote_id': quote_id, 'kept_existing': preserve})
        if imported:
            score = score_sku(conn, sku_id, rate_cards=cards, commit=False)
    hint = _empty_result_hint(keyword, channels, report, filter_stats, target_profile) if not imported and not candidates else None
    spec_warning = (
        '当前商品未确认材质，建议先核对原商品图并填写材质/结构，避免抓到低价替代材质。'
        if not target_profile.get('materials') else None
    )
    return {
        'imported': imported,
        'candidates': candidates,
        'channels': channels,
        'score': score,
        'hint': hint,
        'spec_warning': spec_warning,
    }


def _empty_result_hint(
    keyword: str, channels: list[dict[str, Any]], report: dict[str, Any], stats: dict[str, int],
    target_profile: dict[str, Any] | None = None,
) -> str:
    raw_total = sum(int(entry.get('offers') or 0) for entry in channels)
    if raw_total == 0:
        if not CJK_RE.search(keyword):
            return '未搜到商品：当前关键词不含中文，百度爱采购与义乌购需使用简短中文词（请先点“从海外标题生成关键词”或手动输入中文）。'
        return '百度爱采购与义乌购均未返回匹配商品，请缩短或更换中文关键词。'
    summary = report.get('summary') or {}
    reasons: list[str] = []
    agg_filtered = int(summary.get('filtered_out_offers') or 0)
    if agg_filtered or stats.get('non_fixed_or_bait'):
        reasons.append(f"非固定一口价/多变体 {agg_filtered + stats.get('non_fixed_or_bait', 0)} 条")
    if stats.get('material_or_spec_mismatch'):
        labels = (target_profile or {}).get('material_labels') or (target_profile or {}).get('structure_labels') or []
        target_desc = f"（目标：{'/'.join(labels)}）" if labels else ''
        reasons.append(f"材质/结构不符{target_desc} {stats['material_or_spec_mismatch']} 条")
    if stats.get('title_mismatch'):
        reasons.append(f"标题词未全命中 {stats['title_mismatch']} 条")
    if stats.get('unit_or_pack'):
        reasons.append(f"单位/件数不符(如按米计价) {stats['unit_or_pack']} 条")
    if stats.get('over_budget'):
        reasons.append(f"超首批资金上限 {stats['over_budget']} 条")
    detail = f"（{'；'.join(reasons)}）" if reasons else ''
    return f'已抓取 {raw_total} 条原始报价，但全部未通过严格同规格/一口价过滤{detail}；建议在关键词中加入准确材质与结构词重试，或点 1688 原图搜同款并用浏览器扩展核价。'


class DomesticSourcingJobs:
    """Bounded background searches kept in memory for a single workbench server."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}

    def start(self, db_path: str | Path | None, sku_id: int, keyword: str | None = None) -> dict[str, Any]:
        target = Path(db_path).resolve() if db_path else get_db_path()
        with closing(init_db(target)) as conn:
            sku = conn.execute('SELECT name_zh FROM skus WHERE id = ?', (sku_id,)).fetchone()
            if sku is None:
                raise DomesticSourcingError('未找到该 SKU。', 404)
            keyword = _clean_keyword(sku['name_zh'] if keyword is None else keyword)
        with self._lock:
            running = [job for job in self._jobs.values() if job['status'] == 'running']
            for job in running:
                if job['sku_id'] == sku_id:
                    return dict(job)
            if len(running) >= MAX_RUNNING_JOBS:
                raise DomesticSourcingError('已有国内寻源任务在运行，请稍后重试。', 429)
            if len(self._jobs) >= MAX_RETAINED_JOBS:
                oldest = next(key for key, value in self._jobs.items() if value['status'] != 'running')
                del self._jobs[oldest]
            job_id = uuid4().hex
            job = {'job_id': job_id, 'sku_id': sku_id, 'keyword': keyword, 'status': 'running'}
            self._jobs[job_id] = job
            threading.Thread(target=self._run, args=(target, sku_id, keyword, job_id), daemon=True).start()
            return dict(job)

    def status(self, sku_id: int, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job is not None and job['sku_id'] == sku_id else None

    def _run(self, path: Path, sku_id: int, keyword: str, job_id: str) -> None:
        try:
            outcome = {'status': 'completed', 'result': _source_into_db(path, sku_id, keyword)}
        except DomesticSourcingError as exc:
            outcome = {'status': 'failed', 'error': str(exc)}
        except Exception as exc:
            record_event(
                stage='domestic_sourcing',
                platform='aggregator',
                action=f'sku_{sku_id}',
                status='error',
                keyword=keyword,
                error_type=type(exc).__name__,
                reason=str(exc)[:300],
            )
            outcome = {'status': 'failed', 'error': '国内寻源或报价入库失败，请稍后重试。'}
        with self._lock:
            self._jobs[job_id].update(outcome)

"""SQLite WAL persistence layer for the long-term SKU profit workbench."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from .paths import get_db_path
from .spec_match import build_sku_spec_profile, evaluate_quote_match, parse_quote_metadata

SCHEMA_VERSION = 12
SALES_CALENDAR_TZ = timezone(timedelta(hours=8))

VALID_STAGES = ('inbox', 'sourcing', 'verifying', 'shortlist', 'sampling', 'rejected')
VALID_DISCOVERY_SOURCE_TYPES = (
    'amazon_us_movers', 'amazon_jp_movers', 'shopee_my_list', 'shopee_sg_list',
    'tiktok_my_video', 'tiktok_sg_video', 'manual_1688',
)
VALID_DISCOVERY_CATEGORIES = ('home_cleaning', 'pet_supplies')
VALID_DISCOVERY_FILTER_STATUSES = ('pending', 'passed', 'rejected', 'bundle_only')
VALID_DISCOVERY_STATUSES = ('new', 'filtered', 'evaluated', 'shortlisted', 'promoted', 'archived')
VALID_DISCOVERY_VERDICTS = ('top_pick', 'watch', 'reject')
VALID_FREIGHT_STATUSES = ('estimated', 'starting_from', 'confirmed')
VALID_FREIGHT_WAREHOUSES = ('yiwu', 'dongguan')
VALID_SPEC_VERIFIED_STATUSES = ('unverified', 'confirmed_same', 'mismatch')
VALID_WEIGHT_STATUSES = ('estimated', 'confirmed')
FREIGHT_STARTING_RE = re.compile(
    r'(?:运费|快递|邮费)\s*(?:[:：]\s*)?(?:[¥￥]?\s*\d+(?:\.\d+)?\s*元?\s*)?'
    r'起(?!\s*(?:订|购|售|批|拿|包邮|免运费|免邮费))'
    r'|(?<![\d.满])(?:[¥￥]\s*\d+(?:\.\d+)?\s*元?|\d+(?:\.\d+)?\s*元)'
    r'\s*起(?!\s*(?:订|购|售|批|拿|包邮|免运费|免邮费))'
)


DEFAULT_SETTINGS: dict[str, Any] = {
    'target_net_margin': '0.10',
    'min_profit_cny': '3.00',
    'max_trial_cash_cny': '5000.00',
    'strict_capital_gate': False,
    'batch_sets': 15,
    'min_monthly_sales': 30,
    'max_monthly_sales': 1500,
    'min_cumulative_sales': 300,
    'sales_freshness_days': 30,
    'price_freshness_days': 30,
    'min_weight_g': 30,
    'max_weight_g': 300,
    'markets': ['SG', 'MY', 'PH', 'TH', 'VN'],
    'platforms': ['shopee', 'tiktok'],
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS workbench_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS skus (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT UNIQUE NOT NULL,
    name_zh TEXT NOT NULL,
    name_en TEXT,
    category TEXT NOT NULL DEFAULT 'general',
    stage TEXT NOT NULL DEFAULT 'inbox',
    source_channel TEXT NOT NULL DEFAULT 'manual',
    weight_g REAL,
    weight_status TEXT NOT NULL DEFAULT 'estimated',
    weight_verified_note TEXT,
    weight_verified_at TEXT,
    weight_verified_quote_id INTEGER,
    weight_verified_fingerprint TEXT,
    dimensions_json TEXT,
    pieces_per_selling_unit INTEGER NOT NULL DEFAULT 1,
    selling_units_per_order INTEGER NOT NULL DEFAULT 1,
    batch_sets INTEGER,
    has_battery INTEGER NOT NULL DEFAULT 0,
    is_liquid_or_paste INTEGER NOT NULL DEFAULT 0,
    is_magnetic INTEGER NOT NULL DEFAULT 0,
    fragile INTEGER NOT NULL DEFAULT 0,
    regulated_category TEXT,
    spec_material TEXT,
    spec_structure TEXT,
    spec_size TEXT,
    image_url TEXT,
    notes TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    best_market TEXT,
    best_platform TEXT,
    best_profit_cny REAL,
    best_net_margin REAL,
    best_verdict TEXT,
    best_score REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS market_listings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku_id INTEGER NOT NULL REFERENCES skus(id) ON DELETE CASCADE,
    market TEXT NOT NULL,
    platform TEXT NOT NULL,
    external_key TEXT NOT NULL,
    title TEXT,
    url TEXT,
    image_url TEXT,
    currency TEXT,
    price_local TEXT,
    price_confidence TEXT NOT NULL DEFAULT 'unverified_listing',
    monthly_sales INTEGER,
    sales_raw TEXT,
    sales_period TEXT,
    rating REAL,
    shop_name TEXT,
    source TEXT NOT NULL DEFAULT 'manual',
    is_primary INTEGER NOT NULL DEFAULT 0,
    observed_at TEXT NOT NULL,
    price_observed_at TEXT,
    sales_observed_at TEXT,
    sales_window_end TEXT,
    raw_json TEXT,
    UNIQUE(sku_id, market, platform, external_key)
);

CREATE TABLE IF NOT EXISTS supplier_quotes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku_id INTEGER NOT NULL REFERENCES skus(id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    external_key TEXT NOT NULL,
    supplier_name TEXT,
    url TEXT,
    image_url TEXT,
    piece_price_cny TEXT NOT NULL,
    moq_pieces INTEGER NOT NULL DEFAULT 1,
    province TEXT,
    batch_freight_cny TEXT,
    freight_status TEXT NOT NULL DEFAULT 'estimated',
    freight_quantity INTEGER,
    freight_warehouse_id TEXT,
    freight_destination_text TEXT,
    spec_verified_status TEXT NOT NULL DEFAULT 'unverified',
    spec_verified_note TEXT,
    spec_verified_at TEXT,
    spec_verified_fingerprint TEXT,
    spec_verified_snapshot_json TEXT,
    packed_weight_g REAL,
    package_dimensions_json TEXT,
    weight_status TEXT,
    weight_verified_note TEXT,
    weight_verified_at TEXT,
    weight_verified_fingerprint TEXT,
    is_selected INTEGER NOT NULL DEFAULT 0,
    notes TEXT,
    observed_at TEXT NOT NULL,
    raw_json TEXT,
    UNIQUE(sku_id, platform, external_key)
);

CREATE TABLE IF NOT EXISTS quote_spec_verifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku_id INTEGER NOT NULL REFERENCES skus(id) ON DELETE CASCADE,
    quote_id INTEGER NOT NULL REFERENCES supplier_quotes(id) ON DELETE CASCADE,
    market TEXT NOT NULL,
    platform TEXT NOT NULL,
    target_key TEXT NOT NULL DEFAULT '',
    market_listing_id INTEGER REFERENCES market_listings(id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'unverified',
    note TEXT,
    verified_at TEXT,
    fingerprint TEXT,
    snapshot_json TEXT,
    UNIQUE(quote_id, market, platform, target_key)
);
CREATE INDEX IF NOT EXISTS idx_qsv_sku_quote ON quote_spec_verifications(sku_id, quote_id);

CREATE TABLE IF NOT EXISTS profit_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku_id INTEGER NOT NULL REFERENCES skus(id) ON DELETE CASCADE,
    market TEXT NOT NULL,
    platform TEXT NOT NULL,
    supplier_quote_id INTEGER REFERENCES supplier_quotes(id) ON DELETE SET NULL,
    market_listing_id INTEGER REFERENCES market_listings(id) ON DELETE SET NULL,
    price_source TEXT NOT NULL,
    price_confidence TEXT NOT NULL,
    retail_price_local TEXT,
    recommended_min_price_local TEXT,
    steady_profit_cny REAL,
    steady_net_margin REAL,
    waiver_profit_cny REAL,
    trial_inventory_cash_cny REAL,
    max_piece_price_cny REAL,
    verdict TEXT NOT NULL,
    verdict_label TEXT NOT NULL,
    side_hustle_pass INTEGER NOT NULL DEFAULT 0,
    side_hustle_score REAL NOT NULL DEFAULT 0,
    gate_flags_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    computed_at TEXT NOT NULL,
    UNIQUE(sku_id, market, platform)
);

CREATE INDEX IF NOT EXISTS idx_skus_stage_score ON skus(stage, best_score DESC);
CREATE INDEX IF NOT EXISTS idx_listings_sku_mp ON market_listings(sku_id, market, platform);
CREATE INDEX IF NOT EXISTS idx_quotes_sku ON supplier_quotes(sku_id);
CREATE INDEX IF NOT EXISTS idx_snapshots_sku_pass ON profit_snapshots(sku_id, side_hustle_pass);

CREATE TABLE IF NOT EXISTS apify_cache (
    cache_key TEXT PRIMARY KEY,
    items_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS apify_usage_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    month_key TEXT NOT NULL,
    platform TEXT NOT NULL,
    market TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    keyword TEXT NOT NULL,
    items_returned INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd TEXT NOT NULL,
    cache_hit INTEGER NOT NULL DEFAULT 0,
    cache_key TEXT NOT NULL,
    lease_expires_at TEXT,
    status TEXT NOT NULL CHECK (status IN ('reserved', 'succeeded', 'failed', 'cache_hit', 'cancelled')),
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_apify_usage_month ON apify_usage_log(month_key) WHERE cache_hit = 0;
CREATE INDEX IF NOT EXISTS idx_apify_usage_live ON apify_usage_log(cache_key, lease_expires_at)
    WHERE lease_expires_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS browser_pairing (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    token TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS discovery_candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    source_type TEXT NOT NULL,
    category_bucket TEXT NOT NULL,
    source_url TEXT,
    title TEXT NOT NULL,
    thumbnail_url TEXT,
    observed_price_local REAL,
    observed_currency TEXT,
    observed_sales_hint TEXT,
    rating_score REAL,
    review_count INTEGER,
    is_local_seller_hint INTEGER,
    search_keyword TEXT,
    shop_id TEXT,
    sales_count_est INTEGER,
    recent_30d_reviews INTEGER,
    latest_review_date TEXT,
    hard_filter_status TEXT NOT NULL DEFAULT 'pending',
    hard_filter_reason TEXT,
    max_cost_cny_60g REAL,
    max_cost_cny_100g REAL,
    max_cost_cny_150g REAL,
    status TEXT NOT NULL DEFAULT 'new',
    promoted_sku_id INTEGER,
    captured_at TEXT NOT NULL,
    raw_payload_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_disc_cand_status ON discovery_candidates(status, hard_filter_status);
CREATE INDEX IF NOT EXISTS idx_disc_cand_source ON discovery_candidates(source_type, category_bucket);

CREATE TABLE IF NOT EXISTS discovery_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id INTEGER NOT NULL REFERENCES discovery_candidates(id) ON DELETE CASCADE,
    star_rating INTEGER NOT NULL,
    review_text TEXT NOT NULL,
    review_lang TEXT,
    review_date TEXT,
    review_hash TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    UNIQUE(candidate_id, review_hash)
);

CREATE INDEX IF NOT EXISTS idx_disc_rev_cand ON discovery_reviews(candidate_id);

CREATE TABLE IF NOT EXISTS discovery_evaluations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id INTEGER NOT NULL UNIQUE REFERENCES discovery_candidates(id) ON DELETE CASCADE,
    is_hypothesis INTEGER NOT NULL DEFAULT 1 CHECK (is_hypothesis = 1),
    rubric_scores_json TEXT NOT NULL,
    total_score INTEGER NOT NULL,
    verdict TEXT NOT NULL,
    pain_points_json TEXT,
    upgrade_proposals_json TEXT,
    sourcing_1688_queries_json TEXT,
    tiktok_hook_idea TEXT,
    evaluated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_disc_eval_verdict ON discovery_evaluations(verdict, total_score DESC);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Open a SQLite connection configured with busy_timeout, WAL, and foreign keys."""
    target = Path(db_path).resolve() if db_path else get_db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA busy_timeout = 30000;')
    mode = conn.execute('PRAGMA journal_mode;').fetchone()[0]
    if str(mode).lower() != 'wal':
        conn.execute('PRAGMA journal_mode=WAL;')
    conn.execute('PRAGMA foreign_keys=ON;')
    return conn


def _migrate_apify_usage_cancelled(conn: sqlite3.Connection) -> None:
    """Rebuild apify_usage_log when an older DB lacks 'cancelled' in status CHECK."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='apify_usage_log'"
    ).fetchone()
    if row is None or "'cancelled'" in str(row['sql'] or ''):
        return
    conn.execute(
        """
        CREATE TABLE apify_usage_log_v4 (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            month_key TEXT NOT NULL,
            platform TEXT NOT NULL,
            market TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            keyword TEXT NOT NULL,
            items_returned INTEGER NOT NULL DEFAULT 0,
            estimated_cost_usd TEXT NOT NULL,
            cache_hit INTEGER NOT NULL DEFAULT 0,
            cache_key TEXT NOT NULL,
            lease_expires_at TEXT,
            status TEXT NOT NULL CHECK (status IN ('reserved', 'succeeded', 'failed', 'cache_hit', 'cancelled')),
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO apify_usage_log_v4 (
            id, month_key, platform, market, actor_id, keyword, items_returned,
            estimated_cost_usd, cache_hit, cache_key, lease_expires_at, status, created_at
        )
        SELECT id, month_key, platform, market, actor_id, keyword, items_returned,
               estimated_cost_usd, cache_hit, cache_key, lease_expires_at, status, created_at
        FROM apify_usage_log
        """
    )
    conn.execute('DROP TABLE apify_usage_log')
    conn.execute('ALTER TABLE apify_usage_log_v4 RENAME TO apify_usage_log')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_apify_usage_month ON apify_usage_log(month_key) WHERE cache_hit = 0')
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_apify_usage_live ON apify_usage_log(cache_key, lease_expires_at) '
        'WHERE lease_expires_at IS NOT NULL'
    )


def _migrate_sku_spec_columns(conn: sqlite3.Connection) -> None:
    """Add structured spec columns to skus for databases created before schema v5."""
    cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(skus)').fetchall()}
    for col in ('spec_material', 'spec_structure', 'spec_size'):
        if col not in cols:
            conn.execute(f'ALTER TABLE skus ADD COLUMN {col} TEXT')


def _migrate_quote_verify_columns(conn: sqlite3.Connection) -> None:
    """Add structured freight and manual spec-verification columns to supplier_quotes (schema v7)."""
    cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(supplier_quotes)').fetchall()}
    migrations = (
        ('freight_status', "TEXT NOT NULL DEFAULT 'estimated'"),
        ('freight_quantity', 'INTEGER'),
        ('freight_warehouse_id', 'TEXT'),
        ('freight_destination_text', 'TEXT'),
        ('spec_verified_status', "TEXT NOT NULL DEFAULT 'unverified'"),
        ('spec_verified_note', 'TEXT'),
        ('spec_verified_at', 'TEXT'),
    )
    added_freight_status = False
    for col, col_def in migrations:
        if col not in cols:
            conn.execute(f'ALTER TABLE supplier_quotes ADD COLUMN {col} {col_def}')
            if col == 'freight_status':
                added_freight_status = True
    rows = conn.execute(
        'SELECT id, batch_freight_cny, freight_status, notes, spec_verified_status FROM supplier_quotes'
    ).fetchall()
    for r in rows:
        cur_fs = (r['freight_status'] or '').strip()
        if added_freight_status or cur_fs not in VALID_FREIGHT_STATUSES:
            bf = r['batch_freight_cny']
            notes = str(r['notes'] or '')
            if bf in (None, ''):
                new_fs = 'estimated'
            elif FREIGHT_STARTING_RE.search(notes):
                new_fs = 'starting_from'
            else:
                new_fs = 'estimated'
            conn.execute('UPDATE supplier_quotes SET freight_status = ? WHERE id = ?', (new_fs, int(r['id'])))
        cur_sv = (r['spec_verified_status'] or '').strip()
        if cur_sv not in VALID_SPEC_VERIFIED_STATUSES:
            conn.execute(
                "UPDATE supplier_quotes SET spec_verified_status = 'unverified' WHERE id = ?",
                (int(r['id']),),
            )


def _migrate_v8_evidence_columns(conn: sqlite3.Connection) -> None:
    """Add spec verification fingerprint/snapshot columns and SKU weight confirmation columns (schema v8)."""
    sku_cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(skus)').fetchall()}
    for col, col_def in (
        ('weight_status', "TEXT NOT NULL DEFAULT 'estimated'"),
        ('weight_verified_note', 'TEXT'),
        ('weight_verified_at', 'TEXT'),
    ):
        if col not in sku_cols:
            conn.execute(f'ALTER TABLE skus ADD COLUMN {col} {col_def}')
    conn.execute(
        "UPDATE skus SET weight_status = 'estimated' WHERE weight_status IS NULL OR weight_status NOT IN ('estimated', 'confirmed')"
    )

    q_cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(supplier_quotes)').fetchall()}
    for col, col_def in (
        ('spec_verified_fingerprint', 'TEXT'),
        ('spec_verified_snapshot_json', 'TEXT'),
    ):
        if col not in q_cols:
            conn.execute(f'ALTER TABLE supplier_quotes ADD COLUMN {col} {col_def}')
    conn.execute(
        "UPDATE supplier_quotes SET spec_verified_status = 'unverified', spec_verified_at = NULL "
        "WHERE spec_verified_status = 'confirmed_same' AND (spec_verified_fingerprint IS NULL OR spec_verified_fingerprint = '')"
    )


def _listing_target_identity(listing: Any) -> dict[str, str]:
    l_raw = _parse_raw_dict(_row_field(listing, 'raw_json'))
    l_variant = (
        l_raw.get('variant')
        or l_raw.get('variant_name')
        or l_raw.get('variant_id')
        or l_raw.get('unit_spec')
        or ''
    )
    l_variant_id = str(l_raw.get('variant_id') or '').strip()
    l_url = _normalize_stable_url(_row_field(listing, 'url'))
    l_variant_clean = _clean_spec_text(l_variant) or ''
    has_stable_identity = bool(l_url and (l_variant_clean or l_variant_id))
    return {
        'listing_market': str(_row_field(listing, 'market') or '').strip().upper(),
        'listing_platform': str(_row_field(listing, 'platform') or '').strip().lower(),
        'listing_url': l_url,
        'listing_variant': l_variant_clean,
        'listing_variant_id': l_variant_id,
        'listing_title': '' if has_stable_identity else (_clean_spec_text(_row_field(listing, 'title')) or ''),
        'listing_fallback_key': '' if l_url else str(_row_field(listing, 'external_key') or '').strip(),
    }


def compute_listing_target_key(listing: Any) -> str:
    if listing is None:
        return ''
    ident = _listing_target_identity(listing)
    return hashlib.sha256(json.dumps(ident, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()[:32]


def with_collected_listing_sales(listings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Read price-only manual listings with compatible, independently stored sales evidence."""
    manual = [
        row for row in listings if row['source'] == 'manual'
        and row['monthly_sales'] is None and not row['sales_raw']
    ]
    if not manual:
        return listings

    from .browser_ingest import _product_url
    from .importer import is_non_monthly_period

    def scope(row: dict[str, Any]) -> tuple[int, str, str]:
        return row['sku_id'], row['market'], row['platform']

    def product_id(row: dict[str, Any]) -> str | None:
        try:
            _, identity, market = _product_url(row['url'], row['platform'])
        except ValueError:
            return None
        return identity if market in (None, row['market']) else None

    def monthly(row: dict[str, Any]) -> bool:
        return row['monthly_sales'] is not None and not is_non_monthly_period(row['sales_period'])

    scopes = {scope(row) for row in manual}
    collected: dict[tuple[int, str, str], list[tuple[str, dict[str, Any]]]] = {}
    for row in listings:
        if row['source'] in ('apify', 'browser_helper') and scope(row) in scopes:
            identity = product_id(row)
            if identity:
                collected.setdefault(scope(row), []).append((identity, row))

    overlays = {}
    for row in manual:
        candidates = collected.get(scope(row), [])
        if not candidates:
            continue
        target = product_id(row)
        if not row['url']:
            identities = {identity for identity, _ in candidates}
            if len(identities) == 1:
                target = next(iter(identities))
        if target is None:
            continue
        wanted = _listing_target_identity(row)
        matches: list[tuple[dict[str, Any], str | None]] = []
        for identity, observed in candidates:
            if identity != target or not (monthly(observed) or observed['sales_raw']):
                continue
            actual = _listing_target_identity(observed)
            actual_id, wanted_id = actual['listing_variant_id'], wanted['listing_variant_id']
            actual_variant, wanted_variant = actual['listing_variant'], wanted['listing_variant']
            if actual_id and wanted_id:
                same_variant = actual_id == wanted_id
            else:
                same_variant = bool(actual_variant and actual_variant.casefold() == wanted_variant.casefold())
            product_wide = observed['source'] == 'apify' and not (actual_id or actual_variant)
            if same_variant or product_wide:
                matches.append((observed, None if product_wide else actual_id))
        if not wanted['listing_variant_id'] and len({variant_id for _, variant_id in matches if variant_id}) > 1:
            matches = [(observed, variant_id) for observed, variant_id in matches if variant_id is None]
        if not matches:
            continue
        source = max((observed for observed, _ in matches), key=lambda o: (
            monthly(o), o['sales_observed_at'] or o['observed_at'] or '', o['id'],
        ))
        source_raw = _parse_raw_dict(source['raw_json'])
        overlays[row['id']] = {
            **row,
            'monthly_sales': source['monthly_sales'],
            'sales_raw': source['sales_raw'],
            'sales_period': source['sales_period'],
            'sales_observed_at': source['sales_observed_at'],
            'sales_window_end': source['sales_window_end'] or source_raw.get('sales_window_end') or source_raw.get('sales_as_of'),
            'sales_evidence_listing_id': source['id'],
            'sales_evidence_source': source['source'],
        }
    return [overlays.get(row['id'], row) for row in listings]


def _extract_target_from_snapshot(snap_obj: dict[str, Any]) -> tuple[str, str, str, dict[str, str]]:
    src = snap_obj.get('target') if isinstance(snap_obj.get('target'), dict) else snap_obj
    if not isinstance(src, dict):
        return '', '', '', {}
    m = str(src.get('listing_market') or '').strip().upper()
    p = str(src.get('listing_platform') or '').strip().lower()
    if not m or not p:
        return '', '', '', {}
    ident = {
        'listing_market': m,
        'listing_platform': p,
        'listing_url': _normalize_stable_url(src.get('listing_url')),
        'listing_variant': _clean_spec_text(src.get('listing_variant')) or '',
        'listing_variant_id': str(src.get('listing_variant_id') or '').strip(),
        'listing_title': _clean_spec_text(src.get('listing_title')) or '',
        'listing_fallback_key': str(src.get('listing_fallback_key') or '').strip(),
    }
    t_key = hashlib.sha256(json.dumps(ident, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()[:32]
    return m, p, t_key, ident


def _match_listing_for_migration(
    conn: sqlite3.Connection,
    sku_id: int,
    market: str,
    platform: str,
    target_key: str,
) -> dict[str, Any] | None:
    rows = conn.execute(
        'SELECT * FROM market_listings WHERE sku_id = ? AND market = ? AND platform = ? '
        'ORDER BY is_primary DESC, id DESC',
        (int(sku_id), market, platform),
    ).fetchall()
    if target_key:
        for r in rows:
            if compute_listing_target_key(r) == target_key:
                return dict(r)
    return dict(rows[0]) if rows else None


def _migrate_v9_evidence_and_spec_verifications(conn: sqlite3.Connection, prev_ver: int = 0) -> None:
    """Split listing price/sales timestamps, sales_window_end, and per-variant quote_spec_verifications (schema v9)."""
    ml_cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(market_listings)').fetchall()}
    added_price_obs = 'price_observed_at' not in ml_cols
    added_sales_obs = 'sales_observed_at' not in ml_cols
    added_sales_cutoff = 'sales_window_end' not in ml_cols
    for col in ('price_observed_at', 'sales_observed_at', 'sales_window_end'):
        if col not in ml_cols:
            conn.execute(f'ALTER TABLE market_listings ADD COLUMN {col} TEXT')
    if prev_ver < 9 or added_price_obs:
        conn.execute(
            'UPDATE market_listings SET price_observed_at = observed_at '
            'WHERE price_observed_at IS NULL AND price_local IS NOT NULL'
        )
    if prev_ver < 9 or added_sales_obs:
        conn.execute(
            'UPDATE market_listings SET sales_observed_at = observed_at '
            'WHERE sales_observed_at IS NULL AND monthly_sales IS NOT NULL'
        )
    if prev_ver < 9 or added_sales_cutoff:
        for r in conn.execute(
            'SELECT id, raw_json FROM market_listings WHERE sales_window_end IS NULL AND raw_json IS NOT NULL'
        ).fetchall():
            raw_d = _parse_raw_dict(r['raw_json'])
            cutoff = str(raw_d.get('sales_window_end') or raw_d.get('sales_as_of') or '').strip()
            if cutoff:
                conn.execute('UPDATE market_listings SET sales_window_end = ? WHERE id = ?', (cutoff, int(r['id'])))

    qsv_cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(quote_spec_verifications)').fetchall()}
    if qsv_cols and 'target_key' not in qsv_cols:
        old_rows = [dict(r) for r in conn.execute('SELECT * FROM quote_spec_verifications').fetchall()]
        conn.execute('DROP INDEX IF EXISTS idx_qsv_sku_quote')
        conn.execute('DROP TABLE quote_spec_verifications')
        conn.execute(
            """
            CREATE TABLE quote_spec_verifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sku_id INTEGER NOT NULL REFERENCES skus(id) ON DELETE CASCADE,
                quote_id INTEGER NOT NULL REFERENCES supplier_quotes(id) ON DELETE CASCADE,
                market TEXT NOT NULL,
                platform TEXT NOT NULL,
                target_key TEXT NOT NULL DEFAULT '',
                market_listing_id INTEGER REFERENCES market_listings(id) ON DELETE SET NULL,
                status TEXT NOT NULL DEFAULT 'unverified',
                note TEXT,
                verified_at TEXT,
                fingerprint TEXT,
                snapshot_json TEXT,
                UNIQUE(quote_id, market, platform, target_key)
            )
            """
        )
        conn.execute('CREATE INDEX IF NOT EXISTS idx_qsv_sku_quote ON quote_spec_verifications(sku_id, quote_id)')
        migrated_qsv_quotes: set[tuple[int, int]] = set()
        for old in old_rows:
            snap_obj = _parse_raw_dict(old.get('snapshot_json'))
            tm, tp, tk, _ = _extract_target_from_snapshot(snap_obj)
            if tm and tp:
                matched = _match_listing_for_migration(conn, int(old['sku_id']), tm, tp, tk)
                lid = int(matched['id']) if matched is not None else None
            else:
                tm = str(old.get('market') or '').strip().upper()
                tp = str(old.get('platform') or '').strip().lower()
                lid = old.get('market_listing_id')
                matched = (
                    conn.execute('SELECT * FROM market_listings WHERE id = ?', (int(lid),)).fetchone()
                    if lid is not None else None
                )
                if matched is None and tm and tp:
                    matched = _match_listing_for_migration(conn, int(old['sku_id']), tm, tp, '')
                tk = compute_listing_target_key(matched) if matched is not None else ''
                lid = int(matched['id']) if matched is not None else None
            if not tm or not tp:
                continue
            conn.execute(
                """
                INSERT OR IGNORE INTO quote_spec_verifications (
                    sku_id, quote_id, market, platform, target_key, market_listing_id,
                    status, note, verified_at, fingerprint, snapshot_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(old['sku_id']), int(old['quote_id']), tm, tp, tk, lid,
                    str(old.get('status') or 'unverified'), old.get('note'),
                    old.get('verified_at'), old.get('fingerprint'), old.get('snapshot_json'),
                ),
            )
            migrated_qsv_quotes.add((int(old['sku_id']), int(old['quote_id'])))
        for m_sid, m_qid in migrated_qsv_quotes:
            _sync_quote_scalar_spec_fields(conn, m_sid, m_qid)

    if prev_ver >= 9:
        return
    rows = conn.execute(
        "SELECT * FROM supplier_quotes WHERE spec_verified_status IN ('confirmed_same', 'mismatch')"
    ).fetchall()
    for q in rows:
        if conn.execute(
            'SELECT 1 FROM quote_spec_verifications WHERE quote_id = ? LIMIT 1',
            (int(q['id']),),
        ).fetchone() is not None:
            continue
        snap_obj = _parse_raw_dict(q['spec_verified_snapshot_json'])
        target_market, target_platform, target_key, _ = _extract_target_from_snapshot(snap_obj)
        target_listing = None
        if target_market and target_platform:
            target_listing = _match_listing_for_migration(
                conn, int(q['sku_id']), target_market, target_platform, target_key,
            )
            if not target_key and target_listing is not None:
                target_key = compute_listing_target_key(target_listing)
        else:
            prim = _primary_listing_for_sku(conn, int(q['sku_id']))
            if prim is not None:
                target_market = str(prim['market']).strip().upper()
                target_platform = str(prim['platform']).strip().lower()
                target_listing = prim
                target_key = compute_listing_target_key(prim)
        if not target_market or not target_platform:
            continue
        conn.execute(
            """
            INSERT OR IGNORE INTO quote_spec_verifications (
                sku_id, quote_id, market, platform, target_key, market_listing_id,
                status, note, verified_at, fingerprint, snapshot_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(q['sku_id']),
                int(q['id']),
                target_market,
                target_platform,
                target_key,
                int(target_listing['id']) if target_listing is not None else None,
                str(q['spec_verified_status']),
                q['spec_verified_note'],
                q['spec_verified_at'],
                q['spec_verified_fingerprint'],
                q['spec_verified_snapshot_json'],
            ),
        )
        _sync_quote_scalar_spec_fields(conn, int(q['sku_id']), int(q['id']))


def _migrate_v10_quote_weight_binding(conn: sqlite3.Connection, *, prev_ver: int) -> None:
    """Bind measured weight and packaging dimensions confirmation to supplier quotes (schema v10)."""
    sku_cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(skus)').fetchall()}
    for col, col_def in (
        ('weight_verified_quote_id', 'INTEGER'),
        ('weight_verified_fingerprint', 'TEXT'),
    ):
        if col not in sku_cols:
            conn.execute(f'ALTER TABLE skus ADD COLUMN {col} {col_def}')
    q_cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(supplier_quotes)').fetchall()}
    for col, col_def in (
        ('packed_weight_g', 'REAL'),
        ('package_dimensions_json', 'TEXT'),
        ('weight_status', 'TEXT'),
        ('weight_verified_note', 'TEXT'),
        ('weight_verified_at', 'TEXT'),
        ('weight_verified_fingerprint', 'TEXT'),
    ):
        if col not in q_cols:
            conn.execute(f'ALTER TABLE supplier_quotes ADD COLUMN {col} {col_def}')
    if prev_ver >= 10:
        return
    confirmed_skus = conn.execute(
        "SELECT * FROM skus WHERE weight_status = 'confirmed' AND weight_verified_quote_id IS NULL"
    ).fetchall()
    for sku in confirmed_skus:
        sid = int(sku['id'])
        quotes = conn.execute(
            'SELECT * FROM supplier_quotes WHERE sku_id = ? ORDER BY id ASC LIMIT 2',
            (sid,),
        ).fetchall()
        if not quotes:
            continue
        if len(quotes) != 1 or not _has_complete_package_measurement(sku['weight_g'], sku['dimensions_json']):
            conn.execute(
                "UPDATE skus SET weight_status = 'estimated', weight_verified_at = NULL, "
                'weight_verified_fingerprint = NULL WHERE id = ?',
                (sid,),
            )
            continue
        target_q = quotes[0]
        qid = int(target_q['id'])
        eff_w = target_q['packed_weight_g'] if target_q['packed_weight_g'] is not None else sku['weight_g']
        eff_dims_json = target_q['package_dimensions_json'] or sku['dimensions_json']
        fp = compute_quote_weight_fingerprint(sku, target_q, eff_w, eff_dims_json)
        conn.execute(
            'UPDATE supplier_quotes SET packed_weight_g = COALESCE(packed_weight_g, ?), '
            'package_dimensions_json = COALESCE(package_dimensions_json, ?), '
            "weight_status = COALESCE(weight_status, 'confirmed'), "
            'weight_verified_note = COALESCE(weight_verified_note, ?), '
            'weight_verified_at = COALESCE(weight_verified_at, ?), '
            'weight_verified_fingerprint = COALESCE(weight_verified_fingerprint, ?) '
            'WHERE id = ?',
            (eff_w, eff_dims_json, sku['weight_verified_note'], sku['weight_verified_at'], fp, qid),
        )
        conn.execute(
            'UPDATE skus SET weight_verified_quote_id = ?, weight_verified_fingerprint = ? WHERE id = ?',
            (qid, fp, sid),
        )


def _clean_weight_status(value: Any) -> str:
    if value is None or str(value).strip() == '':
        return 'estimated'
    status = str(value).strip().lower()
    if status not in VALID_WEIGHT_STATUSES:
        raise ValueError(f'不支持的克重确认状态：{value}（允许：{", ".join(VALID_WEIGHT_STATUSES)}）')
    return status


def _row_field(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    try:
        return obj[key]
    except (KeyError, IndexError, TypeError):
        return default


def _parse_raw_dict(raw_val: Any) -> dict[str, Any]:
    if isinstance(raw_val, dict):
        return raw_val
    if isinstance(raw_val, str) and raw_val.strip():
        try:
            parsed = json.loads(raw_val)
            return parsed if isinstance(parsed, dict) else {}
        except (ValueError, TypeError):
            return {}
    return {}


def _primary_listing_for_sku(conn: sqlite3.Connection, sku_id: int) -> dict[str, Any] | None:
    snap = conn.execute(
        "SELECT market_listing_id FROM profit_snapshots "
        "WHERE sku_id = ? AND price_source = 'observed_market_price' AND market_listing_id IS NOT NULL "
        "ORDER BY side_hustle_pass DESC, side_hustle_score DESC, COALESCE(steady_profit_cny, -1000000000.0) DESC, id DESC LIMIT 1",
        (int(sku_id),),
    ).fetchone()
    if snap is not None and snap['market_listing_id'] is not None:
        row = conn.execute('SELECT * FROM market_listings WHERE id = ?', (int(snap['market_listing_id']),)).fetchone()
        if row is not None:
            return dict(row)
    row = conn.execute(
        'SELECT * FROM market_listings WHERE sku_id = ? ORDER BY is_primary DESC, id ASC LIMIT 1',
        (int(sku_id),),
    ).fetchone()
    return dict(row) if row is not None else None


def _normalize_stable_url(url: Any) -> str:
    raw = str(url or '').strip()
    if not raw:
        return ''
    parts = urlsplit(raw)
    if parts.scheme and parts.netloc:
        return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, parts.query, ''))
    return raw.split('#', 1)[0].strip()


def _norm_dims_for_compare(val: Any) -> list[float] | None:
    if val is None or val == '':
        return None
    if isinstance(val, str):
        try:
            val = json.loads(val)
        except (TypeError, ValueError):
            return None
    if not isinstance(val, (list, tuple)) or len(val) != 3:
        return None
    try:
        return [float(x) for x in val]
    except (TypeError, ValueError):
        return None


def compute_spec_verify_fingerprint(
    sku: Any,
    quote: Any,
    primary_listing: Any = None,
) -> tuple[str, dict[str, Any]]:
    """Compute a deterministic fingerprint binding target spec/variant and supplier quote spec."""
    ident = _listing_target_identity(primary_listing)
    q_raw = _parse_raw_dict(_row_field(quote, 'raw_json'))
    snap = {
        'target': {
            'name_zh': _clean_spec_text(_row_field(sku, 'name_zh')) or '',
            'name_en': _clean_spec_text(_row_field(sku, 'name_en')) or '',
            'spec_material': _clean_spec_text(_row_field(sku, 'spec_material')) or '',
            'spec_structure': _clean_spec_text(_row_field(sku, 'spec_structure')) or '',
            'spec_size': _clean_spec_text(_row_field(sku, 'spec_size')) or '',
            'pieces_per_selling_unit': int(_row_field(sku, 'pieces_per_selling_unit') or 1),
            'selling_units_per_order': int(_row_field(sku, 'selling_units_per_order') or 1),
            **ident,
        },
        'quote': {
            'platform': str(_row_field(quote, 'platform') or '').strip().lower(),
            'url': str(_row_field(quote, 'url') or '').strip(),
            'notes': _clean_spec_text(_row_field(quote, 'notes')) or '',
            'moq_pieces': int(_row_field(quote, 'moq_pieces') or 1),
            'title': _clean_spec_text(q_raw.get('title')) or '',
            'variant': _clean_spec_text(q_raw.get('variant') or q_raw.get('option_name')) or '',
            'variant_id': str(q_raw.get('variant_id') or '').strip(),
            'attributes': q_raw.get('attributes') if isinstance(q_raw.get('attributes'), dict) else {},
        },
    }
    fp = hashlib.sha256(json.dumps(snap, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()[:32]
    return fp, snap


def _parse_dims_list(raw: Any) -> list[float] | None:
    if raw is None or raw == '':
        return None
    val = raw
    if isinstance(raw, str):
        try:
            val = json.loads(raw)
        except Exception:
            return None
    if isinstance(val, (list, tuple)) and len(val) == 3 and all(not isinstance(x, bool) for x in val):
        try:
            nums = [float(x) for x in val]
            return nums if all(math.isfinite(n) and n > 0 for n in nums) else None
        except (TypeError, ValueError, OverflowError):
            return None
    return None


def _clean_dimensions_json(value: Any) -> str | None:
    if value in (None, ''):
        return None
    dimensions = _parse_dims_list(value)
    if dimensions is None:
        raise ValueError('包装尺寸须提供三个大于 0 的有限厘米数值')
    return json.dumps(dimensions)


def _clean_weight_g(value: Any, label: str = '含包装克重') -> float | None:
    if value in (None, ''):
        return None
    try:
        number = float(value) if not isinstance(value, bool) else 0
    except (TypeError, ValueError, OverflowError):
        number = 0
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f'{label}须为大于 0 的有限数值')
    return number


def _has_complete_package_measurement(weight_g: Any, dimensions_cm: Any) -> bool:
    try:
        grams = float(weight_g)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(grams) and grams > 0 and _parse_dims_list(dimensions_cm) is not None


def compute_quote_weight_fingerprint(
    sku: Any,
    quote: Any,
    weight_g: Any,
    dimensions_cm: Any,
) -> str:
    """Deterministic fingerprint binding measured weight/packaging dims to a specific quote & packaging."""
    q_raw = _parse_raw_dict(_row_field(quote, 'raw_json'))
    try:
        w_norm = round(float(weight_g), 4) if weight_g not in (None, '') else None
    except (TypeError, ValueError):
        w_norm = None
    snap = {
        'pieces_per_selling_unit': int(_row_field(sku, 'pieces_per_selling_unit') or 1),
        'weight_g': w_norm,
        'dimensions_cm': _norm_dims_for_compare(dimensions_cm),
        'quote': {
            'id': int(_row_field(quote, 'id')) if _row_field(quote, 'id') is not None else None,
            'platform': str(_row_field(quote, 'platform') or '').strip().lower(),
            'url': str(_row_field(quote, 'url') or '').strip(),
            'notes': _clean_spec_text(_row_field(quote, 'notes')) or '',
            'moq_pieces': int(_row_field(quote, 'moq_pieces') or 1),
            'title': _clean_spec_text(q_raw.get('title')) or '',
            'variant': _clean_spec_text(q_raw.get('variant') or q_raw.get('option_name')) or '',
            'variant_id': str(q_raw.get('variant_id') or '').strip(),
            'attributes': q_raw.get('attributes') if isinstance(q_raw.get('attributes'), dict) else {},
            'packaging': _clean_spec_text(
                q_raw.get('packaging') or q_raw.get('package_type') or q_raw.get('package_spec')
            ) or '',
        },
    }
    return hashlib.sha256(json.dumps(snap, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()[:24]


def resolve_quote_weight_evidence(
    sku: Any,
    quote: Any,
    *,
    has_other_confirmed_quote: bool = False,
) -> dict[str, Any]:
    """Resolve effective weight/dimensions and confirmation status bound to the active quote."""
    sku_w = _row_field(sku, 'weight_g')
    sku_dims = _parse_dims_list(_row_field(sku, 'dimensions_cm') or _row_field(sku, 'dimensions_json'))
    sku_ws = str(_row_field(sku, 'weight_status') or 'estimated').strip().lower()
    sku_bound_qid = _row_field(sku, 'weight_verified_quote_id')
    if quote is None:
        return {
            'weight_g': float(sku_w) if sku_w not in (None, '') else None,
            'dimensions_cm': sku_dims,
            'weight_status': sku_ws if sku_ws in VALID_WEIGHT_STATUSES else 'estimated',
            'weight_verified_at': _row_field(sku, 'weight_verified_at'),
            'weight_verified_note': _row_field(sku, 'weight_verified_note'),
            'bound_quote_id': int(sku_bound_qid) if sku_bound_qid is not None else None,
            'weight_stale': False,
            'dims_stale': False,
            'status_reason': None,
        }
    qid = int(_row_field(quote, 'id'))
    q_w = _row_field(quote, 'packed_weight_g')
    q_dims = _parse_dims_list(_row_field(quote, 'package_dimensions_cm') or _row_field(quote, 'package_dimensions_json'))
    eff_w = float(q_w) if (q_w not in (None, '') and float(q_w) > 0) else (float(sku_w) if sku_w not in (None, '') else None)
    eff_dims = q_dims if q_dims is not None else sku_dims
    q_ws = str(_row_field(quote, 'weight_status') or '').strip().lower() or None
    fp = compute_quote_weight_fingerprint(sku, quote, eff_w, eff_dims)
    switched = (sku_bound_qid is not None and int(sku_bound_qid) != qid) or bool(has_other_confirmed_quote)
    base = {
        'weight_g': eff_w,
        'dimensions_cm': eff_dims,
        'weight_verified_at': _row_field(quote, 'weight_verified_at'),
        'weight_verified_note': _row_field(quote, 'weight_verified_note'),
        'bound_quote_id': qid if q_ws == 'confirmed' else (int(sku_bound_qid) if sku_bound_qid is not None else None),
    }
    if q_ws == 'confirmed':
        stored_fp = str(_row_field(quote, 'weight_verified_fingerprint') or '').strip()
        if _has_complete_package_measurement(q_w, q_dims) and stored_fp == fp:
            return {**base, 'weight_status': 'confirmed', 'weight_stale': False, 'dims_stale': False, 'status_reason': None}
        return {
            **base,
            'weight_status': 'estimated',
            'weight_stale': True,
            'dims_stale': True,
            'status_reason': '当前报价包装/规格或每套件数已变更，需复核实重与包装尺寸',
        }
    if switched:
        return {
            **base,
            'weight_status': 'estimated',
            'weight_stale': True,
            'dims_stale': True,
            'status_reason': '已切换采购报价，原实测克重/尺寸绑定于其他报价，需复核当前报价包装',
        }
    return {**base, 'weight_status': 'estimated', 'weight_stale': False, 'dims_stale': False, 'status_reason': None}


def load_quote_spec_verifications(
    conn: sqlite3.Connection, quote_ids: list[int],
) -> dict[int, list[dict[str, Any]]]:
    """Batch-load per-channel manual spec verifications keyed by quote_id."""
    ids = sorted({int(qid) for qid in quote_ids if qid is not None})
    out: dict[int, list[dict[str, Any]]] = {qid: [] for qid in ids}
    for offset in range(0, len(ids), 500):
        batch = ids[offset:offset + 500]
        ph = ','.join('?' for _ in batch)
        for row in conn.execute(
            f'SELECT * FROM quote_spec_verifications WHERE quote_id IN ({ph}) ORDER BY market ASC, platform ASC, id ASC',
            batch,
        ):
            out[int(row['quote_id'])].append(dict(row))
    return out


def get_quote_spec_status(
    sku: Any,
    quote: Any,
    primary_listing: Any = None,
) -> tuple[str, bool, bool, str | None]:
    """Return (status, is_valid_confirmed, is_stale, note) for a quote against a specific overseas listing."""
    if quote is None:
        return 'unverified', False, False, None
    verifs = _row_field(quote, 'spec_verifications')
    if isinstance(verifs, (list, dict)) and primary_listing is not None:
        lm = str(_row_field(primary_listing, 'market') or '').strip().upper()
        lp = str(_row_field(primary_listing, 'platform') or '').strip().lower()
        target_key = compute_listing_target_key(primary_listing)
        items = list(verifs.values()) if isinstance(verifs, dict) else list(verifs)
        ch_items = [
            item for item in items
            if isinstance(item, dict)
            and str(item.get('market') or '').strip().upper() == lm
            and str(item.get('platform') or '').strip().lower() == lp
        ]
        exact_entry = next(
            (item for item in ch_items if str(item.get('target_key') or '').strip() == target_key),
            None,
        )
        if exact_entry is not None:
            status = str(exact_entry.get('status') or 'unverified').strip().lower()
            note = exact_entry.get('note')
            stored_fp = str(exact_entry.get('fingerprint') or '').strip()
            if status == 'confirmed_same':
                if not stored_fp:
                    return 'confirmed_same', False, True, note
                cur_fp, _ = compute_spec_verify_fingerprint(sku, quote, primary_listing)
                return ('confirmed_same', True, False, note) if stored_fp == cur_fp else ('confirmed_same', False, True, note)
            if status == 'mismatch':
                if not stored_fp:
                    return 'mismatch', False, False, note
                cur_fp, _ = compute_spec_verify_fingerprint(sku, quote, primary_listing)
                return ('mismatch', False, False, note) if stored_fp == cur_fp else ('unverified', False, False, None)
            return status, False, False, note
        # No exact variant record yet: if another variant on the same channel was confirmed, flag stale
        if any(str(item.get('status') or '').strip().lower() == 'confirmed_same' for item in ch_items):
            return 'confirmed_same', False, True, None
        return 'unverified', False, False, None

    status = str(_row_field(quote, 'spec_verified_status') or 'unverified').strip().lower()
    note = _row_field(quote, 'spec_verified_note')
    stored_fp = str(_row_field(quote, 'spec_verified_fingerprint') or '').strip()
    if status == 'confirmed_same':
        if not stored_fp:
            return 'confirmed_same', False, True, note
        cur_fp, _ = compute_spec_verify_fingerprint(sku, quote, primary_listing)
        return ('confirmed_same', True, False, note) if stored_fp == cur_fp else ('confirmed_same', False, True, note)
    if status == 'mismatch' and stored_fp and primary_listing is not None:
        cur_fp, _ = compute_spec_verify_fingerprint(sku, quote, primary_listing)
        return ('mismatch', False, False, note) if stored_fp == cur_fp else ('unverified', False, False, None)
    return status, False, False, note


def is_quote_spec_verified(
    sku: Any,
    quote: Any,
    primary_listing: Any = None,
) -> tuple[bool, bool]:
    """Return (is_valid_confirmed, is_stale) for a quote's manual spec verification."""
    _, valid, stale, _ = get_quote_spec_status(sku, quote, primary_listing)
    return valid, stale


def _resolve_target_listing(
    conn: sqlite3.Connection,
    sku_id: int,
    patch: dict[str, Any],
    *,
    require_explicit_if_multi: bool = False,
) -> dict[str, Any] | None:
    raw_lid = patch.get('market_listing_id')
    if raw_lid in (None, ''):
        raw_lid = patch.get('observation_id')
    if raw_lid in (None, ''):
        raw_lid = patch.get('listing_id')
    req_market = str(patch.get('market') or '').strip().upper() or None
    req_platform = str(patch.get('platform') or '').strip().lower() or None

    if raw_lid not in (None, ''):
        try:
            lid = int(raw_lid)
        except (ValueError, TypeError):
            raise ValueError(f'无效的目标海外观测编号：{raw_lid}') from None
        row = conn.execute(
            'SELECT * FROM market_listings WHERE id = ? AND sku_id = ?',
            (lid, int(sku_id)),
        ).fetchone()
        if row is None:
            raise ValueError(f'目标海外观测 #{lid} 不存在或不属于当前 SKU')
        if req_market and str(row['market']).strip().upper() != req_market:
            raise ValueError(f'指定站点 {req_market} 与目标海外观测站点 {row["market"]} 不一致')
        if req_platform and str(row['platform']).strip().lower() != req_platform:
            raise ValueError(f'指定平台 {req_platform} 与目标海外观测平台 {row["platform"]} 不一致')
        return dict(row)

    if req_market or req_platform:
        conds = ['sku_id = ?']
        params: list[Any] = [int(sku_id)]
        if req_market:
            conds.append('market = ?')
            params.append(req_market)
        if req_platform:
            conds.append('platform = ?')
            params.append(req_platform)
        row = conn.execute(
            f"SELECT * FROM market_listings WHERE {' AND '.join(conds)} "
            "ORDER BY is_primary DESC, CASE WHEN price_confidence = 'verified_variant' THEN 0 ELSE 1 END, id DESC LIMIT 1",
            params,
        ).fetchone()
        if row is None:
            raise ValueError('当前 SKU 下未找到指定站点/平台的海外观测')
        return dict(row)

    channels = conn.execute(
        'SELECT DISTINCT market, platform FROM market_listings WHERE sku_id = ?',
        (int(sku_id),),
    ).fetchall()
    if len(channels) > 1 and require_explicit_if_multi:
        raise ValueError('该 SKU 存在多个海外站点观测，请先指定目标海外观测(market_listing_id 或 market)再确认')
    return _primary_listing_for_sku(conn, int(sku_id))


def _extract_quote_target_hint(data: dict[str, Any], *, allow_bare_platform: bool = False) -> dict[str, Any]:
    """Extract overseas target observation selectors from quote create/patch payloads."""
    hint: dict[str, Any] = {}
    for key in ('market_listing_id', 'observation_id', 'listing_id'):
        if data.get(key) not in (None, ''):
            hint['market_listing_id'] = data[key]
            break
    for key in ('target_market', 'listing_market', 'market'):
        if data.get(key) not in (None, ''):
            hint['market'] = data[key]
            break
    platform_keys = ('target_platform', 'listing_platform', 'observation_platform') + (
        ('platform',) if allow_bare_platform else ()
    )
    for key in platform_keys:
        if data.get(key) not in (None, ''):
            hint['platform'] = data[key]
            break
    return hint


def _upsert_quote_spec_verification(
    conn: sqlite3.Connection,
    sku_id: int,
    quote_id: int,
    sku_row: Any,
    quote_row: Any,
    status: str,
    *,
    target_listing: dict[str, Any],
    note: str | None = None,
    has_note: bool = False,
    verified_at: str | None = None,
) -> None:
    sv_at = verified_at if verified_at is not None else (utc_now() if status in ('confirmed_same', 'mismatch') else None)
    fp = None
    snap_json = None
    if status in ('confirmed_same', 'mismatch'):
        fp, snap_obj = compute_spec_verify_fingerprint(sku_row, quote_row, target_listing)
        snap_json = json.dumps(snap_obj, ensure_ascii=False)
    t_key = compute_listing_target_key(target_listing)
    conn.execute(
        """
        INSERT INTO quote_spec_verifications (
            sku_id, quote_id, market, platform, target_key, market_listing_id,
            status, note, verified_at, fingerprint, snapshot_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(quote_id, market, platform, target_key) DO UPDATE SET
            market_listing_id = excluded.market_listing_id,
            status = excluded.status,
            note = CASE WHEN ? THEN excluded.note ELSE note END,
            verified_at = excluded.verified_at,
            fingerprint = excluded.fingerprint,
            snapshot_json = excluded.snapshot_json
        """,
        (
            int(sku_id), int(quote_id),
            str(target_listing['market']).upper(),
            str(target_listing['platform']).lower(),
            t_key, int(target_listing['id']),
            status, (note if has_note else None), sv_at, fp, snap_json,
            1 if has_note else 0,
        ),
    )


def _sync_quote_scalar_spec_fields(conn: sqlite3.Connection, sku_id: int, quote_id: int) -> None:
    """Mirror primary listing's variant verification record onto supplier_quotes scalar columns for compatibility."""
    prim = _primary_listing_for_sku(conn, int(sku_id))
    rec = None
    if prim is not None:
        t_key = compute_listing_target_key(prim)
        rec = conn.execute(
            'SELECT * FROM quote_spec_verifications WHERE quote_id = ? AND market = ? AND platform = ? AND target_key = ?',
            (int(quote_id), str(prim['market']).upper(), str(prim['platform']).lower(), t_key),
        ).fetchone()
    if rec is not None:
        conn.execute(
            'UPDATE supplier_quotes SET spec_verified_status = ?, spec_verified_note = ?, '
            'spec_verified_at = ?, spec_verified_fingerprint = ?, spec_verified_snapshot_json = ? '
            'WHERE id = ? AND sku_id = ?',
            (
                rec['status'], rec['note'], rec['verified_at'],
                rec['fingerprint'], rec['snapshot_json'], int(quote_id), int(sku_id),
            ),
        )
    else:
        conn.execute(
            "UPDATE supplier_quotes SET spec_verified_status = 'unverified', spec_verified_at = NULL, "
            "spec_verified_fingerprint = NULL, spec_verified_snapshot_json = NULL WHERE id = ? AND sku_id = ?",
            (int(quote_id), int(sku_id)),
        )


def _invalidate_sku_spec_confirmations(conn: sqlite3.Connection, sku_id: int) -> None:
    conn.execute(
        "UPDATE supplier_quotes "
        "SET spec_verified_status = 'unverified', spec_verified_fingerprint = NULL, spec_verified_at = NULL "
        "WHERE sku_id = ? AND spec_verified_status = 'confirmed_same'",
        (int(sku_id),),
    )
    conn.execute(
        "UPDATE quote_spec_verifications "
        "SET status = 'unverified', fingerprint = NULL, verified_at = NULL "
        "WHERE sku_id = ? AND status = 'confirmed_same'",
        (int(sku_id),),
    )


def _clean_spec_text(value: Any) -> str | None:
    if value is None:
        return None
    text = ' '.join(str(value).split()).strip()
    return text[:120] if text else None


def _migrate_v11_discovery_tables(conn: sqlite3.Connection) -> None:
    """Ensure discovery_* tables and review_hash column exist for v11 databases."""
    rev_cols = {str(r[1]) for r in conn.execute('PRAGMA table_info(discovery_reviews)')}
    if rev_cols and 'review_hash' not in rev_cols:
        conn.execute("ALTER TABLE discovery_reviews ADD COLUMN review_hash TEXT NOT NULL DEFAULT ''")
    if rev_cols:
        conn.execute(
            'CREATE UNIQUE INDEX IF NOT EXISTS idx_discovery_reviews_dedupe '
            'ON discovery_reviews(candidate_id, review_hash)'
        )


def _migrate_v12_discovery_niche_columns(conn: sqlite3.Connection) -> None:
    """Add v12 niche/demand quantitative columns and backfill shop_id & sales_count_est."""
    cols = {str(r[1]) for r in conn.execute('PRAGMA table_info(discovery_candidates)')}
    if not cols:
        return
    add_defs = (
        ('search_keyword', 'TEXT'),
        ('shop_id', 'TEXT'),
        ('sales_count_est', 'INTEGER'),
        ('recent_30d_reviews', 'INTEGER'),
        ('latest_review_date', 'TEXT'),
    )
    for col, col_type in add_defs:
        if col not in cols:
            conn.execute(f'ALTER TABLE discovery_candidates ADD COLUMN {col} {col_type}')
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_disc_cand_niche '
        'ON discovery_candidates(source_type, search_keyword)'
    )
    rows = conn.execute(
        'SELECT id, source_type, source_url, observed_sales_hint, shop_id, sales_count_est '
        'FROM discovery_candidates WHERE shop_id IS NULL OR sales_count_est IS NULL'
    ).fetchall()
    if rows:
        from .discovery_pipeline import extract_shop_id, parse_sales_count_est

        for r in rows:
            new_shop = r['shop_id'] or extract_shop_id(str(r['source_type'] or ''), r['source_url'])
            new_sales = r['sales_count_est'] if r['sales_count_est'] is not None else parse_sales_count_est(r['observed_sales_hint'])
            if new_shop != r['shop_id'] or new_sales != r['sales_count_est']:
                conn.execute(
                    'UPDATE discovery_candidates SET shop_id = ?, sales_count_est = ? WHERE id = ?',
                    (new_shop, new_sales, int(r['id'])),
                )


def init_db(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Create tables if needed, run migrations, seed defaults, and return an open connection."""
    conn = connect(db_path)
    try:
        if conn.execute('PRAGMA user_version;').fetchone()[0] == SCHEMA_VERSION:
            return conn
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            ver = int(conn.execute('PRAGMA user_version;').fetchone()[0])
            if ver == SCHEMA_VERSION:
                return conn
            if ver > SCHEMA_VERSION:
                raise RuntimeError(f'数据库版本 ({ver}) 高于当前程序支持版本 ({SCHEMA_VERSION})，拒绝降级打开。')
            for stmt in [s.strip() for s in SCHEMA_SQL.split(';') if s.strip()]:
                conn.execute(stmt)
            _migrate_apify_usage_cancelled(conn)
            _migrate_sku_spec_columns(conn)
            _migrate_quote_verify_columns(conn)
            _migrate_v8_evidence_columns(conn)
            _migrate_v9_evidence_and_spec_verifications(conn, prev_ver=ver)
            _migrate_v10_quote_weight_binding(conn, prev_ver=ver)
            _migrate_v11_discovery_tables(conn)
            _migrate_v12_discovery_niche_columns(conn)
            now = utc_now()
            for key, value in DEFAULT_SETTINGS.items():
                conn.execute(
                    'INSERT OR IGNORE INTO workbench_settings(key, value_json, updated_at) VALUES (?, ?, ?)',
                    (key, json.dumps(value, ensure_ascii=False), now),
                )
            has_skus = conn.execute('SELECT 1 FROM skus LIMIT 1').fetchone() is not None
            if ver < 6 and has_skus:
                from .importer import repair_legacy_json_sales

                repair_legacy_json_sales(conn)
            if ver < 10 and has_skus:
                from .scoring import rescore_all

                rescore_all(conn, commit=False)
            if ver < SCHEMA_VERSION:
                conn.execute(f'PRAGMA user_version = {SCHEMA_VERSION};')
    except Exception:
        conn.close()
        raise
    return conn


def _apify_utc(value: str) -> str:
    """Canonicalize timestamps for precise ordering across CLI and Web calls."""
    if value.endswith('Z'):
        value = value[:-1] + '+00:00'
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError('Apify 时间必须带有时区')
    return timestamp.astimezone(timezone.utc).isoformat(timespec='microseconds')


def apify_get_cache(conn: sqlite3.Connection, cache_key: str, now: str) -> list[dict[str, Any]] | None:
    """Return normalized results until the cache entry expires, including an empty result."""
    row = conn.execute(
        'SELECT items_json FROM apify_cache WHERE cache_key = ? AND expires_at > ?',
        (cache_key, _apify_utc(now)),
    ).fetchone()
    return json.loads(row['items_json']) if row is not None else None


def apify_usage(conn: sqlite3.Connection, month_key: str) -> Decimal:
    """Sum exact decimal estimates, excluding cache hits and unbilled cancelled pre-run failures."""
    rows = conn.execute(
        "SELECT estimated_cost_usd FROM apify_usage_log WHERE month_key = ? AND cache_hit = 0 AND status != 'cancelled'",
        (month_key,),
    )
    return sum((Decimal(row['estimated_cost_usd']) for row in rows), Decimal('0'))


def apify_reserve_run(
    conn: sqlite3.Connection,
    month_key: str,
    platform: str,
    market: str,
    actor_id: str,
    keyword: str,
    estimated_cost_usd: Decimal | str | float,
    limit_usd: Decimal | str | float,
    created_at: str,
    cache_key: str,
    *,
    refresh: bool = False,
    lease_seconds: int = 300,
) -> int | Literal['in_flight', 'cache_ready'] | None:
    """Check the cache, acquire a query lease, and reserve budget under one SQLite write lock."""
    cost = Decimal(str(estimated_cost_usd))
    limit = Decimal(str(limit_usd))
    if not cost.is_finite() or cost <= 0 or not limit.is_finite() or limit < 0:
        raise ValueError('Apify 费用和月度额度无效')
    if lease_seconds <= 0:
        raise ValueError('Apify 查询占用时限必须大于零')
    created = _apify_utc(created_at)
    lease_expires_at = (datetime.fromisoformat(created) + timedelta(seconds=lease_seconds)).isoformat(
        timespec='microseconds',
    )
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        if not refresh and conn.execute(
            'SELECT 1 FROM apify_cache WHERE cache_key = ? AND expires_at > ?',
            (cache_key, created),
        ).fetchone():
            return 'cache_ready'
        if conn.execute(
            'SELECT 1 FROM apify_usage_log WHERE cache_key = ? AND lease_expires_at > ? LIMIT 1',
            (cache_key, created),
        ).fetchone():
            return 'in_flight'
        if apify_usage(conn, month_key) + cost > limit:
            return None
        row = conn.execute(
            '''
            INSERT INTO apify_usage_log (
                month_key, platform, market, actor_id, keyword, estimated_cost_usd,
                cache_key, lease_expires_at, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'reserved', ?)
            ''',
            (month_key, platform, market, actor_id, keyword, str(cost), cache_key, lease_expires_at, created),
        )
        return int(row.lastrowid)


def apify_finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    items: list[dict[str, Any]] | None,
    finished_at: str,
    expires_at: str | None = None,
    unbilled: bool = False,
    cache_empty: bool = True,
) -> None:
    """Record the outcome and cache a successful run unless a newer active/successful run superseded it."""
    if items is None:
        with conn:
            if unbilled:
                # Confirmed pre-start rejection or pre-send TLS drop: release lease & refund local budget.
                conn.execute(
                    "UPDATE apify_usage_log SET status = 'cancelled', lease_expires_at = NULL "
                    "WHERE id = ? AND status = 'reserved'",
                    (run_id,),
                )
            else:
                # Remote run may still be active after a timeout, so leave the lease in place.
                conn.execute(
                    "UPDATE apify_usage_log SET status = 'failed' WHERE id = ? AND status = 'reserved'",
                    (run_id,),
                )
        return
    if expires_at is None:
        raise ValueError('Apify 成功缓存缺少过期时间')
    fetched_at = _apify_utc(finished_at)
    expires = _apify_utc(expires_at)
    if expires <= fetched_at:
        raise ValueError('Apify 缓存过期时间必须晚于抓取时间')
    items_json = json.dumps(items, ensure_ascii=False)
    with conn:
        updated = conn.execute(
            '''
            UPDATE apify_usage_log SET items_returned = ?, status = 'succeeded', lease_expires_at = NULL
            WHERE id = ? AND status = 'reserved'
            ''',
            (len(items), run_id),
        )
        if not updated.rowcount:
            return
        if not items and not cache_empty:
            return
        conn.execute(
            '''
            INSERT INTO apify_cache (cache_key, items_json, fetched_at, expires_at)
            SELECT run.cache_key, ?, ?, ? FROM apify_usage_log AS run
            WHERE run.id = ? AND NOT EXISTS (
                SELECT 1 FROM apify_usage_log AS newer
                WHERE newer.cache_key = run.cache_key AND newer.id > run.id
                  AND newer.cache_hit = 0 AND newer.status IN ('reserved', 'succeeded')
            )
            ON CONFLICT(cache_key) DO UPDATE SET
                items_json = excluded.items_json,
                fetched_at = excluded.fetched_at,
                expires_at = excluded.expires_at
            ''',
            (items_json, fetched_at, expires, run_id),
        )


def apify_log_cache_hit(
    conn: sqlite3.Connection,
    month_key: str,
    platform: str,
    market: str,
    actor_id: str,
    keyword: str,
    cache_key: str,
    items_returned: int,
    created_at: str,
) -> None:
    """Record the cache hit without applying a charge to the monthly budget."""
    with conn:
        conn.execute(
            '''
            INSERT INTO apify_usage_log (
                month_key, platform, market, actor_id, keyword, items_returned,
                estimated_cost_usd, cache_hit, cache_key, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, '0', 1, ?, 'cache_hit', ?)
            ''',
            (month_key, platform, market, actor_id, keyword, items_returned, cache_key, _apify_utc(created_at)),
        )


def get_settings(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return merged workbench settings with defaults for any missing keys."""
    merged = dict(DEFAULT_SETTINGS)
    for row in conn.execute('SELECT key, value_json FROM workbench_settings'):
        merged[row['key']] = json.loads(row['value_json'])
    return merged


VALID_MARKETS = {'SG', 'MY', 'PH', 'TH', 'VN'}
VALID_PLATFORMS = {'shopee', 'tiktok'}


def validate_settings_patch(patch: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Validate partial workbench settings patch against merged ranges before writing."""
    cleaned = dict(patch)
    for key, value in patch.items():
        if key not in DEFAULT_SETTINGS:
            raise ValueError(f'不支持的配置项：{key}')
        if type(DEFAULT_SETTINGS[key]) is int:
            minimum = 0 if key in ('min_monthly_sales', 'max_monthly_sales', 'min_cumulative_sales') else 1
            cleaned[key] = _validate_count(value, key, minimum)
    merged = {**DEFAULT_SETTINGS, **current, **cleaned}
    try:
        margin = Decimal(str(merged['target_net_margin']))
        min_profit = Decimal(str(merged['min_profit_cny']))
        max_cash = Decimal(str(merged['max_trial_cash_cny']))
    except InvalidOperation:
        raise ValueError('净利率、最低净利与首批资金上限必须为有效数字') from None
    if not (margin.is_finite() and Decimal('0') < margin < Decimal('1')):
        raise ValueError('target_net_margin 必须在 0 到 1 之间（例如 0.20 表示 20%）')
    if not (min_profit.is_finite() and min_profit >= Decimal('0')):
        raise ValueError('min_profit_cny 必须为 >= 0 的有效金额')
    if not (max_cash.is_finite() and max_cash > Decimal('0')):
        raise ValueError('max_trial_cash_cny 必须为 > 0 的有效金额')

    batch_sets = int(merged['batch_sets'])
    min_sales = int(merged['min_monthly_sales'])
    max_sales = int(merged['max_monthly_sales'])
    min_cum_sales = int(merged.get('min_cumulative_sales', DEFAULT_SETTINGS['min_cumulative_sales']))
    min_w = int(merged['min_weight_g'])
    max_w = int(merged['max_weight_g'])
    if batch_sets < 1:
        raise ValueError('batch_sets 必须为 >= 1 的整数')
    if min_sales < 0 or max_sales < min_sales:
        raise ValueError('月销范围必须满足 0 <= min_monthly_sales <= max_monthly_sales')
    if min_cum_sales < 0:
        raise ValueError('min_cumulative_sales 必须为 >= 0 的整数')
    if min_w <= 0 or max_w < min_w:
        raise ValueError('克重范围必须满足 0 < min_weight_g <= max_weight_g')

    markets = [str(m).strip().upper() for m in (merged.get('markets') or []) if str(m).strip()]
    platforms = [str(p).strip().lower() for p in (merged.get('platforms') or []) if str(p).strip()]
    if not markets or any(m not in VALID_MARKETS for m in markets):
        raise ValueError(f'markets 必须为 {sorted(VALID_MARKETS)} 的非空子集')
    if not platforms or any(p not in VALID_PLATFORMS for p in platforms):
        raise ValueError(f'platforms 必须为 {sorted(VALID_PLATFORMS)} 的非空子集')

    raw_strict = merged.get('strict_capital_gate', False)
    if isinstance(raw_strict, bool):
        strict_capital_gate = raw_strict
    elif isinstance(raw_strict, str) and raw_strict.strip().lower() in ('true', 'false', '1', '0'):
        strict_capital_gate = raw_strict.strip().lower() in ('true', '1')
    elif isinstance(raw_strict, int) and raw_strict in (0, 1):
        strict_capital_gate = bool(raw_strict)
    else:
        raise ValueError('strict_capital_gate 必须为布尔值（true/false）')

    if 'target_net_margin' in cleaned:
        cleaned['target_net_margin'] = str(margin)
    if 'min_profit_cny' in cleaned:
        cleaned['min_profit_cny'] = str(min_profit)
    if 'max_trial_cash_cny' in cleaned:
        cleaned['max_trial_cash_cny'] = str(max_cash)
    if 'strict_capital_gate' in cleaned:
        cleaned['strict_capital_gate'] = strict_capital_gate
    if 'markets' in cleaned:
        cleaned['markets'] = markets
    if 'platforms' in cleaned:
        cleaned['platforms'] = platforms
    return cleaned


def update_settings(conn: sqlite3.Connection, patch: dict[str, Any]) -> dict[str, Any]:
    """Validate and persist partial settings updates."""
    validated = validate_settings_patch(patch, get_settings(conn))
    now = utc_now()
    with conn:
        for key, value in validated.items():
            conn.execute(
                'INSERT INTO workbench_settings(key, value_json, updated_at) VALUES (?, ?, ?) '
                'ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at',
                (key, json.dumps(value, ensure_ascii=False), now),
            )
    return get_settings(conn)


def _json_or_none(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _resolve_sku_row(conn: sqlite3.Connection, sku_id_or_slug: int | str) -> sqlite3.Row | None:
    if isinstance(sku_id_or_slug, int) or (isinstance(sku_id_or_slug, str) and sku_id_or_slug.isdigit()):
        row = conn.execute('SELECT * FROM skus WHERE id = ?', (int(sku_id_or_slug),)).fetchone()
        if row is not None:
            return row
    return conn.execute('SELECT * FROM skus WHERE slug = ?', (str(sku_id_or_slug),)).fetchone()


def upsert_sku(
    conn: sqlite3.Connection,
    data: dict[str, Any],
    *,
    overwrite_workflow: bool = False,
    commit: bool = True,
) -> int:
    """Insert or update a SKU by `slug`, preserving manual `stage`/`notes` on re-import."""
    slug = str(data['slug']).strip()
    if not slug:
        raise ValueError('SKU 缺少 slug')
    explicit_name = str(data.get('name_zh') or data.get('name') or '').strip()
    name_zh = explicit_name or slug
    stage = str(data.get('stage') or 'inbox').strip()
    if stage not in VALID_STAGES:
        raise ValueError(f'无效的阶段：{stage}，可选：{VALID_STAGES}')

    now = utc_now()
    existing = conn.execute('SELECT * FROM skus WHERE slug = ?', (slug,)).fetchone()
    dims_json = _clean_dimensions_json(data.get('dimensions_cm') if 'dimensions_cm' in data else data.get('dimensions_json'))
    weight_g = _clean_weight_g(data.get('weight_g'))
    pieces = _validate_count(data['pieces_per_selling_unit'], '每套采购件数', 1) if 'pieces_per_selling_unit' in data else None
    units = _validate_count(data['selling_units_per_order'], '每单销售套数', 1) if 'selling_units_per_order' in data else None
    batch = _validate_count(data['batch_sets'], '试水套数', 1) if data.get('batch_sets') not in (None, '') else None
    has_tags = ('tags' in data) or ('tags_json' in data)
    tags_json = _json_or_none(data.get('tags') if 'tags' in data else data.get('tags_json')) if has_tags else None

    if existing is None:
        weight_status = _clean_weight_status(data.get('weight_status'))
        weight_verified_note = _clean_spec_text(data.get('weight_verified_note'))
        weight_verified_at = now if weight_status == 'confirmed' else None
        with conn if commit else nullcontext():
            cur = conn.execute(
                """
                INSERT INTO skus (
                    slug, name_zh, name_en, category, stage, source_channel,
                    weight_g, weight_status, weight_verified_note, weight_verified_at,
                    dimensions_json, pieces_per_selling_unit, selling_units_per_order,
                    batch_sets, has_battery, is_liquid_or_paste, is_magnetic, fragile,
                    regulated_category, spec_material, spec_structure, spec_size,
                    image_url, notes, tags_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    slug,
                    name_zh,
                    data.get('name_en'),
                    str(data.get('category') or 'general').strip() or 'general',
                    stage,
                    str(data.get('source_channel') or 'manual').strip() or 'manual',
                    weight_g,
                    weight_status,
                    weight_verified_note,
                    weight_verified_at,
                    dims_json,
                    pieces if pieces is not None else 1,
                    units if units is not None else 1,
                    batch,
                    int(bool(data.get('has_battery'))),
                    int(bool(data.get('is_liquid_or_paste'))),
                    int(bool(data.get('is_magnetic'))),
                    int(bool(data.get('fragile'))),
                    data.get('regulated_category'),
                    _clean_spec_text(data.get('spec_material')),
                    _clean_spec_text(data.get('spec_structure')),
                    _clean_spec_text(data.get('spec_size')),
                    data.get('image_url'),
                    str(data.get('notes') or ''),
                    tags_json or '[]',
                    now,
                    now,
                ),
            )
            return int(cur.lastrowid)

    # Preserve manual stage & non-empty notes unless overwrite_workflow=True
    next_stage = stage if overwrite_workflow else existing['stage']
    incoming_notes = str(data.get('notes') or '')
    if overwrite_workflow:
        next_notes = incoming_notes
    else:
        next_notes = existing['notes'] if existing['notes'] else incoming_notes

    next_name_zh = explicit_name or existing['name_zh']
    next_name_en = data.get('name_en') if data.get('name_en') is not None else existing['name_en']
    next_spec_mat = _clean_spec_text(data.get('spec_material')) if data.get('spec_material') is not None else existing['spec_material']
    next_spec_str = _clean_spec_text(data.get('spec_structure')) if data.get('spec_structure') is not None else existing['spec_structure']
    next_spec_sz = _clean_spec_text(data.get('spec_size')) if data.get('spec_size') is not None else existing['spec_size']
    next_ppu = pieces if pieces is not None else existing['pieces_per_selling_unit']
    next_upo = units if units is not None else existing['selling_units_per_order']
    spec_changed = (
        next_name_zh != existing['name_zh']
        or next_name_en != existing['name_en']
        or next_spec_mat != existing['spec_material']
        or next_spec_str != existing['spec_structure']
        or next_spec_sz != existing['spec_size']
        or next_ppu != existing['pieces_per_selling_unit']
        or next_upo != existing['selling_units_per_order']
    )
    old_w_val = float(existing['weight_g']) if existing['weight_g'] is not None else None
    weight_changed = (
        (weight_g is not None and weight_g != old_w_val)
        or (dims_json is not None and _norm_dims_for_compare(dims_json) != _norm_dims_for_compare(existing['dimensions_json']))
        or next_ppu != existing['pieces_per_selling_unit']
    )
    prev_ws = str(existing['weight_status'] or 'estimated').strip().lower()
    confirm_weight_change = bool(data.get('confirm_weight_change'))
    has_explicit_ws = 'weight_status' in data and data.get('weight_status') not in (None, '')
    explicit_ws = _clean_weight_status(data.get('weight_status')) if has_explicit_ws else None
    if weight_changed:
        if explicit_ws == 'confirmed' and (prev_ws != 'confirmed' or confirm_weight_change):
            next_ws = 'confirmed'
            next_ws_at = now
        else:
            next_ws = 'estimated'
            next_ws_at = None
    elif explicit_ws is not None:
        next_ws = explicit_ws
        next_ws_at = (existing['weight_verified_at'] or now) if next_ws == 'confirmed' else None
    else:
        next_ws = prev_ws
        next_ws_at = existing['weight_verified_at']

    with conn if commit else nullcontext():
        conn.execute(
            """
            UPDATE skus SET
                name_zh = ?,
                name_en = COALESCE(?, name_en),
                category = COALESCE(?, category),
                stage = ?,
                weight_g = COALESCE(?, weight_g),
                weight_status = ?,
                weight_verified_note = COALESCE(?, weight_verified_note),
                weight_verified_at = ?,
                dimensions_json = COALESCE(?, dimensions_json),
                pieces_per_selling_unit = COALESCE(?, pieces_per_selling_unit),
                selling_units_per_order = COALESCE(?, selling_units_per_order),
                batch_sets = COALESCE(?, batch_sets),
                has_battery = ?,
                is_liquid_or_paste = ?,
                is_magnetic = ?,
                fragile = ?,
                regulated_category = COALESCE(?, regulated_category),
                spec_material = COALESCE(?, spec_material),
                spec_structure = COALESCE(?, spec_structure),
                spec_size = COALESCE(?, spec_size),
                image_url = COALESCE(?, image_url),
                notes = ?,
                tags_json = COALESCE(?, tags_json),
                updated_at = ?
            WHERE id = ?
            """,
            (
                next_name_zh,
                data.get('name_en'),
                data.get('category'),
                next_stage,
                weight_g,
                next_ws,
                _clean_spec_text(data.get('weight_verified_note')),
                next_ws_at,
                dims_json,
                pieces,
                units,
                batch,
                int(bool(data.get('has_battery'))) if 'has_battery' in data else existing['has_battery'],
                int(bool(data.get('is_liquid_or_paste'))) if 'is_liquid_or_paste' in data else existing['is_liquid_or_paste'],
                int(bool(data.get('is_magnetic'))) if 'is_magnetic' in data else existing['is_magnetic'],
                int(bool(data.get('fragile'))) if 'fragile' in data else existing['fragile'],
                data.get('regulated_category'),
                _clean_spec_text(data.get('spec_material')),
                _clean_spec_text(data.get('spec_structure')),
                _clean_spec_text(data.get('spec_size')),
                data.get('image_url'),
                next_notes,
                tags_json,
                now,
                existing['id'],
            ),
        )
        if spec_changed:
            _invalidate_sku_spec_confirmations(conn, int(existing['id']))
    return int(existing['id'])


def sales_calendar_date(value: datetime | str) -> date:
    """Interpret observation times in the workbench's UTC+8 business calendar."""
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    return dt.astimezone(SALES_CALENDAR_TZ).date() if dt.tzinfo is not None else dt.date()


def _validate_sales_window_end(raw_cutoff: str, obs_ref: str) -> str:
    text = str(raw_cutoff).strip()
    try:
        cutoff_date = sales_calendar_date(text)
    except ValueError:
        raise ValueError(f'无效的销量统计截止日：{raw_cutoff}（请使用 YYYY-MM-DD 格式）') from None
    try:
        obs_date = sales_calendar_date(obs_ref)
    except ValueError:
        obs_date = datetime.now(SALES_CALENDAR_TZ).date()
    if cutoff_date > obs_date:
        raise ValueError(f'销量统计截止日 ({text}) 不能晚于观测日期 ({obs_date.isoformat()})')
    return text


def _validate_count(value: Any, label: str, minimum: int) -> int:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        number = Decimal(-1)
    if not number.is_finite() or not minimum <= number <= 2**63 - 1 or number != number.to_integral_value():
        raise ValueError(f'{label}须为大于等于 {minimum} 的有效整数')
    return int(number)


def upsert_market_listing(
    conn: sqlite3.Connection, sku_id: int, data: dict[str, Any], *, commit: bool = True,
    replace_sales: bool = False,
    default_evidence_dates: bool = True,
) -> int:
    """Upsert a listing, optionally refreshing same-source sales as one observation."""
    from .importer import MARKET_CURRENCIES
    from .rates import PRICE_CONFIDENCE_VALUES, _parse_retail_price_input

    market = str(data['market']).strip().upper()
    platform = str(data['platform']).strip().lower()
    expected_currency = MARKET_CURRENCIES.get(market)
    reported_currency = str(data.get('currency') or '').strip().upper() or None
    if expected_currency and reported_currency and reported_currency != expected_currency:
        raise ValueError(f'售价币种 {reported_currency} 与站点 {market} 的本币 {expected_currency} 不符')
    ext_key = str(data.get('external_key') or data.get('url') or f'{platform}:{market}:{data.get("price_local", "")}').strip()
    incoming_source = str(data.get('source') or 'manual').strip() or 'manual'
    explicit_obs = str(data.get('observed_at') or '').strip() or None
    price_val = str(data['price_local']).strip() if data.get('price_local') not in (None, '') else None
    price_confidence = str(data.get('price_confidence') or 'unverified_listing').strip()
    if price_confidence not in PRICE_CONFIDENCE_VALUES:
        raise ValueError('售价核实状态无效')
    parsed_price = None
    range_text = None
    if price_val is not None:
        try:
            parsed_price, _, range_text = _parse_retail_price_input(price_val, expected_currency=expected_currency)
        except InvalidOperation:
            raise ValueError('当地售价须为大于 0 的有效价格或价格区间') from None
        if parsed_price is None:
            raise ValueError('当地售价须为大于 0 的有效价格或价格区间')
    if price_confidence == 'verified_variant':
        if parsed_price is None or range_text:
            raise ValueError('确认变体售价时必须同时提交大于 0 的单一有效当地售价')
        price_val = str(parsed_price)
    sales_val = _validate_count(data['monthly_sales'], '月销量', 0) if data.get('monthly_sales') not in (None, '') else None
    raw_price_obs = str(data.get('price_observed_at') or '').strip() or None
    raw_sales_obs = str(data.get('sales_observed_at') or '').strip() or None
    if default_evidence_dates:
        now = explicit_obs or utc_now()
        price_obs = raw_price_obs or (now if price_val is not None else None)
        sales_obs = raw_sales_obs or (now if sales_val is not None else None)
    else:
        price_obs = (raw_price_obs or explicit_obs) if price_val is not None else None
        sales_obs = (raw_sales_obs or explicit_obs) if sales_val is not None else None
        now = explicit_obs or price_obs or sales_obs or utc_now()
    incoming_raw_val = data.get('raw')
    incoming_raw = _parse_raw_dict(incoming_raw_val)
    explicit_cutoff = str(
        data.get('sales_window_end')
        or data.get('sales_as_of')
        or incoming_raw.get('sales_window_end')
        or incoming_raw.get('sales_as_of')
        or ''
    ).strip() or None
    if explicit_cutoff is not None:
        if sales_val is None:
            if default_evidence_dates:
                raise ValueError('更新销量统计截止日时必须同时提交对应的月销数据')
            explicit_cutoff = None
        elif default_evidence_dates:
            explicit_cutoff = _validate_sales_window_end(explicit_cutoff, sales_obs or now)
    refresh_sales = replace_sales and any(
        data.get(field) not in (None, '') for field in ('monthly_sales', 'sales_raw', 'sales_period')
    )
    with conn if commit else nullcontext():
        existing_row = conn.execute(
            'SELECT source, raw_json, sales_window_end FROM market_listings '
            'WHERE sku_id=? AND market=? AND platform=? AND external_key=?',
            (sku_id, market, platform, ext_key),
        ).fetchone()
        existing_src = str(existing_row['source'] or '').strip().lower() if existing_row is not None else ''
        if (
            existing_row is not None
            and incoming_source.lower() == 'manual'
            and (
                existing_src in ('apify', 'apify_reverse', 'browser_helper')
                or ext_key.startswith(('apify:', 'browser:'))
            )
        ):
            raise ValueError('人工核价不可覆盖原始采集/导入观测行，请使用独立的 manual: external_key')
        raw_payload: Any = incoming_raw_val
        if existing_row is not None:
            existing_raw = _parse_raw_dict(existing_row['raw_json'])
            if incoming_source == existing_src == 'manual':
                if 'notes' in incoming_raw:
                    incoming_raw = {**existing_raw, **incoming_raw}
                    raw_payload = incoming_raw
                elif incoming_raw and 'notes' in existing_raw:
                    incoming_raw = {**incoming_raw, 'notes': existing_raw['notes']}
                    raw_payload = incoming_raw
            if sales_val is None and not refresh_sales and explicit_cutoff is None:
                if incoming_raw:
                    merged_raw = dict(incoming_raw)
                    for k in ('sales_window_end', 'sales_as_of'):
                        if k in existing_raw and k not in merged_raw:
                            merged_raw[k] = existing_raw[k]
                    raw_payload = merged_raw
            elif sales_val is not None and explicit_cutoff is None:
                if incoming_raw:
                    cleaned_raw = {k: v for k, v in incoming_raw.items() if k not in ('sales_window_end', 'sales_as_of')}
                    raw_payload = cleaned_raw or None
                elif 'sales_window_end' in existing_raw or 'sales_as_of' in existing_raw:
                    cleaned_raw = {k: v for k, v in existing_raw.items() if k not in ('sales_window_end', 'sales_as_of')}
                    raw_payload = cleaned_raw
        conn.execute(
            """
            INSERT INTO market_listings (
                sku_id, market, platform, external_key, title, url, image_url, currency,
                price_local, price_confidence, monthly_sales, sales_raw, sales_period,
                rating, shop_name, source, is_primary, observed_at, price_observed_at,
                sales_observed_at, sales_window_end, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sku_id, market, platform, external_key) DO UPDATE SET
                title = COALESCE(excluded.title, title),
                url = COALESCE(excluded.url, url),
                image_url = COALESCE(excluded.image_url, image_url),
                currency = COALESCE(excluded.currency, currency),
                price_local = CASE
                    WHEN price_confidence = 'verified_variant' AND excluded.price_confidence != 'verified_variant' THEN price_local
                    ELSE COALESCE(excluded.price_local, price_local) END,
                price_confidence = CASE
                    WHEN price_confidence = 'verified_variant' AND excluded.price_confidence != 'verified_variant' THEN price_confidence
                    ELSE excluded.price_confidence END,
                monthly_sales = CASE WHEN ? AND excluded.source = source THEN excluded.monthly_sales
                    ELSE COALESCE(excluded.monthly_sales, monthly_sales) END,
                sales_raw = CASE WHEN ? AND excluded.source = source THEN excluded.sales_raw
                    ELSE COALESCE(excluded.sales_raw, sales_raw) END,
                sales_period = CASE WHEN ? AND excluded.source = source THEN excluded.sales_period
                    ELSE COALESCE(excluded.sales_period, sales_period) END,
                rating = COALESCE(excluded.rating, rating),
                shop_name = COALESCE(excluded.shop_name, shop_name),
                source = CASE
                    WHEN price_confidence = 'verified_variant' AND excluded.price_confidence != 'verified_variant' THEN source
                    ELSE excluded.source END,
                is_primary = MAX(is_primary, excluded.is_primary),
                observed_at = CASE
                    WHEN price_confidence = 'verified_variant' AND excluded.price_confidence != 'verified_variant' THEN observed_at
                    ELSE excluded.observed_at END,
                price_observed_at = CASE
                    WHEN price_confidence = 'verified_variant' AND excluded.price_confidence != 'verified_variant' THEN price_observed_at
                    WHEN excluded.price_local IS NOT NULL THEN excluded.price_observed_at
                    ELSE price_observed_at END,
                sales_observed_at = CASE
                    WHEN ? AND excluded.source = source THEN CASE
                        WHEN excluded.monthly_sales IS NOT NULL THEN excluded.sales_observed_at
                        ELSE NULL END
                    WHEN excluded.monthly_sales IS NOT NULL THEN excluded.sales_observed_at
                    ELSE sales_observed_at END,
                sales_window_end = CASE
                    WHEN ? AND excluded.source = source THEN CASE
                        WHEN excluded.monthly_sales IS NOT NULL THEN excluded.sales_window_end
                        ELSE NULL END
                    WHEN excluded.monthly_sales IS NOT NULL THEN excluded.sales_window_end
                    ELSE sales_window_end END,
                raw_json = CASE
                    WHEN price_confidence = 'verified_variant' AND excluded.price_confidence != 'verified_variant' THEN raw_json
                    ELSE COALESCE(excluded.raw_json, raw_json) END
            WHERE NOT (? AND excluded.source != source
                AND excluded.monthly_sales IS NULL AND monthly_sales IS NOT NULL)
            """,
            (
                sku_id,
                market,
                platform,
                ext_key,
                data.get('title'),
                data.get('url'),
                data.get('image_url'),
                reported_currency,
                price_val,
                price_confidence,
                sales_val,
                data.get('sales_raw'),
                data.get('sales_period'),
                float(data['rating']) if data.get('rating') is not None else None,
                data.get('shop_name'),
                str(data.get('source') or 'manual'),
                int(bool(data.get('is_primary'))),
                now,
                price_obs,
                sales_obs,
                explicit_cutoff,
                _json_or_none(raw_payload),
                refresh_sales,
                refresh_sales,
                refresh_sales,
                refresh_sales,
                refresh_sales,
                replace_sales,
            ),
        )
        row = conn.execute(
            'SELECT id FROM market_listings WHERE sku_id=? AND market=? AND platform=? AND external_key=?',
            (sku_id, market, platform, ext_key),
        ).fetchone()
    return int(row['id'])


def apify_ingest_listings(
    conn: sqlite3.Connection, items: list[dict[str, Any]], *, target_sku_id: int | None = None,
) -> set[int]:
    """Import normalized Apify listings without disturbing existing SKU metadata or human observations."""
    sku_ids: set[int] = set()
    now = utc_now()
    source = 'apify' if target_sku_id is None else 'apify_reverse'
    with conn:
        for item in items:
            sku_id = target_sku_id
            if sku_id is None:
                conn.execute(
                    '''
                    INSERT INTO skus (slug, name_zh, stage, source_channel, image_url, created_at, updated_at)
                    VALUES (?, ?, 'sourcing', 'apify', ?, ?, ?)
                    ON CONFLICT(slug) DO NOTHING
                    ''',
                    (item['slug'], item['title'], item['image_url'], now, now),
                )
                sku_id = int(conn.execute('SELECT id FROM skus WHERE slug = ?', (item['slug'],)).fetchone()['id'])
            obs_ts = _apify_utc(item['observed_at'])
            price_obs = obs_ts if item.get('price_local') not in (None, '') else None
            sales_obs = obs_ts if item.get('monthly_sales') is not None else None
            raw_d = _parse_raw_dict(item.get('raw'))
            sales_cutoff = str(raw_d.get('sales_window_end') or raw_d.get('sales_as_of') or '').strip() or None
            conn.execute(
                '''
                INSERT INTO market_listings (
                    sku_id, market, platform, external_key, title, url, image_url, currency,
                    price_local, price_confidence, monthly_sales, sales_raw, sales_period,
                    source, observed_at, price_observed_at, sales_observed_at, sales_window_end, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sku_id, market, platform, external_key) DO UPDATE SET
                    title = excluded.title,
                    url = COALESCE(excluded.url, market_listings.url),
                    image_url = COALESCE(excluded.image_url, market_listings.image_url),
                    currency = excluded.currency,
                    price_local = excluded.price_local,
                    price_confidence = excluded.price_confidence,
                    monthly_sales = excluded.monthly_sales,
                    sales_raw = excluded.sales_raw,
                    sales_period = excluded.sales_period,
                    observed_at = excluded.observed_at,
                    price_observed_at = CASE
                        WHEN excluded.price_local IS NOT NULL THEN excluded.price_observed_at
                        ELSE market_listings.price_observed_at END,
                    sales_observed_at = CASE
                        WHEN excluded.monthly_sales IS NOT NULL THEN excluded.sales_observed_at
                        ELSE NULL END,
                    sales_window_end = CASE
                        WHEN excluded.monthly_sales IS NOT NULL THEN excluded.sales_window_end
                        ELSE NULL END,
                    raw_json = COALESCE(excluded.raw_json, market_listings.raw_json)
                WHERE market_listings.source = excluded.source
                  AND market_listings.price_confidence != 'verified_variant'
                  AND excluded.observed_at > market_listings.observed_at
                ''',
                (
                    sku_id, item['market'], item['platform'], item['external_key'], item['title'],
                    item['url'], item['image_url'], item['currency'], item['price_local'],
                    item['price_confidence'], item['monthly_sales'], item['sales_raw'],
                    'monthly' if item['monthly_sales'] is not None else None, source, obs_ts,
                    price_obs, sales_obs, sales_cutoff, _json_or_none(item.get('raw')),
                ),
            )
            sku_ids.add(sku_id)
    return sku_ids


def _clean_freight_cny(value: Any) -> str | None:
    if value is None or str(value).strip() == '':
        return None
    try:
        dec = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise ValueError(f'无效的国内整批运费：{value}') from exc
    if dec < 0:
        raise ValueError('国内整批运费不能为负数')
    return str(dec.quantize(Decimal('0.01')))


def _clean_freight_status(value: Any, *, batch_freight_cny: str | None, notes: str | None) -> str:
    if value is not None and str(value).strip() != '':
        status = str(value).strip().lower()
        if status not in VALID_FREIGHT_STATUSES:
            raise ValueError(f'不支持的运费口径：{value}（允许：{", ".join(VALID_FREIGHT_STATUSES)}）')
        return status
    if batch_freight_cny is not None and FREIGHT_STARTING_RE.search(str(notes or '')):
        return 'starting_from'
    return 'estimated'


def _clean_freight_warehouse(value: Any) -> str | None:
    if value is None or str(value).strip() == '':
        return None
    wh = str(value).strip().lower()
    if wh not in VALID_FREIGHT_WAREHOUSES:
        raise ValueError(f'不支持的收货仓：{value}（允许：{", ".join(VALID_FREIGHT_WAREHOUSES)}）')
    return wh


def _clean_freight_quantity(value: Any) -> int | None:
    if value is None or str(value).strip() == '':
        return None
    try:
        qty = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'无效的运费对应件数：{value}') from exc
    if qty < 1:
        raise ValueError('运费对应件数必须为正整数')
    return qty


def _clean_spec_verified_status(value: Any) -> str:
    if value is None or str(value).strip() == '':
        return 'unverified'
    status = str(value).strip().lower()
    if status not in VALID_SPEC_VERIFIED_STATUSES:
        raise ValueError(f'不支持的规格确认状态：{value}（允许：{", ".join(VALID_SPEC_VERIFIED_STATUSES)}）')
    return status


def _clean_packed_weight_g(value: Any) -> float | None:
    return _clean_weight_g(value, '报价含包装克重')


def _has_other_confirmed_weight_quote(conn: sqlite3.Connection, sku_id: int, quote_id: int | None) -> bool:
    row = conn.execute(
        "SELECT 1 FROM supplier_quotes WHERE sku_id = ? AND weight_status = 'confirmed' AND id != ? LIMIT 1",
        (int(sku_id), int(quote_id) if quote_id is not None else -1),
    ).fetchone()
    return row is not None


def _sync_sku_weight_for_selected_quote(
    conn: sqlite3.Connection,
    sku_id: int,
    quote_id: int,
    *,
    prev_quote_id: int | None = None,
) -> None:
    sku = conn.execute('SELECT * FROM skus WHERE id = ?', (int(sku_id),)).fetchone()
    if sku is None:
        return
    if (
        prev_quote_id is not None
        and int(prev_quote_id) != int(quote_id)
        and str(sku['weight_status'] or '').lower() == 'confirmed'
        and sku['weight_verified_quote_id'] == int(prev_quote_id)
        and _has_complete_package_measurement(sku['weight_g'], sku['dimensions_json'])
    ):
        prev_q = conn.execute(
            'SELECT * FROM supplier_quotes WHERE id = ? AND sku_id = ?',
            (int(prev_quote_id), int(sku_id)),
        ).fetchone()
        if prev_q is not None and not prev_q['weight_status']:
            pw = prev_q['packed_weight_g'] if prev_q['packed_weight_g'] is not None else sku['weight_g']
            pd = prev_q['package_dimensions_json'] or sku['dimensions_json']
            pfp = compute_quote_weight_fingerprint(sku, prev_q, pw, pd)
            conn.execute(
                "UPDATE supplier_quotes SET packed_weight_g = COALESCE(packed_weight_g, ?), "
                "package_dimensions_json = COALESCE(package_dimensions_json, ?), weight_status = 'confirmed', "
                "weight_verified_note = COALESCE(weight_verified_note, ?), "
                "weight_verified_at = COALESCE(weight_verified_at, ?), "
                "weight_verified_fingerprint = COALESCE(weight_verified_fingerprint, ?) WHERE id = ?",
                (pw, pd, sku['weight_verified_note'], sku['weight_verified_at'], pfp, int(prev_quote_id)),
            )
            conn.execute(
                'UPDATE skus SET weight_verified_quote_id = ?, weight_verified_fingerprint = ? WHERE id = ?',
                (int(prev_quote_id), pfp, int(sku_id)),
            )
            sku = conn.execute('SELECT * FROM skus WHERE id = ?', (int(sku_id),)).fetchone()
    quote = conn.execute(
        'SELECT * FROM supplier_quotes WHERE id = ? AND sku_id = ?',
        (int(quote_id), int(sku_id)),
    ).fetchone()
    if quote is None:
        return
    has_other = _has_other_confirmed_weight_quote(conn, int(sku_id), int(quote_id))
    ev = resolve_quote_weight_evidence(sku, quote, has_other_confirmed_quote=has_other)
    new_w = quote['packed_weight_g'] if quote['packed_weight_g'] is not None else sku['weight_g']
    new_dims = quote['package_dimensions_json'] if quote['package_dimensions_json'] else sku['dimensions_json']
    if ev['weight_status'] == 'confirmed':
        fp = quote['weight_verified_fingerprint'] or compute_quote_weight_fingerprint(sku, quote, new_w, new_dims)
        conn.execute(
            "UPDATE skus SET weight_g = ?, dimensions_json = ?, weight_status = 'confirmed', "
            "weight_verified_at = ?, weight_verified_note = ?, "
            "weight_verified_quote_id = ?, weight_verified_fingerprint = ? WHERE id = ?",
            (new_w, new_dims, ev['weight_verified_at'] or sku['weight_verified_at'], ev['weight_verified_note'], int(quote_id), fp, int(sku_id)),
        )
    else:
        conn.execute(
            "UPDATE skus SET weight_g = ?, dimensions_json = ?, weight_status = 'estimated', "
            "weight_verified_at = NULL WHERE id = ?",
            (new_w, new_dims, int(sku_id)),
        )


def upsert_supplier_quote(
    conn: sqlite3.Connection, sku_id: int, data: dict[str, Any], *, commit: bool = True,
    replace_freight: bool = False,
) -> int:
    """Idempotently insert or update a domestic supplier quote for a SKU."""
    platform = str(data.get('platform') or '1688').strip().lower()
    price_str = str(data['piece_price_cny']).strip()
    try:
        price = Decimal(price_str)
    except InvalidOperation:
        price = Decimal(0)
    if not price.is_finite() or price <= 0:
        raise ValueError('采购单价须为大于 0 的有效金额')
    moq = _validate_count(data['moq_pieces'], '起订量', 1) if data.get('moq_pieces') not in (None, '') else 1
    supplier_name = _clean_spec_text(data.get('supplier_name') or data.get('name'))
    supplier_key = supplier_name.casefold() if supplier_name and supplier_name != '手工录入' else None
    ext_key = str(data.get('external_key') or data.get('url') or data.get('id') or '').strip()
    if not ext_key:
        legacy_key = f'{platform}:{price_str}'
        ext_key = f'{platform}:{supplier_key}:{price_str}' if supplier_key else legacy_key
        if supplier_key:
            existing = conn.execute(
                'SELECT supplier_name FROM supplier_quotes WHERE sku_id=? AND platform=? AND external_key=?',
                (sku_id, platform, legacy_key),
            ).fetchone()
            existing_name = _clean_spec_text(existing['supplier_name']) if existing else None
            if existing_name and existing_name.casefold() == supplier_key:
                ext_key = legacy_key
    now = str(data.get('observed_at') or utc_now())
    notes = data.get('notes')
    batch_freight = _clean_freight_cny(data.get('batch_freight_cny'))
    has_explicit_fs = 'freight_status' in data and data.get('freight_status') not in (None, '')
    freight_status = _clean_freight_status(
        data.get('freight_status') if has_explicit_fs else None,
        batch_freight_cny=batch_freight,
        notes=notes,
    )
    freight_qty = _clean_freight_quantity(data.get('freight_quantity'))
    freight_wh = _clean_freight_warehouse(data.get('freight_warehouse_id'))
    freight_dest = _clean_spec_text(data.get('freight_destination_text'))
    has_packed_w = ('packed_weight_g' in data and data.get('packed_weight_g') not in (None, '')) or (
        'weight_g' in data and data.get('weight_g') not in (None, '')
    )
    packed_w = _clean_packed_weight_g(
        data.get('packed_weight_g') if 'packed_weight_g' in data else data.get('weight_g')
    ) if has_packed_w else None
    has_pkg_dims = ('package_dimensions_cm' in data and data.get('package_dimensions_cm') not in (None, '')) or (
        'dimensions_cm' in data and data.get('dimensions_cm') not in (None, '')
    )
    pkg_dims_json = _json_or_none(
        data.get('package_dimensions_cm') if 'package_dimensions_cm' in data else data.get('dimensions_cm')
    ) if has_pkg_dims else None
    has_explicit_ws = 'weight_status' in data and data.get('weight_status') not in (None, '')
    q_weight_status = _clean_weight_status(data.get('weight_status')) if has_explicit_ws else None
    q_weight_note = _clean_spec_text(data.get('weight_verified_note')) if 'weight_verified_note' in data else None
    q_weight_at = now if q_weight_status == 'confirmed' else None
    has_explicit_sv = 'spec_verified_status' in data and data.get('spec_verified_status') not in (None, '')
    spec_verified_status = _clean_spec_verified_status(data.get('spec_verified_status')) if has_explicit_sv else 'unverified'
    spec_verified_note = _clean_spec_text(data.get('spec_verified_note'))
    spec_verified_at = (
        str(data.get('spec_verified_at') or now)
        if spec_verified_status in ('confirmed_same', 'mismatch')
        else None
    )
    existing_q = conn.execute(
        'SELECT * FROM supplier_quotes WHERE sku_id=? AND platform=? AND external_key=?',
        (sku_id, platform, ext_key),
    ).fetchone()
    # A new confirmation must use the scope supplied with it.
    replace_freight_scope = replace_freight or freight_status == 'confirmed' or (
        batch_freight is not None and batch_freight != _row_field(existing_q, 'batch_freight_cny')
    )
    if q_weight_status == 'confirmed':
        quote_weight = packed_w
        quote_dims = pkg_dims_json
        if 'packed_weight_g' not in data and 'weight_g' not in data:
            quote_weight = _row_field(existing_q, 'packed_weight_g')
        if 'package_dimensions_cm' not in data and 'dimensions_cm' not in data:
            quote_dims = _row_field(existing_q, 'package_dimensions_json')
        if not _has_complete_package_measurement(quote_weight, quote_dims):
            raise ValueError('确认实测需填写当前报价的含包装克重和包装长、宽、高')
    resolved_target_listing: dict[str, Any] | None = None
    if has_explicit_sv:
        target_hint = _extract_quote_target_hint(data, allow_bare_platform=False)
        resolved_target_listing = _resolve_target_listing(
            conn,
            sku_id,
            target_hint,
            require_explicit_if_multi=(spec_verified_status in ('confirmed_same', 'mismatch')),
        )
    with conn if commit else nullcontext():
        conn.execute(
            """
            INSERT INTO supplier_quotes (
                sku_id, platform, external_key, supplier_name, url, image_url,
                piece_price_cny, moq_pieces, province, batch_freight_cny,
                freight_status, freight_quantity, freight_warehouse_id, freight_destination_text,
                spec_verified_status, spec_verified_note, spec_verified_at,
                packed_weight_g, package_dimensions_json, weight_status, weight_verified_note, weight_verified_at,
                is_selected, notes, observed_at, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sku_id, platform, external_key) DO UPDATE SET
                supplier_name = COALESCE(excluded.supplier_name, supplier_name),
                url = COALESCE(excluded.url, url),
                image_url = COALESCE(excluded.image_url, image_url),
                piece_price_cny = excluded.piece_price_cny,
                moq_pieces = excluded.moq_pieces,
                province = COALESCE(excluded.province, province),
                batch_freight_cny = CASE WHEN ? THEN excluded.batch_freight_cny ELSE COALESCE(excluded.batch_freight_cny, batch_freight_cny) END,
                freight_status = CASE WHEN ? THEN excluded.freight_status ELSE freight_status END,
                freight_quantity = CASE WHEN ? THEN excluded.freight_quantity ELSE COALESCE(excluded.freight_quantity, freight_quantity) END,
                freight_warehouse_id = CASE WHEN ? THEN excluded.freight_warehouse_id ELSE COALESCE(excluded.freight_warehouse_id, freight_warehouse_id) END,
                freight_destination_text = CASE WHEN ? THEN excluded.freight_destination_text ELSE COALESCE(excluded.freight_destination_text, freight_destination_text) END,
                spec_verified_status = CASE WHEN ? THEN excluded.spec_verified_status ELSE spec_verified_status END,
                spec_verified_note = COALESCE(excluded.spec_verified_note, spec_verified_note),
                spec_verified_at = CASE WHEN ? THEN excluded.spec_verified_at ELSE spec_verified_at END,
                packed_weight_g = COALESCE(excluded.packed_weight_g, packed_weight_g),
                package_dimensions_json = COALESCE(excluded.package_dimensions_json, package_dimensions_json),
                weight_status = CASE WHEN ? THEN excluded.weight_status ELSE weight_status END,
                weight_verified_note = COALESCE(excluded.weight_verified_note, weight_verified_note),
                weight_verified_at = CASE WHEN ? THEN excluded.weight_verified_at ELSE weight_verified_at END,
                is_selected = MAX(is_selected, excluded.is_selected),
                notes = COALESCE(excluded.notes, notes),
                observed_at = excluded.observed_at,
                raw_json = COALESCE(excluded.raw_json, raw_json)
            """,
            (
                sku_id,
                platform,
                ext_key,
                supplier_name,
                data.get('url'),
                data.get('image_url'),
                price_str,
                moq,
                data.get('province'),
                batch_freight,
                freight_status,
                freight_qty,
                freight_wh,
                freight_dest,
                spec_verified_status,
                spec_verified_note,
                spec_verified_at,
                packed_w,
                pkg_dims_json,
                q_weight_status,
                q_weight_note,
                q_weight_at,
                int(bool(data.get('is_selected'))),
                notes,
                now,
                _json_or_none(data.get('raw')),
                replace_freight,
                replace_freight or has_explicit_fs or batch_freight is not None,
                replace_freight_scope,
                replace_freight_scope,
                replace_freight_scope,
                1 if has_explicit_sv else 0,
                1 if has_explicit_sv else 0,
                1 if has_explicit_ws else 0,
                1 if has_explicit_ws else 0,
            ),
        )
        row = conn.execute(
            'SELECT * FROM supplier_quotes WHERE sku_id=? AND platform=? AND external_key=?',
            (sku_id, platform, ext_key),
        ).fetchone()
        sku_row = conn.execute('SELECT * FROM skus WHERE id = ?', (sku_id,)).fetchone()
        if row is not None and sku_row is not None:
            qid = int(row['id'])
            if has_explicit_sv:
                if resolved_target_listing is not None:
                    _upsert_quote_spec_verification(
                        conn,
                        sku_id,
                        qid,
                        sku_row,
                        row,
                        spec_verified_status,
                        target_listing=resolved_target_listing,
                        note=spec_verified_note,
                        has_note=('spec_verified_note' in data and data.get('spec_verified_note') is not None),
                        verified_at=(row['spec_verified_at'] or now) if spec_verified_status in ('confirmed_same', 'mismatch') else None,
                    )
                    _sync_quote_scalar_spec_fields(conn, sku_id, qid)
                elif spec_verified_status in ('confirmed_same', 'mismatch'):
                    fp, snap_obj = compute_spec_verify_fingerprint(sku_row, row, None)
                    conn.execute(
                        'UPDATE supplier_quotes SET spec_verified_fingerprint = ?, spec_verified_snapshot_json = ? WHERE id = ?',
                        (fp, json.dumps(snap_obj, ensure_ascii=False), qid),
                    )
                else:
                    conn.execute(
                        'UPDATE supplier_quotes SET spec_verified_fingerprint = NULL, spec_verified_snapshot_json = NULL WHERE id = ?',
                        (qid,),
                    )
            elif existing_q is not None:
                v_rows = conn.execute(
                    "SELECT * FROM quote_spec_verifications WHERE quote_id = ? AND status IN ('confirmed_same', 'mismatch')",
                    (qid,),
                ).fetchall()
                changed_any = False
                for vr in v_rows:
                    ref_listing = None
                    if vr['market_listing_id'] is not None:
                        ref_listing = conn.execute(
                            'SELECT * FROM market_listings WHERE id = ? AND sku_id = ?',
                            (int(vr['market_listing_id']), sku_id),
                        ).fetchone()
                    if ref_listing is None:
                        ref_listing = _match_listing_for_migration(
                            conn, sku_id, str(vr['market']), str(vr['platform']), str(vr['target_key'] or ''),
                        )
                    old_fp, _ = compute_spec_verify_fingerprint(sku_row, existing_q, ref_listing)
                    new_fp, _ = compute_spec_verify_fingerprint(sku_row, row, ref_listing)
                    if old_fp != new_fp:
                        conn.execute(
                            "UPDATE quote_spec_verifications SET status = 'unverified', "
                            "fingerprint = NULL, verified_at = NULL WHERE id = ?",
                            (int(vr['id']),),
                        )
                        changed_any = True
                if changed_any:
                    _sync_quote_scalar_spec_fields(conn, sku_id, qid)
                elif not v_rows and existing_q['spec_verified_status'] == 'confirmed_same':
                    prim_listing = _primary_listing_for_sku(conn, sku_id)
                    old_fp, _ = compute_spec_verify_fingerprint(sku_row, existing_q, prim_listing)
                    new_fp, _ = compute_spec_verify_fingerprint(sku_row, row, prim_listing)
                    if old_fp != new_fp:
                        conn.execute(
                            "UPDATE supplier_quotes SET spec_verified_status = 'unverified', "
                            "spec_verified_fingerprint = NULL, spec_verified_at = NULL WHERE id = ?",
                            (qid,),
                        )
            q_count = int(conn.execute('SELECT COUNT(*) FROM supplier_quotes WHERE sku_id = ?', (sku_id,)).fetchone()[0])
            if q_weight_status == 'confirmed':
                w_fp = compute_quote_weight_fingerprint(sku_row, row, row['packed_weight_g'], row['package_dimensions_json'])
                conn.execute(
                    'UPDATE supplier_quotes SET weight_verified_fingerprint = ? WHERE id = ?',
                    (w_fp, qid),
                )
                if int(row['is_selected'] or 0) == 1 or q_count == 1:
                    _sync_sku_weight_for_selected_quote(conn, sku_id, qid)
            elif (
                not has_explicit_ws
                and not has_packed_w
                and not has_pkg_dims
                and existing_q is None
                and q_count == 1
                and str(sku_row['weight_status'] or '').lower() == 'confirmed'
                and sku_row['weight_verified_quote_id'] is None
                and _has_complete_package_measurement(sku_row['weight_g'], sku_row['dimensions_json'])
            ):
                eff_w = sku_row['weight_g']
                eff_d = sku_row['dimensions_json']
                w_fp = compute_quote_weight_fingerprint(sku_row, row, eff_w, eff_d)
                conn.execute(
                    "UPDATE supplier_quotes SET packed_weight_g = ?, package_dimensions_json = ?, "
                    "weight_status = 'confirmed', weight_verified_note = ?, weight_verified_at = ?, "
                    "weight_verified_fingerprint = ? WHERE id = ?",
                    (eff_w, eff_d, sku_row['weight_verified_note'], sku_row['weight_verified_at'], w_fp, qid),
                )
                conn.execute(
                    'UPDATE skus SET weight_verified_quote_id = ?, weight_verified_fingerprint = ? WHERE id = ?',
                    (qid, w_fp, sku_id),
                )
    return int(row['id'])


def update_quote_verification(
    conn: sqlite3.Connection,
    sku_id: int,
    quote_id: int,
    patch: dict[str, Any],
    *,
    commit: bool = True,
) -> dict[str, Any] | None:
    """Update freight confirmation fields and/or manual spec verification on a supplier quote."""
    existing = conn.execute(
        'SELECT * FROM supplier_quotes WHERE id = ? AND sku_id = ?',
        (int(quote_id), int(sku_id)),
    ).fetchone()
    if existing is None:
        return None
    updates: dict[str, Any] = {}
    if 'batch_freight_cny' in patch:
        updates['batch_freight_cny'] = _clean_freight_cny(patch.get('batch_freight_cny'))
    if 'freight_status' in patch:
        bf = updates.get('batch_freight_cny', existing['batch_freight_cny'])
        updates['freight_status'] = _clean_freight_status(
            patch.get('freight_status'), batch_freight_cny=bf, notes=existing['notes'],
        )
    elif 'batch_freight_cny' in updates and updates['batch_freight_cny'] != existing['batch_freight_cny']:
        updates['freight_status'] = _clean_freight_status(
            None, batch_freight_cny=updates['batch_freight_cny'], notes=existing['notes'],
        )
    if 'freight_quantity' in patch:
        updates['freight_quantity'] = _clean_freight_quantity(patch.get('freight_quantity'))
    if 'freight_warehouse_id' in patch:
        updates['freight_warehouse_id'] = _clean_freight_warehouse(patch.get('freight_warehouse_id'))
    if 'freight_destination_text' in patch:
        updates['freight_destination_text'] = _clean_spec_text(patch.get('freight_destination_text'))
    q_weight_changed = False
    if 'packed_weight_g' in patch or 'weight_g' in patch:
        raw_pw = patch.get('packed_weight_g') if 'packed_weight_g' in patch else patch.get('weight_g')
        new_pw = _clean_packed_weight_g(raw_pw)
        if new_pw != (float(existing['packed_weight_g']) if existing['packed_weight_g'] is not None else None):
            q_weight_changed = True
        updates['packed_weight_g'] = new_pw
    if 'package_dimensions_cm' in patch or 'dimensions_cm' in patch:
        raw_pd = patch.get('package_dimensions_cm') if 'package_dimensions_cm' in patch else patch.get('dimensions_cm')
        new_pd = _clean_dimensions_json(raw_pd)
        if _norm_dims_for_compare(raw_pd) != _norm_dims_for_compare(existing['package_dimensions_json']):
            q_weight_changed = True
        updates['package_dimensions_json'] = new_pd
    if 'weight_verified_note' in patch:
        updates['weight_verified_note'] = _clean_spec_text(patch.get('weight_verified_note'))
    explicit_q_ws = _clean_weight_status(patch.get('weight_status')) if 'weight_status' in patch else None
    if q_weight_changed or explicit_q_ws is not None:
        prev_q_ws = str(existing['weight_status'] or 'estimated').strip().lower()
        confirm_wc = bool(patch.get('confirm_weight_change'))
        if q_weight_changed:
            final_ws = 'confirmed' if (explicit_q_ws == 'confirmed' and (prev_q_ws != 'confirmed' or confirm_wc)) else 'estimated'
        else:
            final_ws = explicit_q_ws or 'estimated'
        updates['weight_status'] = final_ws
        if final_ws == 'confirmed':
            eff_w = updates.get('packed_weight_g', existing['packed_weight_g'])
            eff_d = updates.get('package_dimensions_json', existing['package_dimensions_json'])
            if not _has_complete_package_measurement(eff_w, eff_d):
                raise ValueError('确认实测需填写当前报价的含包装克重和包装长、宽、高')
            sku_for_w = conn.execute('SELECT * FROM skus WHERE id = ?', (int(sku_id),)).fetchone()
            updates['weight_verified_at'] = utc_now()
            merged_q = dict(existing)
            merged_q.update(updates)
            updates['weight_verified_fingerprint'] = compute_quote_weight_fingerprint(sku_for_w, merged_q, eff_w, eff_d)
        else:
            updates['weight_verified_at'] = None
            updates['weight_verified_fingerprint'] = None
    spec_op: dict[str, Any] | None = None
    if 'spec_verified_status' in patch:
        sv = _clean_spec_verified_status(patch.get('spec_verified_status'))
        target_hint = _extract_quote_target_hint(patch, allow_bare_platform=True)
        has_explicit_target = bool(target_hint)
        target_listing = None
        reset_all_channels = False
        if sv == 'unverified' and not has_explicit_target:
            channels = conn.execute(
                'SELECT DISTINCT market, platform FROM market_listings WHERE sku_id = ?',
                (int(sku_id),),
            ).fetchall()
            if len(channels) > 1:
                reset_all_channels = True
            else:
                target_listing = _primary_listing_for_sku(conn, int(sku_id))
        else:
            target_listing = _resolve_target_listing(
                conn, int(sku_id), target_hint, require_explicit_if_multi=(sv in ('confirmed_same', 'mismatch')),
            )
        sv_at = utc_now() if sv in ('confirmed_same', 'mismatch') else None
        sv_note = _clean_spec_text(patch.get('spec_verified_note')) if 'spec_verified_note' in patch else None
        sku_row = conn.execute('SELECT * FROM skus WHERE id = ?', (int(sku_id),)).fetchone()
        spec_op = {
            'status': sv,
            'verified_at': sv_at,
            'note': sv_note,
            'has_note': 'spec_verified_note' in patch,
            'target_listing': target_listing,
            'reset_all_channels': reset_all_channels,
            'sku_row': sku_row,
        }
        if target_listing is None and not reset_all_channels:
            fp = None
            snap_json = None
            if sv in ('confirmed_same', 'mismatch'):
                fp, snap_obj = compute_spec_verify_fingerprint(sku_row, existing, None)
                snap_json = json.dumps(snap_obj, ensure_ascii=False)
            updates['spec_verified_status'] = sv
            updates['spec_verified_at'] = sv_at
            updates['spec_verified_fingerprint'] = fp
            updates['spec_verified_snapshot_json'] = snap_json
    if 'spec_verified_note' in patch and (spec_op is None or spec_op['target_listing'] is None):
        updates['spec_verified_note'] = _clean_spec_text(patch.get('spec_verified_note'))
    if 'is_selected' in patch and patch.get('is_selected'):
        updates['is_selected'] = 1
    if updates or spec_op is not None:
        with conn if commit else nullcontext():
            prev_sel_row = conn.execute(
                'SELECT id FROM supplier_quotes WHERE sku_id = ? AND is_selected = 1 LIMIT 1',
                (int(sku_id),),
            ).fetchone()
            prev_sel_id = int(prev_sel_row['id']) if prev_sel_row is not None else None
            if updates.get('is_selected') == 1:
                conn.execute('UPDATE supplier_quotes SET is_selected = 0 WHERE sku_id = ?', (int(sku_id),))
            if updates:
                set_clause = ', '.join(f'{k} = ?' for k in updates)
                conn.execute(
                    f'UPDATE supplier_quotes SET {set_clause} WHERE id = ? AND sku_id = ?',
                    [*updates.values(), int(quote_id), int(sku_id)],
                )
            if updates.get('is_selected') == 1 or (
                (q_weight_changed or explicit_q_ws is not None) and int(existing['is_selected'] or 0) == 1
            ):
                _sync_sku_weight_for_selected_quote(conn, int(sku_id), int(quote_id), prev_quote_id=prev_sel_id)
            if spec_op is not None:
                if spec_op['reset_all_channels']:
                    conn.execute(
                        "UPDATE quote_spec_verifications SET status = 'unverified', verified_at = NULL, "
                        "fingerprint = NULL, snapshot_json = NULL WHERE quote_id = ? AND sku_id = ?",
                        (int(quote_id), int(sku_id)),
                    )
                    _sync_quote_scalar_spec_fields(conn, int(sku_id), int(quote_id))
                elif spec_op['target_listing'] is not None:
                    _upsert_quote_spec_verification(
                        conn,
                        int(sku_id),
                        int(quote_id),
                        spec_op['sku_row'],
                        existing,
                        spec_op['status'],
                        target_listing=spec_op['target_listing'],
                        note=spec_op['note'],
                        has_note=spec_op['has_note'],
                        verified_at=spec_op['verified_at'],
                    )
                    _sync_quote_scalar_spec_fields(conn, int(sku_id), int(quote_id))
    row = conn.execute('SELECT * FROM supplier_quotes WHERE id = ? AND sku_id = ?', (int(quote_id), int(sku_id))).fetchone()
    return dict(row) if row else None


def replace_profit_snapshots(
    conn: sqlite3.Connection,
    sku_id: int,
    snapshots: list[dict[str, Any]],
    summary: dict[str, Any],
    *,
    commit: bool = True,
) -> None:
    """Atomically replace all profit snapshots for a SKU and update its summary columns."""
    now = utc_now()
    with conn if commit else nullcontext():
        conn.execute('DELETE FROM profit_snapshots WHERE sku_id = ?', (sku_id,))
        for snap in snapshots:
            conn.execute(
                """
                INSERT INTO profit_snapshots (
                    sku_id, market, platform, supplier_quote_id, market_listing_id,
                    price_source, price_confidence, retail_price_local, recommended_min_price_local,
                    steady_profit_cny, steady_net_margin, waiver_profit_cny,
                    trial_inventory_cash_cny, max_piece_price_cny,
                    verdict, verdict_label, side_hustle_pass, side_hustle_score,
                    gate_flags_json, result_json, computed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sku_id,
                    snap['market'],
                    snap['platform'],
                    snap.get('supplier_quote_id'),
                    snap.get('market_listing_id'),
                    snap['price_source'],
                    snap['price_confidence'],
                    snap.get('retail_price_local'),
                    snap.get('recommended_min_price_local'),
                    snap.get('steady_profit_cny'),
                    snap.get('steady_net_margin'),
                    snap.get('waiver_profit_cny'),
                    snap.get('trial_inventory_cash_cny'),
                    snap.get('max_piece_price_cny'),
                    snap['verdict'],
                    snap['verdict_label'],
                    int(bool(snap.get('side_hustle_pass'))),
                    float(snap.get('side_hustle_score') or 0.0),
                    json.dumps(snap.get('gate_flags') or {}, ensure_ascii=False),
                    json.dumps(snap.get('result') or {}, ensure_ascii=False),
                    now,
                ),
            )
        conn.execute(
            """
            UPDATE skus SET
                best_market = ?,
                best_platform = ?,
                best_profit_cny = ?,
                best_net_margin = ?,
                best_verdict = ?,
                best_score = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                summary.get('best_market'),
                summary.get('best_platform'),
                summary.get('best_profit_cny'),
                summary.get('best_net_margin'),
                summary.get('best_verdict'),
                float(summary.get('best_score') or 0.0),
                now,
                sku_id,
            ),
        )


def list_skus(
    conn: sqlite3.Connection,
    *,
    stage: str | None = None,
    market: str | None = None,
    pass_only: bool = False,
    search: str | None = None,
    limit: int | None = 100,
) -> list[dict[str, Any]]:
    """Query SKU summaries sorted by `best_score DESC, updated_at DESC`."""
    where: list[str] = []
    params: list[Any] = []
    if stage:
        where.append('s.stage = ?')
        params.append(stage)
    if market and not pass_only:
        where.append(
            "(EXISTS (SELECT 1 FROM profit_snapshots p WHERE p.sku_id = s.id AND p.market = ? AND p.price_source = 'observed_market_price') "
            'OR EXISTS (SELECT 1 FROM market_listings l WHERE l.sku_id = s.id AND l.market = ?))'
        )
        params.extend((market.upper(), market.upper()))
    if pass_only:
        if market:
            where.append(
                "EXISTS (SELECT 1 FROM profit_snapshots p WHERE p.sku_id = s.id AND p.market = ? AND p.price_source = 'observed_market_price' AND p.side_hustle_pass = 1)"
            )
            params.append(market.upper())
        else:
            where.append("EXISTS (SELECT 1 FROM profit_snapshots p WHERE p.sku_id = s.id AND p.price_source = 'observed_market_price' AND p.side_hustle_pass = 1)")
    if search:
        like = f'%{search.strip()}%'
        where.append('(s.name_zh LIKE ? OR COALESCE(s.name_en, "") LIKE ? OR s.slug LIKE ? OR s.notes LIKE ?)')
        params.extend([like, like, like, like])

    clause = ('WHERE ' + ' AND '.join(where)) if where else ''
    sql = f"""
        SELECT
            s.*,
            (SELECT COUNT(*) FROM supplier_quotes q WHERE q.sku_id = s.id) AS quote_count,
            (SELECT COUNT(*) FROM market_listings l WHERE l.sku_id = s.id) AS listing_count,
            (SELECT COUNT(*) FROM profit_snapshots p WHERE p.sku_id = s.id AND p.side_hustle_pass = 1) AS pass_channels
        FROM skus s
        {clause}
        ORDER BY s.best_score DESC, s.updated_at DESC, s.id DESC
    """
    if limit is not None:
        sql += ' LIMIT ?'
        params.append(int(limit))
    rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def get_sku_detail(
    conn: sqlite3.Connection, sku_id_or_slug: int | str, *, markets: set[str] | None = None,
) -> dict[str, Any] | None:
    """Return full SKU detail including quotes, listings, and parsed profit snapshots."""
    row = _resolve_sku_row(conn, sku_id_or_slug)
    if row is None:
        return None
    sku = dict(row)
    sku['dimensions_cm'] = json.loads(sku['dimensions_json']) if sku.get('dimensions_json') else None
    sku['tags'] = json.loads(sku['tags_json']) if sku.get('tags_json') else []
    sid = sku['id']

    listings = with_collected_listing_sales([dict(r) for r in conn.execute(
        'SELECT * FROM market_listings WHERE sku_id = ? ORDER BY market ASC, platform ASC, is_primary DESC, observed_at DESC',
        (sid,),
    )])
    spec_profile = build_sku_spec_profile(sku, sorted(listings, key=lambda listing: listing['id']))
    sku['spec_profile'] = spec_profile

    quote_rows = conn.execute(
        'SELECT * FROM supplier_quotes WHERE sku_id = ? ORDER BY is_selected DESC, CAST(piece_price_cny AS REAL) ASC',
        (sid,),
    ).fetchall()
    from .scoring import _pick_active_quote

    active_q_detail, _ = _pick_active_quote(quote_rows, spec_profile)
    measurement_quote_id = int(active_q_detail['id']) if active_q_detail is not None else None
    quotes = [dict(r) for r in quote_rows]
    status_rank = {'matched': 0, 'unverified': 1, 'mismatch': 2}
    prim_listing = _primary_listing_for_sku(conn, sid)
    primary_by_channel: dict[tuple[str, str], dict[str, Any]] = {}
    listings_by_id_early: dict[int, dict[str, Any]] = {}
    listings_by_tk: dict[tuple[str, str, str], dict[str, Any]] = {}
    for l_item in listings:
        listings_by_id_early[int(l_item['id'])] = l_item
        ch_key = (str(l_item['market']).upper(), str(l_item['platform']).lower())
        if ch_key not in primary_by_channel:
            primary_by_channel[ch_key] = l_item
        tk_key = (ch_key[0], ch_key[1], compute_listing_target_key(l_item))
        if tk_key not in listings_by_tk:
            listings_by_tk[tk_key] = l_item
    verif_map = load_quote_spec_verifications(conn, [int(q['id']) for q in quotes])
    for q in quotes:
        meta = parse_quote_metadata(q)
        q['quote_title'] = meta['title']
        q['quote_keyword'] = meta['keyword']
        q['quote_attributes'] = meta['attributes']
        q['spec_match'] = evaluate_quote_match(
            spec_profile,
            meta['text'],
            quote_attrs=meta['attributes'],
            quote_supplier=meta['supplier'],
        )
        raw_verifs = verif_map.get(int(q['id']), [])
        q['spec_verifications'] = raw_verifs
        evaluated_verifs = []
        for vr in raw_verifs:
            ch_key = (str(vr['market']).upper(), str(vr['platform']).lower())
            tk = str(vr.get('target_key') or '').strip()
            ref_listing = (
                listings_by_tk.get((ch_key[0], ch_key[1], tk))
                or (listings_by_id_early.get(int(vr['market_listing_id'])) if vr.get('market_listing_id') is not None else None)
                or primary_by_channel.get(ch_key)
            )
            _, v_valid, v_stale, _ = (
                get_quote_spec_status(sku, q, ref_listing)
                if ref_listing is not None
                else ('unverified', False, False, None)
            )
            snap_obj = _parse_raw_dict(vr.get('snapshot_json'))
            _, _, _, snap_ident = _extract_target_from_snapshot(snap_obj)
            l_variant = snap_ident.get('listing_variant') or (_listing_target_identity(ref_listing).get('listing_variant') if ref_listing is not None else '')
            evaluated_verifs.append({
                'market': ch_key[0],
                'platform': ch_key[1],
                'target_key': tk,
                'listing_variant': l_variant,
                'market_listing_id': vr.get('market_listing_id'),
                'status': vr.get('status') or 'unverified',
                'valid': v_valid,
                'stale': v_stale,
                'note': vr.get('note'),
                'verified_at': vr.get('verified_at'),
                'fingerprint': vr.get('fingerprint'),
            })
        q['spec_verifications'] = evaluated_verifs
        prim_sv, valid_sv, stale_sv, _ = get_quote_spec_status(sku, q, prim_listing)
        q['spec_verified_status'] = prim_sv
        q['spec_verified_valid'] = valid_sv
        q['spec_verified_stale'] = stale_sv
        q['package_dimensions_cm'] = _parse_dims_list(q.get('package_dimensions_json'))
    confirmed_w_qids = {
        int(q['id']) for q in quotes if str(q.get('weight_status') or '').strip().lower() == 'confirmed'
    }
    for q in quotes:
        has_other_w = bool(confirmed_w_qids - {int(q['id'])})
        q_wev = resolve_quote_weight_evidence(sku, q, has_other_confirmed_quote=has_other_w)
        q['weight_verified_valid'] = q_wev['weight_status'] == 'confirmed'
        q['weight_verified_stale'] = bool(q_wev['weight_stale'])
    quotes.sort(
        key=lambda q: (
            0 if q.get('is_selected') else 1,
            status_rank.get((q.get('spec_match') or {}).get('status') or 'unverified', 1),
            float(q['piece_price_cny']) if q.get('piece_price_cny') not in (None, '') else 1e12,
            int(q['id']),
        )
    )
    if active_q_detail is not None:
        has_other_active = bool(confirmed_w_qids - {int(active_q_detail['id'])})
        active_wev = resolve_quote_weight_evidence(sku, active_q_detail, has_other_confirmed_quote=has_other_active)
        sku['weight_g'] = active_wev['weight_g']
        sku['dimensions_cm'] = active_wev['dimensions_cm']
        sku['weight_status'] = active_wev['weight_status']
        sku['weight_verified_stale'] = bool(active_wev['weight_stale'])
        sku['weight_verified_reason'] = active_wev['status_reason']
    else:
        sku['weight_verified_stale'] = False
        sku['weight_verified_reason'] = None
    snapshots = []
    for r in conn.execute(
        'SELECT * FROM profit_snapshots WHERE sku_id = ? '
        'ORDER BY side_hustle_pass DESC, side_hustle_score DESC, COALESCE(steady_profit_cny, -1000000000.0) DESC, id DESC',
        (sid,),
    ).fetchall():
        d = dict(r)
        d['gate_flags'] = json.loads(d.pop('gate_flags_json'))
        d['result'] = json.loads(d.pop('result_json'))
        snapshots.append(d)

    from .pipeline import automatic_rejection_reason, select_display_snapshot

    quotes_by_id = {int(q['id']): q for q in quotes}
    listings_by_id = {int(l['id']): l for l in listings}
    settings = get_settings(conn)
    active_snap = select_display_snapshot(
        sku, snapshots, quotes_by_id, listings_by_id, settings, confirmed_w_qids, markets=markets,
    )
    rejection = automatic_rejection_reason(sku, listings, snapshots, settings, markets=markets, quote=active_q_detail)
    rejected = bool(rejection or sku['stage'] == 'rejected')

    return {
        'sku': sku,
        'quotes': quotes,
        'listings': listings,
        'snapshots': snapshots,
        'active_snapshot_id': active_snap['id'] if active_snap else None,
        'measurement_quote_id': measurement_quote_id,
        'auto_rejection_reason': rejection,
        'verify_tier': active_snap['verify_tier'] if active_snap and not rejected else None,
        'missing_sample_checks': active_snap['missing_sample_checks'] if active_snap and not rejected else [],
    }


def update_sku_stage(
    conn: sqlite3.Connection,
    sku_id_or_slug: int | str,
    stage: str,
    notes: str | None = None,
) -> dict[str, Any]:
    """Update a SKU's workflow stage and optional notes."""
    if stage not in VALID_STAGES:
        raise ValueError(f'无效的阶段：{stage}，可选：{VALID_STAGES}')
    row = _resolve_sku_row(conn, sku_id_or_slug)
    if row is None:
        raise ValueError(f'未找到 SKU：{sku_id_or_slug}')
    now = utc_now()
    with conn:
        if notes is None:
            conn.execute('UPDATE skus SET stage = ?, updated_at = ? WHERE id = ?', (stage, now, row['id']))
        else:
            conn.execute('UPDATE skus SET stage = ?, notes = ?, updated_at = ? WHERE id = ?', (stage, notes, now, row['id']))
    updated = conn.execute('SELECT * FROM skus WHERE id = ?', (row['id'],)).fetchone()
    return dict(updated)


def delete_sku(conn: sqlite3.Connection, sku_id_or_slug: int | str) -> bool:
    """Delete a SKU and cascade its quotes, listings, and snapshots."""
    row = _resolve_sku_row(conn, sku_id_or_slug)
    if row is None:
        return False
    with conn:
        conn.execute('DELETE FROM skus WHERE id = ?', (row['id'],))
    return True


EDITABLE_SKU_FIELDS = {
    'name_zh', 'name_en', 'category', 'stage', 'notes', 'weight_g', 'weight_status',
    'weight_verified_note', 'dimensions_cm',
    'pieces_per_selling_unit', 'selling_units_per_order', 'batch_sets',
    'has_battery', 'is_liquid_or_paste', 'is_magnetic', 'fragile',
    'regulated_category', 'spec_material', 'spec_structure', 'spec_size', 'image_url',
}

SPEC_INVALIDATING_SKU_FIELDS = {
    'name_zh', 'name_en', 'spec_material', 'spec_structure', 'spec_size',
    'pieces_per_selling_unit', 'selling_units_per_order',
}


class QuoteSelectionChangedError(ValueError):
    """The quote being measured no longer matches the open form."""


def update_sku_fields(
    conn: sqlite3.Connection,
    sku_id_or_slug: int | str,
    patch: dict[str, Any],
    *,
    commit: bool = True,
) -> dict[str, Any]:
    """Safely update allowlisted SKU fields and return the updated SKU row."""
    row = _resolve_sku_row(conn, sku_id_or_slug)
    if row is None:
        raise ValueError(f'未找到 SKU：{sku_id_or_slug}')

    sid = int(row['id'])
    q_rows = conn.execute(
        'SELECT * FROM supplier_quotes WHERE sku_id = ? ORDER BY is_selected DESC, id ASC',
        (sid,),
    ).fetchall()
    from .scoring import _pick_active_quote

    listings = conn.execute('SELECT * FROM market_listings WHERE sku_id = ? ORDER BY id', (sid,)).fetchall()
    active_q, _ = _pick_active_quote(q_rows, build_sku_spec_profile(row, listings))
    active_quote_id = int(active_q['id']) if active_q is not None else None
    prev_weight = active_q['packed_weight_g'] if active_q is not None else row['weight_g']
    prev_dims = active_q['package_dimensions_json'] if active_q is not None else row['dimensions_json']
    quote_w = prev_weight
    quote_dims_json = prev_dims
    now = utc_now()
    assignments: list[str] = []
    params: list[Any] = []
    spec_changed = False
    weight_changed = False
    explicit_weight_status: str | None = None
    pieces_changed = False
    for key, val in patch.items():
        if key not in EDITABLE_SKU_FIELDS:
            continue
        if key == 'stage':
            if val not in VALID_STAGES:
                raise ValueError(f'无效的阶段：{val}，可选：{VALID_STAGES}')
            assignments.append('stage = ?')
            params.append(val)
        elif key == 'dimensions_cm':
            quote_dims_json = _clean_dimensions_json(val)
            if _norm_dims_for_compare(val) != _norm_dims_for_compare(prev_dims):
                weight_changed = True
            assignments.append('dimensions_json = ?')
            params.append(quote_dims_json)
        elif key in ('has_battery', 'is_liquid_or_paste', 'is_magnetic', 'fragile'):
            assignments.append(f'{key} = ?')
            params.append(int(bool(val)))
        elif key in ('pieces_per_selling_unit', 'selling_units_per_order', 'batch_sets'):
            new_int = None if key == 'batch_sets' and val in (None, '') else _validate_count(val, key, 1)
            if key in SPEC_INVALIDATING_SKU_FIELDS and new_int != row[key]:
                spec_changed = True
            if key == 'pieces_per_selling_unit' and new_int != row[key]:
                weight_changed = True
                pieces_changed = True
            assignments.append(f'{key} = ?')
            params.append(new_int)
        elif key == 'weight_g':
            quote_w = _clean_weight_g(val)
            if quote_w != prev_weight:
                weight_changed = True
            assignments.append('weight_g = ?')
            params.append(quote_w)
        elif key == 'weight_status':
            explicit_weight_status = _clean_weight_status(val)
        elif key == 'weight_verified_note':
            assignments.append('weight_verified_note = ?')
            params.append(_clean_spec_text(val))
        elif key in ('spec_material', 'spec_structure', 'spec_size'):
            cleaned = _clean_spec_text(val)
            if cleaned != row[key]:
                spec_changed = True
            assignments.append(f'{key} = ?')
            params.append(cleaned)
        else:
            if key in ('name_zh', 'notes', 'category') and (
                not isinstance(val, str) or (key != 'notes' and not val.strip())
            ):
                raise ValueError(f'{key} 须为有效文本')
            if key in SPEC_INVALIDATING_SKU_FIELDS and val != row[key]:
                spec_changed = True
            assignments.append(f'{key} = ?')
            params.append(val)

    edits_weight = {'weight_g', 'dimensions_cm', 'weight_status', 'weight_verified_note'}.intersection(patch)
    if pieces_changed or edits_weight:
        if 'expected_quote_id' in patch:
            expected_id = patch['expected_quote_id']
            if expected_id is not None and type(expected_id) is not int:
                raise ValueError('expected_quote_id 必须为整数或 null')
            if expected_id != active_quote_id:
                raise QuoteSelectionChangedError('当前采购报价已变更，请刷新详情并核对称重对象后再保存')
        elif edits_weight and len(q_rows) > 1:
            raise QuoteSelectionChangedError('当前 SKU 有多条采购报价，请刷新详情后按报价保存称重数据')
        if edits_weight and q_rows and active_q is None:
            raise QuoteSelectionChangedError('当前没有有效采购报价，请核对报价后再保存称重数据')

    has_other_q = any(
        str(q['weight_status'] or '').lower() == 'confirmed' and (active_q is None or int(q['id']) != int(active_q['id']))
        for q in q_rows
    )
    prev_ev = resolve_quote_weight_evidence(row, active_q, has_other_confirmed_quote=has_other_q)
    prev_ws = prev_ev['weight_status']
    confirm_weight_change = bool(patch.get('confirm_weight_change'))
    final_ws: str | None = None
    if weight_changed:
        final_ws = 'confirmed' if explicit_weight_status == 'confirmed' and (prev_ws != 'confirmed' or confirm_weight_change) else 'estimated'
    elif explicit_weight_status is not None:
        final_ws = explicit_weight_status
    if final_ws == 'confirmed' and active_q is not None and not _has_complete_package_measurement(quote_w, quote_dims_json):
        final_ws = 'estimated'
    if final_ws is not None:
        verified_at = None
        if final_ws == 'confirmed':
            verified_at = (prev_ev['weight_verified_at'] or now) if prev_ws == 'confirmed' and not weight_changed else now
        assignments.extend(['weight_status = ?', 'weight_verified_at = ?'])
        params.extend([final_ws, verified_at])

    if assignments:
        assignments.append('updated_at = ?')
        params.append(now)
        params.append(sid)
        with conn if commit else nullcontext():
            conn.execute(f"UPDATE skus SET {', '.join(assignments)} WHERE id = ?", params)
            if spec_changed:
                _invalidate_sku_spec_confirmations(conn, sid)
            if pieces_changed:
                conn.execute(
                    "UPDATE supplier_quotes SET weight_status = 'estimated', weight_verified_at = NULL, "
                    "weight_verified_fingerprint = NULL WHERE sku_id = ?",
                    (sid,),
                )
            updated_sku = conn.execute('SELECT * FROM skus WHERE id = ?', (sid,)).fetchone()
            if active_q is not None and (weight_changed or final_ws is not None or 'weight_verified_note' in patch):
                aq_id = int(active_q['id'])
                eff_ws = final_ws if final_ws is not None else prev_ws
                quote_note = updated_sku['weight_verified_note'] if 'weight_verified_note' in patch else active_q['weight_verified_note']
                if eff_ws == 'confirmed':
                    w_fp = compute_quote_weight_fingerprint(updated_sku, active_q, quote_w, quote_dims_json)
                    conn.execute(
                        "UPDATE supplier_quotes SET packed_weight_g = ?, package_dimensions_json = ?, "
                        "weight_status = 'confirmed', weight_verified_note = ?, weight_verified_at = ?, "
                        "weight_verified_fingerprint = ? WHERE id = ?",
                        (
                            quote_w,
                            quote_dims_json,
                            quote_note,
                            updated_sku['weight_verified_at'] or now,
                            w_fp,
                            aq_id,
                        ),
                    )
                    conn.execute(
                        'UPDATE skus SET weight_g = ?, dimensions_json = ?, weight_verified_note = ?, weight_verified_quote_id = ?, '
                        'weight_verified_fingerprint = ? WHERE id = ?',
                        (quote_w, quote_dims_json, quote_note, aq_id, w_fp, sid),
                    )
                else:
                    conn.execute(
                        "UPDATE supplier_quotes SET packed_weight_g = ?, package_dimensions_json = ?, "
                        "weight_status = 'estimated', weight_verified_note = ?, weight_verified_at = NULL, "
                        "weight_verified_fingerprint = NULL WHERE id = ?",
                        (quote_w, quote_dims_json, quote_note, aq_id),
                    )
                    if updated_sku['weight_verified_quote_id'] == aq_id:
                        conn.execute(
                            'UPDATE skus SET weight_verified_quote_id = NULL, weight_verified_fingerprint = NULL WHERE id = ?',
                            (sid,),
                        )

    updated = conn.execute('SELECT * FROM skus WHERE id = ?', (sid,)).fetchone()
    return dict(updated)


def select_supplier_quote(conn: sqlite3.Connection, sku_id: int, quote_id: int, *, commit: bool = True) -> bool:
    """Mark one supplier quote as selected for a SKU and clear others."""
    exists = conn.execute(
        'SELECT id FROM supplier_quotes WHERE id = ? AND sku_id = ?',
        (quote_id, sku_id),
    ).fetchone()
    if exists is None:
        return False
    with conn if commit else nullcontext():
        prev_sel_row = conn.execute(
            'SELECT id FROM supplier_quotes WHERE sku_id = ? AND is_selected = 1 LIMIT 1',
            (sku_id,),
        ).fetchone()
        prev_sel_id = int(prev_sel_row['id']) if prev_sel_row is not None else None
        conn.execute('UPDATE supplier_quotes SET is_selected = 0 WHERE sku_id = ?', (sku_id,))
        conn.execute('UPDATE supplier_quotes SET is_selected = 1 WHERE id = ? AND sku_id = ?', (quote_id, sku_id))
        _sync_sku_weight_for_selected_quote(conn, sku_id, quote_id, prev_quote_id=prev_sel_id)
    return True


def get_stage_counts(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return per-stage SKU counts, total count, and pass_total count."""
    by_stage = {stage: 0 for stage in VALID_STAGES}
    for r in conn.execute('SELECT stage, COUNT(*) AS cnt FROM skus GROUP BY stage'):
        if r['stage'] in by_stage:
            by_stage[r['stage']] = int(r['cnt'])
    total = sum(by_stage.values())
    pass_total = int(conn.execute(
        'SELECT COUNT(DISTINCT sku_id) FROM profit_snapshots WHERE side_hustle_pass = 1'
    ).fetchone()[0])
    return {'by_stage': by_stage, 'total': total, 'pass_total': pass_total}


def clear_all_sku_data(conn: sqlite3.Connection) -> int:
    """Remove all SKUs and cached listings while keeping settings and Apify spend history."""
    with conn:
        cur = conn.execute('DELETE FROM skus')
        conn.execute('DELETE FROM apify_cache')
    return int(cur.rowcount or 0)


def _norm_review_hash(star_rating: int, review_text: str, review_date: str | None) -> str:
    norm_text = ' '.join(str(review_text or '').split()).strip().lower()
    norm_date = ' '.join(str(review_date or '').split()).strip().lower()
    raw = f'{int(star_rating)}|{norm_text}|{norm_date}'
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _merge_discovery_raw_payload(existing_raw: str | None, incoming_raw: str | None) -> str | None:
    if incoming_raw is None:
        return existing_raw
    if not existing_raw:
        return incoming_raw
    try:
        old_obj = json.loads(existing_raw)
        new_obj = json.loads(incoming_raw)
    except Exception:
        return incoming_raw
    if isinstance(old_obj, dict) and isinstance(new_obj, dict):
        if 'reverse_cost_meta' in old_obj and 'reverse_cost_meta' not in new_obj:
            merged = dict(new_obj)
            merged['reverse_cost_meta'] = old_obj['reverse_cost_meta']
            return json.dumps(merged, ensure_ascii=False)
    return incoming_raw


def upsert_discovery_candidate(
    conn: sqlite3.Connection,
    data: dict[str, Any],
    *,
    commit: bool = True,
    preserve_existing_listing: bool = False,
) -> tuple[int, bool]:
    """Insert or enrich a discovery candidate by dedupe_key. Returns (id, inserted)."""
    dedupe_key = str(data.get('dedupe_key') or '').strip()
    source_type = str(data.get('source_type') or '').strip()
    category_bucket = str(data.get('category_bucket') or '').strip()
    title = ' '.join(str(data.get('title') or '').split()).strip()
    if not dedupe_key or not title:
        raise ValueError('discovery candidate 缺少 dedupe_key 或 title')
    if source_type not in VALID_DISCOVERY_SOURCE_TYPES:
        raise ValueError(f'无效的 source_type: {source_type}')
    if category_bucket not in VALID_DISCOVERY_CATEGORIES:
        raise ValueError(f'无效的 category_bucket: {category_bucket}')
    now = str(data.get('captured_at') or utc_now())
    raw_json = data.get('raw_payload_json')
    if isinstance(raw_json, (dict, list)):
        raw_json = json.dumps(raw_json, ensure_ascii=False)
    with conn if commit else nullcontext():
        existing = conn.execute(
            'SELECT id, status, raw_payload_json FROM discovery_candidates WHERE dedupe_key = ?',
            (dedupe_key,),
        ).fetchone()
        if existing is not None:
            cid = int(existing['id'])
            merged_raw = _merge_discovery_raw_payload(existing['raw_payload_json'], raw_json)
            if preserve_existing_listing:
                conn.execute(
                    """UPDATE discovery_candidates SET
                        source_url = COALESCE(source_url, ?),
                        title = COALESCE(NULLIF(title, ''), ?),
                        thumbnail_url = COALESCE(thumbnail_url, ?),
                        observed_price_local = COALESCE(observed_price_local, ?),
                        observed_currency = COALESCE(observed_currency, ?),
                        observed_sales_hint = COALESCE(observed_sales_hint, ?),
                        rating_score = COALESCE(rating_score, ?),
                        review_count = COALESCE(review_count, ?),
                        is_local_seller_hint = COALESCE(is_local_seller_hint, ?),
                        search_keyword = COALESCE(search_keyword, ?),
                        shop_id = COALESCE(shop_id, ?),
                        sales_count_est = COALESCE(sales_count_est, ?),
                        recent_30d_reviews = COALESCE(?, recent_30d_reviews),
                        latest_review_date = COALESCE(?, latest_review_date),
                        raw_payload_json = ?
                       WHERE id = ?""",
                    (
                        data.get('source_url'), title, data.get('thumbnail_url'),
                        data.get('observed_price_local'), data.get('observed_currency'),
                        data.get('observed_sales_hint'), data.get('rating_score'),
                        data.get('review_count'), data.get('is_local_seller_hint'),
                        data.get('search_keyword'), data.get('shop_id'), data.get('sales_count_est'),
                        data.get('recent_30d_reviews'), data.get('latest_review_date'),
                        merged_raw, cid,
                    ),
                )
            else:
                conn.execute(
                    """UPDATE discovery_candidates SET
                        category_bucket = CASE WHEN status = 'new' THEN ? ELSE category_bucket END,
                        source_url = COALESCE(?, source_url),
                        thumbnail_url = COALESCE(?, thumbnail_url),
                        observed_price_local = COALESCE(?, observed_price_local),
                        observed_currency = COALESCE(?, observed_currency),
                        observed_sales_hint = COALESCE(?, observed_sales_hint),
                        rating_score = COALESCE(?, rating_score),
                        review_count = COALESCE(?, review_count),
                        is_local_seller_hint = COALESCE(?, is_local_seller_hint),
                        search_keyword = COALESCE(?, search_keyword),
                        shop_id = COALESCE(?, shop_id),
                        sales_count_est = COALESCE(?, sales_count_est),
                        recent_30d_reviews = COALESCE(?, recent_30d_reviews),
                        latest_review_date = COALESCE(?, latest_review_date),
                        raw_payload_json = ?
                       WHERE id = ?""",
                    (
                        category_bucket, data.get('source_url'), data.get('thumbnail_url'),
                        data.get('observed_price_local'), data.get('observed_currency'),
                        data.get('observed_sales_hint'), data.get('rating_score'),
                        data.get('review_count'), data.get('is_local_seller_hint'),
                        data.get('search_keyword'), data.get('shop_id'), data.get('sales_count_est'),
                        data.get('recent_30d_reviews'), data.get('latest_review_date'),
                        merged_raw, cid,
                    ),
                )
            return cid, False
        cur = conn.execute(
            """INSERT INTO discovery_candidates (
                dedupe_key, source_type, category_bucket, source_url, title, thumbnail_url,
                observed_price_local, observed_currency, observed_sales_hint, rating_score,
                review_count, is_local_seller_hint, search_keyword, shop_id, sales_count_est,
                recent_30d_reviews, latest_review_date, hard_filter_status, status, captured_at, raw_payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'new', ?, ?)""",
            (
                dedupe_key, source_type, category_bucket, data.get('source_url'), title,
                data.get('thumbnail_url'), data.get('observed_price_local'),
                data.get('observed_currency'), data.get('observed_sales_hint'),
                data.get('rating_score'), data.get('review_count'),
                data.get('is_local_seller_hint'), data.get('search_keyword'),
                data.get('shop_id'), data.get('sales_count_est'),
                data.get('recent_30d_reviews'), data.get('latest_review_date'),
                now, raw_json,
            ),
        )
        return int(cur.lastrowid), True


def insert_discovery_reviews(
    conn: sqlite3.Connection,
    candidate_id: int,
    reviews: list[dict[str, Any]],
    *,
    commit: bool = True,
) -> tuple[int, int]:
    """Insert deduplicated 1-3 star reviews for a candidate. Returns (inserted, deduped)."""
    inserted = 0
    deduped = 0
    now = utc_now()
    with conn if commit else nullcontext():
        for rev in reviews:
            if not isinstance(rev, dict):
                continue
            text = ' '.join(str(rev.get('review_text') or '').split()).strip()
            if not text:
                continue
            raw_star = rev.get('star_rating')
            if isinstance(raw_star, bool):
                continue
            try:
                star = int(raw_star) if raw_star is not None else 0
            except (TypeError, ValueError):
                continue
            if star < 1 or star > 3:
                continue
            r_date = str(rev.get('review_date') or '').strip() or None
            r_lang = str(rev.get('review_lang') or '').strip() or None
            r_hash = _norm_review_hash(star, text, r_date)
            cur = conn.execute(
                """INSERT INTO discovery_reviews (
                    candidate_id, star_rating, review_text, review_lang, review_date, review_hash, captured_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(candidate_id, review_hash) DO NOTHING""",
                (candidate_id, star, text[:2000], r_lang, r_date, r_hash, str(rev.get('captured_at') or now)),
            )
            if cur.rowcount:
                inserted += 1
            else:
                deduped += 1
    return inserted, deduped


def list_discovery_candidates(
    conn: sqlite3.Connection,
    *,
    status: str | None = None,
    hard_filter_status: str | tuple[str, ...] | None = None,
    source_type: str | None = None,
    category_bucket: str | None = None,
    unevaluated_only: bool = False,
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append('c.status = ?')
        params.append(status)
    if hard_filter_status:
        if isinstance(hard_filter_status, (tuple, list)):
            placeholders = ', '.join('?' for _ in hard_filter_status)
            clauses.append(f'c.hard_filter_status IN ({placeholders})')
            params.extend(hard_filter_status)
        else:
            clauses.append('c.hard_filter_status = ?')
            params.append(hard_filter_status)
    if source_type:
        clauses.append('c.source_type = ?')
        params.append(source_type)
    if category_bucket:
        clauses.append('c.category_bucket = ?')
        params.append(category_bucket)
    if unevaluated_only:
        clauses.append('e.id IS NULL')
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ''
    sql = f"""
        SELECT c.*, e.total_score AS eval_total_score, e.verdict AS eval_verdict, e.evaluated_at AS eval_at
        FROM discovery_candidates c
        LEFT JOIN discovery_evaluations e ON e.candidate_id = c.id
        {where}
        ORDER BY c.id ASC
        LIMIT ?
    """
    params.append(int(limit))
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def get_discovery_candidate(conn: sqlite3.Connection, candidate_id: int) -> dict[str, Any] | None:
    row = conn.execute('SELECT * FROM discovery_candidates WHERE id = ?', (int(candidate_id),)).fetchone()
    if row is None:
        return None
    item = dict(row)
    rev_rows = conn.execute(
        'SELECT * FROM discovery_reviews WHERE candidate_id = ? ORDER BY star_rating ASC, id ASC',
        (int(candidate_id),),
    ).fetchall()
    item['reviews'] = [dict(r) for r in rev_rows]
    ev_row = conn.execute(
        'SELECT * FROM discovery_evaluations WHERE candidate_id = ?',
        (int(candidate_id),),
    ).fetchone()
    item['evaluation'] = dict(ev_row) if ev_row is not None else None
    return item


def update_discovery_filter(
    conn: sqlite3.Connection,
    candidate_id: int,
    *,
    hard_filter_status: str,
    hard_filter_reason: str | None,
    max_cost_cny_60g: float | None,
    max_cost_cny_100g: float | None,
    max_cost_cny_150g: float | None,
    status: str,
    raw_payload_json: str | None = None,
    commit: bool = True,
) -> None:
    if hard_filter_status not in VALID_DISCOVERY_FILTER_STATUSES:
        raise ValueError(f'无效的 hard_filter_status: {hard_filter_status}')
    if status not in VALID_DISCOVERY_STATUSES:
        raise ValueError(f'无效的 discovery status: {status}')
    with conn if commit else nullcontext():
        conn.execute(
            """UPDATE discovery_candidates SET
                hard_filter_status = ?, hard_filter_reason = ?,
                max_cost_cny_60g = ?, max_cost_cny_100g = ?, max_cost_cny_150g = ?,
                status = ?, raw_payload_json = COALESCE(?, raw_payload_json)
               WHERE id = ?""",
            (
                hard_filter_status, hard_filter_reason,
                max_cost_cny_60g, max_cost_cny_100g, max_cost_cny_150g,
                status, raw_payload_json, int(candidate_id),
            ),
        )


def upsert_discovery_evaluation(
    conn: sqlite3.Connection,
    candidate_id: int,
    data: dict[str, Any],
    *,
    candidate_status: str,
    commit: bool = True,
) -> int:
    now = str(data.get('evaluated_at') or utc_now())
    with conn if commit else nullcontext():
        conn.execute(
            """INSERT INTO discovery_evaluations (
                candidate_id, is_hypothesis, rubric_scores_json, total_score, verdict,
                pain_points_json, upgrade_proposals_json, sourcing_1688_queries_json,
                tiktok_hook_idea, evaluated_at
            ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(candidate_id) DO UPDATE SET
                is_hypothesis = 1,
                rubric_scores_json = excluded.rubric_scores_json,
                total_score = excluded.total_score,
                verdict = excluded.verdict,
                pain_points_json = excluded.pain_points_json,
                upgrade_proposals_json = excluded.upgrade_proposals_json,
                sourcing_1688_queries_json = excluded.sourcing_1688_queries_json,
                tiktok_hook_idea = excluded.tiktok_hook_idea,
                evaluated_at = excluded.evaluated_at""",
            (
                int(candidate_id),
                json.dumps(data['rubric_scores'], ensure_ascii=False),
                int(data['total_score']),
                str(data['verdict']),
                json.dumps(data.get('pain_points') or [], ensure_ascii=False),
                json.dumps(data.get('upgrade_proposals') or [], ensure_ascii=False),
                json.dumps(data.get('sourcing_1688_queries') or [], ensure_ascii=False),
                str(data.get('tiktok_hook_idea') or ''),
                now,
            ),
        )
        conn.execute(
            'UPDATE discovery_candidates SET status = ? WHERE id = ? AND promoted_sku_id IS NULL',
            (candidate_status, int(candidate_id)),
        )
        row = conn.execute(
            'SELECT id FROM discovery_evaluations WHERE candidate_id = ?', (int(candidate_id),)
        ).fetchone()
        return int(row['id'])


def mark_discovery_promoted(
    conn: sqlite3.Connection,
    candidate_id: int,
    sku_id: int,
    *,
    commit: bool = True,
) -> None:
    with conn if commit else nullcontext():
        conn.execute(
            "UPDATE discovery_candidates SET status = 'promoted', promoted_sku_id = ? WHERE id = ?",
            (int(sku_id), int(candidate_id)),
        )


def get_discovery_funnel_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    total = int(conn.execute('SELECT COUNT(*) FROM discovery_candidates').fetchone()[0])
    by_filter = {k: 0 for k in VALID_DISCOVERY_FILTER_STATUSES}
    for r in conn.execute('SELECT hard_filter_status, COUNT(*) AS cnt FROM discovery_candidates GROUP BY hard_filter_status'):
        if r['hard_filter_status'] in by_filter:
            by_filter[r['hard_filter_status']] = int(r['cnt'])
    by_status = {k: 0 for k in VALID_DISCOVERY_STATUSES}
    for r in conn.execute('SELECT status, COUNT(*) AS cnt FROM discovery_candidates GROUP BY status'):
        if r['status'] in by_status:
            by_status[r['status']] = int(r['cnt'])
    by_verdict = {k: 0 for k in VALID_DISCOVERY_VERDICTS}
    for r in conn.execute('SELECT verdict, COUNT(*) AS cnt FROM discovery_evaluations GROUP BY verdict'):
        if r['verdict'] in by_verdict:
            by_verdict[r['verdict']] = int(r['cnt'])
    reviews_total = int(conn.execute('SELECT COUNT(*) FROM discovery_reviews').fetchone()[0])
    return {
        'total_candidates': total,
        'reviews_total': reviews_total,
        'by_filter': by_filter,
        'by_status': by_status,
        'by_verdict': by_verdict,
    }


def delete_discovery_candidates_by_keyword(
    conn: sqlite3.Connection,
    search_keyword: str,
    *,
    source_type: str | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Safely delete unpromoted discovery candidates (and their reviews/evals) for a keyword."""
    kw = ' '.join(str(search_keyword or '').split()).strip().lower()
    if not kw:
        raise ValueError('search_keyword 不能为空')
    clauses = ['LOWER(TRIM(COALESCE(search_keyword, ""))) = ?']
    params: list[Any] = [kw]
    if source_type:
        src = str(source_type).strip()
        if src not in VALID_DISCOVERY_SOURCE_TYPES:
            raise ValueError(f'无效的 source_type: {src}')
        clauses.append('source_type = ?')
        params.append(src)
    where_sql = ' AND '.join(clauses)
    rows = conn.execute(
        f'SELECT id, status, promoted_sku_id FROM discovery_candidates WHERE {where_sql}',
        params,
    ).fetchall()
    deletable_ids = [
        int(r['id']) for r in rows
        if r['status'] != 'promoted' and r['promoted_sku_id'] is None
    ]
    skipped_promoted = len(rows) - len(deletable_ids)
    deleted_reviews = 0
    if deletable_ids:
        placeholders = ','.join('?' for _ in deletable_ids)
        with conn if commit else nullcontext():
            deleted_reviews = conn.execute(
                f'DELETE FROM discovery_reviews WHERE candidate_id IN ({placeholders})',
                deletable_ids,
            ).rowcount
            conn.execute(
                f'DELETE FROM discovery_evaluations WHERE candidate_id IN ({placeholders})',
                deletable_ids,
            )
            conn.execute(
                f'DELETE FROM discovery_candidates WHERE id IN ({placeholders})',
                deletable_ids,
            )
    return {
        'search_keyword': kw,
        'source_type': source_type,
        'matched': len(rows),
        'deleted_candidates': len(deletable_ids),
        'deleted_reviews': int(deleted_reviews),
        'skipped_promoted': skipped_promoted,
    }

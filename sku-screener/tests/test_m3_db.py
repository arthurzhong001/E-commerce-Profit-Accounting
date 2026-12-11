"""Persistence tests for M3 cache, budget reservations, and listing refreshes."""

from __future__ import annotations

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from threading import Barrier

from sku_screener import db


NOW = '2026-12-01T00:00:00+00:00'
LATER = '2026-12-01T00:05:01+00:00'
EXPIRES = '2026-12-08T00:00:00+00:00'


class ApifyDatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'workbench.sqlite3'
        self.conn = db.init_db(self.path)
        self.addCleanup(self.conn.close)

    def test_v1_migration_preserves_sku_and_settings(self) -> None:
        sku_id = db.upsert_sku(self.conn, {'slug': 'existing', 'name_zh': '原商品', 'stage': 'shortlist'})
        db.update_settings(self.conn, {'batch_sets': 12})
        with self.conn:
            self.conn.execute('DROP TABLE apify_cache')
            self.conn.execute('DROP TABLE apify_usage_log')
            self.conn.execute('PRAGMA user_version = 1')

        with closing(db.init_db(self.path)) as migrated:
            self.assertEqual(migrated.execute('PRAGMA user_version').fetchone()[0], db.SCHEMA_VERSION)
            self.assertEqual(db.get_settings(migrated)['batch_sets'], 12)
            self.assertEqual(db.get_sku_detail(migrated, sku_id)['sku']['stage'], 'shortlist')
            self.assertEqual(db.apify_usage(migrated, '2026-12'), Decimal('0'))

    def test_concurrent_reservations_share_one_budget_and_one_query_lease(self) -> None:
        def reserve_concurrently(cache_keys: tuple[str, str], cost: str) -> list:
            ready = Barrier(2)

            def reserve(cache_key: str):
                with closing(db.connect(self.path)) as conn:
                    ready.wait(timeout=5)
                    return db.apify_reserve_run(
                        conn, '2026-12', 'shopee', 'SG', 'actor', 'desk', cost, '4.50', NOW, cache_key,
                    )

            with ThreadPoolExecutor(max_workers=2) as executor:
                return list(executor.map(reserve, cache_keys))

        same_key = reserve_concurrently(('same', 'same'), '0.50')
        self.assertIn('in_flight', same_key)
        self.assertEqual(sum(isinstance(outcome, int) for outcome in same_key), 1)
        competing_keys = reserve_concurrently(('first', 'second'), '4.00')
        self.assertIn(None, competing_keys)
        self.assertEqual(sum(isinstance(outcome, int) for outcome in competing_keys), 1)
        self.assertEqual(db.apify_usage(self.conn, '2026-12'), Decimal('4.50'))
        self.assertEqual(db.apify_usage(self.conn, '2027-01'), Decimal('0'))

    def test_failed_run_counts_against_budget_and_cache_hit_does_not(self) -> None:
        def reserve(at: str, *, refresh: bool = False):
            return db.apify_reserve_run(
                self.conn, '2026-12', 'shopee', 'SG', 'actor', 'desk', '0.10', '4.50', at, 'key',
                refresh=refresh,
            )

        failed = reserve(NOW)
        db.apify_finish_run(self.conn, failed, items=None, finished_at=NOW)
        self.assertEqual(reserve(NOW, refresh=True), 'in_flight')
        ran = reserve(LATER)
        db.apify_finish_run(self.conn, ran, items=[], finished_at=LATER, expires_at=EXPIRES)
        self.assertEqual(reserve(LATER), 'cache_ready')
        self.assertEqual(db.apify_get_cache(self.conn, 'key', LATER), [])
        self.assertIsNone(db.apify_get_cache(self.conn, 'key', EXPIRES))
        db.apify_log_cache_hit(self.conn, '2026-12', 'shopee', 'SG', 'actor', 'desk', 'key', 0, LATER)
        self.assertEqual(db.apify_usage(self.conn, '2026-12'), Decimal('0.20'))

        db.clear_all_sku_data(self.conn)
        self.assertIsNone(db.apify_get_cache(self.conn, 'key', LATER))
        self.assertEqual(db.apify_usage(self.conn, '2026-12'), Decimal('0.20'))

    def test_replay_preserves_manual_fields_and_does_not_restore_old_observations(self) -> None:
        first = {
            'slug': 'apify-sg-shopee-1', 'external_key': 'apify:1', 'market': 'SG', 'platform': 'shopee',
            'title': 'Desk clip', 'url': 'https://example.test/1', 'image_url': None, 'currency': 'SGD',
            'price_local': '12.99', 'price_confidence': 'observed_listing', 'monthly_sales': 25,
            'sales_raw': '25', 'observed_at': NOW,
        }
        sku_id, = db.apify_ingest_listings(self.conn, [first])
        self.assertEqual(db.get_sku_detail(self.conn, sku_id)['sku']['stage'], 'sourcing')
        self.assertEqual([row['id'] for row in db.list_skus(self.conn, market='SG')], [sku_id])
        db.update_sku_fields(self.conn, sku_id, {'name_zh': '桌夹', 'stage': 'shortlist', 'notes': '已核价'})
        db.upsert_market_listing(self.conn, sku_id, {
            'market': 'SG', 'platform': 'shopee', 'external_key': 'manual',
            'price_local': '9.90', 'price_confidence': 'verified_variant',
        })
        newer = dict(first, observed_at=LATER, monthly_sales=None, sales_raw=None, price_local=None)
        self.assertEqual(db.apify_ingest_listings(self.conn, [newer]), {sku_id})
        self.assertEqual(db.apify_ingest_listings(self.conn, [first]), {sku_id})
        detail = db.get_sku_detail(self.conn, sku_id)
        self.assertEqual(detail['sku']['name_zh'], '桌夹')
        self.assertEqual(detail['sku']['stage'], 'shortlist')
        self.assertEqual(detail['sku']['notes'], '已核价')
        listings = {listing['source']: listing for listing in detail['listings']}
        self.assertEqual(len(listings), 2)
        self.assertIsNone(listings['apify']['price_local'])
        self.assertIsNone(listings['apify']['monthly_sales'])
        self.assertEqual(listings['manual']['price_local'], '9.90')

"""Wave 2 regression tests: Section 6 validation gaps (a)-(d), FX, CSRF, and atomic settings."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from sku_screener import fx
from sku_screener.db import get_settings, get_sku_detail, init_db, upsert_market_listing, upsert_sku, upsert_supplier_quote
from sku_screener.importer import import_file, parse_sales_count
from sku_screener.rates import evaluate_cross_border_case
from sku_screener.scoring import score_sku
from sku_screener.server import create_server


class Wave2ValidationAndSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_data_dir = os.environ.get('SKU_SCREENER_DATA_DIR')
        os.environ['SKU_SCREENER_DATA_DIR'] = self.tmp.name
        self.conn = init_db()

    def tearDown(self) -> None:
        self.conn.close()
        if self.prev_data_dir is None:
            os.environ.pop('SKU_SCREENER_DATA_DIR', None)
        else:
            os.environ['SKU_SCREENER_DATA_DIR'] = self.prev_data_dir
        self.tmp.cleanup()

    def test_gap_a_generic_sold_and_cumulative_period_excluded_from_monthly_sales(self) -> None:
        csv_path = Path(self.tmp.name) / 'generic_sold.csv'
        csv_path.write_text(
            '商品标题,站点,平台,展示价,sold,统计周期,进货价,克重\n'
            '累计销量商品,SG,shopee,12.00,1.2k sold,累计,5.00,80\n'
            '明确月销商品,SG,shopee,12.00,320,近30天,5.00,80\n',
            encoding='utf-8-sig',
        )
        import_file(self.conn, csv_path)
        rows = self.conn.execute(
            'SELECT s.name_zh, m.monthly_sales, m.sales_raw FROM skus s JOIN market_listings m ON m.sku_id=s.id'
        ).fetchall()
        by_name = {r['name_zh']: (r['monthly_sales'], r['sales_raw']) for r in rows}
        self.assertEqual(by_name['累计销量商品'], (None, '1.2k sold'))
        self.assertEqual(by_name['明确月销商品'], (320, '320'))
        self.assertEqual(parse_sales_count('1.2k sold'), 1200)
        self.assertEqual(parse_sales_count('1,2k'), 1200)
        self.assertEqual(parse_sales_count('1.5万件'), 15000)
        self.assertIsNone(parse_sales_count('-50'))
        self.assertIsNone(parse_sales_count('100-200'))

    def test_quick_screen_json_distinguishes_raw_sold_from_monthly_sales(self) -> None:
        path = Path(self.tmp.name) / 'quick-screen.json'
        examples = {
            'unknown': ({'sales_raw': '340 sold'}, (None, '340 sold', 'unverified_period')),
            'zero': ({'sales_raw': 0}, (None, '0', 'unverified_period')),
            'monthly-field': ({'monthly_sales': 74}, (74, None, 'monthly')),
            'monthly-period': ({'sales_raw': '420', 'sales_period': '30d'}, (420, '420', '30d')),
            'cumulative': ({'sales_raw': '500', 'monthly_sales': 500, 'sales_period': 'all time'}, (None, '500', 'all time')),
        }
        path.write_text(json.dumps({
            'schema_version': 'quick-screen-v1',
            'candidates': [
                {'id': slug, 'name': slug, 'weight_g': 80, 'suppliers': [{'piece_price_cny': '1.00'}],
                 'market_observations': [{'market': 'SG', 'platform': 'shopee', 'retail_price_local': '20.00', **fields}]}
                for slug, (fields, _) in examples.items()
            ],
        }), encoding='utf-8')
        import_file(self.conn, path)

        rows = self.conn.execute(
            'SELECT s.slug, m.monthly_sales, m.sales_raw, m.sales_period '
            'FROM skus s JOIN market_listings m ON m.sku_id=s.id'
        )
        self.assertEqual({row['slug']: tuple(row)[1:] for row in rows}, {
            slug: expected for slug, (_, expected) in examples.items()
        })
        detail = get_sku_detail(self.conn, 'unknown')
        sg = next(s for s in detail['snapshots'] if (s['market'], s['platform']) == ('SG', 'shopee'))
        self.assertEqual(sg['gate_flags']['demand_status'], 'cumulative_ok')
        self.assertTrue(sg['gate_flags']['needs_sales_check'])

    def test_discovery_json_distinguishes_raw_sold_from_monthly_sales(self) -> None:
        path = Path(self.tmp.name) / 'discovery.json'
        examples = {
            'generic': ('340 sold', (None, '340 sold', 'unverified_period')),
            'lower-bound': ({'lower_bound': 420}, (None, '420', 'unverified_period')),
            'total': ({'lower_bound': 900, 'raw': '900+', 'period': 'all time'}, (None, '900+', 'all time')),
            'monthly': ({'lower_bound': 450, 'raw': '450+', 'period': '30d'}, (450, '450+', '30d')),
        }
        path.write_text(json.dumps({
            'market': 'SG', 'platform': 'shopee',
            'rows': [{'title': slug, 'product': {'product_key': slug}, 'count': count}
                     for slug, (count, _) in examples.items()],
        }), encoding='utf-8')
        import_file(self.conn, path)

        rows = self.conn.execute(
            'SELECT s.slug, m.monthly_sales, m.sales_raw, m.sales_period '
            'FROM skus s JOIN market_listings m ON m.sku_id=s.id'
        )
        self.assertEqual({row['slug']: tuple(row)[1:] for row in rows}, {
            slug: expected for slug, (_, expected) in examples.items()
        })

    def test_json_reimport_updates_its_sales_and_preserves_manual_monthly_sales(self) -> None:
        path = Path(self.tmp.name) / 'quick-screen.json'
        url = 'https://shopee.sg/product/123/45'
        observation = {'market': 'SG', 'platform': 'shopee', 'retail_url': url}

        def import_observation(sales: dict[str, object]) -> None:
            path.write_text(json.dumps({
                'schema_version': 'quick-screen-v1',
                'candidates': [{'id': 'clip', 'name': 'Clip', 'market_observations': [{**observation, **sales}]}],
            }), encoding='utf-8')
            import_file(self.conn, path)

        import_observation({'monthly_sales': 81})
        import_observation({})
        read_sales = 'SELECT monthly_sales, sales_raw, sales_period, source FROM market_listings'
        self.assertEqual(tuple(self.conn.execute(read_sales).fetchone()), (81, None, 'monthly', 'quick_screen'))
        import_observation({'sales_raw': 640, 'sales_period': 'all time'})
        self.assertEqual(tuple(self.conn.execute(read_sales).fetchone()), (None, '640', 'all time', 'quick_screen'))

        sku_id = get_sku_detail(self.conn, 'clip')['sku']['id']
        upsert_market_listing(self.conn, sku_id, {
            'market': 'SG', 'platform': 'shopee', 'url': url,
            'price_local': '8.90', 'currency': 'SGD', 'raw': {'variant': 'single clip'},
            'monthly_sales': 92, 'sales_raw': '92', 'sales_period': 'monthly',
            'source': 'manual', 'price_confidence': 'verified_variant', 'is_primary': True,
        })
        import_observation({})
        for _ in range(2):
            import_observation({'sales_raw': 640})
        self.assertEqual(tuple(self.conn.execute(read_sales).fetchone()), (92, '92', 'monthly', 'manual'))

    def test_v5_json_sales_repair_refreshes_snapshots_and_preserves_confirmed_monthly(self) -> None:
        sku_id = upsert_sku(self.conn, {'slug': 'legacy', 'name_zh': 'Legacy', 'weight_g': 80, 'stage': 'shortlist'})
        upsert_supplier_quote(self.conn, sku_id, {
            'platform': '1688', 'piece_price_cny': '8.00', 'moq_pieces': 30, 'batch_freight_cny': '8.00',
        })
        observations = [
            ('SG', 'shopee', 'quick-unknown', 'quick_screen', 420, '420 sold', {'sales_raw': '420 sold'}),
            ('SG', 'tiktok', 'discovery-unknown', 'discovery_json', 500, None, {'count': {'lower_bound': 500}}),
            ('MY', 'shopee', 'quick-confirmed', 'quick_screen', 105, None, {'monthly_sales': 105, 'sales_raw': '105'}),
            ('MY', 'tiktok', 'manual', 'manual', 107, None, {'sales_raw': '107'}),
        ]
        for market, platform, key, source, monthly, raw, payload in observations:
            upsert_market_listing(self.conn, sku_id, {
                'market': market, 'platform': platform, 'external_key': key, 'price_local': '20.00',
                'source': source, 'monthly_sales': monthly, 'sales_raw': raw, 'raw': payload,
            })
        score_sku(self.conn, sku_id)
        with self.conn:
            self.conn.execute('UPDATE profit_snapshots SET trial_inventory_cash_cny=248 WHERE sku_id=?', (sku_id,))
            self.conn.execute('PRAGMA user_version = 5')
        self.conn.close()
        self.conn = init_db()

        detail = get_sku_detail(self.conn, sku_id)
        self.assertEqual({row['external_key']: (row['monthly_sales'], row['sales_raw']) for row in detail['listings']}, {
            'quick-unknown': (None, '420 sold'), 'discovery-unknown': (None, '500'),
            'quick-confirmed': (105, None), 'manual': (107, None),
        })
        demand = {s['platform']: s['gate_flags']['demand_status'] for s in detail['snapshots'] if s['market'] == 'SG'}
        self.assertEqual(demand, {'shopee': 'cumulative_ok', 'tiktok': 'cumulative_ok'})
        self.assertEqual({s['trial_inventory_cash_cny'] for s in detail['snapshots']}, {310.00})
        self.assertEqual(detail['sku']['stage'], 'shortlist')

    def test_gap_b_simulated_target_with_number_never_passes_as_observed(self) -> None:
        res = evaluate_cross_border_case(
            market='SG', platform='shopee', product_name='挂架',
            supplier_piece_price_cny='6.00', weight_g=90,
            retail_price_local='15.00', price_confidence='simulated_target',
        )
        self.assertEqual(res['price_source'], 'target_margin_simulated')
        self.assertEqual(res['verdict'], 'price_simulation')

        sid = upsert_sku(self.conn, {'slug': 'sim-only', 'name_zh': '模拟价商品', 'weight_g': 90})
        upsert_supplier_quote(self.conn, sid, {'platform': '1688', 'piece_price_cny': '6.00', 'moq_pieces': 5})
        upsert_market_listing(self.conn, sid, {
            'market': 'SG', 'platform': 'shopee', 'price_local': '15.00', 'price_confidence': 'simulated_target',
        })
        score_sku(self.conn, sid)
        det = get_sku_detail(self.conn, sid)
        sg = next(s for s in det['snapshots'] if s['market'] == 'SG' and s['platform'] == 'shopee')
        self.assertEqual(sg['side_hustle_pass'], 0)
        self.assertEqual(sg['price_source'], 'target_margin_simulated')

    def test_gap_c_price_range_uses_conservative_low_end_and_blocks_pass(self) -> None:
        res = evaluate_cross_border_case(
            market='SG', platform='shopee', product_name='多规格挂钩',
            supplier_piece_price_cny='5.00', weight_g=80,
            retail_price_local='6.00–18.00',
        )
        self.assertEqual(res['price_confidence'], 'unverified_range')
        self.assertEqual(res['retail_price_local'], '6.00')

        sid = upsert_sku(self.conn, {'slug': 'range-sku', 'name_zh': '区间价商品', 'weight_g': 80})
        upsert_supplier_quote(self.conn, sid, {'platform': '1688', 'piece_price_cny': '4.00', 'moq_pieces': 5})
        upsert_market_listing(self.conn, sid, {
            'market': 'SG', 'platform': 'shopee', 'price_local': '12.00-20.00',
            'price_confidence': 'unverified_range', 'monthly_sales': 200,
        })
        score_sku(self.conn, sid)
        det = get_sku_detail(self.conn, sid)
        sg = next(s for s in det['snapshots'] if s['market'] == 'SG' and s['platform'] == 'shopee')
        self.assertEqual(sg['retail_price_local'], '12.00')
        self.assertEqual(sg['side_hustle_pass'], 0)

    def test_gap_d_currency_mismatch_volumetric_weight_and_overweight_guard(self) -> None:
        with self.assertRaises(ValueError):
            evaluate_cross_border_case(
                market='SG', platform='shopee', product_name='挂钩',
                supplier_piece_price_cny='5.00', weight_g=80, retail_price_local='MYR 35',
            )

        # Currency mismatch in DB must not pass and must warn
        sid = upsert_sku(self.conn, {'slug': 'bad-cur', 'name_zh': '错币种商品', 'weight_g': 80})
        upsert_supplier_quote(self.conn, sid, {'platform': '1688', 'piece_price_cny': '5.00', 'moq_pieces': 5})
        rejected = {
            'market': 'SG', 'platform': 'shopee', 'price_local': '35.00',
            'price_confidence': 'verified_variant',
        }
        with self.assertRaises(ValueError):
            upsert_market_listing(self.conn, sid, {**rejected, 'currency': 'MYR'})
        with self.assertRaises(ValueError):
            upsert_market_listing(self.conn, sid, {**rejected, 'price_local': 'RM 35', 'price_confidence': 'unverified_listing'})
        lid = upsert_market_listing(self.conn, sid, {**rejected, 'currency': 'SGD'})
        self.conn.execute("UPDATE market_listings SET currency='MYR' WHERE id=?", (lid,))
        score_sku(self.conn, sid)
        det = get_sku_detail(self.conn, sid)
        sg = next(s for s in det['snapshots'] if s['market'] == 'SG' and s['platform'] == 'shopee')
        self.assertEqual(sg['side_hustle_pass'], 0)
        self.assertTrue(any('币种' in r for r in sg['gate_flags']['reasons']))

        # Bulky volumetric weight (80g actual, 30x25x15cm -> 1875g volumetric) must fail weight_ok
        sid_bulky = upsert_sku(self.conn, {
            'slug': 'bulky-foam', 'name_zh': '轻泡收纳盒', 'weight_g': 80, 'dimensions_cm': [30, 25, 15],
        })
        upsert_supplier_quote(self.conn, sid_bulky, {'platform': '1688', 'piece_price_cny': '5.00', 'moq_pieces': 5})
        upsert_market_listing(self.conn, sid_bulky, {
            'market': 'SG', 'platform': 'shopee', 'price_local': '25.00', 'price_confidence': 'verified_variant',
        })
        score_sku(self.conn, sid_bulky)
        det_b = get_sku_detail(self.conn, sid_bulky)
        sg_b = next(s for s in det_b['snapshots'] if s['market'] == 'SG' and s['platform'] == 'shopee')
        self.assertFalse(sg_b['gate_flags']['weight_ok'])

        # Overweight (>30kg) returns structured rejection instead of crashing
        ow = evaluate_cross_border_case(
            market='SG', platform='shopee', product_name='超重铁架',
            supplier_piece_price_cny='50.00', weight_g=50000, retail_price_local='100.00',
        )
        self.assertFalse(ow['supported'])
        self.assertEqual(ow['verdict'], 'reject_overweight')

    def test_fx_fetch_disables_proxy_and_redirects_and_bounds_each_response(self) -> None:
        with patch.object(fx, 'build_opener') as build, patch.object(fx, 'refresh_all', return_value={'fallback': True}) as fallback:
            read = build.return_value.open.return_value.__enter__.return_value.read
            read.return_value = b'x' * 100_001
            self.assertEqual(fx.refresh(self.tmp.name), {'fallback': True})
            read.assert_called_once_with(100_001)
            fallback.assert_called_once_with(self.tmp.name)
            proxy, redirect = build.call_args.args
            self.assertEqual(proxy.proxies, {})
            self.assertIsNone(redirect.redirect_request(None, None, 302, '', {}, 'https://example.test/'))
        with patch.object(fx, 'build_opener') as build:
            read = build.return_value.open.return_value.__enter__.return_value.read
            read.return_value = b'x' * 200_001
            with self.assertRaises(ValueError):
                fx.refresh_all()
            read.assert_called_once_with(200_001)

    def test_fx_staleness_and_csrf_and_atomic_settings_validation(self) -> None:
        # Stale multi-fx-v1 must be rejected by retained()
        fx_dir = Path(self.tmp.name) / 'fx'
        fx_dir.mkdir(parents=True, exist_ok=True)
        raw_body = json.dumps({'result': 'success', 'base_code': 'CNY', 'rates': {'SGD': 0.19, 'MYR': 0.63}}).encode('utf-8')
        for bad_base in (None, 'USD'):
            with self.assertRaises(ValueError):
                fx.parse_open_er(json.dumps({'result': 'success', 'base_code': bad_base, 'rates': {'SGD': 1}}).encode())
        rec = fx.parse_open_er(raw_body)
        rec['observed_at'] = '2026-01-01T00:00:00+00:00'
        (fx_dir / 'open-er-cny.json').write_bytes(raw_body)
        (fx_dir / 'fx-observation.json').write_text(json.dumps(rec), encoding='utf-8')
        self.assertIsNone(fx.retained(fx_dir, as_of=date(2026, 12, 3)))
        self.assertIsNotNone(fx.retained(fx_dir, as_of=date(2026, 1, 5)))
        self.assertTrue(fx._is_fresh('2026-01-02T00:30:00+08:00', as_of=date(2026, 1, 1)))
        target = fx_dir / 'parallel.bin'
        payloads = [bytes([i]) * 60000 for i in range(12)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda payload: fx._write_bytes_atomic(target, payload), payloads))
        self.assertIn(target.read_bytes(), payloads)
        self.assertEqual(list(fx_dir.glob('parallel.bin.*.tmp')), [])

        # Spin up server for CSRF & invalid settings checks
        srv = create_server(host='127.0.0.1', port=0)
        port = srv.server_address[1]
        base = f'http://127.0.0.1:{port}'
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            def send(method, path, body, headers):
                req = Request(base + path, data=body, headers=headers, method=method)
                try:
                    with urlopen(req, timeout=5) as r:
                        return r.status, json.load(r)
                except HTTPError as err:
                    with err:
                        return err.code, json.load(err)

            # Cross-origin text/plain CSRF against /api/reset-data must be rejected (403 or 415)
            st_csrf, _ = send('POST', '/api/reset-data', b'{"confirm":true}', {
                'Origin': 'https://evil.example', 'Content-Type': 'text/plain',
            })
            self.assertEqual(st_csrf, 403)

            st_ct, _ = send('POST', '/api/reset-data', b'{"confirm":true}', {'Content-Type': 'text/plain'})
            self.assertEqual(st_ct, 415)

            # Invalid settings must return 400 and NEVER poison SQLite
            st_bad, _ = send('PUT', '/api/settings', json.dumps({'target_net_margin': '20%'}).encode('utf-8'), {
                'Content-Type': 'application/json',
            })
            self.assertEqual(st_bad, 400)
            self.assertEqual(get_settings(self.conn)['target_net_margin'], '0.10')
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3)


if __name__ == '__main__':
    unittest.main()

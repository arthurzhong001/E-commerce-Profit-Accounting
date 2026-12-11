"""HTTP API & static serving tests for Task 2 (M2: Local Web Workbench MVP)."""

from __future__ import annotations

import json
import io
import os
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from sku_screener.__main__ import main as sku_cli
from sku_screener.db import DEFAULT_SETTINGS, connect, upsert_market_listing, upsert_sku
from sku_screener.server import _build_md_export, create_server


class M2WorkbenchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_data_dir = os.environ.get('SKU_SCREENER_DATA_DIR')
        os.environ['SKU_SCREENER_DATA_DIR'] = self.tmp.name
        self.server = create_server(host='127.0.0.1', port=0)
        self.port = self.server.server_address[1]
        self.base = f'http://127.0.0.1:{self.port}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        if self.prev_data_dir is None:
            os.environ.pop('SKU_SCREENER_DATA_DIR', None)
        else:
            os.environ['SKU_SCREENER_DATA_DIR'] = self.prev_data_dir
        self.tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None, *, request_headers=None) -> tuple[int, bytes, dict[str, str]]:
        data = json.dumps(body, ensure_ascii=False).encode('utf-8') if body is not None else None
        headers = {'Content-Type': 'application/json'} if data is not None else {}
        headers.update(request_headers or {})
        req = Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=10) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except HTTPError as err:
            return err.code, err.read(), dict(err.headers)

    def test_host_binding_guard_and_static_serving(self) -> None:
        with self.assertRaises(ValueError):
            create_server(host='0.0.0.0', port=0)

        st, raw, hdrs = self._req('GET', '/')
        self.assertEqual(st, 200)
        self.assertIn('东南亚副业 SKU 利润工作台', raw.decode('utf-8'))
        self.assertIn('text/html', hdrs.get('Content-Type', ''))

        st_js, raw_js, _ = self._req('GET', '/static/app.js')
        self.assertEqual(st_js, 200)
        self.assertIn('loadList', raw_js.decode('utf-8'))
        self.assertNotIn(b'onclick="event.stopPropagation()"', raw_js)

        # Path traversal must be rejected
        st_bad, _, _ = self._req('GET', '/static/..%2Fdb.py')
        self.assertIn(st_bad, (403, 404))

    def test_filtered_list_and_bucket_counts_cover_all_skus(self) -> None:
        with closing(connect(self.server.db_path)) as conn, conn:
            wanted = upsert_sku(conn, {'slug': 'old-my', 'name_zh': '理线夹', 'weight_g': 60}, commit=False)
            upsert_market_listing(conn, wanted, {
                'market': 'MY', 'platform': 'tiktok', 'price_local': '25', 'monthly_sales': 120,
            }, commit=False)
            for count in range(1005):
                upsert_sku(conn, {'slug': f'other-{count}', 'name_zh': '卡扣'}, commit=False)
            conn.execute('UPDATE skus SET best_score=10 WHERE id != ?', (wanted,))

        status, raw, _ = self._req('GET', '/api/skus?market=MY&bucket=needs_sourcing&limit=1')
        self.assertEqual(status, 200, raw)
        result = json.loads(raw)
        self.assertEqual([row['id'] for row in result['items']], [wanted])
        self.assertEqual(result['bucket_counts']['total'], 1)
        status, raw, _ = self._req('GET', '/api/skus?limit=1')
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['bucket_counts']['total'], 1006)
        self.assertEqual(self._req('GET', '/api/skus?limit=-1')[0], 400)
        status, exported, _ = self._req('GET', '/api/export?market=MY&format=md')
        self.assertEqual(status, 200, exported)
        self.assertIn('理线夹', exported.decode())
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(sku_cli(['db-list', '--market', 'MY', '--limit', '1', '--json']), 0)
        self.assertEqual([row['id'] for row in json.loads(output.getvalue())], [wanted])

    def test_explicit_empty_batch_scope_is_a_no_op(self) -> None:
        self.assertEqual(self._req('POST', '/api/skus', {'name_zh': '理线夹', 'weight_g': 60})[0], 201)
        with patch.object(self.server.batch_sourcing_jobs, '_source_fn') as source:
            route = '/api/pipeline/source-batch'
            status, raw, _ = self._req('POST', route, {'sku_ids': []})
            self.assertEqual(status, 202, raw)
            result = json.loads(raw)
            self.assertEqual((result['status'], result['total'], result['results']), ('completed', 0, []))
            self.assertEqual(self._req('POST', route, {'sku_ids': '1'})[0], 400)
            source.assert_not_called()

    def test_freshness_settings_and_freight_amount_change_require_validation(self) -> None:
        for key in ('sales_freshness_days', 'price_freshness_days'):
            for invalid in (0, -1, 1.5):
                self.assertEqual(self._req('PUT', '/api/settings', {key: invalid})[0], 400)
        self.assertEqual(self._req('PUT', '/api/settings', {'sales_freshness_days': '21'})[0], 200)
        for key in ('batch_sets', 'min_monthly_sales', 'max_monthly_sales', 'min_cumulative_sales', 'min_weight_g', 'max_weight_g'):
            for invalid in (True, 1.9):
                self.assertEqual(self._req('PUT', '/api/settings', {key: invalid})[0], 400)

        supplier_url = 'https://detail.1688.com/offer/1234567.html'
        status, raw, _ = self._req('POST', '/api/skus', {
            'name_zh': '理线夹', 'weight_g': 60, 'supplier_price_cny': '4', 'batch_freight_cny': '6.00', 'supplier_url': supplier_url,
            'freight_status': 'confirmed', 'freight_warehouse_id': 'yiwu', 'freight_quantity': 15,
        })
        self.assertEqual(status, 201, raw)
        result = json.loads(raw)
        quote = result['quotes'][0]
        self.assertEqual(quote['freight_status'], 'confirmed')
        route = f"/api/skus/{result['sku']['id']}/quotes/{quote['id']}"
        status, raw, _ = self._req('PATCH', route, {'batch_freight_cny': '7.00'})
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['quotes'][0]['freight_status'], 'estimated')
        status, raw, _ = self._req('POST', route.rsplit('/', 1)[0], {
            'url': supplier_url, 'piece_price_cny': '4', 'batch_freight_cny': '8.00',
        })
        self.assertEqual(status, 200, raw)
        changed = json.loads(raw)['quotes'][0]
        self.assertEqual(changed['id'], quote['id'])
        self.assertEqual((changed['freight_status'], changed['freight_quantity'], changed['freight_warehouse_id']), ('estimated', None, None))
        for freight in ({}, {'batch_freight_cny': '8.00'}):
            with self.subTest(freight=freight):
                status, raw, _ = self._req('PATCH', route, {
                    'freight_status': 'starting_from', 'freight_quantity': 15,
                    'freight_warehouse_id': 'yiwu', 'freight_destination_text': '浙江省 义乌市',
                })
                self.assertEqual(status, 200, raw)
                status, raw, _ = self._req('POST', route.rsplit('/', 1)[0], {
                    'url': supplier_url, 'piece_price_cny': '4', 'freight_status': 'confirmed', **freight,
                })
                self.assertEqual(status, 200, raw)
                upgraded = json.loads(raw)['quotes'][0]
                self.assertEqual(upgraded['batch_freight_cny'], '8.00')
                for field in ('freight_quantity', 'freight_warehouse_id', 'freight_destination_text'):
                    self.assertIsNone(upgraded[field])

    def test_new_sku_validates_declared_currency_and_price_prefix(self) -> None:
        request = {'name_zh': '理线夹', 'market': 'MY', 'platform': 'tiktok', 'retail_price_local': 'RM 12.00'}
        self.assertEqual(self._req('POST', '/api/skus', {**request, 'currency': 'SGD'})[0], 400)
        self.assertEqual(self._req('POST', '/api/skus', {**request, 'retail_price_local': 'SGD 12.00'})[0], 400)
        self.assertEqual(self._req('POST', '/api/skus', request)[0], 201)

    def test_markdown_export_handles_an_unscored_single_line_row(self) -> None:
        result = _build_md_export([{
            'id': 4, 'name_zh': '理线\r\n夹|单件', 'notes': '待核\r站点\n和运费',
            'stage': 'sourcing', 'best_score': None,
        }], DEFAULT_SETTINGS)
        self.assertIn('| 4 | 理线 夹/单件 | sourcing | - | - | - | - | 0 | 待核 站点 和运费 |', result.splitlines())

    def test_invalid_sku_measurements_and_required_fields_are_rejected(self) -> None:
        status, raw, _ = self._req('POST', '/api/skus', {
            'name_zh': '理线夹', 'weight_g': '60', 'dimensions_cm': [8, 5, 2],
        })
        self.assertEqual(status, 201, raw)
        route = f"/api/skus/{json.loads(raw)['sku']['id']}"
        invalid = (
            {'weight_g': -5}, {'weight_g': float('nan')}, {'weight_g': 'Infinity'}, {'weight_g': True},
            {'dimensions_cm': [1, 2]}, {'dimensions_cm': [1, 0, 2]}, {'dimensions_cm': [1, True, 2]},
            {'dimensions_cm': [1, 'NaN', 2]}, {'dimensions_cm': {'width': 1}},
            {'pieces_per_selling_unit': 0}, {'pieces_per_selling_unit': None},
            {'selling_units_per_order': -1}, {'selling_units_per_order': 1.2}, {'batch_sets': 0},
            {'name_zh': None}, {'category': None}, {'notes': None},
        )
        for fields in invalid:
            with self.subTest(fields=fields):
                self.assertEqual(self._req('POST', '/api/skus', {'name_zh': '非法商品', **fields})[0], 400)
                self.assertEqual(self._req('PATCH', route, fields)[0], 400)
        result = json.loads(self._req('GET', route)[1])['sku']
        self.assertEqual((result['name_zh'], result['weight_g'], result['dimensions_cm']), ('理线夹', 60, [8, 5, 2]))
        self.assertEqual(len(json.loads(self._req('GET', '/api/skus')[1])['items']), 1)

    def test_crud_quotes_listings_simulate_and_settings(self) -> None:
        # Create SKU manually
        st, raw, _ = self._req('POST', '/api/skus', {
            'name_zh': '=恶意公式前缀挂架',
            'weight_g': 90,
            'supplier_price_cny': '6.50',
            'moq_pieces': 5,
            'supplier_province': '广东省',
            'market': 'SG',
            'platform': 'shopee',
            'retail_price_local': '12.90',
            'price_confidence': 'verified_variant',
            'retail_url': 'https://shopee.sg/product/5/123',
            'variant': '单个装',
            'monthly_sales': 240,
        })
        self.assertEqual(st, 201)
        det = json.loads(raw)
        sid = det['sku']['id']
        self.assertEqual(det['sku']['best_market'], 'SG')
        self.assertGreater(det['sku']['best_score'], 70.0)

        # Patch stage & notes
        st_p, raw_p, _ = self._req('PATCH', f'/api/skus/{sid}', {'stage': 'shortlist', 'notes': '准备打样'})
        self.assertEqual(st_p, 200)
        det_p = json.loads(raw_p)
        self.assertEqual(det_p['sku']['stage'], 'shortlist')
        self.assertEqual(det_p['sku']['notes'], '准备打样')

        # Add a cheaper quote and select it
        st_q, raw_q, _ = self._req('POST', f'/api/skus/{sid}/quotes', {
            'piece_price_cny': '5.50', 'moq_pieces': 3, 'province': '浙江省', 'is_selected': True,
        })
        self.assertEqual(st_q, 200)
        det_q = json.loads(raw_q)
        self.assertEqual(len(det_q['quotes']), 2)
        self.assertGreater(det_q['sku']['best_profit_cny'], det['sku']['best_profit_cny'])

        # Add MY tiktok listing
        st_l, raw_l, _ = self._req('POST', f'/api/skus/{sid}/listings', {
            'market': 'MY', 'platform': 'tiktok', 'price_local': '32.00',
            'price_confidence': 'verified_variant', 'monthly_sales': 180,
            'url': 'https://shop.tiktok.com/my/pdp/demo-stand/1001', 'variant': '黑色标准款',
        })
        self.assertEqual(st_l, 200)
        self.assertEqual(len(json.loads(raw_l)['listings']), 2)

        # Stateless simulation must NOT mutate DB
        st_sim, raw_sim, _ = self._req('POST', '/api/simulate', {
            'market': 'SG', 'platform': 'shopee', 'product_name': '试算测试',
            'supplier_piece_price_cny': '6.00', 'weight_g': 90,
            'retail_price_local': '14.50', 'monthly_sales': 300,
        })
        self.assertEqual(st_sim, 200)
        sim = json.loads(raw_sim)
        self.assertTrue(sim['side_hustle_pass'])
        self.assertIn('step1_net_payout_cny', sim['result']['formula_trace'])

        # Update settings triggers global rescore
        st_s, raw_s, _ = self._req('PUT', '/api/settings', {'min_profit_cny': '9.00', 'batch_sets': 12})
        self.assertEqual(st_s, 200)
        s_res = json.loads(raw_s)
        self.assertEqual(s_res['settings']['min_profit_cny'], '9.00')
        self.assertEqual(s_res['rescore']['rescored_skus'], 1)

        # CSV and Markdown downloads have no server-side filesystem effects.
        st_csv, raw_csv, _ = self._req('GET', '/api/export?format=csv')
        self.assertEqual(st_csv, 200)
        csv_text = raw_csv.decode('utf-8-sig')
        self.assertIn("'=恶意公式前缀挂架", csv_text)

        st_md, raw_md, _ = self._req('GET', '/api/export?format=md&pass_only=1')
        self.assertEqual(st_md, 200)
        self.assertIn('# SKU 选品短名单导出', raw_md.decode('utf-8'))
        self.assertEqual(list((Path(self.tmp.name) / 'exports').glob('shortlist-*')), [])

    def test_read_api_boundary_and_get_under_existing_write_lock(self) -> None:
        for route in ('/api/skus', '/api/skus/1', '/api/settings', '/api/export'):
            for headers in ({'Host': 'example.test'}, {'Origin': 'https://example.test'}, {'Sec-Fetch-Site': 'cross-site'}):
                with self.subTest(route=route, headers=headers):
                    self.assertEqual(self._req('GET', route, request_headers=headers)[0], 403)
        self.assertFalse((Path(self.tmp.name) / 'exports').exists())
        with closing(connect(self.server.db_path)) as writer, writer:
            writer.execute('BEGIN IMMEDIATE')
            self.assertEqual(self._req('GET', '/api/settings')[0], 200)

    def test_no_target_spec_confirmation_stays_unbound_after_listing_and_get(self) -> None:
        _, raw, _ = self._req('POST', '/api/skus', {'name_zh': '测试收纳夹', 'weight_g': 75})
        sid = json.loads(raw)['sku']['id']
        root = f'/api/skus/{sid}'
        self.assertEqual(self._req('POST', f'{root}/quotes', {
            'supplier_name': '甲工厂', 'piece_price_cny': '4.00', 'spec_verified_status': 'confirmed_same',
        })[0], 200)
        self.assertEqual(self._req('POST', f'{root}/listings', {
            'market': 'MY', 'platform': 'tiktok', 'price_local': '25', 'monthly_sales': 120,
        })[0], 200)
        self.assertEqual(self._req('GET', root)[0], 200)
        with closing(connect(self.server.db_path)) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM quote_spec_verifications').fetchone()[0], 0)

    def test_manual_repricing_preserves_legacy_listing_sales(self) -> None:
        _, raw, _ = self._req('POST', '/api/skus', {'name_zh': '硅胶理线夹', 'weight_g': 70})
        sid = json.loads(raw)['sku']['id']
        route = f'/api/skus/{sid}/listings'
        form = {'market': 'MY', 'platform': 'tiktok', 'url': 'https://shop.tiktok.com/my/pdp/clips/991',
                'variant': '黑色单件', 'price_confidence': 'verified_variant'}
        status, raw, _ = self._req('POST', route, {
            **form, 'external_key': 'manual:legacy-price-key', 'price_local': '24.50', 'monthly_sales': 120,
        })
        self.assertEqual(status, 200, raw)
        original = json.loads(raw)['listings'][0]
        status, raw, _ = self._req('POST', route, {**form, 'price_local': '23.00'})
        self.assertEqual(status, 200, raw)
        detail = json.loads(raw)
        self.assertEqual(len(detail['listings']), 1)
        current = detail['listings'][0]
        self.assertEqual((current['id'], current['price_local'], current['monthly_sales']), (original['id'], '23.00', 120))
        self.assertEqual(current['sales_observed_at'], original['sales_observed_at'])
        self.assertIsNone(detail['auto_rejection_reason'])

        anonymous_form = {'market': 'SG', 'platform': 'tiktok'}
        status, raw, _ = self._req('POST', route, {
            **anonymous_form, 'external_key': 'manual:legacy-anonymous-key', 'price_local': '14', 'monthly_sales': 90,
            'raw': {'description': '旧挂牌描述'},
        })
        self.assertEqual(status, 200, raw)
        status, raw, _ = self._req('POST', route, {**anonymous_form, 'price_local': '13'})
        self.assertEqual(status, 200, raw)
        anonymous = [item for item in json.loads(raw)['listings'] if item['market'] == 'SG']
        self.assertEqual([(item['price_local'], item['monthly_sales']) for item in anonymous], [('13', 90)])
        anonymous_id = anonymous[0]['id']
        for notes in ('首次备注', '更新备注', ''):
            status, raw, _ = self._req('POST', route, {**anonymous_form, 'price_local': '13', 'notes': notes})
            self.assertEqual(status, 200, raw)
            anonymous = [item for item in json.loads(raw)['listings'] if item['market'] == 'SG']
            self.assertEqual([(item['id'], item['monthly_sales']) for item in anonymous], [(anonymous_id, 90)])
            self.assertEqual(json.loads(anonymous[0]['raw_json']), {'description': '旧挂牌描述', 'notes': notes})

    def test_manual_price_reuses_only_compatible_collected_sales(self) -> None:
        observed = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        for source in ('apify', 'browser_helper'):
            with self.subTest(source=source):
                status, raw, _ = self._req('POST', '/api/skus', {
                    'name_zh': '理线夹', 'weight_g': 60, 'supplier_price_cny': '3',
                })
                self.assertEqual(status, 201, raw)
                sid = json.loads(raw)['sku']['id']
                with closing(connect(self.server.db_path)) as conn:
                    original = upsert_market_listing(conn, sid, {
                        'market': 'MY', 'platform': 'tiktok', 'source': source, 'external_key': f'{source}:123',
                        'url': 'https://shop.tiktok.com/pdp/clips/123?region=MY&utm_source=test',
                        'price_local': '24.50', 'monthly_sales': 120, 'sales_observed_at': observed,
                        'sales_period': 'monthly', 'is_primary': True,
                        'raw': {'variant': '黑色单件'} if source == 'browser_helper' else None,
                    })
                form = {
                    'market': 'MY', 'platform': 'tiktok', 'price_local': '23.00', 'variant': '黑色单件',
                    'price_confidence': 'verified_variant', 'url': 'https://shop-my.tiktok.com/my/pdp/123',
                }
                route = f'/api/skus/{sid}/listings'
                status, raw, _ = self._req('POST', route, form)
                self.assertEqual(status, 200, raw)
                detail = json.loads(raw)
                manual = next(l for l in detail['listings'] if l['source'] == 'manual')
                self.assertEqual((manual['monthly_sales'], manual['sales_observed_at']), (120, observed))
                self.assertEqual(manual['sales_evidence_listing_id'], original)
                self.assertIsNone(detail['auto_rejection_reason'])
                snap = next(s for s in detail['snapshots'] if s['market_listing_id'] == manual['id'])
                self.assertEqual(snap['gate_flags']['sales_evidence_listing_id'], original)
                listing = next(l for l in json.loads(self._req('GET', '/api/skus?market=MY')[1])['items'] if l['id'] == sid)
                self.assertEqual(listing['primary_listing']['monthly_sales'], 120)
                with closing(connect(self.server.db_path)) as conn:
                    records = conn.execute('SELECT source, price_local, monthly_sales FROM market_listings WHERE sku_id=? ORDER BY id', (sid,))
                    self.assertEqual([tuple(r) for r in records], [(source, '24.50', 120), ('manual', '23.00', None)])
                recovery_form = {'variant': '另一规格'} if source == 'browser_helper' else {'url': 'https://shop-my.tiktok.com/my/pdp/999'}
                status, raw, _ = self._req('POST', route, {**form, **recovery_form})
                self.assertEqual(status, 200, raw)
                unrelated = next(l for l in json.loads(raw)['listings'] if l['is_primary'])
                self.assertIsNone(unrelated['monthly_sales'])

    def test_failed_writes_roll_back_and_same_price_factories_stay_distinct(self) -> None:
        root = '/api/skus'
        status, raw, _ = self._req('POST', root, {'name_zh': '夹子', 'weight_g': 80})
        self.assertEqual(status, 201, raw)
        sid = json.loads(raw)['sku']['id']
        detail_path = f'{root}/{sid}'
        quote_path = f'{detail_path}/quotes'
        listing_path = f'{detail_path}/listings'
        listing = {'market': 'MY', 'platform': 'tiktok', 'price_local': '21', 'monthly_sales': 120}
        for path, body in (
            (root, {'name_zh': '无效商品', 'supplier_price_cny': 'abc'}),
            (quote_path, {'piece_price_cny': '-5'}),
            (quote_path, {'piece_price_cny': '4', 'moq_pieces': 0}),
            (listing_path, {**listing, 'price_local': 'abc'}),
            (listing_path, {**listing, 'price_local': '-5'}),
            (listing_path, {**listing, 'monthly_sales': -1}),
            (listing_path, {**listing, 'price_confidence': 'invalid'}),
        ):
            with self.subTest(body=body):
                self.assertEqual(self._req('POST', path, body)[0], 400)
        with patch('sku_screener.server.score_sku', side_effect=ValueError('重算失败测试')):
            for path, body in ((root, {'name_zh': '未重算商品'}), (quote_path, {'piece_price_cny': '5'}), (listing_path, listing)):
                self.assertEqual(self._req('POST', path, body)[0], 400)
        with closing(connect(self.server.db_path)) as conn:
            for table, expected in (('skus', 1), ('market_listings', 0), ('supplier_quotes', 0)):
                self.assertEqual(conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], expected)
        for supplier in ('甲工厂', '乙工厂'):
            self.assertEqual(self._req('POST', quote_path, {'supplier_name': supplier, 'piece_price_cny': '5.00'})[0], 200)
        detail = json.loads(self._req('GET', detail_path)[1])
        self.assertEqual({q['supplier_name'] for q in detail['quotes']}, {'甲工厂', '乙工厂'})
        for _ in range(2):
            self.assertEqual(self._req('POST', quote_path, {'piece_price_cny': '5.00'})[0], 200)
        detail = json.loads(self._req('GET', detail_path)[1])
        self.assertEqual(len(detail['quotes']), 3)

    def test_import_and_reset_data_preserves_settings(self) -> None:
        csv_body = (
            '商品标题,站点,平台,展示价,月销量,进货价,克重,起订量\n'
            '便携桌面理线夹,SG,shopee,11.50,420,4.80,65,5\n'
        )
        with patch.object(self.server.batch_sourcing_jobs, 'start', return_value={'job_id': 'import-only'}) as start:
            st, raw, _ = self._req('POST', '/api/import', {'filename': 'demo.csv', 'content': csv_body, 'auto_source': True})
            self.assertEqual(st, 200)
            summary = json.loads(raw)['summary']
            self.assertEqual(summary['imported_skus'], 1)
            self.assertEqual(len(summary['sku_ids']), 1)
            start.assert_called_once_with(self.server.db_path, sku_ids=summary['sku_ids'], limit=25, only_missing_quotes=True)
            start.reset_mock()
            st, raw, _ = self._req('POST', '/api/import', {
                'filename': 'no-rows.csv', 'content': csv_body.splitlines()[0] + '\n', 'auto_source': True,
            })
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)['summary']['sku_ids'], [])
            start.assert_not_called()

        # Reset without confirm=true must fail 400
        st_bad, _, _ = self._req('POST', '/api/reset-data', {'confirm': False})
        self.assertEqual(st_bad, 400)

        # Change setting, then reset with confirm=true -> SKUs cleared, setting preserved
        self._req('PUT', '/api/settings', {'max_trial_cash_cny': '250.00'})
        st_ok, raw_ok, _ = self._req('POST', '/api/reset-data', {'confirm': True})
        self.assertEqual(st_ok, 200)
        self.assertEqual(json.loads(raw_ok)['cleared_skus'], 1)

        st_list, raw_list, _ = self._req('GET', '/api/skus')
        self.assertEqual(st_list, 200)
        data = json.loads(raw_list)
        self.assertEqual(len(data['items']), 0)
        self.assertEqual(data['settings']['max_trial_cash_cny'], '250.00')


if __name__ == '__main__':
    unittest.main()

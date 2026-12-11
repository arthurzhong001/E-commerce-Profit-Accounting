"""M4 sourcing tests using captured-field fixtures and simulated collection."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from sku_screener import db
from sku_screener.collectors import domestic_sourcing, supplier_aggregator
from sku_screener.collectors.baidu_b2b_client import parse_baidu_b2b_data
from sku_screener.collectors.yiwugo_client import parse_yiwugo_detail_html


class SupplierParserTests(unittest.TestCase):
    def test_baidu_listed_price_requires_known_unit_and_moq(self):
        fields = {'fullName': '桌面理线夹', 'unit': '个', 'minValue': '2', 'pCurrency': '元'}
        offers = parse_baidu_b2b_data({'productList': [
            {**fields, 'id': 'single', 'price': '4.50'},
            {**fields, 'id': 'range', 'price': '1.50-4.50'},
            {**fields, 'id': 'inferred', 'price': '4.50', 'minValue': None},
        ]})
        self.assertEqual([offer['fixed_quote'] for offer in offers], [True, False, False])
        self.assertEqual(offers[1]['price_cny'], '1.50')

    def test_yiwugo_does_not_apply_bulk_tier_to_small_order_or_guess_moq(self):
        url = 'https://www.yiwugo.com/product/detail/123456.html'

        def parse(detail, **container):
            state = {'c': {'detail': {'productDetailVO': detail, **container}}}
            return parse_yiwugo_detail_html(f'<script>window.__INITIAL_STATE__ = {json.dumps(state)};</script>', url)

        small_order = parse({'metric': '个', 'startNumber': 2, 'sellPrice': 300}, priceList=[
            {'startNumber': 2, 'price': 850}, {'startNumber': 100, 'price': 300},
        ])
        self.assertEqual(small_order['min_unit_price_cny'], '3.00')
        self.assertEqual(small_order['fixed_quote']['price_cny'], '8.50')
        self.assertEqual(small_order['fixed_quote']['moq'], 2)
        self.assertIsNone(parse({'metric': '个', 'sellPrice': 300})['fixed_quote'])
        variants = parse({'metric': '个', 'startNumber': 2, 'sellPrice': 300}, productPropertySkuBoList=[
            {'id': 1, 'price': 300, 'propertyValues': '配件'},
            {'id': 2, 'price': 850, 'propertyValues': '完整款'},
        ])
        self.assertIsNone(variants['fixed_quote'])


class DomesticSourcingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'test.sqlite'
        with closing(db.init_db(self.path)) as conn:
            self.sku = db.upsert_sku(conn, {'slug': 'clip', 'name_zh': '桌面理线夹', 'weight_g': 60})

    @staticmethod
    def offer(key, **changes):
        return {
            'platform': 'baidu_b2b', 'offer_id': key, 'title': '桌面硅胶理线夹', 'unit': '个',
            'price_cny': '5.00', 'moq': 2, 'fixed_quote': True, 'supplier_province': '广东省',
            'url': f'https://example.test/offer/{key}', **changes,
        }

    @staticmethod
    def report(*offers):
        return {
            'channel_status': [
                {'platform': 'baidu_b2b', 'status': 'ok', 'offers_captured': len(offers)},
                {'platform': 'yiwugo', 'status': 'empty', 'offers_captured': 0},
            ],
            'all_credible_offers': list(offers),
        }

    def test_collects_safely_and_preserves_manual_and_selected_quote(self):
        with closing(db.init_db(self.path)) as conn:
            db.update_settings(conn, {'max_trial_cash_cny': '300.00'})
            selected = db.upsert_supplier_quote(conn, self.sku, {
                'platform': 'baidu_b2b', 'url': 'https://example.test/offer/manual',
                'piece_price_cny': '8.50', 'is_selected': True, 'notes': '已核实',
            })

        report = self.report(
            self.offer('manual'), self.offer('valid'), self.offer('high-moq', moq=100),
            self.offer('over-budget-with-reserve', price_cny='16.40'),
            self.offer('range', price_cny='1.50-5.00'), self.offer('bait', suspect_bait_or_accessory=True),
            self.offer('wrong-item', title='桌面固定手机架'), self.offer('uncertain', fixed_quote=False),
        )
        with patch.object(domestic_sourcing, 'search_all_suppliers', return_value=report) as collect:
            first = domestic_sourcing._source_into_db(self.path, self.sku, '理线夹')
            second = domestic_sourcing._source_into_db(self.path, self.sku, '理线夹')
        self.assertFalse(collect.call_args.kwargs['include_1688'])
        self.assertTrue(collect.call_args.kwargs['strict_quotes'])
        self.assertEqual(first['imported'], 1)
        self.assertEqual(second['imported'], 1)
        self.assertEqual(first['score']['snapshots'], 10)
        with closing(db.init_db(self.path)) as conn:
            data = db.get_sku_detail(conn, self.sku)
        self.assertEqual(len(data['quotes']), 2)
        self.assertEqual(data['quotes'][0]['id'], selected)
        self.assertEqual(data['quotes'][0]['piece_price_cny'], '8.50')
        self.assertEqual(data['quotes'][0]['notes'], '已核实')
        self.assertTrue(all(row['supplier_quote_id'] == selected for row in data['snapshots']))

    def test_matching_pack_price_and_moq_use_same_unit(self):
        with closing(db.init_db(self.path)) as conn:
            db.update_sku_fields(conn, self.sku, {'pieces_per_selling_unit': 3})
        report = self.report(
            self.offer('valid', title='理线夹3件套', unit='套', price_cny='9.00'),
            self.offer('loose', title='理线夹3件套', unit='个', price_cny='1.00'),
            self.offer('wrong', title='理线夹2件套', unit='套', price_cny='6.00'),
        )
        with patch.object(domestic_sourcing, 'search_all_suppliers', return_value=report):
            response = domestic_sourcing._source_into_db(self.path, self.sku, '理线夹 3件套')
        self.assertEqual(response['imported'], 1)
        self.assertEqual(response['candidates'][0]['moq_pieces'], 6)
        self.assertEqual(response['candidates'][0]['piece_price_cny'], '3.0000')

    def test_job_is_async_reuses_in_flight_request_and_keeps_sku_scope(self):
        started = threading.Event()
        release = threading.Event()

        def collect(*args, **kwargs):
            started.set()
            if not release.wait(5):
                raise RuntimeError('test did not release mocked collection')
            return self.report(self.offer('valid'))

        jobs = domestic_sourcing.DomesticSourcingJobs()
        with patch.object(domestic_sourcing, 'search_all_suppliers', side_effect=collect) as search:
            job = jobs.start(self.path, self.sku, '理线夹')
            try:
                self.assertEqual(job['status'], 'running')
                self.assertTrue(started.wait(5))
                self.assertEqual(jobs.start(self.path, self.sku, '硅胶理线夹')['job_id'], job['job_id'])
                self.assertIsNone(jobs.status(self.sku + 1, job['job_id']))
                with closing(db.init_db(self.path)) as conn:
                    db.update_sku_stage(conn, self.sku, 'sourcing')
            finally:
                release.set()
            deadline = time.monotonic() + 5
            status = jobs.status(self.sku, job['job_id'])
            while status['status'] == 'running' and time.monotonic() < deadline:
                time.sleep(0.01)
                status = jobs.status(self.sku, job['job_id'])
        self.assertEqual(search.call_count, 1)
        self.assertEqual(status['status'], 'completed', status.get('error'))
        self.assertEqual(status['result']['imported'], 1)

    def test_aggregator_handles_empty_results_without_unbound_med_price(self):
        empty_ywg = {'status': 'empty', 'items': [], 'error': None}
        empty_b2b = {'status': 'empty', 'items': [], 'error': None, 'transport': 'direct_no_proxy'}
        with (
            patch.object(supplier_aggregator, 'search_yiwugo', return_value=empty_ywg),
            patch.object(supplier_aggregator, 'search_baidu_b2b', return_value=empty_b2b),
        ):
            report = supplier_aggregator.search_all_suppliers(
                'Door Gap Bottom Seal Strip', include_1688=False, strict_quotes=True,
            )
        self.assertEqual(report['summary']['raw_offers_total'], 0)
        self.assertEqual(report['summary']['credible_offers'], 0)
        self.assertIsNone(report['summary']['median_credible_price_cny'])

    def test_empty_non_cjk_hint_and_compound_cjk_prefix_matching(self):
        empty_report = {
            'channel_status': [
                {'platform': 'baidu_b2b', 'status': 'empty', 'offers_captured': 0},
                {'platform': 'yiwugo', 'status': 'empty', 'offers_captured': 0},
            ],
            'summary': {'filtered_out_offers': 0},
            'all_credible_offers': [],
        }
        with patch.object(domestic_sourcing, 'search_all_suppliers', return_value=empty_report):
            res = domestic_sourcing._source_into_db(self.path, self.sku, 'Door Gap Bottom Seal Strip')
        self.assertEqual(res['imported'], 0)
        self.assertIn('不含中文', res['hint'])

        compound_report = self.report(
            self.offer('drain-ok', title='卫生间防臭器硅胶地漏芯', unit='件', price_cny='1.80'),
            self.offer('meter-skip', title='卫生间防臭器硅胶地漏芯', unit='米', price_cny='0.50'),
            self.offer('wrong-item', title='卫生间桌面塑料置物架', unit='件', price_cny='3.00'),
        )
        with patch.object(domestic_sourcing, 'search_all_suppliers', return_value=compound_report):
            matched = domestic_sourcing._source_into_db(self.path, self.sku, '硅胶防臭地漏芯')
        self.assertEqual(matched['imported'], 1)
        self.assertEqual(matched['candidates'][0]['offer_id'], 'drain-ok')
        self.assertIsNone(matched['hint'])

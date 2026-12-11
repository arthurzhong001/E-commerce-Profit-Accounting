"""End-to-end workbench and CLI checks for M4 with external services mocked."""

from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import closing, redirect_stdout
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from sku_screener.__main__ import main
from sku_screener.collectors import apify_client, domestic_sourcing
from sku_screener.db import init_db
from sku_screener.server import create_server
from sku_screener import translator


PRODUCT = {'title': '理线夹 6件装', 'piece_price_cny': '1.80', 'weight_g': 65, 'moq_pieces': 20}
SHOPEE = {'market': 'SG', 'platform': 'shopee', 'keyword': 'cable clip'}
TIKTOK = {'market': 'MY', 'platform': 'tiktok', 'keyword': 'klip kabel'}


class M4WorkbenchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        environ = patch.dict(os.environ, {'SKU_SCREENER_DATA_DIR': tmp.name, 'APIFY_API_TOKEN': ''})
        environ.start()
        self.addCleanup(environ.stop)
        remote = patch.object(apify_client._OPENER, 'open')
        self.remote = remote.start()
        self.addCleanup(remote.stop)
        llm = patch.object(translator, '_request_translations')
        self.llm = llm.start()
        self.addCleanup(llm.stop)
        server = create_server(port=0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f'http://127.0.0.1:{server.server_address[1]}'
        threading.Thread(target=server.serve_forever, daemon=True).start()

    def request(self, method, path, body=None, *, origin=None):
        data = json.dumps(body).encode('utf-8') if body is not None else None
        headers = {'Content-Type': 'application/json'} if data is not None else {}
        if origin:
            headers['Origin'] = origin
        request = Request(self.url + path, method=method, data=data, headers=headers)
        try:
            with urlopen(request, timeout=8) as response:
                return response.status, json.load(response)
        except HTTPError as response:
            with response:
                return response.code, json.load(response)

    def test_estimate_is_offline_read_only_and_accepts_a_link_without_a_title(self):
        self.request('PUT', '/api/llm/settings', {
            'base_url': 'https://llm.example/v1', 'model': 'test-model', 'api_key': 'sk-test-1234',
        })
        status, estimate = self.request('POST', '/api/reverse-lookup/estimate', PRODUCT)
        self.assertEqual(status, 200, estimate)
        self.assertEqual(len(estimate['channels']), 10)
        self.assertEqual(len({(item['market'], item['platform']) for item in estimate['channels']}), 10)
        self.assertEqual({item['currency'] for item in estimate['channels']}, {'SGD', 'MYR', 'PHP', 'THB', 'VND'})
        self.assertTrue(all(float(item['recommended_min_price_local']) > 0 for item in estimate['channels']))
        self.assertTrue(all(float(item['trial_inventory_cash_cny']) >= 36 for item in estimate['channels']))
        self.assertTrue(estimate['market_keywords']['SG'])

        path = '/api/reverse-lookup/estimate'
        status, linked = self.request('POST', path, {
            **PRODUCT, 'title': '', 'supplier_url': 'https://detail.1688.com/offer/1234567890.html?spm=test',
        })
        self.assertEqual(status, 200, linked)
        self.assertEqual(len(linked['channels']), 10)
        self.assertTrue(all(not word for word in linked['market_keywords'].values()))
        for fields in ({'piece_price_cny': 'NaN'}, {'moq_pieces': 1.5}, {'supplier_url': 'https://example.test/123'}):
            status, _ = self.request('POST', path, {**PRODUCT, **fields})
            self.assertEqual(status, 400)
        self.remote.assert_not_called()
        self.llm.assert_not_called()
        with closing(init_db()) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM skus').fetchone()[0], 0)

    def test_reverse_search_attaches_public_comparisons_to_one_sku_and_reuses_cache(self):
        self.request('PUT', '/api/apify/config', {'token': 'apify_api_test_token'})
        sample = [
            {'item_id': '1', 'name': 'Cable clip', 'price': 25, 'currency': 'SGD', 'monthly_sales': 177},
            {'item_id': '2', 'name': 'Desk clip', 'price': 20, 'currency': 'SGD', 'sold_count': '1.2k'},
        ]
        self.remote.side_effect = [
            io.BytesIO(json.dumps(sample).encode('utf-8')),
            HTTPError('https://api.apify.com/', 503, 'unavailable', {}, io.BytesIO()),
        ]
        path = '/api/reverse-lookup/search'
        status, result = self.request('POST', path, {**PRODUCT, 'queries': [SHOPEE, TIKTOK]})
        self.assertEqual(status, 200, result)
        self.assertEqual(result['summary'], {'completed': 1, 'failed': 1, 'observations': 2})
        self.assertEqual(result['results'][1]['status'], 502)
        sku_id = result['sku_id']
        detail = result['detail']
        self.assertEqual(detail['sku']['id'], sku_id)
        self.assertEqual(len(detail['quotes']), 1)
        self.assertEqual(len(detail['snapshots']), 10)
        self.assertEqual({item['monthly_sales'] for item in detail['listings']}, {177, None})
        self.assertEqual({item['price_confidence'] for item in detail['listings']}, {'unverified_listing'})
        self.assertEqual({item['source'] for item in detail['listings']}, {'apify_reverse'})
        sg = next(item for item in detail['snapshots'] if item['market'] == 'SG' and item['platform'] == 'shopee')
        self.assertGreater(float(sg['steady_profit_cny']), 8)
        self.assertFalse(sg['side_hustle_pass'])
        self.assertTrue(any('核对同规格' in reason for reason in sg['gate_flags']['reasons']))

        status, confirmed = self.request('POST', f'/api/skus/{sku_id}/listings', {
            'market': 'SG', 'platform': 'shopee', 'price_local': '25',
            'price_confidence': 'verified_variant', 'monthly_sales': 177,
            'url': 'https://shopee.sg/product/1/2', 'variant': '标准款1套',
        })
        self.assertEqual(status, 200, confirmed)
        sg = next(item for item in confirmed['snapshots'] if item['market'] == 'SG' and item['platform'] == 'shopee')
        self.assertTrue(sg['side_hustle_pass'])

        status, _ = self.request('PATCH', f'/api/skus/{sku_id}', {
            'stage': 'shortlist', 'notes': '保留人工备注', 'has_battery': True, 'fragile': True,
        })
        self.assertEqual(status, 200)
        status, replay = self.request('POST', path, {**PRODUCT, 'piece_price_cny': '2.20', 'queries': [SHOPEE]})
        self.assertEqual(status, 200, replay)
        self.assertEqual(replay['sku_id'], sku_id)
        self.assertTrue(replay['results'][0]['cache_hit'])
        self.assertEqual(replay['detail']['sku']['stage'], 'shortlist')
        self.assertEqual(replay['detail']['sku']['notes'], '保留人工备注')
        self.assertEqual(replay['detail']['sku']['has_battery'], 1)
        self.assertEqual(replay['detail']['sku']['fragile'], 1)
        self.assertEqual(float(replay['detail']['quotes'][0]['piece_price_cny']), 2.2)
        self.assertEqual(self.remote.call_count, 2)
        with closing(init_db()) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM skus').fetchone()[0], 1)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM market_listings').fetchone()[0], 3)

    def test_invalid_queries_do_not_create_a_draft_and_cli_defaults_to_local_estimate(self):
        for queries in ([], [SHOPEE, SHOPEE], [{**SHOPEE, 'limit': 51}], [{**SHOPEE, 'market': 'ID'}]):
            status, _ = self.request('POST', '/api/reverse-lookup/search', {**PRODUCT, 'queries': queries})
            self.assertEqual(status, 400)
        with redirect_stdout(io.StringIO()) as stdout:
            code = main(['reverse-lookup', '--title', '理线夹', '--piece-price-cny', '1.8', '--weight-g', '65', '--moq', '20'])
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(stdout.getvalue())['channels']), 10)
        self.remote.assert_not_called()
        with closing(init_db()) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM skus').fetchone()[0], 0)

    def test_translation_links_and_domestic_job_routes(self):
        status, config = self.request('PUT', '/api/llm/settings', {
            'base_url': 'https://llm.example/v1', 'model': 'test', 'api_key': 'test-secret-key',
        }, origin='https://outside.example')
        self.assertEqual(status, 403)
        image = 'https://images.example/item.jpg'
        status, translated = self.request('POST', '/api/translate', {
            'title': 'Cable clip 6pcs', 'image_url': image,
            'keyword': '桌面理线夹', 'target_languages': ['zh'], 'use_llm': False,
        })
        self.assertEqual(status, 200, translated)
        self.assertEqual(translated['mode'], 'local')
        self.assertEqual(translated['keywords']['zh'], '桌面理线夹')
        links = translated['links']
        self.assertTrue(links['requires_upload'])
        self.assertEqual(links['source_image_url'], image)
        self.assertEqual(parse_qs(urlsplit(links['keyword_url']).query)['keywords'], ['桌面理线夹'])

        status, detail = self.request('POST', '/api/skus', {'name_zh': '桌面理线夹', 'weight_g': 65})
        self.assertEqual(status, 201)
        sku_id = detail['sku']['id']
        path = f'/api/skus/{sku_id}/source-domestic'
        with patch.object(domestic_sourcing, '_source_into_db', return_value={'imported': 0}) as work:
            status, started = self.request('POST', path, {'keyword': '理线夹'})
            self.assertEqual(status, 202, started)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                status, job = self.request('GET', f'{path}/{started["job_id"]}')
                self.assertEqual(status, 200, job)
                if job['status'] == 'completed':
                    break
                time.sleep(0.02)
            self.assertEqual(job.get('result'), {'imported': 0})
            self.assertEqual(work.call_args.args[1:], (sku_id, '理线夹'))


if __name__ == '__main__':
    unittest.main()

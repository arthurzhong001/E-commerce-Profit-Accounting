"""M3 workbench and CLI tests using mocked Apify HTTP responses."""

from __future__ import annotations

import io
import json
import os
import ssl
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from sku_screener.__main__ import main
from sku_screener.collectors import apify_client
from sku_screener.db import init_db
from sku_screener.server import create_server


TOKEN = 'apify_api_test_token_abc1234'
QUERY = {'market': 'SG', 'platform': 'shopee', 'keyword': 'Desk Hook', 'limit': 10}


class ApifyIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {'SKU_SCREENER_DATA_DIR': tmp.name, 'APIFY_API_TOKEN': ''})
        env.start()
        self.addCleanup(env.stop)
        self.server = create_server(port=0)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        opener = patch.object(apify_client._OPENER, 'open')
        self.remote = opener.start()
        self.addCleanup(opener.stop)

    def _request(self, path, body=None, *, method='GET', headers=None):
        values = {'Content-Type': 'application/json'} if body is not None else {}
        values.update(headers or {})
        data = json.dumps(body).encode('utf-8') if body is not None else None
        request = Request(self.url + path, method=method, data=data, headers=values)
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as response:
            with response:
                return response.code, json.load(response)

    def _dataset(self, rows):
        self.remote.side_effect = None
        self.remote.return_value = io.BytesIO(json.dumps(rows).encode('utf-8'))

    def test_web_search_imports_unverified_prices_then_reuses_cache(self):
        status, config = self._request('/api/apify/config', {'token': TOKEN}, method='PUT')
        self.assertEqual(status, 200)
        self.assertEqual(config['token_masked'], 'apify_api_****1234')
        self.assertNotIn(TOKEN, json.dumps(config))

        self._dataset([
            {'item_id': '123', 'name': 'Desk hook', 'url': 'https://shopee.sg/product/5/123',
             'price': 12.5, 'price_max': 14.5, 'currency': 'SGD', 'sold_count': '1.2k'},
            {'item_id': '124', 'name': 'Monthly example', 'price': 'S$ 15.90', 'monthly_sales': '220'},
            {'item_id': '123', 'name': 'Duplicate', 'price': 8},
            {'unusable': True},
        ])
        status, first = self._request('/api/apify/search', QUERY, method='POST', headers={'Origin': self.url})
        self.assertEqual(status, 200, first)
        self.assertFalse(first['cache_hit'])
        self.assertEqual((first['items_returned'], first['imported'], first['skipped']), (4, 2, 2))
        self.assertEqual(len(first['sku_ids']), 2)
        request = self.remote.call_args.args[0]
        self.assertEqual(request.method, 'POST')
        self.assertNotIn(TOKEN, request.full_url)
        self.assertEqual(request.get_header('Authorization'), f'Bearer {TOKEN}')
        params = parse_qs(urlsplit(request.full_url).query)
        self.assertEqual(params['maxItems'], ['10'])
        self.assertEqual(params['limit'], ['10'])
        self.assertEqual(params['maxTotalChargeUsd'], ['0.25'])
        self.assertEqual(json.loads(request.data), {
            'country': 'SG', 'keywords': ['Desk Hook'], 'maxItems': 10,
        })

        # Cache is free and available even when a token is no longer configured.
        self._request('/api/apify/config', {'token': ''}, method='PUT')
        status, replay = self._request('/api/apify/search', {**QUERY, 'keyword': '  DESK   Hook  '}, method='POST')
        self.assertEqual(status, 200, replay)
        self.assertTrue(replay['cache_hit'])
        self.assertEqual(replay['used_usd'], first['used_usd'])
        self.assertEqual(replay['sku_ids'], first['sku_ids'])
        self.remote.assert_called_once()
        with closing(init_db()) as conn:
            rows = conn.execute('''
                SELECT s.stage, m.price_local, m.price_confidence, m.monthly_sales, m.sales_raw
                FROM skus s JOIN market_listings m ON m.sku_id = s.id ORDER BY s.id
            ''').fetchall()
            self.assertEqual(
                [tuple(row) for row in rows],
                [('sourcing', '12.5', 'unverified_range', None, '1.2k'),
                 ('sourcing', '15.90', 'unverified_listing', 220, '220')],
            )
            sku_states = conn.execute('SELECT best_verdict FROM skus ORDER BY id').fetchall()
            self.assertEqual([row['best_verdict'] for row in sku_states], ['needs_supplier', 'needs_supplier'])

    def test_search_auto_source_scopes_jobs_to_returned_skus(self):
        self._request('/api/apify/config', {'token': TOKEN}, method='PUT')
        self._dataset([{'item_id': '801', 'name': '桌面理线夹', 'price': 10.50, 'sold_count': 500}])
        with patch.object(self.server.batch_sourcing_jobs, 'start', return_value={'job_id': 'scoped'}) as start:
            status, result = self._request('/api/apify/search', {**QUERY, 'auto_source': True}, method='POST')
            self.assertEqual(status, 200, result)
            self.assertEqual(result['sourcing_job']['job_id'], 'scoped')
            self.assertEqual(len(result['sku_ids']), 1)
            start.assert_called_once_with(
                self.server.db_path, sku_ids=result['sku_ids'], markets=['SG'], limit=QUERY['limit'], only_missing_quotes=True,
            )
            with closing(init_db()) as conn:
                self.assertEqual(result['sku_ids'], [row['id'] for row in conn.execute('SELECT id FROM skus')])

            start.reset_mock()
            status, cached = self._request(
                '/api/apify/search', {**QUERY, 'auto_source': True, 'source_limit': 3}, method='POST',
            )
            self.assertEqual(status, 200, cached)
            self.assertTrue(cached['cache_hit'])
            start.assert_called_once_with(
                self.server.db_path, sku_ids=cached['sku_ids'], markets=['SG'], limit=3, only_missing_quotes=True,
            )

            start.reset_mock()
            self._dataset([])
            status, empty = self._request('/api/apify/search', {**QUERY, 'keyword': 'No match', 'auto_source': True}, method='POST')
            self.assertEqual(status, 200, empty)
            self.assertEqual(empty['sku_ids'], [])
            start.assert_not_called()

    def test_budget_blocks_refresh_before_http_and_preserves_cache(self):
        (self.root / 'apify_settings.json').write_text('{"monthly_limit_usd":0.25}', encoding='utf-8')
        self._request('/api/apify/config', {'token': TOKEN}, method='PUT')
        self._dataset([{'item_id': '777', 'name': 'Cached hook', 'price': 9.9, 'currency': 'SGD'}])
        status, first = self._request('/api/apify/search', QUERY, method='POST')
        self.assertEqual(status, 200, first)
        self.assertEqual(first['remaining_usd'], 0)
        status, blocked = self._request('/api/apify/search', {**QUERY, 'refresh': True}, method='POST')
        self.assertEqual(status, 429, blocked)
        status, replay = self._request('/api/apify/search', QUERY, method='POST')
        self.assertEqual(status, 200, replay)
        self.assertTrue(replay['cache_hit'])
        self.remote.assert_called_once()

    def test_setup_rejects_cross_origin_and_provider_errors_do_not_echo_token(self):
        for headers, expected in [
            ({'Origin': 'https://somewhere.example'}, 403),
            ({'Host': 'somewhere.example'}, 403),
            ({'Content-Type': 'text/plain'}, 415),
        ]:
            with self.subTest(headers=headers):
                status, _ = self._request('/api/apify/config', {'token': TOKEN}, method='PUT', headers=headers)
                self.assertEqual(status, expected)
        self.assertFalse((self.root / 'secrets.json').exists())

        self._request('/api/apify/config', {'token': TOKEN}, method='PUT')
        self.remote.side_effect = HTTPError(
            'https://api.apify.com/', 401, TOKEN, {}, io.BytesIO(TOKEN.encode('utf-8')),
        )
        status, error = self._request('/api/apify/search', QUERY, method='POST')
        self.assertEqual(status, 502)
        self.assertNotIn(TOKEN, json.dumps(error))
        status, info = self._request('/api/apify/status')
        self.assertEqual(status, 200)
        # Confirmed pre-start 401 is unbilled/cancelled so budget and lease are released.
        self.assertEqual(info['used_usd'], 0.0)

    def test_web_search_retries_once_when_tls_handshake_is_interrupted(self):
        self._request('/api/apify/config', {'token': TOKEN}, method='PUT')
        self.remote.side_effect = [
            URLError(apify_client._HandshakeDisconnected('mock TLS handshake interruption')),
            io.BytesIO(b'[]'),
        ]

        status, result = self._request('/api/apify/search', QUERY, method='POST')

        self.assertEqual(status, 200, result)
        self.assertEqual(result['used_usd'], 0.25)
        self.assertEqual(self.remote.call_count, 2)
        first, second = (call.args[0] for call in self.remote.call_args_list)
        self.assertEqual((second.method, second.full_url, second.data), ('POST', first.full_url, first.data))

    def test_web_search_reports_tls_handshake_failure_after_one_retry(self):
        self._request('/api/apify/config', {'token': TOKEN}, method='PUT')
        self.remote.side_effect = URLError(apify_client._HandshakeDisconnected(TOKEN))

        status, response = self._request('/api/apify/search', QUERY, method='POST')

        self.assertEqual(status, 502)
        self.assertIn('TLS 握手中断', response['error'])
        self.assertNotIn(TOKEN, response['error'])
        self.assertEqual(self.remote.call_count, 2)

    def test_web_search_does_not_retry_tls_failure_with_unknown_request_state(self):
        self._request('/api/apify/config', {'token': TOKEN}, method='PUT')
        self.remote.side_effect = URLError(ssl.SSLEOFError(8, TOKEN))

        status, response = self._request('/api/apify/search', QUERY, method='POST')

        self.assertEqual(status, 502)
        self.assertIn('TLS 连接异常', response['error'])
        self.assertNotIn(TOKEN, response['error'])
        self.remote.assert_called_once()

    def test_web_search_distinguishes_actor_runtime_failure_from_invalid_input(self):
        self._request('/api/apify/config', {'token': TOKEN}, method='PUT')
        for error_type, expected in (
            ('actor-run-failed', 'Actor 已启动，但执行失败'),
            ('run-failed', 'Actor 已启动，但执行失败'),
            ('invalid-input', 'Apify 拒绝启动 Actor'),
        ):
            with self.subTest(error_type=error_type):
                self.remote.reset_mock()
                provider_body = json.dumps({'error': {'type': error_type, 'message': TOKEN}}).encode('utf-8')
                self.remote.side_effect = HTTPError(
                    'https://api.apify.com/', 400, 'Bad Request', {}, io.BytesIO(provider_body),
                )

                status, response = self._request(
                    '/api/apify/search', {**QUERY, 'keyword': error_type}, method='POST',
                )

                self.assertEqual(status, 502)
                self.assertIn(expected, response['error'])
                self.assertNotIn(TOKEN, response['error'])
                self.remote.assert_called_once()

    def test_cli_uses_saved_actor_mapping_and_enforces_limits_before_http(self):
        status, config = self._request('/api/apify/config', {
            'platform': 'tiktok', 'actor_id': 'community/custom-tiktok',
            'input_mapping': {'q': ['$keyword'], 'country': '$market', 'count': '$limit'},
            'token': TOKEN,
        }, method='PUT')
        self.assertEqual(status, 200)
        self.assertEqual(config['platforms']['tiktok']['actor_id'], 'community~custom-tiktok')
        self._dataset([{
            'productId': '345', 'productTitle': 'Hook rack', 'sale_price': '₫125.000',
            'currencyCode': 'VND', 'countryCode': 'VN', 'sales30d': '1.2k',
        }])
        args = ['apify-search', '--market', 'vn', '--platform', 'tiktok', '--keyword', 'móc treo']
        with redirect_stderr(io.StringIO()):
            self.assertEqual(main([*args, '--limit', '51']), 1)
        self.remote.assert_not_called()
        with redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(main(args), 0)
        self.assertEqual(json.loads(stdout.getvalue())['imported'], 1)
        request = self.remote.call_args.args[0]
        self.assertIn('/community~custom-tiktok/', request.full_url)
        self.assertEqual(json.loads(request.data), {'q': ['móc treo'], 'country': 'VN', 'count': 25})
        with closing(init_db()) as conn:
            listing = conn.execute('SELECT price_local, monthly_sales FROM market_listings').fetchone()
            self.assertEqual(tuple(listing), ('125000', 1200))

    def test_replacement_actor_does_not_mix_regions_or_collapse_query_only_urls(self):
        items = apify_client._normalize_items([
            {'title': 'First', 'url': 'https://example.com/detail?id=1&utm_source=a', 'price_min': '10'},
            {'title': 'First again', 'url': 'https://example.com/detail?id=1&utm_source=b', 'price': '10'},
            {'title': 'Second', 'url': 'https://example.com/detail?id=2', 'price': '11'},
            {'title': 'Wrong region', 'id': 3, 'storefront': 'my', 'price': '5'},
            {'title': 'Wrong storefront link', 'url': 'https://shopee.com.my/product/5/123', 'price': '6'},
            {'title': 'Wrong currency', 'id': 4, 'currency': 'MYR', 'price': '7'},
        ], {}, 'SG', 'shopee', '2026-12-02T00:00:00+00:00')
        self.assertEqual([item['title'] for item in items], ['First', 'Second'])
        self.assertEqual(items[0]['price_confidence'], 'unverified_range')

    def test_vn_currency_decimal_comma_sales_and_alias_fallback(self):
        # output_mapping only lists snake_case, yet camelCase fallback via FIELD_ALIASES must still work
        cfg = {'output_mapping': {'product_id': ['item_id'], 'title': ['name'], 'price': ['price']}}
        items = apify_client._normalize_items([
            {
                'itemId': 'vn-1',
                'productTitle': 'Móc dán tường',
                'salePrice': {'value': 'VNĐ 45.000'},
                'currencyCode': 'VNĐ',
                'monthlySales': '1,2k',
            },
        ], cfg, 'VN', 'shopee', '2026-12-03T00:00:00+00:00')
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['price_local'], '45000')
        self.assertEqual(items[0]['monthly_sales'], 1200)


class ApifyTransportTests(unittest.TestCase):
    def test_opener_marks_eof_during_https_connect(self):
        request = Request('https://api.apify.com/', method='POST', data=b'{}')
        disconnect = ssl.SSLEOFError(8, 'mock TLS handshake interruption')
        with (
            patch('http.client.HTTPSConnection.connect', side_effect=disconnect) as connect,
            self.assertRaises(URLError) as raised,
        ):
            apify_client._OPENER.open(request, timeout=1)

        connect.assert_called_once()
        self.assertIsInstance(raised.exception.reason, apify_client._HandshakeDisconnected)
        self.assertIs(raised.exception.reason.__cause__, disconnect)


if __name__ == '__main__':
    unittest.main()

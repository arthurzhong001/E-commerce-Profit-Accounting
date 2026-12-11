"""HTTP and SQLite regression tests for browser pairing and confirmed prices."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from sku_screener.db import SCHEMA_VERSION, init_db
from sku_screener.server import create_server


PAIR_PATH = '/api/browser-pairing'
PUSH_PATH = '/api/ingest/browser'
SKU_PATH = f'{PUSH_PATH}/skus'
EXTENSION = 'chrome-extension://' + 'a' * 32
LISTING = {
    'kind': 'overseas', 'confirmed': True, 'platform': 'shopee', 'market': 'SG', 'currency': 'SGD',
    'title': 'Cable clip', 'variant': 'Black 6-pack', 'variant_id': 'v1', 'price_local': '25.90',
    'url': 'https://shopee.sg/product/123/456?tracking=ignored', 'monthly_sales': 177, 'monthly_sales_confirmed': True,
}
SUPPLIER = {
    'kind': 'supplier', 'confirmed': True, 'platform': '1688', 'title': '理线夹', 'variant': '黑色六件装',
    'url': 'https://detail.1688.com/offer/1234567890.html?spm=ignored', 'variant_id': 'abc-1',
    'piece_price_cny': '1.80', 'moq_pieces': 10, 'quote_quantity': 10, 'goods_amount_cny': '18.00',
    'quote_freight_cny': '2.50', 'quote_source': 'supplier_detail_order_summary', 'moq_basis': 'quoted_quantity',
}


class M5BrowserTests(unittest.TestCase):
    def setUp(self) -> None:
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.db_path = Path(root.name) / 'workbench.sqlite3'
        self.server = create_server(port=0, db_path=self.db_path)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]
        self.base = f'http://127.0.0.1:{self.port}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _request(self, method, path, body=None, *, token=None, origin=None, headers=None):
        data = json.dumps(body).encode('utf-8') if body is not None else None
        combined = {'Content-Type': 'application/json'} if data is not None else {}
        if token is not None:
            combined['Authorization'] = f'Bearer {token}'
        if origin is not None:
            combined['Origin'] = origin
        combined.update(headers or {})
        request = Request(self.base + path, method=method, headers=combined, data=data)
        try:
            response = urlopen(request, timeout=8)
        except HTTPError as exc:
            response = exc
        with response:
            raw = response.read()
            return response.code, json.loads(raw) if raw else None, dict(response.headers)

    def _token(self):
        status, data, _ = self._request('POST', PAIR_PATH, {'action': 'reveal'}, origin=self.base)
        self.assertEqual(status, 200)
        self.assertEqual(len(data['token']), 43)
        return data['token']

    def _push(self, token, observation, **target):
        return self._request('POST', PUSH_PATH, {'observation': observation, **target}, origin=EXTENSION, token=token)

    def test_pairing_is_local_and_rotation_revokes_old_token(self):
        status, masked, headers = self._request('GET', PAIR_PATH)
        self.assertEqual(status, 200)
        self.assertEqual(masked['port'], self.port)
        self.assertNotIn('token', masked)
        self.assertFalse(masked['paired'])
        self.assertIsNone(masked['token_masked'])
        self.assertEqual(headers['Cache-Control'], 'no-store')
        old = self._token()
        status, masked, _ = self._request('GET', PAIR_PATH)
        self.assertEqual(status, 200)
        self.assertTrue(masked['paired'])
        self.assertEqual(masked['token_masked'], '****' + old[-4:])
        for origin in (EXTENSION, 'https://example.test'):
            status, error, headers = self._request('POST', PAIR_PATH, {'action': 'reveal'}, origin=origin)
            self.assertEqual(status, 403, error)
            self.assertNotIn('Access-Control-Allow-Origin', headers)
        status, _, _ = self._request('GET', SKU_PATH, origin=EXTENSION)
        self.assertEqual(status, 401)
        status, _, _ = self._request('GET', SKU_PATH, origin='https://example.test', token=old)
        self.assertEqual(status, 403)
        status, _, _ = self._request('GET', SKU_PATH, token=old, headers={'Host': f'localhost:{self.port}'})
        self.assertEqual(status, 403)
        status, _, preflight = self._request(
            'OPTIONS', PUSH_PATH, origin=EXTENSION, headers={'Access-Control-Request-Method': 'POST'},
        )
        self.assertEqual(status, 204)
        self.assertEqual(preflight['Access-Control-Allow-Origin'], EXTENSION)
        status, rotated, _ = self._request('POST', PAIR_PATH, {'action': 'rotate'}, origin=self.base)
        self.assertEqual(status, 200)
        self.assertNotEqual(rotated['token'], old)
        self.assertEqual(self._request('GET', SKU_PATH, token=old)[0], 401)
        self.assertEqual(self._request('GET', SKU_PATH, token=rotated['token'])[1], {'items': []})

    def test_verified_listing_reuses_new_sku_and_preserves_variant_history(self):
        token = self._token()
        target = {'new_sku': {'name_zh': '理线夹', 'weight_g': 65}}
        status, first, headers = self._push(token, LISTING, **target)
        self.assertEqual(status, 200, first)
        self.assertEqual(headers['Access-Control-Allow-Origin'], EXTENSION)
        sku_id = first['sku_id']
        current = first['detail']['listings'][0]
        self.assertEqual(first['workbench_path'], f'/?sku={sku_id}')
        self.assertEqual(current['price_confidence'], 'verified_variant')
        self.assertEqual(current['url'], 'https://shopee.sg/product/123/456')
        self.assertEqual(current['monthly_sales'], 177)
        self.assertEqual(json.loads(current['raw_json'])['variant'], 'Black 6-pack')
        status, replay, _ = self._push(token, {**LISTING, 'price_local': '24.90', 'monthly_sales': None}, **target)
        self.assertEqual(status, 200, replay)
        self.assertEqual(replay['sku_id'], sku_id)
        self.assertEqual(replay['observation_id'], first['observation_id'])
        self.assertIsNone(replay['detail']['listings'][0]['monthly_sales'])
        status, second, _ = self._push(
            token, {**LISTING, 'variant_id': 'v2', 'variant': 'Silver 6-pack'}, sku_id=sku_id,
        )
        self.assertEqual(status, 200, second)
        self.assertNotEqual(second['observation_id'], first['observation_id'])
        primary = [row for row in second['detail']['listings'] if row['is_primary']]
        self.assertEqual([row['id'] for row in primary], [second['observation_id']])
        status, data, _ = self._request('GET', f'{SKU_PATH}?q=browser-', token=token)
        self.assertEqual(status, 200)
        self.assertEqual([row['id'] for row in data['items']], [sku_id])
        status, data, _ = self._request('GET', f'{SKU_PATH}?q={sku_id}', token=token)
        self.assertEqual(status, 200)
        self.assertEqual([row['id'] for row in data['items']], [sku_id])

    def test_supplier_scope_is_preserved_and_only_exact_batch_allows_a_pass(self):
        token = self._token()
        status, created, _ = self._push(token, LISTING, new_sku={'name_zh': '理线夹', 'weight_g': 65})
        self.assertEqual(status, 200, created)
        sku_id = created['sku_id']
        status, scoped, _ = self._push(token, SUPPLIER, sku_id=sku_id)
        self.assertEqual(status, 200, scoped)
        quote = scoped['detail']['quotes'][0]
        self.assertEqual(quote['is_selected'], 1)
        self.assertEqual(quote['batch_freight_cny'], '2.50')
        self.assertEqual(quote['freight_quantity'], 10)
        self.assertEqual(quote['freight_status'], 'estimated')
        self.assertEqual(json.loads(quote['raw_json'])['quote_freight_cny'], '2.5')
        self.assertEqual(len(scoped['detail']['snapshots']), 10)
        sg = next(row for row in scoped['detail']['snapshots'] if (row['market'], row['platform']) == ('SG', 'shopee'))
        self.assertFalse(sg['side_hustle_pass'])
        self.assertEqual(sg['verdict'], 'verify_supplier_quote')
        self.assertTrue(any('仅核实 10 件' in text for text in sg['gate_flags']['reasons']))

        large_batch = {**SUPPLIER, 'quote_quantity': 15, 'goods_amount_cny': '27.00', 'moq_basis': 'operator_confirmed'}
        status, stored, _ = self._push(token, large_batch, sku_id=sku_id)
        self.assertEqual(status, 200, stored)
        self.assertEqual([row['id'] for row in stored['detail']['quotes'] if row['is_selected']], [quote['id']])
        status, selected, _ = self._push(token, {**large_batch, 'select_quote': True}, sku_id=sku_id)
        self.assertEqual(status, 200, selected)
        self.assertEqual(selected['observation_id'], stored['observation_id'])
        sg = next(row for row in selected['detail']['snapshots'] if (row['market'], row['platform']) == ('SG', 'shopee'))
        self.assertTrue(sg['side_hustle_pass'])

        # Preview freight with Dongguan destination -> confirmed; starting_from text -> starting_from; explicit free -> 0.00
        status, confirmed, _ = self._push(token, {
            **large_batch,
            'quote_destination': '广东省 东莞市 洪梅镇',
            'quote_freight_text': '快递 ¥12.00',
            'quote_freight_cny': '12.00',
            'select_quote': True,
        }, sku_id=sku_id)
        self.assertEqual(status, 200, confirmed)
        q_conf = next(q for q in confirmed['detail']['quotes'] if q['id'] == confirmed['observation_id'])
        self.assertEqual(q_conf['batch_freight_cny'], '12.00')
        self.assertEqual(q_conf['freight_status'], 'confirmed')
        self.assertEqual(q_conf['freight_quantity'], 15)
        self.assertEqual(q_conf['freight_warehouse_id'], 'dongguan')
        sg = next(row for row in confirmed['detail']['snapshots'] if (row['market'], row['platform']) == ('SG', 'shopee'))
        wh = sg['result']['warehouse']
        self.assertEqual((wh['id'], wh['batch_freight_cny'], wh['freight_status']), ('dongguan', '12.00', 'confirmed'))

        status, pending, _ = self._push(token, {
            **large_batch, 'quote_freight_text': '运费待议', 'quote_freight_cny': None,
        }, sku_id=sku_id)
        self.assertEqual(status, 200, pending)
        self.assertEqual(pending['observation_id'], confirmed['observation_id'])
        q_pending = next(q for q in pending['detail']['quotes'] if q['id'] == pending['observation_id'])
        self.assertEqual(q_pending['freight_status'], 'estimated')
        for field in ('batch_freight_cny', 'freight_quantity', 'freight_warehouse_id', 'freight_destination_text'):
            self.assertIsNone(q_pending[field], field)

        status, starting, _ = self._push(token, {
            **large_batch,
            'variant_id': 'v-start',
            'quote_destination': '广东省东莞市洪梅镇',
            'quote_freight_text': '运费 5元起',
            'quote_freight_cny': '5.00',
        }, sku_id=sku_id)
        self.assertEqual(status, 200, starting)
        q_start = next(q for q in starting['detail']['quotes'] if q['id'] == starting['observation_id'])
        self.assertEqual(q_start['freight_status'], 'starting_from')

        status, zero, _ = self._push(token, {
            **large_batch, 'variant_id': 'v-zero', 'quote_destination': '广东省 东莞市 洪梅镇',
            'quote_freight_text': '运费 ¥0.00', 'quote_freight_cny': '0.00',
        }, sku_id=sku_id)
        self.assertEqual(status, 200, zero)
        zero_quote = next(q for q in zero['detail']['quotes'] if q['id'] == zero['observation_id'])
        self.assertEqual(zero_quote['freight_status'], 'estimated')

        status, free_q, _ = self._push(token, {
            **large_batch,
            'platform': 'yiwugo',
            'url': 'https://www.yiwugo.com/product/detail/984173327.html',
            'quote_source': 'checkout_order_preview',
            'variant_id': 'v-free',
            'quote_destination': '浙江省 金华市 义乌市',
            'quote_freight_cny': None,
            'quote_explicit_free_shipping': True,
        }, sku_id=sku_id)
        self.assertEqual(status, 200, free_q)
        q_free = next(q for q in free_q['detail']['quotes'] if q['id'] == free_q['observation_id'])
        self.assertEqual(q_free['batch_freight_cny'], '0.00')
        self.assertEqual(q_free['freight_status'], 'confirmed')
        self.assertEqual(q_free['freight_warehouse_id'], 'yiwu')

        status, out_of_scope, _ = self._push(token, {
            **large_batch, 'variant_id': 'v-unmapped', 'quote_destination': '浙江省 金华市 婺城区',
            'quote_freight_cny': '4.00',
        }, sku_id=sku_id)
        self.assertEqual(status, 200, out_of_scope)
        q_other = next(q for q in out_of_scope['detail']['quotes'] if q['id'] == out_of_scope['observation_id'])
        self.assertEqual(q_other['freight_status'], 'estimated')
        self.assertIsNone(q_other['freight_warehouse_id'])

    def test_invalid_inputs_do_not_create_a_sku(self):
        token = self._token()
        samples = [
            {**LISTING, 'confirmed': False},
            {**LISTING, 'market': 'MY'},
            {**LISTING, 'price_local': '18–24'},
            {**LISTING, 'monthly_sales_confirmed': False},
            {**LISTING, 'url': 'https://shopee.sg.example.test/product/11/22'},
            {**LISTING, 'url': 'https://shopee.sg/search?keyword=clip'},
            {**SUPPLIER, 'goods_amount_cny': '27.00'},
            {**SUPPLIER, 'quote_source': []},
            {**SUPPLIER, 'quote_source': 'checkout_order_preview'},
            {**SUPPLIER, 'moq_pieces': 1},
        ]
        for observation in samples:
            with self.subTest(observation=observation):
                status, result, _ = self._push(token, observation, new_sku={'name_zh': '无效样本'})
                self.assertEqual(status, 400, result)
        self.assertEqual(self._push(token, LISTING, sku_id=99999)[0], 404)
        self.assertEqual(self._request('GET', SKU_PATH, token=token)[1], {'items': []})

    def test_tiktok_scoped_view_link_and_market_check(self):
        token = self._token()
        listing = {**LISTING, 'platform': 'tiktok', 'url': 'https://www.tiktok.com/shop/sg/view/product/172000'}
        ok, data, _ = self._push(token, listing, new_sku={'name_zh': 'TikTok 理线夹'})
        self.assertEqual(ok, 200, data)
        self.assertEqual(data['detail']['listings'][0]['platform'], 'tiktok')
        incorrect = {**listing, 'market': 'PH', 'currency': 'PHP'}
        self.assertEqual(self._push(token, incorrect, sku_id=data['sku_id'])[0], 400)
        url = 'https://shop.tiktok.com/pdp/172000?region=sg&tracking=test&region=SG'
        ok, query_scoped, _ = self._push(token, {**listing, 'url': url}, sku_id=data['sku_id'])
        self.assertEqual(ok, 200, query_scoped)
        primary = next(l for l in query_scoped['detail']['listings'] if l['is_primary'])
        self.assertEqual(primary['url'], 'https://shop.tiktok.com/pdp/172000?region=SG')
        for conflicted in (
            'https://shop-my.tiktok.com/sg/pdp/172000',
            'https://shop.tiktok.com/pdp/172000?region=MY&region=SG',
            'https://shop.tiktok.com/sg/pdp/172000?region=MY',
        ):
            with self.subTest(conflicted=conflicted):
                self.assertEqual(self._push(token, {**listing, 'url': conflicted}, sku_id=data['sku_id'])[0], 400)

    def test_v2_database_migrates_without_clearing_existing_rows(self):
        path = self.db_path.parent / 'before.sqlite3'
        with closing(init_db(path)) as db, db:
            db.execute('DROP TABLE browser_pairing')
            db.execute('PRAGMA user_version = 2')
            db.execute("INSERT INTO apify_cache VALUES ('known', '[]', 'old', 'future')")
        with closing(init_db(path)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(db.execute("SELECT cache_key FROM apify_cache").fetchone()[0], 'known')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM browser_pairing').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()

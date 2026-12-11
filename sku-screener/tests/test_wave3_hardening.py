"""Wave 3 regression tests: Yiwugo/Baidu SSR & unit fixes, translator boundaries, GBK base64 upload, TikTok hyphenated URL."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from sku_screener.browser_ingest import _product_url
from sku_screener.collectors.baidu_b2b_client import _extract_landing_url, _infer_province, parse_baidu_b2b_html, search_baidu_b2b
from sku_screener.collectors.supplier_aggregator import render_suppliers_markdown
from sku_screener.collectors.yiwugo_client import parse_yiwugo_detail_html, parse_yiwugo_search_html
from sku_screener.db import init_db, list_skus
from sku_screener.server import create_server
from sku_screener.translator import translate_title


class Wave3HardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_data_dir = os.environ.get('SKU_SCREENER_DATA_DIR')
        os.environ['SKU_SCREENER_DATA_DIR'] = self.tmp.name

    def tearDown(self) -> None:
        if self.prev_data_dir is None:
            os.environ.pop('SKU_SCREENER_DATA_DIR', None)
        else:
            os.environ['SKU_SCREENER_DATA_DIR'] = self.prev_data_dir
        self.tmp.cleanup()

    def test_baidu_empty_http_response_stops_fallback(self) -> None:
        route = 'sku_screener.collectors.baidu_b2b_client'
        blocked = HTTPError('https://b2b.baidu.com/', 403, 'Forbidden', {}, None)
        for fetched, expected_transport in (
            (['<html></html>', blocked], 'direct_no_proxy'),
            ([blocked, '<html></html>'], 'system_proxy'),
        ):
            with self.subTest(transport=expected_transport), \
                    patch(f'{route}._fetch_baidu_b2b_via_http', side_effect=fetched) as http, \
                    patch(f'{route}._fetch_baidu_b2b_via_cdp') as cdp:
                result = search_baidu_b2b('理线夹')
                self.assertEqual((result['count'], result['transport']), (0, expected_transport))
                self.assertEqual(http.call_count, 1 if expected_transport == 'direct_no_proxy' else 2)
                cdp.assert_not_called()

    def test_yiwugo_non_numeric_tier_and_uniform_multi_sku_fixed_quote(self) -> None:
        # 1. Non-numeric tier min ('2-99') must NOT abort SSR parsing of attributes/SKUs
        state_non_num = {
            'c': {
                'detail': {
                    'productDetailVO': {'title': '硅胶桌面理线夹', 'metric': '个', 'startNumber': 2, 'sellPrice': 450},
                    'sdiProductsPriceList': [{'startNumber': '2-99', 'sellPrice': 450}],
                    'productExtendList': [{'name': '材质', 'value': '硅胶'}],
                }
            }
        }
        html1 = f"<script>window.__INITIAL_STATE__ = {json.dumps(state_non_num, ensure_ascii=False)}; var x=1;</script>"
        d1 = parse_yiwugo_detail_html(html1, '123456')
        self.assertEqual(d1['title'], '硅胶桌面理线夹')
        self.assertEqual(d1['attributes'].get('材质'), '硅胶')

        # 2. Multiple same-priced in-stock color SKUs produce valid fixed_quote
        state_multi = {
            'c': {
                'detail': {
                    'productDetailVO': {'title': '金属书包挂钩', 'metric': '个', 'startNumber': 5, 'sellPrice': 650},
                    'productPropertySkuBoList': [
                        {'id': 1, 'propertyValues': '黑色', 'price': 650, 'stockNum': '500'},
                        {'id': 2, 'propertyValues': '银色', 'price': 650, 'stockNum': '300'},
                        {'id': 3, 'propertyValues': '缺货红', 'price': 990, 'stockNum': '0'},
                    ],
                }
            }
        }
        html2 = f"<script>window.__INITIAL_STATE__ = {json.dumps(state_multi, ensure_ascii=False)};</script>"
        d2 = parse_yiwugo_detail_html(html2, '123457')
        self.assertIsNotNone(d2['fixed_quote'])
        self.assertEqual(d2['fixed_quote']['price_cny'], '6.50')
        self.assertEqual(d2['fixed_quote']['moq'], 5)
        self.assertFalse(d2['skus'][2]['in_stock'])
        detail = state_multi['c']['detail']
        detail['productDetailVO']['placeOfDelivery'] = '广东东莞'
        detail['productPropertySkuBoList'] = detail['productPropertySkuBoList'][:1]
        detail['sdiProductsPriceList'] = [{'startNumber': 5, 'sellPrice': 450}]
        single = parse_yiwugo_detail_html(f"<script>window.__INITIAL_STATE__ = {json.dumps(state_multi)};</script>", '123457')
        self.assertEqual(single['supplier_province'], '广东省')
        self.assertIsNone(single['fixed_quote'])
        detail['sdiProductsPriceList'][0]['sellPrice'] = 650
        consistent = parse_yiwugo_detail_html(f"<script>window.__INITIAL_STATE__ = {json.dumps(state_multi)};</script>", '123457')
        self.assertEqual(consistent['fixed_quote']['price_cny'], '6.50')
        search_state = {'c': {'prslist': [{'id': 123457, 'title': '金属挂钩', 'sellPrice': 650}]}}
        html = f"<script>window.__INITIAL_STATE__ = {json.dumps(search_state)}; window.ready = true;</script>"
        self.assertEqual(parse_yiwugo_search_html(html)[0]['offer_id'], '123457')

    def test_baidu_b2b_raw_decode_relative_url_city_province_and_unit_currency(self) -> None:
        self.assertEqual(_infer_province('义乌市'), '浙江省')
        self.assertEqual(_infer_province('深圳市宝安区'), '广东省')
        self.assertEqual(_extract_landing_url('/land?url=https%3A%2F%2Fb2b.baidu.com%2Fland%3Fid%3D9'), 'https://b2b.baidu.com/land?id=9')
        self.assertIsNone(_extract_landing_url('file:///test.txt'))
        self.assertIsNone(_extract_landing_url('/land?url=ftp%3A%2F%2Fexample.test%2Fproduct'))
        payload = {
            'productList': [{
                'id': '999',
                'fullName': '桌面铝合金挂钩',
                'price': '¥7.50',
                'pCurrency': '元/件',
                'minValue': '5个',
                'unit': '件',
                'location': '东莞市',
                'jumpUrl': '//b2b.baidu.com/land?id=999',
            }]
        }
        html_doc = f"<script>window.data = {json.dumps(payload, ensure_ascii=False)}; window.other = {{a:1}};</script>"
        items = parse_baidu_b2b_html(html_doc, keyword='桌面挂钩')
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['price_cny'], '7.50')
        self.assertEqual(items[0]['moq'], 5)
        self.assertTrue(items[0]['fixed_quote'])
        self.assertEqual(items[0]['supplier_province'], '广东省')
        self.assertEqual(items[0]['url'], 'https://b2b.baidu.com/land?id=999')

    def test_supplier_markdown_escapes_captured_title_and_filters_link_scheme(self) -> None:
        item = {
            'title': '挂钩|金属\r\n独立包装', 'url': 'file:///test.txt', 'source_channel': 'baidu_b2b',
            'price_cny': '2.50', 'unit': '件', 'moq': 5, 'min_batch_cash_cny': '12.50',
        }
        markdown = render_suppliers_markdown({
            'summary': {'credible_offers': 1, 'median_credible_price_cny': '2.50',
                        'lowest_credible_unit_price_cny': '2.50', 'lowest_moq_batch_cash_cny': '12.50'},
            'keywords': ['挂钩'], 'channel_status': [], 'lowest_unit_price_top': [item],
            'lowest_moq_cash_top': [{**item, 'url': 'https://example.test/item(1)'}], 'suspect_bait_offers': [],
        })
        rows = [line for line in markdown.splitlines() if line.startswith('| 1 |')]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r'挂钩\|金属 独立包装' in row for row in rows))
        self.assertNotIn('file:', markdown)
        self.assertIn('https://example.test/item%281%29', markdown)

    def test_translator_vietnamese_boundary_and_cafe_detection(self) -> None:
        # Vietnamese 'với' ("with") must NOT be partially corrupted by 'vớ' (socks)
        vi_res = translate_title('Kẹp dây cáp với keo dán', target_language='zh', use_llm=False)
        self.assertNotIn('袜子i', vi_res['translation'])
        # English 'Café' must NOT be misclassified as Vietnamese
        en_res = translate_title('Café desk hook organizer', target_language='zh', use_llm=False)
        self.assertEqual(en_res['source_language'], 'en')

    def test_gbk_base64_upload_and_tiktok_hyphenated_pdp_url(self) -> None:
        # Hyphenated TikTok PDP URL and regional host
        url1, pid1, mkt1 = _product_url('https://shop.tiktok.com/my/pdp/silicone-cable-clip-1729609211752907865', 'tiktok')
        self.assertEqual((pid1, mkt1), ('1729609211752907865', 'MY'))
        url2, pid2, mkt2 = _product_url('https://shop-sg.tiktok.com/pdp/desk-hook-99887766', 'tiktok')
        self.assertEqual((pid2, mkt2), ('99887766', 'SG'))

        # GB18030 CSV uploaded via content_base64 preserves Chinese characters cleanly
        srv = create_server(host='127.0.0.1', port=0)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            gbk_bytes = '商品标题,站点,平台,展示价,月销量,进货价,克重\n桌面硅胶理线夹,SG,shopee,12.50,260,4.50,70\n'.encode('gb18030')
            body = json.dumps({
                'filename': 'gbk_export.csv',
                'content_base64': base64.b64encode(gbk_bytes).decode('ascii'),
            }).encode('utf-8')
            req = Request(f'http://127.0.0.1:{port}/api/import', data=body, headers={'Content-Type': 'application/json'}, method='POST')
            with urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
            conn = init_db()
            try:
                rows = list_skus(conn)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]['name_zh'], '桌面硅胶理线夹')
            finally:
                conn.close()
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3)


if __name__ == '__main__':
    unittest.main()

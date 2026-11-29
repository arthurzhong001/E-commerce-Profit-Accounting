import json
import os
import subprocess
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from commerce_research.collectors.baidu_b2b_client import parse_baidu_b2b_html
from commerce_research.collectors.browser_cdp import (
    _extract_shopee_pdp_summary,
    _extract_shopee_search_cards,
    _extract_tiktok_pdp_summary,
    build_search_url,
    infer_capture_task,
)
from commerce_research.collectors.supplier_aggregator import search_all_suppliers
from commerce_research.collectors.yiwugo_client import (
    parse_yiwugo_api_prslist,
    parse_yiwugo_detail_html,
    parse_yiwugo_search_html,
)
from commerce_research.diagnostics import record_event, render_diagnostics_markdown, summarize_diagnostics
from commerce_research.quick_screen import export_quick_screen, run_quick_screen
from commerce_research.sea_rates import (
    DIRECT_MAIL_MARKETS,
    assess_parcel,
    detect_product_risks,
    evaluate_cross_border_case,
    load_rate_cards,
)
from commerce_research.study.rules import product_identity, sales

PROJECT = Path(__file__).resolve().parents[1]


class SeaRatesAndParcelTests(unittest.TestCase):
    def test_parcel_flags_volumetric_trap_and_rewards_lightweight_items(self):
        light = assess_parcel(90, [15, 8, 2])
        self.assertEqual(light['grade'], 'A')
        self.assertEqual(light['chargeable_weight_g'], 90)
        self.assertEqual(light['warnings'], [])

        bulky = assess_parcel(1450, [36, 24, 28])
        # Volumetric = 36*24*28*1000/6000 = 4032g > 1450g (2.78x)
        self.assertEqual(bulky['chargeable_weight_g'], 4032)
        self.assertEqual(bulky['grade'], 'D')
        self.assertTrue(any('泡货陷阱' in w for w in bulky['warnings']))

    def test_auto_warehouse_routes_zhejiang_to_yiwu_and_guangdong_to_dongguan(self):
        yiwu_case = evaluate_cross_border_case(
            market='PH',
            platform='tiktok',
            supplier_piece_price_cny='3.90',
            weight_g=90,
            retail_price_local='189',
            supplier_platform='yiwugo',
            supplier_province='浙江省',
        )
        self.assertEqual(yiwu_case['warehouse']['id'], 'yiwu')
        self.assertEqual(yiwu_case['verdict'], 'recommended_trial')
        self.assertGreater(Decimal(yiwu_case['steady_state']['profit_cny']), Decimal('4.00'))
        self.assertGreater(
            Decimal(yiwu_case['new_seller_waiver']['profit_cny']),
            Decimal(yiwu_case['steady_state']['profit_cny']),
        )

        dg_case = evaluate_cross_border_case(
            market='MY',
            platform='tiktok',
            supplier_piece_price_cny='4.00',
            weight_g=100,
            retail_price_local='18.90',
            supplier_platform='1688',
            supplier_province='广东省',
        )
        self.assertEqual(dg_case['warehouse']['id'], 'dongguan')
        self.assertTrue(dg_case['steady_state']['meets_target'])

    def test_sg_and_my_buyer_checkout_tax_calibration_and_formula_trace(self):
        sg_pre_tax = evaluate_cross_border_case(
            market='SG',
            platform='tiktok',
            product_name='无电美发造型梳+发夹 10件套',
            supplier_piece_price_cny='3.20',
            weight_g=110,
            retail_price_local='6.70',
            seller_price_includes_tax=False,
        )
        self.assertEqual(sg_pre_tax['cost_breakdown_cny']['tax_per_set_cny'], '0.00')
        self.assertIn('买家结账另付', sg_pre_tax['notes']['tax'])
        self.assertEqual(sg_pre_tax['verdict'], 'recommended_trial')
        self.assertIn('跨境回款净额', sg_pre_tax['formula_trace']['step1_net_payout_cny'])
        self.assertIn('全链路硬成本', sg_pre_tax['formula_trace']['step2_hard_cost_cny'])

        sg_inc_tax = evaluate_cross_border_case(
            market='SG',
            platform='tiktok',
            product_name='无电美发造型梳+发夹 10件套',
            supplier_piece_price_cny='3.20',
            weight_g=110,
            retail_price_local='6.70',
            seller_price_includes_tax=True,
        )
        self.assertGreater(Decimal(sg_inc_tax['cost_breakdown_cny']['tax_per_set_cny']), Decimal('2.00'))

    def test_product_risk_detector_catches_steam_eyemask_and_whitening_strips_without_false_positive_on_comb(self):
        comb_risks = detect_product_risks('无电美发造型梳+发夹 10件套')
        self.assertFalse(comb_risks['auto_has_battery'])
        self.assertFalse(comb_risks['auto_is_liquid_or_paste'])
        self.assertIsNone(comb_risks['auto_regulated_category'])

        mask_case = evaluate_cross_border_case(
            market='SG',
            platform='shopee',
            product_name='自发热蒸汽眼罩 10片装',
            supplier_piece_price_cny='3.20',
            weight_g=150,
            retail_price_local='6.00',
        )
        self.assertTrue(mask_case['parcel']['is_special_goods'])
        self.assertTrue(any('航空特货预警' in r for r in mask_case['loss_reasons']))
        self.assertTrue(any('标品耗材海运垄断预警' in r for r in mask_case['loss_reasons']))

        strips_case = evaluate_cross_border_case(
            market='SG',
            platform='tiktok',
            product_name='V34 美白牙贴 14对(28片)',
            supplier_piece_price_cny='6.30',
            weight_g=55,
            retail_price_local='9.90',
        )
        self.assertIsNotNone(strips_case['parcel']['regulated_category'])
        # Even if profitable on paper, FDA/HSA regulation prevents blind 'recommended_trial'
        self.assertEqual(strips_case['verdict'], 'conditional_trial')

    def test_unverified_price_range_is_never_marked_recommended_trial(self):
        range_case = evaluate_cross_border_case(
            market='SG',
            platform='shopee',
            product_name='无电美发造型梳套装',
            supplier_piece_price_cny='3.00',
            weight_g=95,
            retail_price_local='3.90-8.90',
        )
        self.assertEqual(range_case['price_confidence'], 'unverified_range')
        self.assertEqual(range_case['verdict'], 'verify_variant_price')
        self.assertTrue(any('未核实变体区间' in r for r in range_case['loss_reasons']))

    def test_recommended_price_solver_meets_target_across_all_five_markets(self):
        cards = load_rate_cards()
        for market in DIRECT_MAIL_MARKETS:
            for platform in ('tiktok', 'shopee'):
                sim = evaluate_cross_border_case(
                    market=market,
                    platform=platform,
                    supplier_piece_price_cny='4.50',
                    weight_g=120,
                    retail_price_local=None,
                    target_net_margin='0.18',
                    min_profit_cny='3.00',
                    rate_cards=cards,
                )
                self.assertEqual(sim['price_source'], 'target_margin_simulated')
                self.assertTrue(sim['steady_state']['meets_target'], f'{market} {platform} simulated price missed target')

    def test_indonesia_cross_border_direct_mail_is_blocked_with_reason(self):
        res = evaluate_cross_border_case(
            market='ID',
            platform='tiktok',
            supplier_piece_price_cny='5.00',
            weight_g=100,
            retail_price_local='85000',
        )
        self.assertFalse(res['supported'])
        self.assertEqual(res['verdict'], 'blocked_market')
        self.assertIn('印尼', res['reason'])


class QuickScreenAndCollectorsTests(unittest.TestCase):
    def test_quick_screen_runs_on_demo_json_and_template_csv_with_formula_and_coverage_sections(self):
        demo_json = PROJECT / 'examples' / 'quick-screen-lightweight-demo.json'
        report = run_quick_screen(demo_json)
        self.assertGreaterEqual(report['summary']['recommended_trials'], 4)
        self.assertGreaterEqual(report['summary']['blocked_markets'], 1)
        bulky_rows = [r for r in report['evaluations'] if r['candidate_id'] == 'bulky-storage-trolley-trap']
        self.assertTrue(all(r['verdict'].startswith('reject_') for r in bulky_rows))

        with TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / 'csv-screen'
            csv_input = PROJECT / 'examples' / 'quick-screen-candidates.template.csv'
            cmd = [
                sys.executable, '-B', '-X', 'utf8', '-m', 'commerce_research',
                'quick-screen', '--input', str(csv_input), '--out', str(out_dir),
            ]
            env = dict(os.environ, PYTHONPATH=str(PROJECT))
            proc = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(proc.returncode, 0, proc.stderr)
            md_text = (out_dir / 'quick-screen.md').read_text(encoding='utf-8')
            self.assertIn('平台采集覆盖与异常情况清单', md_text)
            self.assertIn('逐款计算公式明细与为什么盈利/无利润深度拆解', md_text)
            saved = json.loads((out_dir / 'quick-screen.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['summary']['total_evaluations'], 4)

    def test_calc_sku_cli_runs_five_country_matrix_without_input_file(self):
        cmd = [
            sys.executable, '-B', '-X', 'utf8', '-m', 'commerce_research',
            'calc-sku', '--name', '硅胶理线器', '--cost-cny', '2.50', '--weight-g', '65', '--supplier-province', '浙江',
        ]
        env = dict(os.environ, PYTHONPATH=str(PROJECT))
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(len(payload['results']), 10)

    def test_yiwugo_live_c_detail_and_api_prslist_parsers(self):
        prs = [
            {
                'id': 987508422,
                'title': '<em>美发</em>造型梳发夹10件套',
                'sellPrice': 455,
                'startNumber': 200,
                'metric': '套',
                'shopName': '义乌市好梳商行',
                'factoryAddress': '国际商贸城四区',
                'onlineOrderFlag': '1',
            }
        ]
        api_items = parse_yiwugo_api_prslist(prs, keyword='造型梳')
        self.assertEqual(len(api_items), 1)
        self.assertEqual(api_items[0]['price_cny'], '4.55')
        self.assertEqual(api_items[0]['moq'], 200)

        # Live Yiwugo SSR structure under state['c']['detail']
        live_state = {
            'c': {
                'detail': {
                    'productDetailVO': {
                        'id': 987508422,
                        'title': '无电美发造型梳+发夹10件套',
                        'sellPrice': 455,
                        'startNumber': 200,
                        'placeOfDelivery': '浙江省金华市义乌市',
                    },
                    'productPropertySkuBoList': [
                        {'id': 2001, 'propertyValues': '粉色10件套袋装', 'price': 455, 'stock': 99999999999},
                        {'id': 2002, 'propertyValues': '黑色10件套盒装', 'price': 520, 'stock': 3000},
                    ],
                },
                'shop': {'shopName': '义乌市好梳商行'},
            }
        }
        detail_html = f'<html><script>window.__INITIAL_STATE__ = {json.dumps(live_state)};</script></html>'
        detail = parse_yiwugo_detail_html(detail_html, '987508422')
        self.assertEqual(detail['moq_pieces'], 200)
        self.assertEqual(detail['min_unit_price_cny'], '4.55')
        self.assertEqual(detail['max_unit_price_cny'], '5.20')
        self.assertEqual(detail['shop_name'], '义乌市好梳商行')
        self.assertIsNone(detail['skus'][0]['stock'])  # Placeholder 99999999999 normalized cleanly to None (unlimited)
        self.assertEqual(detail['skus'][1]['stock'], 3000)

    def test_baidu_b2b_and_supplier_aggregator_isolate_bait_prices_and_rank_lowest_cost(self):
        b2b_data = {
            'productList': [
                {
                    'id': 'b1',
                    'fullName': '工厂直供<em>蓬松造型梳</em>10件套',
                    'price': '3.10',
                    'pCurrency': '元',
                    'unit': '套',
                    'minValue': 20,
                    'location': '广东揭阳',
                    'from': '搜好货',
                    'fullProviderName': '揭阳市美发制品厂',
                    'jumpUrl': 'https://b2b.baidu.com/land?url=https%3A%2F%2Fwww.912688.com%2Fsupply%2F123.html',
                },
                {
                    'id': 'b2',
                    'fullName': '美发造型梳单只替换装样品',
                    'price': '0.45',
                    'pCurrency': '元',
                    'unit': '个',
                    'minValue': 100,
                    'location': '浙江台州',
                    'from': '慧聪网',
                },
            ]
        }
        b2b_html = f'<script>window.data = {json.dumps(b2b_data)};</script>'
        parsed_b2b = parse_baidu_b2b_html(b2b_html, keyword='蓬松造型梳')
        self.assertEqual(len(parsed_b2b), 2)
        self.assertEqual(parsed_b2b[0]['supplier_province'], '广东省')
        self.assertEqual(parsed_b2b[0]['source_channel'], '爱采购·搜好货')
        self.assertEqual(parsed_b2b[0]['url'], 'https://www.912688.com/supply/123.html')

        fake_yw = {
            'items': [
                {'platform': 'yiwugo', 'source_channel': '义乌购', 'offer_id': 'y1', 'url': 'https://www.yiwugo.com/product/detail/10001.html', 'title': '造型梳10件套', 'price_cny': '4.55', 'unit': '套', 'moq': 200, 'supplier_province': '浙江省'},
                {'platform': 'yiwugo', 'source_channel': '义乌购', 'offer_id': 'y2', 'url': 'https://www.yiwugo.com/product/detail/10002.html', 'title': '造型梳10件套袋装', 'price_cny': '3.80', 'unit': '套', 'moq': 50, 'supplier_province': '浙江省'},
                {'platform': 'yiwugo', 'source_channel': '义乌购', 'offer_id': 'y3', 'url': 'https://www.yiwugo.com/product/detail/10003.html', 'title': '造型梳套装加厚', 'price_cny': '4.20', 'unit': '套', 'moq': 30, 'supplier_province': '浙江省'},
            ]
        }
        with patch('commerce_research.collectors.supplier_aggregator.search_yiwugo', return_value=fake_yw), \
             patch('commerce_research.collectors.supplier_aggregator.search_baidu_b2b', return_value={'items': parsed_b2b}):
            agg = search_all_suppliers('蓬松造型梳', include_1688=False, enrich_yiwugo_top=0)
        self.assertEqual(agg['summary']['lowest_credible_unit_price_cny'], '3.10')
        # 20 sets * 3.10 = 62.00 CNY lowest first-batch MOQ outlay (vs Yiwugo 200 * 4.55 = 910 CNY!)
        self.assertEqual(agg['summary']['lowest_moq_batch_cash_cny'], '62.00')
        self.assertEqual(len(agg['suspect_bait_offers']), 1)
        self.assertEqual(agg['suspect_bait_offers'][0]['price_cny'], '0.45')

    def test_shopee_and_tiktok_xhr_variant_extractors_and_diagnostics_ledger(self):
        shopee_xhr = [{
            'url': 'https://shopee.sg/api/v4/pdp/get_pc?item_id=26300113608&shop_id=270410948',
            'body': {
                'data': {
                    'item': {
                        'item_id': 26300113608,
                        'shop_id': 270410948,
                        'title': '10Pcs Hair Styling Comb & Clips Set',
                        'currency': 'SGD',
                        'sold': 85,
                        'models': [
                            {'model_id': 11, 'name': 'Single Clip (1pc)', 'price': 190000, 'stock': 200, 'has_stock': True, 'sold': 30},
                            {'model_id': 12, 'name': 'Full 10Pcs Comb Set', 'price': 680000, 'stock': 150, 'has_stock': True, 'sold': 55},
                        ],
                    },
                    'product_review': {'historical_sold': 320, 'rating_star': 4.85},
                }
            },
        }]
        pdp = _extract_shopee_pdp_summary(shopee_xhr, 'SG')
        self.assertIsNotNone(pdp)
        self.assertEqual(pdp['price_confidence'], 'verified_variant')
        self.assertEqual(pdp['variants'][1]['price_local'], '6.80')
        self.assertEqual(pdp['in_stock_price_min_local'], '1.90')
        self.assertEqual(pdp['in_stock_price_max_local'], '6.80')

        search_xhr = [{
            'url': 'https://shopee.sg/api/v4/search/search_items?keyword=comb',
            'body': {
                'items': [
                    {'item_basic': {'shopid': 270410948, 'itemid': 26300113608, 'name': '10Pcs Comb Set', 'price': 680000, 'currency': 'SGD', 'sold': 85, 'historical_sold': 320}},
                ]
            },
        }]
        s_cards = _extract_shopee_search_cards(search_xhr, 'SG')
        self.assertEqual(len(s_cards), 1)
        self.assertEqual(s_cards[0]['price_local'], '6.80')
        self.assertEqual(s_cards[0]['sold_period'], 'monthly')

        tt_router = {
            'loaderData': {
                'pdp': {
                    'page_config': {
                        'components_map': [{
                            'component_type': 'product_info',
                            'component_data': {
                                'product_info': {
                                    'product_id': '1729384756102938475',
                                    'seller_id': '749382',
                                    'title': 'Hair Fluffy Comb 10pcs',
                                    'sold_count': 410,
                                    'price': {'currency': 'SGD'},
                                    'skus': [{
                                        'sku_id': '9901',
                                        'stock': 88,
                                        'price': {'sale_price_decimal': '6.90'},
                                        'sku_sale_props': [{'prop_name': 'Set', 'prop_value': '10pcs Pink'}],
                                    }],
                                }
                            },
                        }]
                    }
                }
            }
        }
        tt_html = f'<script id="__MODERN_ROUTER_DATA__" type="application/json">{json.dumps(tt_router)}</script>'
        tt_pdp = _extract_tiktok_pdp_summary(tt_html, 'SG')
        self.assertEqual(tt_pdp['variants'][0]['price_local'], '6.90')

        with TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            record_event(stage='browser_cdp', platform='tiktok', market='PH', action='search', status='verification_required', reason='滑块拦截', hint='人工验证', log_dir=log_dir)
            record_event(stage='domestic_sourcing', platform='baidu_b2b', action='search', status='ok', items_count=25, log_dir=log_dir)
            diag = summarize_diagnostics(log_dir=log_dir)
            self.assertEqual(diag['events_analyzed'], 2)
            md = render_diagnostics_markdown(diag)
            self.assertIn('verification_required', md)
            self.assertIn('baidu_b2b', md)

    def test_vn_and_sg_identities_sales_and_cdp_url_inference(self):
        self.assertEqual(sales('2.5tr+')['lower_bound'], 2500000)
        key_vn, pid_vn, shop_vn, _ = product_identity('shopee', 'https://shopee.vn/product/12345/67890', 'VN')
        self.assertEqual((key_vn, pid_vn, shop_vn), ('shopee:12345:67890', '67890', '12345'))
        key_sg, pid_sg, _, _ = product_identity('tiktok', 'https://shop.tiktok.com/sg/pdp/1729384756102938475', 'SG')
        self.assertEqual((key_sg, pid_sg), ('tiktok:1729384756102938475', '1729384756102938475'))

        url = build_search_url('shopee', 'VN', 'kìm cắt móng thú cưng')
        task, mkt = infer_capture_task(url)
        self.assertEqual((task['platform'], task['kind'], mkt), ('shopee', 'search', 'VN'))

        tt_seo_url = build_search_url('tiktok_seo', 'SG', 'Comb Hair Brush Set')
        self.assertEqual(tt_seo_url, 'https://shop.tiktok.com/sg/k/comb-hair-brush-set')
        seo_task, seo_mkt = infer_capture_task(tt_seo_url)
        self.assertEqual((seo_task['platform'], seo_task['kind'], seo_mkt), ('tiktok', 'search', 'SG'))

    def test_round3_pack_mismatch_isolation_1688_single_spec_and_market_batch_circuit_breaker(self):
        from commerce_research.collectors.browser_cdp import _extract_1688_supplier_summary, capture_market_batch
        from commerce_research.collectors.yiwugo_client import canonical_yiwugo_detail

        canon_url, pid = canonical_yiwugo_detail('https://wap.yiwugo.com/products/934440137')
        self.assertEqual((canon_url, pid), ('https://www.yiwugo.com/product/detail/934440137.html', '934440137'))

        # 1. Pack mismatch: searching '10件套' isolates '3件套' so 3pcs price never wins 10pcs lowest rank
        fake_yw = {
            'items': [
                {'platform': 'yiwugo', 'source_channel': '义乌购', 'offer_id': 'y1', 'url': 'https://www.yiwugo.com/product/detail/10001.html', 'title': '美发造型梳3件套', 'price_cny': '1.80', 'unit': '套', 'moq': 20, 'supplier_province': '浙江省'},
                {'platform': 'yiwugo', 'source_channel': '义乌购', 'offer_id': 'y2', 'url': 'https://www.yiwugo.com/product/detail/10002.html', 'title': '美发造型梳10件套完整版', 'price_cny': '3.50', 'unit': '套', 'moq': 10, 'supplier_province': '浙江省'},
            ]
        }
        with patch('commerce_research.collectors.supplier_aggregator.search_yiwugo', return_value=fake_yw), \
             patch('commerce_research.collectors.supplier_aggregator.search_baidu_b2b', return_value={'items': []}):
            agg = search_all_suppliers('美发造型梳10件套', include_1688=False, enrich_yiwugo_top=0)
        self.assertEqual(agg['summary']['lowest_credible_unit_price_cny'], '3.50')
        self.assertEqual(len(agg['suspect_bait_offers']), 1)
        self.assertIn('件数规格不符', agg['suspect_bait_offers'][0]['price_warning'])

        # 2. 1688 single-spec wholesale ladder + MOQ + weight/dims extractor
        single_spec_cap = {
            'supplier_models': [],
            'supplier_dom': {'title': '拼布包边器四规格一套 - 阿里巴巴', 'sku_rows': [], 'unbound_order_rows': []},
            'supplier_overview': {
                'headline_price_cny': '10.00',
                'moq_pieces': 2,
                'ladder_prices': [{'min_qty': 2, 'price_cny': '10.00'}, {'min_qty': 50, 'price_cny': '8.80'}],
                'supports_dropship': True,
                'packed_weight_g': 120,
                'dimensions_cm': [14, 10, 3],
            },
            'factory': {'legal_name': '义乌市鸿统日用品厂', 'business_mode': '生产加工'},
        }
        sup_sum = _extract_1688_supplier_summary(single_spec_cap, 'https://detail.1688.com/offer/736582088953.html')
        self.assertEqual(sup_sum['price_min_cny'], '10.00')
        self.assertEqual(sup_sum['moq_pieces'], 2)
        self.assertTrue(sup_sum['supports_dropship'])
        self.assertEqual(sup_sum['packed_weight_g'], 120)

        # 3. Country batch: US exit IP pre-trips TikTok, and 2 consecutive Shopee blocks trip Shopee circuit breaker (skipping 3rd URL)
        fake_node = {'matched': False, 'target_market': 'TH', 'observed_country': 'US', 'waited_seconds': 0.0}
        fake_block = {'status': 'platform_access_unavailable', 'platform': 'shopee', 'market': 'TH', 'capture': {}, 'action_required': '流控'}
        with TemporaryDirectory() as tmp, \
             patch('commerce_research.collectors.browser_cdp.ensure_local_browser', return_value={'status': 'attached_existing'}), \
             patch('commerce_research.collectors.browser_cdp.wait_for_market_node', return_value=fake_node), \
             patch('commerce_research.collectors.browser_cdp.capture_url_via_cdp', return_value=fake_block) as mock_cap:
            batch_res = capture_market_batch(
                market='TH',
                tiktok_keywords=['headphone hanger'],
                urls=[
                    'https://shopee.co.th/product/1/101',
                    'https://shopee.co.th/product/2/102',
                    'https://shopee.co.th/product/3/103',
                ],
                out_dir=Path(tmp) / 'th-batch',
                delay_seconds=0,
                circuit_breaker_limit=2,
            )
            # TikTok skipped immediately due to US node (0 calls), Shopee called 2 times then tripped before 3rd URL!
            self.assertEqual(mock_cap.call_count, 2)
            self.assertEqual(batch_res['skipped_by_circuit_breaker'], 2)
            self.assertTrue((Path(tmp) / 'th-batch' / 'batch-summary.md').is_file())

        # 4. Percentage denominator fix (<100%) and automatic diagnostics.md export in quick-screen
        loss_case = evaluate_cross_border_case(
            market='PH',
            platform='shopee',
            product_name='无电美发造型梳10件套',
            supplier_piece_price_cny='3.50',
            weight_g=150,
            retail_price_local='99',
            price_confidence='unverified_listing',
        )
        gap_reason = next(r for r in loss_case['loss_reasons'] if '市场售价低于达标线' in r)
        self.assertIn('需提价 +', gap_reason)
        # Ensure below-target percentage is mathematically < 100%
        self.assertNotIn('低 2', gap_reason)

        with TemporaryDirectory() as tmp:
            out_qs = Path(tmp) / 'qs'
            rep = run_quick_screen(PROJECT / 'examples' / 'quick-screen-lightweight-demo.json')
            exp = export_quick_screen(rep, out_qs)
            self.assertTrue(Path(exp['diagnostics_markdown']).is_file())
            self.assertTrue(Path(exp['diagnostics_json']).is_file())


if __name__ == '__main__':
    unittest.main()


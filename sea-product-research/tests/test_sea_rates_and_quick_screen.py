import json
import os
import subprocess
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from commerce_research.collectors.browser_cdp import build_search_url, infer_capture_task
from commerce_research.collectors.yiwugo_client import parse_yiwugo_detail_html, parse_yiwugo_search_html
from commerce_research.quick_screen import export_quick_screen, run_quick_screen
from commerce_research.sea_rates import (
    DIRECT_MAIL_MARKETS,
    assess_parcel,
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
        # Waiver period profit must be >= steady-state profit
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
    def test_quick_screen_runs_on_demo_json_and_template_csv(self):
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
            self.assertTrue((out_dir / 'quick-screen.md').is_file())
            self.assertTrue((out_dir / 'quick-screen.csv').is_file())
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
        # 5 direct-mail countries x 2 platforms = 10 rows
        self.assertEqual(len(payload['results']), 10)

    def test_yiwugo_ssr_parsers_extract_search_cards_and_sku_prices(self):
        search_html = """
        <html><body>
        <div class="card">
          <a href="/product/detail/984173327.html" title="不锈钢宠物指甲剪防飞溅">不锈钢宠物指甲剪防飞溅</a>
          <span>¥3.80</span><span>20把起批</span>
        </div>
        </body></html>
        """
        cards = parse_yiwugo_search_html(search_html, keyword='宠物指甲剪')
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]['offer_id'], '984173327')
        self.assertEqual(cards[0]['price_cny'], '3.80')
        self.assertEqual(cards[0]['moq'], 20)

        state = {
            'products': {
                'productDetailVO': {'id': 984173327, 'title': '升级款宠物指甲剪', 'startNum': 15},
                'productPropertySkuBoList': [
                    {'id': 1001, 'productId': 984173327, 'propertyValues': '蓝色带锉刀', 'price': 390, 'stockNum': 5000},
                ],
            }
        }
        detail_html = f'<html><script>window.__INITIAL_STATE__ = {json.dumps(state)};</script></html>'
        detail = parse_yiwugo_detail_html(detail_html, '984173327')
        self.assertEqual(detail['moq_pieces'], 15)
        self.assertEqual(detail['skus'][0]['unit_price_cny'], '3.90')
        self.assertEqual(detail['skus'][0]['option_name'], '蓝色带锉刀')

    def test_vn_and_sg_identities_sales_and_cdp_url_inference(self):
        self.assertEqual(sales('2.5tr+')['lower_bound'], 2500000)
        key_vn, pid_vn, shop_vn, _ = product_identity('shopee', 'https://shopee.vn/product/12345/67890', 'VN')
        self.assertEqual((key_vn, pid_vn, shop_vn), ('shopee:12345:67890', '67890', '12345'))
        key_sg, pid_sg, _, _ = product_identity('tiktok', 'https://shop.tiktok.com/sg/pdp/1729384756102938475', 'SG')
        self.assertEqual((key_sg, pid_sg), ('tiktok:1729384756102938475', '1729384756102938475'))

        url = build_search_url('shopee', 'VN', 'kìm cắt móng thú cưng')
        task, mkt = infer_capture_task(url)
        self.assertEqual((task['platform'], task['kind'], mkt), ('shopee', 'search', 'VN'))


if __name__ == '__main__':
    unittest.main()

"""Unit tests for Task 1 (M1): isolated paths, rates tweaks, SQLite DB, scoring gates, importer, CLI."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path

from sku_screener import __main__ as cli
from sku_screener.db import (
    DEFAULT_SETTINGS,
    delete_sku,
    get_settings,
    get_sku_detail,
    init_db,
    list_skus,
    update_settings,
    update_sku_stage,
    upsert_market_listing,
    upsert_sku,
    upsert_supplier_quote,
)
from sku_screener.importer import import_file, parse_sales_count
from sku_screener.rates import evaluate_cross_border_case, load_rate_cards, select_transit_warehouse
from sku_screener.scoring import rescore_all, score_sku


class M1CoreTests(unittest.TestCase):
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

    def test_rates_dynamic_margin_text_and_max_trial_cash(self) -> None:
        res = evaluate_cross_border_case(
            market='SG',
            platform='shopee',
            product_name='铝合金桌面耳机支架',
            supplier_piece_price_cny='12.00',
            weight_g=100,
            moq_pieces=30,
            batch_sets=20,
            pieces_per_selling_unit=2,
            explicit_batch_freight_cny='8.00',
            retail_price_local=None,
            target_net_margin='0.20',
            min_profit_cny='8.00',
            max_trial_cash_cny='300.00',
        )
        self.assertTrue(any('按 20% 净利率倒推' in r for r in res['loss_reasons']))
        self.assertTrue(any('超过上限 ¥300.00' in r for r in res['loss_reasons']))
        self.assertEqual(res['batch']['purchase_pieces'], 40)
        self.assertEqual(res['batch']['purchase_goods_cny'], '480.00')
        self.assertEqual(res['batch']['batch_domestic_freight_cny'], '8.00')
        self.assertEqual(res['batch']['trial_cash_reserve_cny'], '122.00')
        self.assertEqual(res['batch']['trial_inventory_cash_cny'], '610.00')

    def test_direct_rate_defaults_match_workbench_defaults(self) -> None:
        inputs = dict(market='MY', platform='tiktok', supplier_piece_price_cny='55.00', weight_g=60)
        default = evaluate_cross_border_case(**inputs)
        expected = evaluate_cross_border_case(
            **inputs, batch_sets=DEFAULT_SETTINGS['batch_sets'],
            target_net_margin=DEFAULT_SETTINGS['target_net_margin'],
            min_profit_cny=DEFAULT_SETTINGS['min_profit_cny'],
            max_trial_cash_cny=DEFAULT_SETTINGS['max_trial_cash_cny'],
        )
        self.assertEqual(default['batch'], expected['batch'])
        self.assertEqual(default['recommended_min_price_local'], expected['recommended_min_price_local'])
        self.assertEqual(default['loss_reasons'], expected['loss_reasons'])

    def test_starting_freight_requires_matching_quantity_and_warehouse(self) -> None:
        cards = load_rate_cards()
        args = dict(supplier_province='广东省', batch_weight_kg=Decimal('0.45'), required_pieces=15,
                    explicit_batch_freight_cny=Decimal('4.00'), explicit_freight_status='starting_from')
        for quantity, warehouse in ((None, None), (15, None), (None, 'dongguan'), (10, 'dongguan')):
            with self.subTest(quantity=quantity, warehouse=warehouse):
                result = select_transit_warehouse(cards, **args, explicit_freight_quantity=quantity,
                                                  explicit_freight_warehouse_id=warehouse)
                self.assertEqual(result['batch_domestic_freight_cny'], Decimal('5.00'))
                self.assertEqual(result['freight_status'], 'estimated')
                self.assertIsNotNone(result['freight_fallback_reason'])
        matching = select_transit_warehouse(cards, **args, explicit_freight_quantity=15,
                                            explicit_freight_warehouse_id='dongguan')
        self.assertEqual(matching['freight_status'], 'starting_from')
        self.assertEqual(matching['batch_domestic_freight_cny'], Decimal('4.00'))

    def test_unbound_freight_tie_prefers_supplier_region(self) -> None:
        args = dict(batch_weight_kg=Decimal('0.6'), explicit_batch_freight_cny=Decimal('8.00'))
        for province, warehouse in (('浙江省', 'yiwu'), ('广东省', 'dongguan'), (None, 'dongguan')):
            with self.subTest(province=province):
                result = select_transit_warehouse(load_rate_cards(), **args, supplier_province=province)
                self.assertEqual(result['warehouse_id'], warehouse)
                self.assertEqual(result['batch_domestic_freight_cny'], Decimal('8.00'))
                self.assertEqual(result['freight_status'], 'estimated')

    def test_db_defaults_and_preserve_manual_workflow_on_upsert(self) -> None:
        settings = get_settings(self.conn)
        self.assertEqual(settings['target_net_margin'], DEFAULT_SETTINGS['target_net_margin'])
        self.assertEqual(settings['min_profit_cny'], '3.00')
        self.assertEqual(settings['max_trial_cash_cny'], '5000.00')
        self.assertFalse(settings['strict_capital_gate'])

        sid = upsert_sku(self.conn, {'slug': 'clip-1', 'name_zh': '测试夹子', 'weight_g': 90})
        update_sku_stage(self.conn, sid, 'shortlist', notes='已联系义乌工厂确认现货')

        # Re-upsert without overwrite_workflow must keep manual stage and notes
        sid2 = upsert_sku(self.conn, {'slug': 'clip-1', 'name_zh': '测试夹子升级版', 'weight_g': 95, 'stage': 'inbox', 'notes': ''})
        self.assertEqual(sid, sid2)
        detail = get_sku_detail(self.conn, 'clip-1')
        assert detail is not None
        self.assertEqual(detail['sku']['stage'], 'shortlist')
        self.assertEqual(detail['sku']['notes'], '已联系义乌工厂确认现货')
        self.assertEqual(detail['sku']['name_zh'], '测试夹子升级版')

        self.assertTrue(delete_sku(self.conn, 'clip-1'))
        self.assertIsNone(get_sku_detail(self.conn, 'clip-1'))

    def test_scoring_all_six_side_hustle_gates(self) -> None:
        # 1. Passing SKU (SG Shopee high margin, low MOQ, 100g, 260 monthly sales)
        sid = upsert_sku(self.conn, {'slug': 'good-sku', 'name_zh': '铝合金耳机挂架', 'weight_g': 90, 'batch_sets': 15})
        upsert_supplier_quote(self.conn, sid, {'platform': '1688', 'piece_price_cny': '6.00', 'moq_pieces': 5, 'province': '广东省'})
        upsert_market_listing(self.conn, sid, {
            'market': 'SG', 'platform': 'shopee', 'price_local': '12.90',
            'price_confidence': 'verified_variant', 'monthly_sales': 260,
        })
        score_sku(self.conn, sid)
        det = get_sku_detail(self.conn, sid)
        assert det is not None
        sg_shopee = next(s for s in det['snapshots'] if s['market'] == 'SG' and s['platform'] == 'shopee')
        self.assertEqual(sg_shopee['side_hustle_pass'], 1)
        self.assertGreaterEqual(sg_shopee['side_hustle_score'], 75.0)
        self.assertEqual(sg_shopee['gate_flags']['demand_status'], 'pass')

        # Simulated-only channel (e.g. MY tiktok) must NOT pass side_hustle_pass
        my_tt = next(s for s in det['snapshots'] if s['market'] == 'MY' and s['platform'] == 'tiktok')
        self.assertEqual(my_tt['price_source'], 'target_margin_simulated')
        self.assertEqual(my_tt['side_hustle_pass'], 0)

        # 2. The cash reserve pushes an otherwise affordable MOQ over a ¥300 limit:
        #    default soft mode flags capital_ok=False without blocking side_hustle_pass;
        #    explicit strict_capital_gate=True blocks side_hustle_pass.
        update_settings(self.conn, {'max_trial_cash_cny': '300.00', 'strict_capital_gate': False})
        sid_cap = upsert_sku(self.conn, {'slug': 'high-cap', 'name_zh': '高起订收纳架', 'weight_g': 100})
        upsert_supplier_quote(self.conn, sid_cap, {
            'platform': '1688', 'piece_price_cny': '8.00', 'moq_pieces': 30, 'batch_freight_cny': '8.00',
        })
        upsert_market_listing(self.conn, sid_cap, {
            'market': 'SG', 'platform': 'shopee', 'price_local': '15.00',
            'price_confidence': 'verified_variant', 'monthly_sales': 200,
        })
        score_sku(self.conn, sid_cap)
        det_cap = get_sku_detail(self.conn, sid_cap)
        assert det_cap is not None
        cap_snap = next(s for s in det_cap['snapshots'] if s['market'] == 'SG' and s['platform'] == 'shopee')
        self.assertEqual(cap_snap['trial_inventory_cash_cny'], 310.00)
        self.assertTrue(cap_snap['gate_flags']['profit_ok'])
        self.assertFalse(cap_snap['gate_flags']['capital_ok'])
        self.assertEqual(cap_snap['side_hustle_pass'], 1)

        update_settings(self.conn, {'strict_capital_gate': True})
        score_sku(self.conn, sid_cap)
        det_cap_strict = get_sku_detail(self.conn, sid_cap)
        assert det_cap_strict is not None
        cap_snap_strict = next(s for s in det_cap_strict['snapshots'] if s['market'] == 'SG' and s['platform'] == 'shopee')
        self.assertFalse(cap_snap_strict['gate_flags']['capital_ok'])
        self.assertEqual(cap_snap_strict['side_hustle_pass'], 0)
        update_settings(self.conn, {'max_trial_cash_cny': DEFAULT_SETTINGS['max_trial_cash_cny'], 'strict_capital_gate': False})

        # 3. Heavy weight (>300g) & Red Ocean (>1500 sales) & Low Demand (<30 sales)
        sid_heavy = upsert_sku(self.conn, {'slug': 'heavy-red', 'name_zh': '重型金属支架', 'weight_g': 450})
        upsert_supplier_quote(self.conn, sid_heavy, {'platform': '1688', 'piece_price_cny': '5.00', 'moq_pieces': 5})
        upsert_market_listing(self.conn, sid_heavy, {
            'market': 'SG', 'platform': 'shopee', 'price_local': '18.00',
            'price_confidence': 'verified_variant', 'monthly_sales': 3200,
        })
        upsert_market_listing(self.conn, sid_heavy, {
            'market': 'MY', 'platform': 'shopee', 'price_local': '45.00',
            'price_confidence': 'verified_variant', 'monthly_sales': 12,
        })
        score_sku(self.conn, sid_heavy)
        det_h = get_sku_detail(self.conn, sid_heavy)
        assert det_h is not None
        sg_h = next(s for s in det_h['snapshots'] if s['market'] == 'SG' and s['platform'] == 'shopee')
        my_h = next(s for s in det_h['snapshots'] if s['market'] == 'MY' and s['platform'] == 'shopee')
        self.assertFalse(sg_h['gate_flags']['weight_ok'])
        self.assertEqual(sg_h['gate_flags']['demand_status'], 'red_ocean')
        self.assertEqual(sg_h['verdict'], 'high_demand_reject')
        self.assertEqual(sg_h['result']['verdict_label'], '月销超过筛选上限')
        self.assertEqual(my_h['gate_flags']['demand_status'], 'low_demand')
        self.assertEqual(sg_h['side_hustle_pass'], 0)
        self.assertEqual(my_h['side_hustle_pass'], 0)

    def test_scoring_prohibited_and_needs_supplier(self) -> None:
        # Aviation ban item (gas lighter)
        sid_ban = upsert_sku(self.conn, {'slug': 'lighter-1', 'name_zh': '充气打火机丁烷', 'weight_g': 60})
        upsert_supplier_quote(self.conn, sid_ban, {'platform': '1688', 'piece_price_cny': '3.00', 'moq_pieces': 5})
        upsert_market_listing(self.conn, sid_ban, {
            'market': 'SG', 'platform': 'shopee', 'price_local': '10.00',
            'price_confidence': 'verified_variant', 'monthly_sales': 100,
        })
        score_sku(self.conn, sid_ban)
        det_ban = get_sku_detail(self.conn, sid_ban)
        assert det_ban is not None
        sg_ban = next(s for s in det_ban['snapshots'] if s['market'] == 'SG' and s['platform'] == 'shopee')
        self.assertFalse(sg_ban['gate_flags']['safety_ok'])
        self.assertEqual(sg_ban['side_hustle_score'], 0.0)
        self.assertEqual(sg_ban['side_hustle_pass'], 0)

        # Overseas-only SKU without domestic supplier quote
        sid_nosup = upsert_sku(self.conn, {'slug': 'overseas-only', 'name_zh': '待寻源挂钩', 'weight_g': 80})
        upsert_market_listing(self.conn, sid_nosup, {
            'market': 'TH', 'platform': 'shopee', 'price_local': '149', 'monthly_sales': 350,
        })
        summary = score_sku(self.conn, sid_nosup)
        self.assertEqual(summary['best_verdict'], 'needs_supplier')
        self.assertEqual(summary['snapshots'], 0)

    def test_import_csv_sales_parsing_and_idempotency(self) -> None:
        self.assertEqual(parse_sales_count('1.2k'), 1200)
        self.assertEqual(parse_sales_count('500+'), 500)
        self.assertEqual(parse_sales_count('1.5万'), 15000)
        self.assertEqual(parse_sales_count('2,340'), 2340)

        csv_path = Path(self.tmp.name) / 'shopdora_export.csv'
        csv_path.write_text(
            '商品标题,站点,平台,展示价,月销量,商品链接,进货价,克重,起订量\n'
            '桌面理线收纳夹,SG,shopee,11.90,500+,https://shopee.sg/product/1/1001,0.005,75,5\n'
            '爆款硅胶杯盖,MY,tiktok,29.90,1.2k,https://shop.tiktok.com/my/pdp/2002,,60,\n',
            encoding='utf-8-sig',
        )
        r1 = import_file(self.conn, csv_path)
        self.assertEqual(r1['imported_skus'], 2)
        self.assertEqual(r1['listings_upserted'], 2)
        self.assertEqual(r1['quotes_upserted'], 1)
        self.assertEqual(self.conn.execute('SELECT piece_price_cny FROM supplier_quotes').fetchone()[0], '0.005')

        # Mark stage manually and re-import same CSV -> no duplicates, stage preserved
        rows = list_skus(self.conn)
        self.assertEqual(len(rows), 2)
        update_sku_stage(self.conn, rows[0]['id'], 'verifying', notes='待核变体')
        r2 = import_file(self.conn, csv_path)
        self.assertEqual(r2['imported_skus'], 2)
        self.assertEqual(len(list_skus(self.conn)), 2)
        det = get_sku_detail(self.conn, rows[0]['id'])
        assert det is not None
        self.assertEqual(det['sku']['stage'], 'verifying')
        self.assertEqual(det['sku']['notes'], '待核变体')

    def test_import_quick_screen_json_and_cli(self) -> None:
        qs_path = Path(self.tmp.name) / 'sample_qs.json'
        qs_path.write_text(
            json.dumps({
                'schema_version': 'quick-screen-v1',
                'candidates': [
                    {
                        'id': 'clip-demo',
                        'name': '铝合金桌面耳机架',
                        'weight_g': 85,
                        'dimensions_cm': [10, 10, 3],
                        'batch_sets': 15,
                        'suppliers': [
                            {'id': 's1', 'platform': '1688', 'piece_price_cny': '6.50', 'moq_pieces': 2, 'province': '广东省'}
                        ],
                        'market_observations': [
                            {
                                'market': 'SG',
                                'platform': 'shopee',
                                'retail_price_local': '12.50',
                                'price_confidence': 'verified_variant',
                                'monthly_sales': 120,
                                'retail_url': 'https://shopee.sg/product/11/22',
                            }
                        ],
                    }
                ],
            }, ensure_ascii=False),
            encoding='utf-8',
        )

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(['db-import', str(qs_path)])
        self.assertEqual(rc, 0)
        imp_res = json.loads(buf.getvalue())
        self.assertEqual(imp_res['format'], 'quick-screen-v1')
        self.assertEqual(imp_res['imported_skus'], 1)

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli.main(['db-list', '--pass-only', '--json'])
        self.assertEqual(rc2, 0)
        listed = json.loads(buf2.getvalue())
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]['slug'], 'clip-demo')

        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            rc3 = cli.main(['settings', '--set', 'min_profit_cny=10.00'])
        self.assertEqual(rc3, 0)
        set_res = json.loads(buf3.getvalue())
        self.assertEqual(set_res['settings']['min_profit_cny'], '10.00')
        self.assertEqual(set_res['rescore']['rescored_skus'], 1)

        # Direct rescore_all sanity check
        update_settings(self.conn, {'min_profit_cny': '8.00'})
        rs = rescore_all(self.conn)
        self.assertEqual(rs['rescored_skus'], 1)

    def test_extracted_collectors_and_fx_import_cleanly(self) -> None:
        from sku_screener import diagnostics, fx, io as io_mod
        from sku_screener.collectors import baidu_b2b_client, supplier_aggregator, yiwugo_client

        self.assertIn('SGD', fx.FALLBACK_RATES_PER_CNY)
        self.assertTrue(callable(diagnostics.track_platform_call))
        self.assertTrue(callable(io_mod.json_file))
        self.assertTrue(callable(yiwugo_client.search_yiwugo))
        self.assertTrue(callable(baidu_b2b_client.search_baidu_b2b))
        self.assertIsNone(baidu_b2b_client._fetch_baidu_b2b_via_cdp('https://b2b.baidu.com/s?q=test'))
        self.assertTrue(callable(supplier_aggregator.search_all_suppliers))


if __name__ == '__main__':
    unittest.main()

"""Tests for material/structure matching, pre-median isolation, scoring gates, and v5 migration."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from sku_screener import db, scoring, spec_match, translator
from sku_screener.collectors import domestic_sourcing, supplier_aggregator


class SpecMatchUnitTests(unittest.TestCase):
    def test_combo_sizes_and_surface_plating_do_not_change_the_spec(self):
        copper = spec_match.extract_spec_profile('2 in 1 Brass pop-up 38 mm with silicone seal ring, 2 in pack')
        self.assertEqual(copper['materials'], ['copper'])
        self.assertEqual(copper['sizes'], ['38mm'])
        plastic = spec_match.extract_spec_profile('3 in 1 Brass-plated plastic drain cover, 3 in box, 5 in set, 2 in')
        self.assertEqual(plastic['materials'], ['plastic'])
        self.assertEqual(plastic['sizes'], ['2in'])
        inches = spec_match.extract_spec_profile('12 inches, 3 in 1pc, 2 in 10, 2 in stock, Top 10 in MY')
        self.assertEqual(inches['sizes'], ['12inches'])
        family, kind, dimensions = spec_match._parse_size_token(inches['sizes'][0])
        self.assertEqual((family, kind), ('length', 'scalar'))
        self.assertAlmostEqual(dimensions[0], 304.8)
        mismatch = spec_match.evaluate_quote_match(copper, 'Silicone pop-up drain 38 mm')
        self.assertEqual(mismatch['status'], 'mismatch')

    def test_color_only_bronze_is_not_treated_as_copper(self):
        profile = spec_match.extract_spec_profile('ABS塑料古铜色防臭地漏芯 铜色外观')
        self.assertNotIn('copper', profile['materials'])
        self.assertIn('plastic', profile['materials'])

    def test_composite_silicone_seal_ring_exempt_for_copper_body(self):
        profile = spec_match.extract_spec_profile('全铜弹跳防臭地漏芯 配硅胶密封圈 卫生间下水道')
        self.assertEqual(profile['materials'], ['copper'])
        self.assertIn('popup', profile['structures'])

    def test_copper_popup_rejects_silicone_rubber_and_gravity_flap(self):
        target = spec_match.build_sku_spec_profile({
            'name_zh': 'Universal inner core for odorproof bathroom floor drain',
            'spec_material': '全铜',
            'spec_structure': '弹跳',
            'notes': '旧错误备注：纯机械硅胶',
        })
        self.assertEqual(target['materials'], ['copper'])
        self.assertEqual(target['structures'], ['popup'])

        rubber_res = spec_match.evaluate_quote_match(
            target,
            '硅胶防臭地漏芯 防虫胶塞 卫生间下水管',
            quote_supplier='日照厚荣橡胶有限公司',
        )
        self.assertEqual(rubber_res['status'], 'mismatch')
        self.assertTrue(any('材质不一致' in r for r in rubber_res['reasons']))

        flap_res = spec_match.evaluate_quote_match(
            target,
            '全铜重力翻板防臭地漏芯',
            quote_supplier='温州卫浴五金厂',
        )
        self.assertEqual(flap_res['status'], 'mismatch')
        self.assertTrue(any('结构/款式不一致' in r for r in flap_res['reasons']))

        good_res = spec_match.evaluate_quote_match(
            target,
            '加厚全铜弹跳防臭地漏芯 带硅胶密封圈',
            quote_supplier='台州铜艺卫浴厂',
        )
        self.assertEqual(good_res['status'], 'matched')

    def test_supplier_name_rubber_hint_flags_mismatch_against_metal_target(self):
        target = spec_match.build_sku_spec_profile({'name_zh': '地漏芯', 'spec_material': '全铜'})
        res = spec_match.evaluate_quote_match(
            target,
            '通用卫生间防臭地漏芯',
            quote_supplier='任县明磊橡胶制品厂',
        )
        self.assertEqual(res['status'], 'mismatch')
        self.assertTrue(any('供应商' in r for r in res['reasons']))

    def test_aggregator_excludes_mismatched_material_before_median_calculation(self):
        b2b_items = [
            {
                'platform': 'baidu_b2b', 'offer_id': f'sil-{i}', 'url': f'https://example.test/sil-{i}',
                'title': '硅胶防臭地漏芯 下水管胶塞', 'price_cny': '1.00', 'unit': '个', 'moq': 1,
                'fixed_quote': True, 'shop_name': '橡胶厂', 'supplier_province': '河北省',
            }
            for i in range(6)
        ] + [
            {
                'platform': 'baidu_b2b', 'offer_id': f'cu-{i}', 'url': f'https://example.test/cu-{i}',
                'title': '全铜弹跳防臭地漏芯 配硅胶密封圈', 'price_cny': price, 'unit': '个', 'moq': 2,
                'fixed_quote': True, 'shop_name': '铜业五金厂', 'supplier_province': '浙江省',
            }
            for i, price in enumerate(('12.00', '13.00', '14.00', '15.00'))
        ]
        with (
            patch.object(supplier_aggregator, 'search_yiwugo', return_value={'status': 'empty', 'items': [], 'error': None}),
            patch.object(supplier_aggregator, 'search_baidu_b2b', return_value={'status': 'ok', 'items': b2b_items, 'error': None}),
        ):
            report = supplier_aggregator.search_all_suppliers('全铜弹跳地漏芯', include_1688=False, strict_quotes=True)
        self.assertEqual(report['summary']['credible_offers'], 4)
        self.assertEqual(report['summary']['suspect_or_mismatch_offers'], 6)
        self.assertEqual(report['summary']['median_credible_price_cny'], '13.50')

    def test_translator_recognizes_copper_popup_and_warns_when_material_missing(self):
        with_spec = translator.translate_title('Solid brass pop-up floor drain core', use_llm=False)
        self.assertIn('全铜', with_spec['keyword'])
        self.assertIn('弹跳', with_spec['keyword'])
        self.assertIn('全铜/黄铜', with_spec['materials'])
        self.assertNotIn('spec_warning', with_spec)
        self.assertNotIn('warning', with_spec)

        generic = translator.translate_title(
            'Universal inner core for odorproof bathroom floor drain, anti-odor sewer accessory',
            use_llm=False,
        )
        self.assertEqual(generic['materials'], [])
        self.assertIn('未写明材质', generic.get('spec_warning', ''))
        self.assertNotIn('warning', generic)


class SpecMatchPersistenceAndScoringTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / 'spec.sqlite'

    def test_domestic_sourcing_rejects_mismatch_and_ranks_matched_first(self):
        with closing(db.init_db(self.db_path)) as conn:
            sid = db.upsert_sku(conn, {
                'slug': 'drain-cu',
                'name_zh': 'Universal inner core for odorproof bathroom floor drain',
                'weight_g': 110,
                'spec_material': '全铜',
                'spec_structure': '弹跳',
            })

        report = {
            'channel_status': [
                {'platform': 'baidu_b2b', 'status': 'ok', 'offers_captured': 3},
                {'platform': 'yiwugo', 'status': 'empty', 'offers_captured': 0},
            ],
            'all_credible_offers': [
                {
                    'platform': 'baidu_b2b', 'offer_id': 'rub1', 'url': 'https://example.test/rub1',
                    'title': '硅胶防臭地漏芯 橡胶塞', 'unit': '个', 'price_cny': '1.10', 'moq': 1,
                    'fixed_quote': True, 'shop_name': '日照厚荣橡胶有限公司', 'supplier_province': '山东省',
                },
                {
                    'platform': 'baidu_b2b', 'offer_id': 'unk1', 'url': 'https://example.test/unk1',
                    'title': '通用防臭地漏芯 卫浴配件', 'unit': '个', 'price_cny': '4.00', 'moq': 1,
                    'fixed_quote': True, 'shop_name': '义乌日用百货厂', 'supplier_province': '浙江省',
                },
                {
                    'platform': 'baidu_b2b', 'offer_id': 'cu1', 'url': 'https://example.test/cu1',
                    'title': '全铜弹跳防臭地漏芯 配硅胶密封圈', 'unit': '个', 'price_cny': '9.50', 'moq': 1,
                    'fixed_quote': True, 'shop_name': '台州铜艺五金厂', 'supplier_province': '浙江省',
                    'image_url': 'https://img.example.test/cu1.jpg',
                },
            ],
        }
        with patch.object(domestic_sourcing, 'search_all_suppliers', return_value=report):
            res = domestic_sourcing._source_into_db(self.db_path, sid, '防臭地漏芯')
        self.assertEqual(res['imported'], 2)
        self.assertEqual([c['offer_id'] for c in res['candidates']], ['cu1', 'unk1'])
        self.assertEqual(res['candidates'][0]['image_url'], 'https://img.example.test/cu1.jpg')

        only_rubber = {
            'channel_status': [
                {'platform': 'baidu_b2b', 'status': 'ok', 'offers_captured': 1},
                {'platform': 'yiwugo', 'status': 'empty', 'offers_captured': 0},
            ],
            'all_credible_offers': [report['all_credible_offers'][0]],
        }
        with patch.object(domestic_sourcing, 'search_all_suppliers', return_value=only_rubber):
            empty_res = domestic_sourcing._source_into_db(self.db_path, sid, '防臭地漏芯')
        self.assertEqual(empty_res['imported'], 0)
        self.assertIn('材质/结构不符', empty_res['hint'])

    def test_scoring_blocks_mismatched_quote_and_keeps_unannotated_pass(self):
        with closing(db.init_db(self.db_path)) as conn:
            sid_cu = db.upsert_sku(conn, {
                'slug': 'sg-drain-cu',
                'name_zh': 'Universal inner core for odorproof bathroom floor drain',
                'weight_g': 65,
                'spec_material': '全铜',
                'spec_structure': '弹跳',
            })
            db.upsert_supplier_quote(conn, sid_cu, {
                'platform': 'baidu_b2b',
                'supplier_name': '日照厚荣橡胶有限公司',
                'piece_price_cny': '3.00',
                'moq_pieces': 1,
                'is_selected': True,
                'raw': {'source': 'domestic_sourcing', 'title': '硅胶防臭地漏芯 下水管用'},
            })
            listing = {
                'market': 'SG', 'platform': 'tiktok', 'currency': 'SGD',
                'price_local': '9.16', 'price_confidence': 'unverified_listing',
                'title': 'Universal inner core for odorproof bathroom floor drain',
            }
            db.upsert_market_listing(conn, sid_cu, {**listing, 'monthly_sales': 120})
            scoring.score_sku(conn, sid_cu)
            det = db.get_sku_detail(conn, sid_cu)
            sg_snap = next(s for s in det['snapshots'] if s['market'] == 'SG' and s['platform'] == 'tiktok')
            self.assertEqual(sg_snap['side_hustle_pass'], 0)
            self.assertEqual(sg_snap['verdict'], 'verify_supplier_quote')
            self.assertEqual(sg_snap['gate_flags']['spec_match_status'], 'mismatch')
            self.assertEqual(det['quotes'][0]['spec_match']['status'], 'mismatch')
            for sales, verdict in ((4, 'low_demand_reject'), (2000, 'high_demand_reject')):
                db.upsert_market_listing(conn, sid_cu, {**listing, 'monthly_sales': sales})
                scoring.score_sku(conn, sid_cu)
                scored = db.get_sku_detail(conn, sid_cu)
                sg_snap = next(s for s in scored['snapshots'] if s['market'] == 'SG' and s['platform'] == 'tiktok')
                self.assertEqual(sg_snap['verdict'], verdict)
                self.assertEqual(sg_snap['gate_flags']['spec_match_status'], 'mismatch')

            sid_plain = db.upsert_sku(conn, {
                'slug': 'plain-hook',
                'name_zh': '桌面挂钩',
                'weight_g': 60,
            })
            db.upsert_supplier_quote(conn, sid_plain, {
                'platform': '1688', 'supplier_name': '手工录入', 'piece_price_cny': '2.00', 'is_selected': True,
            })
            db.upsert_market_listing(conn, sid_plain, {
                'market': 'SG', 'platform': 'shopee', 'currency': 'SGD',
                'price_local': '9.90', 'price_confidence': 'verified_variant', 'monthly_sales': 120,
            })
            scoring.score_sku(conn, sid_plain)
            det_plain = db.get_sku_detail(conn, sid_plain)
            plain_snap = next(s for s in det_plain['snapshots'] if s['market'] == 'SG' and s['platform'] == 'shopee')
            self.assertEqual(plain_snap['side_hustle_pass'], 1)
            self.assertEqual(plain_snap['gate_flags']['spec_match_status'], 'unverified')

    def test_schema_v4_migrates_to_current_version_preserving_rows(self):
        v4_sql = """
        CREATE TABLE skus (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT UNIQUE NOT NULL,
            name_zh TEXT NOT NULL,
            name_en TEXT,
            category TEXT NOT NULL DEFAULT 'general',
            stage TEXT NOT NULL DEFAULT 'inbox',
            source_channel TEXT NOT NULL DEFAULT 'manual',
            weight_g REAL,
            dimensions_json TEXT,
            pieces_per_selling_unit INTEGER NOT NULL DEFAULT 1,
            selling_units_per_order INTEGER NOT NULL DEFAULT 1,
            batch_sets INTEGER,
            has_battery INTEGER NOT NULL DEFAULT 0,
            is_liquid_or_paste INTEGER NOT NULL DEFAULT 0,
            is_magnetic INTEGER NOT NULL DEFAULT 0,
            fragile INTEGER NOT NULL DEFAULT 0,
            regulated_category TEXT,
            image_url TEXT,
            notes TEXT NOT NULL DEFAULT '',
            tags_json TEXT NOT NULL DEFAULT '[]',
            best_market TEXT,
            best_platform TEXT,
            best_profit_cny REAL,
            best_net_margin REAL,
            best_verdict TEXT,
            best_score REAL NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO skus (slug, name_zh, created_at, updated_at)
        VALUES ('legacy-1', '旧库测试品', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        PRAGMA user_version = 4;
        """
        raw_conn = sqlite3.connect(str(self.db_path))
        raw_conn.executescript(v4_sql)
        raw_conn.commit()
        raw_conn.close()

        with closing(db.init_db(self.db_path)) as conn:
            ver = conn.execute('PRAGMA user_version;').fetchone()[0]
            self.assertEqual(ver, db.SCHEMA_VERSION)
            cols = {r['name'] for r in conn.execute('PRAGMA table_info(skus)').fetchall()}
            self.assertTrue({'spec_material', 'spec_structure', 'spec_size'}.issubset(cols))
            row = conn.execute("SELECT * FROM skus WHERE slug = 'legacy-1'").fetchone()
            self.assertIsNotNone(row)
            self.assertIsNone(row['spec_material'])

    def test_demand_gate_rejects_no_sales_zero_and_below_300_cumulative(self):
        with closing(db.init_db(self.db_path)) as conn:
            def eval_case(slug: str, *, monthly_sales=None, sales_raw=None):
                sid = db.upsert_sku(conn, {'slug': slug, 'name_zh': '硅胶防溅垫', 'weight_g': 90})
                db.upsert_supplier_quote(conn, sid, {
                    'platform': '1688', 'supplier_name': '义乌硅胶厂', 'piece_price_cny': '3.00', 'is_selected': True,
                    'raw': {'title': '硅胶防溅垫'},
                })
                db.upsert_market_listing(conn, sid, {
                    'market': 'SG', 'platform': 'tiktok', 'currency': 'SGD',
                    'price_local': '12.50', 'price_confidence': 'unverified_listing',
                    'monthly_sales': monthly_sales, 'sales_raw': sales_raw,
                })
                scoring.score_sku(conn, sid)
                det = db.get_sku_detail(conn, sid)
                return next(s for s in det['snapshots'] if s['market'] == 'SG' and s['platform'] == 'tiktok')

            s_none = eval_case('sales-none', sales_raw=None)
            self.assertEqual(s_none['gate_flags']['demand_status'], 'no_sales')
            self.assertEqual(s_none['side_hustle_pass'], 0)
            self.assertEqual(s_none['verdict'], 'low_demand_reject')
            self.assertLessEqual(s_none['side_hustle_score'], 25.0)

            s_zero = eval_case('sales-zero', sales_raw='0')
            self.assertEqual(s_zero['gate_flags']['demand_status'], 'no_sales')
            self.assertEqual(s_zero['side_hustle_pass'], 0)
            self.assertLessEqual(s_zero['side_hustle_score'], 25.0)

            s_low = eval_case('sales-139', sales_raw='139')
            self.assertEqual(s_low['gate_flags']['demand_status'], 'low_demand')
            self.assertEqual(s_low['side_hustle_pass'], 0)
            self.assertEqual(s_low['verdict'], 'low_demand_reject')
            self.assertLessEqual(s_low['side_hustle_score'], 40.0)

            s_ok = eval_case('sales-350', sales_raw='350')
            self.assertEqual(s_ok['gate_flags']['demand_status'], 'cumulative_ok')
            self.assertEqual(s_ok['side_hustle_pass'], 1)
            self.assertTrue(s_ok['gate_flags']['needs_sales_check'])

            s_month = eval_case('sales-m120', monthly_sales=120, sales_raw='120')
            self.assertEqual(s_month['gate_flags']['demand_status'], 'pass')
            self.assertEqual(s_month['side_hustle_pass'], 1)
            self.assertFalse(s_month['gate_flags']['needs_sales_check'])

    def test_size_conflict_and_unrecognized_structure_never_auto_match(self):
        # 12 mm target vs 8 mm supplier silicone earplugs -> mismatch (both spaced and adjacent CJK)
        target_spaced = spec_match.build_sku_spec_profile({'name_zh': '12 mm 硅胶耳塞', 'spec_material': '硅胶'})
        res_spaced = spec_match.evaluate_quote_match(target_spaced, '8 mm 硅胶耳塞')
        self.assertEqual(res_spaced['status'], 'mismatch')
        self.assertTrue(any('尺寸规格不一致' in r for r in res_spaced['reasons']))

        target_cjk = spec_match.build_sku_spec_profile({'name_zh': '硅胶耳塞12mm', 'spec_material': '硅胶'})
        res_cjk = spec_match.evaluate_quote_match(target_cjk, '食品级硅胶耳塞8mm')
        self.assertEqual(res_cjk['status'], 'mismatch')

        # Unrecognized explicit structure (#215 / #187) must stay unverified even when material matches
        target_215 = spec_match.build_sku_spec_profile({
            'name_zh': 'TREVOR Earplugs', 'spec_material': '液态硅胶',
            'spec_structure': '三层隔音降噪睡眠耳塞含收纳盒',
        })
        res_215 = spec_match.evaluate_quote_match(target_215, '液态硅胶耳塞')
        self.assertEqual(res_215['status'], 'unverified')
        self.assertTrue(any('无法仅靠材质自动确认' in r for r in res_215['reasons']))


if __name__ == '__main__':
    unittest.main()

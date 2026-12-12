"""Unit tests for third-party CSV/TSV vendor presets across importer, discovery_pipeline, and CLI."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from sku_screener import __main__ as cli_main
from sku_screener import db, discovery_pipeline as dp, importer


class CsvVendorPresetsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._prev_data_dir = os.environ.get('SKU_SCREENER_DATA_DIR')
        os.environ['SKU_SCREENER_DATA_DIR'] = self._tmp.name
        self.conn = db.init_db()

    def tearDown(self) -> None:
        self.conn.close()
        if self._prev_data_dir is None:
            os.environ.pop('SKU_SCREENER_DATA_DIR', None)
        else:
            os.environ['SKU_SCREENER_DATA_DIR'] = self._prev_data_dir
        self._tmp.cleanup()

    def test_1_zhixia_utf8_sig_monthly_vs_total_price_range_and_seller_type(self) -> None:
        csv_path = Path(self._tmp.name) / 'zhixia_export.csv'
        csv_path.write_text(
            '商品ID,商品标题,国家站点,当地售价(MYR),近30天销量,总销量,店铺类型,Shopee链接\n'
            'zx-101,硅胶水槽防溅垫斜坡款,马来西亚,RM29.90 - RM45.00,320,8500,跨境店,https://shopee.com.my/Mat-i.11.101\n'
            'zx-102,硅胶水槽挡水条加长款,马来西亚,RM 35.50 - RM 49.00,180,4200,本土店,https://shopee.com.my/Strip-i.22.102\n',
            encoding='utf-8-sig',
        )

        # Upstream discovery import: auto-detects zhixia, parses lower bound 29.9 MYR, prioritizes monthly sales, local/CB flags
        disc_res = dp.import_discovery_csv(
            self.conn,
            csv_path,
            category_bucket='home_cleaning',
            source_type='shopee_my_list',
            search_keyword='silicone sink splash guard',
        )
        self.assertEqual(disc_res['detected_preset'], 'zhixia')
        self.assertEqual(disc_res['inserted'], 2)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM skus').fetchone()[0], 0)

        rows = self.conn.execute(
            'SELECT title, observed_price_local, observed_currency, observed_sales_hint, sales_count_est, is_local_seller_hint '
            'FROM discovery_candidates ORDER BY id'
        ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertAlmostEqual(rows[0]['observed_price_local'], 29.9)
        self.assertEqual(rows[0]['observed_currency'], 'MYR')
        self.assertEqual(rows[0]['observed_sales_hint'], '320')
        self.assertEqual(rows[0]['sales_count_est'], 320)
        self.assertEqual(rows[0]['is_local_seller_hint'], 0)
        self.assertEqual(rows[1]['is_local_seller_hint'], 1)
        self.assertIs(dp._parse_local_flag('跨境店'), False)
        self.assertIs(dp._parse_local_flag('本土店'), True)
        self.assertIs(dp._parse_local_flag('海外仓'), True)

        # Downstream importer: writes 近30天销量 to monthly_sales (non-None) and keeps price_confidence='unverified_listing'
        imp_res = importer.import_file(self.conn, csv_path, rescore=False)
        self.assertEqual(imp_res['detected_preset'], 'zhixia')
        self.assertEqual(imp_res['imported_skus'], 2)
        self.assertEqual(imp_res['listings_upserted'], 2)

        listings = self.conn.execute(
            'SELECT title, market, platform, currency, price_local, price_confidence, monthly_sales, sales_raw '
            'FROM market_listings ORDER BY id'
        ).fetchall()
        self.assertEqual(listings[0]['market'], 'MY')
        self.assertEqual(listings[0]['platform'], 'shopee')
        self.assertEqual(listings[0]['currency'], 'MYR')
        self.assertEqual(listings[0]['price_local'], '29.90')
        self.assertEqual(listings[0]['price_confidence'], 'unverified_listing')
        self.assertEqual(listings[0]['monthly_sales'], 320)
        self.assertEqual(listings[0]['sales_raw'], '320')

    def test_2_dianba_gbk_bracket_currency_and_overseas_origin(self) -> None:
        csv_path = Path(self._tmp.name) / 'dianba_export.csv'
        content = (
            '商品ID,产品标题,所属站点,折后价(SGD),原价(SGD),30日销量(件),历史销量,发货地,产品链接\n'
            'db-201,宠物免耗材静电除毛刷,新加坡,S$15.80,S$24.00,410,9800,中国大陆,https://shopee.sg/Brush-i.33.201\n'
        )
        csv_path.write_bytes(content.encode('gbk'))

        self.assertIs(dp._parse_local_flag('中国大陆'), False)
        disc_res = dp.import_discovery_csv(
            self.conn,
            csv_path,
            category_bucket='pet_supplies',
            source_type='shopee_sg_list',
            search_keyword='pet hair remover',
        )
        self.assertEqual(disc_res['detected_preset'], 'dianba')
        self.assertEqual(disc_res['inserted'], 1)
        cand = self.conn.execute(
            'SELECT observed_price_local, observed_currency, sales_count_est, is_local_seller_hint FROM discovery_candidates'
        ).fetchone()
        self.assertAlmostEqual(cand['observed_price_local'], 15.8)
        self.assertEqual(cand['observed_currency'], 'SGD')
        self.assertEqual(cand['sales_count_est'], 410)
        self.assertIs(bool(cand['is_local_seller_hint']), False)

        # Downstream import verifies 折后价(SGD) beats 原价(SGD), 30日销量(件) -> monthly_sales
        imp_res = importer.import_file(self.conn, csv_path, rescore=False)
        self.assertEqual(imp_res['detected_preset'], 'dianba')
        listing = self.conn.execute(
            'SELECT market, currency, price_local, price_confidence, monthly_sales FROM market_listings'
        ).fetchone()
        self.assertEqual(listing['market'], 'SG')
        self.assertEqual(listing['currency'], 'SGD')
        self.assertEqual(listing['price_local'], '15.80')
        self.assertEqual(listing['price_confidence'], 'unverified_listing')
        self.assertEqual(listing['monthly_sales'], 410)

    def test_3_xiapu_tsv_cumulative_only_never_pollutes_monthly_sales_and_wan_parse(self) -> None:
        tsv_path = Path(self._tmp.name) / 'xiapu_export.tsv'
        tsv_path.write_text(
            '产品编号\t商品名称\t站点\t售价\t累计销量\t货源地\t详情页链接\n'
            'xp-301\t双面宠物开结梳\tMY\tRM32.00~RM48.00\t1.2万\t中国发货\thttps://shopee.com.my/Comb-i.44.301\n',
            encoding='utf-8',
        )

        # Verify parse_sales_count_est supports Chinese 万, k, +, comma-separated thousands
        self.assertEqual(dp.parse_sales_count_est('1.2万'), 12000)
        self.assertEqual(dp.parse_sales_count_est('3.5k'), 3500)
        self.assertEqual(dp.parse_sales_count_est('500+'), 500)
        self.assertEqual(dp.parse_sales_count_est('1,200'), 1200)

        # Downstream importer: cumulative-only TSV MUST leave monthly_sales=None and preserve sales_raw
        imp_res = importer.import_file(self.conn, tsv_path, rescore=False)
        self.assertEqual(imp_res['detected_preset'], 'xiapu')
        self.assertEqual(imp_res['imported_skus'], 1)
        listing = self.conn.execute(
            'SELECT price_local, currency, monthly_sales, sales_raw, sales_period, price_confidence FROM market_listings'
        ).fetchone()
        self.assertEqual(listing['price_local'], '32.00')
        self.assertEqual(listing['currency'], 'MYR')
        self.assertIsNone(listing['monthly_sales'])
        self.assertEqual(listing['sales_raw'], '1.2万')
        self.assertEqual(listing['sales_period'], 'cumulative')
        self.assertEqual(listing['price_confidence'], 'unverified_listing')

        # Upstream discovery falls back to cumulative_sales when monthly column is absent
        disc_res = dp.import_discovery_csv(
            self.conn,
            tsv_path,
            category_bucket='pet_supplies',
            source_type='shopee_my_list',
            search_keyword='cat dematting comb',
        )
        self.assertEqual(disc_res['detected_preset'], 'xiapu')
        cand = self.conn.execute(
            'SELECT observed_price_local, observed_currency, observed_sales_hint, sales_count_est, is_local_seller_hint '
            'FROM discovery_candidates'
        ).fetchone()
        self.assertAlmostEqual(cand['observed_price_local'], 32.0)
        self.assertEqual(cand['observed_currency'], 'MYR')
        self.assertEqual(cand['observed_sales_hint'], '1.2万')
        self.assertEqual(cand['sales_count_est'], 12000)
        self.assertEqual(cand['is_local_seller_hint'], 0)

    def test_4_shopee_seller_centre_english_headers_auto_and_explicit_preset(self) -> None:
        csv_path = Path(self._tmp.name) / 'shopee_seller.csv'
        csv_path.write_text(
            'Item ID,Product Name,Site,Original Price,Historical Sold\n'
            '99887766,Silicone Drain Hair Catcher 2pcs,MY,RM 28.50,640\n',
            encoding='utf-8-sig',
        )

        # Auto preset
        res_auto = importer.import_file(self.conn, csv_path, preset='auto', rescore=False)
        self.assertEqual(res_auto['detected_preset'], 'shopee_seller')
        self.assertEqual(res_auto['imported_skus'], 1)
        self.assertEqual(res_auto['listings_upserted'], 1)

        # Explicit shopee_seller preset
        res_explicit = importer.import_file(self.conn, csv_path, preset='shopee_seller', rescore=False)
        self.assertEqual(res_explicit['detected_preset'], 'shopee_seller')
        self.assertEqual(res_explicit['imported_skus'], 1)

        listing = self.conn.execute(
            'SELECT market, platform, price_local, currency, monthly_sales, sales_raw FROM market_listings'
        ).fetchone()
        self.assertEqual(listing['market'], 'MY')
        self.assertEqual(listing['platform'], 'shopee')
        self.assertEqual(listing['price_local'], '28.50')
        self.assertEqual(listing['currency'], 'MYR')
        self.assertIsNone(listing['monthly_sales'])
        self.assertEqual(listing['sales_raw'], '640')

        # Upstream discovery also accepts both auto and explicit shopee_seller
        disc_res = dp.import_discovery_csv(
            self.conn,
            csv_path,
            category_bucket='home_cleaning',
            source_type='shopee_my_list',
            preset='shopee_seller',
        )
        self.assertEqual(disc_res['detected_preset'], 'shopee_seller')
        self.assertEqual(disc_res['inserted'], 1)

    def test_5_indonesia_rows_skipped_and_cli_preset_parsing(self) -> None:
        mixed_path = Path(self._tmp.name) / 'mixed_id_my.csv'
        mixed_path.write_text(
            '商品ID,商品标题,国家站点,当地售价(MYR),近30天销量,总销量,Shopee链接\n'
            'id-row-1,印尼站跳过商品,ID,RM30.00,200,1000,https://shopee.co.id/Item-i.1.1\n'
            'my-row-2,马来站保留商品,MY,RM30.00,200,1000,https://shopee.com.my/Item-i.2.2\n',
            encoding='utf-8-sig',
        )
        res = importer.import_file(self.conn, mixed_path, preset='zhixia', rescore=False)
        self.assertEqual(res['imported_skus'], 1)
        self.assertEqual(res['skipped'], 1)
        markets = [r[0] for r in self.conn.execute('SELECT market FROM market_listings').fetchall()]
        self.assertEqual(markets, ['MY'])

        # Verify build_parser parses --preset for both db-import and discovery-import-csv
        parser = cli_main.build_parser()
        args_imp = parser.parse_args(['db-import', str(mixed_path), '--preset', 'zhixia', '--no-rescore'])
        self.assertEqual(args_imp.command, 'db-import')
        self.assertEqual(args_imp.preset, 'zhixia')

        args_disc = parser.parse_args([
            'discovery-import-csv', '--file', str(mixed_path),
            '--category', 'home_cleaning', '--source', 'shopee_my_list', '--preset', 'dianba',
        ])
        self.assertEqual(args_disc.command, 'discovery-import-csv')
        self.assertEqual(args_disc.preset, 'dianba')


if __name__ == '__main__':
    unittest.main()

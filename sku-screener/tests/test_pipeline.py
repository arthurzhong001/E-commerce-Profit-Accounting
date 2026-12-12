"""Tests for result-first pipeline enrichment, batch sourcing, translator concepts, and CLI bool flags."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from sku_screener import __main__ as cli_main
from sku_screener import db, diagnostics, importer, pipeline, rates, scoring, server, translator


class PipelineAndTranslatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'test_workbench.sqlite3'
        self.conn = db.init_db(self.db_path)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def test_sales_cutoff_uses_same_calendar_at_write_and_read(self) -> None:
        observed = '2026-12-06T17:05:00+00:00'
        cutoff = '2026-12-07'
        as_of = datetime.fromisoformat(observed)
        sid = db.upsert_sku(self.conn, {'slug': 'calendar', 'name_zh': '日历边界'})
        lid = db.upsert_market_listing(self.conn, sid, {
            'market': 'MY', 'platform': 'tiktok', 'price_local': '20',
            'monthly_sales': 120, 'sales_observed_at': observed, 'sales_window_end': cutoff,
        })
        self.assertEqual(self.conn.execute('SELECT sales_window_end FROM market_listings WHERE id=?', (lid,)).fetchone()[0], cutoff)
        self.assertEqual(scoring.is_monthly_sales_stale(observed, sales_window_end=cutoff, as_of=as_of), (False, 0, cutoff))
        self.assertTrue(scoring.is_monthly_sales_stale(observed, sales_window_end='2026-12-08', as_of=as_of)[0])
        self.assertEqual(scoring.is_price_observation_stale(cutoff, as_of=as_of), (False, 0, cutoff))
        future = '2026-12-08T00:00:00+08:00'
        self.assertEqual(scoring.is_price_observation_stale(future, as_of=as_of), (True, -1, future))

    def test_freight_from_price_ignores_free_shipping_thresholds_and_years(self) -> None:
        for text in ('运费5元起', '快递 ¥5 起', '5元起', '运费 起'):
            self.assertIsNotNone(db.FREIGHT_STARTING_RE.search(text), text)
        for text in ('满30元起包邮', '满 30元起免运费', '2025年起', '2025起', '¥5起订', '运费 ¥5.00'):
            self.assertIsNone(db.FREIGHT_STARTING_RE.search(text), text)

    def test_diagnostics_reads_a_tail_across_chunk_boundaries(self) -> None:
        root = Path(self.tmp.name)
        log = diagnostics.log_path(root)
        log.write_bytes((b'{}\n' * 45000) + b'null\n' + '\n'.join(
            json.dumps({'id': i, 'reason': '测试' * 45000}, ensure_ascii=False) for i in range(2)
        ).encode() + b'\n{"truncated":')
        records = diagnostics.read_recent_events(limit=2, log_dir=root)
        self.assertEqual([row['id'] for row in records], [0, 1])
        self.assertEqual(records[0]['reason'], '测试' * 45000)
        self.assertEqual(diagnostics.read_recent_events(limit=0, log_dir=root), [])

    def test_diagnostics_recent_requires_parseable_time_and_escapes_notes(self) -> None:
        root = Path(self.tmp.name)
        now = datetime.now(timezone.utc)
        newest = {'platform': 'yiwugo', 'status': 'error', 'reason': '价格|变化\r\n请重试'}
        rows = [
            newest, {**newest, 'timestamp': 'bad-date'},
            {**newest, 'timestamp': (now - timedelta(minutes=90)).isoformat()},
            {**newest, 'timestamp': now.replace(tzinfo=None).isoformat()},
        ]
        diagnostics.log_path(root).write_text('\n'.join(json.dumps(row) for row in rows), encoding='utf-8')
        self.assertEqual(diagnostics.read_recent_events(since_minutes=30, log_dir=root), [rows[-1]])
        summary = diagnostics.summarize_diagnostics(log_dir=root, since_minutes=30)
        rendered = diagnostics.render_diagnostics_markdown(summary)
        self.assertIn(r'价格\|变化 请重试', rendered)
        self.assertEqual(len(rendered.splitlines()), 3)

    def test_overweight_no_snapshot_rejects_and_market_without_scores_clears_summary(self) -> None:
        heavy = db.upsert_sku(self.conn, {
            'slug': 'large-volume', 'name_zh': '大箱', 'weight_g': 300, 'dimensions_cm': [60, 60, 60], 'stage': 'sourcing',
        })
        db.upsert_supplier_quote(self.conn, heavy, {'piece_price_cny': '4', 'supplier_name': '甲供应商'})
        db.upsert_market_listing(self.conn, heavy, {
            'market': 'MY', 'platform': 'tiktok', 'price_local': '29', 'monthly_sales': 120,
        })
        scored = scoring.score_sku(self.conn, heavy)
        self.assertEqual(scored['snapshots'], 0)
        self.assertEqual(scored['best_verdict'], 'reject_overweight')
        over = next(s for s in pipeline.enrich_sku_summaries(self.conn, db.list_skus(self.conn), db.get_settings(self.conn))
                    if s['id'] == heavy)
        self.assertEqual(over['result_bucket'], 'rejected')
        self.assertIn('36000g', over['auto_rejection_reason'])

        db.update_settings(self.conn, {'markets': ['SG']})
        sid = db.upsert_sku(self.conn, {'slug': 'scope-only', 'name_zh': '夹子', 'weight_g': 60, 'stage': 'sourcing'})
        db.upsert_supplier_quote(self.conn, sid, {'piece_price_cny': '4', 'supplier_name': '甲供应商'})
        for market, currency in (('SG', 'SGD'), ('MY', 'MYR')):
            db.upsert_market_listing(self.conn, sid, {
                'market': market, 'platform': 'tiktok', 'currency': currency, 'price_local': '22', 'monthly_sales': 120,
            })
        scoring.score_sku(self.conn, sid)
        settings = db.get_settings(self.conn)
        rows = db.list_skus(self.conn, search='scope-only')
        self.assertGreater(rows[0]['best_score'], 0)
        self.assertIsNotNone(rows[0]['best_verdict'])
        my_row = pipeline.enrich_sku_summaries(self.conn, rows, settings, markets=['MY'])[0]
        self.assertIsNone(my_row['best_verdict'])
        self.assertEqual(my_row['best_score'], 0)
        self.assertIsNone(my_row['best_profit_cny'])
        self.assertEqual(my_row['best_market'], 'MY')

    def test_translator_new_concepts_and_features_intact(self) -> None:
        self.assertEqual(len(translator.FEATURES), 18)
        self.assertEqual(translator.FEATURES[0][0], '可重复使用')
        cases = [
            ('AT.PICK Pickleball Paddle Edge Protection Film', '匹克球拍护边条'),
            ('TREVOR Triple Noise Reduction Earplugs Silicone', '硅胶睡眠耳塞'),
            ('Anak tudung separuh awning keras 1inci', '硬檐头巾打底帽'),
            ('ผ้าห่อตัวแมว กันข่วน ตัดเล็บ', '猫咪防抓包裹巾'),
            ('สปริงก้ามปูห้อยพระ สแตนเลส 304', '不锈钢佛牌蟹钳扣'),
        ]
        for title, expected in cases:
            res = translator.translate_title(title, target_language='zh', use_llm=False)
            self.assertIn(expected, res['keyword'], f'{title} -> {res}')

    def test_cli_parse_setting_bool_flag(self) -> None:
        self.assertIs(cli_main._parse_setting_value('strict_capital_gate', 'false'), False)
        self.assertIs(cli_main._parse_setting_value('strict_capital_gate', 'true'), True)
        self.assertIs(cli_main._parse_setting_value('strict_capital_gate', '0'), False)
        self.assertIs(cli_main._parse_setting_value('strict_capital_gate', '1'), True)
        with self.assertRaises(ValueError):
            cli_main._parse_setting_value('strict_capital_gate', 'maybe')

    def test_enrichment_buckets_no_fake_cost_and_weight_range(self) -> None:
        # 1. Verified sample (recommended / verified_sample: all 5 checks met)
        s1 = db.upsert_sku(self.conn, {
            'slug': 's1', 'name_zh': '硅胶睡眠耳塞', 'weight_g': 45, 'weight_status': 'confirmed',
            'dimensions_cm': [8.5, 8.5, 2.5], 'stage': 'sourcing',
            'spec_material': '硅胶', 'spec_structure': '降噪耳塞',
        })
        db.upsert_market_listing(self.conn, s1, {
            'market': 'MY', 'platform': 'tiktok', 'price_local': '19.81', 'currency': 'MYR',
            'price_confidence': 'verified_variant', 'monthly_sales': 120, 'url': 'https://shop.tiktok.com/my/pdp/1',
            'raw': {'variant': '三层降噪灰+黑盒'},
        })
        db.upsert_supplier_quote(self.conn, s1, {
            'platform': '1688', 'supplier_name': '测试工厂', 'piece_price_cny': '5.00', 'moq_pieces': 1,
            'batch_freight_cny': '4.00', 'freight_status': 'confirmed', 'freight_quantity': 15,
            'freight_warehouse_id': 'dongguan', 'spec_verified_status': 'confirmed_same',
            'notes': '硅胶三层降噪耳塞同款',
            'url': 'https://detail.1688.com/offer/1.html', 'is_selected': True,
        })
        scoring.score_sku(self.conn, s1)

        # 2. Prelim profitable (recommended / prelim_profitable)
        s2 = db.upsert_sku(self.conn, {'slug': 's2', 'name_zh': '匹克球拍护边条', 'weight_g': 35, 'stage': 'sourcing'})
        db.upsert_market_listing(self.conn, s2, {
            'market': 'MY', 'platform': 'tiktok', 'price_local': '18.60', 'currency': 'MYR',
            'price_confidence': 'unverified_listing', 'sales_raw': '576', 'url': 'https://shop.tiktok.com/my/pdp/2',
        })
        db.upsert_supplier_quote(self.conn, s2, {
            'platform': 'baidu_b2b', 'supplier_name': '爱采购店', 'piece_price_cny': '4.50', 'moq_pieces': 1,
            'url': 'https://b2b.baidu.com/land?id=2', 'is_selected': True,
        })
        scoring.score_sku(self.conn, s2)

        # 3. Missing quote + missing weight -> needs_sourcing with w50/w150/w250 range
        s3 = db.upsert_sku(self.conn, {'slug': 's3', 'name_zh': 'Anak tudung awning keras', 'weight_g': None, 'stage': 'sourcing'})
        db.upsert_market_listing(self.conn, s3, {
            'market': 'MY', 'platform': 'tiktok', 'price_local': '14.10', 'currency': 'MYR',
            'price_confidence': 'unverified_listing', 'sales_raw': '912', 'url': 'https://shop.tiktok.com/my/pdp/3',
            'is_primary': False,
        })
        scoring.score_sku(self.conn, s3)

        # 4. Rejected SKU
        s4 = db.upsert_sku(self.conn, {'slug': 's4', 'name_zh': '低销商品', 'weight_g': 50, 'stage': 'rejected'})
        db.upsert_market_listing(self.conn, s4, {
            'market': 'PH', 'platform': 'tiktok', 'price_local': '99.00', 'currency': 'PHP',
            'price_confidence': 'unverified_listing', 'sales_raw': '5',
        })

        items = db.list_skus(self.conn, limit=50)
        enriched = pipeline.enrich_sku_summaries(self.conn, items, db.get_settings(self.conn))
        by_id = {r['id']: r for r in enriched}

        self.assertEqual(by_id[s1]['result_bucket'], 'recommended')
        self.assertEqual(by_id[s1]['verify_tier'], 'verified_sample')
        self.assertIsNotNone(by_id[s1]['max_piece_price_cny'])

        self.assertEqual(by_id[s2]['result_bucket'], 'recommended')
        self.assertEqual(by_id[s2]['verify_tier'], 'prelim_profitable')

        self.assertEqual(by_id[s3]['result_bucket'], 'needs_sourcing')
        self.assertIsNone(by_id[s3]['max_piece_price_cny'])
        self.assertTrue(by_id[s3]['weight_estimated'])
        self.assertIn('w50', by_id[s3]['max_piece_price_range'])
        self.assertIn('w250', by_id[s3]['max_piece_price_range'])
        self.assertIn('250g', by_id[s3]['reason_summary'])
        self.assertIn('硬檐头巾打底帽', by_id[s3]['suggested_zh_keyword'])

        self.assertEqual(by_id[s4]['result_bucket'], 'rejected')
        counts = pipeline.compute_bucket_counts(enriched)
        self.assertEqual(counts, {
            'recommended': 2, 'verified_sample': 1, 'prelim_profitable': 1,
            'needs_sourcing': 1, 'rejected': 1, 'total': 4,
        })

    def test_batch_sourcing_and_bucket_api(self) -> None:
        s1 = db.upsert_sku(self.conn, {'slug': 'b1', 'name_zh': 'Pickleball Edge Guard Tape', 'weight_g': 35, 'stage': 'sourcing'})
        db.upsert_market_listing(self.conn, s1, {
            'market': 'MY', 'platform': 'tiktok', 'price_local': '18.60', 'currency': 'MYR', 'sales_raw': '576',
        })
        s2 = db.upsert_sku(self.conn, {'slug': 'b2', 'name_zh': 'UnknownxyzItem', 'weight_g': 40, 'stage': 'sourcing'})
        db.upsert_market_listing(self.conn, s2, {
            'market': 'SG', 'platform': 'tiktok', 'price_local': '9.90', 'currency': 'SGD', 'sales_raw': '400',
        })

        def fake_source(path: Path, sku_id: int, kw: str) -> dict:
            return {'imported': 1, 'score': {'pass_channels': 1}, 'hint': None, 'channels': []}

        jobs = pipeline.BatchSourcingJobs(source_fn=fake_source)
        job = jobs.start(self.db_path, markets=['MY', 'SG'], limit=10, only_missing_quotes=True)
        for _ in range(30):
            st = jobs.status(job['job_id'])
            if st and st['status'] != 'running':
                break
            time.sleep(0.05)
        self.assertEqual(st['status'], 'completed')
        self.assertEqual(st['total'], 2)
        self.assertEqual(st['imported_total'], 1)
        self.assertEqual(st['passed_count'], 1)
        self.assertEqual(st['skipped_count'], 1)

        httpd = server.create_server('127.0.0.1', 0, self.db_path)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            req = Request(f'http://127.0.0.1:{port}/api/skus?bucket=needs_sourcing&markets=MY,SG')
            with urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode('utf-8'))
            self.assertEqual(len(data['items']), 2)
            self.assertEqual(data['bucket_counts']['needs_sourcing'], 2)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_sensitive_goods_fail_profit_gate_across_listing_languages(self) -> None:
        settings = db.get_settings(self.conn)
        examples = (
            ('USB Rechargeable Desk Fan', {}, '带电商品'),
            ('Plain product', {'is_liquid_or_paste': True}, '液体或膏体'),
            ('Pelekat Bermagnet', {}, '带磁商品'),
            ('ครีมกันแดด SPF 50', {}, '化妆品或个人护理品'),
            ('Máy đo huyết áp bắp tay', {}, '医疗器械或药品'),
            ('Makanan ringan perisa keju', {}, '食品或保健品'),
            ('Hàng nhái túi xách', {}, '疑似仿牌'),
            ('Portable Power Bank', {}, '航空禁限运高危品'),
        )
        for title, flags, reason in examples:
            with self.subTest(title=title):
                response = scoring.evaluate_single_simulation({
                    'market': 'MY', 'platform': 'tiktok', 'product_name': title,
                    'weight_g': 65, 'supplier_piece_price_cny': '2.50',
                    'retail_price_local': '29.90', 'monthly_sales': 120, **flags,
                }, settings)
                self.assertTrue(response['result']['steady_state']['meets_target'])
                self.assertFalse(response['side_hustle_pass'])
                self.assertEqual(response['gate_flags']['screening_block'], reason)

        for title in ('Battery storage case', 'Empty glass perfume bottle', 'ซองใส่บัตร', '食品级硅胶封口夹', 'Food sealing clips'):
            with self.subTest(title=title):
                self.assertIsNone(rates.detect_product_risks(title)['screening_block'])

    def test_sensitive_titles_distinguish_accessories_from_actual_contents(self) -> None:
        plain = (
            '凝胶坐垫', '空喷雾瓶', 'Empty spray bottle', 'Toothpaste squeezer', 'Shampoo bottle holder',
            '洗发水壁挂架', 'No battery required', 'Without battery', '免充电', 'Cat food bowl', '猫粮勺',
            '吹风机支架', '路由器收纳盒', '插头挂钩', '隐形眼镜盒', '奶瓶刷',
            'Empty Perfume Bottle 50ml', 'Refillable perfume atomizer', '香水分装瓶', 'botol minyak wangi kosong',
            'Skincare Organizer', 'Fridge storage bin',
        )
        restricted = (
            'skincare', 'face cream', 'hand cream', 'body lotion', 'lip balm', '洗面奶', '面霜', '乳液', '护手霜',
            '免钉胶', '玻璃胶', 'uv gel', 'cleaning spray', 'reed diffuser', 'hand warmer', '暖手宝',
            'thermometer', '体温计', '膏药', 'kem dưỡng', 'ครีมบำรุง', 'obat', 'ubat', 'gamot',
            'Empty spray bottle + cleaning spray refill', 'No battery required / rechargeable hand warmer',
            'Perfume Bottle 50ml', '女士香水瓶装 30ml', 'Botol minyak wangi 30ml', 'Skincare fridge',
        )
        for title in plain + restricted:
            with self.subTest(title=title):
                self.assertEqual(bool(rates.detect_product_risks(title)['screening_block']), title in restricted)
        self.assertTrue(rates.detect_product_risks('Perfume Bottle 50ml')['aviation_ban_risk'])
        self.assertEqual(rates.detect_product_risks('Skincare fridge')['screening_block'], '带电或无线设备')

    def test_ceiling_without_snapshot_accounts_for_dimensions_and_market_currency(self) -> None:
        settings = db.get_settings(self.conn)
        listing = {'market': 'MY', 'platform': 'tiktok', 'currency': 'MYR', 'price_local': '35'}
        cards = rates.load_rate_cards()
        fx_map = {'MYR': Decimal('0.62'), 'SGD': Decimal('0.18')}
        sku = {'weight_g': 60}
        slim, _, _ = pipeline._compute_max_piece_price(sku, listing, settings, cards, fx_map)
        bulky, _, _ = pipeline._compute_max_piece_price(
            {**sku, 'dimensions_json': '[32,25,5]'}, listing, settings, cards, fx_map,
        )
        self.assertLess(bulky, slim)
        _, rng, _ = pipeline._compute_max_piece_price({'dimensions_cm': [32, 25, 5]}, listing, settings, cards, fx_map)
        _, unmeasured, _ = pipeline._compute_max_piece_price({}, listing, settings, cards, fx_map)
        for band in ('w50', 'w150', 'w250'):
            self.assertLess(rng[band], unmeasured[band])
        self.assertEqual(
            pipeline._compute_max_piece_price(sku, {**listing, 'currency': 'SGD'}, settings, cards, fx_map)[:2],
            (None, None),
        )
        for displayed, expected in (('3.90-6.70', '3.90'), ('RM 12.00', '12.00')):
            parsed, _, _ = pipeline._compute_max_piece_price(sku, {**listing, 'price_local': displayed}, settings, cards, fx_map)
            direct, _, _ = pipeline._compute_max_piece_price(sku, {**listing, 'price_local': expected}, settings, cards, fx_map)
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed, direct)

    def test_import_skips_indonesia_and_legacy_indonesia_does_not_enter_sourcing(self) -> None:
        cases = {
            'products.csv': 'id,title,market,platform,url\nid-csv,理线夹,印尼,shopee,\n'
                            'id-url,理线夹,,shopee,https://shopee.co.id/cable-clip-i.123.456\n'
                            'id-mobile,理线夹,,shopee,https://m.shopee.co.id/product/123/456\n'
                            'id-host,理线夹,,tiktok,https://shop-id.tiktok.com/pdp/123\n'
                            'id-path,理线夹,,tiktok,https://www.tiktok.com/shop/id/pdp/123\n'
                            'id-region,理线夹,,tiktok,https://shop.tiktok.com/pdp/123?region=id\n',
            'discovery.json': json.dumps({'market': 'Indonesia', 'rows': [{'title': '平口夹', 'platform': 'tiktok'}]}),
            'quick.json': json.dumps({'schema_version': 'quick-screen-v1', 'candidates': [
                {'id': 'id-q', 'name': '理线夹', 'market_observations': [{'market': 'ID', 'platform': 'tiktok'}]},
                {'id': 'mixed-q', 'name': '卡扣', 'market_observations': [
                    {'market': 'ID', 'platform': 'tiktok'}, {'market': 'MY', 'platform': 'tiktok'},
                ]},
            ]}),
        }
        for filename, content in cases.items():
            path = Path(self.tmp.name) / filename
            path.write_text(content, encoding='utf-8')
            result = importer.import_file(self.conn, path, default_market='MY', rescore=False)
            self.assertEqual(result['imported_skus'], int(filename == 'quick.json'))
        self.assertEqual([row[0] for row in self.conn.execute('SELECT market FROM market_listings')], ['MY'])

        legacy = db.upsert_sku(self.conn, {'slug': 'legacy-id', 'name_zh': '理线夹'})
        db.upsert_market_listing(self.conn, legacy, {'market': 'ID', 'platform': 'tiktok', 'price_local': '21000'})
        rows = pipeline.enrich_sku_summaries(self.conn, db.list_skus(self.conn, search='legacy-id'), db.get_settings(self.conn))
        self.assertEqual(rows[0]['result_bucket'], 'rejected')

    def test_demand_rejections_take_precedence_over_supplier_scope(self) -> None:
        for demand, verdict in (
            ('low_demand', 'low_demand_reject'), ('red_ocean', 'high_demand_reject'),
        ):
            result = {'price_source': 'observed_market_price', 'verdict': 'verify_supplier_quote'}
            scoring._apply_demand_verdict(result, demand)
            self.assertEqual(result['verdict'], verdict)

    def test_auto_rejections_update_buckets_and_exclude_batch_sourcing(self) -> None:
        def sku(slug: str, *, name: str = 'Cable clips') -> int:
            return db.upsert_sku(self.conn, {'slug': slug, 'name_zh': name, 'weight_g': 60, 'stage': 'sourcing'})

        def listing(sid: int, *, market: str = 'MY', price: str = '22.90', **fields) -> None:
            db.upsert_market_listing(self.conn, sid, {
                'external_key': f'apify:fixture:{market}', 'market': market, 'platform': 'tiktok',
                'price_local': price, 'currency': {'MY': 'MYR', 'PH': 'PHP'}[market],
                'source': 'apify', 'price_confidence': 'unverified_listing', 'is_primary': True, **fields,
            })

        danger = sku('sensitive')
        listing(danger, title='Máy đo huyết áp bắp tay', sales_raw='900')
        low = sku('low-sales')
        listing(low, sales_raw='29')
        no_sales = sku('no-sales')
        listing(no_sales)
        loss = sku('losing')
        listing(loss, price='4.00', monthly_sales=120)
        db.upsert_supplier_quote(self.conn, loss, {'platform': '1688', 'piece_price_cny': '12.00', 'is_selected': True})
        scoring.score_sku(self.conn, loss)

        mixed = sku('mixed-demand')
        listing(mixed, market='PH', sales_raw='10')
        listing(mixed, sales_raw='400')
        stale = sku('old-sales')
        listing(stale, monthly_sales=5, sales_observed_at='2024-01-01')

        httpd, port = self._start_server()
        try:
            def get(path: str) -> dict:
                with urlopen(f'http://127.0.0.1:{port}/api{path}', timeout=5) as response:
                    return json.load(response)

            rejected = {r['id']: r for r in get('/skus?bucket=rejected')['items']}
            self.assertEqual(set(rejected), {danger, low, no_sales, loss})
            self.assertEqual(rejected[danger]['auto_rejection_reason'], '医疗器械或药品')
            self.assertEqual(rejected[loss]['auto_rejection_reason'], '现有报价按当前售价测算亏损')
            self.assertEqual(get(f'/skus/{low}')['auto_rejection_reason'], '缺销量或销量低于门槛')
            self.assertEqual(rejected[low]['stage'], 'sourcing')
            self.assertEqual({r['id'] for r in get('/skus?bucket=rejected&market=PH')['items']}, {mixed})
            self.assertEqual({r['id'] for r in get('/skus?bucket=needs_sourcing')['items']}, {mixed, stale})

            queued = pipeline.BatchSourcingJobs._select_targets(
                self.conn, sku_ids=[danger, low, no_sales, loss, mixed, stale], markets={'MY'},
                limit=10, only_missing_quotes=False,
            )
            self.assertEqual([r['sku_id'] for r in queued], [mixed, stale])

            listing(low, sales_raw='450')
            self.assertIsNone(get(f'/skus/{low}')['auto_rejection_reason'])
            self.assertIn(low, {r['id'] for r in get('/skus?bucket=needs_sourcing')['items']})
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_verified_sample_gates_and_snapshot_ceiling_reuse(self) -> None:
        # Missing monthly_sales, missing spec_match, missing freight -> prelim_profitable
        s_gap = db.upsert_sku(self.conn, {
            'slug': 'gap-1', 'name_zh': '硅胶耳塞待补证据', 'weight_g': 100, 'stage': 'sourcing',
            'spec_material': '硅胶', 'spec_structure': '三层降噪耳塞',
        })
        db.upsert_market_listing(self.conn, s_gap, {
            'market': 'MY', 'platform': 'tiktok', 'price_local': '16.79', 'currency': 'MYR',
            'price_confidence': 'verified_variant', 'sales_raw': '2188', 'is_primary': True,
        })
        db.upsert_supplier_quote(self.conn, s_gap, {
            'platform': '1688', 'supplier_name': '义乌工厂', 'piece_price_cny': '6.50', 'moq_pieces': 1,
            'province': '浙江省', 'batch_freight_cny': None, 'notes': '8/9代降噪盒装', 'is_selected': True,
        })
        scoring.score_sku(self.conn, s_gap)

        # MOQ > 15 batch_sets -> prelim_profitable
        s_moq = db.upsert_sku(self.conn, {
            'slug': 'gap-moq', 'name_zh': '硅胶耳塞高起订量', 'weight_g': 45, 'stage': 'sourcing',
            'spec_material': '硅胶', 'spec_structure': '降噪耳塞',
        })
        db.upsert_market_listing(self.conn, s_moq, {
            'market': 'MY', 'platform': 'tiktok', 'price_local': '19.81', 'currency': 'MYR',
            'price_confidence': 'verified_variant', 'monthly_sales': 120, 'is_primary': True,
        })
        db.upsert_supplier_quote(self.conn, s_moq, {
            'platform': '1688', 'supplier_name': '测试工厂', 'piece_price_cny': '5.00', 'moq_pieces': 50,
            'province': '广东省', 'batch_freight_cny': '4.00', 'notes': '硅胶降噪耳塞', 'is_selected': True,
        })
        scoring.score_sku(self.conn, s_moq)

        items = db.list_skus(self.conn, limit=50)
        enriched = pipeline.enrich_sku_summaries(self.conn, items, db.get_settings(self.conn))
        by_id = {r['id']: r for r in enriched}

        self.assertEqual(by_id[s_gap]['result_bucket'], 'recommended')
        self.assertEqual(by_id[s_gap]['verify_tier'], 'prelim_profitable')
        self.assertIn('30天真实月销', by_id[s_gap]['missing_sample_checks'])
        self.assertIn('同规格报价', by_id[s_gap]['missing_sample_checks'])
        self.assertIn('实付国内运费', by_id[s_gap]['missing_sample_checks'])
        self.assertIn('待补：', by_id[s_gap]['reason_summary'])

        # Snapshot max_piece_price_cny reused directly (matches profit_snapshots row)
        snap_gap = self.conn.execute(
            'SELECT max_piece_price_cny FROM profit_snapshots WHERE sku_id=? AND side_hustle_pass=1 LIMIT 1',
            (s_gap,),
        ).fetchone()
        self.assertAlmostEqual(by_id[s_gap]['max_piece_price_cny'], round(float(snap_gap['max_piece_price_cny']), 2), places=2)

        self.assertEqual(by_id[s_moq]['verify_tier'], 'prelim_profitable')
        self.assertTrue(any('起订量(50)' in c for c in by_id[s_moq]['missing_sample_checks']))

    def test_verified_variant_overwrite_protection_and_manual_isolation(self) -> None:
        s1 = db.upsert_sku(self.conn, {'slug': 'prot-1', 'name_zh': '护边条', 'weight_g': 30, 'stage': 'sourcing'})
        db.upsert_market_listing(self.conn, s1, {
            'market': 'MY', 'platform': 'tiktok', 'external_key': 'apify:abc123',
            'price_local': '15.90', 'currency': 'MYR', 'price_confidence': 'verified_variant',
            'source': 'apify', 'is_primary': True, 'observed_at': '2026-12-06T05:00:00+00:00',
            'url': 'https://shop.tiktok.com/my/pdp/abc123',
        })
        # 1) Newer apify_ingest_listings must NOT overwrite verified_variant
        db.apify_ingest_listings(self.conn, [{
            'slug': 'prot-1', 'market': 'MY', 'platform': 'tiktok', 'external_key': 'apify:abc123',
            'title': 'Updated Title', 'url': 'https://shop.tiktok.com/my/pdp/abc123', 'image_url': None,
            'currency': 'MYR', 'price_local': '22.00', 'price_confidence': 'unverified_listing',
            'monthly_sales': None, 'sales_raw': '600', 'observed_at': '2026-12-07T05:00:00+00:00',
        }], target_sku_id=s1)
        row = self.conn.execute(
            "SELECT price_local, price_confidence FROM market_listings WHERE sku_id=? AND external_key='apify:abc123'",
            (s1,),
        ).fetchone()
        self.assertEqual(row['price_local'], '15.90')
        self.assertEqual(row['price_confidence'], 'verified_variant')

        # 2) Unverified upsert_market_listing must NOT downgrade verified_variant
        db.upsert_market_listing(self.conn, s1, {
            'market': 'MY', 'platform': 'tiktok', 'external_key': 'apify:abc123',
            'price_local': '25.00', 'currency': 'MYR', 'price_confidence': 'unverified_listing',
            'source': 'csv_import', 'observed_at': '2026-12-08T05:00:00+00:00',
        })
        row2 = self.conn.execute(
            "SELECT price_local, price_confidence FROM market_listings WHERE sku_id=? AND external_key='apify:abc123'",
            (s1,),
        ).fetchone()
        self.assertEqual(row2['price_local'], '15.90')
        self.assertEqual(row2['price_confidence'], 'verified_variant')

        # 3) POST /api/skus/<id>/listings creates independent manual:<hash> row preserving original URL row
        s2 = db.upsert_sku(self.conn, {'slug': 'prot-2', 'name_zh': '耳塞', 'weight_g': 100, 'stage': 'sourcing'})
        db.upsert_market_listing(self.conn, s2, {
            'market': 'MY', 'platform': 'tiktok', 'external_key': 'https://shop.tiktok.com/my/pdp/ear/101',
            'url': 'https://shop.tiktok.com/my/pdp/ear/101',
            'price_local': '19.81', 'currency': 'MYR', 'price_confidence': 'unverified_listing',
            'source': 'csv_import', 'is_primary': True,
        })
        httpd = server.create_server('127.0.0.1', 0, self.db_path)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            body = json.dumps({
                'market': 'MY', 'platform': 'tiktok', 'url': 'https://shop.tiktok.com/my/pdp/ear/101',
                'price_local': '16.79', 'price_confidence': 'verified_variant', 'variant': 'Midnight Black 1对',
            }).encode('utf-8')
            req = Request(
                f'http://127.0.0.1:{port}/api/skus/{s2}/listings',
                data=body,
                headers={'Content-Type': 'application/json'},
                method='POST',
            )
            with urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
            rows = self.conn.execute(
                'SELECT external_key, price_local, price_confidence, is_primary FROM market_listings WHERE sku_id=? ORDER BY id ASC',
                (s2,),
            ).fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]['price_local'], '19.81')
            self.assertEqual(rows[0]['is_primary'], 0)
            self.assertTrue(rows[1]['external_key'].startswith('manual:'))
            self.assertEqual(rows[1]['price_local'], '16.79')
            self.assertEqual(rows[1]['price_confidence'], 'verified_variant')
            self.assertEqual(rows[1]['is_primary'], 1)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_snapshot_aligned_across_markets_and_quotes(self) -> None:
        # Case 1: PH listing (PHP 60, low/failing) inserted first + MY listing (MYR 15.90, passing)
        # List & markets=MY filter must not mix PH listing with MY ceiling, nor drop SKU on markets=MY
        s_mix = db.upsert_sku(self.conn, {
            'slug': 'mix-mkt-1', 'name_zh': '匹克球拍护边条跨站测试', 'weight_g': 30, 'stage': 'sourcing',
            'spec_material': '硅胶',
        })
        db.upsert_market_listing(self.conn, s_mix, {
            'market': 'PH', 'platform': 'tiktok', 'external_key': 'ph-1',
            'price_local': '60.00', 'currency': 'PHP', 'price_confidence': 'verified_variant',
            'monthly_sales': 120, 'is_primary': True,
        })
        db.upsert_market_listing(self.conn, s_mix, {
            'market': 'MY', 'platform': 'tiktok', 'external_key': 'my-1',
            'price_local': '15.90', 'currency': 'MYR', 'price_confidence': 'verified_variant',
            'monthly_sales': 120, 'is_primary': True,
        })
        db.upsert_supplier_quote(self.conn, s_mix, {
            'platform': '1688', 'external_key': 'q-mix-1', 'supplier_name': '测试厂',
            'piece_price_cny': '8.80', 'moq_pieces': 1, 'province': '广东省',
            'batch_freight_cny': '4.00', 'notes': '硅胶护边条', 'is_selected': True,
        })
        scoring.score_sku(self.conn, s_mix)

        # Case 2: Spec-matched quote WITHOUT freight + cheaper wrong-spec quote WITH freight
        # Must NOT borrow wrong-spec quote's freight to grant verified_sample
        s_borrow = db.upsert_sku(self.conn, {
            'slug': 'borrow-quote-1', 'name_zh': '硅胶防滑垫', 'weight_g': 60, 'stage': 'sourcing',
            'spec_material': '硅胶',
        })
        db.upsert_market_listing(self.conn, s_borrow, {
            'market': 'MY', 'platform': 'tiktok', 'external_key': 'my-b-1',
            'price_local': '18.90', 'currency': 'MYR', 'price_confidence': 'verified_variant',
            'monthly_sales': 150, 'is_primary': True,
        })
        q_matched_no_freight = db.upsert_supplier_quote(self.conn, s_borrow, {
            'platform': '1688', 'external_key': 'q-matched', 'supplier_name': '同规格厂',
            'piece_price_cny': '6.00', 'moq_pieces': 1, 'province': '广东省',
            'batch_freight_cny': None, 'notes': '食品级硅胶防滑垫', 'is_selected': False,
        })
        db.upsert_supplier_quote(self.conn, s_borrow, {
            'platform': '1688', 'external_key': 'q-wrong', 'supplier_name': '错规格低价厂',
            'piece_price_cny': '3.00', 'moq_pieces': 1, 'province': '广东省',
            'batch_freight_cny': '4.00', 'notes': '塑料ABS材质防滑垫', 'is_selected': False,
        })
        scoring.score_sku(self.conn, s_borrow)

        httpd = server.create_server('127.0.0.1', 0, self.db_path)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            # Global list: s_mix should show MY listing aligned with MY passing snapshot
            with urlopen(f'http://127.0.0.1:{port}/api/skus?limit=50', timeout=5) as resp:
                all_items = {r['id']: r for r in json.loads(resp.read().decode('utf-8'))['items']}
            self.assertEqual(all_items[s_mix]['best_market'], 'MY')
            self.assertEqual(all_items[s_mix]['primary_listing']['market'], 'MY')
            self.assertEqual(all_items[s_mix]['primary_listing']['price_local'], '15.90')

            # Filtering markets=MY must KEEP s_mix (not drop due to PH listing)
            with urlopen(f'http://127.0.0.1:{port}/api/skus?markets=MY&limit=50', timeout=5) as resp:
                my_items = {r['id']: r for r in json.loads(resp.read().decode('utf-8'))['items']}
            self.assertIn(s_mix, my_items)
            self.assertEqual(my_items[s_mix]['primary_listing']['market'], 'MY')
            self.assertEqual(my_items[s_mix]['best_market'], 'MY')

            # Filtering markets=PH must show PH listing and PH snapshot (not MY's passing profit)
            with urlopen(f'http://127.0.0.1:{port}/api/skus?markets=PH&limit=50', timeout=5) as resp:
                ph_items = {r['id']: r for r in json.loads(resp.read().decode('utf-8'))['items']}
            self.assertIn(s_mix, ph_items)
            self.assertEqual(ph_items[s_mix]['primary_listing']['market'], 'PH')
            self.assertEqual(ph_items[s_mix]['primary_listing']['price_local'], '60.00')
            self.assertEqual(ph_items[s_mix]['result_bucket'], 'rejected')
            self.assertEqual(ph_items[s_mix]['auto_rejection_reason'], '现有报价按当前售价测算亏损')

            # s_borrow must bind to matched quote (without freight) and NOT grant verified_sample
            self.assertEqual(all_items[s_borrow]['active_quote']['id'], q_matched_no_freight)
            self.assertEqual(all_items[s_borrow]['verify_tier'], 'prelim_profitable')
            self.assertIn('实付国内运费', all_items[s_borrow]['missing_sample_checks'])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_freight_status_binding_and_manual_spec_verification_gate(self) -> None:
        s1 = db.upsert_sku(self.conn, {
            'slug': 'freight-spec-gate', 'name_zh': '硅胶耳塞12mm', 'weight_g': 40, 'weight_status': 'confirmed',
            'dimensions_cm': [8.0, 8.0, 2.5], 'stage': 'sourcing',
            'spec_material': '硅胶', 'spec_structure': '三层降噪耳塞含收纳盒', 'spec_size': '12mm',
        })
        db.upsert_market_listing(self.conn, s1, {
            'market': 'MY', 'platform': 'tiktok', 'external_key': 'my-fg-1',
            'url': 'https://shop.tiktok.com/my/pdp/ear-fg/1',
            'price_local': '19.90', 'currency': 'MYR', 'price_confidence': 'verified_variant',
            'monthly_sales': 120, 'is_primary': True, 'raw': {'variant': '12mm黑色含盒'},
        })
        # Starting-from freight ("运费¥4起") must NOT satisfy freight gate, and unverified manual spec must NOT pass
        qid = db.upsert_supplier_quote(self.conn, s1, {
            'platform': '1688', 'external_key': 'q-fg-1', 'supplier_name': '广东厂',
            'piece_price_cny': '5.50', 'moq_pieces': 1, 'province': '广东省',
            'batch_freight_cny': '4.00', 'notes': '广东发东莞运费¥4起', 'is_selected': True,
        })
        scoring.score_sku(self.conn, s1)
        det = db.get_sku_detail(self.conn, s1)
        self.assertEqual(det['verify_tier'], 'prelim_profitable')
        self.assertIn('同规格报价', det['missing_sample_checks'])
        self.assertTrue(any('页面起价' in c for c in det['missing_sample_checks']))

        # Confirming freight for wrong quantity (10 != 15) still fails freight gate
        httpd = server.create_server('127.0.0.1', 0, self.db_path)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            def patch_quote(body_dict):
                req = Request(
                    f'http://127.0.0.1:{port}/api/skus/{s1}/quotes/{qid}',
                    data=json.dumps(body_dict).encode('utf-8'),
                    headers={'Content-Type': 'application/json'},
                    method='PATCH',
                )
                with urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode('utf-8'))

            d_wrong_qty = patch_quote({
                'batch_freight_cny': '0',
                'freight_status': 'confirmed',
                'freight_quantity': 10,
                'freight_warehouse_id': 'dongguan',
                'spec_verified_status': 'confirmed_same',
                'spec_verified_note': '已核图确认12mm三层+黑色收纳盒',
            })
            self.assertEqual(d_wrong_qty['quotes'][0]['batch_freight_cny'], '0.00')
            self.assertEqual(d_wrong_qty['verify_tier'], 'prelim_profitable')
            self.assertTrue(any('已核件数10' in c for c in d_wrong_qty['missing_sample_checks']))

            # The confirmed Dongguan freight must be used even with a cheaper Yiwu estimate.
            d_ok = patch_quote({'freight_quantity': 15, 'batch_freight_cny': '12.00', 'freight_status': 'confirmed'})
            self.assertEqual(d_ok['verify_tier'], 'verified_sample')
            self.assertEqual(d_ok['missing_sample_checks'], [])
            snap = next(s for s in d_ok['snapshots'] if s['id'] == d_ok['active_snapshot_id'])
            wh = snap['result']['warehouse']
            self.assertEqual((wh['id'], wh['batch_freight_cny'], wh['basis'], wh['freight_status']),
                             ('dongguan', '12.00', 'explicit_supplier_quote', 'confirmed'))
            self.assertIsNone(wh['freight_fallback_reason'])

            # An explicitly chosen different warehouse still uses its own estimate.
            sim = scoring.evaluate_single_simulation({
                'market': 'MY', 'platform': 'tiktok', 'weight_g': 40, 'supplier_piece_price_cny': '5.50',
                'supplier_province': '广东省', 'preferred_warehouse': 'yiwu', 'explicit_batch_freight_cny': '12.00',
                'explicit_freight_warehouse_id': 'dongguan', 'explicit_freight_status': 'confirmed', 'explicit_freight_quantity': 15,
            }, db.get_settings(self.conn))
            wh_other = sim['result']['warehouse']
            self.assertEqual((wh_other['id'], wh_other['batch_freight_cny'], wh_other['freight_status']),
                             ('yiwu', '7.50', 'estimated'))
            self.assertIn('当前使用 yiwu 仓', wh_other['freight_fallback_reason'])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_v8_spec_invalidation_freight_fallback_order_weight_and_manual_evidence(self) -> None:
        # 1) Spec confirmation invalidated when SKU spec changes (12mm -> 8mm), but preserved on freight-only edit
        s1 = db.upsert_sku(self.conn, {
            'slug': 'v8-spec-inv', 'name_zh': '硅胶耳塞12mm', 'weight_g': 40, 'weight_status': 'confirmed',
            'dimensions_cm': [8.0, 8.0, 2.5], 'stage': 'sourcing',
            'spec_material': '硅胶', 'spec_size': '12mm',
        })
        db.upsert_market_listing(self.conn, s1, {
            'market': 'MY', 'platform': 'tiktok', 'external_key': 'v8-l1',
            'url': 'https://shop.tiktok.com/my/pdp/v8/1',
            'price_local': '19.90', 'currency': 'MYR', 'price_confidence': 'verified_variant',
            'monthly_sales': 120, 'is_primary': True, 'raw': {'variant': '12mm 黑色'},
        })
        q1 = db.upsert_supplier_quote(self.conn, s1, {
            'platform': '1688', 'external_key': 'v8-q1', 'supplier_name': '广东厂',
            'piece_price_cny': '5.50', 'moq_pieces': 1, 'province': '广东省',
            'batch_freight_cny': '4.00', 'freight_status': 'confirmed', 'freight_quantity': 15,
            'freight_warehouse_id': 'dongguan', 'notes': '硅胶耳塞12mm同款', 'is_selected': True,
        })
        db.update_quote_verification(self.conn, s1, q1, {'spec_verified_status': 'confirmed_same'})
        scoring.score_sku(self.conn, s1)
        det1 = db.get_sku_detail(self.conn, s1)
        self.assertEqual(det1['verify_tier'], 'verified_sample')

        # Freight-only update must keep spec confirmation intact
        db.update_quote_verification(self.conn, s1, q1, {'batch_freight_cny': '5.00'})
        scoring.score_sku(self.conn, s1)
        changed = db.get_sku_detail(self.conn, s1)
        self.assertEqual(changed['verify_tier'], 'prelim_profitable')
        self.assertEqual(changed['quotes'][0]['spec_verified_status'], 'confirmed_same')
        db.update_quote_verification(self.conn, s1, q1, {'freight_status': 'confirmed'})
        scoring.score_sku(self.conn, s1)
        self.assertEqual(db.get_sku_detail(self.conn, s1)['verify_tier'], 'verified_sample')

        # Changing SKU spec_size 12mm -> 8mm must invalidate confirmation
        db.update_sku_fields(self.conn, s1, {'spec_size': '8mm'})
        scoring.score_sku(self.conn, s1)
        det_after = db.get_sku_detail(self.conn, s1)
        self.assertEqual(det_after['quotes'][0]['spec_verified_status'], 'unverified')
        self.assertNotEqual(det_after['verify_tier'], 'verified_sample')

        # 2) Changing batch_sets 15 -> 100 must fall back from 15-piece ¥4 freight to 100-piece estimate
        s2 = db.upsert_sku(self.conn, {
            'slug': 'v8-batch-fb', 'name_zh': '硅胶垫', 'weight_g': 100, 'weight_status': 'confirmed',
            'dimensions_cm': [10.0, 10.0, 2.0], 'batch_sets': 15, 'stage': 'sourcing',
        })
        db.upsert_market_listing(self.conn, s2, {
            'market': 'MY', 'platform': 'tiktok', 'external_key': 'v8-l2',
            'url': 'https://shop.tiktok.com/my/pdp/v8/2',
            'price_local': '19.90', 'currency': 'MYR', 'price_confidence': 'verified_variant',
            'monthly_sales': 120, 'is_primary': True, 'raw': {'variant': '标准款'},
        })
        db.upsert_supplier_quote(self.conn, s2, {
            'platform': '1688', 'external_key': 'v8-q2', 'supplier_name': '广东厂',
            'piece_price_cny': '5.50', 'moq_pieces': 1, 'province': '广东省',
            'batch_freight_cny': '4.00', 'freight_status': 'confirmed', 'freight_quantity': 15,
            'freight_warehouse_id': 'dongguan', 'is_selected': True,
        })
        scoring.score_sku(self.conn, s2)
        snap15 = next(s for s in db.get_sku_detail(self.conn, s2)['snapshots'] if s['market'] == 'MY' and s['platform'] == 'tiktok')
        self.assertEqual(snap15['result']['warehouse']['batch_freight_cny'], '4.00')

        db.update_sku_fields(self.conn, s2, {'batch_sets': 100})
        scoring.score_sku(self.conn, s2)
        snap100 = next(s for s in db.get_sku_detail(self.conn, s2)['snapshots'] if s['market'] == 'MY' and s['platform'] == 'tiktok')
        self.assertGreater(float(snap100['result']['warehouse']['batch_freight_cny']), 15.0)
        self.assertNotEqual(snap100['result']['warehouse']['basis'], 'explicit_supplier_quote')
        # Per-set amortized freight at 100 pcs must reflect 100-pc estimate (¥0.21), NOT stale ¥4/100 (¥0.04)
        self.assertGreater(float(snap100['result']['cost_breakdown_cny']['domestic_freight_per_set_cny']), 0.15)
        self.assertTrue(any('已切换为模型估算' in r for r in snap100['gate_flags']['reasons']))

        # 3) Order chargeable weight (160g * 2 units/order = 320g > 300g) must fail both score_sku and simulate
        s3 = db.upsert_sku(self.conn, {
            'slug': 'v8-order-wt', 'name_zh': '硅胶托架', 'weight_g': 160, 'weight_status': 'confirmed',
            'dimensions_cm': [10.0, 10.0, 2.0], 'pieces_per_selling_unit': 1, 'selling_units_per_order': 2,
            'stage': 'sourcing',
        })
        db.upsert_market_listing(self.conn, s3, {
            'market': 'MY', 'platform': 'tiktok', 'external_key': 'v8-l3',
            'url': 'https://shop.tiktok.com/my/pdp/v8/3',
            'price_local': '29.90', 'currency': 'MYR', 'price_confidence': 'verified_variant',
            'monthly_sales': 120, 'is_primary': True, 'raw': {'variant': '2套起拍'},
        })
        db.upsert_supplier_quote(self.conn, s3, {
            'platform': '1688', 'external_key': 'v8-q3', 'supplier_name': '广东厂',
            'piece_price_cny': '6.00', 'moq_pieces': 1, 'province': '广东省', 'is_selected': True,
        })
        scoring.score_sku(self.conn, s3)
        snap3 = next(s for s in db.get_sku_detail(self.conn, s3)['snapshots'] if s['market'] == 'MY' and s['platform'] == 'tiktok')
        self.assertEqual(snap3['result']['parcel']['order_chargeable_weight_g'], 320)
        self.assertFalse(snap3['gate_flags']['weight_ok'])
        self.assertEqual(snap3['side_hustle_pass'], 0)

        sim3 = scoring.evaluate_single_simulation({
            'market': 'MY', 'platform': 'tiktok', 'product_name': '硅胶托架',
            'supplier_piece_price_cny': '6.00', 'weight_g': 160,
            'pieces_per_selling_unit': 1, 'selling_units_per_order': 2,
            'retail_price_local': '29.90', 'monthly_sales': 120,
        }, db.get_settings(self.conn))
        self.assertFalse(sim3['gate_flags']['weight_ok'])
        self.assertFalse(sim3['side_hustle_pass'])

        # 4) Manual listing defaults to unverified_listing; explicit verified_variant without url/variant returns 400;
        #    estimated 275g weight without 3D dims cannot pass verified_sample
        s4 = db.upsert_sku(self.conn, {
            'slug': 'v8-manual-ev', 'name_zh': '理线托架', 'weight_g': 275, 'stage': 'sourcing',
        })
        q4 = db.upsert_supplier_quote(self.conn, s4, {
            'platform': '1688', 'external_key': 'v8-q4', 'supplier_name': '广东厂',
            'piece_price_cny': '5.00', 'moq_pieces': 1, 'province': '广东省',
            'batch_freight_cny': '4.00', 'freight_status': 'confirmed', 'freight_quantity': 15,
            'freight_warehouse_id': 'dongguan', 'is_selected': True,
        })
        httpd = server.create_server('127.0.0.1', 0, self.db_path)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            from urllib.error import HTTPError

            def post_listing(payload_dict):
                req = Request(
                    f'http://127.0.0.1:{port}/api/skus/{s4}/listings',
                    data=json.dumps(payload_dict).encode('utf-8'),
                    headers={'Content-Type': 'application/json'},
                    method='POST',
                )
                with urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode('utf-8'))

            # Omitting price_confidence defaults to unverified_listing
            det_def = post_listing({'market': 'MY', 'platform': 'tiktok', 'price_local': '22.00', 'monthly_sales': 120})
            self.assertEqual(det_def['listings'][0]['price_confidence'], 'unverified_listing')

            # Explicit verified_variant without url/variant must fail 400
            with self.assertRaises(HTTPError) as ctx:
                post_listing({'market': 'MY', 'platform': 'tiktok', 'price_local': '22.00', 'price_confidence': 'verified_variant'})
            self.assertEqual(ctx.exception.code, 400)

            # Valid verified_variant + confirmed spec, but 275g estimated weight & no dims -> still prelim_profitable
            post_listing({
                'market': 'MY', 'platform': 'tiktok', 'price_local': '35.00', 'monthly_sales': 120,
                'price_confidence': 'verified_variant',
                'url': 'https://shop.tiktok.com/my/pdp/v8/4', 'variant': '黑色1个',
            })
            db.update_quote_verification(self.conn, s4, q4, {'spec_verified_status': 'confirmed_same'})
            scoring.score_sku(self.conn, s4)
            det4 = db.get_sku_detail(self.conn, s4)
            self.assertEqual(det4['verify_tier'], 'prelim_profitable')
            self.assertIn('实测克重(当前仅估重)', det4['missing_sample_checks'])
            self.assertIn('包装尺寸(体积重待核)', det4['missing_sample_checks'])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def _start_server(self):
        httpd = server.create_server('127.0.0.1', 0, self.db_path)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        return httpd, port

    def test_r3_listing_tx_sales_freshness_and_sim_freight(self) -> None:
        from urllib.error import HTTPError
        # 1) Failed POST /listings (400) must NOT clear existing primary listing
        s1 = db.upsert_sku(self.conn, {
            'slug': 'r3-tx-sales-sim', 'name_zh': '硅胶耳塞12mm', 'weight_g': 100, 'weight_status': 'confirmed',
            'dimensions_cm': [8.0, 8.0, 2.5], 'stage': 'sourcing',
            'spec_material': '硅胶', 'spec_size': '12mm',
        })
        db.upsert_market_listing(self.conn, s1, {
            'market': 'MY', 'platform': 'tiktok', 'external_key': 'r3-8mm',
            'url': 'https://shop.tiktok.com/my/pdp/r3-8mm/801',
            'price_local': '24.89', 'currency': 'MYR', 'price_confidence': 'verified_variant',
            'monthly_sales': 120, 'is_primary': False, 'raw': {'variant': '8mm'},
        })
        db.upsert_market_listing(self.conn, s1, {
            'market': 'MY', 'platform': 'tiktok', 'external_key': 'r3-12mm',
            'url': 'https://shop.tiktok.com/my/pdp/r3-12mm/802',
            'price_local': '16.79', 'currency': 'MYR', 'price_confidence': 'verified_variant',
            'monthly_sales': 120, 'is_primary': True, 'raw': {'variant': '12mm'},
        })
        q1 = db.upsert_supplier_quote(self.conn, s1, {
            'platform': '1688', 'external_key': 'r3-q1', 'supplier_name': '广东厂',
            'piece_price_cny': '5.50', 'moq_pieces': 1, 'province': '广东省',
            'batch_freight_cny': '4.00', 'freight_status': 'confirmed', 'freight_quantity': 15,
            'freight_warehouse_id': 'dongguan', 'notes': '硅胶耳塞12mm', 'is_selected': True,
        })
        db.update_quote_verification(self.conn, s1, q1, {'spec_verified_status': 'confirmed_same'})
        scoring.score_sku(self.conn, s1)

        httpd, port = self._start_server()
        try:
            def post_json(path_str, body):
                req = Request(
                    f'http://127.0.0.1:{port}{path_str}',
                    data=json.dumps(body).encode('utf-8'),
                    headers={'Content-Type': 'application/json'},
                    method='POST',
                )
                with urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode('utf-8'))

            with self.assertRaises(HTTPError) as ctx:
                post_json(f'/api/skus/{s1}/listings', {
                    'market': 'MY', 'platform': 'tiktok', 'price_local': '18.00',
                    'price_confidence': 'verified_variant', 'is_primary': True,
                })
            self.assertEqual(ctx.exception.code, 400)
            scoring.score_sku(self.conn, s1)
            det1 = db.get_sku_detail(self.conn, s1)
            prim = [l for l in det1['listings'] if l['is_primary']]
            self.assertEqual(len(prim), 1)
            self.assertEqual(prim[0]['price_local'], '16.79')

            # 3) /api/simulate with 15-piece ¥4 freight evaluated at 100 pcs must fall back to regional estimate
            db.update_sku_fields(self.conn, s1, {'batch_sets': 100})
            scoring.score_sku(self.conn, s1)
            det100 = db.get_sku_detail(self.conn, s1)
            snap100 = next(s for s in det100['snapshots'] if s['id'] == det100['active_snapshot_id'])
            sim100 = post_json('/api/simulate', {
                'market': 'MY', 'platform': 'tiktok', 'supplier_piece_price_cny': '5.50',
                'weight_g': 100, 'dimensions_cm': [8.0, 8.0, 2.5], 'batch_sets': 100,
                'supplier_province': '广东省', 'explicit_batch_freight_cny': '4.00',
                'explicit_freight_warehouse_id': 'dongguan', 'explicit_freight_status': 'confirmed',
                'explicit_freight_quantity': 15, 'retail_price_local': '16.79', 'monthly_sales': 120,
            })
            self.assertEqual(
                sim100['result']['batch']['trial_inventory_cash_cny'],
                snap100['result']['batch']['trial_inventory_cash_cny'],
            )
            self.assertGreater(float(sim100['result']['warehouse']['batch_freight_cny']), 15.0)
            self.assertTrue(any('已切换为模型估算' in r for r in sim100['gate_flags']['reasons']))
        finally:
            httpd.shutdown()
            httpd.server_close()

        # 2) Stale monthly sales (>30 days) must downgrade from verified_sample to prelim_profitable
        db.update_sku_fields(self.conn, s1, {'batch_sets': 15})
        self.conn.execute(
            "UPDATE market_listings SET observed_at = '2026-09-01T00:00:00+00:00', "
            "sales_observed_at = '2026-09-01T00:00:00+00:00' WHERE sku_id = ?",
            (s1,),
        )
        self.conn.commit()
        # Even BEFORE rescore, evaluate_sample_readiness defense-in-depth catches stale observed_at
        det_before_rescore = db.get_sku_detail(self.conn, s1)
        self.assertNotEqual(det_before_rescore['verify_tier'], 'verified_sample')
        self.assertTrue(any('30天真实月销' in m and '窗口' in m for m in det_before_rescore['missing_sample_checks']))
        # After rescore, demand_status becomes stale_monthly and missing_sample_checks flags stale sales
        scoring.score_sku(self.conn, s1)
        det_stale = db.get_sku_detail(self.conn, s1)
        self.assertEqual(det_stale['verify_tier'], 'prelim_profitable')
        snap_stale = next(s for s in det_stale['snapshots'] if s['id'] == det_stale['active_snapshot_id'])
        self.assertEqual(snap_stale['gate_flags']['demand_status'], 'stale_monthly')
        self.assertTrue(any('30天真实月销' in m and '超过' in m for m in det_stale['missing_sample_checks']))

    def test_r3_weight_reconfirm_and_price_only_listing_keeps_spec_confirm(self) -> None:
        # 4) Editing weight/dims on already-confirmed SKU must downgrade weight_status even if old 'confirmed' is echoed
        s2 = db.upsert_sku(self.conn, {
            'slug': 'r3-weight-price', 'name_zh': '硅胶耳塞12mm', 'weight_g': 100, 'weight_status': 'confirmed',
            'dimensions_cm': [8.0, 8.0, 2.5], 'stage': 'sourcing',
            'spec_material': '硅胶', 'spec_size': '12mm',
        })
        db.upsert_market_listing(self.conn, s2, {
            'market': 'MY', 'platform': 'tiktok', 'external_key': 'manual:init',
            'url': 'https://shop.tiktok.com/my/pdp/r3-same/901',
            'price_local': '16.79', 'currency': 'MYR', 'price_confidence': 'verified_variant',
            'monthly_sales': 120, 'is_primary': True, 'raw': {'variant': '12mm 黑色'},
        })
        q2 = db.upsert_supplier_quote(self.conn, s2, {
            'platform': '1688', 'external_key': 'r3-q2', 'supplier_name': '广东厂',
            'piece_price_cny': '4.50', 'moq_pieces': 1, 'province': '广东省',
            'batch_freight_cny': '4.00', 'freight_status': 'confirmed', 'freight_quantity': 15,
            'freight_warehouse_id': 'dongguan', 'notes': '硅胶耳塞12mm同款', 'is_selected': True,
        })
        db.update_quote_verification(self.conn, s2, q2, {'spec_verified_status': 'confirmed_same'})
        scoring.score_sku(self.conn, s2)
        self.assertEqual(db.get_sku_detail(self.conn, s2)['verify_tier'], 'verified_sample')

        # Editing only notes (with identical numeric weight/dims) preserves confirmed status
        db.update_sku_fields(self.conn, s2, {
            'weight_g': '100', 'dimensions_cm': [8, 8, 2.5], 'weight_status': 'confirmed', 'notes': '仅改备注',
        })
        scoring.score_sku(self.conn, s2)
        self.assertEqual(db.get_sku_detail(self.conn, s2)['sku']['weight_status'], 'confirmed')

        # Changing weight 100 -> 105 & dims while echoing weight_status='confirmed' without confirm_weight_change -> estimated
        db.update_sku_fields(self.conn, s2, {
            'weight_g': 105, 'dimensions_cm': [9.0, 8.0, 2.5], 'weight_status': 'confirmed',
        })
        scoring.score_sku(self.conn, s2)
        det_w = db.get_sku_detail(self.conn, s2)
        self.assertEqual(det_w['sku']['weight_status'], 'estimated')
        self.assertEqual(det_w['verify_tier'], 'prelim_profitable')
        self.assertIn('实测克重(当前仅估重)', det_w['missing_sample_checks'])

        # Explicit re-confirmation (confirm_weight_change=True) accepts new confirmed weight
        db.update_sku_fields(self.conn, s2, {
            'weight_g': 108, 'dimensions_cm': [9.0, 8.0, 2.5],
            'weight_status': 'confirmed', 'confirm_weight_change': True,
        })
        scoring.score_sku(self.conn, s2)
        self.assertEqual(db.get_sku_detail(self.conn, s2)['verify_tier'], 'verified_sample')

        # Updating the same manual observation keeps its sales and spec confirmation.
        httpd, port = self._start_server()
        try:
            def post_listing(body):
                req = Request(
                    f'http://127.0.0.1:{port}/api/skus/{s2}/listings',
                    data=json.dumps(body).encode('utf-8'),
                    headers={'Content-Type': 'application/json'},
                    method='POST',
                )
                with urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode('utf-8'))

            det_p2 = post_listing({
                'market': 'MY', 'platform': 'tiktok', 'price_local': '17.89', 'monthly_sales': 120,
                'price_confidence': 'verified_variant',
                'url': 'https://shop.tiktok.com/my/pdp/r3-same/901', 'variant': '12mm 黑色',
            })
            self.assertEqual(len(det_p2['listings']), 1)
            self.assertEqual(det_p2['verify_tier'], 'verified_sample')
            self.assertFalse(det_p2['quotes'][0]['spec_verified_stale'])

            # Changing variant (12mm -> 8mm) on same URL must invalidate spec confirmation (mark stale)
            det_v2 = post_listing({
                'market': 'MY', 'platform': 'tiktok', 'price_local': '17.89', 'monthly_sales': 120,
                'price_confidence': 'verified_variant',
                'url': 'https://shop.tiktok.com/my/pdp/r3-same/901', 'variant': '8mm 黑色',
            })
            self.assertNotEqual(det_v2['verify_tier'], 'verified_sample')
            self.assertTrue(det_v2['quotes'][0]['spec_verified_stale'])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_v9_price_only_save_preserves_stale_sales_timestamp_and_manual_url_site_check(self) -> None:
        # Bug 1: saving price-only (monthly_sales omitted) must NOT refresh sales_observed_at or revive stale sales
        s1 = db.upsert_sku(self.conn, {
            'slug': 'v9-stale-sales', 'name_zh': '硅胶耳塞', 'weight_g': 90, 'weight_status': 'confirmed',
            'dimensions_cm': [8.0, 8.0, 2.5], 'stage': 'sourcing', 'spec_material': '硅胶', 'spec_size': '12mm',
        })
        q1 = db.upsert_supplier_quote(self.conn, s1, {
            'platform': '1688', 'external_key': 'v9-q1', 'supplier_name': '广东厂',
            'piece_price_cny': '4.50', 'moq_pieces': 1, 'province': '广东省',
            'batch_freight_cny': '4.00', 'freight_status': 'confirmed', 'freight_quantity': 15,
            'freight_warehouse_id': 'dongguan', 'notes': '硅胶耳塞12mm', 'is_selected': True,
        })
        httpd, port = self._start_server()
        try:
            def post_listing(sid, body):
                req = Request(
                    f'http://127.0.0.1:{port}/api/skus/{sid}/listings',
                    data=json.dumps(body).encode('utf-8'),
                    headers={'Content-Type': 'application/json'},
                    method='POST',
                )
                with urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode('utf-8'))

            url_my = 'https://shop.tiktok.com/my/pdp/earplug/9001'
            post_listing(s1, {
                'market': 'MY', 'platform': 'tiktok', 'price_local': '19.90', 'monthly_sales': 100,
                'price_confidence': 'verified_variant', 'url': url_my, 'variant': '12mm 黑色',
            })
            db.update_quote_verification(self.conn, s1, q1, {'spec_verified_status': 'confirmed_same'})
            scoring.score_sku(self.conn, s1)
            self.assertEqual(db.get_sku_detail(self.conn, s1)['verify_tier'], 'verified_sample')

            # Backdate sales & listing timestamp to September -> intercepted as stale
            self.conn.execute(
                "UPDATE market_listings SET observed_at = '2026-09-01T00:00:00+00:00', "
                "price_observed_at = '2026-09-01T00:00:00+00:00', "
                "sales_observed_at = '2026-09-01T00:00:00+00:00' WHERE sku_id = ?",
                (s1,),
            )
            self.conn.commit()
            scoring.score_sku(self.conn, s1)
            self.assertEqual(db.get_sku_detail(self.conn, s1)['verify_tier'], 'prelim_profitable')

            # Re-save SAME price/url/variant with monthly_sales omitted -> sales stays 100, sales_observed_at stays Sep!
            det_price_only = post_listing(s1, {
                'market': 'MY', 'platform': 'tiktok', 'price_local': '19.90',
                'price_confidence': 'verified_variant', 'url': url_my, 'variant': '12mm 黑色',
            })
            lst = det_price_only['listings'][0]
            self.assertEqual(lst['monthly_sales'], 100)
            self.assertTrue(str(lst['sales_observed_at']).startswith('2026-09-01'))
            self.assertFalse(str(lst['price_observed_at']).startswith('2026-09-01'))
            self.assertEqual(det_price_only['verify_tier'], 'prelim_profitable')
            self.assertTrue(any('30天真实月销' in m for m in det_price_only['missing_sample_checks']))

            # Submitting fresh monthly_sales updates sales_observed_at and restores verified_sample
            det_fresh = post_listing(s1, {
                'market': 'MY', 'platform': 'tiktok', 'price_local': '19.90', 'monthly_sales': 100,
                'price_confidence': 'verified_variant', 'url': url_my, 'variant': '12mm 黑色',
            })
            self.assertFalse(str(det_fresh['listings'][0]['sales_observed_at']).startswith('2026-09-01'))
            self.assertEqual(det_fresh['verify_tier'], 'verified_sample')

            # Bug 2: manual listing rejects PH TikTok URLs in MY observation (subdomain, path, and ?region=PH)
            for bad_url in (
                'https://shop-ph.tiktok.com/pdp/item/9002',
                'https://shop.tiktok.com/ph/pdp/item/9002',
                'https://shop.tiktok.com/view/product/9002?region=PH',
            ):
                with self.assertRaises(HTTPError) as ctx:
                    post_listing(s1, {
                        'market': 'MY', 'platform': 'tiktok', 'price_local': '19.90', 'monthly_sales': 100,
                        'price_confidence': 'verified_variant', 'url': bad_url, 'variant': '12mm 黑色',
                    })
                self.assertEqual(ctx.exception.code, 400)
                ctx.exception.close()

            # Defense-in-depth: legacy cross-market URL directly in DB must still be blocked by evaluate_sample_readiness
            self.conn.execute(
                "UPDATE market_listings SET url = 'https://shop.tiktok.com/ph/pdp/item/9002' WHERE sku_id = ?",
                (s1,),
            )
            self.conn.commit()
            det_legacy_bad = db.get_sku_detail(self.conn, s1)
            self.assertEqual(det_legacy_bad['verify_tier'], 'prelim_profitable')
            self.assertTrue(any('平台/站点不匹配' in m for m in det_legacy_bad['missing_sample_checks']))
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_v9_confirmed_freight_missing_scope_falls_back_to_model_estimate(self) -> None:
        # Bug 3: confirmed ¥0 freight with missing qty/warehouse must fall back to model estimate and NOT pass screening
        s1 = db.upsert_sku(self.conn, {
            'slug': 'v9-freight-scope', 'name_zh': '压边利润品', 'weight_g': 90, 'weight_status': 'confirmed',
            'dimensions_cm': [8.0, 8.0, 2.5], 'stage': 'sourcing', 'spec_material': '硅胶',
        })
        db.upsert_market_listing(self.conn, s1, {
            'market': 'MY', 'platform': 'tiktok', 'external_key': 'v9-fs-my',
            'url': 'https://shop.tiktok.com/my/pdp/margin-item/9101',
            'price_local': '12.50', 'currency': 'MYR', 'price_confidence': 'verified_variant',
            'monthly_sales': 120, 'is_primary': True, 'raw': {'variant': '标准款'},
        })
        # Baseline with model estimate (no explicit freight) -> tune piece price so profit is just below ¥3.00
        q1 = db.upsert_supplier_quote(self.conn, s1, {
            'platform': '1688', 'external_key': 'v9-fs-q1', 'supplier_name': '河北厂',
            'piece_price_cny': '9.80', 'moq_pieces': 1, 'province': '河北省',
            'is_selected': True,
        })
        scoring.score_sku(self.conn, s1)
        snap_base = next(
            s for s in db.get_sku_detail(self.conn, s1)['snapshots']
            if s['market'] == 'MY' and s['platform'] == 'tiktok'
        )
        base_profit = float(snap_base['steady_profit_cny'])
        base_freight = snap_base['result']['warehouse']['batch_freight_cny']

        # Missing BOTH qty and warehouse with confirmed ¥0 -> must match model estimate exactly and flag fallback
        for patch_body in (
            {'batch_freight_cny': '0', 'freight_status': 'confirmed', 'freight_quantity': None, 'freight_warehouse_id': None},
            {'batch_freight_cny': '0', 'freight_status': 'confirmed', 'freight_quantity': 15, 'freight_warehouse_id': None},
            {'batch_freight_cny': '0', 'freight_status': 'confirmed', 'freight_quantity': None, 'freight_warehouse_id': 'dongguan'},
        ):
            db.update_quote_verification(self.conn, s1, q1, patch_body)
            scoring.score_sku(self.conn, s1)
            snap_cur = next(
                s for s in db.get_sku_detail(self.conn, s1)['snapshots']
                if s['market'] == 'MY' and s['platform'] == 'tiktok'
            )
            self.assertAlmostEqual(float(snap_cur['steady_profit_cny']), base_profit, places=2)
            self.assertEqual(snap_cur['result']['warehouse']['batch_freight_cny'], base_freight)
            self.assertEqual(snap_cur['result']['warehouse']['freight_status'], 'estimated')
            self.assertTrue(any('已切换为模型估算' in r for r in snap_cur['gate_flags']['reasons']))

        # Providing complete scope (15 pieces + dongguan) enables the confirmed ¥0 freight
        db.update_quote_verification(self.conn, s1, q1, {
            'batch_freight_cny': '0', 'freight_status': 'confirmed',
            'freight_quantity': 15, 'freight_warehouse_id': 'dongguan',
        })
        scoring.score_sku(self.conn, s1)
        snap_ok = next(
            s for s in db.get_sku_detail(self.conn, s1)['snapshots']
            if s['market'] == 'MY' and s['platform'] == 'tiktok'
        )
        self.assertGreater(float(snap_ok['steady_profit_cny']), base_profit)
        self.assertEqual(snap_ok['result']['warehouse']['batch_freight_cny'], '0.00')
        self.assertEqual(snap_ok['result']['warehouse']['freight_status'], 'confirmed')

    def test_v9_multimarket_quote_spec_confirmation_binds_selected_observation(self) -> None:
        # Bug 4: SKU with both MY and higher-scoring SG observations binds confirmation to the selected observation
        s1 = db.upsert_sku(self.conn, {
            'slug': 'v9-multi-market', 'name_zh': '硅胶耳塞12mm', 'weight_g': 90, 'weight_status': 'confirmed',
            'dimensions_cm': [8.0, 8.0, 2.5], 'stage': 'sourcing', 'spec_material': '硅胶', 'spec_size': '12mm',
        })
        my_id = db.upsert_market_listing(self.conn, s1, {
            'market': 'MY', 'platform': 'tiktok', 'external_key': 'v9-mm-my',
            'url': 'https://shop.tiktok.com/my/pdp/earplug/9201',
            'price_local': '19.90', 'currency': 'MYR', 'price_confidence': 'verified_variant',
            'monthly_sales': 120, 'is_primary': True, 'raw': {'variant': '12mm 黑色MY'},
        })
        sg_id = db.upsert_market_listing(self.conn, s1, {
            'market': 'SG', 'platform': 'tiktok', 'external_key': 'v9-mm-sg',
            'url': 'https://shop.tiktok.com/sg/pdp/earplug/9202',
            'price_local': '16.90', 'currency': 'SGD', 'price_confidence': 'verified_variant',
            'monthly_sales': 200, 'is_primary': True, 'raw': {'variant': '12mm 黑色SG'},
        })
        q1 = db.upsert_supplier_quote(self.conn, s1, {
            'platform': '1688', 'external_key': 'v9-mm-q1', 'supplier_name': '广东厂',
            'piece_price_cny': '4.50', 'moq_pieces': 1, 'province': '广东省',
            'batch_freight_cny': '4.00', 'freight_status': 'confirmed', 'freight_quantity': 15,
            'freight_warehouse_id': 'dongguan', 'notes': '硅胶耳塞12mm同款', 'is_selected': True,
        })
        scoring.score_sku(self.conn, s1)

        httpd, port = self._start_server()
        try:
            def patch_quote(body):
                req = Request(
                    f'http://127.0.0.1:{port}/api/skus/{s1}/quotes/{q1}',
                    data=json.dumps(body).encode('utf-8'),
                    headers={'Content-Type': 'application/json'},
                    method='PATCH',
                )
                with urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode('utf-8'))

            def get_list(markets_q):
                with urlopen(f'http://127.0.0.1:{port}/api/skus?markets={markets_q}&limit=50', timeout=5) as resp:
                    return json.loads(resp.read().decode('utf-8'))['items']

            # Omitting target observation on multi-market SKU must fail 400
            with self.assertRaises(HTTPError) as ctx:
                patch_quote({'spec_verified_status': 'confirmed_same'})
            self.assertEqual(ctx.exception.code, 400)
            ctx.exception.close()

            # Confirm MY explicitly -> MY becomes verified_sample, SG stays unverified (prelim_profitable)
            det_my = patch_quote({'spec_verified_status': 'confirmed_same', 'market_listing_id': my_id})
            snaps_by_m = {s['market']: s for s in det_my['snapshots'] if s['platform'] == 'tiktok'}
            self.assertEqual(snaps_by_m['MY']['verify_tier'], 'verified_sample')
            self.assertEqual(snaps_by_m['MY']['gate_flags']['spec_verified_status'], 'confirmed_same')
            self.assertEqual(snaps_by_m['SG']['verify_tier'], 'prelim_profitable')
            self.assertEqual(snaps_by_m['SG']['gate_flags']['spec_verified_status'], 'unverified')
            self.assertEqual(get_list('MY')[0]['verify_tier'], 'verified_sample')
            self.assertEqual(get_list('SG')[0]['verify_tier'], 'prelim_profitable')
            self.assertGreater(snaps_by_m['SG']['side_hustle_score'], snaps_by_m['MY']['side_hustle_score'])
            combined = get_list('MY,SG')[0]
            self.assertEqual(combined['verify_tier'], 'verified_sample')
            self.assertEqual(combined['active_snapshot_id'], snaps_by_m['MY']['id'])
            self.assertEqual(combined['primary_listing']['id'], my_id)
            self.assertEqual(combined['retail_price_local'], snaps_by_m['MY']['retail_price_local'])
            self.assertEqual(combined['best_profit_cny'], snaps_by_m['MY']['steady_profit_cny'])
            self.assertEqual(combined['max_piece_price_cny'], snaps_by_m['MY']['max_piece_price_cny'])
            self.assertEqual(det_my['active_snapshot_id'], snaps_by_m['MY']['id'])
            self.assertEqual(det_my['sku']['best_market'], 'MY')
            self.assertEqual(det_my['verify_tier'], 'verified_sample')
            with urlopen(f'http://127.0.0.1:{port}/api/skus/{s1}?market=SG', timeout=5) as resp:
                sg_detail = json.load(resp)
            self.assertEqual(sg_detail['active_snapshot_id'], snaps_by_m['SG']['id'])
            self.assertEqual(sg_detail['verify_tier'], 'prelim_profitable')

            # Confirm SG on the SAME quote -> BOTH MY and SG become verified_sample
            det_both = patch_quote({'spec_verified_status': 'confirmed_same', 'market_listing_id': sg_id})
            snaps_both = {s['market']: s for s in det_both['snapshots'] if s['platform'] == 'tiktok'}
            self.assertEqual(snaps_both['MY']['verify_tier'], 'verified_sample')
            self.assertEqual(snaps_both['SG']['verify_tier'], 'verified_sample')
            self.assertEqual(get_list('MY')[0]['verify_tier'], 'verified_sample')
            self.assertEqual(get_list('SG')[0]['verify_tier'], 'verified_sample')

            # Mark MY as mismatch -> MY becomes mismatch while SG remains verified_sample
            det_mis = patch_quote({'spec_verified_status': 'mismatch', 'market': 'MY', 'platform': 'tiktok'})
            snaps_mis = {s['market']: s for s in det_mis['snapshots'] if s['platform'] == 'tiktok'}
            self.assertEqual(snaps_mis['MY']['gate_flags']['spec_verified_status'], 'mismatch')
            self.assertEqual(snaps_mis['SG']['verify_tier'], 'verified_sample')
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_v9_edge_sales_cutoff_preserved_and_variant_scoped_mismatch(self) -> None:
        # Edge 1: historical sales_window_end='2026-09-01' saved today must NOT be erased by price-only re-save
        s1 = db.upsert_sku(self.conn, {
            'slug': 'v9-edge-cutoff', 'name_zh': '硅胶耳塞', 'weight_g': 90, 'weight_status': 'confirmed',
            'dimensions_cm': [8.0, 8.0, 2.5], 'stage': 'sourcing', 'spec_material': '硅胶', 'spec_size': '12mm',
        })
        q1 = db.upsert_supplier_quote(self.conn, s1, {
            'platform': '1688', 'external_key': 'v9-ec-q1', 'supplier_name': '广东厂',
            'piece_price_cny': '4.50', 'moq_pieces': 1, 'province': '广东省',
            'batch_freight_cny': '4.00', 'freight_status': 'confirmed', 'freight_quantity': 15,
            'freight_warehouse_id': 'dongguan', 'notes': '硅胶耳塞12mm同款', 'is_selected': True,
        })
        httpd, port = self._start_server()
        try:
            def post_listing(sid, body):
                req = Request(
                    f'http://127.0.0.1:{port}/api/skus/{sid}/listings',
                    data=json.dumps(body).encode('utf-8'),
                    headers={'Content-Type': 'application/json'},
                    method='POST',
                )
                with urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode('utf-8'))

            def patch_quote(sid, qid, body):
                req = Request(
                    f'http://127.0.0.1:{port}/api/skus/{sid}/quotes/{qid}',
                    data=json.dumps(body).encode('utf-8'),
                    headers={'Content-Type': 'application/json'},
                    method='PATCH',
                )
                with urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode('utf-8'))

            url_my = 'https://shop.tiktok.com/my/pdp/earplug/9301'
            # Save in Dec with historical cutoff 2026-09-01 inside raw
            det1 = post_listing(s1, {
                'market': 'MY', 'platform': 'tiktok', 'price_local': '19.90', 'monthly_sales': 100,
                'price_confidence': 'verified_variant', 'url': url_my, 'variant': '12mm 黑色',
                'raw': {'variant': '12mm 黑色', 'sales_window_end': '2026-09-01'},
            })
            l_12mm_id = det1['listings'][0]['id']
            patch_quote(s1, q1, {'spec_verified_status': 'confirmed_same', 'market_listing_id': l_12mm_id})
            det_stale = db.get_sku_detail(self.conn, s1)
            self.assertEqual(det_stale['verify_tier'], 'prelim_profitable')
            self.assertEqual(det_stale['listings'][0]['sales_window_end'], '2026-09-01')

            # Re-save same price/url/variant with monthly_sales omitted -> cutoff must remain 2026-09-01 and stay blocked
            det_price_only = post_listing(s1, {
                'market': 'MY', 'platform': 'tiktok', 'price_local': '19.90',
                'price_confidence': 'verified_variant', 'url': url_my, 'variant': '12mm 黑色',
            })
            self.assertEqual(det_price_only['listings'][0]['monthly_sales'], 100)
            self.assertEqual(det_price_only['listings'][0]['sales_window_end'], '2026-09-01')
            self.assertEqual(det_price_only['verify_tier'], 'prelim_profitable')

            # Submitting fresh monthly_sales without cutoff clears sales_window_end -> verified_sample
            det_fresh = post_listing(s1, {
                'market': 'MY', 'platform': 'tiktok', 'price_local': '19.90', 'monthly_sales': 100,
                'price_confidence': 'verified_variant', 'url': url_my, 'variant': '12mm 黑色',
            })
            self.assertIsNone(det_fresh['listings'][0]['sales_window_end'])
            self.assertEqual(det_fresh['verify_tier'], 'verified_sample')

            # Edge 2: same market MY variant switching — 8mm mismatch must NOT block already-confirmed 12mm
            det_8mm = post_listing(s1, {
                'market': 'MY', 'platform': 'tiktok', 'price_local': '19.90', 'monthly_sales': 100,
                'price_confidence': 'verified_variant', 'url': url_my, 'variant': '8mm 黑色',
            })
            l_8mm_id = next(l['id'] for l in det_8mm['listings'] if l['is_primary'])
            det_8mm_mis = patch_quote(s1, q1, {
                'spec_verified_status': 'mismatch', 'market_listing_id': l_8mm_id, 'spec_verified_note': '8mm尺寸不符',
            })
            self.assertEqual(det_8mm_mis['quotes'][0]['spec_verified_status'], 'mismatch')
            self.assertNotEqual(det_8mm_mis['verify_tier'], 'verified_sample')

            # Switch primary listing BACK to 12mm -> must recover verified_sample (NOT blocked by 8mm mismatch)
            det_back = post_listing(s1, {
                'market': 'MY', 'platform': 'tiktok', 'price_local': '19.90', 'monthly_sales': 100,
                'price_confidence': 'verified_variant', 'url': url_my, 'variant': '12mm 黑色',
            })
            self.assertEqual(det_back['quotes'][0]['spec_verified_status'], 'confirmed_same')
            self.assertEqual(det_back['verify_tier'], 'verified_sample')

            # Switch to an unreviewed 10mm variant -> stale (due to 12mm confirm), NOT mismatch from 8mm
            det_10mm = post_listing(s1, {
                'market': 'MY', 'platform': 'tiktok', 'price_local': '19.90', 'monthly_sales': 100,
                'price_confidence': 'verified_variant', 'url': url_my, 'variant': '10mm 黑色',
            })
            snap_10mm = next(s for s in det_10mm['snapshots'] if s['market'] == 'MY' and s['platform'] == 'tiktok')
            self.assertNotEqual(snap_10mm['gate_flags']['spec_verified_status'], 'mismatch')
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_v9_edge_post_quote_binds_target_and_v8_migration_preserves_target_market(self) -> None:
        # Edge 3: POST /api/skus/<id>/quotes must honor market_listing_id and reject omitted target on multi-market SKU
        s1 = db.upsert_sku(self.conn, {
            'slug': 'v9-post-quote-target', 'name_zh': '硅胶耳塞12mm', 'weight_g': 90, 'weight_status': 'confirmed',
            'dimensions_cm': [8.0, 8.0, 2.5], 'stage': 'sourcing', 'spec_material': '硅胶', 'spec_size': '12mm',
        })
        my_id = db.upsert_market_listing(self.conn, s1, {
            'market': 'MY', 'platform': 'tiktok', 'external_key': 'v9-pq-my',
            'url': 'https://shop.tiktok.com/my/pdp/earplug/9401',
            'price_local': '19.90', 'currency': 'MYR', 'price_confidence': 'verified_variant',
            'monthly_sales': 120, 'is_primary': True, 'raw': {'variant': '12mm MY'},
        })
        db.upsert_market_listing(self.conn, s1, {
            'market': 'SG', 'platform': 'tiktok', 'external_key': 'v9-pq-sg',
            'url': 'https://shop.tiktok.com/sg/pdp/earplug/9402',
            'price_local': '16.90', 'currency': 'SGD', 'price_confidence': 'verified_variant',
            'monthly_sales': 200, 'is_primary': True, 'raw': {'variant': '12mm SG'},
        })
        httpd, port = self._start_server()
        try:
            def post_quote(body):
                req = Request(
                    f'http://127.0.0.1:{port}/api/skus/{s1}/quotes',
                    data=json.dumps(body).encode('utf-8'),
                    headers={'Content-Type': 'application/json'},
                    method='POST',
                )
                with urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode('utf-8'))

            # Missing target on multi-market SKU -> HTTP 400 and NO dirty quote written
            with self.assertRaises(HTTPError) as ctx:
                post_quote({
                    'platform': '1688', 'piece_price_cny': '4.50', 'moq_pieces': 1, 'province': '广东省',
                    'batch_freight_cny': '4.00', 'freight_status': 'confirmed', 'freight_quantity': 15,
                    'freight_warehouse_id': 'dongguan', 'spec_verified_status': 'confirmed_same', 'is_selected': True,
                })
            self.assertEqual(ctx.exception.code, 400)
            ctx.exception.close()
            self.assertEqual(len(db.get_sku_detail(self.conn, s1)['quotes']), 0)

            # Passing market_listing_id=my_id binds confirmation strictly to MY, leaving SG unverified
            det = post_quote({
                'platform': '1688', 'piece_price_cny': '4.50', 'moq_pieces': 1, 'province': '广东省',
                'batch_freight_cny': '4.00', 'freight_status': 'confirmed', 'freight_quantity': 15,
                'freight_warehouse_id': 'dongguan', 'spec_verified_status': 'confirmed_same',
                'market_listing_id': my_id, 'is_selected': True,
            })
            snaps = {s['market']: s for s in det['snapshots'] if s['platform'] == 'tiktok'}
            self.assertEqual(snaps['MY']['verify_tier'], 'verified_sample')
            self.assertEqual(snaps['MY']['gate_flags']['spec_verified_status'], 'confirmed_same')
            self.assertEqual(snaps['SG']['verify_tier'], 'prelim_profitable')
            self.assertEqual(snaps['SG']['gate_flags']['spec_verified_status'], 'unverified')
        finally:
            httpd.shutdown()
            httpd.server_close()

        # Edge 4: real v8 DB upgrade to v9 must read nested snapshot_json['target'] and keep MY binding (not SG)
        v8_path = Path(self.tmp.name) / 'legacy_v8.sqlite3'
        v8_conn = db.init_db(v8_path)
        try:
            s_v8 = db.upsert_sku(v8_conn, {
                'slug': 'v8-mig-sku', 'name_zh': '硅胶耳塞12mm', 'weight_g': 90, 'weight_status': 'confirmed',
                'dimensions_cm': [8.0, 8.0, 2.5], 'stage': 'sourcing', 'spec_material': '硅胶', 'spec_size': '12mm',
            })
            my_v8_id = db.upsert_market_listing(v8_conn, s_v8, {
                'market': 'MY', 'platform': 'tiktok', 'external_key': 'v8-my',
                'url': 'https://shop.tiktok.com/my/pdp/earplug/9501',
                'price_local': '19.90', 'currency': 'MYR', 'price_confidence': 'verified_variant',
                'monthly_sales': 120, 'is_primary': True, 'raw': {'variant': '12mm MY'},
            })
            db.upsert_market_listing(v8_conn, s_v8, {
                'market': 'SG', 'platform': 'tiktok', 'external_key': 'v8-sg',
                'url': 'https://shop.tiktok.com/sg/pdp/earplug/9502',
                'price_local': '16.90', 'currency': 'SGD', 'price_confidence': 'verified_variant',
                'monthly_sales': 200, 'is_primary': True, 'raw': {'variant': '12mm SG'},
            })
            q_v8 = db.upsert_supplier_quote(v8_conn, s_v8, {
                'platform': '1688', 'external_key': 'v8-q1', 'supplier_name': '广东厂',
                'piece_price_cny': '4.50', 'moq_pieces': 1, 'province': '广东省',
                'batch_freight_cny': '4.00', 'freight_status': 'confirmed', 'freight_quantity': 15,
                'freight_warehouse_id': 'dongguan', 'notes': '硅胶耳塞12mm同款', 'is_selected': True,
            })
            scoring.score_sku(v8_conn, s_v8)
            # Simulate v8 DB state: SG is top-scoring snapshot, quote scalar confirmation points to MY in target{}
            sku_row = v8_conn.execute('SELECT * FROM skus WHERE id = ?', (s_v8,)).fetchone()
            q_row = v8_conn.execute('SELECT * FROM supplier_quotes WHERE id = ?', (q_v8,)).fetchone()
            my_row = v8_conn.execute('SELECT * FROM market_listings WHERE id = ?', (my_v8_id,)).fetchone()
            fp_my, snap_my = db.compute_spec_verify_fingerprint(sku_row, q_row, my_row)
            with v8_conn:
                v8_conn.execute('DROP TABLE quote_spec_verifications')
                v8_conn.execute(
                    "UPDATE supplier_quotes SET spec_verified_status='confirmed_same', "
                    "spec_verified_at='2026-12-01T00:00:00+00:00', spec_verified_fingerprint=?, "
                    "spec_verified_snapshot_json=? WHERE id=?",
                    (fp_my, json.dumps(snap_my, ensure_ascii=False), q_v8),
                )
                v8_conn.execute('PRAGMA user_version = 8')
        finally:
            v8_conn.close()

        upgraded = db.init_db(v8_path)
        try:
            self.assertEqual(upgraded.execute('PRAGMA user_version').fetchone()[0], db.SCHEMA_VERSION)
            det_u = db.get_sku_detail(upgraded, s_v8)
            snaps_u = {s['market']: s for s in det_u['snapshots'] if s['platform'] == 'tiktok'}
            self.assertEqual(snaps_u['MY']['verify_tier'], 'verified_sample')
            self.assertEqual(snaps_u['MY']['gate_flags']['spec_verified_status'], 'confirmed_same')
            self.assertEqual(snaps_u['SG']['verify_tier'], 'prelim_profitable')
            self.assertEqual(snaps_u['SG']['gate_flags']['spec_verified_status'], 'unverified')
        finally:
            upgraded.close()

    def test_v9_edge2_cutoff_atomic_mismatch_migration_and_price_freshness(self) -> None:
        # 1) Updating sales_window_end without monthly_sales -> HTTP 400; future cutoff 2027-01-01 -> HTTP 400 & stale
        s1 = db.upsert_sku(self.conn, {
            'slug': 'v9-edge2-sales-price', 'name_zh': '硅胶耳塞12mm', 'weight_g': 90, 'weight_status': 'confirmed',
            'dimensions_cm': [8.0, 8.0, 2.5], 'stage': 'sourcing', 'spec_material': '硅胶', 'spec_size': '12mm',
        })
        q1 = db.upsert_supplier_quote(self.conn, s1, {
            'platform': '1688', 'external_key': 'v9-e2-q1', 'supplier_name': '广东厂',
            'piece_price_cny': '4.50', 'moq_pieces': 1, 'province': '广东省',
            'batch_freight_cny': '4.00', 'freight_status': 'confirmed', 'freight_quantity': 15,
            'freight_warehouse_id': 'dongguan', 'notes': '硅胶耳塞12mm同款', 'is_selected': True,
        })
        httpd, port = self._start_server()
        try:
            def post_listing(body):
                req = Request(
                    f'http://127.0.0.1:{port}/api/skus/{s1}/listings',
                    data=json.dumps(body).encode('utf-8'),
                    headers={'Content-Type': 'application/json'},
                    method='POST',
                )
                with urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode('utf-8'))

            url_my = 'https://shop.tiktok.com/my/pdp/earplug/9601'
            det0 = post_listing({
                'market': 'MY', 'platform': 'tiktok', 'price_local': '19.90', 'monthly_sales': 100,
                'price_confidence': 'verified_variant', 'url': url_my, 'variant': '12mm 黑色',
                'sales_window_end': '2026-09-01',
            })
            db.update_quote_verification(self.conn, s1, q1, {
                'spec_verified_status': 'confirmed_same', 'market_listing_id': det0['listings'][0]['id'],
            })
            scoring.score_sku(self.conn, s1)
            self.assertEqual(db.get_sku_detail(self.conn, s1)['verify_tier'], 'prelim_profitable')

            # Blank monthly_sales + new cutoff '2026-12-06' must fail 400 and keep '2026-09-01'
            with self.assertRaises(HTTPError) as ctx1:
                post_listing({
                    'market': 'MY', 'platform': 'tiktok', 'price_local': '19.90',
                    'price_confidence': 'verified_variant', 'url': url_my, 'variant': '12mm 黑色',
                    'sales_window_end': '2026-12-06',
                })
            self.assertEqual(ctx1.exception.code, 400)
            ctx1.exception.close()
            det_after_rej = db.get_sku_detail(self.conn, s1)
            self.assertEqual(det_after_rej['listings'][0]['sales_window_end'], '2026-09-01')
            self.assertEqual(det_after_rej['verify_tier'], 'prelim_profitable')

            # Future cutoff '2027-01-01' even WITH monthly_sales must fail 400
            with self.assertRaises(HTTPError) as ctx2:
                post_listing({
                    'market': 'MY', 'platform': 'tiktok', 'price_local': '19.90', 'monthly_sales': 100,
                    'price_confidence': 'verified_variant', 'url': url_my, 'variant': '12mm 黑色',
                    'sales_window_end': '2027-01-01',
                })
            self.assertEqual(ctx2.exception.code, 400)
            ctx2.exception.close()

            # Defense-in-depth: direct DB future cutoff must be rejected without negative-day wording
            self.conn.execute("UPDATE market_listings SET sales_window_end = '2027-01-01' WHERE sku_id = ?", (s1,))
            self.conn.commit()
            scoring.score_sku(self.conn, s1)
            det_fut = db.get_sku_detail(self.conn, s1)
            self.assertEqual(det_fut['verify_tier'], 'prelim_profitable')
            self.assertTrue(any('截止日晚于观测日' in m for m in det_fut['missing_sample_checks']))

            # Fresh sales restores verified_sample
            det_ok = post_listing({
                'market': 'MY', 'platform': 'tiktok', 'price_local': '19.90', 'monthly_sales': 100,
                'price_confidence': 'verified_variant', 'url': url_my, 'variant': '12mm 黑色',
            })
            self.assertEqual(det_ok['verify_tier'], 'verified_sample')

            # 3) Stale price_observed_at (2026-09-01) with fresh sales_observed_at must fail final gate with price check
            self.conn.execute(
                "UPDATE market_listings SET price_observed_at = '2026-09-01T00:00:00+00:00' WHERE sku_id = ?",
                (s1,),
            )
            self.conn.commit()
            det_old_price = db.get_sku_detail(self.conn, s1)
            self.assertEqual(det_old_price['verify_tier'], 'prelim_profitable')
            self.assertTrue(any('主力变体售价待复核' in m for m in det_old_price['missing_sample_checks']))
            self.assertFalse(any('30天真实月销' in m for m in det_old_price['missing_sample_checks']))

            # Re-saving price refreshes price_observed_at and restores verified_sample
            det_reprice = post_listing({
                'market': 'MY', 'platform': 'tiktok', 'price_local': '19.90',
                'price_confidence': 'verified_variant', 'url': url_my, 'variant': '12mm 黑色',
            })
            self.assertEqual(det_reprice['verify_tier'], 'verified_sample')
        finally:
            httpd.shutdown()
            httpd.server_close()

        # 2) Legacy v9 DB (quote_spec_verifications without target_key, only MY 8mm mismatch) must NOT spread on reopen
        v9_old_path = Path(self.tmp.name) / 'legacy_v9_old.sqlite3'
        c0 = db.init_db(v9_old_path)
        try:
            s_m = db.upsert_sku(c0, {
                'slug': 'v9-old-mismatch', 'name_zh': '硅胶耳塞12mm', 'weight_g': 90, 'weight_status': 'confirmed',
                'dimensions_cm': [8.0, 8.0, 2.5], 'stage': 'sourcing', 'spec_material': '硅胶', 'spec_size': '12mm',
            })
            l_8mm = db.upsert_market_listing(c0, s_m, {
                'market': 'MY', 'platform': 'tiktok', 'external_key': 'v9o-my-8',
                'url': 'https://shop.tiktok.com/my/pdp/earplug/9701',
                'price_local': '19.90', 'currency': 'MYR', 'price_confidence': 'verified_variant',
                'monthly_sales': 120, 'is_primary': False, 'raw': {'variant': '8mm 黑色'},
            })
            db.upsert_market_listing(c0, s_m, {
                'market': 'MY', 'platform': 'tiktok', 'external_key': 'v9o-my-12',
                'url': 'https://shop.tiktok.com/my/pdp/earplug/9701',
                'price_local': '19.90', 'currency': 'MYR', 'price_confidence': 'verified_variant',
                'monthly_sales': 120, 'is_primary': True, 'raw': {'variant': '12mm 黑色'},
            })
            db.upsert_market_listing(c0, s_m, {
                'market': 'SG', 'platform': 'tiktok', 'external_key': 'v9o-sg-12',
                'url': 'https://shop.tiktok.com/sg/pdp/earplug/9702',
                'price_local': '16.90', 'currency': 'SGD', 'price_confidence': 'verified_variant',
                'monthly_sales': 200, 'is_primary': True, 'raw': {'variant': '12mm SG'},
            })
            q_m = db.upsert_supplier_quote(c0, s_m, {
                'platform': '1688', 'external_key': 'v9o-q1', 'supplier_name': '广东厂',
                'piece_price_cny': '4.50', 'moq_pieces': 1, 'province': '广东省',
                'batch_freight_cny': '4.00', 'freight_status': 'confirmed', 'freight_quantity': 15,
                'freight_warehouse_id': 'dongguan', 'notes': '硅胶耳塞12mm同款', 'is_selected': True,
            })
            scoring.score_sku(c0, s_m)
            # Simulate previous v9 table schema (no target_key) with only MY 8mm mismatch + scalar mismatch without snapshot
            with c0:
                c0.execute('DROP TABLE quote_spec_verifications')
                c0.execute(
                    """
                    CREATE TABLE quote_spec_verifications (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        sku_id INTEGER NOT NULL REFERENCES skus(id) ON DELETE CASCADE,
                        quote_id INTEGER NOT NULL REFERENCES supplier_quotes(id) ON DELETE CASCADE,
                        market TEXT NOT NULL,
                        platform TEXT NOT NULL,
                        market_listing_id INTEGER REFERENCES market_listings(id) ON DELETE SET NULL,
                        status TEXT NOT NULL DEFAULT 'unverified',
                        note TEXT,
                        verified_at TEXT,
                        fingerprint TEXT,
                        snapshot_json TEXT,
                        UNIQUE(quote_id, market, platform)
                    )
                    """
                )
                c0.execute(
                    "INSERT INTO quote_spec_verifications (sku_id, quote_id, market, platform, market_listing_id, status, note) "
                    "VALUES (?, ?, 'MY', 'tiktok', ?, 'mismatch', '仅8mm不匹配')",
                    (s_m, q_m, l_8mm),
                )
                c0.execute(
                    "UPDATE supplier_quotes SET spec_verified_status='mismatch', spec_verified_note='仅8mm不匹配', "
                    "spec_verified_fingerprint=NULL, spec_verified_snapshot_json=NULL WHERE id=?",
                    (q_m,),
                )
        finally:
            c0.close()

        # Upgrade and reopen twice -> must remain ONLY 1 mismatch row (MY 8mm), never spreading to MY 12mm or SG
        for _ in range(2):
            c_up = db.init_db(v9_old_path)
            try:
                rows = c_up.execute(
                    'SELECT market, platform, market_listing_id, status FROM quote_spec_verifications WHERE quote_id = ?',
                    (q_m,),
                ).fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual((rows[0]['market'], rows[0]['market_listing_id'], rows[0]['status']), ('MY', l_8mm, 'mismatch'))
                det_m = db.get_sku_detail(c_up, s_m)
                snaps_m = {s['market']: s for s in det_m['snapshots'] if s['platform'] == 'tiktok'}
                self.assertNotEqual(snaps_m['MY']['gate_flags']['spec_verified_status'], 'mismatch')
                self.assertNotEqual(snaps_m['SG']['gate_flags']['spec_verified_status'], 'mismatch')
            finally:
                c_up.close()

    def test_v10_quote_weight_binding_and_switch_recheck(self) -> None:
        s1 = db.upsert_sku(self.conn, {
            'slug': 'v10-weight-bind', 'name_zh': '硅胶耳塞12mm', 'weight_g': 100, 'weight_status': 'confirmed',
            'dimensions_cm': [10.0, 8.0, 3.0], 'stage': 'sourcing', 'spec_material': '硅胶', 'spec_size': '12mm',
        })
        l_my = db.upsert_market_listing(self.conn, s1, {
            'market': 'MY', 'platform': 'tiktok', 'external_key': 'manual:v10-w-my',
            'url': 'https://shop.tiktok.com/my/pdp/v10-w/101', 'price_local': '22.90', 'currency': 'MYR',
            'price_confidence': 'verified_variant', 'monthly_sales': 120, 'is_primary': True,
            'raw': {'variant': '12mm 黑色'},
        })
        qa = db.upsert_supplier_quote(self.conn, s1, {
            'platform': '1688', 'external_key': 'q-a-100g', 'supplier_name': '供应商A',
            'piece_price_cny': '6.00', 'moq_pieces': 1, 'province': '浙江省',
            'batch_freight_cny': '6.00', 'freight_status': 'confirmed', 'freight_quantity': 15,
            'freight_warehouse_id': 'yiwu', 'spec_verified_status': 'confirmed_same',
            'market_listing_id': l_my, 'notes': '简装 100g', 'is_selected': True,
        })
        scoring.score_sku(self.conn, s1)
        old_detail = db.get_sku_detail(self.conn, s1)
        self.assertEqual(old_detail['verify_tier'], 'verified_sample')
        self.assertEqual(old_detail['measurement_quote_id'], qa)

        qb = db.upsert_supplier_quote(self.conn, s1, {
            'platform': '1688', 'external_key': 'q-b-330g', 'supplier_name': '供应商B',
            'piece_price_cny': '5.80', 'moq_pieces': 1, 'province': '浙江省',
            'batch_freight_cny': '6.00', 'freight_status': 'confirmed', 'freight_quantity': 15,
            'freight_warehouse_id': 'yiwu', 'spec_verified_status': 'confirmed_same',
            'market_listing_id': l_my, 'notes': '礼盒含包装 330g', 'is_selected': False,
        })
        db.select_supplier_quote(self.conn, s1, qb)
        scoring.score_sku(self.conn, s1)
        det_b = db.get_sku_detail(self.conn, s1)
        self.assertEqual(det_b['sku']['weight_status'], 'estimated')
        self.assertTrue(det_b['sku']['weight_verified_stale'])
        self.assertEqual(det_b['verify_tier'], 'prelim_profitable')
        self.assertTrue(any('已切换报价' in c and '克重' in c for c in det_b['missing_sample_checks']))
        self.assertTrue(any('已切换报价' in c and '尺寸' in c for c in det_b['missing_sample_checks']))

        httpd, port = self._start_server()
        try:
            def request(method, path, body):
                req = Request(f'http://127.0.0.1:{port}/api/skus/{s1}{path}',
                              data=json.dumps(body).encode('utf-8'), method=method,
                              headers={'Content-Type': 'application/json'})
                with urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read())

            incomplete_updates = (
                ('PATCH', f'/quotes/{qb}', {'weight_status': 'confirmed'}),
                ('PATCH', f'/quotes/{qb}', {'packed_weight_g': 330, 'package_dimensions_cm': None, 'weight_status': 'confirmed'}),
                ('POST', '/quotes', {'piece_price_cny': '5.80', 'packed_weight_g': 330, 'weight_status': 'confirmed'}),
            )
            for method, path, payload in incomplete_updates:
                with self.subTest(method=method, payload=payload):
                    with self.assertRaises(HTTPError) as err:
                        request(method, path, payload)
                    self.assertEqual(err.exception.code, 400)
                    self.assertIn('当前报价', json.loads(err.exception.read())['error'])

            for expected_quote in ({'expected_quote_id': old_detail['measurement_quote_id']}, {}):
                with self.assertRaises(HTTPError) as err:
                    request('PATCH', '', {
                        **expected_quote, 'weight_g': 110, 'dimensions_cm': [10, 8, 4],
                        'weight_status': 'confirmed', 'confirm_weight_change': True,
                    })
                self.assertEqual(err.exception.code, 409)
                err.exception.close()

            without_measurement = request('PATCH', '', {'expected_quote_id': qb, 'weight_status': 'confirmed'})
            self.assertEqual(without_measurement['verify_tier'], 'prelim_profitable')
            quote_b = next(q for q in without_measurement['quotes'] if q['id'] == qb)
            self.assertIsNone(quote_b['packed_weight_g'])
            self.assertIsNone(quote_b['package_dimensions_cm'])
            self.assertFalse(quote_b['weight_verified_valid'])

            partial = request('PATCH', '', {'expected_quote_id': qb, 'weight_g': 330, 'weight_status': 'confirmed'})
            self.assertEqual(partial['sku']['weight_status'], 'estimated')
            quote_b = next(q for q in partial['quotes'] if q['id'] == qb)
            self.assertEqual(quote_b['packed_weight_g'], 330)
            self.assertIsNone(quote_b['package_dimensions_cm'])
        finally:
            httpd.shutdown()
            httpd.server_close()

        # B's complete 330 g measurement passes verification and fails the 300 g gate.
        db.update_quote_verification(self.conn, s1, qb, {'package_dimensions_cm': [15, 10, 6], 'weight_status': 'confirmed'})
        scoring.score_sku(self.conn, s1)
        det_b_330 = db.get_sku_detail(self.conn, s1)
        self.assertEqual(det_b_330['sku']['weight_status'], 'confirmed')
        self.assertEqual(det_b_330['sku']['dimensions_cm'], [15, 10, 6])
        snap_b = next(s for s in det_b_330['snapshots'] if s['market'] == 'MY' and s['platform'] == 'tiktok')
        self.assertEqual(snap_b['side_hustle_pass'], 0)
        self.assertFalse(snap_b['gate_flags']['weight_ok'])

        # Switch back to A -> restores A's confirmed 100g & dims -> verified_sample
        db.select_supplier_quote(self.conn, s1, qa)
        scoring.score_sku(self.conn, s1)
        det_a_back = db.get_sku_detail(self.conn, s1)
        self.assertEqual(det_a_back['sku']['weight_g'], 100.0)
        self.assertEqual(det_a_back['sku']['weight_status'], 'confirmed')
        self.assertEqual(det_a_back['verify_tier'], 'verified_sample')

        # Changing A's packaging notes invalidates A's weight confirmation via fingerprint
        db.upsert_supplier_quote(self.conn, s1, {
            'platform': '1688', 'external_key': 'q-a-100g', 'supplier_name': '供应商A',
            'piece_price_cny': '6.00', 'moq_pieces': 1, 'province': '浙江省',
            'notes': '改彩盒装 180g', 'is_selected': True,
        })
        scoring.score_sku(self.conn, s1)
        det_a_drift = db.get_sku_detail(self.conn, s1)
        self.assertTrue(det_a_drift['sku']['weight_verified_stale'])
        self.assertEqual(det_a_drift['verify_tier'], 'prelim_profitable')

        with self.conn:
            self.conn.execute('UPDATE supplier_quotes SET is_selected = 0 WHERE sku_id = ?', (s1,))
        scoring.score_sku(self.conn, s1)
        automatic = db.get_sku_detail(self.conn, s1)
        automatic_snap = next(s for s in automatic['snapshots'] if s['id'] == automatic['active_snapshot_id'])
        automatic_qid = automatic_snap['supplier_quote_id']
        self.assertEqual(automatic['measurement_quote_id'], automatic_qid)
        db.update_sku_fields(self.conn, s1, {
            'expected_quote_id': automatic_qid, 'weight_g': 120, 'dimensions_cm': [11, 9, 4],
            'weight_status': 'confirmed', 'confirm_weight_change': True,
        })
        scoring.score_sku(self.conn, s1)
        refreshed = db.get_sku_detail(self.conn, s1)
        updated_quote = next(q for q in refreshed['quotes'] if q['id'] == automatic_qid)
        self.assertFalse(any(q['is_selected'] for q in refreshed['quotes']))
        self.assertEqual(updated_quote['packed_weight_g'], 120)
        self.assertTrue(updated_quote['weight_verified_valid'])

    def test_v10_legacy_weight_migration_requires_unambiguous_quote(self) -> None:
        sku_ids = {}
        selected_quotes = {}
        for quote_count in (1, 2):
            sid = db.upsert_sku(self.conn, {'slug': f'legacy-weight-{quote_count}', 'name_zh': '硅胶耳塞', 'stage': 'sourcing'})
            sku_ids[quote_count] = sid
            for i in range(quote_count):
                qid = db.upsert_supplier_quote(self.conn, sid, {
                    'platform': '1688', 'external_key': f'legacy-supplier-{i}',
                    'piece_price_cny': '5.80', 'notes': ('小盒', '礼盒')[i],
                })
            db.select_supplier_quote(self.conn, sid, qid)
            selected_quotes[quote_count] = qid

        with self.conn:
            self.conn.execute(
                "UPDATE skus SET weight_g = 100, dimensions_json = '[10,8,3]', weight_status = 'confirmed', "
                "weight_verified_at = '2026-12-02T00:00:00+00:00', weight_verified_note = '只实测了小盒'"
            )
            for col in ('weight_verified_quote_id', 'weight_verified_fingerprint'):
                self.conn.execute(f'ALTER TABLE skus DROP COLUMN {col}')
            for col in ('packed_weight_g', 'package_dimensions_json', 'weight_status', 'weight_verified_note',
                        'weight_verified_at', 'weight_verified_fingerprint'):
                self.conn.execute(f'ALTER TABLE supplier_quotes DROP COLUMN {col}')
            self.conn.execute('DROP TABLE quote_spec_verifications')
            self.conn.execute('PRAGMA user_version = 8')
        self.conn.close()
        self.conn = db.init_db(self.db_path)

        self.assertEqual(self.conn.execute('PRAGMA user_version').fetchone()[0], db.SCHEMA_VERSION)
        single = db.get_sku_detail(self.conn, sku_ids[1])
        self.assertEqual(single['sku']['weight_status'], 'confirmed')
        self.assertEqual(single['sku']['weight_verified_quote_id'], selected_quotes[1])
        self.assertTrue(single['quotes'][0]['weight_verified_valid'])

        multiple = db.get_sku_detail(self.conn, sku_ids[2])
        self.assertEqual(multiple['sku']['weight_status'], 'estimated')
        self.assertEqual(multiple['sku']['weight_g'], 100)
        self.assertEqual(multiple['sku']['dimensions_cm'], [10, 8, 3])
        self.assertEqual(multiple['sku']['weight_verified_note'], '只实测了小盒')
        self.assertIsNone(multiple['sku']['weight_verified_quote_id'])
        self.assertTrue(all(q['packed_weight_g'] is None and not q['weight_verified_valid'] for q in multiple['quotes']))

    def test_v10_csv_historical_dates_missing_dates_and_manual_key_isolation(self) -> None:
        from sku_screener import importer

        csv_path = self.db_path.parent / 'hist_dates.csv'
        csv_path.write_text(
            'slug,name,market,platform,price,monthly_sales,price_observed_at,sales_observed_at,weight_g,supplier_price_cny,url\n'
            'csv-old-1,历史旧品,MY,tiktok,19.90,120,2026-09-01,2026-09-01,80,5.00,https://shop.tiktok.com/my/pdp/old/101\n'
            'csv-nodate-2,无日期历史品,MY,tiktok,19.90,120,,,80,5.00,https://shop.tiktok.com/my/pdp/nodate/102\n',
            encoding='utf-8',
        )
        importer.import_file(self.conn, csv_path)
        for slug in ('csv-old-1', 'csv-nodate-2'):
            det = db.get_sku_detail(self.conn, slug)
            scoring.score_sku(self.conn, int(det['sku']['id']))

        det_old = db.get_sku_detail(self.conn, 'csv-old-1')
        l_old = det_old['listings'][0]
        self.assertEqual(l_old['price_observed_at'], '2026-09-01')
        self.assertEqual(l_old['sales_observed_at'], '2026-09-01')
        snap_old = next(s for s in det_old['snapshots'] if s['market'] == 'MY' and s['platform'] == 'tiktok')
        self.assertTrue(snap_old['gate_flags']['sales_stale'])
        self.assertEqual(snap_old['gate_flags']['demand_status'], 'stale_monthly')
        self.assertTrue(snap_old['gate_flags']['price_stale'])

        det_nd = db.get_sku_detail(self.conn, 'csv-nodate-2')
        l_nd = det_nd['listings'][0]
        self.assertIsNone(l_nd['price_observed_at'])
        self.assertIsNone(l_nd['sales_observed_at'])
        snap_nd = next(s for s in det_nd['snapshots'] if s['market'] == 'MY' and s['platform'] == 'tiktok')
        self.assertTrue(snap_nd['gate_flags']['sales_stale'])
        self.assertIsNone(snap_nd['gate_flags']['sales_age_days'])
        self.assertTrue(snap_nd['gate_flags']['price_stale'])
        self.assertIsNone(snap_nd['gate_flags']['price_age_days'])

        # Reopening DB via init_db must NOT backfill intentional NULL imported dates with today
        reopened = db.init_db(self.db_path)
        try:
            l_nd2 = db.get_sku_detail(reopened, 'csv-nodate-2')['listings'][0]
            self.assertIsNone(l_nd2['price_observed_at'])
            self.assertIsNone(l_nd2['sales_observed_at'])
        finally:
            reopened.close()

        # Issue 3: POST /listings rejects reusing apify: key or spoofing source, and isolates manual records
        s3 = db.upsert_sku(self.conn, {'slug': 'v10-key-iso', 'name_zh': '核价隔离测试', 'weight_g': 80})
        db.upsert_market_listing(self.conn, s3, {
            'market': 'MY', 'platform': 'tiktok', 'external_key': 'apify:orig1981',
            'url': 'https://shop.tiktok.com/my/pdp/orig/1981', 'price_local': '19.81', 'currency': 'MYR',
            'price_confidence': 'unverified_listing', 'source': 'apify', 'is_primary': True,
        })
        with self.assertRaises(ValueError):
            db.upsert_market_listing(self.conn, s3, {
                'market': 'MY', 'platform': 'tiktok', 'external_key': 'apify:orig1981',
                'price_local': '16.79', 'currency': 'MYR', 'price_confidence': 'verified_variant', 'source': 'manual',
            })

        httpd = server.create_server('127.0.0.1', 0, self.db_path)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            def post_l(body: dict) -> dict:
                req = Request(
                    f'http://127.0.0.1:{port}/api/skus/{s3}/listings',
                    data=json.dumps(body).encode('utf-8'),
                    headers={'Content-Type': 'application/json'},
                    method='POST',
                )
                with urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode('utf-8'))

            with self.assertRaises(HTTPError) as ctx_key:
                post_l({
                    'market': 'MY', 'platform': 'tiktok', 'external_key': 'apify:orig1981',
                    'price_local': '16.79', 'price_confidence': 'verified_variant',
                    'url': 'https://shop.tiktok.com/my/pdp/orig/1981', 'variant': '黑色 12mm',
                })
            self.assertEqual(ctx_key.exception.code, 400)

            with self.assertRaises(HTTPError) as ctx_src:
                post_l({
                    'market': 'MY', 'platform': 'tiktok', 'source': 'apify',
                    'price_local': '16.79', 'price_confidence': 'unverified_listing',
                })
            self.assertEqual(ctx_src.exception.code, 400)

            orig = self.conn.execute(
                "SELECT price_local, source, is_primary FROM market_listings WHERE sku_id=? AND external_key='apify:orig1981'",
                (s3,),
            ).fetchone()
            self.assertEqual((orig['price_local'], orig['source'], orig['is_primary']), ('19.81', 'apify', 1))

            # Omitting external_key creates independent manual:<hash> record while preserving apify:orig1981
            det_ok = post_l({
                'market': 'MY', 'platform': 'tiktok', 'price_local': '16.79',
                'price_confidence': 'verified_variant',
                'url': 'https://shop.tiktok.com/my/pdp/orig/1981', 'variant': '黑色 12mm',
            })
            self.assertEqual(len(det_ok['listings']), 2)
            by_key = {l['external_key']: l for l in det_ok['listings']}
            self.assertEqual((by_key['apify:orig1981']['price_local'], by_key['apify:orig1981']['source']), ('19.81', 'apify'))
            manual_rows = [l for k, l in by_key.items() if k.startswith('manual:')]
            self.assertEqual(len(manual_rows), 1)
            self.assertEqual((manual_rows[0]['price_local'], manual_rows[0]['source']), ('16.79', 'manual'))

            upgrade = {
                'market': 'MY', 'platform': 'tiktok', 'external_key': 'manual:price-upgrade',
                'url': 'https://shop.tiktok.com/my/pdp/orig/1981', 'variant': '蓝色 12mm',
                'price_confidence': 'verified_variant',
            }
            post_l({**upgrade, 'price_local': '22.90', 'price_confidence': 'unverified_listing', 'is_primary': False})
            for price in ({}, {'price_local': '0'}, {'price_local': 'NaN'}, {'price_local': '20-25'}):
                with self.subTest(price=price), self.assertRaises(HTTPError) as err:
                    post_l({**upgrade, **price})
                self.assertEqual(err.exception.code, 400)
                err.exception.close()
            row = self.conn.execute(
                'SELECT price_local, price_confidence, is_primary FROM market_listings WHERE sku_id=? AND external_key=?',
                (s3, upgrade['external_key']),
            ).fetchone()
            self.assertEqual(tuple(row), ('22.90', 'unverified_listing', 0))
            self.assertEqual(db.get_sku_detail(self.conn, s3)['listings'][0]['external_key'], manual_rows[0]['external_key'])
            upgraded = post_l({**upgrade, 'price_local': '21.90'})
            self.assertEqual(upgraded['listings'][0]['price_local'], '21.90')
            self.assertEqual(upgraded['listings'][0]['price_confidence'], 'verified_variant')
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == '__main__':
    unittest.main()

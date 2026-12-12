"""Unit tests for upstream sea-product-discovery DB, pipeline, API, and Amazon parser."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from sku_screener import browser_ingest, db, discovery_pipeline as dp, discovery_sources as ds
from sku_screener.server import create_server


class DiscoveryPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._prev_data_dir = os.environ.get('SKU_SCREENER_DATA_DIR')
        os.environ['SKU_SCREENER_DATA_DIR'] = self._tmp.name
        self.db_path = Path(self._tmp.name) / 'test.sqlite3'
        self.conn = db.init_db(self.db_path)

    def tearDown(self) -> None:
        self.conn.close()
        if self._prev_data_dir is None:
            os.environ.pop('SKU_SCREENER_DATA_DIR', None)
        else:
            os.environ['SKU_SCREENER_DATA_DIR'] = self._prev_data_dir
        self._tmp.cleanup()

    def test_v11_schema_and_review_dedupe(self) -> None:
        ver = self.conn.execute('PRAGMA user_version;').fetchone()[0]
        self.assertEqual(ver, db.SCHEMA_VERSION)
        cid, inserted = db.upsert_discovery_candidate(self.conn, {
            'dedupe_key': dp.make_dedupe_key('shopee_my_list', 'https://shopee.com.my/x-i.123.456?sp=1', 'Brush'),
            'source_type': 'shopee_my_list',
            'category_bucket': 'home_cleaning',
            'source_url': 'https://shopee.com.my/product/123/456',
            'title': 'Silicone Gap Cleaning Brush',
            'observed_price_local': 35.0,
            'observed_currency': 'MYR',
        })
        self.assertTrue(inserted)
        cid2, inserted2 = db.upsert_discovery_candidate(self.conn, {
            'dedupe_key': dp.make_dedupe_key('shopee_my_list', 'https://shopee.com.my/product/123/456', 'Brush'),
            'source_type': 'shopee_my_list',
            'category_bucket': 'home_cleaning',
            'title': 'Silicone Gap Cleaning Brush',
        })
        self.assertEqual(cid, cid2)
        self.assertFalse(inserted2)

        ins, dup = db.insert_discovery_reviews(self.conn, cid, [
            {'star_rating': 2, 'review_text': 'Handle breaks too easily', 'review_date': '2026-12-01'},
            {'star_rating': 2, 'review_text': 'handle   breaks too easily', 'review_date': '2026-12-01'},
            {'star_rating': 5, 'review_text': 'Great!'},  # ignored (>3 stars)
        ])
        self.assertEqual((ins, dup), (1, 1))

    def test_extended_risk_filter_and_price_routing(self) -> None:
        cases = [
            ('USB Rechargeable Electric Spin Scrubber', True),
            ('Stain Remover Cleaning Powder 500g', True),
            ('Ceramic Pet Food Bowl Fragile', True),
            ('Wooden Wardrobe Cabinet Furniture', True),
            ('Dyson V11 Replacement Brush', True),
            ('Silicone Window Groove Cleaning Brush', False),
        ]
        for title, expect_block in cases:
            blocked, _ = dp.detect_discovery_risks(title, 'home_cleaning')
            self.assertEqual(blocked, expect_block, msg=title)

        self.assertEqual(dp.route_candidate_price('shopee_my_list', 35.0, 'MYR')[0], 'passed')
        self.assertEqual(dp.route_candidate_price('shopee_my_list', 15.0, 'MYR')[0], 'bundle_only')
        self.assertEqual(dp.route_candidate_price('shopee_my_list', 5.0, 'MYR')[0], 'rejected')
        self.assertEqual(dp.route_candidate_price('shopee_sg_list', 18.0, 'SGD')[0], 'passed')
        self.assertEqual(dp.route_candidate_price('shopee_sg_list', 7.5, 'SGD')[0], 'bundle_only')
        self.assertEqual(dp.route_candidate_price('amazon_us_movers', 19.99, 'USD')[0], 'passed')
        self.assertEqual(dp.route_candidate_price('amazon_jp_movers', 2400.0, 'JPY')[0], 'passed')
        self.assertEqual(dp.route_candidate_price('tiktok_my_video', None, 'MYR')[0], 'passed')

    def test_filter_reverse_cost_and_dual_tier_meta(self) -> None:
        samples = [
            ('shopee_my_list', 'home_cleaning', 'Silicone Crevice Brush', 42.0, 'MYR'),
            ('shopee_sg_list', 'pet_supplies', 'Reusable Pet Hair Roller', 22.0, 'SGD'),
            ('amazon_us_movers', 'home_cleaning', 'Microfiber Window Blind Cleaner', 18.5, 'USD'),
            ('shopee_my_list', 'home_cleaning', 'Mini Gap Brush', 12.0, 'MYR'),
            ('shopee_my_list', 'home_cleaning', 'Glass Spray Bottle', 35.0, 'MYR'),
        ]
        cids = []
        for idx, (src, cat, title, price, cur) in enumerate(samples):
            cid, _ = db.upsert_discovery_candidate(self.conn, {
                'dedupe_key': f'{src}|sample-{idx}',
                'source_type': src, 'category_bucket': cat, 'title': title,
                'observed_price_local': price, 'observed_currency': cur,
            })
            cids.append(cid)

        res = dp.filter_pending_candidates(self.conn, min_profit_cny='6.00', min_margin='0.15')
        self.assertEqual(res, {'processed': 5, 'passed': 3, 'bundle_only': 1, 'rejected': 1})

        us_detail = db.get_discovery_candidate(self.conn, cids[2])
        self.assertIsNotNone(us_detail['max_cost_cny_60g'])
        self.assertGreater(us_detail['max_cost_cny_60g'], us_detail['max_cost_cny_150g'])
        raw_meta = json.loads(us_detail['raw_payload_json'])['reverse_cost_meta']
        self.assertIn('RM32', raw_meta['tiers'])
        self.assertIn('RM45', raw_meta['tiers'])
        self.assertIn('fx_estimated_myr', raw_meta)

        sg_detail = db.get_discovery_candidate(self.conn, cids[1])
        sg_meta = json.loads(sg_detail['raw_payload_json'])['reverse_cost_meta']
        self.assertEqual(sg_meta['market'], 'SG')
        self.assertEqual(sg_meta['currency'], 'SGD')


    def test_eval_strict_validation_brief_and_promotion_isolation(self) -> None:
        cid_pass, _ = db.upsert_discovery_candidate(self.conn, {
            'dedupe_key': 'shopee_my_list|eval-pass',
            'source_type': 'shopee_my_list', 'category_bucket': 'pet_supplies',
            'source_url': 'https://shopee.com.my/product/111/222',
            'title': 'Silicone Pet Deshedding Comb',
            'observed_price_local': 39.0, 'observed_currency': 'MYR',
            'observed_sales_hint': '1.2k sold',
        })
        cid_bundle, _ = db.upsert_discovery_candidate(self.conn, {
            'dedupe_key': 'shopee_my_list|eval-bundle',
            'source_type': 'shopee_my_list', 'category_bucket': 'home_cleaning',
            'title': 'Window Groove Brush',
            'observed_price_local': 12.0, 'observed_currency': 'MYR',
        })
        dp.filter_pending_candidates(self.conn)
        pending = dp.export_pending_candidates(self.conn, limit=10)
        self.assertEqual(len(pending), 2)

        # Reject mismatched total_score
        with self.assertRaises(ValueError):
            dp.save_discovery_evaluations(self.conn, [{
                'candidate_id': cid_pass, 'is_hypothesis': True,
                'rubric_scores': {'visual_contrast': 20, 'desk_shootability': 18, 'perceived_value': 20, 'info_gap': 10, 'fulfillment_fit': 12},
                'total_score': 99, 'verdict': 'top_pick',
            }])

        # Reject visual_contrast < 10 veto violation
        with self.assertRaises(ValueError):
            dp.save_discovery_evaluations(self.conn, [{
                'candidate_id': cid_pass, 'is_hypothesis': True,
                'rubric_scores': {'visual_contrast': 8, 'desk_shootability': 18, 'perceived_value': 20, 'info_gap': 10, 'fulfillment_fit': 12},
                'total_score': 68, 'verdict': 'watch',
            }])

        # Reject bundle_only without >=RM28 and <=150g upgrade
        with self.assertRaises(ValueError):
            dp.save_discovery_evaluations(self.conn, [{
                'candidate_id': cid_bundle, 'is_hypothesis': True,
                'rubric_scores': {'visual_contrast': 20, 'desk_shootability': 16, 'perceived_value': 18, 'info_gap': 10, 'fulfillment_fit': 12},
                'total_score': 76, 'verdict': 'top_pick',
                'upgrade_proposals': [{'proposal': '2-pack', 'target_price_myr': 22, 'assumed_weight_g': 90}],
            }])

        # Valid save (with upsert overwrite check)
        valid_eval = {
            'candidate_id': cid_pass, 'is_hypothesis': True,
            'rubric_scores': {'visual_contrast': 22, 'desk_shootability': 18, 'perceived_value': 20, 'info_gap': 11, 'fulfillment_fit': 13},
            'total_score': 84, 'verdict': 'top_pick',
            'pain_points': ['齿距过密容易扯毛'],
            'upgrade_proposals': [{'proposal': '加宽圆头不锈钢梳+硅胶收纳套', 'target_price_myr': 42, 'assumed_weight_g': 95, 'max_cost_cny': 11.5}],
            'sourcing_1688_queries': ['宠物圆头开结梳 硅胶手柄', '猫咪褪毛梳 一键退毛'],
            'tiktok_hook_idea': '3秒一梳拉出整团猫毛对比',
        }
        res = dp.save_discovery_evaluations(self.conn, [valid_eval])
        self.assertEqual(res['top_pick'], 1)
        # Re-evaluating upserts instead of duplicating
        dp.save_discovery_evaluations(self.conn, [valid_eval])
        eval_cnt = self.conn.execute('SELECT COUNT(*) FROM discovery_evaluations WHERE candidate_id = ?', (cid_pass,)).fetchone()[0]
        self.assertEqual(eval_cnt, 1)

        brief_path, content = dp.generate_discovery_brief(self.conn, top=5)
        self.assertTrue(brief_path.exists())
        self.assertIn('is_hypothesis=1', content)
        self.assertIn('Silicone Pet Deshedding Comb', content)

        # Promote valid candidate; must NOT write market_listings or supplier_quotes
        promo = dp.promote_discovery_candidate(self.conn, cid_pass)
        self.assertFalse(promo['already_promoted'])
        self.assertEqual(promo['stage'], 'sourcing')
        sku_id = promo['sku_id']
        detail = db.get_sku_detail(self.conn, str(sku_id))
        self.assertEqual(detail['sku']['stage'], 'sourcing')
        self.assertEqual(detail['sku']['weight_status'], 'estimated')
        self.assertIn('[HYPOTHESIS - NOT VERIFIED]', detail['sku']['notes'])
        self.assertEqual(len(detail['listings']), 0)
        self.assertEqual(len(detail['quotes']), 0)

        # Idempotent second promote
        promo2 = dp.promote_discovery_candidate(self.conn, cid_pass)
        self.assertTrue(promo2['already_promoted'])
        self.assertEqual(promo2['sku_id'], sku_id)

        # Unevaluated candidate cannot be promoted
        with self.assertRaises(ValueError):
            dp.promote_discovery_candidate(self.conn, cid_bundle)

        seeds = dp.build_seed_queries('all')
        self.assertGreaterEqual(len(seeds), 16)

    def test_v10_to_v11_upgrade_preserves_existing_skus(self) -> None:
        sku_id = db.upsert_sku(self.conn, {
            'slug': 'existing-v10-sku', 'name_zh': '已有测品', 'stage': 'sourcing', 'weight_g': 80,
        })
        with self.conn:
            self.conn.execute('DROP TABLE discovery_evaluations')
            self.conn.execute('DROP TABLE discovery_reviews')
            self.conn.execute('DROP TABLE discovery_candidates')
            self.conn.execute('PRAGMA user_version = 10')
        self.conn.close()
        self.conn = db.init_db(self.db_path)
        self.assertEqual(self.conn.execute('PRAGMA user_version').fetchone()[0], db.SCHEMA_VERSION)
        detail = db.get_sku_detail(self.conn, str(sku_id))
        self.assertEqual(detail['sku']['slug'], 'existing-v10-sku')
        tables = {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({'discovery_candidates', 'discovery_reviews', 'discovery_evaluations'}.issubset(tables))

    def test_discovery_ingest_api_auth_cors_and_dedupe(self) -> None:
        ext_origin = 'chrome-extension://' + 'b' * 32
        token = browser_ingest.browser_pairing(self.conn, 8765, 'reveal')['token']
        server = create_server(port=0, db_path=self.db_path)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f'http://127.0.0.1:{server.server_address[1]}'

        # Valid CORS preflight
        req_opt = Request(f'{base}/api/discovery/ingest', method='OPTIONS', headers={
            'Origin': ext_origin, 'Access-Control-Request-Method': 'POST',
        })
        with urlopen(req_opt) as resp:
            self.assertEqual(resp.status, 204)
            self.assertEqual(resp.headers.get('Access-Control-Allow-Origin'), ext_origin)

        # Invalid origin rejected
        with self.assertRaises(HTTPError) as ctx:
            urlopen(Request(f'{base}/api/discovery/ingest', method='OPTIONS', headers={
                'Origin': 'https://evil.example', 'Access-Control-Request-Method': 'POST',
            }))
        self.assertEqual(ctx.exception.code, 403)

        # Missing token -> 401
        with self.assertRaises(HTTPError) as ctx:
            urlopen(Request(f'{base}/api/discovery/ingest', data=b'{}', method='POST', headers={
                'Origin': ext_origin, 'Content-Type': 'application/json',
            }))
        self.assertEqual(ctx.exception.code, 401)

        # Non-JSON -> 415
        with self.assertRaises(HTTPError) as ctx:
            urlopen(Request(f'{base}/api/discovery/ingest', data=b'hi', method='POST', headers={
                'Origin': ext_origin, 'Content-Type': 'text/plain', 'Authorization': f'Bearer {token}',
            }))
        self.assertEqual(ctx.exception.code, 415)

        def post_json(body: dict) -> dict:
            req = Request(
                f'{base}/api/discovery/ingest',
                data=json.dumps(body).encode('utf-8'),
                method='POST',
                headers={
                    'Origin': ext_origin, 'Content-Type': 'application/json',
                    'Authorization': f'Bearer {token}',
                },
            )
            with urlopen(req) as r:
                self.assertEqual(r.headers.get('Access-Control-Allow-Origin'), ext_origin)
                return json.loads(r.read().decode('utf-8'))

        list_body = {
            'mode': 'list', 'category_bucket': 'home_cleaning', 'source_type': 'shopee_my_list',
            'items': [{
                'source_url': 'https://shopee.com.my/Brush-i.55.66?sp=1',
                'title': 'Silicone Gap Brush', 'observed_price_local': 35.0, 'observed_currency': 'MYR',
            }],
        }
        r1 = post_json(list_body)
        self.assertEqual((r1['inserted'], r1['deduped']), (1, 0))
        r2 = post_json(list_body)
        self.assertEqual((r2['inserted'], r2['deduped']), (0, 1))

        # Filter the candidate, then ingest reviews -> status must stay 'filtered' and reviews dedupe
        dp.filter_pending_candidates(self.conn)
        rev_body = {
            'mode': 'reviews', 'category_bucket': 'home_cleaning', 'source_type': 'shopee_my_list',
            'product': {'source_url': 'https://shopee.com.my/product/55/66', 'title': 'Silicone Gap Brush'},
            'reviews': [
                {'star_rating': 2, 'review_text': 'Bristles too soft', 'review_date': '2026-12-02'},
                {'star_rating': 2, 'review_text': 'bristles  too  soft', 'review_date': '2026-12-02'},
            ],
        }
        rr = post_json(rev_body)
        self.assertEqual((rr['inserted'], rr['deduped']), (0, 1))
        self.assertEqual((rr['reviews_inserted'], rr['reviews_deduped']), (1, 1))
        cand = db.get_discovery_candidate(self.conn, r1['candidate_ids'][0])
        self.assertEqual(cand['status'], 'filtered')

    def test_amazon_movers_offline_html_cache_and_captcha(self) -> None:
        us_html = """
        <html><body>
          <div class="card">
            <a href="/Silicone-Brush/dp/B0ABCDEF12/ref=zg_bsms">
              <img src="https://m.media-amazon.com/images/I/1.jpg" alt="Silicone Crevice Brush Set" />
            </a>
            <span>+120%</span><span>4.6 out of 5 stars</span><span>$18.99</span>
          </div>
          <div class="card">
            <a href="/Cheap-Item/dp/B0CHEAP123">
              <img src="https://m.media-amazon.com/images/I/2.jpg" alt="Cheap Cloth" />
            </a>
            <span>$5.99</span>
          </div>
          <div class="card">
            <a href="/Expensive-Item/dp/B0EXPNS123">
              <img src="https://m.media-amazon.com/images/I/3.jpg" alt="Robot Vacuum" />
            </a>
            <span>$129.00</span>
          </div>
        </body></html>
        """
        jp_html = """
        <html><body>
          <div class="card">
            <a href="/Pet-Comb/dp/B0JPCOMB99/ref=zg_jp">
              <img src="https://m.media-amazon.com/images/I/jp1.jpg" alt="猫 毛取り ブラシ シリコン" />
            </a>
            <span>5つ星のうち4.5</span><span>￥2,480</span>
          </div>
        </body></html>
        """
        us_file = Path(self._tmp.name) / 'us_movers.html'
        us_file.write_text(us_html, encoding='utf-8')

        res_us = ds.fetch_amazon_movers(self.conn, category='home_cleaning', site='us', from_html=us_file)
        self.assertEqual((res_us['parsed'], res_us['inserted'], res_us['deduped']), (1, 1, 0))
        # Second import dedupes by canonical /dp/ASIN
        res_us2 = ds.fetch_amazon_movers(self.conn, category='home_cleaning', site='us', from_html=us_file)
        self.assertEqual((res_us2['inserted'], res_us2['deduped']), (0, 1))

        # Live fetch with injected stub verifies 24h cache hit & sleep delay
        calls: list[str] = []
        sleeps: list[float] = []

        def fake_fetch(url: str) -> str:
            calls.append(url)
            return jp_html if 'amazon.co.jp' in url else us_html

        r_live1 = ds.fetch_amazon_movers(
            self.conn, category='pet_supplies', site='all',
            use_cache=True, fetcher=fake_fetch, sleep_fn=sleeps.append,
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 3.0)
        self.assertEqual(r_live1['cache_hits'], 0)
        self.assertGreaterEqual(r_live1['inserted'], 1)

        # Second call hits 24h cache with zero new fetcher calls
        r_live2 = ds.fetch_amazon_movers(
            self.conn, category='pet_supplies', site='all',
            use_cache=True, fetcher=fake_fetch, sleep_fn=sleeps.append,
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(r_live2['cache_hits'], 2)

        # CAPTCHA HTML raises AmazonDiscoveryError
        with self.assertRaises(ds.AmazonDiscoveryError):
            ds.parse_amazon_movers_html('<html>Robot Check validateCaptcha</html>', site='us', category_bucket='home_cleaning')

    def test_p0_p1_url_dedupe_review_preserve_and_reverse_meta(self) -> None:
        from sku_screener import server

        # www. and m. Shopee URLs canonicalize to the same dedupe_key
        k1 = dp.make_dedupe_key('shopee_my_list', 'https://www.shopee.com.my/Brush-i.101.202?sp_atk=1', 'Brush')
        k2 = dp.make_dedupe_key('shopee_my_list', 'https://m.shopee.com.my/product/101/202/', 'Brush')
        self.assertEqual(k1, k2)
        tk1 = dp.make_dedupe_key('tiktok_my_video', 'https://www.tiktok.com/@u/video/987654321?is_from_webapp=1', 'T')
        tk2 = dp.make_dedupe_key('tiktok_my_video', 'https://m.tiktok.com/v/987654321', 'T')
        self.assertEqual(tk1, tk2)

        cid, _ = db.upsert_discovery_candidate(self.conn, {
            'dedupe_key': k1, 'source_type': 'shopee_my_list', 'category_bucket': 'home_cleaning',
            'source_url': 'https://shopee.com.my/product/101/202', 'title': 'Silicone Brush',
            'thumbnail_url': 'https://cf.shopee.com.my/good.jpg',
            'observed_price_local': 35.0, 'observed_currency': 'MYR',
        })
        dp.filter_pending_candidates(self.conn)
        # Re-ingest list must preserve reverse_cost_meta
        db.upsert_discovery_candidate(self.conn, {
            'dedupe_key': k1, 'source_type': 'shopee_my_list', 'category_bucket': 'home_cleaning',
            'title': 'Silicone Brush', 'raw_payload_json': {'refreshed': True},
        })
        cand = db.get_discovery_candidate(self.conn, cid)
        self.assertIn('reverse_cost_meta', json.loads(cand['raw_payload_json']))
        # Review ingest with preserve_existing_listing=True must not overwrite price or thumbnail
        db.upsert_discovery_candidate(self.conn, {
            'dedupe_key': k2, 'source_type': 'shopee_my_list', 'category_bucket': 'home_cleaning',
            'title': 'Wrong Title', 'thumbnail_url': 'https://cf.shopee.com.my/logo.png',
            'observed_price_local': 2.5, 'observed_currency': 'MYR',
        }, preserve_existing_listing=True)
        cand2 = db.get_discovery_candidate(self.conn, cid)
        self.assertEqual(cand2['observed_price_local'], 35.0)
        self.assertEqual(cand2['thumbnail_url'], 'https://cf.shopee.com.my/good.jpg')

        # Server reviews mode rejects non-PDP URL and 0-review payload with 400
        with self.assertRaises(server.BrowserIngestError):
            server._handle_discovery_ingest(self.conn, {
                'mode': 'reviews', 'category_bucket': 'home_cleaning', 'source_type': 'shopee_my_list',
                'product': {'source_url': 'https://shopee.com.my/search?keyword=brush', 'title': 'Search'},
                'reviews': [{'star_rating': 2, 'review_text': 'Broken handle'}],
            })
        with self.assertRaises(server.BrowserIngestError):
            server._handle_discovery_ingest(self.conn, {
                'mode': 'reviews', 'category_bucket': 'home_cleaning', 'source_type': 'shopee_my_list',
                'product': {'source_url': 'https://shopee.com.my/product/101/202', 'title': 'Brush'},
                'reviews': [],
            })

    def test_p1_risk_exemptions_jp_and_state_machine_guards(self) -> None:
        self.assertEqual(dp.detect_discovery_risks('Silicone Window Glass Squeegee', 'home_cleaning'), (False, None))
        self.assertEqual(dp.detect_discovery_risks('Pet Hair Remover for Sofa', 'pet_supplies'), (False, None))
        self.assertTrue(dp.detect_discovery_risks('Borosilicate Glass Water Bottle', 'home_cleaning')[0])
        self.assertTrue(dp.detect_discovery_risks('リチウム電池 掃除ブラシ', 'home_cleaning')[0])

        # manual_1688 CNY routes to hypothetical passed (not MYR bundle_only)
        self.assertEqual(dp.route_candidate_price('manual_1688', 12.0, 'CNY'), ('passed', 'manual_1688_cny_hypothetical'))

        # State machine: rescan preserves shortlisted; save-eval accepts title/max_bundle_cost_cny aliases & blocks rejected/pending
        cid_ok, _ = db.upsert_discovery_candidate(self.conn, {
            'dedupe_key': 'shopee_my_list|sm1', 'source_type': 'shopee_my_list', 'category_bucket': 'home_cleaning',
            'title': 'Silicone Window Glass Squeegee', 'observed_price_local': 38.0, 'observed_currency': 'MYR',
        })
        cid_pending, _ = db.upsert_discovery_candidate(self.conn, {
            'dedupe_key': 'shopee_my_list|sm2', 'source_type': 'shopee_my_list', 'category_bucket': 'home_cleaning',
            'title': 'Unfiltered Brush', 'observed_price_local': 38.0, 'observed_currency': 'MYR',
        })
        # Filter only cid_ok via direct update then verify pending blocked
        dp.filter_pending_candidates(self.conn)
        db.update_discovery_filter(self.conn, cid_pending, hard_filter_status='pending', hard_filter_reason=None,
                                   max_cost_cny_60g=None, max_cost_cny_100g=None, max_cost_cny_150g=None, status='new')
        with self.assertRaises(ValueError):
            dp.save_discovery_evaluations(self.conn, [{
                'candidate_id': cid_pending, 'is_hypothesis': True,
                'rubric_scores': {'visual_contrast': 20, 'desk_shootability': 18, 'perceived_value': 20, 'info_gap': 12, 'fulfillment_fit': 12},
                'total_score': 82, 'verdict': 'top_pick', 'upgrade_proposals': [],
            }])
        dp.save_discovery_evaluations(self.conn, [{
            'candidate_id': cid_ok, 'is_hypothesis': True,
            'rubric_scores': {'visual_contrast': 20, 'desk_shootability': 18, 'perceived_value': 20, 'info_gap': 12, 'fulfillment_fit': 12},
            'total_score': 82, 'verdict': 'top_pick',
            'upgrade_proposals': [{'title': '双面硅胶刮水+挂钩套装', 'assumed_weight_g': 95, 'target_price_myr': 36.0, 'max_bundle_cost_cny': 11.2}],
            'sourcing_1688_queries': ['硅胶 刮水器'], 'tiktok_hook_idea': '一刮即净',
        }])
        dp.filter_pending_candidates(self.conn, rescan=True)
        self.assertEqual(db.get_discovery_candidate(self.conn, cid_ok)['status'], 'shortlisted')
        _, md = dp.generate_discovery_brief(self.conn, top=5)
        self.assertIn('双面硅胶刮水+挂钩套装', md)
        self.assertNotIn('¥None', md)
        dp.promote_discovery_candidate(self.conn, cid_ok)
        _, md_after = dp.generate_discovery_brief(self.conn, top=5)
        self.assertNotIn(f'[ID:{cid_ok}]', md_after)

    def test_p0_amazon_html5_void_img_card_scope_jp_rating_and_cli(self) -> None:
        from sku_screener import __main__ as cli_main

        us_real = """
        <html><body>
          <div class="nav-carousel"><a href="/dp/B0NAV00001">Nav Item</a><span>$25.00</span></div>
          <div id="gridItemRoot" class="a-column">
            <span class="zg-bdg-text">#1</span><span>+240%</span>
            <a href="/dp/B0REAL0001"><img src="https://m.media-amazon.com/images/I/real1.jpg" alt="Silicone Squeegee"></a>
            <a href="/dp/B0REAL0001">Silicone Window Squeegee</a>
            <script>var bad = "$99.99";</script>
            <span>Save $5.00</span><span>$</span><span>18</span><span>.</span><span>99</span>
            <span>4.7 out of 5 stars</span>
          </div>
        </body></html>
        """
        parsed_us = ds.parse_amazon_movers_html(us_real, site='us', category_bucket='home_cleaning')
        self.assertEqual(len(parsed_us), 1)
        self.assertEqual(parsed_us[0]['observed_price_local'], 18.99)
        self.assertEqual(parsed_us[0]['thumbnail_url'], 'https://m.media-amazon.com/images/I/real1.jpg')
        self.assertIn('#1', parsed_us[0]['observed_sales_hint'])
        self.assertIn('+240%', parsed_us[0]['observed_sales_hint'])

        jp_real = """
        <html><body>
          <div class="zg-grid-general-faceout" data-asin="B0JPREAL01">
            <a href="/dp/B0JPREAL01"><img src="https://m.media-amazon.com/images/I/jp.jpg" alt="ペット ブラシ"></a>
            <span>5つ星のうち4.5</span><span>￥2,180</span>
          </div>
        </body></html>
        """
        parsed_jp = ds.parse_amazon_movers_html(jp_real, site='jp', category_bucket='pet_supplies')
        self.assertEqual(len(parsed_jp), 1)
        self.assertEqual(parsed_jp[0]['rating_score'], 4.5)

        # Entity-encoded CAPTCHA detected & 0-item live response is NOT cached
        self.assertTrue(ds.detect_amazon_captcha("Sorry, we just need to make sure you&#39;re not a robot"))
        r_empty = ds.fetch_amazon_movers(
            self.conn, category='home_cleaning', site='us',
            use_cache=True, fetcher=lambda _u: '<html><body>empty stub</body></html>', sleep_fn=lambda _s: None,
        )
        self.assertEqual(r_empty['parsed'], 0)
        cache_dir = Path(self._tmp.name) / 'cache' / 'discovery'
        self.assertFalse(cache_dir.exists() and any(cache_dir.glob('*.html')))

        # CLI --from-html with CAPTCHA returns exit code 1 cleanly (no unhandled exception)
        cap_file = Path(self._tmp.name) / 'captcha.html'
        cap_file.write_text('<html>Robot Check</html>', encoding='utf-8')
        rc = cli_main.main(['discovery-fetch-amazon', '--site', 'us', '--category', 'home_cleaning', '--from-html', str(cap_file), '--refresh'])
        self.assertEqual(rc, 1)

    def test_v12_niche_quant_scoring_batch_ingest_and_v2_rubric(self) -> None:
        from datetime import date
        from sku_screener import __main__ as cli_main

        # 1. Sales & keyword/shop parsers
        self.assertEqual(dp.parse_sales_count_est('已售出571'), 571)
        self.assertEqual(dp.parse_sales_count_est('已售 1.2万'), 12000)
        self.assertEqual(dp.parse_sales_count_est('10rb+ terjual'), 10000)
        self.assertEqual(dp.parse_sales_count_est('1,2rb terjual'), 1200)
        self.assertEqual(dp.parse_sales_count_est('33.5K views'), 33500)
        self.assertEqual(dp.extract_shop_id('shopee_my_list', 'https://shopee.com.my/Brush-i.999.888'), 'shopee:999')
        self.assertEqual(dp.extract_search_keyword('https://shopee.com.my/search?keyword=Silicone+Brush&minPrice=25'), 'silicone brush')

        # 2. Batch JSON ingest (1 healthy passing niche + 1 pseudo-demand rejected niche)
        batch_payload = {
            'mode': 'batch',
            'batches': [
                {
                    'mode': 'list', 'category_bucket': 'home_cleaning', 'source_type': 'shopee_my_list',
                    'page_url': 'https://shopee.com.my/search?keyword=silicone+splash+guard',
                    'items': [
                        {'source_url': f'https://shopee.com.my/Guard-i.{100+i}.{200+i}', 'title': f'Silicone Splash Guard {i}',
                         'observed_price_local': 32.0 + i, 'observed_currency': 'MYR',
                         'observed_sales_hint': f'已售出{120 + i*100}', 'is_local_seller_hint': 0 if i < 3 else 1}
                        for i in range(6)
                    ],
                },
                {
                    'mode': 'list', 'category_bucket': 'pet_supplies', 'source_type': 'shopee_my_list',
                    'page_url': 'https://shopee.com.my/search?keyword=dead+niche+comb',
                    'items': [
                        {'source_url': f'https://shopee.com.my/Comb-i.{500+i}.{600+i}', 'title': f'Pet Comb {i}',
                         'observed_price_local': 30.0, 'observed_currency': 'MYR',
                         'observed_sales_hint': f'已售出{5 + i}', 'is_local_seller_hint': 1}
                        for i in range(4)
                    ],
                },
            ],
        }
        batch_file = Path(self._tmp.name) / 'batch.json'
        batch_file.write_text(json.dumps(batch_payload, ensure_ascii=False), encoding='utf-8')
        ing = dp.ingest_discovery_payload(self.conn, batch_payload)
        self.assertEqual(ing['inserted'], 10)
        self.assertEqual(cli_main.main(['discovery-ingest-json', '--file', str(batch_file)]), 0)

        dp.filter_pending_candidates(self.conn)
        rep = dp.compute_niche_report(self.conn, min_samples=3, today=date(2026, 12, 12))
        by_kw = {r['search_keyword']: r for r in rep}
        self.assertEqual(by_kw['silicone splash guard']['verdict'], 'pass_needs_reviews')
        self.assertEqual(by_kw['silicone splash guard']['active_shops_ge50'], 6)
        self.assertGreaterEqual(by_kw['silicone splash guard']['market_score_50'], 32)
        self.assertGreaterEqual(len(by_kw['silicone splash guard']['top_pdp_targets']), 3)
        self.assertEqual(by_kw['dead niche comb']['verdict'], 'reject')
        self.assertIn('pseudo_demand_low_sales', by_kw['dead niche comb']['vetoes'])

        # 3. v2 65/35 rubric validation & demand_velocity veto
        cid = by_kw['silicone splash guard']['top_pdp_targets'][0]['candidate_id']
        with self.assertRaises(ValueError):
            dp.save_discovery_evaluations(self.conn, [{
                'candidate_id': cid, 'is_hypothesis': True,
                'rubric_scores': {'demand_velocity': 8, 'competition_pricing': 18, 'pain_point_density': 12, 'visual_desk_shoot': 18, 'fulfillment_margin': 14},
                'total_score': 70, 'verdict': 'watch', 'upgrade_proposals': [],
            }])
        res_ev = dp.save_discovery_evaluations(self.conn, [{
            'candidate_id': cid, 'is_hypothesis': True,
            'rubric_scores': {'demand_velocity': 24, 'competition_pricing': 17, 'pain_point_density': 12, 'visual_desk_shoot': 17, 'fulfillment_margin': 12},
            'total_score': 82, 'verdict': 'top_pick',
            'upgrade_proposals': [{'proposal': '加高硅胶防溅垫+缝隙刷', 'assumed_weight_g': 130, 'target_price_myr': 36.0, 'max_cost_cny': 18.0}],
            'sourcing_1688_queries': ['加高 硅胶 水槽防溅垫'], 'tiktok_hook_idea': '3秒泼水测试',
        }])
        self.assertEqual(res_ev['top_pick'], 1)
        self.assertEqual(cli_main.main(['discovery-niche-report', '--json']), 0)

    def test_v3_anti_drift_csv_apify_and_purge(self) -> None:
        from unittest.mock import patch
        from sku_screener import __main__ as cli_main
        from sku_screener.collectors import apify_client

        # 1. Sales parsing supports 每月售出 + 千 + Sold/Month
        self.assertEqual(dp.parse_sales_count_est('每月售出5千+件'), 5000)
        self.assertEqual(dp.parse_sales_count_est('每月售出484件'), 484)
        self.assertEqual(dp.parse_sales_count_est('196 Sold/Month'), 196)

        # 2. Anti-drift risk filters block motorized, long-pole, and off-category pollution
        for title, expect_codes in [
            ('9-in-1 Electric Spin Scrubber Cordless Cleaning Brush', ('discovery_electric_motorized_tool', '带电商品')),
            ('2-In-1 Portable Pet Dryer Cat Comb Blower', ('discovery_electric_motorized_tool', '带电或无线设备')),
            ('135cm Long Handle Floor Scrub Brush Extendable Pole', ('discovery_oversize_long_pole',)),
            ('[NO.1] SKINTIFIC PDRN VitaBright Jelly Pad Niacinamide', ('discovery_off_category_pollution',)),
        ]:
            blocked, reason = dp.detect_discovery_risks(title, 'home_cleaning')
            self.assertTrue(blocked, msg=title)
            self.assertIn(str(reason), expect_codes)
        # Non-electric manual brush remains allowed
        ok_blocked, _ = dp.detect_discovery_risks('Non-electric Silicone Sink Splash Guard Mat', 'home_cleaning')
        self.assertFalse(ok_blocked)

        # 3. Niche report excludes risk/drift-filtered items & vetoes polluted niche
        drift_payload = {
            'mode': 'list', 'category_bucket': 'home_cleaning', 'source_type': 'shopee_sg_list',
            'search_keyword': 'crevice brush drift',
            'items': [
                {'source_url': f'https://shopee.sg/Spin-i.{700+i}.{800+i}',
                 'title': f'9-in-1 Electric Spin Scrubber Cordless Brush {i}',
                 'observed_price_local': 22.0, 'observed_currency': 'SGD',
                 'observed_sales_hint': '150 Sold/Month', 'is_local_seller_hint': 1}
                for i in range(4)
            ],
        }
        dp.ingest_discovery_payload(self.conn, drift_payload)
        dp.filter_pending_candidates(self.conn)
        rep = dp.compute_niche_report(self.conn, min_samples=3)
        by_kw = {r['search_keyword']: r for r in rep}
        self.assertEqual(by_kw['crevice brush drift']['verdict'], 'reject')
        self.assertIn('category_drift_or_risk_filtered', by_kw['crevice brush drift']['vetoes'])
        self.assertEqual(by_kw['crevice brush drift']['eligible_count'], 0)

        # 4. CSV import supports Chinese headers and isolates to discovery_candidates
        csv_path = Path(self._tmp.name) / 'third_party.csv'
        csv_path.write_text(
            '商品标题,商品链接,售价,币种,月销,发货地\n'
            '硅胶水槽防溅垫斜坡款,https://shopee.com.my/Mat-i.901.902,32.5,MYR,每月售出320件,中国大陆\n'
            '硅胶水槽挡水条吸盘款,https://shopee.com.my/Strip-i.903.904,35.0,MYR,每月售出180件,雪兰莪\n',
            encoding='utf-8-sig',
        )
        csv_res = dp.import_discovery_csv(
            self.conn, csv_path, category_bucket='home_cleaning',
            source_type='shopee_my_list', search_keyword='csv sink guard',
        )
        self.assertEqual(csv_res['inserted'], 2)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM skus').fetchone()[0], 0)

        # 5. Cloud Apify discovery: dry-run 0 spend, live fetch caches 7d, never touches skus
        dry = dp.fetch_discovery_apify(
            self.conn, market='MY', platform='shopee', keyword='silicone mat',
            category_bucket='home_cleaning', limit=10, dry_run=True,
        )
        self.assertTrue(dry['dry_run'])
        self.assertFalse(dry['cache_hit'])
        self.assertEqual(dry['used_usd'], 0.0)

        fake_raw = [{
            'item_id': '88001', 'name': 'Silicone Sink Splash Mat Slope',
            'url': 'https://shopee.com.my/Silicone-Mat-i.880.88001',
            'price': 34.5, 'currency': 'MYR', 'country': 'MY', 'monthly_sales': 260,
        }]
        with patch.object(apify_client, '_get_token', return_value='apify_api_testtoken123456'), \
             patch.object(apify_client, '_fetch_items', return_value=fake_raw) as m_fetch:
            live = dp.fetch_discovery_apify(
                self.conn, market='MY', platform='shopee', keyword='silicone mat',
                category_bucket='home_cleaning', limit=10, dry_run=False,
            )
            self.assertFalse(live['cache_hit'])
            self.assertEqual(live['inserted'], 1)
            self.assertEqual(m_fetch.call_count, 1)
            # Second call hits 7-day cache with zero extra Actor calls
            cached = dp.fetch_discovery_apify(
                self.conn, market='MY', platform='shopee', keyword='silicone mat',
                category_bucket='home_cleaning', limit=10, dry_run=False,
            )
            self.assertTrue(cached['cache_hit'])
            self.assertEqual(m_fetch.call_count, 1)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM skus').fetchone()[0], 0)

        # 6. Purge keyword deletes unpromoted rows and protects promoted rows
        cid_keep = csv_res['candidate_ids'][0]
        db.mark_discovery_promoted(self.conn, cid_keep, 999)
        purge = db.delete_discovery_candidates_by_keyword(
            self.conn, 'csv sink guard', source_type='shopee_my_list',
        )
        self.assertEqual(purge['deleted_candidates'], 1)
        self.assertEqual(purge['skipped_promoted'], 1)
        self.assertEqual(
            cli_main.main(['discovery-purge-keyword', '--keyword', 'crevice brush drift', '--yes']),
            0,
        )


if __name__ == '__main__':
    unittest.main()

"""Offline regression cases for grouping seller observations into research candidates."""

import csv
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

from commerce_research.study.seller_discovery import discover_seller_skus


AS_OF = '2026-11-28'
SPEC = 'plastic-clip-15mm-pack10'


def offer(shop, item, sku='1', **changes):
    product_id = f'170000000000000{item:04d}'
    return {
        'shop_id': str(shop), 'product_id': product_id, 'sku_id': sku,
        'url': f'https://shop.tiktok.com/th/pdp/{product_id}',
        'title': 'Fixture storage clip', 'spec_key': SPEC,
        'price': '100', 'currency': 'THB', 'in_stock': True, 'price_verified': True,
        'sales_count': 3, 'sales_scope': 'sku', 'sales_period': '30d',
        'evidence_ref': f'fixture:{shop}/{item}/{sku}', **changes,
    }


def snapshot(*rows, day=AS_OF):
    return {'market': 'TH', 'platform': 'tiktok', 'observed_on': day, 'rows': list(rows)}


def discover(*snapshots):
    return discover_seller_skus(snapshots, market='TH', platform='tiktok', as_of=AS_OF)


class GroupingTests(unittest.TestCase):
    def test_stores_each_contribute_one_price_and_one_recent_sale_signal(self):
        first = offer(10, 1, price='100')
        same_shop = offer(10, 2, price='130')
        second = offer(20, 3, price='80')
        result = discover(snapshot(first, same_shop, second, dict(first)), snapshot(dict(second)))
        (candidate,) = result['candidates']
        self.assertEqual(candidate['spec_key'], SPEC)
        self.assertEqual(candidate['shop_count'], 2)
        self.assertEqual(candidate['listing_count'], 3)
        self.assertEqual(candidate['active_shop_count'], 2)
        self.assertEqual(candidate['price_shop_count'], 2)
        self.assertEqual(candidate['price_median'], '90.00')
        self.assertEqual(candidate['status'], 'multi_shop_activity')

    def test_product_total_repeated_on_variants_never_becomes_sku_activity(self):
        rows = [
            offer(shop, shop, sku, sales_count=40, sales_scope='product', spec_key=spec)
            for shop in (11, 22)
            for sku, spec in [('1', SPEC), ('2', 'plastic-clip-30mm-pack10')]
        ]
        result = discover(snapshot(*rows))
        self.assertEqual(len(result['candidates']), 2)
        for candidate in result['candidates']:
            self.assertEqual(candidate['active_shop_count'], 0)
            self.assertEqual(candidate['product_signal_shop_count'], 2)
            self.assertEqual(candidate['listing_count'], 2)
            self.assertNotEqual(candidate['status'], 'multi_shop_activity')

    def test_price_range_uses_only_verified_in_stock_local_currency_skus(self):
        result = discover(snapshot(
            offer(1, 1, price='79.50'), offer(2, 2, price='5', in_stock=False),
            offer(3, 3, price='15', price_verified=False),
            offer(4, 4, price='1', currency='MYR'),
        ))
        (candidate,) = result['candidates']
        self.assertEqual(candidate['price_shop_count'], 1)
        self.assertEqual(candidate['price_min'], '79.50')
        self.assertEqual(candidate['price_max'], '79.50')
        self.assertNotEqual(candidate['status'], 'multi_shop_activity')

    def test_latest_out_of_stock_observation_supersedes_earlier_good_price(self):
        old = snapshot(offer(1, 1, price='79'), day='2026-11-24')
        latest = snapshot(offer(1, 1, price='89', in_stock=False))
        (candidate,) = discover(old, latest)['candidates']
        self.assertEqual(candidate['price_shop_count'], 0)
        self.assertIsNone(candidate['price_median'])

    def test_cumulative_counts_need_same_recent_scope_and_positive_delta(self):
        def total(shop, value, **changes):
            return offer(shop, shop, sales_period='lifetime', sales_count=value, **changes)

        early = snapshot(total(4, 1), day='2026-10-25')
        baseline = snapshot(total(1, 7), total(2, 22), total(3, 9), day='2026-11-21')
        current = snapshot(total(1, 12), total(2, 3), total(3, 9), total(4, 20), total(5, 900))
        (candidate,) = discover(early, baseline, current)['candidates']
        self.assertEqual(candidate['active_shop_count'], 1)
        self.assertNotEqual(candidate['status'], 'multi_shop_activity')

    def test_new_spec_cannot_inherit_old_specs_counter(self):
        first = snapshot(offer(3, 3, sales_period='lifetime', sales_count=10), day='2026-11-22')
        later = snapshot(offer(3, 3, sales_period='lifetime', sales_count=45, spec_key='clip-pack20'))
        for candidate in discover(first, later)['candidates']:
            self.assertEqual(candidate['active_shop_count'], 0)

    def test_unreviewed_rows_stay_traceable_outside_spec_groups(self):
        incomplete = offer(41, 42, spec_key=None)
        result = discover(snapshot(incomplete))
        self.assertEqual(result['candidates'], [])
        (unmatched,) = result['unmatched']
        self.assertEqual(unmatched['evidence_ref'], incomplete['evidence_ref'])
        self.assertTrue(unmatched['reason'])

    def test_same_tiktok_product_cannot_count_as_two_shops(self):
        result = discover(snapshot(offer(11, 1), offer(22, 1)))
        self.assertEqual(result['candidates'], [])
        self.assertEqual(len(result['unmatched']), 2)

    def test_changed_spec_drops_old_activity_and_price(self):
        old = snapshot(offer(1, 1, spec_key='old'), day='2026-11-24')
        current = snapshot(offer(1, 1, spec_key='new', sales_count=0, in_stock=False))
        (candidate,) = discover(old, current)['candidates']
        self.assertEqual(candidate['spec_key'], 'new')
        self.assertEqual(candidate['price_shop_count'], 0)

    def test_pack_size_and_unknown_pack_do_not_merge_conflicting_packs(self):
        result = discover(snapshot(offer(1, 1, pack_quantity=1), offer(2, 2, pack_quantity=2), offer(3, 3)))
        self.assertEqual(len(result['unmatched']), 1)
        self.assertEqual([c['shop_count'] for c in result['candidates']], [1, 1])

    def test_review_lead_keeps_its_evidence_and_does_not_assert_sales(self):
        rows = [offer(shop, shop, sales_count=0, buyer_problem='clip too narrow') for shop in (1, 2)]
        (candidate,) = discover(snapshot(*rows))['candidates']
        self.assertEqual(candidate['status'], 'buyer_feedback_lead')
        self.assertEqual(candidate['active_shop_count'], 0)
        self.assertEqual(candidate['buyer_problems'][0]['shop_ids'], ['1', '2'])


class DiscoveryCommandTests(unittest.TestCase):
    def test_csv_runs_through_the_command_and_exports_both_ranked_and_unmatched_rows(self):
        data_root = PROJECT.parent / 'sea-product-research-data'
        with TemporaryDirectory(dir=data_root) as directory:
            temp_root = Path(directory)
            source = temp_root / 'fixture-offers.csv'
            output = temp_root / 'results'
            rows = [offer(11, 1), offer(22, 2), offer(33, 3, spec_key='')]
            with source.open('w', encoding='utf-8-sig', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=['market', 'platform', 'observed_on', *rows[0]])
                writer.writeheader()
                for row in rows:
                    writer.writerow(dict(row, market='TH', platform='tiktok', observed_on=AS_OF))
            command = [
                sys.executable, '-B', '-X', 'utf8', str(PROJECT / 'tools' / 'opportunity_study.py'),
                'discover-skus', '--market', 'TH', '--platform', 'tiktok',
                '--input', str(source), '--as-of', AS_OF, '--out', str(output),
            ]
            env = dict(os.environ, PYTHONPATH=str(PROJECT))
            completed = subprocess.run(command, env=env, capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(completed.returncode, 0, completed.stderr)
            report = json.loads((output / 'discovery.json').read_text(encoding='utf-8-sig'))
            (candidate,) = report['candidates']
            self.assertEqual(candidate['status'], 'multi_shop_activity')
            self.assertEqual(candidate['active_shop_count'], 2)
            self.assertEqual(len(report['unmatched']), 1)
            for filename in ('candidates.csv', 'review-queue.csv'):
                with (output / filename).open(encoding='utf-8-sig', newline='') as stream:
                    self.assertGreaterEqual(len(list(csv.DictReader(stream))), 1)


if __name__ == '__main__':
    unittest.main()

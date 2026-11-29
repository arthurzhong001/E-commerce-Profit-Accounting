import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
from commerce_research.study.inquiry import _cost_amounts, inquiry_batch
from commerce_research.study.unit_economics import COST_FIELDS, evaluate_unit_economics


def recorded(value):
    return {'value': str(value), 'status': 'verified', 'evidence_ref': 'fixture'}


def scenario():
    return {'currency': 'THB', 'retail_price': recorded(100), 'fx_market_per_cny': recorded(5),
            'supplier_unit_price_cny': recorded(8), 'order_quantity': 10, 'selling_units_per_order': 2,
            'costs': {name: recorded(0) for name in COST_FIELDS}}


def calculate(s, margin='.2', profit='0'):
    return evaluate_unit_economics(s, min_margin=margin, min_profit=profit)['inquiry']


class InquiryTests(unittest.TestCase):
    def test_independent_limits_batch_freight_and_order_units(self):
        s = scenario()
        s['costs'].update(china_freight_cny=recorded(10), advertising=recorded(8), last_mile=recorded(5))
        caps = calculate(s)
        self.assertEqual(caps['landed_cap_cny']['value'], '13.40')
        self.assertEqual(caps['quoted_landed_cny'], '9.00')
        self.assertEqual(caps['acquisition_cap_per_order']['value'], '60.00')
        self.assertEqual(caps['acquisition_cap_per_order']['status'], 'documented')
        self.assertFalse(caps['quote_exceeds_ceiling'])

    def test_pre_quote_and_unknown_costs(self):
        s = scenario()
        del s['order_quantity'], s['supplier_unit_price_cny'], s['costs']['advertising']
        s['costs']['last_mile'] = None
        caps = calculate(s)
        self.assertEqual(caps['landed_cap_cny']['value'], '16.00')
        self.assertEqual(caps['landed_cap_cny']['status'], 'shared_ceiling')
        self.assertCountEqual(caps['landed_cap_cny']['unpriced_costs'], ['last_mile','advertising'])
        self.assertIsNone(caps['acquisition_cap_per_order']['value'])
        self.assertIsNone(caps['quote_exceeds_ceiling'])

    def test_target_and_strict_zero_profit_rounding(self):
        s = scenario()
        self.assertEqual(calculate(s, profit='35')['landed_cap_cny']['value'], '13.00')
        s['supplier_unit_price_cny'] = recorded(20)
        caps = calculate(s, margin=0)
        self.assertEqual(caps['landed_cap_cny']['value'], '19.99')
        self.assertTrue(caps['quote_exceeds_ceiling'])
        self.assertEqual(caps['acquisition_cap_per_order']['value'], '-0.01')

    def test_platform_component_bases_and_included_tax(self):
        s = scenario()
        s['retail_price'] = recorded(110)
        s['costs']['duties_and_tax'] = {'included_rates':['0.1']}
        s['costs']['platform_and_payment'] = {'components':[
            {'name':'commission','basis':'sale_less_tax','rate':'.12','cap_per_unit':'10'},
            {'name':'payment','basis':'explicit','base_per_unit':'120','rate':'.03'},
            {'name':'fixed','fixed_per_order':'2'}]}
        costs = _cost_amounts(s)
        self.assertEqual(costs['duties_and_tax']['value'], '10')
        self.assertEqual(costs['platform_and_payment']['value'], '14.60')
        s['costs']['duties_and_tax'] = None
        self.assertIsNone(_cost_amounts(s)['platform_and_payment']['value'])

    def test_discovery_binding_missing_spec_and_wrong_platform(self):
        with TemporaryDirectory() as directory:
            path, discovery = (Path(directory) / name for name in ('cases.json','discovery.json'))
            s = scenario()
            del s['retail_price']
            doc = {'schema_version':'sourcing-inquiry-v1','market':'TH','platform':'tiktok','fulfillment':'direct',
                   'thresholds':{'min_profit':0,'min_margin':'.2'},'cases':[{'id':'1','spec_key':'S','scenario':s}]}
            path.write_text(json.dumps(doc), encoding='utf-8')
            source = {'schema_version':'seller-discovery-v1','market':'TH','platform':'tiktok','as_of':'2026-11-28',
                      'candidates':[{'spec_key':'S','price_shop_count':3,'price_p25':'100'}]}
            discovery.write_text(json.dumps(source), encoding='utf-8')
            case = inquiry_batch(path, discovery)['cases'][0]
            self.assertEqual(case['inquiry']['landed_cap_cny']['status'], 'estimate')
            self.assertEqual(case['scenario']['retail_price']['price_shop_count'], 3)
            source['candidates'] = []
            discovery.write_text(json.dumps(source), encoding='utf-8')
            self.assertIsNone(inquiry_batch(path, discovery)['cases'][0]['inquiry']['landed_cap_cny']['value'])
            source['platform'] = 'shopee'
            discovery.write_text(json.dumps(source), encoding='utf-8')
            with self.assertRaises(ValueError):
                inquiry_batch(path, discovery)

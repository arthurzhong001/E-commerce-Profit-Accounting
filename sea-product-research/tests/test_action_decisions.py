import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from commerce_research.study.opportunity import evaluate_cases
from commerce_research.study.unit_economics import COST_FIELDS


def amount(value, status='verified'):
    return dict(value=str(value), status=status, evidence_ref='fixture', basis='该销售规格的留存单据或预算')


class ActionDecisions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.case = dict(id='offer', candidate_id='bag', retail_platform='tiktok', retail_sku_id='retail',
            supplier_sku_id='s', supplier_offer_id='12345', purchase_quantity=20, pieces_per_selling_unit=2,
            fulfillment_route='domestic_warehouse', route_evidence_ref='route quote',
            supplier_advantage=dict(status='verified', evidence_ref='fixture', observation='confirmed'),
            retail_price=amount(100), fx_market_per_cny=amount(5),
            costs={k:amount(0) for k in (*COST_FIELDS,'warehouse_handling','domestic_handoff') if k != 'china_freight_cny'},
            scenarios={k:{'basis':'fixture','retail_price':amount(v)} for k,v in
                       [('conservative',90),('base',100),('optimistic',110)]})
        self.case['costs'].update(advertising=amount(5,'estimate'), returns_allowance=amount(3,'estimate'))
        self.rows = {'bag':dict(candidate={'name':'bag','demand':[dict(market='TH',kind='local_sales',channel='tiktok_shop',
            period='30d',observation='sales',evidence_ref='fixture')]},status='research', blockers=[],
            retail_targets={'tiktok':['retail-url']})}
        self.evidence = dict(comparable=True, comparison_evidence_ref='match', blockers=[],
            retail=dict(url='retail-url',currency='THB',stock_available=True),
            supplier=dict(sku_id='s',moq=10,stock_available=True),
            quote=dict(goods_amount_cny='80',shipping_fee_cny='10',market_capture=True,evidence_ref='quote'))

    def run_batch(self):
        with patch('commerce_research.study.opportunity.case_evidence',return_value=self.evidence):
            return evaluate_cases(self.rows, 'TH', dict(market='TH',schema_version='opportunity-costs-v1',
                thresholds={'min_profit':0,'min_margin':'.20'},cases=[self.case]),self.root)

    def decision(self):
        return self.run_batch()['cases'][0]['decision']

    def test_trial_uses_conservative_price_and_bundle_cash(self):
        batch = self.run_batch()
        trial, = batch['shortlist']
        self.assertEqual(trial['scenario']['retail_price']['value'], '90')
        self.assertEqual(trial['economics']['profit_per_unit'], '37.00')
        decision = trial['decision']
        self.assertEqual(decision['trial']['inventory_cash_cny'], '90.00')
        self.assertEqual(decision['trial']['batch_variable_outlay'], '530.00')
        self.assertEqual((decision['trial']['cpa_cap'],decision['returns_cap_per_unit']), ('24.00','22.00'))

    def test_optimistic_profit_cannot_admit_losing_conservative_case(self):
        self.case['scenarios']['conservative']['retail_price'] = amount(50)
        batch = self.run_batch()
        self.assertFalse(batch['shortlist'])
        row = batch['cases'][0]
        self.assertEqual(row['decision']['status'], 'verify')
        self.assertEqual(row['scenarios']['conservative']['economics']['profit_per_unit'],'-3.00')
        self.assertEqual(row['scenarios']['optimistic']['economics']['projection'],'meets_target')

    def test_unpriced_fee_and_reference_freight(self):
        self.evidence['blockers'] = ['assigned_warehouse_freight_unverified']
        self.evidence['quote'].update(shipping_fee_cny=None,reference_shipping_fee_cny='10000')
        self.assertNotEqual(self.decision()['status'],'reject')
        self.evidence['quote'].pop('reference_shipping_fee_cny')
        d = self.decision()
        self.assertEqual(d['status'],'verify')
        self.assertEqual(len(d['blockers']),1)
        self.case['costs']['last_mile']=None
        self.evidence['quote']['goods_amount_cny']='300'
        self.assertEqual(self.decision()['status'],'reject')

    def test_single_legacy_or_missing_route_cannot_grant_trial(self):
        self.case.pop('route_evidence_ref')
        self.assertEqual(self.decision()['status'],'verify')
        self.case.pop('scenarios')
        self.assertEqual(self.decision()['status'],'pending')
        self.assertFalse(self.run_batch()['shortlist'])

    def test_budget_needs_a_basis_and_profiles_cannot_change_quantity(self):
        del self.case['costs']['advertising']['basis']
        self.assertEqual(self.decision()['status'],'verify')
        self.case['scenarios']['optimistic']['purchase_quantity']=40
        with self.assertRaises(ValueError):
            self.run_batch()

    def write_actuals(self):
        fields = ('settlement','acquisition','returns','goods_and_fulfillment')
        doc = dict(schema_version='closed-order-cohort-v1', market='TH',currency='THB',retail_platform='tiktok',
            supplier_platform='1688',fulfillment_route='domestic_warehouse', supplier_offer_id='12345',supplier_sku_id='s',
            retail_sku_id='retail',pieces_per_selling_unit=2,closed=True,evidence={k:k+'.csv' for k in fields})
        self.case['actual_orders_file']='cohort.json'
        (self.root/'cohort.json').write_text(json.dumps(doc),encoding='utf-8')
        for k, amounts in zip(fields,[(95,-5),(4,1),(0,3),(40,4)]):
            with (self.root/doc['evidence'][k]).open('w',encoding='utf-8',newline='') as out:
                w=csv.writer(out)
                w.writerow(['order_id','retail_sku_id','currency','sales','selling_units',k])
                for key, value in zip(('one','two'),amounts):
                    w.writerow([key,'retail','THB',100,1,value])

    def test_reconciled_cohort_and_order_scope(self):
        self.write_actuals()
        d=self.decision()
        self.assertEqual(d['status'],'proven')
        self.assertEqual(d['actual']['profit'],'38.00')
        self.assertFalse(d['actual']['meets_target'])
        self.assertFalse(self.run_batch()['shortlist'])
        path=self.root/'returns.csv'
        original=path.read_text(encoding='utf-8')
        for altered in [original.replace('one,','two,'), original.replace('THB','CNY'), original.split('two,')[0]]:
            path.write_text(altered,encoding='utf-8')
            with self.assertRaises(ValueError):
                self.decision()

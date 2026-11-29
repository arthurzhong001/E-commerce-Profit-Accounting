import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from datetime import datetime, timezone
from types import SimpleNamespace

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
from commerce_research.study.opportunity import evaluate_cases, prepare_config, screen
from commerce_research.study.opportunity_evidence import extract_evidence
from commerce_research.study.engine import Study
from commerce_research.study.purchase_units import purchase_units
from commerce_research.study.unit_economics import COST_FIELDS
from commerce_research.study.purchase_preview import save_purchase_preview
from commerce_research.study.yiwugo_evidence import read_yiwugo
from commerce_research.study.rules import digest


def amount(value):
    return dict(value=str(value), status='verified', evidence_ref='fixture')


class SupplierQuotesTests(unittest.TestCase):
    def test_descriptive_quote_keeps_ordinary_price_and_reference_freight(self):
        from commerce_research.study import quote_confirmation as qc

        destination = dict(province='广东省', city='东莞市', district='洪梅镇')
        row = dict(offer_id='12345', quantity=10, confirmed_option_name='三层紫色',
                   evidence_path='evidence/quote.json', confirmation_evidence_path='evidence/confirm.json')
        raw = dict(offer_id='12345', quantity=10, option_name='紫色', unit_price_cny='16', shipping_fee_cny='0')
        confirmation = dict(row, observed_option_name='紫色', destination=destination,
                            option_confirmation=True, destination_confirmation=True, repeat_shipping_confirmed=True)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'evidence').mkdir()
            for name, data in [('state.json', dict(schema_version='product-study-state-v1', suppliers={}, products={}, tasks=[])),
                               ('confirmed-purchase-costs.json', dict(schema_version=qc.COST_SCHEMA, quotes=[row])),
                               (row['confirmation_evidence_path'], confirmation)]:
                (root/name).write_text(json.dumps(data), encoding='utf-8')
            with patch.object(qc, '_check_existing_rows'), patch.object(qc, '_source_capture',
                    return_value=(root/row['evidence_path'], {}, {'captured_at':'2026-11-23'}, raw)):
                result = extract_evidence(root, retail_platform=None, retail_sku_id=None, offer_id='12345',
                    supplier_sku_id=None, quantity=10, warehouse=destination, option_name='三层紫色')
            quote = result['quote']
            self.assertEqual((quote['goods_amount_cny'],quote['reference_shipping_fee_cny']), ('160','0'))
            self.assertIsNone(quote['shipping_fee_cny'])
            self.assertIn('bound_goods_quote_unverified', result['blockers'])

    def test_yiwu_replay_binds_quantity_region_and_original(self):
        product = 'https://www.yiwugo.com/product/detail/984173327.html'
        warehouse = dict(province='广东省',city='东莞市',district='洪梅镇',assignment_verified=False)
        config = dict(market='TH',purchase_targets=[product],warehouse=warehouse)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'evidence').mkdir()
            (root/'config.json').write_text(json.dumps(config),encoding='utf-8')
            study = SimpleNamespace(config=config,root=root,state={'config_sha256':digest(config)},
                                    save=lambda:None, public_status=lambda:{})
            row = dict(platform='yiwugo', product_url=product, product_id='984173327', option_name='蓝',
                       source_type='authorized_order_preview', observation_type='checkout_order_preview',
                       quantity=20,summary_quantity=20, confirmed_snapshot=True, only_selected_sku_nonzero=True,
                       destination=warehouse, destination_selection_verified=True, unit_price_cny='4.00',
                       goods_amount_cny='80.00',shipping_fee_cny='10.00',total_amount_cny='90.00',
                       summary_text='共20件商品 商品合计：¥80.00 运费合计：¥10.00 实付：¥90.00')
            save_purchase_preview(study,dict(schema_version='normal-browser-capture-v1', status='ok',quote=row,
                  url='https://www.yiwugo.com/neworder/immediateOrderConfirm.html',captured_at=datetime.now(timezone.utc).isoformat()))
            (root/'state.json').write_text(json.dumps(study.state), encoding='utf-8')
            def load(q=20, dest=warehouse):
                return read_yiwugo(root,'TH',dest,'984173327',None,'蓝',q)
            _, quote, blockers = load()
            self.assertEqual(quote['reference_shipping_fee_cny'],'10.00')
            self.assertEqual(quote['goods_amount_cny'],'80.00')
            self.assertIn('assigned_warehouse_freight_unverified',blockers)
            with self.assertRaises(ValueError):
                load(10)
            _, other, _ = load(dest=dict(warehouse,city='深圳市'))
            self.assertNotIn('reference_shipping_fee_cny',other)
            Path(quote['evidence_ref']).write_text('{}',encoding='utf-8')
            with self.assertRaises(ValueError):
                load()

    def test_purchase_only_study_uses_current_targets(self):
        url = 'https://www.yiwugo.com/product/detail/984173327.html'
        base = json.loads((PROJECT / 'examples/rack-th-top10.json').read_text(encoding='utf-8'))
        base['purchase_targets'] = ['https://www.yiwugo.com/product/detail/926387648.html']
        candidate = dict(id='tape', name='Tape', buyer_problem='cut tape', target_spec='blue single',
                         supply_edge='cost', quote_quantities=[10], comparison_fields={'width':'width'},
                         purchase_targets=[url])
        row = screen(dict(schema_version='opportunity-v1',market='TH',candidates=[candidate]))['tape']
        config = prepare_config(base, 'TH', row)
        self.assertEqual(config['purchase_targets'], [url])
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'base.json'
            path.write_text(json.dumps(config),encoding='utf-8')
            study = Study(path,Path(tmp) / 'batch')
            self.assertFalse(study.state['tasks'])
            self.assertEqual(study.acceptance()['requested_ranked_products'], 0)
            self.assertEqual(study.acceptance()['purchase_targets']['requested'], 1)

    def evaluate(self, **changes):
        case = dict(id='q', candidate_id='tape', purchase_quantity=20, pieces_per_selling_unit=2,
                    selling_units_per_order=2, retail_platform='tiktok', retail_sku_id='r', supplier_sku_id='s',
                    supplier_offer_id='12345', retail_price=amount(100), fx_market_per_cny=amount(5),
                    fulfillment_route='domestic_warehouse',
                    costs={k:amount(0) for k in COST_FIELDS if k not in ('china_freight_cny','international_freight')},
                    parcel_costs=dict(international_freight=amount(10),warehouse_handling=amount(4),domestic_handoff=amount(2)))
        case.update(changes)
        rows = {'tape':dict(candidate={'name':'tape'},status='research',blockers=[],retail_targets={})}
        evidence = dict(blockers=[], supplier=dict(moq=12,stock_available=True,available_quantity=19),
                        quote=dict(goods_amount_cny='80',shipping_fee_cny='10',market_capture=True,evidence_ref='fixture'))
        with patch('commerce_research.study.opportunity.case_evidence',return_value=evidence):
            return evaluate_cases(rows,'TH', dict(schema_version='opportunity-costs-v1',market='TH',
                thresholds={'min_profit':0,'min_margin':'.2'},cases=[case]),Path('.'))['cases'][0]

    def test_goods_freight_and_processing_use_separate_denominators(self):
        result = self.evaluate()
        s = result['scenario']
        self.assertEqual((s['purchase_quantity'], s['order_quantity'], s['moq']), (20,10,6))
        costs = result['economics']['costs_per_unit']
        self.assertEqual({k:costs[k] for k in ('goods','china_freight','international_freight','warehouse_handling','domestic_handoff')},
                         {'goods':'40.00','china_freight':'5.00','international_freight':'5.00','warehouse_handling':'2.00','domestic_handoff':'1.00'})
        self.assertEqual(result['economics']['inquiry']['quoted_landed_cny'],'9.00')
        self.assertIn('已观察到的库存低于拟采购数量',result['blockers'])

    def test_warehouse_unknown_cost_stays_in_shared_budget(self):
        for route in ('domestic_warehouse', 'supplier_dispatch'):
            with self.subTest(route=route):
                result = self.evaluate(parcel_costs={}, fulfillment_route=route)
                self.assertIn('domestic_handoff',result['economics']['inquiry']['landed_cap_cny']['unpriced_costs'])
                self.assertNotEqual(result['status'],'ready')

    def test_remainder_is_reported_and_conflicting_sets_are_rejected(self):
        units = purchase_units(dict(purchase_quantity=21, pieces_per_selling_unit=2))
        self.assertEqual((units['order_quantity'],units['leftover_pieces']), (10,1))
        with self.assertRaises(ValueError):
            purchase_units(dict(purchase_quantity=20,pieces_per_selling_unit=2,order_quantity=20))

    def test_no_duplicate_parcel_and_selling_costs(self):
        with self.assertRaises(ValueError):
            self.evaluate(costs={'international_freight':amount(5)})

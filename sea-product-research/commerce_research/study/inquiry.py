"""Prepare pre-sourcing limits from explicit seller-side costs and conservative retail observations."""
from decimal import Decimal, localcontext
from pathlib import Path

from .opportunity import CURRENCIES, has_text, read_json
from .unit_economics import COST_FIELDS, WAREHOUSE_COSTS, _decimal, _quantity, evaluate_unit_economics
from .purchase_units import purchase_units, per_unit_costs


def number(value):
    parsed = _decimal(value)
    if parsed is None or parsed < 0 or parsed.adjusted() > 15:
        raise ValueError(f'金额或费率须为有限非负数：{value!r}')
    return parsed


def _cost_amounts(scenario):
    costs = dict(scenario.get('costs') or {})
    unknown = set(costs) - set(COST_FIELDS) - set(WAREHOUSE_COSTS)
    if unknown:
        raise ValueError(f'未识别的成本字段：{sorted(unknown)}')
    for key, record in costs.items():
        if record is not None and not isinstance(record, dict):
            raise ValueError(f'{key} 请填写带 value 和来源的金额对象，未知时留 null')
        if record and record.get('value') is not None:
            number(record['value'])
    sale_record = scenario.get('retail_price') or {}
    sale = number(sale_record['value']) if sale_record.get('value') is not None else None
    units = _quantity(scenario.get('selling_units_per_order', 1))
    if units is None:
        raise ValueError('selling_units_per_order 需要正整数')
    tax = costs.get('duties_and_tax') or {}
    if 'included_rates' in tax:
        rates = tax['included_rates']
        if 'value' in tax or not isinstance(rates, list) or not rates:
            raise ValueError('含税反推需要单独提供非空 included_rates')
        factor = Decimal(1)
        for rate in rates:
            factor *= 1 + number(rate)
        tax = dict(tax, value=str(sale - sale / factor) if sale is not None else None)
        costs['duties_and_tax'] = tax
    fees = costs.get('platform_and_payment') or {}
    if 'components' in fees:
        parts = fees['components']
        if 'value' in fees or not isinstance(parts, list) or not parts:
            raise ValueError('分项平台费需要单独提供非空 components')
        total = Decimal(0)
        complete = True
        for part in parts:
            if not isinstance(part, dict) or not has_text(part.get('name')):
                raise ValueError('每项平台费用需要名称')
            if 'fixed_per_order' in part:
                if set(part) != {'fixed_per_order', 'name'}:
                    raise ValueError('固定每单费用与比例费用须分行')
                total += number(part['fixed_per_order']) / units
                continue
            if set(part) - {'name', 'rate', 'basis', 'base_per_unit', 'cap_per_unit'}:
                raise ValueError(f'比例费用包含未识别字段：{part["name"]}')
            basis = part['basis']
            if basis != 'explicit' and 'base_per_unit' in part:
                raise ValueError('自定义费用基数须明确指定 explicit')
            if basis == 'sale_less_tax':
                amount = sale - number(tax['value']) if sale is not None and tax.get('value') is not None else None
            elif basis == 'sale':
                amount = sale
            elif basis == 'explicit':
                amount = number(part['base_per_unit'])
            else:
                raise ValueError(f'未识别的费用基数：{basis}')
            rate = number(part['rate'])
            cap = number(part['cap_per_unit']) if 'cap_per_unit' in part else None
            if amount is None:
                complete = False
            elif amount < 0:
                raise ValueError('扣税基数为负，请核对含税价与税额')
            else:
                charge = amount * rate
                total += min(charge, cap) if cap is not None else charge
        costs['platform_and_payment'] = dict(fees, value=str(total) if complete else None)
    return costs


def inquiry_batch(path, discovery_path=None):
    document = read_json(path)
    market, platform = document['market'], document['platform']
    if (document.get('schema_version') != 'sourcing-inquiry-v1' or market not in CURRENCIES
            or platform not in ('shopee', 'tiktok') or not has_text(document.get('fulfillment'))):
        raise ValueError('需要同一市场、平台和履约模式的 sourcing-inquiry-v1 文件')
    observed = {}
    if discovery_path:
        discovery = read_json(discovery_path)
        if (discovery.get('schema_version'), discovery.get('market'), discovery.get('platform')) != (
                'seller-discovery-v1', market, platform):
            raise ValueError('发现报告的市场或平台不匹配')
        observed = {row['spec_key']: row for row in discovery['candidates']}
    results, ids = [], set()
    for case in document['cases']:
        if not has_text(case.get('id')) or case['id'] in ids or not has_text(case.get('spec_key')):
            raise ValueError('每个情景需要唯一 id 和具体销售规格 spec_key')
        ids.add(case['id'])
        scenario = dict(case['scenario'])
        if scenario.get('currency', CURRENCIES[market]) != CURRENCIES[market]:
            raise ValueError('售价币种与市场不一致')
        scenario['currency'] = CURRENCIES[market]
        if (scenario.get('purchase_quantity') is not None or 'supplier_piece_price_cny' in scenario
                or (scenario.get('order_quantity') is not None and 'pieces_per_selling_unit' in scenario)):
            units = purchase_units(scenario)
            scenario.update(units)
            piece_price = scenario.get('supplier_piece_price_cny')
            if piece_price is not None:
                if scenario.get('supplier_unit_price_cny') is not None:
                    raise ValueError('供货件价和销售套价只能选择一种')
                if piece_price.get('value') is not None:
                    amount = number(piece_price['value']) * units['purchase_quantity'] / units['order_quantity']
                    scenario['supplier_unit_price_cny'] = dict(piece_price, value=str(amount))
        if 'retail_price' not in scenario and discovery_path:
            group = observed.get(case['spec_key']) or {}
            scenario['retail_price'] = {'value':group.get('price_p25'), 'status':'estimate',
                'evidence_ref':str(Path(discovery_path).resolve()), 'basis':'同规格可购价 P25',
                'price_shop_count':group.get('price_shop_count', 0), 'as_of':discovery['as_of']}
        with localcontext() as context:
            context.prec = 38
            scenario['costs'] = per_unit_costs(scenario.get('costs', {}), scenario.get('parcel_costs', {}),
                                               scenario.get('selling_units_per_order', 1), scenario.get('fulfillment_route'))
            scenario['costs'] = _cost_amounts(scenario)
            economics = evaluate_unit_economics(scenario, **document['thresholds'])
        results.append({'id':case['id'], 'spec_key':case['spec_key'], 'scenario':scenario,
                        'inquiry':economics['inquiry'], 'blockers':economics['blockers']})
    return {'market':market, 'platform':platform, 'fulfillment':document['fulfillment'],
            'source_file':str(Path(path).resolve()), 'thresholds':document['thresholds'], 'cases':results}

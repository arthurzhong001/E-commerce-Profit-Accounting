"""Translate quote-bound scenarios and closed-order records into sourcing decisions."""
import csv
from decimal import Decimal

from .inquiry import _cost_amounts
from .opportunity import has_text, read_json
from .unit_economics import COST_FIELDS, WAREHOUSE_COSTS, _decimal, _display, evaluate_unit_economics


PROFILES = ('conservative', 'base', 'optimistic')
LABELS = {'reject': '淘汰', 'verify': '优先补证', 'trial': '可小批试卖',
          'proven': '实单验证盈利', 'pending': '资料不足，待分级'}
BUDGETS = {'advertising', 'returns_allowance'}
QUESTIONS = {
    'assigned_warehouse_freight_unverified': '确认该采购量到指定仓的整批运费',
    'costs.china_freight_cny': '确认该采购量到指定仓的整批运费',
    'costs.advertising': '取得每成交单获客预算及依据', 'costs.returns_allowance': '取得每销售套售后损失预算及依据',
    'costs.packaging': '核实每套包材费用', 'costs.last_mile': '核实卖家承担的尾程净额',
    'costs.international_freight': '核实实际包裹的跨境运费', 'retail_price': '核实常态可实现售价',
    'fx_market_per_cny': '核实结算汇率', 'costs.duties_and_tax': '核实该商品税费',
    'costs.platform_and_payment': '核实账户费率及支付费用',
    'costs.domestic_handoff': '核实交仓费', 'costs.warehouse_handling': '核实仓内贴单处理费',
}


def reconcile(path, case, market, scenario, thresholds):
    doc = read_json(path)
    identity = {'market': market, 'retail_platform': case['retail_platform'], 'retail_sku_id': case['retail_sku_id'],
                'supplier_platform': case.get('supplier_platform', '1688'), 'supplier_offer_id': case['supplier_offer_id'],
                'supplier_sku_id': scenario['supplier_sku_id'], 'pieces_per_selling_unit': scenario['pieces_per_selling_unit'],
                'currency': scenario['currency'], 'fulfillment_route': case.get('fulfillment_route')}
    if (doc.get('schema_version') != 'closed-order-cohort-v1' or not all(identity.values())
            or any(doc.get(k) != v for k, v in identity.items()) or doc.get('closed') is not True):
        raise ValueError('实单批次须已结清，且市场、币种、两端 SKU、套装和履约路线与核价一致')
    refs = doc.get('evidence', {})
    fields = ('settlement', 'acquisition', 'returns', 'goods_and_fulfillment')
    orders = {}
    sales = Decimal(0)
    units = 0
    for field in fields:
        if not has_text(refs.get(field)):
            raise ValueError(f'实单批次缺少 {field} 对账凭据')
        seen = set()
        with (path.parent / refs[field]).open(encoding='utf-8-sig', newline='') as source:
            for order in csv.DictReader(source):
                key = order.get('order_id')
                amount = _decimal(order.get(field))
                if (not has_text(key) or key in seen or order.get('currency') != identity['currency']
                        or order.get('retail_sku_id') != identity['retail_sku_id'] or amount is None
                        or (field != 'settlement' and amount < 0)):
                    raise ValueError(f'{field} 的订单号、SKU、币种或金额不符')
                seen.add(key)
                if field == 'settlement':
                    gross = _decimal(order.get('sales'))
                    qty = int(order['selling_units'])
                    if gross is None or gross < 0 or qty < 1:
                        raise ValueError('订单商品销售额或销售套数无效')
                    orders[key] = amount
                    units += qty
                    sales += gross
                elif key in orders:
                    orders[key] -= amount
        if not seen or seen != orders.keys():
            raise ValueError(f'{field} 与结算单的订单范围不一致')
    profit = sum(orders.values())
    meets = profit > 0 and profit >= max(Decimal(str(thresholds['min_profit'])) * units,
                                         sales * Decimal(str(thresholds['min_margin'])))
    return {'orders': len(orders), 'selling_units': units, 'sales': _display(sales), 'profit': _display(profit),
            'profitable': profit > 0 and sales > 0, 'contribution_by_order': {k: _display(v) for k,v in orders.items()},
            'margin': _display(profit / sales, '0.0001') if sales else None, 'meets_target': meets and sales > 0,
            'source': str(path.resolve()), 'evidence': refs}


def scenario_profiles(case, raw, thresholds):
    profiles = case.get('scenarios')
    if profiles is None:
        return {}
    if not isinstance(profiles, dict) or set(profiles) != set(PROFILES):
        raise ValueError('scenarios 需同时指定 conservative、base、optimistic')
    result = {}
    for name in PROFILES:
        patch = profiles[name]
        if not isinstance(patch, dict) or set(patch) - {'basis', 'retail_price', 'fx_market_per_cny', 'costs'} or not has_text(patch.get('basis')):
            raise ValueError(f'{name} 情景需要 basis，且只能覆盖售价、汇率或每销售套费用')
        changes = patch.get('costs', {})
        if not isinstance(changes, dict) or set(changes) - (set(COST_FIELDS + WAREHOUSE_COSTS) - {'china_freight_cny'}):
            raise ValueError('情景费用仅能覆盖采购报价以外的已支持费用')
        inputs = dict(raw, **{k: patch[k] for k in ('retail_price', 'fx_market_per_cny') if k in patch})
        inputs['costs'] = _cost_amounts(dict(inputs, costs={**raw['costs'], **changes}))
        econ = evaluate_unit_economics(inputs, **thresholds)
        result[name] = dict(basis=patch['basis'], scenario=inputs, economics=econ)
    # A mislabeled scenario could otherwise authorize a trial from the best price.
    for field in ('retail_price', 'profit_per_unit'):
        values = [(_decimal((p['scenario'].get(field) or {}).get('value')) if field == 'retail_price'
                   else _decimal(p['economics'][field])) for p in result.values()]
        known = [v for v in values if v is not None]
        if known != sorted(known):
            raise ValueError('请核对保守、基准、乐观情景的售价和贡献顺序')
    caps = [p['economics']['inquiry'] for p in result.values()]
    known_caps = [_decimal(v['landed_cap_cny']['value']) for v in caps if v and v['landed_cap_cny']['value'] is not None]
    if known_caps != sorted(known_caps):
        raise ValueError('请核对各情景的费用及缺项，保守到乐观的可用到仓预算应递增或持平')
    return result


def investment(conservative):
    econ = conservative['economics']
    inputs = conservative['scenario']
    qty = inputs['order_quantity']
    goods = Decimal(str(inputs['supplier_unit_price_cny']['value']))
    freight = Decimal(str(inputs['costs']['china_freight_cny']['value']))
    cash = goods * qty + freight
    cap = econ['inquiry']['acquisition_cap_per_order']['value']
    fx = Decimal(str(inputs['fx_market_per_cny']['value']))
    expenses = sum(Decimal(str(v['value'])) for k,v in inputs['costs'].items() if k != 'china_freight_cny')
    return dict(purchase_pieces=inputs['purchase_quantity'], sellable_sets=qty, inventory_cash_cny=_display(cash),
                batch_variable_outlay=_display(cash * fx + expenses * qty),
                cpa_cap=cap, stop=f"每成交单获客支出超过 {cap} {inputs['currency']}，或结算贡献低于设定门槛时暂停投放和补货")


def action_decision(case, result, profiles, candidate, market, thresholds, base_dir):
    fields = result['scenario']
    baseline = profiles.get('conservative', {'economics': result['economics'], 'scenario': fields})
    econ = baseline['economics']
    limits = econ['inquiry'] or {}
    cap = limits.get('landed_cap_cny', {}).get('value')
    cpa = limits.get('acquisition_cap_per_order', {}).get('value')
    problems = list(result['blockers'])
    if not profiles:
        problems.append('补齐有依据的保守、基准、乐观情景')
    if not case.get('fulfillment_route') or not has_text(case.get('route_evidence_ref')):
        problems.append('核实该货型的履约路线和交仓费用')
    channels = {'tiktok': {'tiktok','tiktok_shop'}, 'shopee': {'shopee'}}.get(case['retail_platform'], set())
    on_platform = any(s.get('market') == market and s.get('kind') in ('local_sales','local_search','buyer_feedback')
                      and (s.get('platform') or s.get('channel')) in channels
                      and all(has_text(s.get(k)) for k in ('channel','period','evidence_ref','observation'))
                      for s in candidate.get('demand', []))
    if not on_platform:
        problems.append('核实同市场同平台的需求')
    for item in econ['blockers']:
        field = item['field'].removeprefix('costs.')
        record = baseline['scenario']['costs'].get(field) or {}
        if (field in BUDGETS and item['reason'] == 'estimated_or_unverified_input' and record.get('status') == 'estimate'
                and has_text(record.get('basis')) and has_text(record.get('evidence_ref'))):
            continue
        problems.append(item['field'])
    problems = list(dict.fromkeys(QUESTIONS.get(p, p) for p in problems))
    state = 'pending'
    plan = None
    actual = reconcile(base_dir / case['actual_orders_file'], case, market, fields, thresholds) if case.get('actual_orders_file') else None
    next_action = '补齐可比规格、实际售价及履约证据，重新核价'
    upper = None
    optimistic = profiles.get('optimistic')
    if optimistic:
        best = optimistic['economics']
        ceiling = (best['inquiry'] or {}).get('landed_cap_cny', {})
        upper = ceiling.get('value')
        price = fields.get('supplier_unit_price_cny') or {}
        sourced = all(r.get('evidence_ref') and r.get('status') in ('verified','estimate') for r in best['inputs'].values())
        # Only the evidenced goods price and verified freight establish a procurement floor.
        if sourced and ceiling.get('value') is not None:
            zero = dict(value='0', status='estimate', evidence_ref='非负成本下界')
            has_goods = price.get('status') == 'verified'
            floor = Decimal(price['value']) if has_goods else Decimal(0)
            freight = fields['costs'].get('china_freight_cny') or {}
            if freight.get('status') == 'verified':
                floor += Decimal(freight['value']) / fields['order_quantity']
            # Compare unrounded amounts in the kernel: a displayed ceiling is rounded down.
            lower = dict(optimistic['scenario'], costs=dict(optimistic['scenario']['costs'],
                         china_freight_cny=freight if freight.get('status') == 'verified' else zero))
            # A missing goods quote has a zero cost lower bound; the kernel requires a positive goods price.
            if has_goods:
                impossible = evaluate_unit_economics(lower, **thresholds)['inquiry']['quote_exceeds_ceiling']
            else:
                impossible = floor.quantize(Decimal('.01'), rounding='ROUND_FLOOR') > Decimal(upper)
            if impossible:
                state = 'reject'
                next_action = f'停止补采当前报价。有利情景到仓上限 ¥{upper}/套，已知采购成本至少 ¥{_display(floor)}/套；降价或有新售价、费率证据时重算'
    if actual and actual['profitable']:
        state = 'proven'
        next_action = ('核对本批结算表现和当前采购条件后决定补货' if actual['meets_target']
                       else '该批实单有正贡献但低于目标，暂停扩大投放并复核成本')
    elif actual:
        state, next_action = 'reject', '已结清批次未达贡献门槛，暂停补货并复核结算及额外支出'
    elif econ['status'] == 'rejected':
        state = 'reject'
        next_action = ('停止比较这两个规格，更换匹配货源后重算' if econ['comparison']['status'] == 'mismatch'
                       else '当前采购量低于起订量，取得可执行的小批报价后重算')
    elif profiles and not problems and econ['projection'] == 'meets_target' and state != 'reject':
        state, plan = 'trial', investment(baseline)
        next_action = plan['stop']
    elif state != 'reject':
        remainder = econ.get('remaining_cost_budget') or {}
        headroom = econ['projection'] == 'meets_target' or (_decimal(remainder.get('value')) or 0) > 0
        if profiles and headroom and 1 <= len(problems) <= 2:
            state = 'verify'
            next_action = '核实 ' + '、'.join(problems)
        elif profiles and not problems and econ['projection'] == 'below_target' and optimistic['economics']['projection'] == 'meets_target':
            state = 'verify'
            next_action = '保守情景未达标，核实能否持续取得较高售价或较低费用后重算'
        elif not result['evidence'].get('quote'):
            next_action = f"取得所选规格 {fields['purchase_quantity']} 件的整批货款及到指定仓运费，并核对两端 SKU"
        elif (cap is not None and fields.get('supplier_unit_price_cny')
              and Decimal(fields['supplier_unit_price_cny']['value']) > Decimal(cap)):
            next_action = '当前货价已高于保守上限，先核实同规格能否持续卖到较高售价或取得更低货价'
        elif (fields['costs'].get('china_freight_cny') or {}).get('value') is None:
            next_action = f"先确认 {fields['purchase_quantity']} 件到指定仓的整批运费，再核对同规格售价"
        if cap is not None:
            next_action += f'。核对到仓能否控制在 ¥{cap}/套以内'
    return dict(status=state, label=LABELS[state], action=next_action, blockers=problems, landed_cap_cny=cap,
                returns_cap_per_unit=limits.get('returns_cap_per_unit', {}).get('value'),
                favorable_landed_cap_cny=upper, acquisition_cap_per_order=cpa, trial=plan, actual=actual)

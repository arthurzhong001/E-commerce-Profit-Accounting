"""Relate supplier units, sellable packs and consumer orders."""
from decimal import Decimal
from .unit_economics import _decimal, _quantity, COST_FIELDS, WAREHOUSE_COSTS


def purchase_units(row):
    pack = row.get('pieces_per_selling_unit', 1)
    per_order = row.get('selling_units_per_order', 1)
    for field, value in [('pieces_per_selling_unit', pack), ('selling_units_per_order', per_order)]:
        if type(value) is not int or value < 1:
            raise ValueError(f'{field} 需要正整数')
    sets = row.get('order_quantity')
    if sets is not None and (type(sets) is not int or sets < 1):
        raise ValueError('order_quantity 必须是整批可售套数')
    pieces = row.get('purchase_quantity', sets * pack if sets else None)
    if type(pieces) is not int or pieces < pack:
        raise ValueError('采购数量必须足以组成一套')
    actual_sets, remainder = divmod(pieces, pack)
    if sets is not None and sets != actual_sets:
        raise ValueError('采购件数、每套件数与可售套数不一致')
    return dict(purchase_quantity=pieces, pieces_per_selling_unit=pack, order_quantity=actual_sets,
                leftover_pieces=remainder, selling_units_per_order=per_order)


def per_unit_costs(costs, per_order, units, route=None):
    """Per-parcel amounts are allocated across the consumer order, never across a purchase batch."""
    result = dict(costs)
    units = _quantity(units)
    if units is None:
        raise ValueError('每单套数需要正整数')
    for key, record in per_order.items():
        if key not in (*COST_FIELDS, *WAREHOUSE_COSTS) or key == 'china_freight_cny' or result.get(key) is not None:
            raise ValueError(f'{key} 每单费用类别不支持或已按每套录入')
        if record is not None and not isinstance(record, dict):
            raise ValueError(f'{key} 需要金额与证据来源')
        if record is None or record.get('value') is None:
            result[key] = None
            continue
        amount = _decimal(record['value'])
        if amount is None or amount < 0:
            raise ValueError(f'{key} 每单费用需要非负金额')
        result[key] = dict(record, value=str(amount / Decimal(units)), per_order_value=str(amount))
    if route not in (None, 'domestic_warehouse', 'supplier_dispatch'):
        raise ValueError('无法识别履约路线')
    if route:
        for field in WAREHOUSE_COSTS:
            result.setdefault(field, None)
    return result

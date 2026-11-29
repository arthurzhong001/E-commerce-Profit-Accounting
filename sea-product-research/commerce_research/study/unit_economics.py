"""Screen one quoted SKU and order size using per-selling-unit contribution."""

from decimal import Decimal, InvalidOperation, Overflow, ROUND_FLOOR, ROUND_HALF_UP, localcontext


MARKET_CURRENCIES = {"THB", "MYR", "VND", "PHP", "SGD", "IDR"}
COST_FIELDS = (
    "china_freight_cny",
    "international_freight",
    "last_mile",
    "packaging",
    "duties_and_tax",
    "platform_and_payment",
    "advertising",
    "returns_allowance",
)
PRICE_FIELDS = ("retail_price", "supplier_unit_price_cny", "fx_market_per_cny")
WAREHOUSE_COSTS = ("warehouse_handling", "domestic_handoff")
ID_FIELDS = ("retail_sku_id", "supplier_offer_id", "supplier_sku_id")


def _decimal(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() else None


def _object(value):
    return value if isinstance(value, dict) else {}


def _filled(value):
    return isinstance(value, str) and bool(value.strip())


def _quantity(value):
    amount = _decimal(value)
    if amount is None or amount <= 0 or amount != amount.to_integral_value():
        return None
    return amount


def _display(value, places="0.01", rounding=ROUND_HALF_UP):
    return format(value.quantize(Decimal(places), rounding=rounding), "f")


def _read_amount(row, name, blockers, inputs, *, positive=False):
    data = _object(row)
    amount = _decimal(data.get("value"))
    if amount is None:
        blockers.append({"field": name, "reason": "amount_missing_or_invalid"})
        return None
    if amount < 0 or (positive and not amount):
        blockers.append({"field": name, "reason": "amount_out_of_range"})
        return None
    status = data.get("status")
    ref = data.get("evidence_ref")
    if status != "verified":
        blockers.append({"field": name, "reason": "estimated_or_unverified_input"})
    if not _filled(ref):
        blockers.append({"field": name, "reason": "evidence_missing"})
    inputs[name] = {
        "value": str(amount),
        "status": status if status in ("verified", "estimate") else None,
        "evidence_ref": ref if _filled(ref) else None,
    }
    return amount


def _calculate(values, order_quantity, min_profit, min_margin):
    with localcontext() as context:
        context.prec = 38
        sale = values["retail_price"]
        fx = values["fx_market_per_cny"]
        china_freight = values["china_freight_cny"] * fx / order_quantity
        other_costs = {key: values[key] for key in (*COST_FIELDS, *WAREHOUSE_COSTS) if key in values and key != "china_freight_cny"}
        required_profit = max(min_profit, sale * min_margin)
        profit_before_goods = sale - china_freight - sum(other_costs.values())
        max_goods_cny = (profit_before_goods - required_profit) / fx
        max_goods_display = max_goods_cny.quantize(Decimal("0.01"), rounding=ROUND_FLOOR)
        if not required_profit and max_goods_display * fx >= profit_before_goods:
            max_goods_display -= Decimal("0.01")
        result = {"max_supplier_unit_price_cny": format(max_goods_display, "f")}
        if values["supplier_unit_price_cny"] is None:
            return result

        goods = values["supplier_unit_price_cny"] * fx
        costs = {"goods": goods, "china_freight": china_freight, **other_costs}
        total = sum(costs.values())
        profit = sale - total
        # Compare currency amounts before rounding and before deriving the displayed margin.
        meets_target = profit > 0 and profit >= required_profit
        result.update({
            "projection": "meets_target" if meets_target else "below_target",
            "costs_per_unit": {key: _display(amount) for key, amount in costs.items()},
            "total_cost_per_unit": _display(total),
            "profit_per_unit": _display(profit),
            "margin": _display(profit / sale, "0.0001"),
        })
        return result


def _remaining_cost_budget(values, order_quantity, min_profit, min_margin):
    with localcontext() as context:
        context.prec = 38
        sale, fx = values["retail_price"], values["fx_market_per_cny"]
        cost_fields = ("supplier_unit_price_cny", *COST_FIELDS, *(k for k in WAREHOUSE_COSTS if k in values))
        missing = [key for key in cost_fields if values[key] is None]
        if not missing or len(missing) == len(cost_fields):
            return None
        known_costs = sum(values[key] for key in cost_fields if key not in ("supplier_unit_price_cny", "china_freight_cny") and values[key] is not None)
        if values["supplier_unit_price_cny"] is not None:
            known_costs += values["supplier_unit_price_cny"] * fx
        if values["china_freight_cny"] is not None:
            known_costs += values["china_freight_cny"] * fx / order_quantity
        remaining = sale - max(min_profit, sale * min_margin) - known_costs
        return {"value": _display(remaining, rounding=ROUND_FLOOR), "unpriced_costs": missing}


def _inquiry_limits(values, inputs, order_quantity, selling_units_per_order, min_profit, min_margin):
    """Solve for landed cost and acquisition spend separately. Unpriced deductions share the headroom."""
    sale, fx = values["retail_price"], values["fx_market_per_cny"]
    common = [field for field in (*COST_FIELDS, *WAREHOUSE_COSTS) if field in values and field not in ("china_freight_cny", "advertising")]
    goods, freight = values["supplier_unit_price_cny"], values["china_freight_cny"]
    landed = goods + freight / order_quantity if None not in (goods, freight, order_quantity) else None
    target = max(min_profit, sale * min_margin) if sale is not None else None

    def limit(fields, required, value):
        missing = [key for key in fields if key not in required and values[key] is None]
        uncertain = []
        for key in fields:
            record = inputs.get(key) or inputs.get("costs." + key) or {}
            if values[key] is not None and (record.get("status") != "verified" or not record.get("evidence_ref")):
                uncertain.append(key)
        if required or value is None:
            status, amount = "unavailable", None
        else:
            status = "shared_ceiling" if missing else "estimate" if uncertain else "documented"
            amount = value.quantize(Decimal("0.01"), rounding=ROUND_FLOOR)
            if target == 0 and amount == value:
                amount -= Decimal("0.01")  # A zero target still requires a positive contribution.
        return {"value": format(amount, "f") if amount is not None else None, "status": status,
                "missing_required": required, "unpriced_costs": missing, "unverified_inputs": uncertain}

    budget = sale - target - sum(values[k] for k in common if values[k] is not None) if sale is not None else None
    base_missing = [k for k in ("retail_price", "fx_market_per_cny") if values[k] is None]
    landed_cap = (budget - (values["advertising"] or 0)) / fx if not base_missing else None
    quote_missing = [k for k in ("supplier_unit_price_cny", "china_freight_cny") if values[k] is None]
    if order_quantity is None:
        quote_missing.append("order_quantity")
    if selling_units_per_order is None:
        quote_missing.append("selling_units_per_order")
    cpa = (budget - landed * fx) * selling_units_per_order if not base_missing and not quote_missing else None
    basis = ["retail_price", "fx_market_per_cny", *common]
    return_required = [k for k in base_missing + quote_missing if k != "selling_units_per_order"]
    return_cap = (budget + (values["returns_allowance"] or 0) - (values["advertising"] or 0) - landed * fx
                  if not return_required else None)
    return {"landed_cap_cny": limit([*basis, "advertising"], base_missing, landed_cap),
            "returns_cap_per_unit": limit([k for k in basis if k != "returns_allowance"] +
                                          ["advertising", "supplier_unit_price_cny", "china_freight_cny"],
                                          return_required, return_cap),
            "acquisition_cap_per_order": limit([*basis, "supplier_unit_price_cny", "china_freight_cny"],
                                               base_missing + quote_missing, cpa),
            "quoted_landed_cny": _display(landed) if landed is not None else None,
            "landed_quote_status": ("documented" if all(inputs.get(k, {}).get("status") == "verified"
                and inputs[k].get("evidence_ref") for k in ("supplier_unit_price_cny", "costs.china_freight_cny"))
                else "estimate") if landed is not None else "unavailable",
            "quote_exceeds_ceiling": (landed > landed_cap or (not target and landed == landed_cap))
            if landed is not None and landed_cap is not None else None,
            "selling_units_per_order": int(selling_units_per_order) if selling_units_per_order else None}


def evaluate_unit_economics(scenario, *, min_profit, min_margin):
    """Return an auditable projection with an eligibility status.

    ``retail_price`` is per selling unit after seller-funded discounts, before the
    explicit fee deductions. Exclude buyer-paid shipping revenue unless it is
    retained by the seller and explicitly netted into the relevant shipping cost.
    Supplier price is CNY per equivalent selling unit at ``order_quantity``;
    quantities and MOQ use the same selling unit. Domestic freight is a CNY batch
    total at this quantity. Every other cost is per selling unit in ``currency``.
    A cost of zero needs evidence just like a nonzero cost. Advertising and returns
    can use explicitly documented conservative per-unit budgets or reserves.

    ``verified`` is an asserted review status backed by the referenced evidence.
    It is the caller's responsibility to confirm SKU, tier, destination, and cost
    evidence, including whether charges are already included in another line.
    The evaluator does not resolve URLs, and the result is a contribution margin
    projection, with fixed business overhead excluded.
    """
    if not isinstance(scenario, dict):
        raise ValueError("Unit economics scenario must be an object")
    min_profit = _decimal(min_profit)
    min_margin = _decimal(min_margin)
    if min_profit is None or min_profit < 0:
        raise ValueError("min_profit must be a nonnegative amount in the market currency")
    if min_margin is None or not 0 <= min_margin < 1:
        raise ValueError("min_margin must be a fractional rate from 0 up to 1")

    blockers = []
    inputs = {}
    currency = scenario.get("currency")
    if not isinstance(currency, str) or currency not in MARKET_CURRENCIES:
        blockers.append({"field": "currency", "reason": "market_currency_missing_or_invalid"})
        currency = None
    identities = {key: scenario.get(key) for key in ID_FIELDS if _filled(scenario.get(key))}
    for key in ID_FIELDS:
        if key not in identities:
            blockers.append({"field": key, "reason": "sku_identity_missing"})

    comparison = _object(scenario.get("comparison"))
    comparison_status = comparison.get("status")
    comparison_evidence = comparison.get("evidence_ref")
    if comparison_status == "mismatch":
        blockers.append({"field": "comparison", "reason": "sku_comparison_mismatch"})
    elif comparison_status != "verified":
        blockers.append({"field": "comparison", "reason": "sku_comparison_unverified"})
    if not _filled(comparison_evidence):
        blockers.append({"field": "comparison", "reason": "evidence_missing"})

    order_quantity = _quantity(scenario.get("order_quantity"))
    moq = _quantity(scenario.get("moq"))
    if order_quantity is None:
        blockers.append({"field": "order_quantity", "reason": "positive_whole_units_required"})
    if moq is None:
        blockers.append({"field": "moq", "reason": "positive_whole_units_required"})
    under_moq = order_quantity is not None and moq is not None and order_quantity < moq
    if _quantity(scenario.get("purchase_quantity")) and _quantity(scenario.get("moq_pieces")):
        under_moq = _quantity(scenario["purchase_quantity"]) < _quantity(scenario["moq_pieces"])
    if under_moq:
        blockers.append({"field": "order_quantity", "reason": "order_below_moq"})

    values = {key: _read_amount(scenario.get(key), key, blockers, inputs, positive=True) for key in PRICE_FIELDS}
    costs = _object(scenario.get("costs"))
    cost_fields = (*COST_FIELDS, *(k for k in WAREHOUSE_COSTS if k in costs))
    for key in cost_fields:
        values[key] = _read_amount(costs.get(key), f"costs.{key}", blockers, inputs)

    result = {
        "status": "incomplete",
        "blockers": blockers,
        "currency": currency,
        **identities,
        "comparison": {
            "status": comparison_status if comparison_status in ("verified", "estimate", "mismatch") else None,
            "evidence_ref": comparison_evidence if _filled(comparison_evidence) else None,
        },
        "order_quantity": str(order_quantity) if order_quantity is not None else None,
        "moq": str(moq) if moq is not None else None,
        "min_profit": str(min_profit),
        "min_margin": str(min_margin),
        "inputs": inputs,
        "projection": None,
        "costs_per_unit": None,
        "total_cost_per_unit": None,
        "profit_per_unit": None,
        "margin": None,
        "max_supplier_unit_price_cny": None,
        "remaining_cost_budget": None,
        "inquiry": None,
    }
    if under_moq or comparison_status == "mismatch":
        result["status"] = "rejected"
        return result
    if currency:
        try:
            with localcontext() as context:
                context.prec = 38
                result["inquiry"] = _inquiry_limits(values, inputs, order_quantity,
                    _quantity(scenario.get("selling_units_per_order", 1)), min_profit, min_margin)
        except (InvalidOperation, Overflow):
            blockers.append({"field": "inquiry", "reason": "amount_out_of_range"})
    ceiling_inputs = ("retail_price", "fx_market_per_cny", *cost_fields)
    if currency and order_quantity is not None and all(values[key] is not None for key in ("retail_price", "fx_market_per_cny")):
        try:
            if all(values[key] is not None for key in ceiling_inputs):
                result.update(_calculate(values, order_quantity, min_profit, min_margin))
            result["remaining_cost_budget"] = _remaining_cost_budget(values, order_quantity, min_profit, min_margin)
        except (InvalidOperation, Overflow):
            blockers.append({"field": "calculation", "reason": "amount_out_of_range"})
    if result["projection"] and not blockers:
        result["status"] = "ready" if result["projection"] == "meets_target" else "below_target"
    return result

"""Summaries use one candidate price per product; never label display prices checkout prices."""
from collections import Counter
from decimal import Decimal


def shipping_observations(skus):
    rows = []
    for sku in skus:
        if sku.get("price") is None:
            continue
        for quote in sku.get("shipping_quotes", []):
            def total(name):
                value = quote.get(name)
                scenario_ready = not quote.get('destination_verification_scope') or quote.get('destination_verified') is True
                return format(Decimal(sku["price"]) + Decimal(value), "f") if value is not None and scenario_ready else None
            rows.append({**{k: sku[k] for k in ("shop_id", "product_id", "sku_id", "name", "currency", "evidence_id", "captured_at", "source")},
                         "sku_price": sku["price"], "destination": quote.get("destination"),
                         "destination_verified_fields": quote.get("destination_verification_scope", []) if quote.get('destination_verified') else [],
                         "matches_configured_destination": quote.get('destination_verified'),
                         "channel_id": quote.get("channel_id"), "channel_name": quote.get("name"),
                         "displayed_shipping_fee": quote.get("displayed_fee"),
                         "displayed_shipping_before_discount": quote.get("displayed_fee_before_discount"),
                         "goods_plus_displayed_fee": total("displayed_fee"),
                         "goods_plus_displayed_fee_min": total("displayed_fee_min"),
                         "goods_plus_displayed_fee_max": total("displayed_fee_max"),
                         "goods_plus_shipping_before_discount": total("displayed_fee_before_discount"),
                         "calculation_quantity_assumption": 1, "quantity_verified": False,
                         "checkout_verified": False, "promotion_conditions_verified": False,
                         "shipping_source": quote.get("source"), "model_binding_source": quote.get("binding_source"),
                         "scope": "Arithmetic on displayed, model-bound quotes; not a verified checkout total"})
    return rows


def observed_price_summary(products, skus):
    candidate = [v for v in skus if v["eligible_for_observed_price_comparison"]]
    by_product = {}
    for row in candidate:
        key = (row["shop_id"], row["product_id"])
        if key not in by_product or Decimal(row["price"]) < Decimal(by_product[key]["price"]):
            by_product[key] = row
    ordered = sorted(by_product.values(), key=lambda v: Decimal(v["price"]))

    def quantile(q):
        if not ordered:
            return None
        position = (len(ordered) - 1) * q
        lower = int(position)
        upper = min(lower + 1, len(ordered) - 1)
        a, b = Decimal(ordered[lower]["price"]), Decimal(ordered[upper]["price"])
        return format(a + (b - a) * (position - lower), "f")

    return {"scope": "Observed stock and configured filters; seller statements are not independently verified",
            "claim_match_products": len({(v['shop_id'],v['product_id']) for v in skus if v['selection_status']=='matched'}),
            "candidate_products": len(ordered), "candidate_skus": len(candidate),
            "sampling_unit": "One lowest eligible observed SKU price per shop/product; not sales-weighted",
            "currencies": sorted({v["currency"] for v in candidate}),
            "minimum_observed_candidate": {k: ordered[0][k] for k in (
                "shop_id", "product_id", "sku_id", "price", "currency", "evidence_id")} if ordered else None,
            "median_observed_candidate": quantile(Decimal("0.5")),
            "q1_observed_candidate": quantile(Decimal("0.25")),
            "q3_observed_candidate": quantile(Decimal("0.75")),
            "minimum_purchasable_price": None,
            "purchase_price_reason": "No implemented checkout-price verification; displayed offers cannot establish a purchasable minimum",
            "selection_status_counts": dict(Counter(v["selection_status"] for v in skus)),
            "exclusion_reason_counts": dict(Counter(reason for v in skus for reason in v["comparison_blockers"])),
            "sales_scope": "Product-level hints only; no attribution to individual variants",
            "product_sales_hints": [{k: p[k] for k in ("shop_id", "product_id", "product_sold_count_raw")} for p in products]}

"""Field-level completeness is separate from transport and parsing success."""
from collections import Counter


def field_report(products, skus, errors, session_events=()):
    rows = []
    for product in products:
        context = {k: product[k] for k in ("product_id", "shop_id", "evidence_id", "url", "source", "captured_at")}
        context.update(evidence_tag="P-页面", record_level="product", sku_id=None)
        for name, field in product.get("research_fields", {}).items():
            details = {k: v for k, v in field.items() if k != "source"}
            rows.append({**context, "field": name, **details, "field_source": field.get("source")})
    for sku in skus:
        context = {k: sku[k] for k in ("product_id", "shop_id", "sku_id", "evidence_id", "url", "source", "captured_at")}
        context.update(evidence_tag="P-页面", record_level="sku")
        for name in ("sku_id", "attributes", "price", "currency", "stock_available", "available_quantity", "shipping_quotes",
                     "sold_count", "package_weight_g", "package_length_cm", "package_width_cm", "package_height_cm"):
            value = sku.get(name)
            status = "collected" if value is not None and value != {} and value != [] else "not_returned"
            if name.startswith("package_") and value is None:
                status = "not_parsed"
            if name == "price" and value is None and sku.get("raw_price") is not None:
                status = "not_verified"
            rows.append({**context, "field": name, "value": value, "status": status,
                         "scope": "sku", "field_source": sku.get("price_source") if name == "price" else
                         sku.get("stock_source") if name == "stock_available" or name == "available_quantity" and value is not None else None})
        rows.append({**context, "field": "purchase_verified", "value": sku["purchase_verified"],
                     "status": "collected" if sku["purchase_verified"] else "not_verified", "scope": "sku",
                     "reason": "Observed price and availability do not verify checkout conditions"})
    for error in errors:
        rows.append({"record_level": "target", "target": error["target"], "field": "capture",
                     "value": None, "status": "not_attempted" if error.get("kind") == "not_attempted" else
                     "access_restricted" if error.get("pause_session") else
                     "unavailable" if error.get("kind") == "product_unavailable" else "capture_failed",
                     "reason": error.get("kind"), "evidence": error.get("evidence")})
    for event in session_events:
        rows.append({"record_level": "session", "field": "session", "value": None,
                     "status": "access_restricted" if event.get("kind") in (
                         "session_not_prepared", "invalid_session_state", "session_busy", "profile_owner_mismatch",
                         "auth_required", "verification_required", "platform_access_rejected") else "capture_failed",
                     "reason": event.get("kind"), "worker": event.get("worker")})
    return {"status_counts": dict(Counter(row["status"] for row in rows)), "fields": rows,
            "definitions": {
                "collected": "Extracted from retained evidence; scope and conditions still apply",
                "not_returned": "The mapped response field is absent, empty or null",
                "not_parsed": "No structured extraction implemented for this field; retained text may contain evidence",
                "not_verified": "Requires SKU, delivery or purchase-condition verification",
                "access_restricted": "The platform denied access or required authentication/verification",
                "not_attempted": "Deferred, including targets after a session pause",
                "unavailable": "The product is explicitly unavailable or the page returned 404/410",
                "capture_failed": "Capture failed for a reason other than a session access restriction"}}

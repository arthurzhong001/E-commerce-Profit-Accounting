"""Generic attribute rules; missing specifications do not count as a match."""
from .models import Selection, Snapshot, Variant
import re
from decimal import Decimal


def allowed_value(value, values):
    return any(type(value) is type(expected) and value == expected for expected in values)


def comparison_group_blockers(category, snapshot, variant):
    if not category.get('require_comparison_group'):
        return []
    group = category.get('comparison_group')
    if not group:
        return ['comparison_group_unconfirmed']
    selection = AttributeSelector({'research_requirements':group['product_claims'], 'attributes':group['sku_attributes']}).select(snapshot,variant)
    return ['comparison_group_' + reason for reason in selection.reasons] if selection.status != 'matched' else []


def positive_product_sales(snapshot):
    if snapshot.product_sold_count is not None:
        return snapshot.product_sold_count > 0
    text = str(snapshot.product_sold_count_raw or "").strip().lower().replace(",", "")
    if re.fullmatch(r"\d+(?:\.\d+)?(?:k|m)?\+?", text):
        return Decimal(re.sub(r"[km+]", "", text)) > 0
    return None


class AttributeSelector:
    def __init__(self, category):
        self.category = category

    def select(self, snapshot: Snapshot, variant: Variant) -> Selection:
        rules = self.category
        title = (snapshot.title or "").casefold()
        if any(term.casefold() in title for term in rules.get("title_exclude", [])):
            return Selection("not_matched", ["excluded_title"])
        includes = rules.get("title_include", [])
        if includes and not snapshot.title:
            return Selection("unknown", ["title_missing"])
        if includes and not any(term.casefold() in title for term in includes):
            return Selection("not_matched", ["title_not_included"])
        ids = rules.get("sku_ids", [])
        if ids and variant.sku_id not in ids:
            return Selection("not_matched", ["sku_not_selected"])
        for key, values in rules.get("claim_exclusions", {}).items():
            claim = snapshot.research_fields.get(key, {})
            if claim.get("status") == "collected" and allowed_value(claim.get("value"), values):
                return Selection("not_matched", ["excluded_claim:" + key])
        attributes = {k.casefold(): v.casefold() for k, v in variant.attributes.items()}
        missing = []
        for key, values in rules.get("research_requirements", {}).items():
            claim = snapshot.research_fields.get(key, {})
            if claim.get("status") != "collected":
                missing.append("research_field_unresolved:" + key)
            elif not allowed_value(claim.get("value"), values):
                return Selection("not_matched", ["research_field_not_selected:" + key])
        if rules.get("require_positive_product_sales"):
            sold = positive_product_sales(snapshot)
            if sold is False:
                return Selection("not_matched", ["no_positive_product_sales"])
            if sold is None:
                missing.append("product_sales_unknown")
        for key, allowed in rules.get("attributes", {}).items():
            if key.casefold() not in attributes:
                missing.append("attribute_missing:" + key)
            elif attributes[key.casefold()] not in {v.casefold() for v in allowed}:
                return Selection("not_matched", ["attribute_not_selected:" + key])
        for key, allowed in rules.get("attribute_ids", {}).items():
            values = {str(p["value_id"]) for p in variant.attribute_pairs
                      if str(p.get("attribute_id")) == key and p.get("value_id") is not None}
            if not values:
                missing.append("attribute_id_missing:" + key)
            elif len(values) > 1:
                return Selection("unknown", ["attribute_id_conflict:" + key])
            elif not values.intersection(allowed):
                return Selection("not_matched", ["attribute_id_not_selected:" + key])
        if missing:
            return Selection("unknown", missing)
        if any(w.startswith("conflicting_attribute:") for w in variant.warnings):
            return Selection("unknown", ["conflicting_attributes"])
        has_rules = any(rules.get(key) for key in ("attributes", "attribute_ids", "sku_ids", "title_include", "research_requirements"))
        return Selection("matched" if has_rules else "unfiltered")

"""Evidence-scoped SKU specifications and conservative cross-platform matching.

This module compares reviewed specifications; it does not infer sameness from
titles/images, validate physical quality, or certify complete landed cost.
"""
import copy
import json
import re
import unicodedata
from collections import Counter
from dataclasses import asdict
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote


SCHEMA_VERSION = "sku-spec-v1"
MATCH_SCHEMA_VERSION = "sku-match-v1"
CONFIRMED_STATUSES = {"collected", "reviewed", "confirmed", "visual_observation"}
UNITS = {"length": {"mm": Decimal("1"), "cm": Decimal("10"), "m": Decimal("1000"),
                    "in": Decimal("25.4"), "inch": Decimal("25.4")},
         "mass": {"g": Decimal("1"), "kg": Decimal("1000")}}


def load_families(path=None):
    path = Path(path) if path else Path(__file__).resolve().parents[1] / "examples" / "product-families.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema_version") != "product-families-v1" or not data.get("families"):
        raise ValueError("Unsupported product family schema")
    return data


def family_definition(family, catalog=None):
    catalog = catalog or load_families()
    if family not in catalog["families"]:
        raise ValueError("Unknown product family: " + str(family))
    return catalog["families"][family], catalog


def identity_key(identity):
    """Keep platform, market, shop, listing and SKU in a nonambiguous key."""
    if not isinstance(identity, dict):
        raise ValueError("identity must be an object")
    for name in ("platform", "country_code", "listing_id", "sku_id"):
        if not isinstance(identity.get(name), str) or not identity[name].strip():
            raise ValueError("identity." + name + " must be a nonempty string")
    if not re.fullmatch(r"[A-Z]{2}", identity["country_code"]):
        raise ValueError("identity.country_code must be an uppercase ISO country code")
    shop = identity.get("shop_id")
    if shop is not None and (not isinstance(shop, str) or not shop.strip()):
        raise ValueError("identity.shop_id must be a nonempty string or null")
    if identity["platform"] == "shopee" and not shop:
        raise ValueError("Shopee identity requires shop_id")
    return "/".join(quote(identity.get(k) or "~unknown-shop", safe="")
                    for k in ("platform", "country_code", "shop_id", "listing_id", "sku_id"))


def empty_claim(sku_key):
    return {"value": None, "raw_value": None, "unit": None, "status": "not_returned",
            "scope": "sku", "sku_key": sku_key, "evidence": [], "missing_reason": "not_reviewed"}


def new_record(family, identity, catalog=None):
    definition, catalog = family_definition(family, catalog)
    key = identity_key(identity)
    fields = {**definition["fields"], **catalog["packaging_fields"]}
    return {"schema_version": SCHEMA_VERSION, "family": family, "identity": copy.deepcopy(identity),
            "sku_key": key, "fields": {name: empty_claim(key) for name in fields},
            "source": {}, "raw_sku_attributes": {},
            "sku_attribute_review": {"mapped_attributes": {}, "ignored_attribute_reasons": {}},
            "unverified_candidates": {}, "warnings": [
                "Seller specifications are not physical inspection", "Complete cost is not evaluated by SKU matching"]}


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError("number must be an exact decimal string or integer")
    try:
        result = Decimal(value)
    except (InvalidOperation, ValueError):
        raise ValueError("invalid decimal") from None
    if not result.is_finite() or result <= 0:
        raise ValueError("measurement/count must be positive and finite")
    return result


def _decimal_text(value):
    return format(value, "f").rstrip("0").rstrip(".") if "." in format(value, "f") else format(value, "f")


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("canonical text is required; translations are not inferred")
    return " ".join(unicodedata.normalize("NFKC", value).strip().casefold().split())


def normalize_value(value, kind, unit=None):
    if kind == "boolean":
        if type(value) is not bool:
            raise ValueError("boolean must be true or false, not a string")
        return value, None
    if kind == "text":
        return _text(value), None
    if kind == "count":
        number = _number(value)
        if number != number.to_integral_value():
            raise ValueError("count must be an integer")
        return int(number), "count"
    if kind in ("items", "composition"):
        if isinstance(value, list) and all(isinstance(v, str) for v in value):
            value = dict(Counter(_text(v) for v in value))
        if not isinstance(value, dict) or (kind == "composition" and not value):
            raise ValueError("items must map canonical component names to counts")
        result = {}
        for name, count in value.items():
            key = _text(name)
            number, _ = normalize_value(count, "count")
            if key in result:
                raise ValueError("duplicate normalized component names")
            result[key] = number
        return dict(sorted(result.items())), "count_by_component"
    if kind == "length_or_not_applicable" and value == "not_applicable":
        if unit is not None:
            raise ValueError("not_applicable has no unit")
        return "not_applicable", None
    if kind == "axis_ranges":
        if not isinstance(value, dict) or not value or set(value) - {"width", "depth", "height"}:
            raise ValueError("adjustment range must explicitly map width/depth/height to ranges")
        result = {}
        for axis, measure in value.items():
            if not isinstance(measure, dict):
                raise ValueError("axis range needs value and unit")
            result[axis] = normalize_value(measure.get("value"), "length_range", measure.get("unit"))[0]
        return dict(sorted(result.items())), "mm"
    quantity = "mass" if kind == "mass" else "length"
    if kind not in ("mass", "length", "length_range", "length_or_not_applicable"):
        raise ValueError("unsupported field type: " + str(kind))
    if not isinstance(unit, str) or unit.strip().casefold() not in UNITS[quantity]:
        raise ValueError("explicit supported measurement unit required")
    factor = UNITS[quantity][unit.strip().casefold()]
    if kind == "length_range":
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise ValueError("range must contain two explicit endpoints")
        low, high = [_number(v) * factor for v in value]
        if low > high:
            raise ValueError("range endpoints must be ascending")
        return [_decimal_text(low), _decimal_text(high)], "mm"
    return _decimal_text(_number(value) * factor), "g" if quantity == "mass" else "mm"


def _usable_claim(claim, key, definition):
    raw = {"raw_value": copy.deepcopy(claim.get("raw_value")), "raw_unit": claim.get("unit"),
           "claim_status": claim.get("status"), "evidence": copy.deepcopy(claim.get("evidence", []))} if isinstance(claim, dict) else {}
    if not isinstance(claim, dict) or claim.get("value") is None:
        return {**raw, "value": None, "unit": None, "ready": False, "reason": "missing_value"}
    if claim.get("status") not in CONFIRMED_STATUSES:
        reason = "field_not_confirmed"
    elif claim.get("scope") != "sku" or claim.get("sku_key") != key:
        reason = "sku_applicability_unverified"
    elif claim.get("raw_value") is None:
        reason = "original_value_missing"
    elif not isinstance(claim.get("evidence"), list) or not claim["evidence"]:
        reason = "field_evidence_missing"
    else:
        reason = None
        for evidence in claim["evidence"]:
            if (not isinstance(evidence, dict) or not isinstance(evidence.get("ref"), str)
                    or not evidence["ref"].strip() or evidence.get("basis") not in {
                        "sku_option", "seller_specification", "seller_description", "seller_image_review", "supplier_confirmation"}
                    or not (evidence.get("locator") or evidence.get("excerpt"))):
                reason = "field_evidence_incomplete_or_similarity_only"
                break
            if evidence.get("basis") == "seller_image_review" and not evidence.get("reviewer"):
                reason = "image_review_requires_reviewer"
                break
    if reason:
        return {**raw, "value": None, "unit": None, "ready": False, "reason": reason}
    try:
        value, unit = normalize_value(claim["value"], definition["type"], claim.get("unit"))
        return {**raw, "value": value, "unit": unit, "ready": True, "reason": None}
    except ValueError as exc:
        return {**raw, "value": None, "unit": None, "ready": False, "reason": "invalid_value: " + str(exc)}


def _attribute_review(record, normalized_fields, definitions):
    """Require an explicit disposition for every raw SKU attribute, without translating labels."""
    candidates = record.get("unverified_candidates", {})
    inherited = candidates.get("sku_attributes", {}) if isinstance(candidates, dict) else {}
    raw = record.get("raw_sku_attributes", inherited)
    if not isinstance(raw, dict) or any(not isinstance(k, str) or not k.strip() for k in raw):
        raise ValueError("raw_sku_attributes must preserve an object of original attribute labels and values")
    if inherited and raw != inherited:
        raise ValueError("raw_sku_attributes differs from retained collector attributes")
    review = record.get("sku_attribute_review", {})
    if not isinstance(review, dict) or set(review) - {"mapped_attributes", "ignored_attribute_reasons"}:
        raise ValueError("sku_attribute_review must contain only mapped_attributes and ignored_attribute_reasons")
    mapped = review.get("mapped_attributes", {})
    ignored = review.get("ignored_attribute_reasons", {})
    if not isinstance(mapped, dict) or not isinstance(ignored, dict):
        raise ValueError("SKU attribute review entries must be objects")
    if (set(mapped) | set(ignored)) - set(raw) or set(mapped) & set(ignored):
        raise ValueError("Each reviewed attribute must exist in source and have exactly one disposition")
    blockers, dispositions = [], []
    for name, original in raw.items():
        decision = mapped.get(name) if name in mapped else ignored.get(name)
        reason = None
        if not isinstance(decision, dict):
            reason = "raw_attribute_not_reviewed"
        elif (decision.get("raw_value") != original or not all(
                isinstance(decision.get(k), str) and decision[k].strip() for k in ("reviewer", "evidence_ref"))):
            reason = "attribute_review_incomplete_or_stale"
        elif name in mapped:
            target = decision.get("field")
            if target not in definitions or not normalized_fields[target]["ready"]:
                reason = "mapped_field_missing_or_unverified"
            elif not (definitions[target].get("required") or definitions[target].get("required_when")
                      or definitions[target].get("compare_if_present")):
                reason = "SKU_variant_attribute_cannot_map_to_noncomparison_field"
            else:
                try:
                    value, unit = normalize_value(decision.get("canonical_value"), definitions[target]["type"],
                                                  decision.get("canonical_unit"))
                    if (value, unit) != (normalized_fields[target]["value"], normalized_fields[target]["unit"]):
                        reason = "mapped_value_differs_from_reviewed_field"
                except ValueError:
                    reason = "mapped_canonical_value_invalid"
        elif decision.get("non_specification") is not True or not isinstance(decision.get("reason"), str) or not decision["reason"].strip():
            reason = "ignored_attribute_requires_explicit_non_specification_reason"
        if reason:
            blockers.append({"attribute": name, "raw_value": copy.deepcopy(original), "reason": reason})
        dispositions.append({"attribute": name, "raw_value": copy.deepcopy(original), "ready": reason is None,
                             "disposition": "mapped" if name in mapped else "ignored" if name in ignored else "unreviewed",
                             "review": copy.deepcopy(decision), "reason": reason})
    return {"raw_attributes": copy.deepcopy(raw), "dispositions": dispositions, "blockers": blockers}


def normalize_record(record, catalog=None):
    if record.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("Unsupported SKU specification schema")
    definition, catalog = family_definition(record.get("family"), catalog)
    key = identity_key(record.get("identity"))
    if record.get("sku_key") != key:
        raise ValueError("sku_key differs from complete identity")
    if not isinstance(record.get("fields"), dict):
        raise ValueError("fields must be an object")
    definitions = {**definition["fields"], **catalog["packaging_fields"]}
    unknown = set(record["fields"]) - set(definitions)
    if unknown:
        raise ValueError("Unknown specification fields: " + ", ".join(sorted(unknown)))
    fields = {name: _usable_claim(record["fields"].get(name), key, field)
              for name, field in definitions.items()}
    if record["family"] == "makeup-brush-set":
        count, composition = fields["brush_count"], fields["brush_composition"]
        if count["ready"] and composition["ready"] and sum(composition["value"].values()) != count["value"]:
            fields["brush_composition"] = {**composition, "value": None, "unit": None, "ready": False,
                                           "reason": "composition_total_differs_from_brush_count"}
    for name, field in definition["fields"].items():
        condition = field.get("required_when")
        if (condition and fields[condition["field"]]["ready"]
                and fields[condition["field"]]["value"] != condition["equals"]
                and record["fields"].get(name, {}).get("value") is not None):
            fields[condition["field"]] = {**fields[condition["field"]], "value": None, "unit": None, "ready": False,
                                         "reason": "contradictory_conditional_field: " + name}
    required = []
    for name, field in definition["fields"].items():
        condition = field.get("required_when")
        if field.get("required") or (condition and fields[condition["field"]]["ready"]
                                     and fields[condition["field"]]["value"] == condition["equals"]):
            required.append(name)
    attribute_review = _attribute_review(record, fields, definitions)
    return {"sku_key": key, "identity": copy.deepcopy(record["identity"]), "family": record["family"],
            "fields": fields, "required_fields": required,
            "sku_attribute_review": attribute_review,
            "missing_required": [name for name in required if not fields[name]["ready"]],
            "packaging_missing": [name for name in ("packed_weight", "package_length", "package_width", "package_height")
                                  if not fields[name]["ready"]]}


def compare_skus(left, right, comparable_review=None, catalog=None):
    left_normalized = normalize_record(left, catalog)
    right_normalized = normalize_record(right, catalog)
    if left["family"] != right["family"]:
        return {"schema_version": MATCH_SCHEMA_VERSION, "left_identity": left["identity"],
                "right_identity": right["identity"], "left_sku_key": left["sku_key"], "right_sku_key": right["sku_key"],
                "match_status": "mismatch", "match_reason": ["different_product_families"],
                "mismatch_fields": ["family"], "unknown_fields": [], "field_comparisons": [],
                "eligible_for_direct_price_comparison": False, "cost_ready": False,
                "cost_blockers": ["specification_mismatch", "cost_inputs_not_validated"]}
    definition, _ = family_definition(left["family"], catalog)
    names = set(left_normalized["required_fields"]) | set(right_normalized["required_fields"])
    for name, field in definition["fields"].items():
        if field.get("compare_if_present") and any(r["fields"].get(name, {}).get("value") is not None for r in (left, right)):
            names.add(name)
    differences, unknown, comparisons = [], [], []
    for name in sorted(names):
        a, b = left_normalized["fields"][name], right_normalized["fields"][name]
        state = "unknown" if not a["ready"] or not b["ready"] else "equal" if (a["value"], a["unit"]) == (b["value"], b["unit"]) else "different"
        if state == "unknown":
            unknown.append(name)
        if state == "different":
            differences.append(name)
        comparisons.append({"field": name, "result": state, "left": a, "right": b})
    for side, normalized in (("left", left_normalized), ("right", right_normalized)):
        unknown.extend(side + ".sku_attribute:" + blocker["attribute"]
                       for blocker in normalized["sku_attribute_review"]["blockers"])
    status = "mismatch" if differences else "unknown" if unknown else "exact"
    if comparable_review is not None:
        if (not isinstance(comparable_review, dict) or comparable_review.get("status") != "comparable"
                or comparable_review.get("left_sku_key") != left["sku_key"]
                or comparable_review.get("right_sku_key") != right["sku_key"]
                or not all(isinstance(comparable_review.get(k), str) and comparable_review[k].strip()
                           for k in ("reviewer", "reason", "evidence_ref"))
                or not isinstance(comparable_review.get("allowed_mismatch_fields"), list)
                or set(comparable_review["allowed_mismatch_fields"]) != set(differences)
                or not differences or unknown):
            raise ValueError("Comparable review must explicitly approve all known differences for these SKU identities; missing fields cannot be approved")
        status = "comparable"
    packaging_missing = {"left": left_normalized["packaging_missing"], "right": right_normalized["packaging_missing"]}
    return {"schema_version": MATCH_SCHEMA_VERSION, "family": left["family"],
            "left_identity": copy.deepcopy(left["identity"]), "right_identity": copy.deepcopy(right["identity"]),
            "left_sku_key": left["sku_key"], "right_sku_key": right["sku_key"],
            "match_status": status, "match_reason": ["critical_specs_sale_unit_and_reviewed_attributes_equal"] if status == "exact" else
                ["explicit_comparable_review"] if status == "comparable" else ["known_specification_difference"] if differences else ["critical_evidence_missing"],
            "mismatch_fields": differences, "unknown_fields": unknown, "field_comparisons": comparisons,
            "sku_attribute_reviews": {"left": left_normalized["sku_attribute_review"], "right": right_normalized["sku_attribute_review"]},
            "reviewer": comparable_review.get("reviewer") if comparable_review else None,
            "comparable_review": copy.deepcopy(comparable_review),
            "eligible_for_direct_price_comparison": status == "exact", "packaging_ready": not any(packaging_missing.values()),
            "packaging_missing": packaging_missing, "cost_ready": False,
            "cost_blockers": ([] if status == "exact" else ["specification_not_exact"]) +
                (["packaging_evidence_missing"] if any(packaging_missing.values()) else []) + ["quantity_price_logistics_and_fees_not_validated"],
            "warnings": ["Exact means evidence-supported page specification equivalence, not physical quality equivalence",
                         "Cost inputs must be validated by the subsequent quotation/cost stage"]}


def from_exported_sku(sku, family, product=None, catalog=None):
    """Bridge a collector skus.json row into a review template without guessing specs."""
    identity = {"platform": sku.get("platform"), "country_code": sku.get("market", sku.get("country_code")),
                "shop_id": sku.get("shop_id"), "listing_id": sku.get("product_id", sku.get("listing_id")), "sku_id": sku.get("sku_id")}
    record = new_record(family, identity, catalog)
    record["source"] = {key: copy.deepcopy(sku.get(key)) for key in
                        ("captured_at", "source", "url", "evidence_id", "evidence_path", "price", "currency", "purchase_verified")}
    record["unverified_candidates"] = {"sku_attributes": copy.deepcopy(sku.get("attributes", {})),
                                       "sku_name": sku.get("name"), "product_fields": copy.deepcopy((product or {}).get("research_fields", {})),
                                       "reason": "Attribute labels and product-wide claims require explicit canonical field mapping and SKU applicability review"}
    record["raw_sku_attributes"] = copy.deepcopy(sku.get("attributes", {}))
    # These collector fields have explicit units, yet lack SKU-specific source paths.
    # Preserve them as review candidates rather than silently certifying packaging.
    record["unverified_candidates"]["packaging"] = {k: sku.get(k) for k in
        ("package_weight_g", "package_length_cm", "package_width_cm", "package_height_cm")}
    return record


def from_snapshot(snapshot, variant, platform, country_code, family, catalog=None):
    if not any(v is variant for v in snapshot.variants):
        raise ValueError("Variant must belong to supplied snapshot")
    row = {**asdict(variant), "platform": platform, "market": country_code,
           "shop_id": snapshot.shop_id, "product_id": snapshot.product_id,
           "captured_at": snapshot.evidence.captured_at, "source": snapshot.evidence.source,
           "url": snapshot.evidence.final_url, "evidence_id": snapshot.evidence.evidence_id,
           "evidence_path": snapshot.evidence.evidence_path}
    return from_exported_sku(row, family, {"research_fields": snapshot.research_fields}, catalog)


def records_from_run(directory, family, catalog=None):
    directory = Path(directory).resolve()
    skus = json.loads((directory / "skus.json").read_text(encoding="utf-8"))
    products = json.loads((directory / "products.json").read_text(encoding="utf-8"))
    indexed = {(p.get("platform"), p.get("market"), p.get("shop_id"), p.get("product_id")): p for p in products}
    return [from_exported_sku(sku, family, indexed.get((sku.get("platform"), sku.get("market"),
                                                     sku.get("shop_id"), sku.get("product_id"))), catalog) for sku in skus]

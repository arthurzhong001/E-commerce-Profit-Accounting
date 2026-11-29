"""Configurable extraction of seller statements, with exact evidence excerpts."""
import json
import re


def validate_specification_rules(rules):
    if not isinstance(rules, dict) or len(rules) > 40:
        raise ValueError("specification_rules must be an object with at most 40 fields")
    for name, rule in rules.items():
        if not isinstance(name, str) or not isinstance(rule, dict):
            raise ValueError("Invalid specification rule")
        if set(rule) - {"attribute_names", "text_patterns"}:
            raise ValueError("Unknown specification rule option: " + name)
        names = rule.get("attribute_names", [])
        patterns = rule.get("text_patterns", [])
        if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
            raise ValueError("attribute_names must be strings")
        if not isinstance(patterns, list) or len(patterns) > 20:
            raise ValueError("text_patterns must be a bounded list")
        for entry in patterns:
            if (not isinstance(entry, dict) or set(entry) - {"source", "pattern", "value"}
                    or entry.get("source") not in ("title", "description")
                    or not isinstance(entry.get("pattern"), str) or len(entry["pattern"]) > 1000):
                raise ValueError("Invalid specification text pattern")
            try:
                compiled = re.compile(entry["pattern"])
            except re.error as exc:
                raise ValueError("Invalid specification regex: " + name) from exc
            if "value" not in entry and "value" not in compiled.groupindex:
                raise ValueError("Pattern needs a named value group or a literal value")
            if "value" in entry and (entry["value"] is None or isinstance(entry["value"], (dict, list))):
                raise ValueError("Specification literal value must be a non-null scalar")


def extract_specifications(snapshot, rules, response_url, title_field):
    """Product statements never become package measurements or SKU pack counts."""
    validate_specification_rules(rules)
    fields = snapshot.research_fields
    for name, rule in rules.items():
        evidence = []
        accepted_names = {n.casefold() for n in rule.get("attribute_names", [])}
        attrs = fields.get("product_attributes", {}).get("value")
        for i, attr in enumerate(attrs if isinstance(attrs, list) else []):
            if (isinstance(attr, dict) and str(attr.get("name", "")).casefold() in accepted_names
                    and isinstance(attr.get("value"), (str, int, float, bool))):
                evidence.append({"value": attr["value"], "excerpt": str(attr["value"]),
                                 "source": f"{response_url}#data.item.attributes[{i}].value"})
        for entry in rule.get("text_patterns", []):
            source = entry["source"]
            text = snapshot.title if source == "title" else fields.get("description", {}).get("value")
            if not isinstance(text, str):
                continue
            path = "data.item." + title_field if source == "title" else "data.item.description"
            for match in re.finditer(entry["pattern"], text):
                value = entry["value"] if "value" in entry else match.group("value").strip()
                if value is None or value == "":
                    continue
                evidence.append({"value": value, "excerpt": match.group(0), "start": match.start(),
                                 "end": match.end(), "source": response_url + "#" + path})
        values = {json.dumps(e["value"], ensure_ascii=False, sort_keys=True): e["value"] for e in evidence}
        fields[name] = {
            "value": next(iter(values.values())) if len(values) == 1 else None,
            "status": "collected" if len(values) == 1 else "not_verified" if values else "not_returned",
            "scope": "product", "evidence_basis": "seller_statement", "evidence": evidence,
            "source": evidence[0]["source"] if evidence else None,
            "reason": "Conflicting statements; review excerpts" if len(values) > 1 else
                      "Product statement; SKU applicability and packaging remain unverified"}

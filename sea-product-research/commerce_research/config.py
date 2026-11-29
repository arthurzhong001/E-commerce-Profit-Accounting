"""Data-only profiles; market/category settings stay outside the pipeline."""
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List

from .models import MarketProfile


@dataclass
class Job:
    name: str
    market: MarketProfile
    category: Dict[str, Any]
    source: Dict[str, Any]
    adapter: str
    selector: str
    targets: List[str]
    workers: int
    min_interval_seconds: float
    config_dir: Path
    discovery: str = "targets"
    recovery: Dict[str, Any] = field(default_factory=dict)
    platform: str = "shopee"
    adapter_options: Dict[str, Any] = field(default_factory=dict)


def load_job(path: Path) -> Job:
    path = Path(path).resolve()
    raw = json.loads(path.read_text(encoding="utf-8"))
    profiles = json.loads((path.parent / raw["profiles_file"]).read_text(encoding="utf-8"))
    market = MarketProfile(**profiles[raw["market"]])
    if not (len(market.code) == 2 and market.code.isalpha() and market.code.isupper()):
        raise ValueError("Market code must be two uppercase letters")
    if not (len(market.currency) == 3 and market.currency.isalpha() and market.currency.isupper()):
        raise ValueError("Currency must be three uppercase letters")
    if not market.locale or not market.timezone:
        raise ValueError("Market locale and timezone are required")
    targets = raw.get("targets", [])
    discovery = raw.get("discovery", "targets")
    if not isinstance(discovery, str):
        raise ValueError("discovery must name a registered plugin")
    if not isinstance(targets, list) or not all(isinstance(t, str) and t.strip() for t in targets):
        raise ValueError("targets must be a list of nonempty strings")
    if discovery == "targets" and not targets:
        raise ValueError("targets discovery requires at least one target")
    workers = raw.get("workers", 1)
    if isinstance(workers, bool) or not isinstance(workers, int) or not 1 <= workers <= 8:
        raise ValueError("workers must be an integer from 1 to 8")
    interval = raw.get("min_interval_seconds", 2)
    if isinstance(interval, bool) or not isinstance(interval, (int, float)) or not math.isfinite(interval) or interval < 0:
        raise ValueError("min_interval_seconds must be finite and nonnegative")
    source = raw.get("source", {"plugin": "replay"})
    if not isinstance(source, dict) or not isinstance(source.get("plugin"), str):
        raise ValueError("source.plugin is required")
    if source.get("cdp_endpoint_env") and workers != 1:
        raise ValueError("Remote CDP sessions require workers=1")
    for key in ("headless", "require_auth", "check_egress", "enforce_market_egress", "auto_confirm_auth"):
        if key in source and not isinstance(source[key], bool):
            raise ValueError("source." + key + " must be boolean")
    mode = source.get("session_mode", "isolated")
    if mode not in ("isolated", "persistent"):
        raise ValueError("source.session_mode must be isolated or persistent")
    launch_mode = source.get("launch_mode", "playwright")
    if launch_mode not in ("playwright", "native-cdp"):
        raise ValueError("source.launch_mode must be playwright or native-cdp")
    if launch_mode == "native-cdp" and (mode != "persistent" or source.get("cdp_endpoint_env")):
        raise ValueError("native-cdp requires a locally owned persistent profile")
    port = source.get("cdp_port", 0)
    if port != "ephemeral" and (isinstance(port, bool) or not isinstance(port, int) or (port != 0 and not 1024 <= port <= 65535)):
        raise ValueError("cdp_port must be 0, ephemeral, or an integer from 1024 to 65535")
    if source.get("cdp_endpoint_env") and mode == "persistent":
        raise ValueError("CDP and a locally owned persistent profile are separate session modes")
    auth_locator = source.get("authenticated_locator")
    if auth_locator is not None:
        if (not isinstance(auth_locator, dict) or set(auth_locator) != {"role", "name_regex"}
                or not all(isinstance(v, str) and v for v in auth_locator.values())):
            raise ValueError("authenticated_locator requires role and name_regex")
        try:
            re.compile(auth_locator["name_regex"])
        except re.error as exc:
            raise ValueError("Invalid authenticated_locator.name_regex") from exc
    if auth_locator and source.get("authenticated_selector"):
        raise ValueError("Use one authenticated locator or selector")
    if source.get("require_auth") and not (source.get("authenticated_selector") or auth_locator):
        raise ValueError("require_auth requires an authenticated locator or selector")
    if source.get("auto_confirm_auth") and not source.get("require_auth"):
        raise ValueError("auto_confirm_auth requires require_auth and its configured locator")
    entry = source.get("session_entry_path")
    if entry is not None and (not isinstance(entry, str) or not entry.startswith("/") or entry.startswith("//")):
        raise ValueError("session_entry_path must be an absolute path on the configured market origin")
    country = source.get("expected_egress_country")
    if country is not None and (not isinstance(country, str) or not re.fullmatch(r"[A-Z]{2}", country)):
        raise ValueError("expected_egress_country must be two uppercase letters")
    if source.get("require_auth") and workers != 1:
        raise ValueError("Authenticated browser jobs currently require workers=1")
    if source.get('delivery_context_policy','record') not in ('record','strict'):
        raise ValueError('delivery_context_policy must be record or strict')
    language_choice = source.get("initial_language_choice")
    if language_choice is not None and (not isinstance(language_choice, str) or not language_choice.strip()
                                        or len(language_choice) > 80):
        raise ValueError("source.initial_language_choice must be a nonempty language label of at most 80 characters")
    if source["plugin"] == "passive-cdp":
        if mode != "persistent" or source.get("cdp_endpoint_env"):
            raise ValueError("passive-cdp requires a locally owned persistent profile")
        if workers != 1:
            raise ValueError("passive-cdp currently requires workers=1")
        if source.get("check_egress") or source.get("enforce_market_egress") or country:
            raise ValueError("Use browser_preflight for egress checks before a passive-cdp job")
    timeout = source.get("timeout_ms", 30000)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 100 <= timeout <= 120000:
        raise ValueError("timeout_ms must be an integer from 100 to 120000")
    recovery = raw.get("recovery", {})
    if not isinstance(recovery, dict):
        raise ValueError("recovery must be an object")
    attempts = recovery.get("max_attempts", 3)
    if isinstance(attempts, bool) or not isinstance(attempts, int) or not 1 <= attempts <= 5:
        raise ValueError("max_attempts must be an integer from 1 to 5")
    for key, default in (("base_delay_seconds", 1), ("max_backoff_seconds", 30),
                         ("jitter_seconds", 0.5), ("resume_max_age_seconds", 3600)):
        value = recovery.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError("Invalid recovery." + key)
    if recovery.get("max_backoff_seconds", 30) > 60:
        raise ValueError("max_backoff_seconds must not exceed 60; longer cooldowns defer the job")
    if "category" in raw and "category_file" in raw:
        raise ValueError("Use either category or category_file")
    category = (json.loads((path.parent / raw["category_file"]).read_text(encoding="utf-8"))
                if "category_file" in raw else raw.get("category", {"key": "unfiltered"}))
    if not isinstance(category, dict) or not isinstance(category.get("key"), str):
        raise ValueError("category.key is required")
    for rule_key in ("attributes", "attribute_ids"):
        rules = category.get(rule_key, {})
        if not isinstance(rules, dict) or any(
            not isinstance(k, str) or not isinstance(v, list) or not v or
            not all(isinstance(x, str) and x for x in v) for k, v in rules.items()
        ):
            raise ValueError("category." + rule_key + " maps keys to nonempty lists of allowed strings")
    for rule_key in ("research_requirements", "claim_exclusions"):
        rules = category.get(rule_key, {})
        if not isinstance(rules, dict) or any(
                not isinstance(k, str) or not isinstance(v, list) or not v or
                any(x is None or isinstance(x, (dict, list)) for x in v) for k, v in rules.items()):
            raise ValueError("category." + rule_key + " maps field names to nonempty scalar lists")
    if "require_positive_product_sales" in category and not isinstance(category["require_positive_product_sales"], bool):
        raise ValueError("require_positive_product_sales must be boolean")
    if 'require_comparison_group' in category and not isinstance(category['require_comparison_group'],bool):
        raise ValueError('require_comparison_group must be boolean')
    group = category.get('comparison_group')
    if group is not None:
        if (not isinstance(group,dict) or set(group)!={'key','product_claims','sku_attributes'}
                or not isinstance(group['key'],str) or not group['key']):
            raise ValueError('comparison_group needs key, product_claims and sku_attributes')
        for key in ('product_claims','sku_attributes'):
            rules = group[key]
            if not isinstance(rules,dict) or not rules or any(
                    not isinstance(k,str) or not isinstance(v,list) or not v or
                    any(x is None or isinstance(x,(dict,list)) for x in v) for k,v in rules.items()):
                raise ValueError('comparison_group rules must contain nonempty scalar lists')
        if any(not isinstance(x,str) for values in group['sku_attributes'].values() for x in values):
            raise ValueError('comparison_group sku_attributes must be string values')
    for key in ("title_include", "title_exclude", "sku_ids", "keywords", "listing_urls"):
        values = category.get(key, [])
        if not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
            raise ValueError("category." + key + " must be a list of nonempty strings")
    options = raw.get("adapter_options", {})
    if not isinstance(options, dict):
        raise ValueError("adapter_options must be an object")
    from .research import validate_specification_rules
    validate_specification_rules(options.get("specification_rules", {}))
    delivery = market.delivery_context
    if "expected" in delivery:
        expected = delivery["expected"]
        if (not isinstance(expected, dict) or not expected or set(expected) - {"state", "city", "district", "zip_code", "region"}
                or not all(isinstance(v, str) and v for v in expected.values())):
            raise ValueError("delivery_context.expected requires nonempty region fields; exclude precise addresses")
    from .numbers import decimal_text
    from decimal import Decimal
    divisor = options.get("price_divisor")
    if divisor is not None and (decimal_text(divisor) is None or Decimal(str(divisor)) <= 0):
        raise ValueError("price_divisor must be explicitly positive or null (unconfirmed)")
    limit = category.get("discovery_limit", 50)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
        raise ValueError("discovery_limit must be an integer from 1 to 500")
    template = category.get("search_path_template", "/search?keyword={keyword}")
    if not isinstance(template, str) or not template.startswith("/") or "{keyword}" not in template:
        raise ValueError("search_path_template must be a path containing {keyword}")
    for key, default, maximum in (("discovery_pages", 1, 10), ("discovery_page_start", 0, 100)):
        value = category.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or not (1 if key == "discovery_pages" else 0) <= value <= maximum:
            raise ValueError("Invalid category." + key)
    if category.get("discovery_pages", 1) > 1 and ("{page}" not in template or not category.get("keywords")):
        raise ValueError("Multiple discovery pages require keywords and a search_path_template containing {page}")
    scrolls = source.get("listing_scrolls", 0)
    if isinstance(scrolls, bool) or not isinstance(scrolls, int) or not 0 <= scrolls <= 20:
        raise ValueError("listing_scrolls must be an integer from 0 to 20")
    selector = source.get("listing_container_selector")
    if selector is not None and (not isinstance(selector, str) or not selector.strip() or len(selector) > 500):
        raise ValueError("listing_container_selector must be a nonempty CSS selector")
    if source["plugin"] in ("playwright", "passive-cdp"):
        patterns = source.get("response_path_patterns", ["/pdp/", "/item/", "/product/"])
        if not isinstance(patterns, list) or not patterns or not all(isinstance(p, str) and p.startswith("/") for p in patterns):
            raise ValueError("response_path_patterns requires nonempty path prefixes")
        for key, default, maximum in (("max_responses", 50, 500), ("max_response_bytes", 5_000_000, 50_000_000),
                                      ("max_total_response_bytes", 10_000_000, 100_000_000)):
            value = source.get(key, default)
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
                raise ValueError("Invalid source." + key)
    return Job(str(raw.get("name", path.stem)), market, category, source,
               raw.get("adapter", "shopee-item-v1"), raw.get("selector", "attributes"),
               list(dict.fromkeys(t.strip() for t in targets)), workers, float(interval), path.parent, discovery, recovery,
               raw.get("platform", "shopee"), options)

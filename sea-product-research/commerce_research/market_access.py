"""Bounded search/detail access tests, distinct from coverage and seller eligibility."""
import hashlib
import json
import re
import time
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from .config import Job
from .models import MarketProfile
from .pipeline import csv_file, json_file
from .recovery import CaptureFailure
from .registry import Registry


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def safe_url(value):
    """Evidence HTML is retained locally; exported redirect URLs exclude tokens."""
    parts = urlsplit(value or "")
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def load_plan(path):
    path = Path(path).resolve()
    plan = json.loads(path.read_text(encoding="utf-8"))
    if plan.get("schema_version") != "market-probes-v1":
        raise ValueError("Unsupported market probe schema")
    profiles = json.loads((path.parent / plan["profiles_file"]).read_text(encoding="utf-8"))
    official = json.loads((path.parent / plan["official_coverage_file"]).read_text(encoding="utf-8"))
    for country in plan["countries"]:
        if not re.fullmatch(r"[A-Z]{2}", country):
            raise ValueError("Invalid country")
        if country not in plan["keywords"]:
            raise ValueError("Country keyword missing")
        for platform in plan["platforms"]:
            if profiles[platform + "_" + country]["code"] != country:
                raise ValueError("Market profile country mismatch")
    timeout = plan["source"].get("timeout_ms", 18000)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1000 <= timeout <= 60000:
        raise ValueError("Probe timeout must be 1000..60000 ms")
    interval = plan.get("min_interval_seconds", 5)
    if isinstance(interval, bool) or not isinstance(interval, (int, float)) or not 1 <= interval <= 60:
        raise ValueError("Probe interval must be 1..60 seconds")
    return path, plan, profiles, official


def make_job(path, plan, profiles, platform, country):
    options = plan["platforms"][platform]
    source = dict(plan["source"])
    if options.get("listing_container_selector"):
        source["listing_container_selector"] = options["listing_container_selector"]
    key = platform + "_" + country
    source.update(plan.get("source_overrides", {}).get(key, {}))
    word = plan["keywords"][country]
    return Job(name="access-" + key, market=MarketProfile(**profiles[key]),
               category={"key":plan.get("family", "makeup-brush-set"), "keywords":[word["original"]],
                         "attributes":{}, "require_positive_product_sales":False},
               source=source, adapter=options["adapter"], selector="attributes", targets=[],
               workers=1, min_interval_seconds=float(plan.get("min_interval_seconds", 5)),
               config_dir=path.parent, discovery="browser-links", recovery={"max_attempts":1},
               platform=platform,
               adapter_options={"price_divisor":options.get("price_divisors", {}).get(country)})


def save_evidence(directory, page, stage):
    if page is None:
        return None
    directory.mkdir(parents=True, exist_ok=True)
    raw = page.html.encode("utf-8")
    path = directory / (stage + ".html")
    path.write_bytes(raw)
    record = {"captured_at":page.captured_at, "source":page.source,
              "requested_url":safe_url(page.requested_url), "final_url":safe_url(page.final_url),
              "http_status":page.http_status, "html_path":str(path.resolve()),
              "html_sha256":hashlib.sha256(raw).hexdigest(), "diagnostics":page.diagnostics}
    if page.responses:
        body = json.dumps(page.responses, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
        response_path = directory / (stage + ".responses.json")
        response_path.write_bytes(body)
        record.update(responses_path=str(response_path.resolve()), responses_sha256=hashlib.sha256(body).hexdigest())
    if page.screenshot:
        screenshot = directory / (stage + ".png")
        screenshot.write_bytes(page.screenshot)
        record["screenshot_path"] = str(screenshot.resolve())
    json_file(directory / (stage + ".capture.json"), record)
    return record


def field_checks(snapshot, country, expected_currency):
    variants = snapshot.variants
    shipping = [q for v in variants for q in v.shipping_quotes]
    price_count = sum(v.price is not None and v.currency == expected_currency for v in variants)
    def nonnegative(value):
        if value is None or isinstance(value, bool):
            return False
        try:
            number = Decimal(str(value))
            return number.is_finite() and number >= 0
        except (ValueError, InvalidOperation):
            return False
    def usable_shipping(variant, quote):
        single = nonnegative(quote.get("displayed_fee"))
        low, high = quote.get("displayed_fee_min"), quote.get("displayed_fee_max")
        interval = nonnegative(low) and nonnegative(high) and Decimal(str(low)) <= Decimal(str(high))
        return (quote.get("destination_verified") is True and quote.get("bound_to_sku") is True
                and str(quote.get("sku_id")) == variant.sku_id and quote.get("quote_quantity") == 1
                and quote.get("currency") == expected_currency and (single or interval))
    return {
        "product_identity": bool(snapshot.product_id),
        "market_verified":snapshot.observed_market == country,
        "currency_observed":snapshot.currency,
        "currency_verified":snapshot.currency == expected_currency,
        "sku_count":len(variants),
        "sku_ids_available":bool(variants) and all(v.sku_id for v in variants),
        "priced_sku_count":price_count,
        "sku_attributes_count":sum(bool(v.attributes) for v in variants),
        "sales_scope":"product" if snapshot.product_sold_count_raw is not None or snapshot.product_sold_count is not None else "unknown",
        "sku_sales_available":any(v.sold_count is not None and v.sold_count_scope == "sku" for v in variants),
        "destination_bound_shipping_count":sum(q.get("destination_verified") is True for q in shipping),
        "usable_sku_shipping_count":sum(any(usable_shipping(v,q) for q in v.shipping_quotes) for v in variants),
        "shipping_observation_count":len(shipping),
        "purchase_verified":False,
    }


def probe_one(job, search_url, directory, registry):
    """One navigation to search, then at most one actual discovered product."""
    result = {"search_status":"not_attempted", "detail_status":"not_attempted",
              "data_access_status":"not_tested", "product_data_ready":False,
              "field_checks":None, "evidence":{}, "missing_reason":[], "detail_target":None}
    stage, source = "startup", None
    try:
        registry.validate(job)
        adapter = registry.adapters[job.adapter](job)
        with registry.sources[job.source["plugin"]](job) as source:
            stage = "search"
            links = source.listing_links(search_url)
            result["search_status"] = "product_links_observed" if links else "no_product_links_observed"
            result["discovered_count"] = len(links)
            result["evidence"]["search"] = save_evidence(directory, source.last_listing_page, "search")
            if not links:
                result["data_access_status"] = "partial"
                result["missing_reason"].append("detail_not_attempted_no_discovered_product")
                return result
            # IDs are resolved by the platform; never invent a detail target.
            target = registry.platforms[job.platform]().parse_target(links[0], job.market)
            result["detail_target"] = target.url
            stage = "detail"
            page = source.capture(target.url, job.market)
            result["evidence"]["detail"] = save_evidence(directory, page, "detail")
            snapshot = adapter.parse(page)
            checks = result["field_checks"] = field_checks(snapshot, job.market.code, job.market.currency)
            result["detail_status"] = "sku_observed" if snapshot.variants else "no_sku_returned"
            result["product_data_ready"] = bool(checks["product_identity"] and checks["market_verified"] and checks["currency_verified"] and checks["sku_ids_available"]
                                                   and checks["priced_sku_count"] > 0)
            result["data_access_status"] = "partial"
            if not checks["market_verified"]:
                result["missing_reason"].append("observed_market_unconfirmed")
            if not checks["product_identity"] or not checks["sku_ids_available"]:
                result["missing_reason"].append("product_or_sku_identity_missing")
            if not checks["currency_verified"]:
                result["missing_reason"].append("currency_unconfirmed")
            if checks["priced_sku_count"] != checks["sku_count"] or not checks["sku_count"]:
                result["missing_reason"].append("some_or_all_sku_prices_unconfirmed")
            if checks["sku_attributes_count"] != checks["sku_count"]:
                result["missing_reason"].append("sku_specifications_incomplete")
            if checks["sales_scope"] == "unknown":
                result["missing_reason"].append("sales_not_observed")
            if checks["usable_sku_shipping_count"] != checks["sku_count"] or not checks["sku_count"]:
                result["missing_reason"].append("destination_bound_shipping_not_verified")
            if not result["missing_reason"]:
                result["data_access_status"] = "required_fields_observed"
            # Snapshot excludes browser credentials and private session files.
            record = asdict(snapshot)
            record.pop("evidence", None)
            json_file(directory / "product.json", record)
    except Exception as exc:
        kind = exc.kind if isinstance(exc, CaptureFailure) else "local_" + type(exc).__name__
        page = getattr(exc, "page", None)
        if page is not None:
            result["evidence"][stage] = save_evidence(directory, page, stage)
        if stage == "startup":
            result["search_status"] = "not_attempted"
            result["data_access_status"] = "local_runtime_blocked"
        else:
            result[stage + "_status"] = kind
            result["data_access_status"] = "partial" if stage == "detail" else "search_blocked"
        result["failure_stage"] = stage
        result["failure_kind"] = kind
        if stage == "startup":
            from .pipeline import safe_error
            result["runtime_detail"] = safe_error(exc)
        result["missing_reason"].append(stage + ":" + kind)
        if stage != "detail":
            result["missing_reason"].append("detail_not_attempted_search_unavailable")
    return result


def run_probes(plan_path, output_root, countries=None, platforms=None, registry=None, resume=None, progress=None, sleep=time.sleep):
    path, plan, profiles, official = load_plan(plan_path)
    countries = countries or plan["countries"]
    platforms = platforms or list(plan["platforms"])
    if set(countries) - set(plan["countries"]) or set(platforms) - set(plan["platforms"]):
        raise ValueError("Requested country/platform absent from plan")
    fingerprint = hashlib.sha256(json.dumps({"plan":plan,"profiles":profiles,"countries":countries,
                                          "platforms":platforms}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    registry = registry or Registry()
    if resume:
        directory = Path(resume).resolve()
        manifest = json.loads((directory / "run.json").read_text(encoding="utf-8"))
        if manifest["fingerprint"] != fingerprint:
            raise ValueError("Cannot resume a different probe plan")
        rows = json.loads((directory / "coverage.json").read_text(encoding="utf-8"))
    else:
        directory = Path(output_root).resolve() / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8])
        directory.mkdir(parents=True)
        rows = []
        manifest = {"schema_version":"market-access-run-v1","started_at":utc_now(),"fingerprint":fingerprint,
                    "plan_path":str(path),"status":"running","condition":"configured_dedicated_browser_session",
                    "scope":"one_search_and_at_most_one_discovered_product_per_market_platform"}
        json_file(directory / "plan.json", {"plan":plan,"profiles":profiles})
    official_rows = official["records"]
    by_key = {(r["platform"], r["country_code"]):r for r in official_rows}
    completed = {(r["platform"],r["country_code"]) for r in rows}
    json_file(directory / "run.json", manifest)
    json_file(directory / "coverage.json", rows)
    try:
        for country in countries:
            for platform in platforms:
                if (platform, country) in completed:
                    continue  # An attempted blocked test is not silently retried.
                job = make_job(path, plan, profiles, platform, country)
                word = plan["keywords"][country]
                options = plan["platforms"][platform]
                template = options["search_path_template"]
                if not template.startswith("/") or template.startswith("//") or "{keyword}" not in template:
                    raise ValueError("Invalid probe search path template")
                search_url = job.market.origin + template.format(keyword=quote(word["original"], safe=""), country=country.lower())
                record_dir = directory / (platform + "_" + country)
                record_dir.mkdir(exist_ok=True)
                base = dict(by_key.get((platform, country), {}))
                official_checked_at = base.pop("checked_at", None)
                base.update(country_code=country,platform=platform,official_checked_at=official_checked_at,
                            checked_at=utc_now(), search_url=search_url,keyword_original=word["original"],
                            keyword_zh=word["zh"],keyword_language=word["language"],
                            sort_type="default_unverified",page=0,rank=None,is_ad=None,
                            search_path_status=options.get("search_path_status", "unverified"),
                            delivery_destination=asdict(job.market).get("delivery_context", {}),
                            collection_scope=job.source.get("listing_container_selector", "unverified_rendered_product_links"),
                            authentication_condition="prepared_required" if job.source.get("require_auth") else "anonymous_or_existing_dedicated_session")
                if progress:
                    progress({"event":"starting","country":country,"platform":platform})
                result = probe_one(job, search_url, record_dir, registry)
                rows.append({**base, **result, "checked_at":utc_now()})
                json_file(directory / "coverage.json", rows)
                csv_file(directory / "coverage.csv", rows, ["country_code","platform","channel","marketplace_available",
                         "seller_access_status","data_access_status","search_status","detail_status","product_data_ready",
                         "checked_at","missing_reason","field_checks","evidence"])
                if progress:
                    progress({"event":"finished","country":country,"platform":platform,
                              "search_status":result["search_status"],"detail_status":result["detail_status"]})
                sleep(job.min_interval_seconds)
    finally:
        manifest.update(status="attempts_finished" if len(rows) == len(countries)*len(platforms) else "interrupted",
                        finished_at=utc_now(),attempted_markets=len(rows),
                        product_data_ready=sum(r["product_data_ready"] for r in rows),
                        required_fields_observed=sum(r["data_access_status"] == "required_fields_observed" for r in rows),
                        attempts_finished_is_access_success=False)
        json_file(directory / "run.json", manifest)
    return directory, manifest

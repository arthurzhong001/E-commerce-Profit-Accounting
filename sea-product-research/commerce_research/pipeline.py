"""Bounded session reuse, evidence capture, and SKU-level exports."""
import csv
import hashlib
import json
import re
import random
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, fields, replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from .io import atomic_text as _atomic, csv_escape as _csv_escape

from . import SCHEMA_VERSION
from .models import Variant
from .registry import Registry
from .checkpoint import Checkpoint, decode_snapshot, page_metadata
from .recovery import FileLease, failure_for
from .quality import field_report
from .summary import observed_price_summary, shipping_observations
from .selectors import comparison_group_blockers


def safe_error(exc):
    text = re.sub(r"(https?|wss?)://[^\s/@]+:[^\s/@]+@", r"\1://***@", str(exc))
    text = re.sub(r"(?i)(key|token|password|secret)=([^&\s]+)", r"\1=***", text)
    return type(exc).__name__ + ": " + text[:1000]


class RateLimiter:
    def __init__(self, interval):
        self.interval = interval
        self.lock = threading.Lock()
        self.next_at = 0.0
        self.cooldown_until = 0.0

    def wait(self, stop):
        while not stop.is_set():
            with self.lock:
                current = time.monotonic()
                when = max(self.next_at, self.cooldown_until)
                if when <= current:
                    self.next_at = current + self.interval
                    return True
            if stop.wait(min(0.1, when - current)):
                break
        return False

    def defer(self, seconds):
        with self.lock:
            self.cooldown_until = max(self.cooldown_until, time.monotonic() + seconds)


def json_file(path, data):
    with _atomic(str(path)) as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2, allow_nan=False)


def csv_file(path, rows, columns):
    with _atomic(str(path), newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            values = {}
            for key in columns:
                value = row.get(key)
                if isinstance(value, (dict, list)):
                    value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                values[key] = _csv_escape(value)[0]
            writer.writerow(values)


def run(job, output_root, registry=None, resume=None):
    registry = registry or Registry()
    registry.validate(job)
    platform = registry.platforms[job.platform]()
    if resume:
        recorded = Path(resume).resolve() / "discovered.json"
        if not recorded.is_file():
            raise ValueError("Resume directory has no discovered.json")
        discovered = json.loads(recorded.read_text(encoding="utf-8"))
    else:
        discoverer = registry.discoverers[job.discovery]()
        discovered = list(discoverer.discover(job))
    if not discovered:
        raise ValueError("Discovery returned no targets")
    # Canonical product identity prevents equivalent URLs from paying for another fetch.
    targets = []
    seen = set()
    for target in discovered:
        parsed = platform.parse_target(target, job.market)
        if parsed.key not in seen:
            targets.append(target)
            seen.add(parsed.key)
    config = asdict(job)
    config["config_dir"] = str(job.config_dir.resolve())
    fingerprint = hashlib.sha256(json.dumps({"job": config, "targets": targets, "schema": SCHEMA_VERSION},
                                           sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if resume:
        directory = Path(resume).resolve()
        if not (directory / "state.sqlite3").is_file():
            raise ValueError("Resume directory has no state.sqlite3")
        run_id = directory.name
    else:
        run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        directory = Path(output_root).resolve() / run_id
        directory.mkdir(parents=True)
        json_file(directory / "discovered.json", discovered)
        json_file(directory / "discovery.json", getattr(discoverer, "records", []))
    with FileLease(directory / ".run.lock"):
        store = Checkpoint(directory / "state.sqlite3", fingerprint,
                           [(i, platform.parse_target(t, job.market).key, t) for i, t in enumerate(targets)], run_id,
                           job.recovery.get("resume_max_age_seconds", 3600), resume=bool(resume))
        try:
            return _run(job, registry, directory, run_id, discovered, store)
        finally:
            store.close()


def _run(job, registry, directory, run_id, discovered, store):
    evidence_dir = directory / "evidence"
    evidence_dir.mkdir(exist_ok=True)
    limiter = RateLimiter(job.min_interval_seconds)
    source_factory = registry.sources[job.source["plugin"]]
    stop = threading.Event()
    max_attempts = job.recovery.get("max_attempts", 3)
    max_delay = job.recovery.get("max_backoff_seconds", 30)
    tasks = [r for r in store.rows() if r["status"] in ("pending", "retryable_failed")]
    if any(r["next_retry_at"] > time.time() for r in tasks):
        stop.set()  # Explicit resume must respect a server-provided cooldown too.
    # Keep the original slot on resume so its market/account storage state stays the same.
    batches = [(i, [r for r in tasks if r["position"] % job.workers == i]) for i in range(job.workers)]
    batches = [item for item in batches if item[1]]

    def save_page(page, task, number):
        if page is None:
            return None
        page.html_sha256 = hashlib.sha256(page.html.encode("utf-8")).hexdigest()
        body = json.dumps(page.responses, ensure_ascii=False, indent=2, allow_nan=False) if page.responses else None
        page.responses_sha256 = hashlib.sha256(body.encode("utf-8")).hexdigest() if body is not None else ""
        page.evidence_id = hashlib.sha256((page.html_sha256 + ":" + page.responses_sha256).encode()).hexdigest()
        stem = str(task["position"]) + "-attempt-" + str(number) + "-" + page.evidence_id
        path = evidence_dir / (stem + ".html")
        with _atomic(str(path), newline="") as handle:
            handle.write(page.html)
        page.evidence_path = path.relative_to(directory).as_posix()
        if page.responses:
            response_path = evidence_dir / (stem + ".responses.json")
            with _atomic(str(response_path), newline="") as handle:
                handle.write(body)
            page.responses_path = response_path.relative_to(directory).as_posix()
        if page.screenshot:
            path = evidence_dir / (stem + ".png")
            # Unique per attempt; checkpoint only references it after the write completes.
            with path.open("wb") as handle:
                handle.write(page.screenshot)
                handle.flush()
                import os
                os.fsync(handle.fileno())
            page.screenshot_path = path.relative_to(directory).as_posix()
            page.screenshot = None
        return page_metadata(page)

    def worker(item):
        worker_id, batch = item
        if stop.is_set():
            return
        worker_job = replace(job, source={**job.source, "_worker_id": worker_id})
        try:
            adapter = registry.adapters[job.adapter](worker_job)
            with source_factory(worker_job) as source:
                for task in batch:
                    for local_attempt in range(max_attempts):
                        if not limiter.wait(stop):
                            return
                        number = store.begin(task["product_id"])
                        page, evidence, stage = None, None, "capture"
                        try:
                            page = source.capture(task["target"], job.market)
                            evidence = save_page(page, task, number)
                            stage = "parse"
                            snapshot = adapter.parse(page)
                            store.finish(task["product_id"], number, "success", snapshot=snapshot, evidence=evidence)
                            break
                        except Exception as exc:
                            failure = failure_for(exc, stage)
                            if failure.page is not None:
                                evidence = save_page(failure.page, task, number)
                            status = ("needs_attention" if failure.pause_session else "retryable_failed" if failure.retryable
                                      else "not_available" if failure.kind == "product_unavailable" else "failed")
                            delay = min(max_delay, job.recovery.get("base_delay_seconds", 1) * (2 ** local_attempt)
                                        + random.uniform(0, job.recovery.get("jitter_seconds", 0.5)))
                            delay = max(delay, failure.retry_after_seconds or 0)
                            next_retry_at = time.time() + delay if failure.retryable else 0
                            error = {"target": task["target"], "error": safe_error(failure), "kind": failure.kind,
                                     "stage": failure.stage, "retryable": failure.retryable,
                                     "pause_session": failure.pause_session, "evidence": evidence,
                                     "attempt": number, "next_retry_at": next_retry_at}
                            store.finish(task["product_id"], number, status, error=error, evidence=evidence, next_retry_at=next_retry_at)
                            if failure.pause_session or (failure.retryable and delay > max_delay):
                                stop.set()
                                return
                            if not failure.retryable or local_attempt + 1 >= max_attempts:
                                break
                            if hasattr(source, "recover"):
                                source.recover(failure)
                            limiter.defer(delay)
        except Exception as exc:
            failure = failure_for(exc, "startup_or_cleanup")
            store.event({"worker": worker_id, "kind": failure.kind, "error": safe_error(failure)})
            stop.set()

    with ThreadPoolExecutor(max_workers=job.workers) as executor:
        try:
            list(executor.map(worker, batches))
        except BaseException:
            stop.set()
            raise
    task_rows = store.rows()
    history = store.history()
    events = store.events()
    results = [(r["position"], decode_snapshot(json.loads(r["payload"])) if r["status"] == "success" else None,
                json.loads(r["error"]) if r["error"] else
                {"target": r["target"], "kind": "not_attempted", "error": r["status"], "evidence": None}
                if r["status"] != "success" else None) for r in task_rows]
    selector = registry.selectors[job.selector](job.category)
    products, skus, errors = [], [], []
    for _, snapshot, error in results:
        if error:
            errors.append(error)
            continue
        context = {
            "run_id": run_id, "platform": job.platform, "market": job.market.code, "category": job.category["key"],
            "product_id": snapshot.product_id, "shop_id": snapshot.shop_id, "title": snapshot.title,
            "observed_market": snapshot.observed_market,
            "captured_at": snapshot.evidence.captured_at,
            "source": snapshot.evidence.source, "url": snapshot.evidence.final_url,
            "evidence_id": snapshot.evidence.evidence_id, "evidence_path": snapshot.evidence.evidence_path,
        }
        warnings = list(snapshot.warnings)
        if snapshot.observed_market != job.market.code:
            warnings.append("market_unknown" if not snapshot.observed_market else "market_mismatch")
        if not snapshot.evidence.captured_at:
            warnings.append("capture_time_unknown")
        products.append({**context, "record_level": "product", "product_min_price": snapshot.product_min_price,
                         "currency": snapshot.currency, "product_sold_count": snapshot.product_sold_count,
                         "product_sold_count_raw": snapshot.product_sold_count_raw,
                         "research_fields": snapshot.research_fields,
                         "sold_count_scope": "product", "sku_count": len(snapshot.variants), "warnings": warnings})
        for variant in snapshot.variants:
            selection = selector.select(snapshot, variant)
            blockers = list(warnings) + list(selection.reasons)
            blockers += comparison_group_blockers(job.category, snapshot, variant)
            if (job.market.delivery_context.get('expected') and
                    snapshot.research_fields.get('delivery_destination',{}).get('matches_configured_context') is not True):
                blockers.append('delivery_context_unverified')
            if variant.currency != job.market.currency:
                blockers.append("currency_unknown" if not variant.currency else "currency_mismatch")
            if variant.price is None:
                blockers.append("sku_price_missing")
            if variant.stock_available is not True:
                blockers.append("stock_unknown" if variant.stock_available is None else "out_of_stock")
            if selection.status != "matched":
                blockers.append("selection_" + selection.status)
            blockers += variant.warnings
            skus.append({**context, **asdict(variant), "record_level": "sku", "price_scope": "sku",
                         "selection_status": selection.status,
                         "eligible_for_observed_price_comparison": not blockers,
                         "comparison_blockers": list(dict.fromkeys(blockers))})
    eligible = [row for row in skus if row["eligible_for_observed_price_comparison"]]
    lowest = min(eligible, key=lambda row: Decimal(row["price"])) if eligible else None
    unfinished = [r for r in task_rows if r["status"] in ("pending", "running", "needs_attention")]
    status = "paused" if stop.is_set() or unfinished else "failed" if not products else "partial" if errors else "complete"
    quality = field_report(products, skus, errors, events)
    manifest = {
        "schema_version": SCHEMA_VERSION, "run_id": run_id, "job": job.name, "status": status,
        "processed_at": datetime.now(timezone.utc).isoformat(), "market_profile": asdict(job.market),
        "category": job.category, "targets": discovered,
        "plugins": {"source": job.source["plugin"], "adapter": job.adapter, "selector": job.selector, "discovery": job.discovery},
        "counts": {"requested_targets": len(discovered), "unique_products_requested": len(task_rows),
                   "products": len(products), "skus": len(skus),
                   "errors": sum(e.get("kind") != "not_attempted" for e in errors),
                   "deferred_targets": sum(e.get("kind") == "not_attempted" for e in errors),
                   "eligible_skus": len(eligible)},
        "lowest_observed_in_stock_sku_price": None if lowest is None else {
            key: lowest[key] for key in ("shop_id", "product_id", "sku_id", "price", "currency", "evidence_id")},
        "price_summary_scope": "configured_filter_and_observed_stock_only; not checkout-verified or a market-wide minimum",
        "progress": {state: sum(r["status"] == state for r in task_rows) for state in
                     ("pending", "running", "success", "needs_attention", "retryable_failed", "not_available", "failed")},
        "attempts_total": len(history), "session_events": events,
        "acceptance": {"all_targets_parsed": status == "complete",
                       "all_targets_captured_live": status == "complete" and all(
                           p["source"] in ("playwright", "passive-cdp") for p in products),
                       "purchase_verified_skus": sum(row["purchase_verified"] for row in skus),
                       "field_status_counts": quality["status_counts"]},
        "resume_after": max((r["next_retry_at"] for r in task_rows if r["status"] == "retryable_failed"), default=0),
    }
    context_columns = ["run_id", "platform", "market", "category", "product_id", "shop_id", "title", "observed_market", "captured_at", "source", "url", "evidence_id", "evidence_path"]
    product_columns = context_columns + ["record_level", "product_min_price", "currency", "product_sold_count", "product_sold_count_raw", "sold_count_scope", "sku_count", "research_fields", "warnings"]
    sku_columns = context_columns + [f.name for f in fields(Variant)] + ["record_level", "price_scope", "selection_status", "eligible_for_observed_price_comparison", "comparison_blockers"]
    json_file(directory / "products.json", products)
    json_file(directory / "skus.json", skus)
    claims = job.adapter_options.get("specification_rules", {})
    by_product = {(p["shop_id"], p["product_id"]): p for p in products}
    screening = []
    screening_columns = ["shop_id", "product_id", "sku_id", "name", "price", "currency", "stock_available",
                         "product_sold_count_raw", "selection_status", "comparison_blockers", "purchase_verified",
                         "evidence_id", "captured_at", "source"]
    screening_columns += ["product_claim_" + key + suffix for key in claims for suffix in ("", "_status")]
    for sku in skus:
        product = by_product[(sku["shop_id"], sku["product_id"])]
        row = {key: sku.get(key) for key in screening_columns}
        row["product_sold_count_raw"] = product["product_sold_count_raw"]
        for name in claims:
            claim = product["research_fields"].get(name, {})
            row["product_claim_" + name] = claim.get("value")
            row["product_claim_" + name + "_status"] = claim.get("status", "not_parsed")
        screening.append(row)
    json_file(directory / "screening.json", screening)
    csv_file(directory / "screening.csv", screening, screening_columns)
    csv_file(directory / "products.csv", products, product_columns)
    csv_file(directory / "skus.csv", skus, sku_columns)
    json_file(directory / "errors.json", errors)
    json_file(directory / "quality.json", quality)
    json_file(directory / "price_summary.json", observed_price_summary(products, skus))
    shipping_rows = shipping_observations(skus)
    json_file(directory / "shipping_observations.json", shipping_rows)
    if shipping_rows:
        csv_file(directory / "shipping_observations.csv", shipping_rows, list(shipping_rows[0]))
    json_file(directory / "captures.json", [a["evidence"] for a in history if a["evidence"]])
    json_file(directory / "attempts.json", history)
    json_file(directory / "run.json", manifest)  # Written last: presence indicates completed export.
    return directory, manifest

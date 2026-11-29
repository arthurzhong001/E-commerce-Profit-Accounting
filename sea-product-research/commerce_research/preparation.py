"""Manual browser handoff, independent of the product response schema."""
import hashlib
import queue
import threading
import time
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from .pipeline import json_file, safe_error
from .recovery import CaptureFailure
from .registry import Registry
from urllib.parse import urlsplit, urlunsplit


def _wait_for_confirmation(source, directory, status, control_file=None):
    """Keep pumping Playwright events while the user operates the browser."""
    replies = queue.Queue()
    auto_confirm = source.options.get("auto_confirm_auth", False)
    if control_file is None and not auto_confirm:
        def read_reply():
            try:
                input()
                replies.put("ready")
            except (EOFError, OSError):
                replies.put("stop")
        threading.Thread(target=read_reply, daemon=True).start()
    deadline, last_write = time.monotonic() + 600, 0
    while True:
        if source.page.is_closed():
            raise CaptureFailure("browser_closed", "preparation")
        if auto_confirm and source.authenticated():
            return
        action = None
        if control_file is not None and control_file.exists():
            action = control_file.read_text(encoding="utf-8").strip()
        elif control_file is None:
            try:
                action = replies.get_nowait()
            except queue.Empty:
                pass
        if action == "ready":
            return
        if action == "stop":
            raise CaptureFailure("manual_preparation_cancelled", "preparation")
        if action:
            raise ValueError("Preparation control must be ready or stop")
        if time.monotonic() >= deadline:
            raise CaptureFailure("manual_preparation_timeout", "preparation")
        if time.monotonic() - last_write >= 1:
            parsed = urlsplit(source.page.url)
            try:
                dom_health = source.page.locator("html").evaluate("""node => ({
                    title: node.ownerDocument.title,
                    body_text_length: (node.ownerDocument.body?.innerText || '').length,
                    input_fields: node.querySelectorAll('input').length,
                    password_fields: node.querySelectorAll('input[type=password]').length
                })""", timeout=1000)
            except Exception as exc:
                dom_health = {"unavailable": type(exc).__name__}
            json_file(directory / "waiting.json", {
                "status": "awaiting_manual_confirmation", "http_status": status["http"],
                "current_url": urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", "")),
                "captured_product_responses": len(source.responses),
                "auto_confirm_auth": auto_confirm,
                "dom_health": dom_health,
                "egress_check": source.egress_report,
                "network_events": list(source.network_events)})
            last_write = time.monotonic()
        source.page.wait_for_timeout(100)


def prepare_session(job, output_root, confirm=None, registry=None, control_file=None):
    registry = registry or Registry()
    registry.validate(job)
    if not job.targets or job.source["plugin"] != "playwright":
        raise ValueError("Prepare-session needs playwright and a known target")
    control_file = Path(control_file).resolve() if control_file is not None else None
    if control_file is not None and control_file.exists():
        raise ValueError("Use a new preparation control path; stale commands are refused")
    directory = Path(output_root).resolve() / (
        "session-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8])
    directory.mkdir(parents=True)
    prepared = replace(job, source={**job.source, "headless": False, "_preparing_session": True})
    platform = registry.platforms[job.platform]()
    target = job.targets[0]
    expected = platform.parse_target(target, job.market)
    status = {"http": None}
    result = {"status": "failed", "platform": job.platform, "market": job.market.code,
              "target": target, "product_data_validated": False}
    with registry.sources["playwright"](prepared) as source:
        def navigation(response):
            if response.request.is_navigation_request() and response.frame == source.page.main_frame:
                status["http"] = response.status
                # Errors from the pre-login document must not poison the new product document.
                source.responses, source.response_notes, source.response_bytes = [], [], 0

        source.page.on("response", navigation)
        try:
            entry = job.source.get("session_entry_path")
            entry_url = job.market.origin.rstrip("/") + entry if entry else expected.url
            source.page.goto(entry_url, wait_until="domcontentloaded",
                             timeout=job.source.get("timeout_ms", 30000))
            if job.source.get("_validating_existing_profile"):
                print("正在检查专用资料中的已有登录状态。", flush=True)
            elif job.source.get("auto_confirm_auth"):
                print("请在独立浏览器中手工登录；检测到已登录后，程序会自动检查目标商品并保存会话。", flush=True)
            else:
                print("请在独立浏览器中手工完成登录或验证；确认页面已就绪后，再回到终端按Enter。", flush=True)
            print("Session diagnostics:", directory, flush=True)
            if confirm is None:
                _wait_for_confirmation(source, directory, status, control_file)
            else:
                confirm()
            if entry:
                source.page.goto(expected.url, wait_until="domcontentloaded",
                                 timeout=job.source.get("timeout_ms", 30000))
            source.page.wait_for_timeout(100)
            captured = source._snapshot(target, expected.url, status["http"], "manual-session-check")
            source._page_checks(captured)
            try:
                actual = platform.parse_target(captured.final_url, job.market)
            except ValueError as exc:
                raise CaptureFailure("session_target_not_ready", "preparation", pause_session=True) from exc
            if actual.key != expected.key:
                raise CaptureFailure("session_target_mismatch", "preparation", pause_session=True)
            if job.source.get("require_auth"):
                try:
                    source.authenticated_element().wait_for(state="visible", timeout=job.source.get("timeout_ms", 30000))
                except Exception as exc:
                    raise CaptureFailure("auth_required", "preparation", pause_session=True) from exc
            # Manual confirmation prepares a candidate session. Normal capture still checks
            # response identity, currency, SKU data and delivery context on every request.
            source.persist_allowed = True
            source._save_state()
            result.update(status="session_prepared", session_path=str(source.state_path))
        except BaseException as exc:
            source.persist_allowed = False
            result.update(error=safe_error(exc), failure_kind=getattr(exc, "kind", type(exc).__name__))
            raise
        finally:
            captured = source._snapshot(target, expected.url, status["http"], "manual-session-check", screenshot=True)
            files = {"page.html": captured.html.encode("utf-8")}
            from json import dumps
            files["responses.json"] = dumps(captured.responses, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
            if captured.screenshot:
                files["page.png"] = captured.screenshot
            hashes = {}
            for name, body in files.items():
                (directory / name).write_bytes(body)
                hashes[name] = hashlib.sha256(body).hexdigest()
            result.update(final_url=captured.final_url, http_status=captured.http_status,
                          captured_at=captured.captured_at, diagnostics=captured.diagnostics, sha256=hashes)
            json_file(directory / "session-check.json", result)
            print("Session diagnostics:", directory, flush=True)
    return directory

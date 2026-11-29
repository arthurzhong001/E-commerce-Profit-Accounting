"""Collect normal page responses over local CDP, without executing page JavaScript."""
import base64
import http.client
import json
import os
import re
import time
import math
from collections import deque
from html.parser import HTMLParser
from urllib.parse import urlsplit, urlunsplit, urljoin

from .browser_process import NativeChrome
from .io import atomic_text
from .models import CapturedPage
from .recovery import CaptureFailure, FileLease
from .sources import BrowserSource, now, retry_after


def _diagnostic_url(value):
    """Do not retain query, fragment, credentials or opaque data/blob contents."""
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https"):
        return parsed.scheme + ":" if parsed.scheme else ""
    host = parsed.hostname or ""
    if ":" in host:
        host = "[" + host + "]"
    if parsed.port:
        host += ":" + str(parsed.port)
    return urlunsplit((parsed.scheme, host, parsed.path, "", ""))


class _LanguageDialogMarkup(HTMLParser):
    """Inspect text inside a DOM-scoped dialog; never scan raw script contents."""
    LANGUAGES = {"english", "bahasa malaysia", "简体中文", "繁體中文", "ภาษาไทย",
                 "tiếng việt", "bahasa indonesia", "filipino"}

    def __init__(self):
        super().__init__()
        self.text, self.buttons, self.button_text, self.skipping = [], [], None, []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.skipping.append(tag)
        if not self.skipping and tag == "button":
            self.button_text = []

    def handle_endtag(self, tag):
        if self.skipping:
            if self.skipping[-1] == tag:
                self.skipping.pop()
            return
        if tag == "button" and self.button_text is not None:
            self.buttons.append(" ".join(" ".join(self.button_text).split()))
            self.button_text = None

    def handle_data(self, data):
        if not self.skipping:
            self.text.append(data)
            if self.button_text is not None:
                self.button_text.append(data)

    @property
    def language_gate(self):
        text = " ".join(" ".join(self.text).split()).casefold()
        return ("select your language" in text and
                len({name.casefold() for name in self.buttons} & self.LANGUAGES) >= 2)


class CDPClient:
    """Preserve events received while waiting for command replies."""
    def __init__(self, url):
        from websockets.sync.client import connect
        self.ws = connect(url, proxy=None, open_timeout=10, close_timeout=2,
                          max_size=140_000_000)
        self.sequence = 0
        self.events = deque()
        self.methods = set()

    def call(self, method, params=None, timeout=5):
        self.sequence += 1
        sequence = self.sequence
        self.methods.add(method)
        self.ws.send(json.dumps({"id": sequence, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while True:
            message = json.loads(self.ws.recv(timeout=max(0.001, deadline - time.monotonic())))
            if message.get("id") == sequence:
                if "error" in message:
                    # Protocol errors may contain page text; do not export their contents.
                    raise RuntimeError("CDP command failed: " + method)
                return message.get("result", {})
            if "method" in message:
                if len(self.events) >= 10000:
                    raise CaptureFailure("cdp_event_limit", "capture", pause_session=True)
                self.events.append(message)
            if time.monotonic() >= deadline:
                raise TimeoutError("CDP command timeout: " + method)

    def event(self, timeout=0.2):
        if self.events:
            return self.events.popleft()
        try:
            message = json.loads(self.ws.recv(timeout=timeout))
        except TimeoutError:
            return None
        return message if "method" in message else None


class PassiveCDPSource(BrowserSource):
    """Reuse profile paths and page checks, with an independent CDP transport.

    No Playwright connection, Runtime domain, JS evaluation or DOM polling before
    the product response. DOM/AX are read after response readiness, or on failure.
    """
    def __init__(self, job, platform, adapter):
        super().__init__(job, platform, adapter)
        self.client = None
        self.launch_mode = "passive-cdp"
        self.final_url = None

    def __enter__(self):
        try:
            self.lease = FileLease(self.state_path.with_suffix(".lock"))
            self.lease.__enter__()
            saved = None
            if self.state_path.exists():
                try:
                    saved = json.loads(self.state_path.read_text(encoding="utf-8"))
                    if (saved.get("market"), saved.get("origin"), saved.get("platform"),
                            saved.get("session_mode")) != (
                            self.market.code, self.market.origin, self.platform_key, "persistent"):
                        raise ValueError("Session scope mismatch")
                except (ValueError, AttributeError) as exc:
                    raise CaptureFailure("invalid_session_state", "startup", pause_session=True) from exc
            if self.options.get("require_auth") and saved is None:
                raise CaptureFailure("session_not_prepared", "startup", pause_session=True)
            if saved is not None and not self.profile_path.is_dir():
                raise CaptureFailure("persistent_profile_missing", "startup", pause_session=True)
            self.native_process = NativeChrome(self.options.get("executable_path"), self.profile_path,
                                               self.options.get("headless", False),
                                               self.options.get("cdp_port", "ephemeral"))
            endpoint = urlsplit(self.native_process.start())
            connection = http.client.HTTPConnection(endpoint.hostname, endpoint.port, timeout=5)
            try:
                connection.request("PUT", "/json/new?about:blank")
                reply = connection.getresponse()
                if reply.status != 200:
                    raise RuntimeError("Cannot create browser page")
                tab = json.loads(reply.read(65536))
            finally:
                connection.close()
            websocket = urlsplit(tab["webSocketDebuggerUrl"])
            if websocket.hostname != "127.0.0.1" or websocket.port != endpoint.port:
                raise ValueError("Unexpected local debugger endpoint")
            self.client = CDPClient(tab["webSocketDebuggerUrl"])
            self.client.call("Network.enable", {
                # CDP also buffers documents/scripts. Capture budgets are enforced below;
                # a tiny export budget must not truncate bodies before we can classify them.
                "maxTotalBufferSize": max(20_000_000, self.options.get("max_response_bytes", 5_000_000) * 2),
                "maxResourceBufferSize": self.options.get("max_response_bytes", 5_000_000)})
            self.client.call("Page.enable")
            if saved:
                self._restore_cookies(saved)
            return self
        except BaseException as exc:
            self.__exit__(None, None, None)
            if isinstance(exc, Exception) and not isinstance(exc, CaptureFailure):
                raise CaptureFailure("browser_startup_failed", "startup", pause_session=True,
                                     detail=type(exc).__name__) from exc
            raise

    def _cookies(self):
        return self.client.call("Network.getCookies", {"urls": [self.market.origin]})["cookies"]

    def _restore_cookies(self, saved):
        cookies = saved.get("session_cookies", [])
        host = urlsplit(self.market.origin).hostname
        if not isinstance(cookies, list) or any(
                not isinstance(c, dict) or c.get("expires") != -1
                or c.get("domain", "").lstrip(".") != host for c in cookies):
            raise CaptureFailure("invalid_session_state", "startup", pause_session=True)
        keys = {(c["name"], c["domain"].lstrip("."), c["path"]) for c in self._cookies()}
        allowed = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")
        missing = [{k: v for k, v in c.items() if k in allowed} for c in cookies
                   if (c["name"], c["domain"].lstrip("."), c["path"]) not in keys]
        if missing:
            self.client.call("Network.setCookies", {"cookies": missing})

    def _save_state(self):
        saved = {"market": self.market.code, "origin": self.market.origin, "platform": self.platform_key,
                 "saved_at": now(), "session_mode": "persistent",
                 "auth_verified_at": now() if self.options.get("require_auth") else None,
                 "session_cookies": [{k: v for k, v in c.items() if k in (
                     "name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")}
                     for c in self._cookies() if c.get("session") or c.get("expires") == -1]}
        with atomic_text(self.state_path) as handle:
            json.dump(saved, handle, ensure_ascii=False)
        os.chmod(self.state_path, 0o600)

    def __exit__(self, *args):
        # Save immediately after a successful capture, never overwrite state after rejection.
        if self.client:
            try:
                self.client.call("Browser.close", timeout=2)
            except Exception:
                pass
            try:
                self.client.ws.close()
            except Exception:
                pass
            self.client = None
        if self.native_process:
            try:
                if self.native_process.process:
                    self.native_process.process.wait(timeout=5)
            except Exception:
                pass
            finally:
                self.native_process.close()
                self.native_process = None
        if self.lease:
            self.lease.__exit__(None, None, None)
            self.lease = None

    def _visible(self, selector):
        if not selector:
            return False
        root = self.client.call("DOM.getDocument", {"depth": 0})["root"]["nodeId"]
        node = self.client.call("DOM.querySelector", {"nodeId": root, "selector": selector})["nodeId"]
        if not node:
            return False
        try:
            box = self.client.call("DOM.getBoxModel", {"nodeId": node})["model"]
            return box["width"] > 0 and box["height"] > 0
        except RuntimeError:
            return False

    def authenticated(self):
        selector = self.options.get("authenticated_selector")
        if selector:
            return self._visible(selector)
        locator = self.options.get("authenticated_locator")
        if not locator:
            return False
        nodes = self.client.call("Accessibility.getFullAXTree")["nodes"]
        return any(not node.get("ignored") and node.get("role", {}).get("value") == locator["role"]
                   and re.search(locator["name_regex"], node.get("name", {}).get("value", ""))
                   for node in nodes)

    def _snapshot(self, target, requested_url, status, stage, screenshot=False):
        diagnostics = {"stage": stage, "response_notes": list(self.response_notes),
                       "network_events": list(self.network_events), "session_mode": "persistent",
                       "launch_mode": "passive-cdp", "javascript_evaluation_used": False,
                       "market_locale_timezone_emulated": False}
        if stage == "discovery":
            diagnostics.update(getattr(self, "_listing_diagnostics", {}))
        content, final_url = "", self.final_url or requested_url
        try:
            tree = self.client.call("Page.getFrameTree", timeout=3)
            final_url = tree["frameTree"]["frame"]["url"]
            document = self.client.call("DOM.getDocument", {"depth": 0}, timeout=3)
            content = self.client.call("DOM.getOuterHTML", {"nodeId": document["root"]["nodeId"]}, timeout=3)["outerHTML"]
        except Exception as exc:
            diagnostics["html_unavailable"] = type(exc).__name__
        captured = CapturedPage(target, requested_url, final_url, content, now(), "passive-cdp", status,
                                responses=list(self.responses), diagnostics=diagnostics)
        if screenshot:
            try:
                captured.screenshot = base64.b64decode(self.client.call(
                    "Page.captureScreenshot", {"format": "png"}, timeout=3)["data"])
            except Exception:
                diagnostics["screenshot_unavailable"] = True
        diagnostics["cdp_methods"] = sorted(self.client.methods) if self.client else []
        return captured

    def capture(self, target, market):
        url = self.platform.parse_target(target, market).url
        self.responses, self.response_notes, self.network_events = [], [], []
        self.response_bytes, self.final_url = 0, url
        self.client.events.clear()
        pending, status, stage = {}, None, "navigation"
        budget = self.options.get("timeout_ms", 30000) / 1000
        deadline = time.monotonic() + budget
        try:
            navigation = self.client.call("Page.navigate", {"url": url}, timeout=budget)
            if navigation.get("errorText"):
                raise CaptureFailure("network_error", stage, retryable=True)
            loader = navigation.get("loaderId")
            stage = "readiness"
            ready = False
            # Some adapters consume an explicit public HTML hydration contract.
            # Keep that opt-in: Shopee still waits for its own product response.
            html_adapter = bool(getattr(self.adapter, "supports_html_payload", False))
            last_html_read = time.monotonic()
            while time.monotonic() < deadline:
                if html_adapter and status is not None and time.monotonic() - last_html_read >= 1:
                    last_html_read = time.monotonic()
                    candidate = self._snapshot(target, url, status, stage)
                    self._page_checks(candidate)
                    try:
                        snapshot = self.adapter.parse(candidate)
                        ready = bool(snapshot.variants)
                    except CaptureFailure as failure:
                        if failure.kind not in ("unsupported_payload", "response_product_id_mismatch"):
                            raise
                    if ready:
                        break
                event = self.client.event(min(0.2, max(0.001, deadline - time.monotonic())))
                if not event:
                    continue
                method, params = event["method"], event.get("params", {})
                if method == "Page.frameNavigated" and not params["frame"].get("parentId"):
                    self.final_url = params["frame"]["url"]
                    if re.search(r"/(?:buyer/)?(?:verify|captcha|login|signin)(?:[/\?#]|$)", self.final_url):
                        check = CapturedPage(target, url, self.final_url, "", now(), "passive-cdp", status)
                        self._page_checks(check)
                elif method == "Network.responseReceived":
                    if loader and params.get("loaderId") != loader:
                        continue  # Do not leak the previous product's late responses into this target.
                    response = params["response"]
                    parsed = urlsplit(response["url"])
                    safe_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
                    if len(self.network_events) < 200 and params.get("type") in ("Document", "Fetch", "XHR"):
                        self.network_events.append({"url": safe_url, "status": int(response["status"]),
                                                    "resource_type": params["type"], "at": now()})
                    headers = {k.lower(): v for k, v in response.get("headers", {}).items()}
                    if params.get("type") == "Document":
                        status = int(response["status"])
                        if status == 429:
                            raise CaptureFailure("rate_limited", retryable=True,
                                                 retry_after_seconds=retry_after(headers.get("retry-after")))
                        if status >= 400:
                            check = CapturedPage(target, url, self.final_url, "", now(), "passive-cdp", status)
                            self._page_checks(check)
                    if (parsed.scheme + "://" + parsed.netloc != market.origin.rstrip("/")
                            or params.get("type") not in ("Fetch", "XHR")
                            or not any(p in parsed.path for p in self.options.get(
                                "response_path_patterns", ["/pdp/", "/item/", "/product/"]))):
                        continue
                    metadata = {"url": safe_url, "status": int(response["status"]),
                                "retry_after_seconds": retry_after(headers.get("retry-after"))}
                    code = metadata["status"]
                    if code == 429:
                        raise CaptureFailure("rate_limited", retryable=True,
                                             retry_after_seconds=metadata["retry_after_seconds"])
                    if code in (401, 403):
                        raise CaptureFailure("access_denied", pause_session=True)
                    if code >= 500:
                        raise CaptureFailure("server_error", retryable=True)
                    if "json" not in response.get("mimeType", "").lower():
                        continue
                    if len(pending) + len(self.responses) >= self.options.get("max_responses", 50):
                        if "response_count_limit" not in self.response_notes:
                            self.response_notes.append("response_count_limit")
                        continue
                    pending[params["requestId"]] = metadata
                elif method == "Network.loadingFailed":
                    if params["requestId"] in pending:
                        pending.pop(params["requestId"])
                        self.response_notes.append("response_loading_failed")
                elif method == "Network.loadingFinished" and params["requestId"] in pending:
                    metadata = pending.pop(params["requestId"])
                    maximum = self.options.get("max_response_bytes", 5_000_000)
                    # Avoid transferring known oversize bodies. Check decoded size as well.
                    if params.get("encodedDataLength", 0) > maximum:
                        self.response_notes.append("response_size_limit")
                        continue
                    body = self.client.call("Network.getResponseBody", {"requestId": params["requestId"]},
                                            timeout=max(0.001, min(5, deadline - time.monotonic())))
                    raw = base64.b64decode(body["body"]) if body.get("base64Encoded") else body["body"].encode("utf-8")
                    if len(raw) > maximum:
                        self.response_notes.append("response_size_limit")
                        continue
                    if self.response_bytes + len(raw) > self.options.get("max_total_response_bytes", 10_000_000):
                        self.response_notes.append("total_response_size_limit")
                        continue
                    self.response_bytes += len(raw)
                    try:
                        data = json.loads(raw)
                    except ValueError:
                        self.response_notes.append("invalid_json_response")
                        continue
                    self.responses.append({**metadata, "body": data})
                    candidate = CapturedPage(target, url, self.final_url, "", now(), "passive-cdp", status,
                                             responses=list(self.responses))
                    try:
                        snapshot = self.adapter.parse(candidate)
                        ready = bool(snapshot.variants)
                    except CaptureFailure as failure:
                        if failure.kind not in ("unsupported_payload", "response_product_id_mismatch"):
                            raise
                    if ready:
                        break
            captured = self._snapshot(target, url, status, stage)
            self._page_checks(captured)
            if html_adapter and not ready:
                # A final bounded read covers hydration arriving near the deadline.
                snapshot = self.adapter.parse(captured)
                ready = bool(snapshot.variants)
            if not ready:
                raise CaptureFailure("product_response_missing", stage)
            # Read auth only after the valid response; give the page time to render its header.
            while self.options.get("require_auth") and not self.authenticated():
                if time.monotonic() >= deadline:
                    raise CaptureFailure("auth_required", stage, pause_session=True)
                self.client.event(0.1)
            if self.market.delivery_context:
                captured.diagnostics['delivery_context_check'] = self._check_response_delivery(snapshot)
            captured.diagnostics.update(startup_check="passed", cdp_methods=sorted(self.client.methods))
            self._save_state()
            return captured
        except Exception as exc:
            failure = exc if isinstance(exc, CaptureFailure) else CaptureFailure(
                "navigation_timeout" if isinstance(exc, TimeoutError) and stage == "navigation" else
                "network_error" if isinstance(exc, (TimeoutError, ConnectionError)) else "browser_operation_error",
                stage, retryable=isinstance(exc, (TimeoutError, ConnectionError)), detail=type(exc).__name__)
            initial_kind = failure.kind
            if failure.kind == "platform_access_rejected":
                # The response can precede the page's own redirect. Preserve its
                # final login/verification state without sending another navigation.
                settle = time.monotonic() + 1.5
                while time.monotonic() < settle:
                    self.client.event(min(0.1, max(0.001, settle - time.monotonic())))
            page = self._snapshot(target, url, status, stage, screenshot=True)
            page.diagnostics["initial_failure_kind"] = initial_kind
            try:
                self._page_checks(page)
            except CaptureFailure as access:
                if access.pause_session:
                    failure = access
            failure.page = page
            if failure is exc:
                raise
            raise failure from exc

    def recover(self, failure):
        self.__exit__(None, None, None)
        self.__enter__()

    def _listing_network_event(self, event, requests, frame_id, loader):
        """Record only bounded, redacted diagnostics; do not fetch response bodies."""
        method, params = event.get("method"), event.get("params", {})
        request_id = params.get("requestId")
        relevant = {"Document", "XHR", "Fetch", "Script"}
        if method == "Network.requestWillBeSent":
            if params.get("type") in relevant and len(requests) < 400:
                requests[request_id] = {"url": _diagnostic_url(params.get("request", {}).get("url", "")),
                                        "resource_type": params.get("type"), "frame_id": params.get("frameId"),
                                        "loader_id": params.get("loaderId")}
            return None
        if method not in ("Network.responseReceived", "Network.loadingFailed", "Network.loadingFinished"):
            return None
        metadata = requests.get(request_id, {})
        kind = params.get("type", metadata.get("resource_type"))
        if kind not in relevant:
            return None
        response = params.get("response", {})
        frame = params.get("frameId", metadata.get("frame_id"))
        event_loader = params.get("loaderId", metadata.get("loader_id"))
        main_document = bool(kind == "Document" and frame_id and frame == frame_id
                             and (not loader or event_loader == loader))
        item = {"event": method.split(".", 1)[1], "url": _diagnostic_url(response.get("url", metadata.get("url", ""))),
                "resource_type": kind, "main_document": main_document, "at": now()}
        status = None
        if method == "Network.responseReceived":
            status = int(response["status"])
            item["status"] = status
            if request_id not in requests and len(requests) < 400:
                requests[request_id] = {"url": item["url"], "resource_type": kind,
                                        "frame_id": frame, "loader_id": event_loader}
        elif method == "Network.loadingFailed":
            error = re.fullmatch(r"net::ERR_[A-Z0-9_]+", params.get("errorText", ""))
            item["error_code"] = error.group() if error else "network_loading_failed"
            item["canceled"] = params.get("canceled") is True
            blocked = params.get("blockedReason")
            if isinstance(blocked, str) and re.fullmatch(r"[a-zA-Z_-]{1,64}", blocked):
                item["blocked_reason"] = blocked
            requests.pop(request_id, None)
        else:
            requests.pop(request_id, None)
        diagnostics = self._listing_diagnostics
        counter = item["event"] + ":" + kind
        counts = diagnostics.setdefault("network_event_counts", {})
        counts[counter] = counts.get(counter, 0) + 1
        if len(self.network_events) < 200:
            self.network_events.append(item)
        else:
            diagnostics["network_events_truncated"] = True
        return status if main_document and method == "Network.responseReceived" else None

    def _initial_language_dialog(self, deadline, allow_click=True):
        """Click one explicitly configured language on a clear main-document gate."""
        choice = self.options.get("initial_language_choice")
        if choice is not None and (not isinstance(choice, str) or not choice.strip() or len(choice) > 64):
            raise ValueError("initial_language_choice must be a nonempty language label")
        def call(method, params):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Language dialog inspection deadline")
            return self.client.call(method, params, timeout=min(1, remaining))
        root = call("DOM.getDocument", {"depth": 0})["root"]["nodeId"]
        # DOM queries are limited to this main document, never iframe documents.
        nodes = call("DOM.querySelectorAll", {"nodeId": root, "selector": '[role="dialog"]'})["nodeIds"]
        for node in nodes[:3]:
            try:
                box = call("DOM.getBoxModel", {"nodeId": node})["model"]
                if box["width"] <= 0 or box["height"] <= 0:
                    continue
                markup = _LanguageDialogMarkup()
                markup.feed(call("DOM.getOuterHTML", {"nodeId": node})["outerHTML"])
                if not markup.language_gate:
                    continue
            except RuntimeError:
                continue  # Detached/hidden dialogs are not grounds for a click.
            diagnostics = self._listing_diagnostics.setdefault("initial_language_selection", {})
            diagnostics["detected"] = True
            diagnostics.setdefault("click_attempts", 0)
            if not choice or not allow_click or diagnostics["click_attempts"]:
                return True
            if markup.buttons.count(choice) != 1:
                diagnostics["status"] = "configured_choice_not_unique"
                return True
            buttons = call("DOM.querySelectorAll", {"nodeId": node, "selector": "button"})["nodeIds"]
            for button in buttons[:12]:
                try:
                    current = _LanguageDialogMarkup()
                    current.feed(call("DOM.getOuterHTML", {"nodeId": button})["outerHTML"])
                    if current.buttons != [choice]:
                        continue
                    shape = call("DOM.getBoxModel", {"nodeId": button})["model"]
                    quad = shape.get("content", [])
                    if shape["width"] <= 0 or shape["height"] <= 0 or len(quad) != 8:
                        continue
                    x, y = sum(quad[::2]) / 4, sum(quad[1::2]) / 4
                    if not math.isfinite(x) or not math.isfinite(y):
                        continue
                    diagnostics.update(choice=choice, click_attempts=1, status="click_attempted")
                    for event_type in ("mouseMoved", "mousePressed", "mouseReleased"):
                        params = {"type": event_type, "x": x, "y": y}
                        if event_type != "mouseMoved":
                            params.update(button="left", clickCount=1)
                        call("Input.dispatchMouseEvent", params)
                    diagnostics["status"] = "clicked"
                    return True
                except RuntimeError:
                    if diagnostics["click_attempts"]:
                        diagnostics["status"] = "click_failed"
                        return True
            diagnostics["status"] = "configured_choice_unavailable"
            return True
        return False

    def listing_links(self, url):
        """Read rendered anchors and optionally scroll using ordinary browser input."""
        from .urls import origin
        if origin(url) != origin(self.market.origin):
            raise ValueError("Listing origin differs from market")
        class Links(HTMLParser):
            def __init__(self):
                super().__init__()
                self.hrefs = []
            def handle_starttag(self, tag, attrs):
                if tag == "a":
                    href = dict(attrs).get("href")
                    if href:
                        self.hrefs.append(href)
        self.responses, self.response_notes, self.network_events = [], [], []
        self.final_url = url
        self.client.events.clear()
        self._listing_diagnostics = {"network_event_collection": "enabled", "network_event_limit": 200,
                                     "network_events_truncated": False, "network_event_counts": {}}
        timeout = self.options.get("timeout_ms", 30000) / 1000
        deadline = time.monotonic() + timeout
        links, scrolls, last_read = {}, 0, 0
        last_change, last_scroll, container_seen = time.monotonic(), 0, False
        container_selector = self.options.get("listing_container_selector")
        status, loader, frame_id = None, None, None
        requests = {}
        language_visible = False
        try:
            # Get the main frame before navigation, so a timed-out navigation
            # cannot cause a later iframe 403 to masquerade as the top document.
            frame_id = self.client.call("Page.getFrameTree", timeout=min(3, timeout))["frameTree"]["frame"]["id"]
            navigation = self.client.call("Page.navigate", {"url": url}, timeout=max(0.001, deadline - time.monotonic()))
            if navigation.get("errorText"):
                raise CaptureFailure("network_error", "discovery", retryable=True)
            loader = navigation.get("loaderId")
            frame_id = navigation.get("frameId", frame_id)
            while time.monotonic() < deadline:
                event = self.client.event(0.1)
                if event:
                    response_status = self._listing_network_event(event, requests, frame_id, loader)
                    if response_status is not None:
                        status = response_status
                    if event["method"] == "Page.frameNavigated" and not event.get("params", {}).get("frame", {}).get("parentId"):
                        self.final_url = event["params"]["frame"]["url"]
                    elif event["method"] == "Page.domContentEventFired":
                        self._listing_diagnostics["dom_content_event_seen"] = True
                if time.monotonic() - last_read < 0.5:
                    continue
                last_read = time.monotonic()
                page = self._snapshot(url, url, status, "discovery")
                self._page_checks(page)
                language_visible = self._initial_language_dialog(deadline)
                self._listing_diagnostics["language_gate_visible"] = language_visible
                if language_visible:
                    continue
                content = page.html
                if container_selector:
                    root = self.client.call("DOM.getDocument", {"depth": 0})["root"]["nodeId"]
                    node = self.client.call("DOM.querySelector", {"nodeId": root, "selector": container_selector})["nodeId"]
                    if not node:
                        continue
                    container_seen = True
                    content = self.client.call("DOM.getOuterHTML", {"nodeId": node})["outerHTML"]
                parser = Links()
                parser.feed(content)
                previous = len(links)
                for href in parser.hrefs:
                    try:
                        parsed = self.platform.parse_target(urljoin(page.final_url, href), self.market)
                        links.setdefault(parsed.key, parsed.url)
                    except ValueError:
                        pass
                if len(links) != previous:
                    last_change = time.monotonic()
                # An ad can render before the real grid. Wait for scoped links,
                # and allow lazy cards to settle after the last browser scroll.
                if (links and scrolls >= self.options.get("listing_scrolls", 0)
                        and time.monotonic() - max(last_change, last_scroll) >= 1):
                    if not self.options.get("require_auth") or self.authenticated():
                        page.diagnostics["listing_collection_scope"] = container_selector or "all_rendered_product_links"
                        self.last_listing_page = page
                        self._save_state()
                        return list(links.values())
                if links and scrolls < self.options.get("listing_scrolls", 0):
                    self.client.call("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": 250, "y": 300,
                                                                "deltaX": 0, "deltaY": 650})
                    scrolls += 1
                    last_scroll = time.monotonic()
            if language_visible:
                raise CaptureFailure("language_selection_required", "discovery", pause_session=True)
            if container_selector and not container_seen:
                self._listing_diagnostics["render_timeout_reason"] = "listing_result_container_missing"
                raise CaptureFailure("render_timeout", "discovery")
            raise CaptureFailure("auth_required" if links and self.options.get("require_auth") else
                                 "listing_links_missing", "discovery", pause_session=bool(links))
        except Exception as exc:
            # Commands preserve events received before their reply/timeout.
            # Drain only already queued events; do not create a retry/navigation.
            while self.client.events:
                response_status = self._listing_network_event(self.client.events.popleft(), requests, frame_id, loader)
                if response_status is not None:
                    status = response_status
            failure = exc if isinstance(exc, CaptureFailure) else CaptureFailure(
                "render_timeout" if isinstance(exc, TimeoutError) else "listing_capture_failed", "discovery", detail=type(exc).__name__)
            if isinstance(exc, TimeoutError):
                self._listing_diagnostics["render_timeout_reason"] = "navigation_or_dom_read_deadline"
            page = self._snapshot(url, url, status, "discovery", screenshot=True)
            while self.client.events:
                response_status = self._listing_network_event(self.client.events.popleft(), requests, frame_id, loader)
                if response_status is not None:
                    status = response_status
            page.http_status = status
            page.diagnostics["network_events"] = list(self.network_events)
            try:
                self._page_checks(page)
            except CaptureFailure as access:
                # Access restrictions on the top document take priority over
                # rendering/language diagnosis; subframe failures never set status.
                if access.pause_session or status is not None and status >= 400:
                    failure = access
            if failure.kind in ("render_timeout", "listing_result_container_missing", "listing_links_missing"):
                try:
                    # A final inspection diagnoses a gate that arrived at the
                    # deadline, but never clicks it or extends the task deadline.
                    if self._initial_language_dialog(time.monotonic() + 0.5, allow_click=False):
                        self._listing_diagnostics["language_gate_visible"] = True
                        failure = CaptureFailure("language_selection_required", "discovery", pause_session=True)
                except (TimeoutError, RuntimeError):
                    pass
            page.diagnostics.update(self._listing_diagnostics)
            failure.page = page
            if failure is exc:
                raise
            raise failure from exc

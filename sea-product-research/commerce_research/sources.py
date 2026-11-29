"""Browser session management reused from our own code; no third-party Shopee implementation."""
import json
import math
import os
import re
import time
from pathlib import Path
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit, urlunsplit, urljoin, parse_qs

from .models import CapturedPage
from .recovery import CaptureFailure, FileLease
from .io import atomic_text as _atomic


def now():
    return datetime.now(timezone.utc).isoformat()


def retry_after(raw):
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        try:
            date = parsedate_to_datetime(raw)
            date = date if date.tzinfo else date.replace(tzinfo=timezone.utc)
            seconds = (date - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None
    return max(0, seconds) if math.isfinite(seconds) else None


class BrowserSource:
    """Market-scoped storage state, semantic readiness and evidence-rich failures."""
    def __init__(self, job, platform, adapter):
        self.platform = platform
        self.platform_key = job.platform
        self.adapter = adapter
        self.responses = []
        self.response_notes = []
        self.response_bytes = 0
        self.network_events = []
        self.options = job.source
        self.market = job.market
        self.session_mode = self.options.get("session_mode", "isolated")
        self.launch_mode = self.options.get("launch_mode", "playwright")
        self.native_process = None
        self.runtime_report = None
        if self.session_mode not in ("isolated", "persistent"):
            raise ValueError("Unknown session_mode")
        session_id = self.options.get("session_id", "default")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", session_id):
            raise ValueError("session_id must contain only letters, digits, underscore or dash")
        root = (job.config_dir / self.options.get("session_dir", ".research-sessions")).resolve()
        self.state_path = root / job.platform / self.market.code / session_id / ("worker-" + str(self.options.get("_worker_id", 0)) + ".json")
        self.profile_path = self.state_path.with_suffix(".profile")
        self.egress_report = None
        self.driver = self.browser = self.context = self.page = self.lease = None
        self.owns_context = False
        self.persist_allowed = False

    def __enter__(self):
        from playwright.sync_api import sync_playwright
        try:
            self.lease = FileLease(self.state_path.with_suffix(".lock"))
            self.lease.__enter__()
            self.driver = sync_playwright().start()
            endpoint_env = self.options.get("cdp_endpoint_env")
            if endpoint_env:
                endpoint = os.environ.get(endpoint_env)
                if not endpoint:
                    raise CaptureFailure("session_not_configured", "startup", pause_session=True)
                self.browser = self.driver.chromium.connect_over_cdp(endpoint)
                if not self.browser.contexts:
                    raise ValueError("Remote browser has no existing context")
                self.context = self.browser.contexts[0]
                self.owns_context = False
            else:
                state, saved = None, None
                if self.state_path.exists():
                    try:
                        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
                        if saved["market"] != self.market.code or saved.get("origin") != self.market.origin or saved.get("platform") != self.platform_key:
                            raise ValueError("market mismatch")
                        if saved.get("session_mode", "isolated") != self.session_mode:
                            raise ValueError("session mode mismatch")
                        if self.session_mode == "isolated":
                            state = saved["storage_state"]
                    except (ValueError, KeyError) as exc:
                        raise CaptureFailure("invalid_session_state", "startup", pause_session=True) from exc
                if self.options.get("require_auth") and saved is None and not (
                        self.options.get("_preparing_session") or self.options.get("_diagnostic")):
                    raise CaptureFailure("session_not_prepared", "startup", pause_session=True,
                                         detail="Run --prepare-session once for this platform, market and session_id")
                launch = {"headless": self.options.get("headless", True),
                          "executable_path": self.options.get("executable_path")}
                context = {"locale": self.market.locale, "timezone_id": self.market.timezone}
                if self.session_mode == "persistent":
                    if saved is not None and not self.profile_path.is_dir():
                        raise CaptureFailure("persistent_profile_missing", "startup", pause_session=True)
                    from .browser_process import ensure_profile_owner
                    ensure_profile_owner(self.profile_path)
                    if self.launch_mode == "native-cdp":
                        from .browser_process import NativeChrome
                        self.native_process = NativeChrome(self.options.get("executable_path"), self.profile_path,
                                                           headless=self.options.get("headless", True),
                                                           port=self.options.get("cdp_port", 0))
                        endpoint = self.native_process.start()
                        self.browser = self.driver.chromium.connect_over_cdp(endpoint, no_defaults=True, timeout=15000)
                        self.context = self.browser.contexts[0]
                    else:
                        self.context = self.driver.chromium.launch_persistent_context(
                            str(self.profile_path), **launch, **context)
                        self.browser = self.context.browser
                    if saved is not None:
                        self._restore_session_cookies(saved)
                else:
                    self.browser = self.driver.chromium.launch(**launch)
                    self.context = self.browser.new_context(**context, storage_state=state)
                self.owns_context = True
            self.page = self._new_page()
            self.runtime_report = self.page.locator("html").evaluate("""node => ({
                webdriver: navigator.webdriver, language: navigator.language,
                timezone: Intl.DateTimeFormat().resolvedOptions().timeZone
            })""", timeout=3000)
            expected_country = self.options.get("expected_egress_country") or (
                self.market.code if self.options.get("enforce_market_egress") else None)
            if self.options.get("check_egress") or expected_country:
                self.check_network(expected_country)
            return self
        except BaseException as exc:
            try:
                self.__exit__(None, None, None)
            except Exception:
                pass
            if isinstance(exc, Exception) and not isinstance(exc, CaptureFailure):
                raise CaptureFailure("browser_startup_failed", "startup", pause_session=True,
                                     detail=type(exc).__name__) from exc
            raise

    def __exit__(self, *args):
        save_error = None
        try:
            if self.context and self.owns_context and self.persist_allowed:
                self._save_state()
        except Exception as exc:
            save_error = CaptureFailure("session_save_failed", "cleanup", detail=type(exc).__name__)
        finally:
            # Each cleanup runs even if an earlier one fails. Remote contexts are not ours to close.
            for obj in ([self.page] + ([self.context] if self.owns_context else []) + [self.browser]):
                if obj:
                    try:
                        obj.close()
                    except Exception:
                        pass
            if self.driver:
                try:
                    self.driver.stop()
                except Exception:
                    pass
                finally:
                    self.driver = None
            if self.native_process:
                try:
                    self.native_process.close()
                except Exception as exc:
                    save_error = save_error or CaptureFailure("browser_cleanup_failed", "cleanup", detail=type(exc).__name__)
                finally:
                    self.native_process = None
            if self.lease:
                self.lease.__exit__(None, None, None)
                self.lease = None
        if save_error:
            raise save_error

    def _visible(self, selector):
        return bool(selector) and self.page.locator(selector).first.is_visible()

    def authenticated(self):
        locator = self.authenticated_element()
        return locator is not None and locator.is_visible()

    def authenticated_element(self):
        selector = self.options.get("authenticated_selector")
        if selector:
            return self.page.locator(selector).first
        locator = self.options.get("authenticated_locator")
        return self.page.get_by_role(locator["role"], name=re.compile(locator["name_regex"])).first if locator else None

    def check_network(self, expected_country=None):
        """Check this browser's route. Never save or print the returned raw IP."""
        probe = self.context.new_page()
        url = self.options.get("egress_probe_url", "https://www.cloudflare.com/cdn-cgi/trace")
        try:
            response = probe.goto(url, wait_until="domcontentloaded", timeout=15000)
            text = probe.locator("body").inner_text(timeout=3000)
            values = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
            country = values.get("loc")
            self.egress_report = {"checked_at": now(), "provider": urlsplit(url).hostname,
                                  "http_status": response.status if response else None,
                                  "reported_country": country, "expected_country": expected_country,
                                  "raw_ip_recorded": False}
            with _atomic(self.state_path.with_name(self.state_path.stem + "-network.json")) as handle:
                json.dump(self.egress_report, handle, ensure_ascii=False, indent=2)
            if not response or response.status != 200 or not re.fullmatch(r"[A-Z]{2}", country or ""):
                raise CaptureFailure("network_probe_failed", "preflight", pause_session=True)
            if expected_country and country != expected_country:
                raise CaptureFailure("network_country_mismatch", "preflight", pause_session=True,
                                     detail="expected=" + expected_country + "; observed=" + country)
            return self.egress_report
        except CaptureFailure:
            raise
        except Exception as exc:
            raise CaptureFailure("network_probe_failed", "preflight", pause_session=True,
                                 detail=type(exc).__name__) from exc
        finally:
            probe.close()

    def _save_state(self):
        if not self.owns_context:
            return
        try:
            saved = {"market": self.market.code, "origin": self.market.origin, "platform": self.platform_key,
                     "saved_at": now(), "session_mode": self.session_mode,
                     "auth_verified_at": now() if self.options.get("require_auth") and self.authenticated() else None}
            if self.session_mode == "isolated":
                saved["storage_state"] = self.context.storage_state(indexed_db=True)
            else:
                # A persistent profile alone does not retain session cookies after
                # a clean browser shutdown. Back up only this market's session cookies.
                saved["session_cookies"] = [cookie for cookie in self.context.cookies(self.market.origin)
                                            if cookie.get("expires") == -1]
            with _atomic(str(self.state_path)) as handle:
                json.dump(saved, handle, ensure_ascii=False)
            os.chmod(self.state_path, 0o600)
        except Exception as exc:
            raise CaptureFailure("session_save_failed", "persistence", pause_session=True,
                                 detail=type(exc).__name__) from exc

    def _restore_session_cookies(self, saved):
        cookies = saved.get("session_cookies", [])
        host = urlsplit(self.market.origin).hostname
        if not isinstance(cookies, list) or any(
                not isinstance(cookie, dict) or cookie.get("expires") != -1
                or cookie.get("domain", "").lstrip(".") != host for cookie in cookies):
            raise CaptureFailure("invalid_session_state", "startup", pause_session=True)
        current = {(cookie["name"], cookie["domain"].lstrip("."), cookie["path"])
                   for cookie in self.context.cookies(self.market.origin)}
        missing = [cookie for cookie in cookies
                   if (cookie["name"], cookie["domain"].lstrip("."), cookie["path"]) not in current]
        if missing:
            self.context.add_cookies(missing)

    def recover(self, failure):
        if not self.browser.is_connected():
            self.persist_allowed = False
            self.__exit__(None, None, None)
            self.__enter__()
        else:
            try:
                self.page.close()
            except Exception:
                pass
            self.page = self._new_page()

    def _new_page(self):
        page = self.context.new_page()
        page.on("requestfinished", self._record_response)
        page.on("requestfailed", self._record_network_failure)
        page.on("response", self._record_network_status)
        return page

    def _network_event(self, request, **details):
        if len(self.network_events) >= 200:
            return
        parsed = urlsplit(request.url)
        self.network_events.append({"at": now(), "url": urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", "")),
                                    "resource_type": request.resource_type, **details})

    def _record_network_failure(self, request):
        self._network_event(request, failure=request.failure)

    def _record_network_status(self, response):
        if response.status >= 400 or response.request.resource_type in ("document", "script", "stylesheet"):
            self._network_event(response.request, status=response.status)

    def _record_response(self, request):
        """Read completed, same-origin product JSON only. Never synthesize API calls."""
        try:
            parsed = urlsplit(request.url)
            base = urlsplit(self.market.origin)
            if (parsed.scheme, parsed.netloc) != (base.scheme, base.netloc):
                return
            if request.resource_type not in ("xhr", "fetch"):
                return
            if not any(part in parsed.path for part in self.options.get("response_path_patterns", ["/pdp/", "/item/", "/product/"])):
                return
            if len(self.responses) >= self.options.get("max_responses", 50):
                self.response_notes.append("response_count_limit")
                return
            response = request.response()
            if not response:
                return
            is_json = "json" in response.headers.get("content-type", "").lower()
            if not is_json and response.status < 400:
                return
            raw = response.body()
            if len(raw) > self.options.get("max_response_bytes", 5_000_000):
                self.response_notes.append("response_size_limit")
                return
            if self.response_bytes + len(raw) > self.options.get("max_total_response_bytes", 10_000_000):
                self.response_notes.append("total_response_size_limit")
                return
            try:
                body = json.loads(raw) if is_json else {"non_json_excerpt": raw.decode("utf-8", "replace")[:4096]}
            except ValueError:
                body = {"invalid_json_excerpt": raw.decode("utf-8", "replace")[:4096]}
            self.responses.append({"url": urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", "")),
                                   "status": response.status, "body": body,
                                   "retry_after_seconds": retry_after(response.headers.get("retry-after"))})
            self.response_bytes += len(raw)
        except Exception as exc:
            self.response_notes.append("response_read_failed:" + type(exc).__name__)

    def _snapshot(self, target, requested_url, status, stage, screenshot=False):
        final_url = self.page.url if self.page else requested_url
        diagnostics = {"stage": stage, "response_notes": list(self.response_notes),
                       "network_events": list(self.network_events), "session_mode": self.session_mode,
                       "launch_mode": self.launch_mode,
                       "browser_runtime": self.runtime_report,
                       "market_locale_timezone_emulated": self.launch_mode == "playwright" and not self.options.get("cdp_endpoint_env"),
                       "egress_check": self.egress_report}
        try:
            # Page.content has no timeout. A stalled renderer must not stall the job
            # indefinitely; resolving the root element has a bounded locator timeout.
            document = self.page.locator("html").evaluate(
                "node => ({html: node.outerHTML, url: node.ownerDocument.location.href})", timeout=3000)
            content, final_url = document["html"], document["url"]
        except Exception as exc:
            content = ""
            diagnostics["html_unavailable"] = type(exc).__name__
        captured = CapturedPage(target, requested_url, final_url, content, now(), "playwright", status,
                                responses=list(self.responses), diagnostics=diagnostics)
        if screenshot:
            try:
                captured.screenshot = self.page.screenshot(type="png", timeout=3000, animations="disabled")
            except Exception:
                captured.diagnostics["screenshot_unavailable"] = True
        return captured

    def _page_checks(self, captured):
        if captured.http_status == 429:
            raise CaptureFailure("rate_limited", retryable=True)
        if captured.http_status and captured.http_status >= 500:
            raise CaptureFailure("server_error", retryable=True)
        if captured.http_status in (401, 403):
            raise CaptureFailure("access_denied", pause_session=True)
        if re.search(self.options.get("login_url_pattern", r"/(?:buyer/)?(?:login|signin)(?:[/?#]|$)"), captured.final_url, re.I):
            raise CaptureFailure("auth_required", pause_session=True)
        if self._visible(self.options.get("auth_required_selector")):
            raise CaptureFailure("auth_required", pause_session=True)
        if re.search(r"/(?:[^/]+/)?(?:verify|captcha)(?:[/?#]|$)", captured.final_url, re.I):
            flag = parse_qs(urlsplit(captured.final_url).query).get("is_logged_in")
            captured.diagnostics["access_gate"] = {
                "page_kind": "access_error" if "/verify/traffic/error" in urlsplit(captured.final_url).path else "verification_page",
                "login_state_reported": False if flag == ["false"] else True if flag == ["true"] else None,
                "interactive_challenge_observed": None,
                "login_will_resolve_access": None,
            }
            # A traffic-error page saying the visitor is logged out does not
            # prove that login is the only blocker, nor that a CAPTCHA is shown.
            raise CaptureFailure("verification_required", pause_session=True,
                                 detail="Access/verification page; login remedy and interactive challenge unconfirmed")
        from html import unescape
        match = re.search(r"<title[^>]*>(.*?)</title\s*>", captured.html, re.I | re.S)
        title = unescape(match.group(1)).strip().lower() if match else ""
        if title in ("security check", "access denied") or self._visible(self.options.get("challenge_selector")):
            raise CaptureFailure("verification_required", pause_session=True)
        if captured.http_status in (404, 410):
            raise CaptureFailure("product_unavailable")
        self.platform.validate_page(captured, self.market)
        for response in captured.responses:
            if response["status"] == 429:
                raise CaptureFailure("rate_limited", retryable=True, retry_after_seconds=response.get("retry_after_seconds"))
            if response["status"] in (401, 403):
                raise CaptureFailure("access_denied", pause_session=True)
            if response["status"] >= 500:
                raise CaptureFailure("server_error", retryable=True)

    def _await_ready(self, target, requested_url, status, timeout):
        deadline = time.monotonic() + timeout / 1000
        while True:
            captured = self._snapshot(target, requested_url, status, "readiness")
            self._page_checks(captured)
            try:
                snapshot = self.adapter.parse(captured)
            except CaptureFailure as failure:
                if failure.kind not in ("unsupported_payload", "response_product_id_mismatch"):
                    raise
                snapshot = None
            auth_ready = not self.options.get("require_auth") or self.authenticated()
            if snapshot and auth_ready and snapshot.variants:
                delivery = self.market.delivery_context
                if delivery.get("expected"):
                    captured.diagnostics['delivery_context_check'] = self._check_response_delivery(snapshot)
                elif delivery:
                    selector, expected = self.options.get("delivery_selector"), delivery.get("expected_text")
                    if not selector or not expected:
                        raise CaptureFailure("delivery_context_unverified", pause_session=True)
                    if expected not in self.page.locator(selector).inner_text(timeout=1000):
                        raise CaptureFailure("delivery_context_mismatch", pause_session=True)
                captured.diagnostics["startup_check"] = "passed"
                self.persist_allowed = True
                self._save_state()
                return captured
            if time.monotonic() >= deadline:
                if not auth_ready:
                    raise CaptureFailure("auth_required", pause_session=True)
                if snapshot:
                    raise CaptureFailure("sku_data_incomplete")
                raise CaptureFailure("product_response_missing")
            self.page.wait_for_timeout(100)

    def _check_response_delivery(self, snapshot):
        expected = self.market.delivery_context.get("expected", {})
        observed = snapshot.research_fields.get("delivery_destination", {}).get("value") or {}
        status = ('unverified' if not expected or any(key not in observed for key in expected) else
                  'mismatch' if any(observed[key] != value for key,value in expected.items()) else 'matched')
        if self.options.get('delivery_context_policy', 'record') == 'strict' and status != 'matched':
            raise CaptureFailure('delivery_context_' + status, 'preflight', pause_session=True)
        return {'status':status,'expected_fields':list(expected),'policy':self.options.get('delivery_context_policy','record')}

    def capture(self, target, market):
        from playwright.sync_api import TimeoutError as PWTimeout
        url = self.platform.parse_target(target, market).url
        self.responses, self.response_notes = [], []
        self.response_bytes = 0
        self.network_events = []
        status, response, stage = None, None, "navigation"
        timeout = self.options.get("timeout_ms", 30000)
        try:
            response = self.page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            status = response.status if response else None
            stage = "readiness"
            return self._await_ready(target, url, status, timeout)
        except Exception as exc:
            if isinstance(exc, CaptureFailure):
                failure = exc
            elif isinstance(exc, PWTimeout):
                failure = CaptureFailure("navigation_timeout", stage, retryable=True)
            else:
                message = str(exc)
                closed = any(s in message for s in ("has been closed", "Target closed", "Browser closed"))
                retryable = closed or (stage == "navigation" and "net::ERR_" in message)
                failure = CaptureFailure("browser_closed" if closed else "network_error" if retryable else "browser_operation_error",
                                         stage, retryable=retryable, detail=type(exc).__name__)
            page = self._snapshot(target, url, status, failure.stage, screenshot=True)
            # Navigation can enter a login/verification page while the parser is
            # rejecting a response. Give that final access restriction priority.
            try:
                self._page_checks(page)
            except CaptureFailure as access_failure:
                if access_failure.pause_session:
                    failure = access_failure
            if failure.pause_session:
                self.persist_allowed = False
            failure.page = page
            if response and failure.kind == "rate_limited" and failure.retry_after_seconds is None:
                failure.retry_after_seconds = retry_after(response.headers.get("retry-after"))
            if failure is exc:
                raise
            raise failure from exc

    def listing_links(self, url):
        """Read ordinary rendered links; no private search API or signing code."""
        from .urls import origin
        if origin(url) != origin(self.market.origin):
            raise ValueError("Listing origin differs from market")
        self.responses, self.response_notes = [], []
        self.response_bytes = 0
        self.network_events = []
        response = self.page.goto(url, wait_until="domcontentloaded", timeout=self.options.get("timeout_ms", 30000))
        timeout = self.options.get("timeout_ms", 30000)
        deadline = time.monotonic() + timeout / 1000
        while True:
            captured = self._snapshot(url, url, response.status if response else None, "discovery")
            self._page_checks(captured)
            container_selector = self.options.get("listing_container_selector")
            container = self.page.locator(container_selector).first if container_selector else self.page
            links = container.locator("a[href]").evaluate_all("nodes => nodes.map(n => n.href)") if not container_selector or container.count() else []
            products = []
            for link in links:
                try:
                    products.append(self.platform.parse_target(urljoin(url, link), self.market).url)
                except ValueError:
                    pass
            if products:
                captured.diagnostics["listing_collection_scope"] = container_selector or "all_rendered_product_links"
                self.last_listing_page = captured
                return list(dict.fromkeys(products))
            if time.monotonic() >= deadline:
                raise CaptureFailure("listing_links_missing", "discovery", page=captured)
            self.page.wait_for_timeout(100)


class ReplaySource:
    def __init__(self, job, platform):
        path = (job.config_dir / job.source["manifest"]).resolve()
        self.entries = json.loads(path.read_text(encoding="utf-8"))
        self.base, self.platform = path.parent, platform

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def capture(self, target, market):
        parsed = self.platform.parse_target(target, market)
        entry = self.entries[parsed.key]
        recorded = entry.get("captured_at", "")
        if recorded and datetime.fromisoformat(recorded.replace("Z", "+00:00")).tzinfo is None:
            raise ValueError("captured_at requires a timezone")
        responses = json.loads((self.base / entry["responses_file"]).read_text(encoding="utf-8"))
        content = (self.base / entry["html_file"]).read_text(encoding="utf-8") if entry.get("html_file") else ""
        return CapturedPage(target, parsed.url, entry.get("final_url", parsed.url), content, recorded,
                            "replay", entry.get("http_status", 200), responses=responses,
                            diagnostics={"replay": True, "fixture": entry.get("fixture", False),
                                         "original_capture": entry.get("original_capture")})


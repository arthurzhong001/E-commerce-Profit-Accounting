"""TikTok's explicit Modern Router page contract, independent of legacy code.

Reads ordinary captured HTML or same-origin responses only. This implements the
shape documented in our retained legacy parser, not an assertion that every
country currently serves this shape. No API requests or captcha solving occur.
"""
import json
import re
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, localcontext
from html.parser import HTMLParser
from urllib.parse import urlsplit

from ..models import Snapshot, Variant
from ..numbers import count, decimal_text, identifier, mapping
from ..recovery import CaptureFailure
from ..urls import origin


@dataclass(frozen=True)
class TikTokTarget:
    key: str
    product_id: str
    url: str
    shop_id: str = None


class TikTokPlatform:
    """Product identity is market-scoped by the job; channels stay separate."""
    origins = {"https://shop.tiktok.com", "https://www.tiktok.com", "https://tiktok.com"}
    product_id_pattern = r"[1-9]\d{14,20}"

    def validate_market(self, market):
        base = origin(market.origin)
        if market.origin.rstrip("/") != base or base not in self.origins:
            raise ValueError("TikTok market origin must be an explicitly supported HTTPS TikTok host")

    def parse_target(self, raw, market):
        self.validate_market(market)
        if re.fullmatch(self.product_id_pattern, raw):
            return TikTokTarget(raw, raw, market.origin.rstrip("/") + "/view/product/" + raw)
        if origin(raw) != origin(market.origin):
            raise ValueError("Target origin differs from configured market")
        path = urlsplit(raw).path
        match = re.fullmatch(r"/view/product/(" + self.product_id_pattern + r")/?", path)
        if match:
            pid = match.group(1)
        else:
            match = re.fullmatch(r"/(?:(?P<region>[a-zA-Z]{2})/)?pdp/(?:[^/]+/)?(?P<pid>" + self.product_id_pattern + r")/?", path)
            if not match:
                raise ValueError("Use a TikTok product URL or product ID; search, videos, profiles and short links are not product targets")
            if match.group("region") and match.group("region").upper() != market.code:
                raise ValueError("Product URL region differs from configured market")
            pid = match.group("pid")
        # Keep the explicitly chosen product path and remove tracking query.
        return TikTokTarget(pid, pid, market.origin.rstrip("/") + path)

    def validate_page(self, page, market):
        if origin(page.final_url) != origin(market.origin):
            raise CaptureFailure("market_origin_mismatch", "preflight", pause_session=True)
        regional = re.match(r"/([a-zA-Z]{2})/pdp/", urlsplit(page.final_url).path)
        if regional and regional.group(1).upper() != market.code:
            raise CaptureFailure("market_mismatch", "preflight", pause_session=True)


class _RouterScripts(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.active = False
        self.parts = []
        self.documents = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "script" and dict(attrs).get("id") == "__MODERN_ROUTER_DATA__":
            self.active = True
            self.parts = []

    def handle_data(self, data):
        if self.active:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "script" and self.active:
            self.documents.append("".join(self.parts))
            self.active = False


def _router_components(router):
    """One bounded loader/config/components traversal; no arbitrary recursion."""
    loader = mapping(router).get("loaderData")
    if not isinstance(loader, dict):
        return []
    found = []
    for route, node in loader.items():
        config = mapping(mapping(node).get("page_config"))
        components = config.get("components_map")
        # Both a component list and an ID->component map represent this slot.
        entries = enumerate(components) if isinstance(components, list) else components.items() if isinstance(components, dict) else []
        for key, component in entries:
            data = mapping(mapping(component).get("component_data"))
            info = mapping(data.get("product_info"))
            if identifier(mapping(info.get("product_model")).get("product_id")):
                found.append((data, f"loaderData[{route!r}].page_config.components_map[{key!r}].component_data"))
    return found


def _market_evidence(router):
    regions = []
    for route, node in mapping(mapping(router).get("loaderData")).items():
        value = identifier(mapping(mapping(node).get("region_info")).get("sale_region"))
        if value:
            regions.append((value.upper(), f"loaderData[{route!r}].region_info.sale_region"))
    if len({value for value, _ in regions}) > 1:
        raise CaptureFailure("conflicting_market_evidence", "parse")
    return regions[0] if regions else (None, None)


def _product_component_errors(router):
    """Read explicit PDP product-info errors without guessing deletion reasons."""
    errors = []
    for node in mapping(mapping(router).get("loaderData")).values():
        config = mapping(mapping(node).get("page_config"))
        components = config.get("components_map")
        entries = components if isinstance(components, list) else list(components.values()) if isinstance(components, dict) else []
        for component in entries:
            component = mapping(component)
            if "product_info" not in (component.get("component_type"), component.get("component_name")):
                continue
            code = identifier(mapping(component.get("component_data")).get("error_code"))
            if code and code != "0":
                region = mapping(mapping(node).get("region_info"))
                errors.append({"platform_code": code,
                               "sale_region": identifier(region.get("sale_region")),
                               "path_region": identifier(region.get("path_region")),
                               "real_region": identifier(region.get("real_region")),
                               "real_region_source": identifier(region.get("real_region_source")),
                               "ip_region_reported_by_platform": identifier(region.get("ip_region"))})
    return errors


class TikTokPdpAdapter:
    """Modern Router data with explicitly ID-bound variant prices."""
    supports_html_payload = True

    def __init__(self, job):
        self.job = job
        self.platform = TikTokPlatform()

    def parse(self, page):
        self.platform.validate_page(page, self.job.market)
        target = self.platform.parse_target(page.target, self.job.market)
        # The final product page must still be the requested product, even when
        # a cached payload happens to contain the originally requested ID.
        try:
            final_target = self.platform.parse_target(page.final_url, self.job.market)
        except ValueError as exc:
            raise CaptureFailure("response_product_id_mismatch", "parse") from exc
        if final_target.product_id != target.product_id:
            raise CaptureFailure("response_product_id_mismatch", "parse")
        documents = []
        scripts = _RouterScripts()
        scripts.feed(page.html)
        for raw in scripts.documents:
            try:
                body = json.loads(raw)
            except ValueError:
                continue
            documents.append((body, page.final_url + "#script.__MODERN_ROUTER_DATA__"))
        for response in page.responses:
            try:
                if origin(response.get("url", "")) != origin(self.job.market.origin):
                    continue
            except ValueError:
                continue
            if isinstance(mapping(response.get("body")).get("loaderData"), dict):
                documents.append((response["body"], response["url"]))
        candidates = []
        wrong_identity = False
        for router, source in documents:
            for component, path in _router_components(router):
                pid = identifier(mapping(mapping(component.get("product_info")).get("product_model")).get("product_id"))
                if pid != target.product_id:
                    wrong_identity = True
                    continue
                candidates.append((component, router, source, path))
        if not candidates:
            product_errors = [error for router, _ in documents for error in _product_component_errors(router)]
            if product_errors:
                # Observed 2026-11-16: real Thai PDP error 23002102, with the
                # visible message that the product is unavailable in the current
                # country/region. This is not a parser layout or deletion claim.
                context_unavailable = any(error["platform_code"] == "23002102" for error in product_errors)
                raise CaptureFailure("product_region_unavailable" if context_unavailable else "platform_product_error",
                                     "response", pause_session=context_unavailable,
                                     detail=json.dumps(product_errors, ensure_ascii=True, separators=(",", ":")))
            raise CaptureFailure("response_product_id_mismatch" if wrong_identity else "unsupported_payload", "parse")
        if any(component != candidates[0][0] for component, _, _, _ in candidates[1:]):
            raise CaptureFailure("conflicting_product_responses", "parse")
        markets = [_market_evidence(router)[0] for _, router, _, _ in candidates]
        if len(set(markets)) > 1:
            raise CaptureFailure("conflicting_market_evidence", "parse")
        component, router, source, component_path = candidates[0]
        market, market_path = _market_evidence(router)
        if market and market != self.job.market.code:
            raise CaptureFailure("market_mismatch", "preflight", pause_session=True)
        info = mapping(component.get("product_info"))
        model = mapping(info.get("product_model"))
        prices = mapping(mapping(info.get("promotion_model")).get("promotion_product_price"))
        minimum = mapping(prices.get("min_price"))
        price_map = mapping(prices.get("skus_price"))
        price_base = source + "#" + component_path + ".product_info.promotion_model.promotion_product_price"
        warnings = [] if market else ["market_unknown"]
        divisor = decimal_text(self.job.adapter_options.get("price_divisor"))
        if divisor is None:
            warnings.append("price_scale_unconfirmed")
        elif Decimal(divisor) <= 0:
            raise ValueError("price_divisor must be positive")

        def money(value, scale=divisor):
            text = decimal_text(value)
            if text is None or scale is None:
                return None
            with localcontext() as context:
                context.prec = 50
                return format(Decimal(text) / Decimal(scale), "f")

        raw_skus = model.get("skus")
        if not isinstance(raw_skus, list):
            raw_skus = []
            warnings.append("unsupported_skus_layout")
        skus = [sku for sku in raw_skus if isinstance(sku, dict)]
        ids = [identifier(sku.get("sku_id")) for sku in skus]
        duplicates = {key for key, size in Counter(ids).items() if key and size > 1}
        if duplicates:
            warnings.append("duplicate_sku_ids")
        variants = []
        conditions = []
        for sku in skus:
            sid = identifier(sku.get("sku_id"))
            if not sid or sid in duplicates:
                warnings.append("sku_identity_unusable")
                continue
            sku_path = source + "#" + component_path + ".product_info.product_model.skus[sku_id=" + sid + "]"
            block = mapping(price_map.get(sid))
            price_path = price_base + ".skus_price[" + sid + "]"
            if not block and identifier(minimum.get("sku_id")) == sid:
                block = minimum
                price_path = price_base + ".min_price[sku_id=" + sid + "]"
            if identifier(block.get("sku_id")) not in (None, sid):
                block = {}
                row_warning = ["price_sku_id_conflict"]
            else:
                row_warning = []
            currency = identifier(block.get("currency_name"))
            currency = currency.upper() if currency else None
            if currency and currency != self.job.market.currency:
                raise CaptureFailure("currency_mismatch", "preflight", pause_session=True)
            variant = Variant(sid, name=identifier(sku.get("sku_name")), currency=currency,
                              price=money(block.get("sale_price_decimal")),
                              original_price=money(block.get("origin_price_decimal")),
                              raw_price=block.get("sale_price_decimal"), price_divisor=divisor,
                              price_source=price_path + ".sale_price_decimal" if block else None,
                              warnings=row_warning)
            pairs = sku.get("property_pairs")
            if not isinstance(pairs, list):
                pairs = []
                variant.warnings.append("variant_attribute_unresolved")
            conflicts = set()
            for index, pair in enumerate(pairs):
                pair = mapping(pair)
                name = identifier(pair.get("sku_property_name"))
                value = identifier(pair.get("sku_property_value_name"))
                if not name or value is None:
                    variant.warnings.append("variant_attribute_unresolved")
                    continue
                if name in variant.attributes and variant.attributes[name] != value:
                    conflicts.add(name)
                    variant.warnings.append("conflicting_attribute:" + name)
                elif name not in conflicts:
                    variant.attributes[name] = value
                variant.attribute_pairs.append({"name": name, "value": value, "scope": "sku",
                                                "source": sku_path + f".property_pairs[{index}]"})
            for name in conflicts:
                variant.attributes.pop(name, None)
            quantity = mapping(sku.get("sku_quantity"))
            variant.available_quantity = count(quantity.get("available_quantity"))
            if variant.available_quantity is not None:
                variant.stock_available = variant.available_quantity > 0
                variant.stock_source = sku_path + ".sku_quantity.available_quantity"
            variant.sku_status_raw = sku.get("sku_status")
            variant.stock_status_raw = sku.get("sku_stock_status")
            variant.sold_count = count(sku.get("sold_count"))
            variant.sold_count_scope = "sku" if variant.sold_count is not None else None
            variant.is_pre_order = sku.get("is_pre_order") if isinstance(sku.get("is_pre_order"), bool) else None
            if variant.price is None:
                variant.warnings.append("sku_price_unknown")
            if not currency:
                variant.warnings.append("currency_unknown")
            if not variant.attributes:
                variant.warnings.append("variant_attribute_unresolved")
            variant.warnings.append("price_conditions_unverified")
            # Bare package_weight/length in legacy data has no confirmed unit.
            # Keep it as an observation below, never assume g or cm here.
            conditions.append({"sku_id": sid, "price_scope": "sku", "source": price_path,
                               "discount_conditions": {key: block[key] for key in (
                                   "discount_type", "discount_condition", "promotion_type", "minimum_quantity",
                                   "is_new_user", "member_only", "promotion_end_time") if key in block} or None,
                               "conditions_verified": False, "ordinary_single_unit_price_verified": False,
                               "buyer_payable_item_price": None, "coupon_funder": None,
                               "tax_included": None, "tax_amount_visible": None})
            variants.append(variant)
        if not variants:
            warnings.append("no_identifiable_skus")
        if any(str(key) not in set(filter(None, ids)) for key in price_map):
            warnings.append("price_without_sku")
        currency = identifier(minimum.get("currency_name"))
        currency = currency.upper() if currency else None
        currencies = {variant.currency for variant in variants if variant.currency}
        if currency and currency != self.job.market.currency:
            raise CaptureFailure("currency_mismatch", "preflight", pause_session=True)
        if not currency and len(currencies) == 1:
            currency = next(iter(currencies))
        shop = mapping(component.get("shop_info"))
        snapshot = Snapshot(target.product_id, identifier(model.get("name")), market, currency,
                            money(minimum.get("sale_price_decimal")), count(model.get("sold_count")), variants,
                            page, warnings=warnings, shop_id=identifier(shop.get("shop_id")),
                            product_sold_count_raw=model.get("sold_count"))
        self._enrich(snapshot, info, model, component, source, component_path, market_path, conditions)
        return snapshot

    def _enrich(self, snapshot, info, model, component, source, component_path, market_path, conditions):
        base = source + "#" + component_path

        def observed(value, path, scope="product"):
            return {"value": value, "status": "collected" if value is not None else "not_returned",
                    "scope": scope, "source": base + path}

        fields = {
            "sales_market": {"value": snapshot.observed_market,
                             "status": "collected" if snapshot.observed_market else "not_verified",
                             "source": source + "#" + market_path if market_path else None,
                             "scope": "market", "reason": "Only sale_region is sales-market evidence; host and seller region are insufficient"},
            "source_channel": observed("tiktok_shop", "", "channel"),
            "description": observed(model.get("description"), ".product_info.product_model.description"),
            "product_attributes": observed(model.get("attributes"), ".product_info.product_model.attributes"),
            "product_sold_display": observed(model.get("sold_count"), ".product_info.product_model.sold_count"),
            "sku_price_conditions": observed(conditions, ".product_info.promotion_model.promotion_product_price", "sku"),
            "seller_region": observed(mapping(component.get("shop_info")).get("region"), ".shop_info.region", "seller"),
            "package_observations": observed([
                {"sku_id": identifier(row.get("sku_id")),
                 "values": {key: row[key] for key in ("package_weight", "package_length", "package_width", "package_height") if key in row},
                 "unit_verified": False, "source": base + ".product_info.product_model.skus[sku_id=" + str(identifier(row.get("sku_id"))) + "]"}
                for row in (model.get("skus") if isinstance(model.get("skus"), list) else []) if isinstance(row, dict)
            ], ".product_info.product_model.skus", "sku"),
        }
        for key in ("material", "product_dimensions", "pack_quantity", "included_items"):
            fields[key] = {"value": None, "status": "not_parsed", "scope": "sku",
                           "reason": "Requires explicit SKU specification evidence; title is not a specification match"}
        for key in ("mandatory_shipping_fee", "verified_discount_price", "purchase_verified"):
            fields[key] = {"value": None, "status": "not_verified", "scope": "sku"}
        # The known logistics model exposes fees under service IDs, but does not
        # by itself prove which SKU, quantity or destination it applies to.
        logistic = mapping(info.get("logistic_model"))
        destination = {key: value for key, value in mapping(logistic.get("delivery_address")).items()
                       if key in ("state", "city", "district", "zip_code", "region") and isinstance(value, str) and value}
        expected = self.job.market.delivery_context.get("expected", {})
        matches = all(destination.get(key) == value for key, value in expected.items()) if expected else None
        fields["delivery_destination"] = {"value": destination or None,
                                           "status": "collected" if destination else "not_returned",
                                           "source": base + ".product_info.logistic_model.delivery_address",
                                           "scope": "delivery_scenario", "matches_configured_context": matches,
                                           "precise_address_exported": False}
        offers = []
        shipping_divisor = decimal_text(self.job.adapter_options.get("shipping_price_divisor"))
        if shipping_divisor is not None and Decimal(shipping_divisor) <= 0:
            raise ValueError("shipping_price_divisor must be positive")
        for service_id, service in mapping(logistic.get("pkg_of_service")).items():
            service = mapping(service)
            path = base + ".product_info.logistic_model.pkg_of_service[" + str(service_id) + "]"
            sku_id = identifier(service.get("sku_id"))
            bound = next((variant for variant in snapshot.variants if variant.sku_id == sku_id), None)
            raw_fee = service.get("shipping_fee")
            fee = decimal_text(raw_fee)
            fee_currency = identifier(service.get("currency_name"))
            fee_currency = fee_currency.upper() if fee_currency else None
            displayed = None
            if fee is not None and shipping_divisor is not None and fee_currency == self.job.market.currency:
                with localcontext() as context:
                    context.prec = 50
                    displayed = format(Decimal(fee) / Decimal(shipping_divisor), "f")
            offer = {"channel_id": str(service_id), "raw_price": raw_fee,
                     "displayed_fee": displayed, "displayed_fee_min": None, "displayed_fee_max": None,
                     "currency": fee_currency, "price_divisor": shipping_divisor,
                     "sku_id": sku_id if bound else None, "bound_to_sku": bound is not None,
                     "quote_quantity": count(service.get("quantity")), "destination": destination,
                     "destination_verified": matches is True, "destination_verification_scope": list(expected),
                     "source": path, "binding_source": path + ".sku_id",
                     "mandatory_fee_verified": False, "conditions_verified": False}
            offers.append(offer)
            # The shared shipping-observation export currently adds one SKU
            # item price. Multi-unit/unknown-quantity service fees remain in
            # product-level observations until a quantity-aware quote consumer
            # handles them, so they cannot yield an invalid one-item total.
            if bound and offer["quote_quantity"] == 1:
                bound.shipping_quotes.append(offer)
        fields["shipping_offers"] = {"value": offers or None, "status": "collected" if offers else "not_returned",
                                     "scope": "delivery_scenario", "source": base + ".product_info.logistic_model.pkg_of_service",
                                     "reason": "Bare fee units, SKU, quantity and destination remain unverified unless explicit evidence binds them"}
        snapshot.research_fields = fields

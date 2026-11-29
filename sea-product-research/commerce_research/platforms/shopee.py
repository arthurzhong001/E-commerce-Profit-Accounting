"""Independent Shopee targets and a conservative, versioned item payload contract.

No signed API requests are constructed. Payloads come from recorded data or a
normal browser page's responses. Unknown layouts and unknown money units stay unknown.
"""
import re
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, localcontext
from urllib.parse import urlsplit

from ..models import Snapshot, Variant
from ..numbers import identifier, decimal_text, count, mapping
from ..recovery import CaptureFailure
from ..urls import origin


@dataclass(frozen=True)
class Target:
    key: str
    product_id: str
    shop_id: str
    url: str


class ShopeePlatform:
    # Observed in retained TH search HTML; no recommendation/shop-ad fallback.
    search_result_selector = ".shopee-search-item-result__items"

    def validate_market(self, market):
        base = origin(market.origin)
        if market.origin.rstrip("/") != base:
            raise ValueError("Market origin must contain only scheme and host, without paths or queries")

    def parse_target(self, raw, market):
        self.validate_market(market)
        base = origin(market.origin)
        short = re.fullmatch(r"([1-9]\d{0,24}):([1-9]\d{0,24})", raw)
        if short:
            shop, item = short.groups()
        else:
            if origin(raw) != base:
                raise ValueError("Target origin differs from configured market")
            path = urlsplit(raw).path
            match = re.fullmatch(r"/product/([1-9]\d{0,24})/([1-9]\d{0,24})/?", path)
            match = match or re.search(r"-i\.([1-9]\d{0,24})\.([1-9]\d{0,24})/?$", path)
            if not match:
                raise ValueError("Use a product URL or shop_id:item_id; category and short URLs are not product targets")
            shop, item = match.groups()
        return Target(shop + ":" + item, item, shop, base + "/product/" + shop + "/" + item)

    def validate_page(self, page, market):
        if origin(page.final_url) != origin(market.origin):
            raise CaptureFailure("market_origin_mismatch", "preflight", pause_session=True)


def find_item(body):
    """One explicit contract; never recursively pick an arbitrary 'item' object."""
    item = mapping(mapping(body).get("data")).get("item")
    if not isinstance(item, dict):
        return None
    if identifier(item.get("itemid")) is None or identifier(item.get("shopid")) is None:
        return None
    return item


class ShopeeItemAdapter:
    item_id = "itemid"
    shop_id = "shopid"
    model_id = "modelid"
    title = "name"

    def read_item(self, body):
        return find_item(body)

    def tier_indices(self, model):
        return model.get("tier_index")

    def read_stock(self, row, model, path):
        row.available_quantity = count(model.get("stock"))
        if row.available_quantity is not None:
            row.stock_available = row.available_quantity > 0
            row.stock_source = path + ".stock"

    def __init__(self, job):
        self.job = job
        self.platform = ShopeePlatform()

    def parse(self, page):
        self.platform.validate_page(page, self.job.market)
        target = self.platform.parse_target(page.target, self.job.market)
        matching = []
        wrong_identity = False
        for response in page.responses:
            try:
                if origin(response.get("url", "")) != origin(self.job.market.origin):
                    continue
            except ValueError:
                continue
            body = mapping(response.get("body"))
            if body.get("error") not in (None, 0, False, "0", ""):
                code = str(body["error"])
                # Observed with /verify/traffic/error in the real TH runs. This
                # classifies an access rejection, without claiming its private meaning.
                access_rejected = code == "90309999"
                raise CaptureFailure("platform_access_rejected" if access_rejected else "platform_response_error",
                                     "response", pause_session=access_rejected,
                                     detail="code=" + code[:40])
            item = self.read_item(body)
            if not item:
                continue
            if (identifier(item.get(self.shop_id)), identifier(item.get(self.item_id))) == (target.shop_id, target.product_id):
                matching.append((item, response.get("url", "recorded-response"), body))
            else:
                wrong_identity = True
        if not matching:
            raise CaptureFailure("response_product_id_mismatch" if wrong_identity else "unsupported_payload", "parse")
        # Multiple matching replies must agree; never select one silently by arrival time.
        if any(item != matching[0][0] for item, _, _ in matching[1:]):
            raise CaptureFailure("conflicting_product_responses", "parse")
        item, response_url, body = matching[0]
        if item.get("is_unavailable") is True:
            raise CaptureFailure("product_unavailable", "response")
        currency = identifier(item.get("currency"))
        currency = currency.upper() if currency else None
        if currency and currency != self.job.market.currency:
            raise CaptureFailure("currency_mismatch", "preflight", pause_session=True)
        divisor = self.job.adapter_options.get("price_divisor")
        divisor_text = decimal_text(divisor)
        warnings = []
        if divisor_text is None:
            warnings.append("price_scale_unconfirmed")
        elif Decimal(divisor_text) == 0:
            raise ValueError("price_divisor must be positive")

        def money(value):
            raw = decimal_text(value)
            if raw is None or Decimal(raw) < 0 or divisor_text is None:
                return None
            with localcontext() as ctx:
                ctx.prec = 50
                return format(Decimal(raw) / Decimal(divisor_text), "f")

        raw_models = item.get("models")
        if not isinstance(raw_models, list):
            raw_models = []
            warnings.append("models_missing")
        models = [m for m in raw_models if isinstance(m, dict)]
        ids = [identifier(m.get(self.model_id)) for m in models]
        duplicates = {key for key, n in Counter(ids).items() if key and n > 1}
        if duplicates:
            warnings.append("duplicate_model_ids")
        tiers = item.get("tier_variations") if isinstance(item.get("tier_variations"), list) else []
        variants = []
        for model in models:
            mid = identifier(model.get(self.model_id))
            if not mid or mid in duplicates:
                warnings.append("model_identity_unusable")
                continue
            path = f"{response_url}#data.item.models[{self.model_id}={mid}]"
            row = Variant(sku_id=mid, name=identifier(model.get("name")), currency=currency,
                          price=money(model.get("price")), original_price=money(model.get("price_before_discount")),
                          raw_price=model.get("price"), price_divisor=divisor_text,
                          price_source=path + ".price")
            indices = self.tier_indices(model)
            if isinstance(indices, list) and len(indices) == len(tiers):
                for tier_number, (tier, index) in enumerate(zip(tiers, indices)):
                    tier = mapping(tier)
                    name = identifier(tier.get("name"))
                    options = tier.get("options")
                    if not name or isinstance(index, bool) or not isinstance(index, int) or not isinstance(options, list) or not 0 <= index < len(options):
                        row.warnings.append("variant_attribute_unresolved")
                        continue
                    value = identifier(options[index])
                    if value is None or name in row.attributes:
                        row.warnings.append("variant_attribute_unresolved")
                        continue
                    row.attributes[name] = value
                    row.attribute_pairs.append({"name": name, "value": value, "scope": "sku",
                                                "source": f"{response_url}#data.item.tier_variations[{tier_number}].options[{index}]"})
            else:
                row.warnings.append("variant_attribute_unresolved")
            self.read_stock(row, model, path)
            row.sold_count = count(model.get("sold"))
            row.sold_count_scope = "sku" if row.sold_count is not None else None
            if row.price is None:
                row.warnings.append("sku_price_unknown")
            if not currency:
                row.warnings.append("currency_unknown")
            variants.append(row)
        if not variants:
            warnings.append("no_identifiable_skus")
        snapshot = Snapshot(target.product_id, identifier(item.get(self.title)), self.job.market.code,
                            currency, money(item.get("price")), count(item.get("historical_sold")), variants, page,
                            warnings=warnings, shop_id=target.shop_id, product_sold_count_raw=item.get("historical_sold"))
        self.enrich(snapshot, item, body, response_url, money)
        return snapshot

    def enrich(self, snapshot, item, body, response_url, money):
        def observed(value, path, scope="product"):
            return {"value": value, "status": "collected" if value is not None else "not_returned",
                    "source": response_url + "#" + path, "scope": scope}
        snapshot.research_fields = {
            "description": observed(item.get("description"), "data.item.description"),
            "product_attributes": observed(item.get("attributes"), "data.item.attributes"),
            "product_sold_display": observed(item.get("historical_sold"), "data.item.historical_sold"),
            "purchase_limits": observed({key: item[key] for key in (
                "overall_purchase_limit", "min_purchase_limit", "max_quantity")
                if item.get(key) is not None} or None, "data.item"),
            "is_pre_order": observed(item.get("is_pre_order"), "data.item.is_pre_order"),
        }

        for key in ("washable", "reusable", "product_structure", "material", "product_dimensions", "pack_quantity"):
            snapshot.research_fields[key] = {
                "value": None, "status": "not_parsed", "scope": "sku",
                "reason": "Requires explicit specification evidence; description is retained without inference"}
        for key in ("delivery_destination", "mandatory_shipping_fee", "verified_discount_price", "purchase_verified"):
            snapshot.research_fields[key] = {"value": None, "status": "not_verified", "scope": "sku",
                                            "reason": "No verification for a selected SKU and delivery context"}
        from ..research import extract_specifications
        extract_specifications(snapshot, self.job.adapter_options.get("specification_rules", {}), response_url, self.title)


class ShopeePdpAdapter(ShopeeItemAdapter):
    """Full product-detail response. Partial page hydration may contain placeholder stock."""
    item_id = "item_id"
    shop_id = "shop_id"
    model_id = "model_id"
    title = "title"

    def read_item(self, body):
        data = mapping(body.get("data"))
        item = mapping(data.get("item"))
        if data.get("detail_level") != 0 or data.get("removed_fields"):
            return None
        if not identifier(item.get(self.item_id)) or not identifier(item.get(self.shop_id)):
            return None
        review = mapping(data.get("product_review"))
        sold = review.get("historical_sold")
        if sold is None:
            sold = review.get("historical_sold_display") or review.get("sold_count_display")
        return {**item, "historical_sold": sold}

    def tier_indices(self, model):
        return mapping(model.get("extinfo")).get("tier_index")

    def enrich(self, snapshot, item, body, response_url, money):
        super().enrich(snapshot, item, body, response_url, money)
        data = mapping(body.get("data"))
        fields = snapshot.research_fields
        review = mapping(data.get("product_review"))
        sold_key = ("historical_sold" if review.get("historical_sold") is not None else
                    "historical_sold_display" if review.get("historical_sold_display") else "sold_count_display")
        fields["product_sold_display"]["source"] = response_url + "#data.product_review." + sold_key
        for name, value, path in (
                ("rating_star", review.get("rating_star"), "data.product_review.rating_star"),
                ("rating_count", review.get("total_rating_count"), "data.product_review.total_rating_count"),
                ("displayed_product_attributes", mapping(data.get("product_attributes")).get("attrs"), "data.product_attributes.attrs")):
            fields[name] = {"value": value, "status": "collected" if value is not None else "not_returned",
                            "source": response_url + "#" + path, "scope": "product"}

        price_data = mapping(data.get("product_price"))
        if snapshot.product_min_price is None:
            price = mapping(price_data.get("price"))
            snapshot.product_min_price = money(price.get("single_value")) or money(price.get("range_min"))
        labels = price_data.get("labels")
        fields["promotion_labels"] = {
            "value": [{k: row[k] for k in ("text", "display", "promotion_id") if k in row}
                      for row in labels if isinstance(row, dict)] if isinstance(labels, list) else None,
            "status": "collected" if isinstance(labels, list) else "not_returned", "scope": "product",
            "source": response_url + "#data.product_price.labels",
            "reason": "Displayed conditions only; applicability and discounted SKU price remain unverified"}
        shipping = mapping(data.get("product_shipping"))
        address = mapping(shipping.get("delivery_address"))
        destination = {k: address[k] for k in ("state", "city", "district", "zip_code", "region")
                       if isinstance(address.get(k), str) and address[k]}
        expected = self.job.market.delivery_context.get("expected", {})
        matches = all(destination.get(k) == v for k, v in expected.items()) if expected else None
        fields["delivery_destination"] = {
            "value": destination or None, "status": "collected" if destination else "not_returned",
            "source": response_url + "#data.product_shipping.delivery_address", "scope": "delivery_scenario",
            "matches_configured_context": matches, "precise_address_exported": False}
        model_id = identifier(shipping.get("model_id"))
        bound_variant = next((v for v in snapshot.variants if v.sku_id == model_id), None)
        channels = shipping.get("ungrouped_channel_infos")
        offers = []
        for index, channel in enumerate(channels if isinstance(channels, list) else []):
            if not isinstance(channel, dict):
                continue
            price = mapping(channel.get("price"))
            offers.append({"channel_id": identifier(channel.get("channel_id")), "name": channel.get("name"),
                           "displayed_fee": money(price.get("single_value")),
                           "displayed_fee_min": money(price.get("range_min")),
                           "displayed_fee_max": money(price.get("range_max")), "raw_price": price,
                           "currency": snapshot.currency, "price_divisor": self.job.adapter_options.get("price_divisor"),
                           "promotions": channel.get("channel_promotion_infos"),
                           "source": f"{response_url}#data.product_shipping.ungrouped_channel_infos[{index}]",
                           "sku_id": model_id if bound_variant else None,
                           "bound_to_sku": bound_variant is not None, "destination": destination,
                           "destination_verified": matches is True,
                           "destination_verification_scope": list(expected),
                           "binding_source": response_url + "#data.product_shipping.model_id",
                           "displayed_fee_before_discount": money(mapping(channel.get("price_before_discount")).get("single_value")),
                           "mandatory_fee_verified": False,
                           "conditions_verified": False})
        if bound_variant:
            bound_variant.shipping_quotes = offers
        fields["shipping_offers"] = {
            "value": offers if isinstance(channels, list) else None,
            "status": "collected" if isinstance(channels, list) else "not_returned", "scope": "product",
            "source": response_url + "#data.product_shipping.ungrouped_channel_infos",
            "reason": "Bound only when the response model_id matches a real SKU; discounts and checkout remain unverified"}

    def read_stock(self, row, model, path):
        super().read_stock(row, model, path)
        if row.available_quantity is None and isinstance(model.get("has_stock"), bool):
            row.stock_available = model["has_stock"]
            row.stock_source = path + ".has_stock"

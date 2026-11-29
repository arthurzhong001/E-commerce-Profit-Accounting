"""Explicit public SEO PDP contract observed in a saved normal Chrome page."""
import json
from collections import Counter
from decimal import Decimal

from .tiktok import TikTokPlatform, _RouterScripts, _market_evidence
from ..models import Snapshot, Variant
from ..numbers import identifier, decimal_text, count, mapping
from ..recovery import CaptureFailure


class TikTokSeoPdpAdapter:
    supports_html_payload = True

    def __init__(self, job):
        self.job = job
        self.platform = TikTokPlatform()

    def parse(self, page):
        self.platform.validate_page(page, self.job.market)
        target = self.platform.parse_target(page.target, self.job.market)
        if self.platform.parse_target(page.final_url, self.job.market).product_id != target.product_id:
            raise CaptureFailure('response_product_id_mismatch', 'parse')
        scripts = _RouterScripts(); scripts.feed(page.html)
        candidates = []
        for text in scripts.documents:
            try:
                router = json.loads(text)
            except ValueError:
                continue
            for route, node in mapping(router.get('loaderData')).items():
                components = mapping(mapping(node).get('page_config')).get('components_map', [])
                if isinstance(components, dict): components = list(components.values())
                if not isinstance(components, list): continue
                for index, component in enumerate(components):
                    component = mapping(component)
                    if component.get('component_type') != 'product_info': continue
                    info = mapping(mapping(component.get('component_data')).get('product_info'))
                    if identifier(info.get('product_id')) != target.product_id: continue
                    if not isinstance(info.get('skus'), list): continue
                    candidates.append((info, router, route, index))
        if not candidates: raise CaptureFailure('unsupported_payload', 'parse')
        if any(c[0] != candidates[0][0] for c in candidates[1:]):
            raise CaptureFailure('conflicting_product_responses', 'parse')
        info, router, route, index = candidates[0]
        market, market_path = _market_evidence(router)
        if market and market != self.job.market.code:
            raise CaptureFailure('market_mismatch', 'parse', pause_session=True)
        base = page.final_url.split('?')[0] + '#script.__MODERN_ROUTER_DATA__.loaderData[' + repr(route) + '].page_config.components_map[' + str(index) + '].component_data.product_info'
        divisor = decimal_text(self.job.adapter_options.get('price_divisor'))
        if divisor is not None and Decimal(divisor) <= 0: raise ValueError('price_divisor must be positive')
        def money(value):
            raw = decimal_text(value)
            return format(Decimal(raw)/Decimal(divisor),'f') if raw is not None and Decimal(raw)>=0 and divisor else None
        skus = [s for s in info['skus'] if isinstance(s,dict)]
        duplicates = {sid for sid,n in Counter(identifier(s.get('sku_id')) for s in skus).items() if n>1}
        variants = []
        for sku in skus:
            sid = identifier(sku.get('sku_id'))
            if not sid or sid in duplicates: continue
            price = mapping(sku.get('price')); currency = identifier(price.get('currency_name'))
            if currency and currency != self.job.market.currency:
                raise CaptureFailure('currency_mismatch','parse',pause_session=True)
            path = base + '.skus[sku_id=' + sid + ']'
            row = Variant(sid, currency=currency, price=money(price.get('sale_price_decimal')),
                          original_price=money(price.get('origin_price_decimal')),
                          raw_price=price.get('sale_price_decimal'), price_divisor=divisor,
                          price_source=path+'.price.sale_price_decimal',sku_status_raw=sku.get('status'),
                          warnings=['price_conditions_unverified'])
            for prop in sku.get('sku_sale_props',[]):
                prop = mapping(prop); name = identifier(prop.get('prop_name')); value = identifier(prop.get('prop_value'))
                if not name or value is None: continue
                if name in row.attributes and row.attributes[name] != value:
                    raise CaptureFailure('conflicting_sku_attributes','parse')
                row.attributes[name] = value
                row.attribute_pairs.append({'name':name,'value':value,'scope':'sku','source':path+'.sku_sale_props'})
            row.name = ' / '.join(row.attributes.values()) or None
            row.available_quantity = count(sku.get('stock'))
            sold_out = sku.get('pdp_button_area_id') == 'sold_out' or bool(sku.get('unavailable_info'))
            row.stock_available = False if sold_out else row.available_quantity > 0 if row.available_quantity is not None else None
            row.stock_source = path+'.stock+pdp_button_area_id'
            button = sku.get('pdp_button_area_id')
            row.stock_status_raw = {'pdp_button_area_id': button, 'unavailable_info': sku.get('unavailable_info')}
            row.is_pre_order = True if button == 'pre_order' else False if button == 'default' else None
            if row.is_pre_order:
                row.warnings.append('pre_order_not_immediate_stock')
            if divisor is None: row.warnings.append('price_scale_unconfirmed')
            # The formatted amount and decimal amount refer to this exact SKU.
            formatted = decimal_text(price.get('sale_price_format'))
            if divisor == '1' and formatted is not None and row.price is not None and Decimal(formatted) != Decimal(row.price):
                raise CaptureFailure('price_display_mismatch','parse')
            variants.append(row)
        currency = identifier(mapping(info.get('price')).get('currency'))
        if currency and currency != self.job.market.currency: raise CaptureFailure('currency_mismatch','parse')
        snapshot = Snapshot(target.product_id,identifier(info.get('title')),market,currency,None,
                            count(info.get('sold_count')),variants,page,shop_id=identifier(info.get('seller_id')),
                            product_sold_count_raw=info.get('sold_count'),
                            warnings=['price_conditions_unverified'] + ([] if market else ['market_unknown']))
        snapshot.research_fields = {
            'sales_market':{'value':market,'scope':'market','source':market_path,'status':'collected' if market else 'not_verified'},
            'description':{'value':info.get('desc_blocks'),'scope':'product','source':base+'.desc_blocks','status':'collected'},
            'product_attributes':{'value':info.get('specifications'),'scope':'product','source':base+'.specifications','status':'collected'},
            'display_price':{'value':mapping(info.get('price')).get('real_price'),'scope':'product','source':base+'.price.real_price','status':'collected'},
            'default_sku_id':{'value':identifier(info.get('default_sku_id')),'scope':'product','source':base+'.default_sku_id','status':'collected'},
            'shipping_offers':{'value':None,'status':'not_verified','reason':'Visible free shipping is not a destination/quantity-bound seller cost'},
            'capture_boundary':{'value':page.source,'purchase_verified':False,'sku_sales_available':False}
        }
        return snapshot

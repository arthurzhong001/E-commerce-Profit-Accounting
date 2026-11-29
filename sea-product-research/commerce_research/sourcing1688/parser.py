"""Normalize retained seller models without inventing missing conditions or prices."""
import hashlib
import json
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs, urlsplit, urlunsplit


def offer_target(url, allow_local=False):
    p=urlsplit(url)
    local=allow_local and p.scheme=='http' and p.hostname in ('127.0.0.1','localhost')
    if p.username or p.password or (not local and (p.scheme!='https' or p.hostname!='detail.1688.com' or p.port not in (None,443))):
        raise ValueError('Expected an HTTPS detail.1688.com product URL')
    match=re.fullmatch(r'/offer/(\d+)\.html',p.path)
    if not match:raise ValueError('Expected /offer/<numeric offer ID>.html')
    return match[1],urlunsplit((p.scheme,p.netloc,p.path,'',''))


def number(value, integer=False):
    if value is None or isinstance(value,bool):return None
    text=str(value).strip()
    text=re.sub(r'^[¥￥]\s*','',text)
    if not re.fullmatch(r'(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?',text):return None
    try:value=Decimal(text.replace(',',''))
    except InvalidOperation:return None
    if not value.is_finite() or value<0:return None
    if integer:return int(value) if value==value.to_integral_value() else None
    return format(value,'f')


def decode_payload(text):
    text=text.strip()
    if not text.startswith(('{','[')):
        match=re.fullmatch(r'[A-Za-z_$][\w.$]*\s*\((.*)\)\s*;?',text,re.S)
        if not match:return None
        text=match[1]
    try:return json.loads(text,parse_float=str)
    except (ValueError,TypeError):return None


def response_offer_id(url, body):
    ids=set()
    query=parse_qs(urlsplit(url).query)
    data=decode_payload(query.get('data',['{}'])[0])
    objects=[query,data,body]
    for path in (('data',),('data','skuSelectorBizModel','skuSelectorModel'),
                 ('data','skuSelectorBizModel','skuSelectorModel','tradeModel'),
                 ('data','skuSelectorBizModel','extraInfo','freightInfo')):
        value=body
        for key in path:value=value.get(key) if isinstance(value,dict) else None
        objects.append(value)
    for obj in objects:
        if not isinstance(obj,dict):continue
        for key in ('offerId','offer_id'):
            value=obj.get(key)
            if isinstance(value,list):value=value[0] if len(value)==1 else None
            if value is not None and str(value).isdigit():ids.add(str(value))
    return next(iter(ids)) if len(ids)==1 else None


def project_model(body):
    """Keep business fields only. No cookies, account identity or full receiveAddress."""
    data=body.get('data',{}) if isinstance(body,dict) else {}
    model=data.get('skuSelectorBizModel') if isinstance(data,dict) else None
    if not isinstance(model,dict):return None
    sku_map=model.get('skuInfoMap',{})
    if not isinstance(sku_map,dict):return None
    if len(sku_map)>20000:raise ValueError('SKU model exceeds safety limit')
    sku_keys=('skuId','specAttrs','price','discountPrice','multiPrice','canBookCount','beginAmount')
    selected={str(key):{k:value[k] for k in sku_keys if k in value} for key,value in sku_map.items() if isinstance(value,dict)}
    trade=model.get('skuSelectorModel',{}).get('tradeModel',{}) or {}
    mix=trade.get('mixModel') or {}
    tiers=(trade.get('offerPriceModel') or {}).get('currentPrices') or []
    freight=(model.get('skuSelectorModel') or {}).get('freightInfo') or {}
    selector=model.get('skuSelectorModel') or {}
    from .metadata import public_metadata
    media=public_metadata({'mainImageList':selector.get('mainImageList',[])})
    return {'skuInfoMap':selected,'tradeModel':{k:trade[k] for k in ('beginAmount','unit','supportOnePieceRetail') if k in trade},
            'supplier':{'seller_login_id':selector.get('sellerLoginId'),
                        'seller_user_id':str((selector.get('extraInfo') or {}).get('sellerUserId'))
                        if (selector.get('extraInfo') or {}).get('sellerUserId') is not None else None},
            'images':media['images'],
            'mixedBatch':{k:v for k,v in mix.items() if isinstance(v,(str,int,float,bool)) or v is None},
            'freightReference':{k:freight[k] for k in ('deliveryFee','totalCost','freeDeliverFee','freeEndAmount',
                'marketingFreePostage','unitWeight','logisticsText') if k in freight},
            'offerPriceTiers':[{k:t[k] for k in ('beginAmount','price') if k in t} for t in tiers if isinstance(t,dict)]}


def digest_document(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def price_tiers(raw):
    rows=[]
    for index,tier in enumerate(raw or []):
        quantity=number(tier.get('beginAmount'),integer=True)
        price=number(tier.get('price'))
        rows.append({'minimum_quantity':quantity,'unit_price_cny':price,'raw':tier,
                     'valid':quantity is not None and quantity>0 and price is not None,
                     'source_index':index})
    known=[t for t in rows if t['valid']]
    by_quantity={}
    for tier in known:by_quantity.setdefault(tier['minimum_quantity'],set()).add(Decimal(tier['unit_price_cny']))
    for tier in rows:
        if tier['valid'] and len(by_quantity[tier['minimum_quantity']])>1:tier['valid']=False
    return rows


def mix_conditions(raw, text):
    text=text or ''
    counts=re.findall(r'(\d+)\s*(件|个|支|把|套|包|箱|卷|瓶|袋|只)',text) if '混批' in text else []
    amounts=re.findall(r'(\d+(?:\.\d+)?)\s*元',text) if '混批' in text else []
    return {'mix_amount_raw':raw.get('mixAmount'),'raw_model':raw,'condition_text':text or None,
            'minimum_quantity':int(counts[0][0]) if len(set(counts))==1 else None,
            'quantity_unit':counts[0][1] if len(set(counts))==1 else None,
            'minimum_amount_cny':amounts[0] if len(set(amounts))==1 else None,
            'scope':'shop' if '店铺' in text else ('offer' if '本商品' in text else 'not_confirmed'),
            'combination_rule':'not_confirmed',
            'note':'mixAmount alone does not establish whether the threshold is quantity or money'}


def _positive_quantity(raw):
    return number(raw, integer=True) or None


def _clean_sku_text(raw):
    return (raw.strip() or None) if isinstance(raw, str) else None


def _sku_attributes(raw):
    if not isinstance(raw, dict):
        return {}
    return {key.strip(): value.strip() for key, value in raw.items()
            if isinstance(key, str) and key.strip() and isinstance(value, str) and value.strip()}


def _sku_observations(models, dom, wanted):
    groups = {}
    for source, records, identifier in (
        ('seller_sku_model', (row for model in models for row in model.get('skuInfoMap', {}).values()), 'skuId'),
        ('visible_sku_table', dom.get('sku_rows', []), 'sku_id'),
    ):
        for raw in records:
            if not isinstance(raw, dict):
                continue
            sku_id = str(raw.get(identifier, ''))
            if re.fullmatch(r'[0-9]{1,30}', sku_id) and sku_id.strip('0') and (not wanted or sku_id in wanted):
                groups.setdefault(sku_id, {}).setdefault(source, []).append(raw)
    return groups


def _sku_row(offer_id, sku_id, observations):
    models = observations.get('seller_sku_model', [])
    visible = observations.get('visible_sku_table', [])
    conflicts = []

    def agreed(field, values, key=lambda value: value):
        known = {}
        for value in values:
            if value is not None:
                known.setdefault(key(value), value)
        if len(known) > 1:
            conflicts.append(field)
        return next(iter(known.values())) if len(known) == 1 else None

    def amounts(records, key):
        return [value if value and Decimal(value) > 0 else None
                for value in (number(raw.get(key)) for raw in records)]

    base_prices = amounts(models, 'price')
    discounts = amounts(models, 'discountPrice')
    price = agreed('observed_price_cny', [
        *(discount if discount is not None else base for base, discount in zip(base_prices, discounts)),
        *amounts(visible, 'price_text'),
    ], Decimal)
    stock = agreed('available_quantity', [
        *(number(raw.get('canBookCount'), integer=True) for raw in models),
        *(number(raw.get('stock_text'), integer=True) for raw in visible),
    ])
    minimum = agreed('sku_minimum_quantity', [
        *(_positive_quantity(raw.get('beginAmount')) for raw in models),
        *(_positive_quantity(raw.get('minimum_quantity_text')) for raw in visible),
    ])
    names = [_clean_sku_text(raw.get('specAttrs')) for raw in models]
    if not any(names):
        names = [_clean_sku_text(raw.get('name')) for raw in visible]
    specification = agreed('specification', names)
    attributes_by_label = {}
    for raw in models + visible:
        for label, value in _sku_attributes(raw.get('attributes')).items():
            attributes_by_label.setdefault(label, []).append(value)
    attributes = {}
    for label, values in attributes_by_label.items():
        value = agreed('attribute:' + label, values)
        if value is not None:
            attributes[label] = value

    source = next(iter(observations))
    return {
        'offer_id': offer_id, 'sku_id': sku_id, 'specification': specification, 'attributes': attributes,
        'observed_price_cny': price, 'base_price_cny': agreed('base_price_cny', base_prices, Decimal),
        'discount_price_cny': agreed('discount_price_cny', discounts, Decimal),
        'multi_price_cny': agreed('multi_price_cny', amounts(models, 'multiPrice'), Decimal),
        'available_quantity': stock, 'stock_available': None if stock is None else stock > 0,
        'sku_minimum_quantity': minimum, 'source': source, 'observation_sources': list(observations),
        'observation_conflicts': conflicts, 'purchase_verified': False, 'raw': observations[source][0],
    }


def _model_fields(models, key, issues):
    values = {}
    for model in models:
        for field, value in model.get(key, {}).items():
            if value is not None and value != '':
                values.setdefault(field, {})[digest_document(value)] = value
    if any(len(entries) > 1 for entries in values.values()):
        issues.append('conflicting_model_fields:' + key)
    return {field: next(iter(entries.values())) for field, entries in values.items() if len(entries) == 1}


def normalize_capture(capture, target):
    offer_id=target['offer_id']
    if capture.get('offer_id')!=offer_id:raise ValueError('Capture target identity mismatch')
    matched=[r for r in capture.get('models',[]) if r.get('offer_id')==offer_id]
    models = list({digest_document(record['model']): record['model'] for record in matched}.values())
    dom=capture.get('dom',{})
    issues = []
    # The same offer can expose a detailed model and a smaller alternate view. A
    # reference value from either is usable only when the known records agree.
    trade = _model_fields(models, 'tradeModel', issues)
    moq = _positive_quantity(trade.get('beginAmount'))
    raw_tiers = {digest_document(tier): tier for model in models for tier in model.get('offerPriceTiers', [])}
    tiers = price_tiers(raw_tiers.values())
    wanted=set(target.get('sku_ids',[]))
    rows = [_sku_row(offer_id, sku_id, observations)
            for sku_id, observations in _sku_observations(models, dom, wanted).items()]
    missing=sorted(wanted-{r['sku_id'] for r in rows})
    if missing:issues.append('requested_skus_not_returned:'+','.join(missing))
    if not rows:issues.append('sku_data_not_returned')
    if any(r['observation_conflicts'] for r in rows):issues.append('conflicting_sku_observations')
    if any(not r['specification'] and not r['attributes'] for r in rows):issues.append('sku_options_not_returned')
    if any(r['observed_price_cny'] is None for r in rows):issues.append('sku_price_not_returned')
    if any(r['available_quantity'] is None for r in rows):issues.append('sku_stock_not_returned')
    if not trade.get('unit'):issues.append('unit_not_returned')
    if moq is None:issues.append('minimum_order_quantity_not_returned')
    if not tiers:issues.append('quantity_tiers_not_returned')
    if any(not t['valid'] for t in tiers):issues.append('invalid_or_conflicting_quantity_tiers')
    quotes=[]
    observed={(q.get('sku_id'),q.get('quantity')):q for q in capture.get('quantity_observations',[])}
    for sku in rows:
        for quantity in target['quantities']:
            probe=observed.get((sku['sku_id'],quantity),{})
            reference=[t for t in tiers if t['valid'] and t['minimum_quantity']<=quantity]
            reference=max(reference,key=lambda t:t['minimum_quantity']) if reference else None
            goods=number(probe.get('goods_amount_cny'))
            freight=number(probe.get('shipping_fee_cny'))
            bound=probe.get('binding_verified') is True and probe.get('status') in ('observed','shipping_not_returned')
            destination=probe.get('destination_verified') is True
            total=format(Decimal(goods)+Decimal(freight),'f') if bound and destination and goods is not None and freight is not None else None
            quotes.append({'offer_id':offer_id,'sku_id':sku['sku_id'],'quantity':quantity,
                           'observed_sku_price_cny':sku['observed_price_cny'],
                           'offer_tier_reference_cny':reference['unit_price_cny'] if reference else None,
                           'offer_tier_applies_to_sku_verified':False,
                           'offer_moq_met_for_this_single_sku':None if moq is None else quantity>=moq,
                           'stock_covers_quantity':None if sku['available_quantity'] is None else sku['available_quantity']>=quantity,
                           'goods_amount_cny':goods if bound else None,'shipping_fee_cny':freight if bound else None,
                           'goods_plus_shipping_cny':total,'destination_verified':destination,
                           'expected_delivery_region':capture.get('expected_delivery_region'),
                           'binding_verified':bound,'quote_status':probe.get('status','not_probed'),
                           'tax_inclusion':'not_verified','promotion_eligibility':'not_verified',
                           'checkout_verified':False,'purchase_verified':False,
                           'evidence':probe.get('evidence')})
    if any(q['quote_status']!='observed' for q in quotes):issues.append('quantity_or_shipping_probe_incomplete')
    if any(not q['destination_verified'] for q in quotes):issues.append('shipping_destination_not_verified')
    mixed=mix_conditions(_model_fields(models, 'mixedBatch', issues),dom.get('mixed_batch_text'))
    if mixed['minimum_quantity'] is None and mixed['minimum_amount_cny'] is None:
        issues.append('mixed_batch_condition_not_confirmed')
    supplier = _model_fields(models, 'supplier', issues)
    freight = _model_fields(models, 'freightReference', issues)
    images = [image for model in models for image in model.get('images', [])] + dom.get('images', [])
    identity_bases = list(dict.fromkeys(record.get('identity_basis') for record in matched if record.get('identity_basis')))
    if dom.get('sku_rows'):
        identity_bases.append('current_product_url_and_visible_sku_table')
    return {'schema_version':'1688-sourcing-v1','offer_id':offer_id,'url':target['url'],
            'title':dom.get('title'),'supplier_name':dom.get('supplier_name'),
            'supplier_identity':{**supplier,'seller_member_id':dom.get('seller_member_id')},
            'product_attributes':dom.get('attributes',[]),'images':list(dict.fromkeys(images)),
            'captured_at':capture.get('captured_at'),'capture_status':'collected' if rows and not missing else 'partial',
            'authentication_context':capture.get('authentication_context','not_verified'),
            'currency':'CNY','unit':trade.get('unit'),'minimum_order_quantity':moq,
            'freight_model_reference':{'raw':freight,'bound_to_sku_quantity':False,
                                        'destination_verified':False,'checkout_verified':False},
            'shipping_origin_region':dom.get('shipping_origin_region'),
            'package_info_raw':dom.get('package_info_raw',[]),'package_measurement_units_verified':False,
            'minimum_order_scope':'offer; individual SKU applicability must be checked',
            'mixed_batch':mixed,
            'offer_price_tiers':tiers,'skus':rows,'quantity_quotes':quotes,
            'issues':issues,'fields_complete':not issues,
            'identity_basis':identity_bases[0] if identity_bases else None,
            'identity_bases':identity_bases,
            'response_sources':[r.get('source') for r in matched],
            'notes':['Seller display is not a checkout or supplier contract',
                     'Offer tiers are references, not automatically assigned to every SKU',
                     'Unknown shipping, tax or mixed-order conditions remain unknown']}

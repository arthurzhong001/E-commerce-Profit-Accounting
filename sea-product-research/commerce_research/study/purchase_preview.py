"""Retain an enrolled YiwuGo purchase summary with its observed destination scope."""

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlsplit

from ..pipeline import json_file


REGION_PARTS = ('province', 'city', 'district')
MONEY = r'(?:[¥￥]\s*)?(\d+(?:,\d{3})*(?:\.\d{1,2})?)(?:\s*元)?'
QUOTE_STRINGS = ('sku_id', 'option_name', 'unit_price_cny', 'goods_amount_cny', 'goods_text',
                 'shipping_fee_cny', 'shipping_text', 'discount_cny', 'discount_text',
                 'total_amount_cny', 'goods_amount_basis', 'summary_text')
CHECKOUT_PATH = '/neworder/immediateOrderConfirm.html'


def canonical_yiwugo_url(value):
    parsed = urlsplit(value if isinstance(value, str) else '')
    match = re.fullmatch(r'/product/detail/([0-9]{5,22})\.html', parsed.path)
    if (parsed.scheme != 'https' or parsed.hostname not in {'yiwugo.com', 'www.yiwugo.com'}
            or parsed.username or parsed.password or parsed.port or not match):
        raise ValueError('Unsupported YiwuGo product URL')
    return 'https://www.yiwugo.com' + parsed.path, match[1]


def _purchase_urls(capture):
    observed = urlsplit(capture.get('url') if isinstance(capture.get('url'), str) else '')
    if observed.path != CHECKOUT_PATH:
        product_url, product_id = canonical_yiwugo_url(capture.get('url'))
        return product_url, product_url, product_id, 'supplier_detail_order_summary'
    if (observed.scheme != 'https' or observed.hostname not in {'yiwugo.com', 'www.yiwugo.com'}
            or observed.username or observed.password or observed.port):
        raise ValueError('Unsupported YiwuGo checkout URL')
    product_url, product_id = canonical_yiwugo_url(capture['quote'].get('product_url'))
    return 'https://www.yiwugo.com' + CHECKOUT_PATH, product_url, product_id, 'checkout_order_preview'


def _amount(value):
    return Decimal(value) if isinstance(value, str) and re.fullmatch(r'[0-9]{1,12}(?:\.[0-9]{1,2})?', value) else None


def _matches_money(text, label, *, currency_required=False):
    money = r'[¥￥]\s*(\d+(?:,\d{3})*(?:\.\d{1,2})?)' if currency_required else MONEY
    matches = re.findall(label + r'\s*[:：]?\s*' + money + r'(?![\d.,]|\s*起)', text)
    values = {Decimal(value.replace(',', '')) for value in matches}
    return next(iter(values)) if len(values) == 1 else None


def _public_region(value):
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in REGION_PARTS if isinstance(value.get(key), str)
            and re.fullmatch(r'[\u3400-\u9fff]{2,24}', value[key])}


def _region_token(value):
    return re.sub(r'(?:省|市|区|县|镇)$', '', value) if isinstance(value, str) else ''


def _quote_fields(raw, product_id, product_url, observation_type):
    quantity = raw.get('quantity')
    if type(quantity) is not int or not 1 <= quantity <= 1_000_000:
        raise ValueError('Purchase quantity is missing')
    name = raw.get('option_name')
    if not isinstance(name, str) or not name.strip() or len(name) > 160:
        raise ValueError('Selected purchase option is missing')
    quote = {key: raw.get(key) for key in QUOTE_STRINGS if raw.get(key) is None
             or isinstance(raw.get(key), str) and len(raw[key]) <= (1200 if key == 'summary_text' else 500)}
    quote.update(platform='yiwugo', product_id=product_id, option_name=' '.join(name.split()),
                 quantity=quantity, summary_quantity=raw.get('summary_quantity'),
                 only_selected_sku_nonzero=raw.get('only_selected_sku_nonzero') is True,
                 confirmed_snapshot=raw.get('confirmed_snapshot') is True,
                 explicit_free_shipping=raw.get('explicit_free_shipping') is True,
                 stock_covers_quantity=raw.get('stock_covers_quantity') if type(raw.get('stock_covers_quantity')) is bool else None,
                 destination_selection_verified=raw.get('destination_selection_verified') is True,
                 destination=_public_region(raw.get('destination')),
                 source_type='authorized_order_preview', observation_type=observation_type,
                 product_url=product_url)
    # Preserve only the administrative portion of the visible address.
    quote['destination_text'] = ' '.join(quote['destination'].values())
    if quote.get('sku_id') and not re.fullmatch(r'[0-9]{1,32}', quote['sku_id']):
        quote['sku_id'] = None
    return quote


def purchase_verdict(quote, warehouse, captured_at, *, checked_at=None):
    blockers = []
    try:
        captured = datetime.fromisoformat(captured_at.replace('Z', '+00:00'))
        current = checked_at if checked_at is not None else datetime.now(timezone.utc)
        fresh = captured.tzinfo is not None and current - timedelta(minutes=5) <= captured <= current + timedelta(seconds=5)
    except (AttributeError, ValueError):
        fresh = False
    if not fresh or quote['confirmed_snapshot'] is not True:
        blockers.append('purchase_snapshot_unverified')
    if quote['only_selected_sku_nonzero'] is not True or type(quote['summary_quantity']) is not int \
            or quote['summary_quantity'] != quote['quantity']:
        blockers.append('purchase_quantity_unverified')
    if quote['stock_covers_quantity'] is False:
        blockers.append('purchase_stock_insufficient')

    summary = quote.get('summary_text') or ''
    shown_counts = {int(value.replace(',', '')) for value in re.findall(r'(?:合计|共)\s*(\d+(?:,\d{3})*)\s*[个件套包只组对箱卷把台片]', summary)}
    if shown_counts != {quote['quantity']}:
        blockers.append('purchase_summary_quantity_unverified')
    goods, unit, fee, total, discount = (_amount(quote.get(key)) for key in
        ('goods_amount_cny', 'unit_price_cny', 'shipping_fee_cny', 'total_amount_cny', 'discount_cny'))
    if goods is None or unit is None or goods <= 0 or unit <= 0 or unit * quote['quantity'] != goods:
        blockers.append('purchase_goods_amount_unverified')
    checkout = quote['observation_type'] == 'checkout_order_preview'
    total_label = '(?:实付金额|实付)' if checkout else '总计'
    shown_total = _matches_money(summary, total_label, currency_required=True)
    if total is None or shown_total != total:
        blockers.append('purchase_total_amount_unverified')
    if checkout and (goods is None or _matches_money(summary, '商品合计', currency_required=True) != goods):
        blockers.append('purchase_checkout_goods_amount_unverified')
    shown_fee = _matches_money(summary, '(?:含运费|运费合计|运费)')
    free_marker = bool(re.search(r'(?<!不)(?:免运费|包邮|免邮费|运费全免)', summary))
    if (fee is None or fee < 0 or fee > 0 and shown_fee != fee
            or fee == 0 and not ((free_marker or shown_fee == 0) and quote['explicit_free_shipping'])):
        blockers.append('purchase_shipping_amount_unverified')
    if fee and (quote['explicit_free_shipping'] or free_marker):
        blockers.append('purchase_shipping_amount_conflict')
    if discount is not None and discount != 0 or re.search(r'优惠|首单|首购|新人|限时|满\s*\d+.*(?:包邮|免运费)', summary):
        blockers.append('purchase_promotion_needs_review')
    if goods is not None and fee is not None and total is not None and goods + fee - (discount or 0) != total:
        blockers.append('purchase_total_does_not_match')

    observed = quote['destination']
    location_scope = ('district_reference' if observed.get('district') and observed.get('city') and observed.get('province')
                      else 'city_reference' if observed.get('city') and observed.get('province')
                      else 'province_reference' if observed.get('province') else 'destination_unknown')
    if not observed.get('province'):
        blockers.append('purchase_destination_missing')
    destination_mismatches = [key for key in REGION_PARTS if observed.get(key) and warehouse.get(key)
                              and _region_token(observed[key]) != _region_token(warehouse[key])]
    if destination_mismatches:
        blockers.append('purchase_destination_mismatch')
    if quote.get('observation_type') == 'checkout_order_preview' and not quote.get('destination_selection_verified'):
        blockers.append('purchase_destination_selection_unverified')
    complete_region = all(observed.get(key) and warehouse.get(key)
                          and _region_token(observed[key]) == _region_token(warehouse[key]) for key in REGION_PARTS)
    return {'amounts_verified': not blockers, 'verified': not blockers and complete_region,
            'destination_scope': location_scope, 'target_destination_verified': not blockers and complete_region,
            'warehouse_assignment_verified': complete_region and warehouse.get('assignment_verified') is True,
            'blockers': blockers + ([] if complete_region else ['purchase_destination_partial'])}


def save_purchase_preview(study, capture):
    if not isinstance(capture, dict) or capture.get('schema_version') != 'normal-browser-capture-v1' \
            or capture.get('status') != 'ok' or not isinstance(capture.get('quote'), dict):
        raise ValueError('Invalid purchase preview capture')
    url, product_url, product_id, observation_type = _purchase_urls(capture)
    targets = study.config.get('purchase_targets') or []
    enrolled = [canonical_yiwugo_url(target)[0] for target in targets]
    if product_url not in enrolled:
        raise ValueError('Purchase product is not enrolled in this study')
    raw = capture['quote']
    if raw.get('platform') != 'yiwugo' or raw.get('product_id') != product_id:
        raise ValueError('Purchase product identity differs from its URL')
    if raw.get('source_type') != 'authorized_order_preview' or raw.get('observation_type') != observation_type:
        raise ValueError('Purchase preview type differs from its URL')
    quote = _quote_fields(raw, product_id, product_url, observation_type)
    captured_at = capture.get('captured_at')
    if not isinstance(captured_at, str) or len(captured_at) > 64:
        raise ValueError('Purchase capture time is missing')
    retained = {'schema_version':'normal-browser-capture-v1', 'url':url, 'status':'ok',
                'captured_at':captured_at, 'quote':quote}
    if isinstance(capture.get('quote_diagnostics'), dict):
        retained['quote_diagnostics'] = _safe_diagnostics(study, capture['quote_diagnostics'])
    identity = hashlib.sha256(json.dumps(retained, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    reference = 'evidence/purchase-' + identity[:24] + '.json'
    json_file(study.root / reference, retained)
    verdict = purchase_verdict(quote, study.config.get('warehouse') or {}, captured_at)
    row = {**quote, 'capture_id':identity, 'url':url, 'captured_at':captured_at,
           'capture_channel':'normal_browser_relay', 'evidence_ref':reference,
           'evidence_sha256':hashlib.sha256((study.root / reference).read_bytes()).hexdigest(), 'verdict':verdict}
    rows = [item for item in study.state.get('purchase_previews', []) if item.get('capture_id') != identity]
    rows.append(row)
    study.state['purchase_previews'] = rows
    json_file(study.root / 'purchase-previews.json', {'schema_version':'purchase-previews-v1', 'quotes':rows})
    study.save()
    return {**study.public_status(), 'purchase_verdict':verdict, 'purchase_preview':verdict,
            'task_reason':'purchase_preview_saved' if verdict['verified'] else 'purchase_preview_saved_with_blockers'}


def _diagnostic_business_text(value):
    if not isinstance(value, str) or len(value) > 600:
        return None
    text = ' '.join(value.split())
    private_labels = r'收货|收件|地址|电话|手机|联系人|姓名|账号|账户|帐户|订单|买家|留言|物流园|街道'
    if (re.search(private_labels, text) or re.search(r'[\u3400-\u9fff]{2,}(?:省|市|镇)', text)
            or re.search(r'https?://|[\w.+-]+@[\w.-]+|[0-9]{7,}', text)
            or re.search(r'\+?[0-9][0-9 ()-]{7,}[0-9]', text)):
        return None
    return text or None


def _diagnostic_shape(item):
    tag, classes = item.get('tag'), item.get('class')
    return {
        'tag': tag.lower() if isinstance(tag, str) and re.fullmatch(r'[a-zA-Z][a-zA-Z0-9-]{0,24}', tag) else None,
        'class': classes if isinstance(classes, str) and re.fullmatch(r'[a-zA-Z0-9_ -]{0,160}', classes)
                 and not re.search(r'[0-9]{7,}', classes) else None,
    }


def _safe_diagnostics(study, raw):
    if not isinstance(raw, dict) or not isinstance(raw.get('product_ids'), list):
        raise ValueError('Purchase diagnostic identity is missing')
    targets = {canonical_yiwugo_url(url)[1] for url in study.config.get('purchase_targets') or []}
    identities = raw['product_ids']
    if not 1 <= len(identities) <= 10 or any(not isinstance(identity, str) or identity not in targets for identity in identities):
        raise ValueError('Purchase diagnostic product is not enrolled')
    ancestors = []
    raw_ancestors = raw.get('product_ancestors')
    for item in raw_ancestors[:30] if isinstance(raw_ancestors, list) else []:
        if not isinstance(item, dict):
            continue
        ancestors.append({**_diagnostic_shape(item), 'business_text':_diagnostic_business_text(item.get('business_text'))})
    quantity = raw.get('summary_quantity')
    diagnostics = {'product_ids': sorted(set(identities)), 'product_ancestors': ancestors,
                   'summary_quantity': quantity if type(quantity) is int and 1 <= quantity <= 1_000_000 else None}
    for key in ('goods_label_found', 'freight_label_found', 'payment_label_found',
                'destination_selection_verified', 'address_selection_marker_found'):
        diagnostics[key] = raw.get(key) is True
    candidates = raw.get('region_candidates')
    region_pattern = r'[\u3400-\u9fff]{2,12}(?:省|自治区|市)(?:\s+[\u3400-\u9fff]{2,12}市)?(?:\s+[\u3400-\u9fff]{2,12}(?:区|县|镇|街道))?'
    diagnostics['region_candidates'] = [candidate for candidate in candidates[:20]
        if isinstance(candidate, str) and re.fullmatch(region_pattern, candidate)] if isinstance(candidates, list) else []
    address_ancestors = raw.get('address_ancestors')
    diagnostics['address_ancestors'] = []
    for item in address_ancestors[:12] if isinstance(address_ancestors, list) else []:
        if not isinstance(item, dict):
            continue
        count = item.get('checked_radio_count')
        diagnostics['address_ancestors'].append({**_diagnostic_shape(item), 'selected':item.get('selected') is True,
            'checked_radio_count':count if type(count) is int and 0 <= count <= 100 else None})
    return diagnostics


def save_purchase_diagnostic(study, capture):
    if not isinstance(capture, dict) or capture.get('schema_version') != 'normal-browser-capture-v1':
        raise ValueError('Invalid purchase diagnostic')
    page = urlsplit(capture.get('url') if isinstance(capture.get('url'), str) else '')
    if (page.scheme != 'https' or page.hostname not in {'yiwugo.com', 'www.yiwugo.com'}
            or page.path != CHECKOUT_PATH or page.username or page.password or page.port):
        raise ValueError('Unsupported purchase diagnostic page')
    captured_at = capture.get('captured_at')
    try:
        observed = datetime.fromisoformat(captured_at.replace('Z', '+00:00'))
        current = datetime.now(timezone.utc)
        if observed.tzinfo is None or not current - timedelta(minutes=5) <= observed <= current + timedelta(seconds=5):
            raise ValueError('Purchase diagnostic is stale')
    except (AttributeError, TypeError, ValueError) as error:
        raise ValueError('Purchase diagnostic time is invalid') from error
    diagnostics = _safe_diagnostics(study, capture.get('quote_diagnostics'))
    retained = {'schema_version':'purchase-preview-diagnostic-v1', 'captured_at':captured_at,
                'url':'https://www.yiwugo.com' + CHECKOUT_PATH, 'quote_diagnostics':diagnostics}
    identity = hashlib.sha256(json.dumps(retained, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    reference = 'evidence/purchase-diagnostic-' + identity[:24] + '.json'
    json_file(study.root / reference, retained)
    row = {**retained, 'evidence_ref':reference,
           'evidence_sha256':hashlib.sha256((study.root / reference).read_bytes()).hexdigest()}
    rows = [item for item in study.state.get('purchase_diagnostics', []) if item.get('evidence_ref') != reference]
    study.state['purchase_diagnostics'] = (rows + [row])[-20:]
    study.save()
    return {**study.public_status(), 'purchase_diagnostic_saved':True, 'evidence_ref':reference}

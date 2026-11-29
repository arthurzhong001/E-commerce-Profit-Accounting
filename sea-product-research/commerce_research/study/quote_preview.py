"""Check a user-selected 1688 order summary against its local capture task."""

import hashlib
import re
from datetime import datetime, timezone
from decimal import Decimal

from ..pipeline import json_file
from .rules import freight_verdict


REGION_PARTS = ('province', 'city', 'district')
_MONEY = r'(?:[¥￥]\s*)?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?(?:\s*元)?'
_GOODS_LABEL = r'(?:商品金额|商品总额|货品金额|货品总额|商品小计|货款)'
_SHIPPING_LABEL = r'(?:另需运费|运费合计|配送运费|快递运费|物流运费|物流费用|配送费|运费|邮费)'
_PROMOTION = re.compile(r'首单|首购|首件|新人|新客|已减|限时')


def _identifier(value):
    return value if isinstance(value, str) and re.fullmatch(r'[0-9]{4,32}', value) and int(value) > 0 else None


def _public_region(value):
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in REGION_PARTS
            if isinstance(value.get(key), str) and re.fullmatch(r'[\u3400-\u9fff]{2,24}', value[key])}


def quote_claim_context(probe, offer_id, warehouse):
    if not isinstance(probe, dict) or probe.get('offer_id') != offer_id:
        raise ValueError('quote_offer_identity_unverified')
    quantity = probe.get('quantity')
    if type(quantity) is not int or not 1 <= quantity <= 1_000_000:
        raise ValueError('quote_quantity_unverified')
    sku_id = _identifier(probe.get('sku_id'))
    name = probe.get('option_name')
    name = ' '.join(name.split())[:160] if isinstance(name, str) else None
    if not sku_id and not name:
        raise ValueError('quote_selected_order_row_missing')
    return {
        'offer_id': offer_id, 'sku_id': sku_id, 'option_name': name or None, 'quantity': quantity,
        'destination': {key: warehouse.get(key) for key in REGION_PARTS if warehouse.get(key)},
        'observed_destination': _public_region(probe.get('destination')),
        'manual_preview': True,
    }


def _text(document, key):
    value = document.get(key)
    return ' '.join(value.split()) if isinstance(value, str) and len(value) <= 500 else ''


def _amount(value):
    value = str(value)
    return Decimal(value) if re.fullmatch(r'[0-9]{1,12}(?:\.[0-9]{1,2})?', value) else None


def _labeled_money(label, value):
    match = re.fullmatch(label + r'\s*[:：]?\s*' + _MONEY, value)
    if not match:
        return None
    whole, fraction = match.groups()
    return Decimal(whole.replace(',', '') + ('.' + fraction if fraction else ''))


def _region_token(text):
    return re.sub(r'(?:省|市|区|县|镇)$', '', text.strip()) if isinstance(text, str) else ''


def _observed_destination(quote, expected):
    observed = quote.get('destination')
    if not isinstance(observed, dict):
        return {}
    shown = re.sub(r'[\s/·,，]+', '', _text(quote, 'destination_text'))
    result = {}
    offset = 0
    for key in REGION_PARTS:
        region = expected.get(key)
        token = _region_token(region)
        if not token or observed.get(key) not in (region, token):
            break
        position = shown.find(token, offset)
        if position < 0:
            break
        result[key] = expected[key]
        offset = position + len(token)
    return result


def _capture_is_current(captured_at, started_at):
    try:
        captured = datetime.fromisoformat(captured_at.replace('Z', '+00:00'))
        started = datetime.fromisoformat(started_at)
        return captured.tzinfo is not None and started <= captured <= datetime.now(timezone.utc)
    except (AttributeError, TypeError, ValueError):
        return False


def check_quote_preview(quote, expected, context, captured_at, started_at):
    """Validate the visible amounts and preserve all incomplete observations."""
    destination = _observed_destination(quote, expected)
    verdict = freight_verdict({**quote, 'destination': destination}, expected, context['sku_id'],
                              context['quantity'], manual_preview=True)
    blockers = verdict['blockers']
    if (quote.get('source_type') != 'authorized_order_preview'
            or quote.get('observation_type') != 'supplier_detail_order_summary'):
        blockers.append('quote_source_unverified')
    if quote.get('offer_id') != context['offer_id']:
        blockers.append('quote_offer_identity_unverified')
    if not _identifier(quote.get('sku_id')):
        blockers.append('quote_sku_identity_unverified')
    if context['option_name'] and _text(quote, 'option_name') != context['option_name']:
        blockers.append('quote_selected_order_row_changed')
    if type(quote.get('quantity')) is not int or type(quote.get('summary_quantity')) is not int \
            or quote['summary_quantity'] != context['quantity']:
        blockers.append('quote_summary_quantity_unverified')
    if quote.get('confirmed_snapshot') is not True or not _capture_is_current(captured_at, started_at):
        blockers.append('quote_snapshot_unverified')
    if _public_region(quote.get('destination')) != context.get('observed_destination'):
        blockers.append('quote_destination_changed')

    goods = _amount(quote.get('goods_amount_cny'))
    goods_text = _text(quote, 'goods_text')
    if goods is None or goods <= 0 or _labeled_money(_GOODS_LABEL, goods_text) != goods:
        blockers.append('quote_goods_amount_unverified')
    shipping = _amount(quote.get('shipping_fee_cny'))
    shipping_text = _text(quote, 'shipping_text')
    shown_fee = _labeled_money(_SHIPPING_LABEL, shipping_text)
    free = bool(re.fullmatch(r'(?:包邮|免运费|免邮费|运费全免)', shipping_text)) or shown_fee == 0
    if shipping is None or (shipping == 0 and (not free or quote.get('explicit_free_shipping') is not True)) \
            or (shipping > 0 and (shown_fee != shipping or quote.get('explicit_free_shipping') is True)):
        blockers.append('quote_shipping_amount_unverified')

    unit = _amount(quote.get('unit_price_cny'))
    discount = _amount(quote.get('discount_cny'))
    if unit is None or unit <= 0:
        blockers.append('quote_unit_price_unverified')
    if quote.get('discount_cny') is not None and discount is None:
        blockers.append('quote_discount_unverified')
    if unit is not None and goods is not None and unit * context['quantity'] - (discount or 0) != goods:
        blockers.append('quote_goods_do_not_match_order_row')
    if quote.get('stock_covers_quantity') is False:
        blockers.append('quote_stock_insufficient')
    if quote.get('stock_covers_quantity') is not None and type(quote['stock_covers_quantity']) is not bool:
        blockers.append('quote_stock_evidence_invalid')

    promotion = bool(discount) or bool(_PROMOTION.search(
        ' '.join((goods_text, shipping_text, _text(quote, 'discount_text')))))
    return {**verdict, 'verified': not blockers}, destination, promotion


def write_reviewed_preview_quotes(root, rows):
    """Publish a manifest consumable by evaluate's reviewed quote input."""
    reviewed = {}
    for row in rows:
        if not row.get('manual_preview') or row.get('promotion_observed') \
                or row.get('capture_channel') != 'normal_browser_relay' \
                or row.get('verdict', {}).get('verified') is not True:
            continue
        reference = row['evidence_ref']
        evidence_hash = hashlib.sha256((root / reference).read_bytes()).hexdigest()
        identity = (row['offer_id'], row['sku_id'], row['quantity'])
        reviewed[identity] = {
            'offer_id': row['offer_id'], 'sku_id': row['sku_id'], 'quantity': row['quantity'],
            'goods_amount_cny': row['goods_amount_cny'], 'shipping_fee_cny': row['shipping_fee_cny'],
            'destination': row['verified_destination'], 'source_type': 'authorized_order_preview',
            'source': '1688 ' + row['observation_type'], 'evidence_path': reference,
            'evidence_sha256': evidence_hash, 'captured_at': row['captured_at'],
            'stock_covers_quantity': row.get('stock_covers_quantity'),
        }
    path = root / 'reviewed-quotes.json'
    if reviewed or path.is_file():
        json_file(path, {'schema_version': 'opportunity-reviewed-quotes-v1', 'quotes': list(reviewed.values())})

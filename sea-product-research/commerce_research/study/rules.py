"""Acceptance rules: counts, identity, factory evidence and bound freight."""
import hashlib
import json
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit, urlunsplit


DIRECT_MAIL_MARKETS = ('TH', 'MY', 'VN', 'PH', 'SG')

SHOPEE_HOSTS = {
    'TH': 'shopee.co.th',
    'MY': 'shopee.com.my',
    'VN': 'shopee.vn',
    'PH': 'shopee.ph',
    'SG': 'shopee.sg',
    'ID': 'shopee.co.id',
}

LAZADA_HOSTS = {
    'TH': 'www.lazada.co.th',
    'MY': 'www.lazada.com.my',
    'VN': 'www.lazada.vn',
    'PH': 'www.lazada.com.ph',
    'SG': 'www.lazada.sg',
    'ID': 'www.lazada.co.id',
}

MARKET_PROFILES = {
    'TH': ('THB', 'th-TH', 'Asia/Bangkok', 7, '฿'),
    'MY': ('MYR', 'ms-MY', 'Asia/Kuala_Lumpur', 8, 'RM'),
    'VN': ('VND', 'vi-VN', 'Asia/Ho_Chi_Minh', 7, '₫'),
    'PH': ('PHP', 'en-PH', 'Asia/Manila', 8, '₱'),
    'SG': ('SGD', 'en-SG', 'Asia/Singapore', 8, 'S$'),
    'ID': ('IDR', 'id-ID', 'Asia/Jakarta', 7, 'Rp'),
}


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def sales(raw, period='unknown'):
    result = {
        'raw': raw, 'value': None, 'lower_bound': None, 'display_magnitude': None,
        'precision': 'unknown', 'period': period, 'scope': 'product',
    }
    if isinstance(raw, bool) or raw is None:
        return result
    text = str(raw).strip()
    units = r'(?:k|m|千|万|萬|亿|億|พัน|หมื่น|แสน|ล้าน|ribu|rb|juta|jt|nghìn|ngàn|triệu|tr)'
    if ',' in text and not re.fullmatch(r'\d{1,3}(?:,\d{3})+(?:\.\d+)?\s*' + units + r'?\s*\+?', text, re.I):
        return result
    text = text.replace(',', '')
    match = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(' + units + r')?\s*(\+)?', text, re.I)
    if not match:
        return result
    unit = (match[2] or '').lower()
    multiplier = {
        '': 1, 'k': 1000, 'm': 1000000, '千': 1000, '万': 10000, '萬': 10000,
        '亿': 100000000, '億': 100000000,
        'พัน': 1000, 'หมื่น': 10000, 'แสน': 100000, 'ล้าน': 1000000,
        'ribu': 1000, 'rb': 1000, 'juta': 1000000, 'jt': 1000000,
        'nghìn': 1000, 'ngàn': 1000, 'triệu': 1000000, 'tr': 1000000,
    }.get(unit)
    if multiplier is None:
        return result
    value = Decimal(match[1]) * multiplier
    if value != value.to_integral_value():
        return result
    result['display_magnitude'] = int(value)
    rounded = bool(match[2] or match[3])
    result['precision'] = 'lower_bound' if match[3] else 'rounded' if match[2] else 'exact'
    result['lower_bound'] = int(value) if match[3] or not rounded else None
    result['value'] = None if rounded else int(value)
    return result


def product_identity(platform, url, market='TH'):
    p = urlsplit(url)
    if p.scheme != 'https' or p.username or p.password or p.port not in (None, 443):
        raise ValueError('Expected public HTTPS product URL')
    if platform == 'shopee' and p.hostname == SHOPEE_HOSTS.get(market):
        m = re.fullmatch(r'/product/(\d+)/(\d+)/?', p.path) or re.search(r'-i\.(\d+)\.(\d+)/?$', p.path)
        if m:
            shop, pid = m.groups()
            return platform + ':' + shop + ':' + pid, pid, shop, 'https://' + p.hostname + '/product/' + shop + '/' + pid
    if platform == 'tiktok' and p.hostname == 'shop.tiktok.com':
        m = re.fullmatch(r'/' + re.escape(market.lower()) + r'/pdp/(?:[^/]+/)?(\d{15,21})/?', p.path)
        if m:
            pid = m[1]
            return platform + ':' + pid, pid, None, 'https://shop.tiktok.com/' + market.lower() + '/pdp/' + pid
    if platform == 'lazada' and p.hostname == LAZADA_HOSTS.get(market):
        m = re.search(r'-i(\d+)(?:-s(\d+))?\.html$', p.path)
        if m:
            pid = m[1]
            return platform + ':' + pid, pid, None, f'https://{p.hostname}/products/-i{pid}.html'
    if platform == '1688' and p.hostname == 'detail.1688.com':
        m = re.fullmatch(r'/offer/(\d+)\.html', p.path)
        if m:
            return platform + ':' + m[1], m[1], None, urlunsplit((p.scheme, p.netloc, p.path, '', ''))
    raise ValueError('Unrecognized product identity or wrong country')


def supplier_offer_urls(urls):
    if not isinstance(urls, list) or not 1 <= len(urls) <= 50 or not all(isinstance(url, str) for url in urls):
        raise ValueError('supplier_targets 需要 1 至 50 个 1688 商品详情链接')
    return list(dict.fromkeys(product_identity('1688', url.strip())[3] for url in urls))


def top_sales(cards, limit=10, period='lifetime'):
    """Rank a declared search population. Rounded counts never become exact."""
    unique, rejected = {}, []
    for card in cards:
        reason = None
        if card.get('is_ad') is not False:
            reason = 'advertisement_status_unconfirmed_or_ad'
        elif card.get('category_match') is not True:
            reason = 'category_not_confirmed'
        elif card.get('sales', {}).get('period') != period:
            reason = 'sales_period_not_comparable'
        elif card.get('sales', {}).get('display_magnitude') is None:
            reason = 'sales_count_unknown'
        if reason:
            rejected.append({'key': card.get('key'), 'reason': reason})
            continue
        old = unique.get(card['key'])
        if old and old['sales'] != card['sales']:
            rejected.append({'key': card['key'], 'reason': 'conflicting_sales_snapshots'})
            unique.pop(card['key'], None)
            continue
        if any(r['key'] == card['key'] and r['reason'] == 'conflicting_sales_snapshots' for r in rejected):
            continue
        unique[card['key']] = card
    ranked = sorted(unique.values(), key=lambda c: (-c['sales']['display_magnitude'], c['key']))
    chosen = [{**card, 'rank': i + 1} for i, card in enumerate(ranked[:limit])]
    exact = len(chosen) == limit and all(c['sales']['precision'] == 'exact' for c in ranked)
    boundary_tie = len(ranked) > limit and ranked[limit - 1]['sales']['display_magnitude'] == ranked[limit]['sales']['display_magnitude']
    return {
        'items': chosen, 'requested': limit, 'eligible_population': len(ranked), 'rejected': rejected,
        'status': 'complete_within_declared_scope' if exact and not boundary_tie else
                  'rounded_or_tied_sales_ranking' if len(chosen) == limit else 'insufficient_sales_evidence',
        'national_category_top10_verified': False,
    }


def factory_verdict(record, category):
    """A shop name/badge alone is insufficient. Keep affiliated factories distinct."""
    required = ['legal_name', 'business_scope', 'production_address', 'production_evidence_url',
                'report_url', 'report_issuer', 'report_date', 'report_legal_name']
    missing = [key for key in required if not record.get(key)]
    if record.get('legal_name') != record.get('report_legal_name'):
        missing.append('report_subject_matches_legal_entity')
    if not re.search(r'生产|制造|加工', record.get('business_scope') or ''):
        missing.append('manufacturing_business_scope')
    if record.get('business_mode') != '生产加工':
        missing.append('manufacturing_business_mode')
    if record.get('product_category') != category:
        missing.append('production_matches_target_category')
    if record.get('affiliated_factory') is not False:
        missing.append('direct_factory_entity_confirmed')
    if record.get('report_current') is not True:
        missing.append('current_audit_report')
    return {
        'status': 'factory_evidence_verified' if not missing else 'factory_not_verified',
        'manufacturer_verified': not missing, 'missing': sorted(set(missing)),
        'qualification_level': 'documentary_platform_evidence_not_physical_inspection',
    }


def freight_verdict(quote, expected, sku_id, quantity, *, manual_preview=False):
    blockers = []
    for key in ('province', 'city', 'district'):
        if not expected.get(key) or quote.get('destination', {}).get(key) != expected[key]:
            blockers.append('destination_' + key)
    reference = (expected.get('mode') == 'official_transfer_warehouse_reference'
                 and expected.get('reference_destination_verified') is True and bool(expected.get('source')))
    if expected.get('assignment_verified') is not True and not reference:
        blockers.append('warehouse_assignment_not_verified')
    if quote.get('sku_id') != sku_id or quote.get('quantity') != quantity:
        blockers.append('sku_quantity_binding')
    if quote.get('only_selected_sku_nonzero') is not True:
        blockers.append('mixed_sku_quantity_not_isolated')
    if not manual_preview and quote.get('fresh_after_edit') is not True:
        blockers.append('quote_not_refreshed_after_edit')
    fee = quote.get('shipping_fee_cny')
    try:
        amount = Decimal(str(fee))
        if not amount.is_finite() or amount < 0:
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        blockers.append('shipping_fee_missing_or_invalid')
    if not quote.get('evidence_ref'):
        blockers.append('quote_evidence_missing')
    return {
        'verified': not blockers, 'blockers': blockers,
        'warehouse_assignment_verified': expected.get('assignment_verified') is True,
        'quote_scope': 'official_reference_destination' if reference else 'assigned_warehouse',
    }


def structural_match(left, right, required_fields=None):
    """Candidate generation only; matching words never certify the same SKU."""
    required = required_fields if required_fields is not None else (
        'width_mm', 'depth_mm', 'height_mm', 'weight_g', 'capacity_ml', 'material', 'pack_quantity',
    )
    if not required:
        return {
            'status': 'unknown', 'differences': [], 'unknown': ['comparison_fields'],
            'same_physical_product_confirmed': False, 'basis': 'comparison_fields_not_configured',
        }
    a, b = left.get('specs', {}), right.get('specs', {})
    known = [k for k in required if a.get(k) is not None and b.get(k) is not None]
    differences = [k for k in known if a[k] != b[k]]
    unknown = [k for k in required if k not in known]
    return {
        'status': 'mismatch' if differences else 'unknown' if unknown else 'page_specs_equal',
        'differences': differences, 'unknown': unknown,
        'same_physical_product_confirmed': False, 'basis': 'structured_sku_claims',
    }

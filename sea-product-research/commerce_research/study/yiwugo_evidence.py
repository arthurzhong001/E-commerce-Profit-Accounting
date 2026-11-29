"""Bind a retained YiwuGo quote to its offer, option, purchase quantity and receiving region."""
import hashlib
import json
from datetime import datetime
from pathlib import Path

from .opportunity import read_json
from .purchase_preview import canonical_yiwugo_url, purchase_verdict, _purchase_urls
from .rules import digest


def read_yiwugo(root, market, warehouse, offer, sku, option, quantity, capture_id=None, manual=None):
    config = read_json(root / 'config.json')
    state = read_json(root / 'state.json')
    enrolled = {pid: url for url, pid in map(canonical_yiwugo_url, config.get('purchase_targets', []))}
    if (config.get('market') != market or digest(config) != state.get('config_sha256') or offer not in enrolled
            or not (sku or option)):
        raise ValueError('义乌购批次、商品或规格未绑定')
    supplier = dict(offer_id=offer, sku_id=sku, option_name=option, url=enrolled[offer])
    if manual is not None:
        path = Path(manual).resolve()
        path.relative_to((root / 'evidence').resolve())
        row = read_json(path)
        image = (path.parent / row['image_path']).resolve()
        image.relative_to(path.parent)
        if (capture_id or row.get('source_type') != 'user_provided_order_preview_screenshot'
                or row.get('platform') != 'yiwugo' or canonical_yiwugo_url(row['product_url'])[1] != offer
                or row.get('product_id') != offer or row.get('quantity') != quantity or row.get('option_name') != option
                or (sku and row.get('sku_id') != sku) or hashlib.sha256(image.read_bytes()).hexdigest() != row.get('image_sha256')):
            raise ValueError('手工义乌购记录与原截图、商品或规格不符')
        from .purchase_preview import _amount
        unit, goods = _amount(row.get('unit_price_cny')), _amount(row.get('goods_amount_cny'))
        if unit is None or unit <= 0 or goods != unit * quantity:
            raise ValueError('截图货款与采购数量不符')
        return supplier, dict(goods_amount_cny=str(goods), quantity=quantity, evidence_ref=str(path),
                              original_evidence=str(image), captured_at=row.get('observed_on'),
                              market_capture=False, source_type=row['source_type']), ['手工截图货价待核，仓区及运费待确认']

    manifest = read_json(root / 'purchase-previews.json')
    if manifest.get('schema_version') != 'purchase-previews-v1':
        raise ValueError('无法识别义乌购采购预览')
    matches = [row for row in manifest['quotes'] if row.get('product_id') == offer and row.get('quantity') == quantity
               and (not sku or row.get('sku_id') == sku) and (not option or row.get('option_name') == option)
               and (not capture_id or row.get('capture_id') == capture_id)]
    if len(matches) != 1:
        raise ValueError('需要唯一匹配货号、选项及采购量的预览，多条时请指定 purchase_capture_id')
    row = matches[0]
    reference = (root / row['evidence_ref']).resolve()
    reference.relative_to((root / 'evidence').resolve())
    data = reference.read_bytes()
    if row not in state.get('purchase_previews', []) or hashlib.sha256(data).hexdigest() != row.get('evidence_sha256'):
        raise ValueError('义乌购预览与原批次或原件摘要不符')
    raw = json.loads(data)
    retained = raw['quote']
    _, url, pid, kind = _purchase_urls(raw)
    if (raw.get('status') != 'ok' or pid != offer or url != enrolled[offer] or row.get('capture_channel') != 'normal_browser_relay'
            or retained.get('observation_type') != kind or retained.get('source_type') != 'authorized_order_preview'
            or raw.get('captured_at') != row.get('captured_at') or any(row.get(k) != v for k,v in retained.items())):
        raise ValueError('义乌购原件身份或金额与预览不符')
    when = raw['captured_at']
    verdict = purchase_verdict(retained, warehouse, when, checked_at=datetime.fromisoformat(when.replace('Z','+00:00')))
    problems = set(verdict['blockers']) | set(row['verdict']['blockers'])
    supplier.update(option_name=retained['option_name'], sku_id=retained.get('sku_id'), evidence_ref=str(reference),
                    stock_available=retained.get('stock_covers_quantity'), captured_at=when)
    quote = dict(quantity=quantity, destination=retained['destination'], captured_at=when, evidence_ref=str(reference),
                 source_type=kind, stock_covers_quantity=retained.get('stock_covers_quantity'), market_capture=False)
    # A destination failure may leave the goods amount usable; it cannot certify freight to the requested warehouse.
    freight_only = {'purchase_destination_mismatch','purchase_destination_partial','purchase_destination_missing',
                    'purchase_destination_selection_unverified'}
    if retained.get('shipping_fee_cny') is None and any(
            word in (retained.get('shipping_text') or '') for word in ('待议', '到付')):
        freight_only.update(('purchase_total_amount_unverified','purchase_shipping_amount_unverified'))
    if not (problems - freight_only):
        quote.update(goods_amount_cny=retained['goods_amount_cny'], market_capture=True)
    assigned = verdict['warehouse_assignment_verified'] and row['verdict'].get('warehouse_assignment_verified') is True and not problems
    if not problems:
        field = 'shipping_fee_cny' if assigned else 'reference_shipping_fee_cny'
        quote[field] = retained['shipping_fee_cny']
    quote['warehouse_assignment_verified'] = bool(assigned)
    if not assigned:
        problems.add('assigned_warehouse_freight_unverified')
    return supplier, quote, sorted(problems)

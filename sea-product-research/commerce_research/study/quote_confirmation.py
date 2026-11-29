"""Bind an archived purchase preview to explicit user-confirmed option and address."""

import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from ..pipeline import json_file
from ..recovery import FileLease
from .data_paths import data_path
from .quote_preview import check_quote_preview
from .rules import digest, product_identity


REGION_PARTS = ('province', 'city', 'district')
CONFIRMATION_SCHEMA = 'purchase-quote-confirmation-v1'
MANIFEST_SCHEMA = 'purchase-quote-confirmations-v1'
COST_SCHEMA = 'confirmed-purchase-costs-v1'


def _read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def _required_text(document, key):
    value = document.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > 2000:
        raise ValueError(f'Confirmation requires {key}')
    return value.strip()


def _sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _source_capture(root, evidence_path):
    source = (root / evidence_path).resolve()
    source.relative_to(root / 'evidence')
    if not source.is_file():
        raise ValueError('The retained preview evidence is missing')
    relative = source.relative_to(root).as_posix()
    state = _read(root / 'state.json')
    task = next((row for row in state['tasks'] if row.get('kind') == 'quote'
                 and row.get('evidence') == relative
                 and row.get('capture_channel') == 'normal_browser_relay'), None)
    capture = _read(source)
    if not task or task.get('evidence_sha256') != digest(capture):
        raise ValueError('The preview must match a retained live browser quote capture')
    if capture.get('schema_version') != 'normal-browser-capture-v1' or capture.get('status') != 'ok':
        raise ValueError('The source is not a readable purchase preview')
    quote = capture.get('quote')
    if not isinstance(quote, dict):
        raise ValueError('The source contains no purchase quote')
    if product_identity('1688', capture.get('url', ''))[1] != quote.get('offer_id'):
        raise ValueError('The preview page and offer identity differ')
    return source, task, capture, quote


def _destination(document, warehouse, observed):
    destination = document.get('destination')
    if not isinstance(destination, dict):
        raise ValueError('Confirmation requires the destination')
    values = {key: _required_text(destination, key) for key in REGION_PARTS}
    if any(values[key] != warehouse.get(key) for key in REGION_PARTS):
        raise ValueError('The confirmed province, city and district must match the study warehouse')
    for key in REGION_PARTS:
        if observed.get(key) and observed[key] != values[key]:
            raise ValueError(f'The confirmed {key} conflicts with the observed destination')
    address = _required_text(destination, 'address')
    configured_address = warehouse.get('reference_address') or warehouse.get('address')
    if not isinstance(configured_address, str) or address != configured_address.strip():
        raise ValueError('The confirmed full address must match the study warehouse address')
    return {**values, 'address': address}


def _check_existing_rows(root, rows):
    for row in rows:
        source = (root / row['evidence_path']).resolve()
        source.relative_to(root / 'evidence')
        if _sha256(source) != row.get('evidence_sha256'):
            raise ValueError('Previously confirmed preview evidence changed')
        provenance = (root / row['confirmation_evidence_path']).resolve()
        provenance.relative_to(root / 'evidence')
        if _sha256(provenance) != row.get('confirmation_evidence_sha256'):
            raise ValueError('Previously retained confirmation changed')


def confirmed_option_estimate(root, warehouse, offer, sku, quantity, option):
    manifest = _read(root / 'confirmed-purchase-costs.json')
    if manifest.get('schema_version') != COST_SCHEMA:
        raise ValueError('无法识别 1688 复购报价')
    matches = [r for r in manifest['quotes'] if (r['offer_id'], r['quantity'], r['confirmed_option_name']) ==
               (offer, quantity, option) and (not sku or sku == r.get('sku_id'))]
    if len(matches) != 1:
        raise ValueError('未找到唯一的 1688 复购报价')
    row = matches[0]
    _check_existing_rows(root, matches)
    source, _, capture, raw = _source_capture(root, row['evidence_path'])
    confirmation = _read(root / row['confirmation_evidence_path'])
    if (raw.get('quantity') != quantity or raw.get('offer_id') != offer or confirmation.get('offer_id') != offer
            or confirmation.get('confirmed_option_name') != option or raw.get('option_name') != confirmation.get('observed_option_name')
            or (sku and raw.get('sku_id') != sku) or not all(confirmation.get(k) is True for k in
                ('option_confirmation','destination_confirmation','repeat_shipping_confirmed'))):
        raise ValueError('1688 复购报价与原件或选项确认不符')
    dest = confirmation['destination']
    same = all(dest.get(k) and dest[k] == warehouse.get(k) for k in REGION_PARTS)
    return dict(quantity=quantity, goods_amount_cny=str(Decimal(raw['unit_price_cny']) * quantity), shipping_fee_cny=None,
                reference_shipping_fee_cny=raw['shipping_fee_cny'] if same else None, destination={k:dest[k] for k in REGION_PARTS},
                captured_at=capture['captured_at'], market_capture=False, source_type='confirmed_option_estimate',
                evidence_ref=str(source), original_evidence=str(root / row['confirmation_evidence_path']))


def confirm_purchase_quote(study_path, evidence_path, confirmation_path):
    """Retain human proof and derive ordinary costs without creating a numeric SKU."""
    root = data_path(study_path)
    input_path = data_path(confirmation_path)
    document = _read(input_path)
    if document.get('schema_version') != CONFIRMATION_SCHEMA:
        raise ValueError('Unknown purchase quote confirmation schema')
    source_text = _required_text(document, 'source')
    statement = _required_text(document, 'statement')
    if document.get('repeat_shipping_confirmed') is not True:
        raise ValueError('Explicit repeat-shipping confirmation is required')
    if document.get('option_confirmation') is not True or document.get('destination_confirmation') is not True:
        raise ValueError('Explicit option and destination confirmations are required')

    with FileLease(root / 'quote-confirmations.lock'):
        source, task, capture, quote = _source_capture(root, evidence_path)
        config = _read(root / 'config.json')
        state = _read(root / 'state.json')
        if state.get('config_sha256') != digest(config):
            raise ValueError('The retained study configuration changed')
        if document.get('offer_id') != quote.get('offer_id'):
            raise ValueError('The confirmed offer does not match the preview')
        observed_option = _required_text(document, 'observed_option_name')
        confirmed_option = _required_text(document, 'confirmed_option_name')
        if observed_option != quote.get('option_name') or observed_option not in confirmed_option:
            raise ValueError('The confirmation must identify the exact observed option')
        destination = _destination(document, config.get('warehouse') or {}, quote.get('destination') or {})
        context = {**task['context'], 'observed_destination': {
            key: value for key, value in (quote.get('destination') or {}).items()
            if key in REGION_PARTS and isinstance(value, str) and value}}
        verdict, _, promotion = check_quote_preview(
            {**quote, 'evidence_ref': source.relative_to(root).as_posix()},
            config['warehouse'], context, capture.get('captured_at'), task.get('started_at'))
        covered_by_confirmation = {'quote_sku_identity_unverified',
                                   'destination_province', 'destination_city', 'destination_district'}
        unresolved = set(verdict['blockers']) - covered_by_confirmation
        if unresolved:
            raise ValueError('The original preview has unresolved evidence issues: ' + ', '.join(sorted(unresolved)))
        unit = Decimal(quote['unit_price_cny'])
        quantity = quote['quantity']
        freight = Decimal(quote['shipping_fee_cny'])
        ordinary_goods = unit * quantity
        observed_goods = Decimal(quote['goods_amount_cny'])
        confirmed_at = datetime.now(timezone.utc).isoformat()
        identity = digest({'evidence_sha256': _sha256(source), 'confirmation': document})[:24]
        retained_confirmation = root / 'evidence' / ('confirmation-' + identity + '.json')
        if retained_confirmation.is_file():
            retained = _read(retained_confirmation)
            if {key: value for key, value in retained.items() if key != 'recorded_at'} != document:
                raise ValueError('The retained confirmation differs from the supplied confirmation')
            confirmed_at = retained['recorded_at']
        else:
            json_file(retained_confirmation, {**document, 'recorded_at': confirmed_at})
        record = {
            'offer_id': quote['offer_id'], 'sku_id': quote.get('sku_id'),
            'observed_option_name': observed_option, 'confirmed_option_name': confirmed_option,
            'identity_basis': 'user_confirmed_descriptive_option',
            'quantity': quantity, 'destination': destination,
            'destination_basis': 'user_confirmed_saved_address',
            'warehouse_assignment_verified': config['warehouse'].get('assignment_verified') is True,
            'quote_scope': verdict['quote_scope'],
            'observed_goods_amount_cny': format(observed_goods, 'f'),
            'observed_discount_cny': quote.get('discount_cny'),
            'promotion_observed': promotion,
            'ordinary_unit_price_cny': format(unit, 'f'),
            'ordinary_goods_amount_cny': format(ordinary_goods, 'f'),
            'shipping_fee_cny': format(freight, 'f'),
            'domestic_cost_per_unit_cny': format((ordinary_goods + freight) / quantity, 'f'),
            'cost_basis': 'observed_unit_price_with_user_confirmed_repeat_freight',
            'source': source_text, 'statement': statement,
            'captured_at': capture['captured_at'], 'confirmed_at': confirmed_at,
            'evidence_path': source.relative_to(root).as_posix(),
            'evidence_sha256': _sha256(source),
            'confirmation_evidence_path': retained_confirmation.relative_to(root).as_posix(),
            'confirmation_evidence_sha256': _sha256(retained_confirmation),
            'original_preview_blockers': verdict['blockers'],
            'numeric_sku_verified': bool(quote.get('sku_id')),
            'future_price_verified': False,
        }
        manifest_path = root / 'quote-confirmations.json'
        existing = _read(manifest_path) if manifest_path.is_file() else {'schema_version': MANIFEST_SCHEMA, 'quotes': []}
        if existing.get('schema_version') != MANIFEST_SCHEMA or not isinstance(existing.get('quotes'), list):
            raise ValueError('Unknown retained confirmations manifest')
        _check_existing_rows(root, existing['quotes'])
        # A later confirmation supersedes this same source record, while its raw proof remains archived.
        rows = [row for row in existing['quotes'] if row['evidence_path'] != record['evidence_path']]
        rows.append(record)
        json_file(manifest_path, {'schema_version': MANIFEST_SCHEMA, 'quotes': rows})
        json_file(root / 'confirmed-purchase-costs.json', {
            'schema_version': COST_SCHEMA,
            'scope': 'descriptive_option_procurement_estimate',
            'generated_at': confirmed_at, 'quotes': rows,
        })
    return {'confirmed_quotes': len(rows), 'manifest': str(manifest_path),
            'costs': str(root / 'confirmed-purchase-costs.json'),
            'offer_id': record['offer_id'], 'option_name': confirmed_option,
            'quantity': quantity, 'ordinary_goods_amount_cny': record['ordinary_goods_amount_cny'],
            'shipping_fee_cny': record['shipping_fee_cny'],
            'domestic_cost_per_unit_cny': record['domestic_cost_per_unit_cny']}

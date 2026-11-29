"""Bind local retail observations and 1688 quotes to a candidate's exact SKUs."""
import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .data_paths import data_path
from .rules import digest, product_identity


_REGION_PARTS = ('province', 'city', 'district')
_REVIEWED_QUOTE_TYPES = {'supplier_written_quote', 'authorized_order_preview'}
_CHINA_TIME = timezone(timedelta(hours=8))


def _read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def _contained_path(root, relative):
    path = (root / relative).resolve()
    path.relative_to(root)
    return path


def _capture_ref(root, state, reference, kind, platform):
    if not reference:
        return None, False
    path = _contained_path(root, reference)
    task = next((item for item in state.get('tasks', [])
                 if item.get('evidence') == reference and item.get('kind') == kind
                 and item.get('platform') == platform and item.get('status') == 'done'), None)
    if not task:
        return (str(path) if path.is_file() else None), False
    if digest(_read_json(path)) != task.get('evidence_sha256'):
        raise ValueError(f'Retained capture changed: {path}')
    return str(path), task.get('capture_channel') == 'normal_browser_relay'


def _batch_product(batch, offer_id):
    checkpoint = _read_json(batch / 'checkpoint.json')
    entry = checkpoint['items'].get(offer_id)
    if not entry or entry.get('status') not in ('collected', 'partial'):
        return None, None, False
    result_path = _contained_path(batch, entry['result_path'])
    evidence_path = _contained_path(batch, entry['evidence_path'])
    result_bytes = result_path.read_bytes()
    if (hashlib.sha256(result_bytes).hexdigest() != entry['result_sha256']
            or hashlib.sha256(evidence_path.read_bytes()).hexdigest() != entry['evidence_id']):
        raise ValueError(f'Retained 1688 capture changed: {batch}')
    product = json.loads(result_bytes)
    if product.get('offer_id') != offer_id or product.get('evidence_id') != entry['evidence_id']:
        raise ValueError(f'Retained 1688 offer identity differs: {result_path}')
    market_capture = checkpoint.get('source_mode') == 'browser' and product.get('market_capture') is True
    return product, str(evidence_path), market_capture


def _amount(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return format(amount, 'f') if amount.is_finite() and amount >= 0 else None


def _region(record):
    parts = [record.get(part) for part in _REGION_PARTS]
    return ''.join(parts) if all(isinstance(part, str) and part.strip() for part in parts) else None


def _quote(row, *, quantity, region, local_destination_verified, bound, evidence_ref,
           market_capture, captured_at, warehouse):
    if not bound or not evidence_ref:
        return None
    freight = _amount(row.get('shipping_fee_cny')) if local_destination_verified and region else None
    assigned = (local_destination_verified and warehouse.get('assignment_verified') is True
                and region and region == _region(warehouse))
    return {
        'quantity': quantity,
        'goods_amount_cny': _amount(row.get('goods_amount_cny')),
        'shipping_fee_cny': freight if assigned else None,
        'reference_shipping_fee_cny': freight if not assigned else None,
        'delivery_region': region,
        'binding_verified': True,
        'warehouse_assignment_verified': bool(assigned),
        'evidence_ref': evidence_ref,
        'market_capture': market_capture,
        'captured_at': captured_at,
        'stock_covers_quantity': row.get('stock_covers_quantity'),
        'checkout_verified': row.get('checkout_verified') is True,
        'purchase_verified': row.get('purchase_verified') is True,
    }


def _state_quotes(root, state, offer_id, sku_id, quantity, warehouse):
    for row in reversed(state.get('quotes', [])):
        if (row.get('offer_id'), row.get('sku_id'), row.get('quantity')) != (offer_id, sku_id, quantity):
            continue
        manual = row.get('manual_preview') is True
        if manual and row.get('verdict', {}).get('verified') is not True:
            continue
        snapshot_field = 'confirmed_snapshot' if manual else 'fresh_after_edit'
        bound = row.get('only_selected_sku_nonzero') is True and row.get(snapshot_field) is True
        reference = row.get('evidence_ref')
        evidence_ref, market_capture = _capture_ref(root, state, reference, 'quote', '1688')
        if not evidence_ref:
            continue
        capture = _read_json(Path(evidence_ref))
        observed = capture.get('quote', {})
        fields = ('sku_id', 'quantity', 'goods_amount_cny', 'shipping_fee_cny', 'destination',
                  'only_selected_sku_nonzero', snapshot_field)
        observed_offer = product_identity('1688', capture.get('url', ''))[1]
        if observed_offer != offer_id or any(observed.get(field) != row.get(field) for field in fields):
            raise ValueError(f'Quote differs from retained capture: {evidence_ref}')
        destination = row.get('verified_destination', {}) if manual else row.get('destination', {})
        result = _quote(row, quantity=quantity, region=_region(destination),
                        local_destination_verified=True, bound=bound,
                        evidence_ref=evidence_ref, market_capture=market_capture and not row.get('promotion_observed'),
                        captured_at=capture.get('captured_at'), warehouse=warehouse)
        if result:
            yield result


def _batch_quotes(product, sku_id, quantity, evidence_ref, market_capture, warehouse):
    for row in product.get('quantity_quotes', []):
        if (row.get('offer_id'), row.get('sku_id'), row.get('quantity')) != (product['offer_id'], sku_id, quantity):
            continue
        result = _quote(row, quantity=quantity, region=row.get('expected_delivery_region'),
                        local_destination_verified=row.get('destination_verified') is True,
                        bound=row.get('binding_verified') is True, evidence_ref=evidence_ref,
                        market_capture=market_capture, captured_at=product.get('captured_at'),
                        warehouse=warehouse)
        if result:
            yield result


def _reviewed_quote_path(root, value):
    resolved = Path(value).resolve()
    return resolved if resolved.is_relative_to(root) else data_path(resolved)


def _reviewed_quote_row(root, manifest, row, warehouse, now):
    source = row.get('source')
    source_type = row.get('source_type')
    if (not isinstance(source_type, str) or source_type not in _REVIEWED_QUOTE_TYPES
            or not isinstance(source, str) or not source.strip()):
        raise ValueError('Reviewed quote must identify the supplier letter or authorized order preview')

    captured_raw = row.get('captured_at')
    try:
        captured = datetime.fromisoformat(captured_raw.replace('Z', '+00:00'))
    except (AttributeError, ValueError) as error:
        raise ValueError('Reviewed quote requires an ISO timestamp with timezone') from error
    if captured.tzinfo is None or captured > now:
        raise ValueError('Reviewed quote timestamp must have a timezone and be in the past')
    expires_on = row.get('expires_on')
    if expires_on is not None:
        if not isinstance(expires_on, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', expires_on):
            raise ValueError('Reviewed quote expiry must use YYYY-MM-DD')
        expiry = date.fromisoformat(expires_on)
        if expiry < captured.astimezone(_CHINA_TIME).date():
            raise ValueError('Reviewed quote expiry precedes its capture date')
        if now.astimezone(_CHINA_TIME).date() > expiry:
            return None

    destination = row.get('destination')
    if not isinstance(destination, dict) or not _region(destination):
        raise ValueError('Reviewed quote requires an explicit province, city and district')
    region = {key: destination[key].strip() for key in _REGION_PARTS}
    assigned_region = all(region[key] == warehouse.get(key) for key in _REGION_PARTS)

    goods = _amount(row.get('goods_amount_cny'))
    shipping_input = row.get('shipping_fee_cny')
    freight = _amount(shipping_input)
    if goods is None or Decimal(goods) <= 0 or (shipping_input is not None and freight is None):
        raise ValueError('Reviewed quote requires a positive CNY batch goods amount and any stated freight must be nonnegative')
    stock = row.get('stock_covers_quantity')
    if stock is not None and type(stock) is not bool:
        raise ValueError('Reviewed quote stock coverage must be true, false or null')

    reference = row.get('evidence_path')
    checksum = row.get('evidence_sha256')
    if (not isinstance(reference, str) or not reference.strip()
            or not isinstance(checksum, str) or not re.fullmatch(r'[0-9A-Fa-f]{64}', checksum)):
        raise ValueError('Reviewed quote requires its original evidence file and SHA-256')
    evidence = _reviewed_quote_path(root, manifest.parent / reference)
    if evidence == manifest or not evidence.is_file() or not evidence.stat().st_size:
        raise ValueError(f'Reviewed quote evidence must be a separate nonempty file: {evidence}')
    evidence_hasher = hashlib.sha256()
    with evidence.open('rb') as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b''):
            evidence_hasher.update(chunk)
    actual = evidence_hasher.hexdigest()
    if actual != checksum.lower():
        raise ValueError(f'Reviewed quote evidence changed: {evidence}')

    quote = _quote({'goods_amount_cny': goods, 'shipping_fee_cny': freight, 'stock_covers_quantity': stock},
                   quantity=row['quantity'], region=_region(region), local_destination_verified=True,
                   bound=True, evidence_ref=str(evidence), market_capture=True,
                   captured_at=captured.astimezone(timezone.utc).isoformat(),
                   warehouse=warehouse if assigned_region else {})
    return {**quote, 'source_type': source_type, 'source': source.strip(), 'destination': region,
            'evidence_sha256': actual, 'review_ref': str(manifest), 'expires_on': expires_on}


def _reviewed_quotes(root, path, offer_id, sku_id, quantity, warehouse):
    manifest = _reviewed_quote_path(root, path)
    document = _read_json(manifest)
    if (not isinstance(document, dict) or document.get('schema_version') != 'opportunity-reviewed-quotes-v1'
            or not isinstance(document.get('quotes'), list)):
        raise ValueError(f'Unsupported reviewed quote manifest: {manifest}')
    now = datetime.now(timezone.utc)
    matches = [row for row in document['quotes'] if isinstance(row, dict) and type(row.get('quantity')) is int
               and (row.get('offer_id'), row.get('sku_id'), row.get('quantity')) == (offer_id, sku_id, quantity)]
    quotes = []
    for row in matches:
        if not all(isinstance(value, str) and re.fullmatch(r'[0-9]{1,30}', value) and value.strip('0')
                   for value in (offer_id, sku_id)):
            raise ValueError('Reviewed quote requires explicit numeric offer and SKU identities')
        quote = _reviewed_quote_row(root, manifest, row, warehouse, now)
        if quote:
            quotes.append(quote)
    if not quotes:
        return [], ['reviewed_quote_expired' if matches else 'reviewed_quote_sku_or_quantity_not_found']
    distinct = {}
    for quote in quotes:
        key = (quote['captured_at'], tuple(quote['destination'][part] for part in _REGION_PARTS))
        amounts = tuple(Decimal(quote[field]) if quote[field] is not None else None
                        for field in ('goods_amount_cny', 'shipping_fee_cny', 'reference_shipping_fee_cny'))
        signature = (amounts, quote['stock_covers_quantity'])
        if key in distinct and distinct[key] != signature:
            raise ValueError(f'Conflicting reviewed amounts for the same SKU, quantity and destination: {manifest}')
        distinct[key] = signature
    return quotes, []


def _reviewed_batches(root, platform, product_key, retail_sku_id, offer_id, supplier_sku_id):
    manifest = root / 'reviewed-sourcing.json'
    if not manifest.is_file():
        return
    document = _read_json(manifest)
    if document.get('schema_version') != 'retained-sourcing-review-v1':
        raise ValueError(f'Unsupported sourcing review: {manifest}')
    for group in document['groups']:
        anchor = group.get(platform) or {}
        if (anchor.get('product_key'), anchor.get('sku_id')) != (product_key, retail_sku_id):
            continue
        for candidate in group.get('suppliers', []):
            if (candidate.get('offer_id'), candidate.get('sku_id')) == (offer_id, supplier_sku_id):
                yield _contained_path(root.parent.parent, root / candidate['batch'])


def _comparison(root, product_key, retail_sku_id, offer_id, supplier_sku_id, platform='1688', pack=1):
    path = root / 'sku-match-reviews.json'
    if not path.is_file():
        return None, None, None, None
    document = _read_json(path)
    if document.get('schema_version') != 'opportunity-sku-match-reviews-v1':
        raise ValueError(f'Unsupported SKU match review: {path}')
    fields = ('retail_product_key', 'retail_sku_id', 'offer_id', 'supplier_sku_id')
    identity = (product_key, retail_sku_id, offer_id, supplier_sku_id)
    if not all(identity):
        return None, None, None, None
    matches = [row for row in document['matches'] if tuple(row.get(field) for field in fields) == identity
               and row.get('supplier_platform', '1688') == platform and row.get('pieces_per_selling_unit', 1) == pack]
    if not matches:
        return None, None, None, None
    if len(matches) != 1:
        raise ValueError(f'Duplicate SKU match reviews for {identity}: {path}')
    row = matches[0]
    status = row.get('status')
    basis = row.get('basis')
    evidence_ref = row.get('evidence_ref')
    if (status not in ('exact', 'mismatch')
            or not all(isinstance(value, str) and value.strip() for value in (basis, evidence_ref))):
        raise ValueError(f'Exact or mismatch review must state its basis and evidence: {path}')
    return status == 'exact', str(path), evidence_ref, basis


def extract_evidence(study_dir, *, retail_platform, retail_sku_id, offer_id, supplier_sku_id,
                     quantity, retail_product_key=None, quote_batch=None, warehouse=None, reviewed_quote_file=None,
                     supplier_platform='1688', pieces_per_selling_unit=1, purchase_study=None,
                     option_name=None, capture_id=None, market=None, manual_preview_file=None):
    """Reads saved evidence without turning page prices into expected seller proceeds.

    The standalone quote directory, when supplied, is the selected supplier source.
    Archived review manifests can locate provider captures but do not certify a match.
    An explicit reviewed quote file supplies the quote for this case while listing
    observations remain separate SKU evidence.
    """
    if retail_platform not in (None, 'shopee', 'tiktok'):
        raise ValueError('Select a retail platform: shopee or tiktok, or null when only supplier evidence is available')
    if type(quantity) is not int or quantity < 1:
        raise ValueError('Quote quantity must be a positive integer')
    root = Path(study_dir).resolve()
    warehouse = warehouse or {}
    state = _read_json(root / 'state.json')
    if state.get('schema_version') != 'product-study-state-v1':
        raise ValueError('Unsupported product study state')

    candidates = [(key, product, sku) for key, product in state['products'].items()
                  if retail_platform and product.get('platform') == retail_platform and retail_product_key in (None, key)
                  for sku in product.get('variants', []) if sku.get('sku_id') == retail_sku_id]
    if len(candidates) > 1:
        raise ValueError('Multiple retail SKU matches; specify retail_product_key')
    retail = None
    blockers = []
    if candidates:
        retail_product_key, product, sku = candidates[0]
        reference, live = _capture_ref(root, state, product.get('evidence_ref'), 'detail', retail_platform)
        retail = {'platform': retail_platform, 'product_key': retail_product_key, 'sku_id': retail_sku_id,
                  'price': _amount(sku.get('price')), 'currency': sku.get('currency'),
                  'stock_available': sku.get('stock_available'), 'url': product.get('url'),
                  'captured_at': product.get('captured_at'), 'evidence_ref': reference,
                  'market_capture': live}
    if not retail:
        blockers.append('retail_sku_not_captured')
    elif not retail['market_capture'] or retail['price'] is None or retail['stock_available'] is not True:
        blockers.append('retail_price_or_availability_unverified')

    comparable, comparison_ref, support_ref, basis = _comparison(
        root, retail['product_key'] if retail else None, retail_sku_id, offer_id, supplier_sku_id,
        supplier_platform, pieces_per_selling_unit)
    if comparable is not True:
        blockers.append('sku_mismatch' if comparable is False else 'sku_comparison_unverified')

    if supplier_platform == 'yiwugo':
        from .yiwugo_evidence import read_yiwugo
        if quote_batch or reviewed_quote_file:
            raise ValueError('义乌购需选择义乌购采购预览')
        supplier, quote, missing = read_yiwugo(Path(purchase_study or root).resolve(), market, warehouse,
            offer_id, supplier_sku_id, option_name, quantity, capture_id, manual_preview_file)
        return dict(retail=retail, supplier=supplier, quote=quote, comparable=comparable,
                    comparison_evidence_ref=comparison_ref, comparison_support_ref=support_ref,
                    comparison_basis=basis, blockers=blockers + missing)
    if supplier_platform != '1688' or manual_preview_file or capture_id:
        raise ValueError('货源平台与所选报价格式不一致')
    if purchase_study:
        if quote_batch:
            raise ValueError('只能选择一个供货采集批次')
        root = Path(purchase_study).resolve()
        state = _read_json(root / 'state.json')
        source_config = _read_json(root / 'config.json')
        if source_config.get('market') != market or digest(source_config) != state.get('config_sha256'):
            raise ValueError('1688 报价批次与配置或市场不符')
    supplier_choices = []
    if quote_batch:
        supplier_choices.append(_batch_product(Path(quote_batch).resolve(), offer_id))
    else:
        product = state['suppliers'].get(offer_id)
        if product:
            reference, live = _capture_ref(root, state, product.get('evidence_ref'), 'supplier_detail', '1688')
            supplier_choices.append((product, reference, live))
        if retail and not purchase_study:
            batches = _reviewed_batches(root, retail_platform, retail_product_key, retail_sku_id,
                                        offer_id, supplier_sku_id)
            supplier_choices.extend(_batch_product(batch, offer_id) for batch in dict.fromkeys(batches))
    if reviewed_quote_file is not None:
        quotes, review_blockers = _reviewed_quotes(root, reviewed_quote_file, offer_id, supplier_sku_id,
                                                  quantity, warehouse)
        blockers.extend(review_blockers)
    else:
        quotes = [] if quote_batch else list(_state_quotes(root, state, offer_id, supplier_sku_id, quantity, warehouse))
        if option_name and not supplier_sku_id and not quote_batch:
            from .quote_confirmation import confirmed_option_estimate
            confirmed = confirmed_option_estimate(root, warehouse, offer_id, supplier_sku_id, quantity, option_name)
            quotes = [confirmed] if confirmed else []
    supplier = None
    for product, reference, live in supplier_choices:
        if not product:
            continue
        sku = next((item for item in product.get('skus', []) if item.get('sku_id') == supplier_sku_id), None)
        if not sku:
            continue
        offer_moq = product.get('minimum_order_quantity')
        sku_moq = sku.get('sku_minimum_quantity')
        moq = max((value for value in (offer_moq, sku_moq) if type(value) is int and value > 0), default=None)
        record = {'offer_id': offer_id, 'sku_id': supplier_sku_id, 'option_name':sku.get('specification'),
                  'observed_unit_price_cny': _amount(sku.get('observed_price_cny')),
                  'moq': moq, 'offer_moq': offer_moq, 'sku_moq': sku_moq,
                  'stock_available': sku.get('stock_available'), 'available_quantity': sku.get('available_quantity'),
                  'unit': product.get('unit'), 'url': product.get('url'), 'captured_at': product.get('captured_at'),
                  'evidence_ref': reference, 'market_capture': live}
        factory = state.get('factory_records', {}).get(offer_id) or {}
        factory_ref = factory.get('evidence_ref')
        if factory_ref and factory.get('verdict', {}).get('manufacturer_verified') is True:
            task = next((t for t in state['tasks'] if t.get('evidence') == factory_ref
                         and t.get('kind') in ('supplier_detail', 'factory')), {})
            checked, from_browser = _capture_ref(root, state, factory_ref, task.get('kind'), '1688')
            if from_browser:
                record.update(factory_role='已核实工厂', factory_evidence=checked)
        if not supplier or (live and not supplier['market_capture']):
            supplier = record
        if reviewed_quote_file is None and (supplier_sku_id or not option_name):
            quotes.extend(_batch_quotes(product, supplier_sku_id, quantity, reference, live, warehouse))
    if not supplier or not supplier['market_capture']:
        blockers.append('supplier_sku_capture_unverified')

    quote = max(quotes, key=lambda item: (
        item['market_capture'], item['shipping_fee_cny'] is not None,
        item['goods_amount_cny'] is not None, item.get('captured_at') or ''), default=None)
    if not quote or not quote['market_capture'] or quote['goods_amount_cny'] is None:
        blockers.append('bound_goods_quote_unverified')
    if not quote or not quote['market_capture'] or quote['shipping_fee_cny'] is None:
        blockers.append('assigned_warehouse_freight_unverified')
    return {'retail': retail, 'supplier': supplier, 'quote': quote, 'comparable': comparable,
            'comparison_evidence_ref': comparison_ref, 'comparison_support_ref': support_ref,
            'comparison_basis': basis, 'blockers': blockers}

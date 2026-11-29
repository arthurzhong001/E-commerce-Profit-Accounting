"""Read explicit sourcing reviews without promoting candidates to verified matches."""
import hashlib
import json
from pathlib import Path


def load_reviews(root, state, warehouse):
    root = Path(root)
    manifest = root / 'reviewed-sourcing.json'
    if not manifest.is_file():
        return []
    data = json.loads(manifest.read_text(encoding='utf-8'))
    if data.get('schema_version') != 'retained-sourcing-review-v1':
        raise ValueError('Unsupported sourcing review')
    ranked = {row['key']: row for result in state['rankings'].values() for row in result['items']}
    destination = ''.join(warehouse.get(part) or '' for part in ('province', 'city', 'district'))
    reviews = []
    for group in data['groups']:
        retail = {}
        for platform in ('shopee', 'tiktok'):
            reference = group.get(platform)
            if reference is None:
                continue
            product = state['products'][reference['product_key']]
            rank = ranked[reference['product_key']]
            if product['platform'] != platform:
                raise ValueError('Wrong platform in sourcing review')
            sku = next(v for v in product['variants'] if v['sku_id'] == reference['sku_id'])
            if sku.get('stock_available') is not True or sku.get('price') is None:
                raise ValueError('Reviewed retail SKU must have a priced in-stock observation')
            retail[platform] = {'product': product, 'sku': sku, 'rank': rank}
        suppliers = []
        for candidate in group.get('suppliers', []):
            batch = (root / candidate['batch']).resolve()
            batch.relative_to(root.parent.parent.resolve())
            checkpoint = json.loads((batch / 'checkpoint.json').read_text(encoding='utf-8'))
            entry = checkpoint['items'][candidate['offer_id']]
            result_path = (batch / entry['result_path']).resolve()
            evidence_path = (batch / entry['evidence_path']).resolve()
            result_path.relative_to(batch)
            evidence_path.relative_to(batch)
            result_bytes = result_path.read_bytes()
            if hashlib.sha256(result_bytes).hexdigest() != entry['result_sha256'] or hashlib.sha256(evidence_path.read_bytes()).hexdigest() != entry['evidence_id']:
                raise ValueError('Reviewed supplier capture changed')
            product = json.loads(result_bytes)
            if product['offer_id'] != candidate['offer_id']:
                raise ValueError('Reviewed supplier offer identity differs')
            sku = next(v for v in product['skus'] if v['sku_id'] == candidate['sku_id'])
            quotes = [q for q in product.get('quantity_quotes', [])
                      if q['sku_id'] == sku['sku_id'] and q.get('binding_verified') is True
                      and destination and q.get('destination_verified') is True and q.get('expected_delivery_region') == destination
                      and q.get('shipping_fee_cny') is not None]
            suppliers.append({**candidate, 'product': product, 'sku': sku, 'quotes': quotes})
        reviews.append({'title': group['title'], 'comparison': group['comparison'],
                        'retail': retail, 'suppliers': suppliers})
    return reviews

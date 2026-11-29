"""Read retained retail detail observations, preserving SKU and product sales scope."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from .opportunity import read_json
from .rules import digest, product_identity


def load_study_snapshots(path, document, *, market, platform):
    root = path.parent
    config = read_json(root / 'config.json')
    if config.get('market') != market or digest(config) != document.get('config_sha256'):
        raise ValueError(f'批次配置或市场与留存记录不符：{path}')
    tasks = {task['evidence']: task for task in document['tasks']
             if task.get('kind') == 'detail' and task.get('status') == 'done'
             and task.get('platform') == platform and task.get('evidence')}
    days = defaultdict(list)
    for product in document['products'].values():
        if product.get('platform') != platform:
            continue
        reference = product['evidence_ref']
        task = tasks.get(reference)
        evidence_path = (root / reference).resolve()
        evidence_path.relative_to(root)
        raw = read_json(evidence_path)
        key, item, shop, url = product_identity(platform, raw['url'], market)
        if (not task or digest(raw) != task['evidence_sha256'] or product.get('key') != key
                or raw.get('captured_at') != product.get('captured_at')):
            raise ValueError(f'商品或采集证据不一致：{evidence_path}')
        when = datetime.fromisoformat(raw['captured_at'].replace('Z', '+00:00'))
        # Country reporting dates use the market's platform time (UTC+7 for TH/VN/ID, UTC+8 for MY/PH/SG).
        offset = 7 if market in {'TH', 'VN', 'ID'} else 8
        day = when.astimezone(timezone(timedelta(hours=offset))).date().isoformat()
        total = product.get('sales') or {}
        for sku in product.get('variants') or [{}]:
            period = total.get('period')
            scope = 'product'
            count, raw_count = total.get('value'), total.get('raw')
            if sku.get('sold_count_scope') == 'sku' and type(sku.get('sold_count')) is int:
                scope, count, raw_count = 'sku', sku['sold_count'], sku['sold_count']
                period = sku.get('sold_period')  # A product-wide window cannot qualify a SKU count.
            row = dict(shop_id=shop or product.get('shop_id'), product_id=item, url=url,
                       title=product.get('title'), variant=sku.get('name'), sku_id=sku.get('sku_id'),
                       price=sku.get('price'), currency=sku.get('currency'), in_stock=sku.get('stock_available'),
                       price_verified=False, sales_count=count, sales_raw=raw_count, sales_scope=scope,
                       sales_period={'platform_display_total':'lifetime', 'lifetime':'lifetime', '30d':'30d'}.get(period, 'unknown'),
                       evidence_ref=str(evidence_path), source_ref=str(path), capture_channel=task.get('capture_channel'))
            days[day].append(row)
    if not days:
        raise ValueError(f'批次没有 {market} {platform} 商品详情记录：{path}')
    return [dict(market=market, platform=platform, observed_on=day, rows=rows,
                 input={'path': str(path)}) for day, rows in sorted(days.items())]

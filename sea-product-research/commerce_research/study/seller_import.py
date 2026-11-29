"""Load seller observations with the market, measurement scope and source row intact."""

import csv
import json
import re
from collections import defaultdict
from pathlib import Path

from .data_paths import PROJECT_ROOT
from .discovery_import import _observed_day, _read_cells, _read_export
from .opportunity import CURRENCIES, read_json
from .rules import product_identity, sales


# The existing product-export mappings also cover Chinese, Thai and English header variants.
EXPORT_FIELDS = {'count': 'sales_count', 'period': 'sales_period', 'display_price': 'price',
                 'product_url': 'url'}
FIELD_ALIASES = {
    'market': [], 'platform': [], 'observed_on': ['Observation Date', '观察日期', '采集日期'],
    'shop_id': ['Seller ID', 'Store ID', 'Shop ID', '店铺ID', '卖家ID'],
    'product_id': [], 'sku_id': ['SKU ID', 'Variant ID', '变体ID', '规格ID'],
    'url': ['product_url'], 'title': [], 'shop_name': ['Shop Name', '店铺名称'],
    'spec_key': ['Comparable Spec', '可比规格'], 'variant': ['Variant', '变体名称'],
    'product_type': ['具体品型'], 'structure': ['结构'],
    'pack_quantity': ['Pieces per Pack', '每套件数'], 'material': ['材质'], 'dimensions': ['尺寸'],
    'price': ['purchasable_price', '可购价'], 'currency': [], 'in_stock': ['In Stock', '是否有货'],
    'price_verified': ['Price Verified', '常态可购价已核实'],
    'sales_count': [], 'sales_scope': ['Sales Scope', '销量层级'], 'sales_period': [],
    'shop_location': ['ship_from', 'Ships From', '发货地'], 'delivery_time': ['delivery_estimate', '预计到货'],
    'buyer_problem': ['买家问题'], 'evidence_ref': ['证据链接'],
}
MONTHLY_HEADERS = {'30-day sales', 'sales (30 days)', 'sold/month', '近30天销量', '30天销量',
                   'ยอดขาย 30 วัน', 'units sold (last 30 days)'}
PERIOD_LABELS = {
    '30d': {'30d', '30 days', 'last 30 days', 'past 30 days', '近30天', '最近30天', 'ย้อนหลัง 30 วัน'},
    'lifetime': {'lifetime', 'platform_display_total', 'cumulative', 'all time', '累计', '累计销量', '总销量'},
}
SCOPE_LABELS = {'sku': {'sku', 'variant', '变体', '规格'}, 'product': {'product', 'listing', '商品', '商品级'}}


def _columns(header, platform):
    source = 'shopdora' if platform == 'shopee' else 'tiktok-products'
    mappings = read_json(PROJECT_ROOT / 'examples' / 'discovery-column-mapping.json')['sources'][source]
    aliases = {key: {key, *(alias.casefold() for alias in names)} for key, names in FIELD_ALIASES.items()}
    for key, names in mappings.items():
        aliases[EXPORT_FIELDS.get(key, key)].update(alias.casefold() for alias in names)
    clean = [h.strip().casefold() for h in header]
    if not all(clean) or len(clean) != len(set(clean)):
        raise ValueError('卖家样本表有空白或重复表头。')
    columns = {}
    for field, alternatives in aliases.items():
        positions = [i for i, name in enumerate(clean) if name in alternatives]
        if len(positions) > 1:
            raise ValueError(f'多列对应 {field}，请在导出表中只保留一种口径。')
        if positions:
            columns[field] = positions[0]
    if not set(columns).intersection({'product_id', 'url', 'title'}):
        raise ValueError('卖家样本表需提供商品 ID、商品链接或商品名列。')
    return columns


def _label(value, labels):
    normalized = str(value or '').strip().casefold()
    return next((key for key, names in labels.items() if normalized in names), 'unknown')


def _flag(value):
    normalized = str(value or '').strip().casefold()
    if normalized in {'true', 'yes', '1', '是', '有货', '已核实'}:
        return True
    if normalized in {'false', 'no', '0', '否', '无货', '未核实'}:
        return False
    return None


def _normalize_row(values, source_ref, *, platform, market, issues):
    row = dict(values, source_ref=source_ref, evidence_ref=values.get('evidence_ref') or source_ref)
    # Excel's numeric and scientific reformatting destroys long marketplace identifiers.
    for field in ('product_id', 'shop_id', 'sku_id'):
        value = values.get(field)
        if value and re.fullmatch(r'\d+[.]\d+|\d+(?:[.]\d+)?[eE][+-]?\d+', str(value)):
            raise ValueError(f'{source_ref} 的 {field} 已转成小数或科学计数法，请从原始导出按文本恢复。')
    url = values.get('url')
    if url:
        try:
            _, product_id, shop_id, canonical = product_identity(platform, url, market)
        except ValueError as exc:
            raise ValueError(f'{source_ref} 商品链接与选定的平台、国家或产品链接格式不匹配。') from exc
        if ((row.get('product_id') and row['product_id'] != product_id)
                or (shop_id and row.get('shop_id') and row['shop_id'] != shop_id)):
            raise ValueError(f'{source_ref} 商品链接与行内商品或店铺 ID 冲突。')
        row.update(product_id=product_id, shop_id=shop_id or row.get('shop_id'), url=canonical)
    row['price_verified'] = _flag(values.get('price_verified')) is True
    row['in_stock'] = _flag(values.get('in_stock'))
    row['currency'] = (values.get('currency') or '').upper() or None
    row['sales_scope'] = _label(values.get('sales_scope'), SCOPE_LABELS)
    row['sales_period_raw'] = values.get('sales_period')
    row['sales_period'] = _label(row['sales_period_raw'], PERIOD_LABELS)
    row['sales_raw'] = values.get('sales_count')
    row['sales_count'] = sales(row['sales_raw'])['value']
    if row['sales_raw'] is not None and row['sales_count'] is None:
        issues.append('sales_count_not_exact')
    if row.get('pack_quantity'):
        quantity = str(row['pack_quantity']).strip()
        if not re.fullmatch(r'[1-9][0-9]*', quantity):
            raise ValueError(f'{source_ref} 每套件数必须为正整数或留空。')
        row['pack_quantity'] = int(quantity)
    # Use only explicit comparable axes. Titles and colour labels are not a product type.
    axes = ('product_type', 'structure', 'material', 'dimensions', 'pack_quantity')
    if not row.get('spec_key') and all(row.get(axis) for axis in axes):
        row['spec_key'] = json.dumps([str(row[axis]).strip().casefold() for axis in axes], ensure_ascii=False)
    row['issues'] = issues
    return row


def _from_csv(path, market, platform, observed_on):
    records, file_hash = _read_export(path)
    header = next(records, [])
    columns = _columns(header, platform)
    count_header = header[columns['sales_count']].strip().casefold() if 'sales_count' in columns else ''
    grouped = defaultdict(list)
    for number, cells in enumerate(records, 1):
        if not any(cell.strip() for cell in cells):
            continue
        source_ref = f'{path}#row-{number}'
        if len(cells) != len(header):
            raise ValueError(f'{source_ref} 列数与表头不一致。')
        values, issues = _read_cells(cells, columns)
        if (values.get('market', market).upper() != market or values.get('platform', platform).lower() != platform
                or any(issue.split(':')[0] in {'market', 'platform', 'observed_on'} for issue in issues)):
            raise ValueError(f'{source_ref} 所属市场、平台或观察时间与本次样本不符。')
        day = _observed_day(values.get('observed_on') or observed_on)
        if 'sales_scope' not in values and count_header and count_header != 'sales_count':
            values['sales_scope'] = 'product'
        if 'sales_period' not in values and count_header in MONTHLY_HEADERS:
            values['sales_period'] = '30d'
        grouped[day].append(_normalize_row(values, source_ref, market=market, platform=platform, issues=issues))
    if not grouped:
        raise ValueError(f'{path} 没有卖家观察记录。')
    selected_headers = {key: header[index] for key, index in columns.items()}
    return [{'market': market, 'platform': platform, 'observed_on': day, 'rows': rows,
             'input': {'path': str(path), 'sha256': file_hash, 'selected_headers': selected_headers}}
            for day, rows in sorted(grouped.items())]


def _from_discovery(path, doc, market, platform):
    source = 'shopdora' if platform == 'shopee' else 'tiktok-products'
    if doc.get('source') != source or doc.get('market') != market or doc.get('platform') != platform:
        raise ValueError('需要同市场、同平台的商品导出快照；关键词快照没有店铺商品销量。')
    day = _observed_day(doc.get('observed_on'))
    rows = []
    for record in doc['rows']:
        number = record['row_number']
        source_ref = f'{path}#row-{number}'
        product = record.get('product') or {}
        if record.get('scope') != 'product':
            raise ValueError(f'{source_ref} 不是商品销量记录。')
        count = record.get('count') or {}
        values = {'title': record.get('title'), 'product_id': product.get('product_id'), 'url': product.get('url'),
                  'shop_id': product.get('shop_id'), 'price': record.get('display_price_raw'),
                  'currency': record.get('currency'), 'sales_scope': 'product',
                  'sales_count': count.get('raw'), 'sales_period': count.get('period') if record.get('period_declared') else None}
        rows.append(_normalize_row(values, source_ref, market=market, platform=platform, issues=list(record.get('issues', []))))
    return [{'market': market, 'platform': platform, 'observed_on': day, 'rows': rows,
             'input': {'path': str(path), 'original_export': doc.get('input', {})}}]


def load_seller_snapshots(path, *, market, platform, observed_on=None):
    """Return per-date seller observations from a table or a retained research snapshot."""
    if market not in CURRENCIES or platform not in ('shopee', 'tiktok'):
        raise ValueError('请选择支持的市场及 shopee / tiktok 平台。')
    path = Path(path).resolve()
    if path.suffix.lower() in {'.csv', '.tsv'}:
        try:
            return _from_csv(path, market, platform, observed_on)
        except csv.Error as exc:
            raise ValueError(f'无法读取卖家样本表 {path}：{exc}') from exc
    if path.suffix.lower() != '.json':
        raise ValueError('卖家发现接受 CSV、TSV 或研究快照 JSON。')
    document = read_json(path)
    schema = document.get('schema_version') if isinstance(document, dict) else None
    if schema == 'discovery-export-v1':
        return _from_discovery(path, document, market, platform)
    if schema == 'product-study-state-v1':
        from .seller_study_snapshot import load_study_snapshots
        return load_study_snapshots(path, document, market=market, platform=platform)
    raise ValueError(f'无法识别卖家样本 JSON 格式：{path}')

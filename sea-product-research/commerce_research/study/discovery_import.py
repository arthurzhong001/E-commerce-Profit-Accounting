"""Normalize a locally exported retail research table without opening platform pages."""

import copy
import csv
import hashlib
import io
import re
from datetime import date, datetime
from pathlib import Path

from .opportunity import CURRENCIES, canonical_targets, read_json
from .rules import SHOPEE_HOSTS, product_identity, sales


DISCOVERY_SOURCES = {
    'shopdora': ('shopee', 'shopee', 'local_sales', '商品销量'),
    'tiktok-keywords': ('tiktok', 'tiktok_shop', 'local_search', '搜索量'),
    'tiktok-products': ('tiktok', 'tiktok_shop', 'local_sales', '商品销量'),
    'kalodata': ('tiktok', 'tiktok_shop', 'local_sales', '商品销量'),
    'fastmoss-csv': ('tiktok', 'tiktok_shop', 'local_sales', '商品销量'),
}
ALLOWED_COLUMNS = {'title', 'keyword', 'product_url', 'product_id', 'shop_id', 'market',
                   'count', 'period', 'display_price', 'currency'}
MAX_EXPORT_BYTES = 16_000_000
UNKNOWN_PERIODS = {'unknown', 'unk', 'n/a', 'na', '未知', '不明', '未标注'}


def _read_export(path):
    suffix = path.suffix.lower()
    if suffix not in ('.csv', '.tsv'):
        raise ValueError('只读取 CSV／TSV。Excel 导出请先另存为 UTF-8 CSV。')
    with path.open('rb') as exported:
        raw = exported.read(MAX_EXPORT_BYTES + 1)
    if len(raw) > MAX_EXPORT_BYTES:
        raise ValueError('单个导出文件最多 16 MB，请拆分后导入。')
    encoding = 'utf-16' if raw.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig'
    delimiter = '\t' if suffix == '.tsv' else ','
    contents = io.StringIO(raw.decode(encoding), newline='')
    return csv.reader(contents, delimiter=delimiter, strict=True), hashlib.sha256(raw).hexdigest()


def _observed_day(value):
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise ValueError('观察日期应为 YYYY-MM-DD。')
    return date.fromisoformat(value).isoformat()


def _resolved_columns(headers, mapping, source):
    selected = mapping.get('sources', {}).get(source)
    if mapping.get('schema_version') != 'discovery-column-mapping-v1' or not isinstance(selected, dict):
        raise ValueError(f'列映射文件缺少有效的 {source} 配置。')
    aliases = [header.strip().casefold() for header in headers]
    if any(not header for header in aliases) or len(set(aliases)) != len(aliases):
        raise ValueError('导出文件包含空表头或重复表头。')
    positions = {header: index for index, header in enumerate(aliases)}
    columns = {}
    for field, alternatives in selected.items():
        if field not in ALLOWED_COLUMNS or not isinstance(alternatives, list) or not alternatives or not all(
            isinstance(alias, str) and alias.strip() for alias in alternatives
        ):
            raise ValueError(f'无法识别的列映射：{field}')
        matches = {positions[alias.strip().casefold()] for alias in alternatives if alias.strip().casefold() in positions}
        if len(matches) > 1:
            names = ', '.join(headers[index] for index in sorted(matches))
            raise ValueError(f'{field} 同时匹配 {names}。请在映射文件中明确选择一列。')
        if matches:
            columns[field] = matches.pop()
    if len(columns) != len(set(columns.values())):
        raise ValueError('同一表头映射到多个字段，请修改列映射。')
    can_identify_product = 'product_id' in columns and (source != 'shopdora' or 'shop_id' in columns)
    if not (set(columns) & {'title', 'keyword', 'product_url'} or can_identify_product):
        raise ValueError('未匹配关键词、商品名、商品链接或完整商品 ID。请核对表头及列映射。')
    return columns


def _read_cells(record, mapped_columns):
    values, issues = {}, []
    for field, index in mapped_columns.items():
        value = record[index].strip()
        if not value:
            continue
        if value.startswith(('=', '+', '-', '@')) or any(ord(char) < 32 for char in value):
            issues.append(field + ':formula_or_control_character')
        elif len(value) > 4000:
            issues.append(field + ':value_too_long')
        else:
            values[field] = value
    return values, issues


def _digits(value):
    return value if isinstance(value, str) and re.fullmatch(r'[0-9]+', value) else None


def _product_from_record(platform, market, values, issues):
    url = values.get('product_url')
    item_id = _digits(values.get('product_id'))
    shop_id = _digits(values.get('shop_id'))
    if not url and item_id:
        if platform == 'shopee' and shop_id:
            url = f'https://{SHOPEE_HOSTS[market]}/product/{shop_id}/{item_id}'
        elif platform == 'tiktok':
            url = f'https://shop.tiktok.com/{market.lower()}/pdp/{item_id}'
    if not url:
        return None
    try:
        key, found_item, found_shop, public_url = product_identity(platform, url, market)
    except ValueError:
        issues.append('unrecognized_or_wrong_market_product_url')
        return None
    if (item_id and found_item != item_id) or (shop_id and found_shop and found_shop != shop_id):
        issues.append('product_url_conflicts_with_exported_ids')
        return None
    return {'product_key': key, 'product_id': found_item, 'shop_id': found_shop, 'url': public_url}


def import_discovery(path, *, source, market, observed_on, mapping_path, period=None):
    """Read named fields from one export; quantity windows and market must be explicit."""
    if source not in DISCOVERY_SOURCES or market not in SHOPEE_HOSTS:
        raise ValueError('请选择受支持的数据来源及市场（TH／MY／VN／PH／SG／ID）。')
    observed_on = _observed_day(observed_on)
    if period is not None and (not isinstance(period, str) or not period.strip()):
        raise ValueError('统计窗不能为空。')
    period = period.strip() if period else None
    platform, channel, kind, metric = DISCOVERY_SOURCES[source]
    path = Path(path)
    try:
        records, source_hash = _read_export(path)
        headers = next(records, [])
        selected = _resolved_columns(headers, read_json(mapping_path), source)
        rows, ignored = [], []
        for row_number, cells in enumerate(records, 1):
            if not any(cell.strip() for cell in cells):
                continue
            if len(cells) != len(headers):
                raise ValueError(f'第 {row_number} 条数据列数与表头不同。')
            values, issues = _read_cells(cells, selected)
            if values.get('market', market).upper() != market or any(
                issue.startswith('market:') for issue in issues
            ):
                ignored.append({'row_number': row_number, 'reason': 'row_market_differs'})
                continue
            product = _product_from_record(platform, market, values, issues)
            if not (values.get('keyword') or values.get('title') or product):
                ignored.append({'row_number': row_number, 'reason': 'no_usable_identity', 'issues': issues})
                continue
            reported_period = values.get('period') or period
            if reported_period and reported_period.casefold() in UNKNOWN_PERIODS:
                reported_period = None
            count = sales(values.get('count'), reported_period or 'unknown')
            count['scope'] = 'keyword' if kind == 'local_search' else 'product'
            if count['raw'] is not None and not reported_period:
                issues.append('metric_period_missing')
            if count['raw'] is not None and count['display_magnitude'] is None:
                issues.append('metric_count_unrecognized')
            currency = values['currency'].upper() if 'currency' in values else None
            if values.get('display_price') and currency != CURRENCIES[market]:
                issues.append('display_price_currency_unconfirmed')
            rows.append({
                'row_number': row_number, 'scope': count['scope'], 'title': values.get('title'),
                'keyword': values.get('keyword'), 'product': product, 'metric': metric,
                'count': count, 'period_declared': bool(reported_period),
                'display_price_raw': values.get('display_price'), 'currency': currency,
                'issues': issues,
            })
    except csv.Error as exc:
        raise ValueError(f'无法读取 CSV／TSV：{exc}') from exc
    if not rows:
        raise ValueError('没有可导入的同市场商品或关键词记录。')
    return {
        'schema_version': 'discovery-export-v1', 'source': source, 'platform': platform, 'market': market,
        'channel': channel, 'observed_on': observed_on, 'market_currency': CURRENCIES[market],
        'evidence_scope': 'platform_or_provider_export_unverified_sku',
        'input': {'file_name': path.name, 'sha256': source_hash,
                  'selected_headers': {field: headers[index] for field, index in selected.items()}},
        'rows': rows, 'ignored_rows': ignored,
        'summary': {'rows': len(rows), 'ignored_rows': len(ignored),
                    'canonical_product_rows': sum(row['product'] is not None for row in rows),
                    'explicit_period_rows': sum(row['period_declared'] for row in rows)},
    }


def attach_discovery(document, snapshot, *, candidate_id, row_numbers, evidence_path, relevance):
    """Attach manually chosen rows; a listing target alone adds no positive demand evidence."""
    source = snapshot.get('source')
    if (snapshot.get('schema_version') != 'discovery-export-v1' or source not in DISCOVERY_SOURCES
            or document.get('schema_version') != 'opportunity-v1' or snapshot.get('market') != document.get('market')):
        raise ValueError('仅可把已知来源的导出记录关联到同市场的 opportunity-v1 候选。')
    observed_on = _observed_day(snapshot.get('observed_on'))
    if not isinstance(relevance, str) or not relevance.strip():
        raise ValueError('请选择明确的相关性说明，避免把同关键词误当同规格。')
    if not row_numbers or any(type(number) is not int or number < 1 for number in row_numbers):
        raise ValueError('至少选择一条导出数据序号。')
    rows = {row['row_number']: row for row in snapshot['rows']}
    if set(row_numbers) - rows.keys():
        raise ValueError('选中的行没有进入标准导出快照，请检查数据序号。')
    result = copy.deepcopy(document)
    candidate = next((item for item in result['candidates'] if item['id'] == candidate_id), None)
    if candidate is None:
        raise ValueError(f'未知候选 id：{candidate_id}')
    platform, channel, kind, metric = DISCOVERY_SOURCES[source]
    market = snapshot['market']
    targets = canonical_targets(candidate.get('retail_targets', {}), market)
    demand = candidate.setdefault('demand', [])
    references = candidate.setdefault('discovery_refs', [])
    path = Path(evidence_path).resolve()
    for number in dict.fromkeys(row_numbers):
        row = rows[number]
        evidence_ref = f'{path}#row-{number}'
        reference = {'source': source, 'evidence_ref': evidence_ref, 'relevance': relevance.strip()}
        if reference not in references:
            references.append(reference)
        if row.get('product'):
            url = product_identity(platform, row['product']['url'], market)[3]
            listings = targets.setdefault(platform, [])
            if url not in listings:
                listings.append(url)
        count = row.get('count', {})
        observed_count = sales(count.get('raw'), count.get('period', 'unknown'))
        if (row.get('period_declared') and observed_count['display_magnitude']
                and isinstance(count.get('period'), str) and count['period'].casefold() not in UNKNOWN_PERIODS
                and not any(issue in row.get('issues', []) for issue in (
                    'unrecognized_or_wrong_market_product_url', 'product_url_conflicts_with_exported_ids',
                )) and not any(signal.get('evidence_ref') == evidence_ref for signal in demand)):
            label = row.get('keyword') if kind == 'local_search' else row.get('title')
            subject = f'「{label}」' if label else ''
            demand.append({
                'kind': kind, 'market': market, 'channel': channel,
                'period': f"{count['period']}（导出观察日 {observed_on}）",
                'evidence_ref': evidence_ref,
                'observation': f"{source} 导出{subject}显示{metric} {count['raw']}。{relevance.strip()}",
            })
    if any(len(listings) > 50 for listings in targets.values()):
        raise ValueError('单候选每平台最多保留 50 个商品链接，请缩小选择范围。')
    candidate['retail_targets'] = targets
    return result

"""Compare independently observed shops at a reviewed selling specification."""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from .opportunity import CURRENCIES


def _price(row, currency):
    if row.get('price_verified') is not True or row.get('in_stock') is not True or row.get('currency') != currency:
        return None
    try:
        value = Decimal(str(row.get('price')))
        return value if value.is_finite() and 0 < value < 10**15 else None
    except InvalidOperation:
        return None


def _quantile(prices, fraction):
    if not prices:
        return None
    position = (len(prices) - 1) * fraction
    low = int(position)
    amount = prices[low] + (prices[min(low + 1, len(prices) - 1)] - prices[low]) * (position - low)
    return format(amount, '.2f')


def _signal(rows, scope, cutoff):
    counts = defaultdict(set)
    for row in rows:
        value = row.get('sales_count')
        if row.get('sales_scope') == scope and type(value) is int and value >= 0:
            counts[row['observed_on'], row.get('sales_period')].add(value)
    if not counts:
        return None
    end = max(day for day, _ in counts)
    if end < (cutoff - timedelta(days=7)).isoformat():
        return None
    monthly = counts.get((end, '30d'), set())
    if len(monthly) == 1 and min(monthly) > 0:
        start = date.fromisoformat(end) - timedelta(days=29)
        return {'kind': 'reported_30d', 'from': start.isoformat(), 'to': end, 'units': min(monthly)}
    series = sorted((day, values) for (day, period), values in counts.items() if period == 'lifetime')
    if (len(series) < 2 or series[-1][0] != end or any(len(values) != 1 for _, values in series)):
        return None
    values = [min(entries) for _, entries in series]
    if any(b < a for a, b in zip(values, values[1:])) or values[-1] <= values[0]:
        return None
    return {'kind': 'observed_delta', 'from': series[0][0], 'to': end, 'units': values[-1] - values[0]}


def _current_identities(rows, platform, unmatched):
    """Exclude ambiguous identities and observations before a SKU changed selling specs."""
    shops = defaultdict(set)
    histories = defaultdict(list)
    for row in rows:
        shop, item, sku = (row.get(k) for k in ('shop_id', 'product_id', 'sku_id'))
        if shop and item:
            shops[item].add(shop)
        histories[shop, item, sku].append(row)
    kept = []
    for (_, item, sku), history in histories.items():
        if platform == 'tiktok' and len(shops[item]) > 1:
            unmatched.extend(dict(row, reason='同一商品出现多个店铺 ID') for row in history)
            continue
        if not sku:
            kept.extend(history)
            continue
        by_day = defaultdict(set)
        for row in history:
            by_day[row['observed_on']].add((row.get('spec_key'), row.get('pack_quantity')))
        latest = max(by_day)
        current = by_day[latest]
        if len(current) != 1:
            unmatched.extend(dict(row, reason='同日 SKU 规格记录冲突') for row in history)
            continue
        prior_change = max((day for day, keys in by_day.items() if keys != current), default='')
        for row in history:
            if row['observed_on'] <= prior_change:
                unmatched.append(dict(row, reason='此后该 SKU 的规格记录发生变化'))
            else:
                kept.append(row)
    return kept


def _summarize(spec, rows, cutoff, currency):
    items, problems = defaultdict(list), defaultdict(set)
    product_rows = defaultdict(list)
    for row in rows:
        shop, product = row['shop_id'], row['product_id']
        items[shop, product, row.get('sku_id')].append(row)
        product_rows[shop, product].append(row)
        if row.get('buyer_problem'):
            problems[row['buyer_problem']].add(shop)
    active, priced_active, prices, signals = set(), set(), {}, []
    for (shop, product, sku), history in items.items():
        latest = max(row['observed_on'] for row in history)
        current = [row for row in history if row['observed_on'] == latest]
        values = {_price(row, currency) for row in current}
        price = values.pop() if len(values) == 1 else None
        if price is not None:
            prices[shop] = min(price, prices.get(shop, price))
        signal = _signal(history, 'sku', cutoff) if sku else None
        if signal:
            active.add(shop)
            signals.append(dict(shop_id=shop, product_id=product, sku_id=sku, **signal))
            if price is not None:
                priced_active.add(shop)
    product_active = {shop for (shop, _), history in product_rows.items() if _signal(history, 'product', cutoff)}
    feedback = [{'problem': p, 'shop_ids': sorted(shops), 'shop_count': len(shops)}
                for p, shops in sorted(problems.items()) if len(shops) >= 2]
    status = 'needs_evidence'
    if len(priced_active) >= 2:
        status = 'multi_shop_activity'
    elif feedback:
        status = 'buyer_feedback_lead'
    ordered = sorted(prices.values())
    return {'spec_key': spec, 'status': status, 'shop_count': len({shop for shop, _ in product_rows}),
            'listing_count': len(product_rows), 'active_shop_count': len(active),
            'purchasable_active_shop_count': len(priced_active), 'product_signal_shop_count': len(product_active),
            'price_shop_count': len(prices), 'buyer_problems': feedback, 'sku_signals': signals, 'observations': rows,
            **{'price_' + name: _quantile(ordered, Decimal(fraction)) for name, fraction in
               [('min','0'), ('p25','.25'), ('median','.5'), ('p75','.75'), ('max','1')]}}


def discover_seller_skus(snapshots, *, market, platform, as_of=None):
    if not snapshots or market not in CURRENCIES or platform not in ('shopee', 'tiktok'):
        raise ValueError('请选择有效市场、平台和至少一个观察文件。')
    cutoff = date.fromisoformat(str(as_of or max(s['observed_on'] for s in snapshots)))
    oldest = cutoff - timedelta(days=30)
    rows, unmatched = [], []
    excluded = 0
    for snapshot in snapshots:
        if (snapshot['market'], snapshot['platform']) != (market, platform):
            raise ValueError('一次只能分析同一市场和平台。')
        day = date.fromisoformat(snapshot['observed_on'])
        if not oldest <= day <= cutoff:
            excluded += len(snapshot['rows'])
            continue
        rows.extend(dict(row, observed_on=day.isoformat()) for row in snapshot['rows'])
    packs, groups = defaultdict(set), defaultdict(list)
    current_rows = _current_identities(rows, platform, unmatched)
    for row in current_rows:
        if row.get('pack_quantity'):
            packs[row.get('spec_key')].add(row['pack_quantity'])
    for row in current_rows:
        missing = [k for k in ('shop_id','product_id','spec_key','evidence_ref') if not row.get(k)]
        reason = '缺少 ' + ', '.join(missing) if missing else None
        key = row.get('spec_key')
        if len(packs[key]) > 1:
            if row.get('pack_quantity'):
                key = f"{key} [每套 {row['pack_quantity']}]"
            else:
                reason = '同规格名出现不同套数，需核销售包装'
        if reason:
            unmatched.append(dict(row, reason=reason))
        else:
            groups[key].append(row)
    candidates = [_summarize(spec, observations, cutoff, CURRENCIES[market]) for spec, observations in groups.items()]
    priority = {'multi_shop_activity': 0, 'buyer_feedback_lead': 1, 'needs_evidence': 2}
    candidates.sort(key=lambda c: (priority[c['status']], -c['purchasable_active_shop_count'], -c['shop_count'], c['spec_key']))
    return dict(schema_version='seller-discovery-v1', market=market, platform=platform, as_of=cutoff.isoformat(),
                candidates=candidates, unmatched=unmatched, inputs=[s.get('input') for s in snapshots],
                summary={'observations':len(rows), 'shop_count':len({r['shop_id'] for r in rows if r.get('shop_id')}),
                         'candidate_groups':len(candidates),'unmatched':len(unmatched),'outside_window':excluded})

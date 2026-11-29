"""Choose search words from listing titles, without treating them as matching evidence."""
import re
import unicodedata

from .rules import product_identity


RACK_QUERIES = (
    (r'ใต้อ่าง|ใต้ซิงค์|ใต้ซิงก์|under[ -]?sink', '厨房 水槽下 置物架'),
    (r'ไมโครเวฟ|microwave', '微波炉 厨房 置物架'),
    (r'ตู[้๊]เก็บจาน|ตู้เก็บของ.*กันฝุ่น|จานคร่อม|dish rack', '厨房 防尘 碗碟 收纳架'),
    (r'เครื่องปรุง|spice rack', '双层 调料置物架 台面'),
    (r'รถเข็น|trolley', '厨房 收纳推车 带轮'),
    (r'เหล็กกล้าคาร์บอน|โลหะ|carbon steel', '厨房 碳钢 多层置物架'),
)


def normalize_supplier_keywords(keywords):
    """Validate the short explicit aliases used for 1688 search."""
    if not isinstance(keywords, list) or not 1 <= len(keywords) <= 3:
        raise ValueError('supplier_keywords 需要 1 至 3 条中文采购词')
    normalized = []
    for keyword in keywords:
        if not isinstance(keyword, str) or not re.search(r'[\u3400-\u9fff]', keyword):
            raise ValueError('supplier_keywords 中的每条采购词都需要包含中文')
        keyword = ' '.join(keyword.split())
        try:
            keyword.encode('gbk')
        except UnicodeEncodeError as exc:
            raise ValueError(f'1688 采购词包含搜索入口不支持的字符：{keyword!r}') from exc
        if keyword not in normalized:
            normalized.append(keyword)
    return normalized


def supplier_queries(product, family, fallback, keywords=None):
    """Use explicit aliases as provided or retain the legacy inferred query."""
    if keywords is not None:
        return normalize_supplier_keywords(keywords)
    return [supplier_query(product, family, fallback)]


def supplier_title_matches(title, *, include=None, exclude=None):
    """Decide whether a search card warrants opening its detail page."""
    title = title or ''
    return ((include is None or re.search(include, title, re.IGNORECASE) is not None)
            and (exclude is None or re.search(exclude, title, re.IGNORECASE) is None))


def eligible_supplier_cards(cards, config):
    """Keep titled cards that can be bound to a public 1688 offer."""
    for position, card in enumerate(cards, 1):
        if not isinstance(card, dict) or not isinstance(card.get('title'), str) or not card['title'].strip():
            continue
        if not supplier_title_matches(card['title'], include=config.get('supplier_include_title_pattern'),
                                      exclude=config.get('supplier_exclude_title_pattern')):
            continue
        if not isinstance(card.get('url'), str):
            continue
        try:
            key, offer_id, _, _ = product_identity('1688', card['url'])
        except ValueError:
            continue
        if type(card.get('position')) is int and card['position'] > 0:
            position = card['position']
        url = f'https://detail.1688.com/offer/{offer_id}.html'
        yield {**card, 'key': key, 'offer_id': offer_id, 'url': url, 'position': position}


def rank_supplier_cards(searches, config):
    """Merge all available queries for one retail product before applying the shortlist limit."""
    queries = sorted({query for query, _, _ in searches})
    preferred_pattern = config.get('supplier_priority_title_pattern')
    merged = {}
    for query, evidence, cards in searches:
        for card in cards:
            title = ''.join(_title_words(card['title']))
            signals = [_query_title_signals(title, phrase) for phrase in queries]
            relevance = {'score': max(score for score, _ in signals),
                         'matched_terms': sorted({term for _, terms in signals for term in terms}),
                         'priority_title': bool(preferred_pattern and re.search(preferred_pattern, card['title'], re.I))}
            advertised = card.get('is_ad')
            ad_status = 0 if advertised is False else 2 if advertised is True else 1
            quality = (ad_status, not relevance['priority_title'], -relevance['score'])
            hits, best = merged.setdefault(card['offer_id'], ({}, None))
            position = card['position']
            hit = {'query': query, 'position': position, 'evidence_ref': evidence}
            if query not in hits or (position, evidence) < (hits[query]['position'], hits[query]['evidence_ref']):
                hits[query] = hit
            representative = (*quality, position, query, evidence, card['title'])
            if not best or representative < best[0]:
                merged[card['offer_id']] = hits, (representative, {**card, 'relevance': relevance, 'evidence_ref': evidence})

    ranked = []
    for offer, (hits, (representative, card)) in merged.items():
        positions = [hit['position'] for hit in hits.values()]
        order = (*representative[:3], -len(hits), min(positions), sum(positions), offer)
        ranked.append((order, {**card, 'search_hits': [hits[query] for query in sorted(hits)]}))
    ranked.sort(key=lambda item: item[0])
    return [{**card, 'rank': rank} for rank, (_, card) in
            enumerate(ranked[:config.get('supplier_candidates_per_product', 5)], 1)]


def _title_words(text):
    return re.findall(r'[^\W_]+', unicodedata.normalize('NFKC', text).casefold())


def _query_title_signals(title, query):
    """Measure adjacent search-word fragments so Chinese aliases need no tokenizer."""
    fragments = {part[i:i + 2] for part in _title_words(query) for i in range(max(1, len(part) - 1))}
    hits = {fragment for fragment in fragments if fragment in title}
    return (100 * len(hits) // len(fragments) if fragments else 0, hits)


def supplier_query(product, family, fallback):
    query = fallback
    title = product.get('title') or ''
    variant = next((row for row in product.get('variants', []) if row.get('stock_available') is True), {})
    specs = variant.get('specs', {})
    if family == 'kitchen-storage-rack':
        query = next((keyword for pattern, keyword in RACK_QUERIES if re.search(pattern, title, re.I)), fallback)
        if '收纳推车' in query and re.search(r'พลาสติก|plastic|\bPP\b|\bABS\b', title, re.I):
            query += ' 塑料'
    if family == 'kitchen-storage-rack' and specs.get('layers') and '双层' not in query:
        query += ' ' + str(specs['layers']) + '层'
    materials = {'pp': 'PP', 'plastic': '塑料', 'stainless_steel': '不锈钢',
                 'carbon_steel': '碳钢', 'iron': '铁'}
    material = materials.get(specs.get('material'))
    if material and material not in query:
        query += ' ' + material
    return query

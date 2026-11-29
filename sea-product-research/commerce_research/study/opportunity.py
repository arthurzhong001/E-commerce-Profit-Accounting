"""Screen market evidence and pass selected SKU cases to the existing study."""

import json
import re
from decimal import Decimal
from pathlib import Path

from commerce_research.io import atomic_text

from .rules import SHOPEE_HOSTS, digest, product_identity, supplier_offer_urls
from .sourcing_queries import normalize_supplier_keywords
from .purchase_units import purchase_units, per_unit_costs
from .purchase_preview import canonical_yiwugo_url


CURRENCIES = {'TH': 'THB', 'MY': 'MYR', 'VN': 'VND', 'PH': 'PHP', 'SG': 'SGD', 'ID': 'IDR'}
DISCOVERY_MARKETS = set(CURRENCIES)
LOCAL_SIGNALS = {'local_search', 'buyer_feedback', 'local_sales'}
DEMAND_SIGNALS = LOCAL_SIGNALS | {'neighbor_sales'}


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def write_json(path, value):
    with atomic_text(path) as output:
        json.dump(value, output, indent=2, ensure_ascii=False, allow_nan=False)
        output.write('\n')


def has_text(value):
    return isinstance(value, str) and bool(value.strip())


def positive_integer(value):
    return type(value) is int and value > 0


def canonical_targets(targets, market):
    if not isinstance(targets, dict) or set(targets) - {'shopee', 'tiktok'}:
        raise ValueError('retail_targets 只能包含 shopee 和 tiktok')
    result = {}
    for platform, urls in targets.items():
        if not isinstance(urls, list) or not all(has_text(url) for url in urls):
            raise ValueError(f'{platform} 必须是一组商品详情链接')
        if urls:
            result[platform] = list(dict.fromkeys(product_identity(platform, url, market)[3] for url in urls))
    return result


def load_opportunities(path):
    """Join chosen products from the FastMoss capture to the normalized candidate evidence."""
    document = read_json(path)
    snapshots = {}
    for candidate in document.get('candidates', []):
        for reference in candidate.get('fastmoss_refs', []):
            snapshot = Path(path).parent / reference['snapshot']
            if snapshot not in snapshots:
                saved = read_json(snapshot)
                if saved['source'] != 'https://openapi.fastmoss.com/product/v1/rank/newListed':
                    raise ValueError(f'无法识别数据来源：{snapshot}')
                snapshots[snapshot] = {lead['product_id']: lead for lead in saved['leads']}
            lead = snapshots[snapshot][reference['product_id']]
            units = lead['units_sold_3d']
            if not positive_integer(units) or not has_text(reference.get('relevance')):
                continue
            candidate.setdefault('demand', []).append({
                'kind': 'local_sales' if lead['market'] == document['market'] else 'neighbor_sales',
                'market': lead['market'], 'channel': 'tiktok_shop', 'period': lead['period'],
                'evidence_ref': lead['evidence_ref'],
                'observation': f"FastMoss 报告近 3 天销量 {units}。{reference['relevance']}",
            })
    return document


def screen(document):
    """A gap requires observed alternatives and independent, market-bound demand signals."""
    if document.get('schema_version') != 'opportunity-v1' or document.get('market') not in SHOPEE_HOSTS:
        raise ValueError('需要 opportunity-v1 和受支持的单一市场')
    market = document['market']
    rows = {}
    candidates = document.get('candidates')
    if not isinstance(candidates, list):
        raise ValueError('candidates 必须是候选列表')
    for candidate in candidates:
        key = candidate['id']
        if not isinstance(key, str) or not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', key) or key in rows:
            raise ValueError(f'候选 id 非法或重复：{key!r}')
        if not all(has_text(candidate.get(field)) for field in ('name', 'buyer_problem', 'target_spec', 'supply_edge')):
            raise ValueError(f'{key} 需要名称、买家问题、明确规格与供货优势假设')
        blockers = []
        demand = []
        for signal in candidate.get('demand', []):
            kind = signal.get('kind')
            signal_market = signal.get('market')
            if kind not in DEMAND_SIGNALS:
                raise ValueError(f'{key} 无法识别需求信号类型：{kind!r}')
            in_scope = signal_market == market if kind in LOCAL_SIGNALS else signal_market in DISCOVERY_MARKETS and signal_market != market
            if in_scope and all(has_text(signal.get(field)) for field in ('channel', 'period', 'evidence_ref', 'observation')):
                demand.append(signal)
        if not any(signal['kind'] in LOCAL_SIGNALS for signal in demand):
            blockers.append('缺目标市场需求证据')
        if len({signal['kind'] for signal in demand}) < 2 or len({signal['channel'].strip().lower() for signal in demand}) < 2:
            blockers.append('缺不同渠道的两类需求信号')

        competition = candidate.get('competition') or {}
        reviewed = competition.get('reviewed_listings')
        substitutes = competition.get('local_substitutes')
        valid_sample = (positive_integer(reviewed) and type(substitutes) is int and 0 <= substitutes <= reviewed
                        and all(has_text(competition.get(field)) for field in ('evidence_ref', 'observation')))
        crowded = valid_sample and competition.get('status') == 'crowded'
        if not valid_sample or competition.get('status') != 'gap':
            blockers.append('本地已有充分替代供给' if crowded else '本地替代品缺口待核')

        targets = canonical_targets(candidate.get('retail_targets', {}), market)
        if not targets:
            blockers.append('缺目标市场商品详情链接')
        suppliers = supplier_offer_urls(candidate['supplier_targets']) if 'supplier_targets' in candidate else []
        purchase_targets = candidate.get('purchase_targets', [])
        if not isinstance(purchase_targets, list):
            raise ValueError('purchase_targets 需要义乌购商品链接数组')
        purchases = list(dict.fromkeys(canonical_yiwugo_url(url)[0] for url in purchase_targets))
        rows[key] = {'candidate': candidate, 'retail_targets': targets, 'supplier_targets': suppliers, 'purchase_targets': purchases,
                     'status': 'crowded' if crowded else 'hold' if blockers else 'research',
                     'accepted_demand_signals': len(demand), 'blockers': blockers}
    return rows


def prepare_config(base, market, row):
    """Use verified market/warehouse settings from an existing config and the candidate's own SKU fields."""
    if base.get('schema_version') != 'product-study-v1' or base.get('market') != market:
        raise ValueError('基础配置必须是同一市场的 product-study-v1')
    candidate = row['candidate']
    fields = candidate.get('comparison_fields')
    quantities = candidate.get('quote_quantities')
    keywords = candidate.get('keywords', [])
    if not isinstance(fields, dict) or not fields or not all(re.fullmatch(r'[a-z][a-z0-9_]*', k) and has_text(v) for k, v in fields.items()):
        raise ValueError('comparison_fields 必须包含商品自身的规格字段和中文名称')
    if not isinstance(quantities, list) or not quantities or not all(positive_integer(q) for q in quantities):
        raise ValueError('quote_quantities 必须提供实际拟采购数量')
    if not isinstance(keywords, list) or (not keywords and not row.get('purchase_targets')) or not all(has_text(word) for word in keywords):
        raise ValueError('需要当地搜索词 keywords')
    if not any(row.get(key) for key in ('retail_targets','supplier_targets','purchase_targets')):
        raise ValueError('此候选尚无可以采集的商品链接')
    supplier_options = {}
    if 'supplier_keywords' in candidate:
        supplier_options['supplier_keywords'] = normalize_supplier_keywords(candidate['supplier_keywords'])
    supplier_keyword = candidate.get('supplier_keyword')
    if 'supplier_keyword' in candidate:
        if not has_text(supplier_keyword):
            raise ValueError('supplier_keyword 必须为非空采购词')
        supplier_keyword = supplier_keyword.strip()
    elif supplier_options:
        supplier_keyword = supplier_options['supplier_keywords'][0]
    elif row.get('purchase_targets'):
        supplier_keyword = ''
    else:
        raise ValueError('需要 1688 中文采购词 supplier_keyword 或 supplier_keywords')
    title_fields = ('supplier_include_title_pattern', 'supplier_exclude_title_pattern', 'supplier_priority_title_pattern')
    for field in title_fields:
        if field not in candidate:
            continue
        pattern = candidate[field]
        if not has_text(pattern):
            raise ValueError(f'{field} 必须为非空正则表达式')
        try:
            re.compile(pattern, re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f'{field} 正则表达式无效：{exc}') from exc
        supplier_options[field] = pattern

    # Supplier filters belong to this candidate, not the configuration used for its market settings.
    market_base = {key: value for key, value in base.items()
                   if key not in ('retail_targets', 'supplier_targets', 'purchase_targets', 'supplier_keywords', *title_fields)}
    targets = {}
    if row['retail_targets']:
        targets['retail_targets'] = row['retail_targets']
    if row.get('supplier_targets'):
        targets['supplier_targets'] = row['supplier_targets']
    if row.get('purchase_targets'):
        targets['purchase_targets'] = row['purchase_targets']
    return {**market_base, **supplier_options, 'name': candidate['name'], 'family': candidate.get('family') or candidate['id'],
            'keywords': keywords, 'supplier_keyword': supplier_keyword,
            'include_title_pattern': '|'.join(re.escape(word.strip()) for word in keywords),
            'exclude_title_pattern': '(?!)', 'factory_category_pattern': re.escape(supplier_keyword) if supplier_keyword else '(?!)',
            'comparison_fields': list(fields), 'comparison_field_labels': fields,
            'quote_quantities': sorted(set(quantities)), **targets,
            'ranking_scope': '按指定商品详情链接定向采集', 'opportunity_id': candidate['id']}


def sourced_amount(amount, evidence_ref, *, verified=False):
    if amount is None or not has_text(evidence_ref):
        return None
    return {'value': str(amount), 'status': 'verified' if verified else 'estimate', 'evidence_ref': evidence_ref}


def case_evidence(case, market, base_dir):
    from .opportunity_evidence import extract_evidence

    try:
        study_dir = base_dir / case['study_dir']
        warehouse = None
        if case.get('study_config') or case.get('purchase_study_dir') or case.get('supplier_option_name') or case.get('supplier_platform') == 'yiwugo':
            state = read_json(study_dir / 'state.json')
            config = read_json(base_dir / case['study_config'] if case.get('study_config') else study_dir / 'config.json')
            if config.get('market') != market or state.get('config_sha256') != digest(config):
                raise ValueError('研究配置与采集记录不一致')
            warehouse = config.get('warehouse')
        return extract_evidence(
            study_dir,
            retail_platform=case['retail_platform'],
            retail_product_key=case.get('retail_product_key'),
            retail_sku_id=case['retail_sku_id'],
            offer_id=case['supplier_offer_id'],
            supplier_sku_id=case.get('supplier_sku_id'),
            quantity=purchase_units(case)['purchase_quantity'],
            pieces_per_selling_unit=case.get('pieces_per_selling_unit', 1),
            supplier_platform=case.get('supplier_platform', '1688'), market=market,
            option_name=case.get('supplier_option_name'), capture_id=case.get('purchase_capture_id'),
            purchase_study=base_dir / case['purchase_study_dir'] if case.get('purchase_study_dir') else None,
            manual_preview_file=base_dir / case['manual_preview_file'] if case.get('manual_preview_file') else None,
            quote_batch=base_dir / case['quote_batch'] if case.get('quote_batch') else None,
            reviewed_quote_file=base_dir / case['reviewed_quote_file'] if case.get('reviewed_quote_file') else None,
            warehouse=warehouse,
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {'blockers': [f'采集证据未能读取或核验：{exc}']}


def evaluate_cases(rows, market, cases_document, base_dir):
    from .decisions import action_decision, scenario_profiles
    from .inquiry import _cost_amounts
    from .unit_economics import evaluate_unit_economics

    if cases_document.get('schema_version') != 'opportunity-costs-v1' or cases_document.get('market') != market:
        raise ValueError('需要与候选同市场的 opportunity-costs-v1 文件')
    thresholds = cases_document['thresholds']
    results = []
    selected = {}
    used_case_ids = set()
    for case in cases_document['cases']:
        case_id = case['id']
        if not has_text(case_id) or case_id in used_case_ids:
            raise ValueError(f'核价条目 id 为空或重复：{case_id!r}')
        used_case_ids.add(case_id)
        candidate_id = case['candidate_id']
        row = rows[candidate_id]
        platform = case['retail_platform']
        units = purchase_units(case)
        evidence = case_evidence(case, market, base_dir)
        retail = evidence.get('retail') or {}
        supplier = evidence.get('supplier') or {}
        quote = evidence.get('quote') or {}
        binding = evidence.get('comparison_evidence_ref')
        comparable = evidence.get('comparable')
        comparison = None if comparable is None else {
            'status': 'verified' if comparable else 'mismatch', 'evidence_ref': binding,
        }
        quote_ref = quote.get('evidence_ref')
        market_quote = quote.get('market_capture') is True
        quantity = units['order_quantity']
        goods_amount = quote.get('goods_amount_cny')
        unit_price = Decimal(str(goods_amount)) / quantity if goods_amount is not None and positive_integer(quantity) else None
        reference_price = case.get('reference_supplier_unit_price_cny') or {}
        observed = supplier.get('observed_unit_price_cny')
        observed_per_set = Decimal(str(observed)) * units['purchase_quantity'] / quantity if observed is not None else None
        source_price = (sourced_amount(unit_price, quote_ref, verified=market_quote)
                        or sourced_amount(observed_per_set, supplier.get('evidence_ref'))
                        or sourced_amount(reference_price.get('value'), reference_price.get('evidence_ref')))
        china_freight = (sourced_amount(quote.get('shipping_fee_cny'), quote_ref, verified=market_quote)
                         or sourced_amount(quote.get('reference_shipping_fee_cny'), quote_ref))
        facts = case.get('supplier_facts', {})
        allowed_facts = {'supplier_name','role','moq_pieces','dispatch_days','can_label_orders',
                         'packed_weight_g','package_dimensions_cm'}
        if not isinstance(facts, dict) or set(facts) - allowed_facts:
            raise ValueError('无法识别 supplier_facts 的供货字段')
        for field, fact in facts.items():
            if not isinstance(fact, dict) or not has_text(fact.get('evidence_ref')) or fact.get('status') not in ('verified','estimate'):
                raise ValueError(f'{field} 需要核验状态及来源')
        moq_pieces = supplier.get('moq')
        fact = facts.get('moq_pieces', {})
        if fact.get('status') == 'verified' and positive_integer(fact.get('value')):
            moq_pieces = max(moq_pieces or 0, fact['value'])
        pack = units['pieces_per_selling_unit']
        route = case.get('fulfillment_route')
        costs = per_unit_costs(case.get('costs', {}), case.get('parcel_costs', {}), units['selling_units_per_order'], route)
        scenario = {
            'currency': CURRENCIES[market],
            'retail_sku_id': case['retail_sku_id'], 'supplier_offer_id': case['supplier_offer_id'],
            'supplier_sku_id': supplier.get('sku_id') or case.get('supplier_sku_id'), 'comparison': comparison,
            **units, 'moq_pieces': moq_pieces, 'moq': (moq_pieces + pack - 1) // pack if moq_pieces else None,
            'retail_price': case.get('retail_price'), 'fx_market_per_cny': case.get('fx_market_per_cny'),
            'supplier_unit_price_cny': source_price,
            'costs': {**costs, 'china_freight_cny': china_freight},
        }
        profiles = scenario_profiles(case, scenario, thresholds)
        scenario['costs'] = _cost_amounts(scenario)
        economics = evaluate_unit_economics(scenario, min_profit=thresholds['min_profit'], min_margin=thresholds['min_margin'])
        blockers = [*row['blockers'], *evidence['blockers']]
        if case.get('supplier_platform') == 'yiwugo' and supplier.get('url') not in row.get('purchase_targets', []):
            blockers.append('义乌购货源链接未绑定当前候选')
        if route == 'supplier_dispatch':
            labeling = facts.get('can_label_orders', {})
            if labeling.get('status') != 'verified' or labeling.get('value') is not True:
                blockers.append('需确认供应商可以按消费者订单贴单')
        if not retail or retail.get('url') not in row['retail_targets'].get(platform, ()) or retail.get('currency') != CURRENCIES[market]:
            blockers.append('所选零售 SKU 未绑定该候选的同市场商品链接和币种')
        if retail and retail.get('stock_available') is not True:
            blockers.append('零售参照 SKU 未确认有货')
        if supplier.get('stock_available') is not True:
            blockers.append('采购规格未确认可供货')
        available_quantity = supplier.get('available_quantity')
        if quote.get('stock_covers_quantity') is False or (type(available_quantity) is int and available_quantity < units['purchase_quantity']):
            blockers.append('已观察到的库存低于拟采购数量')
        supply_review = case.get('supplier_advantage') or {}
        if supply_review.get('status') != 'verified' or not all(has_text(supply_review.get(key)) for key in ('evidence_ref', 'observation')):
            blockers.append('国内供货优势待核')
        targets = row.get('purchase_targets' if case.get('supplier_platform') == 'yiwugo' else 'supplier_targets', [])
        offer_path = f"/{case['supplier_offer_id']}.html"
        supplier_url = supplier.get('url') or next((url for url in targets if url.endswith(offer_path)), None)
        result = {'id': case_id, 'candidate_id': candidate_id, 'name': row['candidate']['name'],
                  'target_spec': row['candidate'].get('target_spec'), 'supplier_url': supplier_url,
                  'supplier_platform':case.get('supplier_platform','1688'), 'supplier_facts':facts,
                  'supplier_option_name':supplier.get('option_name') or case.get('supplier_option_name'),
                  'fulfillment_route':route, 'parcel_costs':case.get('parcel_costs', {}),
                  'status': 'hold' if blockers and economics['status'] == 'ready' else economics['status'],
                  'market_screen': row['status'], 'blockers': list(dict.fromkeys(blockers)),
                  'supplier_advantage': supply_review, 'evidence': evidence,
                  'reference_supplier': reference_price or None,
                  'scenario': scenario, 'economics': economics}
        result['scenarios'] = profiles
        result['decision'] = action_decision(case, result, profiles, row['candidate'], market, thresholds, base_dir)
        if result['status'] == 'ready' and result['decision']['status'] != 'trial':
            result['status'] = 'hold'
        results.append(result)
        if result['decision']['status'] == 'trial':
            trial = profiles['conservative']
            key = (candidate_id, platform, scenario['retail_sku_id'], pack)
            current = selected.get(key)
            if current is None or Decimal(trial['economics']['profit_per_unit']) > Decimal(current['economics']['profit_per_unit']):
                selected[key] = dict(result, **trial, status='ready')
    shortlist = sorted(selected.values(), key=lambda row: (-Decimal(row['economics']['profit_per_unit']), row['id']))
    return {'market': market, 'thresholds': thresholds, 'cases': results, 'shortlist': shortlist}

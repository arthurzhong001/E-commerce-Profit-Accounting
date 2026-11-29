"""One product group per section; every available platform link stays by its price."""
import html
import json
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit
from .fx import retained as retained_fx
from .review import load_reviews


def e(value):
    return html.escape(str(value))


def anchor(url,label):
    parsed=urlsplit(str(url or ''))
    if parsed.scheme not in ('http','https') or not parsed.hostname or parsed.username:return e(label)+'（链接未取得）'
    return '<a href="'+e(url)+'" target="_blank" rel="noopener noreferrer">'+e(label)+'</a>'


def table(headers,rows):
    return '<div class="table-scroll"><table><tr>'+''.join('<th>'+e(h)+'</th>' for h in headers)+'</tr>'+''.join('<tr>'+''.join('<td>'+v+'</td>' for v in row)+'</tr>' for row in rows)+'</table></div>'


def sales_display(s):
    if s.get('value') is not None:return str(s['value'])
    if s.get('lower_bound') is not None:return str(s['lower_bound'])+'以上'
    if s.get('display_magnitude') is not None:return '约'+str(s['display_magnitude'])+'（取整显示）'
    return '未取得'


def supplier_sku_display(sku):
    attributes = ' / '.join(f'{label} {value}' for label, value in sku.get('attributes', {}).items())
    name = sku.get('specification') or attributes or '规格待核'
    price = sku.get('observed_price_cny')
    stock = sku.get('available_quantity')
    minimum = sku.get('sku_minimum_quantity')
    details = ['¥' + str(price) if price is not None else '价格待核',
               '库存 ' + str(stock) if stock is not None else '库存待核']
    if minimum is not None:
        details.append('SKU 起订 ' + str(minimum))
    if sku.get('observation_conflicts'):
        details.append('有字段冲突')
    return e(sku['sku_id'] + ' ' + name) + '<br><small>' + e(' · '.join(details)) + '</small>'


def supplier_card_display(candidate):
    rank = candidate.get('rank')
    prefix = str(rank) + '. ' if rank else ''
    label = candidate.get('title') or candidate['offer_id']
    hits = [hit['query'] + (' #' + str(hit['position']) if hit.get('position') else '')
            for hit in candidate.get('search_hits', []) if hit.get('query')]
    terms = candidate.get('relevance', {}).get('matched_terms', [])
    details = []
    if hits:
        details.append('搜索位置 ' + ' / '.join(hits))
    if terms:
        details.append('标题命中 ' + '、'.join(terms))
    if candidate.get('is_ad') is True:
        details.append('有推广标识')
    return anchor(candidate['url'], prefix + label) + ('<br><small>' + e(' · '.join(details)) + '</small>' if details else '')


FIELD_NAMES={'layers':'层数','width_mm':'宽（毫米）','depth_mm':'深（毫米）','height_mm':'高（毫米）',
 'material':'材质','pack_quantity':'销售件数','installation':'安装方式','adjustable':'是否可调',
 'handle':'把手','basket_structure':'篮筐结构','product_title':'标题','product_description':'商品说明',
 'product_attributes':'商品属性','product_images':'商品图片','product_weight_g':'商品重量（克）',
 'package_weight_g':'包装重量（克）','package_length_cm':'包装长（厘米）','package_width_cm':'包装宽（厘米）',
 'package_height_cm':'包装高（厘米）','product_sold_display':'页面销量','product_sale_price':'页面商品价'}
VALUE_NAMES={'lifetime':'累计销量','platform_display_total':'页面显示销量，统计期间未明',
 'last_30_days':'近30天','monthly':'月销量（页面按月标注）','free_standing':'独立放置','hanging':'悬挂','pp':'PP聚丙烯','plastic':'塑料',
 'stainless_steel':'不锈钢','carbon_steel':'碳钢','iron':'铁','mesh':'网格','solid':'实底','present':'有','absent':'无',
 'factory_evidence_verified':'工厂文件证据已核','factory_not_verified':'工厂未核实'}


def human(value):
    if value is None:return '未取得'
    if value is True:return '是'
    if value is False:return '否'
    if isinstance(value,dict):
        if 'name' in value and 'value' in value:return str(value['name'])+'：'+human(value['value'])
        if 'value' in value:return human(value['value'])
        if isinstance(value.get('text'),str):return value['text']
        return '；'.join(FIELD_NAMES.get(k,k)+'：'+human(v) for k,v in value.items() if k not in ('source','scope','status','missing_reason'))
    if isinstance(value,list):return '；'.join(human(v) for v in value) or '未取得'
    return VALUE_NAMES.get(str(value),str(value))


def spec_table(specs):
    rows=[[e(FIELD_NAMES.get(k,k)),e(human(v))] for k,v in specs.items() if not k.startswith('_')]
    return table(['规格字段','页面信息'],rows) if rows else '<p>完整规格尚未取得</p>'


def reviewed_sections(study, fx):
    sections = []
    market = study.config['market']
    currency = {'TH':'THB','MY':'MYR','PH':'PHP','ID':'IDR'}[market]
    symbol = '฿' if market == 'TH' else currency + ' '
    rate_key = currency.lower()+'_per_cny'
    warehouse = study.config['warehouse']
    region = warehouse.get('district') or '参考目的地'
    for group in load_reviews(study.root, study.state, warehouse):
        cells = []
        prices = {}
        for platform in ('shopee', 'tiktok'):
            record = group['retail'].get(platform)
            if not record:
                cells.append('待找到高度相似的SKU')
                continue
            product, sku, rank = (record[name] for name in ('product', 'sku', 'rank'))
            if sku.get('currency') == currency:
                prices[platform] = Decimal(sku['price'])
            preview = 'visual-review/' + platform + '-' + str(rank['rank']) + '.png'
            image = ('<img src="' + e(preview) + '" alt="商品主图" style="display:block;width:160px;max-width:100%;height:auto;margin:10px 0">'
                     if (study.root / preview).is_file() else '')
            cells.append(anchor(product['url'], '打开原商品') + image + '<br><strong>' + e(symbol if sku.get('currency') == currency else human(sku.get('currency'))+' ') + e(sku['price']) + '</strong><br>' +
                         e(sku['name']) + '<br><small>SKU ' + e(sku['sku_id']) + ' · 销量 ' +
                         e(rank['sales']['raw']) + ' · ' + e(human(rank['sales']['period'])) + '</small>')
        candidates = []
        for candidate in group['suppliers']:
            product, sku = candidate['product'], candidate['sku']
            minimum = sku.get('sku_minimum_quantity') or product.get('minimum_order_quantity')
            stock = '有库存' if sku.get('stock_available') else '库存待确认'
            label = candidate.get('supplier') or product.get('supplier_name') or product.get('supplier_identity', {}).get('seller_login_id') or '1688候选'
            freight = '、'.join(str(q['quantity']) + '件 ¥' + q['shipping_fee_cny'] for q in candidate['quotes'])
            freight = region + '参考运费 ' + freight if freight else region + '运费待核'
            candidates.append(anchor(product['url'], label) + '<br><strong>¥' + e(sku['observed_price_cny']) + '</strong> · ' +
                              e(html.unescape(human(sku['specification']))) + '<br><small>SKU ' + e(sku['sku_id']) + ' · ' + stock +
                              ' · 商品起购 ' + e(human(minimum)) + ' ' + e(product.get('unit') or '') + '</small><br>' +
                              e(candidate['finding']) + '<br><small>工厂 ' + e(candidate['factory']) + '。' + e(freight) + '。</small>')
        cells.append('<hr>'.join(candidates) if candidates else '待找到符合规格的货源')
        sections.extend(['<section><h3>' + e(group['title']) + '</h3>',
                         table(['Shopee', 'TikTok Shop', '1688 候选'], [cells]), '<p>' + e(group['comparison']) + '</p>'])
        if len(prices) == 2:
            gap = prices['shopee'] - prices['tiktok']
            amounts = 'Shopee − TikTok 商品价差 ' + symbol + format(gap, '.2f')
            if fx.get(rate_key):
                amounts += '（约¥' + format(gap / Decimal(fx[rate_key]), '.2f') + '）'
            sections.append('<p><strong>' + e(amounts) + '</strong>，未计费用。</p>')
            if fx.get(rate_key):
                basis = Decimal(fx[rate_key])
                ceiling = '，'.join(label + ' ¥' + format(prices[platform] / basis, '.2f')
                                   for platform, label in (('shopee', 'Shopee'), ('tiktok', 'TikTok')))
                sections.append('<p>按页面售价折算，单件货价的理论上限为 ' + e(ceiling) + '。实际采购上限还须扣掉运费、费率及目标利润。</p>')
        sections.append('</section>')
    return ['<h2>已核对的具体规格</h2>', *sections] if sections else []


def supplementary_section(study):
    """Offers whose form has no matching ranked product stay outside every group."""
    items = study.state.get('supplementary_suppliers') or []
    if not items:
        return []
    rows = []
    for item in items:
        prices = item.get('prices') or []
        price_text = ('¥' + prices[0] + (' ~ ¥' + prices[-1] if len(prices) > 1 else '')) if prices else '未取得'
        rows.append([anchor(item['url'], item.get('title') or item['offer_id']),
                     e(item.get('seller') or '未取得'),
                     e('、'.join(item.get('forms') or [])),
                     e(price_text),
                     e(human(item.get('minimum_order_quantity')))])
    return ['<h2>补充货源：形态不在榜单内的品类</h2>',
            '<p>以下 1688 货源的形态与榜单内商品不同（例如猫砂榜里的「砂垫」），因此不挂到任何商品组，'
            '也不参与价差计算；价格是页面 SKU 观察价，起购量与工厂资质、运费均未核。</p>',
            table(['货源链接', '店铺', '形态', 'SKU 观察价（CNY）', '起购量'], rows)]


QUOTE_FIELDS = {
    'destination_province': '省份待核',
    'destination_city': '城市待核',
    'destination_district': '区镇待核',
    'warehouse_assignment_not_verified': '仓库待核',
    'sku_quantity_binding': 'SKU 或数量待核',
    'mixed_sku_quantity_not_isolated': '需单独选择一个规格',
    'quote_not_refreshed_after_edit': '预览稳定性待核',
    'shipping_fee_missing_or_invalid': '运费待核',
    'quote_evidence_missing': '原始证据缺失',
    'quote_source_unverified': '预览来源待核',
    'quote_offer_identity_unverified': '商品编号待核',
    'quote_sku_identity_unverified': '真实 SKU 编号待核',
    'quote_selected_order_row_changed': '所选规格有变化',
    'quote_summary_quantity_unverified': '汇总数量待核',
    'quote_snapshot_unverified': '预览稳定性待核',
    'quote_goods_amount_unverified': '货品金额待核',
    'quote_shipping_amount_unverified': '运费原文待核',
    'quote_unit_price_unverified': '规格行单价待核',
    'quote_discount_unverified': '优惠金额待核',
    'quote_goods_do_not_match_order_row': '货款与规格行不一致',
    'quote_stock_insufficient': '页面库存不足',
}


def purchase_quotes(study):
    quotes = study.state.get('quotes', [])
    if not quotes:
        return []

    def amount(value):
        return '待核' if value is None else '¥' + e(value)

    rows = []
    for quote in quotes:
        offer = quote.get('offer_id')
        supplier_url = 'https://detail.1688.com/offer/' + offer + '.html' if isinstance(offer, str) and offer.isascii() and offer.isdigit() else ''
        identity = ' / '.join(str(value) for value in (quote.get('option_name'), quote.get('sku_id')) if value)
        destination = quote.get('destination') or {}
        region = ' '.join(destination.get(part) or '' for part in ('province', 'city', 'district')).strip() or '待核'
        verdict = quote.get('verdict') or {}
        if quote.get('promotion_observed'):
            status = '含页面优惠，仅作本次预览'
        elif verdict.get('verified'):
            status = '已绑定分配仓' if verdict.get('warehouse_assignment_verified') else '已绑定参考仓'
        else:
            status = '待核'
        blockers = dict.fromkeys(QUOTE_FIELDS.get(reason, reason) for reason in verdict.get('blockers', []))
        if blockers:
            status += ' · ' + '、'.join(blockers)
        evidence = Path(quote.get('evidence_ref') or '')
        proof = ('<a href="' + e(evidence.as_posix()) + '">页面证据</a>'
                 if evidence.parent == Path('evidence') and (study.root / evidence).is_file() else '')
        rows.append([anchor(supplier_url, offer or '1688') + '<br>' + e(identity or '规格待核'),
                     e(human(quote.get('quantity'))), e(region), amount(quote.get('goods_amount_cny')),
                     amount(quote.get('discount_cny')), amount(quote.get('shipping_fee_cny')),
                     e(status) + ('<br>' + proof if proof else '')])
    sections = ['<h2>1688 采购预览与国内运费</h2>',
                '<p>每行对应一次选定数量的页面预览。查看原始证据可核对包邮、优惠和收货地区。</p>',
                table(['1688 商品 / 规格', '数量', '收货地区', '页面货款', '页面优惠',
                       '国内运费', '核验与证据'], rows)]
    if (study.root / 'reviewed-quotes.json').is_file():
        sections.append('<p><a href="reviewed-quotes.json">下载采购报价</a></p>')
    return sections


def confirmed_purchase_costs(study):
    path = study.root / 'confirmed-purchase-costs.json'
    if not path.is_file():
        return []
    document = json.loads(path.read_text(encoding='utf-8'))
    if document.get('schema_version') != 'confirmed-purchase-costs-v1':
        return []
    rows = []
    for quote in document.get('quotes', []):
        destination = quote.get('destination') or {}
        rows.append([
            e(quote['offer_id']) + '<br>' + e(quote['confirmed_option_name']),
            e(quote['quantity']),
            e(' '.join(destination.get(part) or '' for part in ('province', 'city', 'district'))),
            '¥' + e(quote['observed_goods_amount_cny']) + '<br>已减 ¥' + e(quote['observed_discount_cny']),
            '¥' + e(quote['ordinary_goods_amount_cny']),
            '¥' + e(quote['shipping_fee_cny']),
            '¥' + e(quote['domestic_cost_per_unit_cny']),
        ])
    return ['<h2>已人工确认的规格与到仓采购成本</h2>',
            '<p>完整规格和仓址来自已留存的用户确认，常态货款按页面单价计算。原始预览与确认记录均保留，后续采购可重新查价。</p>',
            table(['商品与完整规格', '数量', '收货地区', '本次预览货款', '常态货款',
                   '国内运费', '单件到仓成本'], rows),
            '<p><a href="confirmed-purchase-costs.json">采购成本记录</a> · '
            '<a href="quote-confirmations.json">用户确认依据</a></p>']


def marketplace_purchase_previews(study):
    path = study.root / 'purchase-previews.json'
    if not path.is_file():
        return []
    document = json.loads(path.read_text(encoding='utf-8'))
    rows = []
    for quote in document.get('quotes', document.get('previews', [])):
        record = quote.get('quote', quote)
        verdict = quote.get('verdict') or {}
        destination = record.get('destination') or {}
        def amount(field):
            value = record.get(field)
            return '待核' if value is None else '¥' + e(value)
        freight_unknown = record.get('shipping_fee_cny') is None
        freight = (e(record.get('shipping_text') or '待核') if freight_unknown else amount('shipping_fee_cny'))
        rows.append([
            anchor(record.get('product_url') or record.get('url') or quote.get('url'),
                   record.get('option_name') or record.get('offer_id') or record.get('product_id') or '义乌购'),
            e(record.get('quantity')),
            e(' '.join(destination.get(part) or '' for part in ('province', 'city', 'district')).strip() or '待核'),
            amount('goods_amount_cny'), freight, '待核' if freight_unknown else amount('total_amount_cny'),
            e('完整目的地已核' if verdict.get('target_destination_verified') else '页面目的地范围见本行'),
        ])
    return ['<h2>采购平台实际报价</h2>',
            table(['商品与选项', '数量', '页面收货地区', '货款', '运费', '含运费合计', '核验'], rows),
            '<p><a href="purchase-previews.json">采购报价及原始证据</a></p>']


def render(study, *, fx_as_of=None):
    state,cfg=study.state,study.config
    currency={'TH':'THB','MY':'MYR','PH':'PHP','ID':'IDR'}[cfg['market']]
    rate_key=currency.lower()+'_per_cny'
    fx=retained_fx(study.root,as_of=fx_as_of,currency=currency) or cfg.get('fx',{})
    symbol='฿' if cfg['market']=='TH' else currency+' '
    acceptance=study.acceptance()
    targets = state.get('retail_targets', [])
    supplier_targets = state.get('supplier_targets', [])
    counts = acceptance.get('task_counts') or {
        label: sum(task['status'] == label for task in state['tasks'])
        for label in ('pending', 'running', 'paused', 'failed', 'done')
    }
    freight_summary = '已绑定国内运费 ' + str(acceptance['verified_freight_quotes'])
    if 'assigned_warehouse_quotes' in acceptance:
        freight_summary += '（分配仓 ' + str(acceptance['assigned_warehouse_quotes']) + '，参考仓 ' + str(acceptance['reference_warehouse_quotes']) + '）'
    retail_ready=(all(acceptance['ranked_products'][p]>=cfg['top_n'] for p in ('shopee','tiktok'))
                  and acceptance['overseas_details']>=2*cfg['top_n'])
    banner=('已采样本的三平台对照齐备，范围见下方' if acceptance['live_end_to_end_verified'] else
            '资料齐备，含导入或测试，实站未验证' if acceptance['three_platform_complete'] else
            '零售双平台榜单与逐件详情已齐；1688 仅为候选货源，同款、工厂与运费尚未验收' if retail_ready else
            '采集尚未完成')
    body=['<h1>'+e(cfg['name'])+(' · 指定商品核价' if targets else ' · 三平台逐商品对照')+'</h1>',
          '<p>创建时间：'+e(state['created_at'])+'；只比较商品价格。销量为商品级，不分配到SKU。</p>',
          '<div class="notice"><b>'+banner+'</b> · 当前阶段：'+e(state['phase'])+
          '<br>Shopee '+str(acceptance['ranked_products']['shopee'])+'/'+str(cfg['top_n'])+'，TikTok '+str(acceptance['ranked_products']['tiktok'])+'/'+str(cfg['top_n'])+
          '；已核工厂 '+str(acceptance['verified_factories'])+'；'+freight_summary+'</div>',
          ('<p><b>榜单范围：</b>配置泰语关键词实际采到的搜索结果集合；各平台销量统计期分别列示，不等同全泰国类目完整榜单。缺少销量、期间不一致、广告身份不明及取整无法区分名次时不通过前十验收。</p>' if cfg['market']=='TH' else '<p><b>榜单范围：</b>'+e(cfg['ranking_scope'])+'。各平台销量统计期分别列示；缺少销量、期间不一致、广告身份不明及取整无法区分名次时不通过前十验收。</p>')]
    if targets:
        status = '已取得指定商品的SKU、货源和国内运费证据' if acceptance['targeted_complete'] else '指定商品采集中，或仍缺报价证据'
        body[2:] = [
            '<div class="notice"><b>'+status+'</b> · 当前阶段：'+e(state['phase'])+
            '<br>已采商品详情 '+str(acceptance['overseas_details'])+'/'+str(len(targets))+
            '；1688 详情 '+str(acceptance['supplier_details'])+'；已核工厂 '+str(acceptance['verified_factories'])+'；'+freight_summary+'</div>',
            '<p>按指定链接采集。字段一致仅说明页面SKU规格相符，工厂、样品和总成本应分别确认。</p>',
        ]
    elif supplier_targets:
        body[0] = '<h1>' + e(cfg['name']) + ' · 指定1688货源</h1>'
        body[2:] = [
            '<div class="notice">已采货源详情 ' + str(acceptance.get('supplier_targets', {}).get('captured', 0)) +
            '/' + str(len(supplier_targets)) + ' · ' + freight_summary + '</div>',
        ]
    if cfg.get('purchase_targets'):
        if not targets and not supplier_targets:
            body[0] = '<h1>' + e(cfg['name']) + ' · 义乌购采购报价</h1>'
            body[2:] = []
        body.append('<h2>义乌购待核商品</h2>' + '<br>'.join(anchor(url, url) for url in cfg['purchase_targets']))
    progress = [('待采', 'pending'), ('采集中', 'running'), ('已暂停', 'paused'), ('未采全', 'failed'),
                ('已保存', 'done'), ('未入选', 'not_selected')]
    body.append('<p>任务进度 · ' + ' · '.join(label + ' ' + str(counts.get(key, 0)) for label, key in progress) + '</p>')
    replayed = sum(t.get('capture_channel') == 'archived_capture_replay' for t in state['tasks'])
    if replayed:
        body.append(f'<p>{replayed} 个页面来自此前留存的采集记录，观察时间以各页存档时间为准。</p>')
    pauses = acceptance.get('persistent_pauses', [])
    if pauses:
        body.append('<p>跨批次平台暂停 · ' + ' · '.join(
            e(row['platform'] + ' ' + row['market'] + ' · ' + row['reason']) for row in pauses) + '</p>')
    blockers=[b for b in state['blockers'] if not (acceptance['overseas_details']>=2*cfg['top_n'] and b.startswith(('两平台各10件','海外前20件')))]
    if blockers:
        body+=['<ul>'+''.join('<li>'+e(x)+'</li>' for x in blockers)+'</ul>']
    body+=confirmed_purchase_costs(study)
    body+=marketplace_purchase_previews(study)
    body+=purchase_quotes(study)
    body+=reviewed_sections(study, fx)
    body+=supplementary_section(study)
    if targets:
        detail_tasks = {task['url']: task for task in state['tasks'] if task['kind'] == 'detail'}
        status_labels = dict((key, label) for label, key in progress)
        def detail_status(row):
            if row['key'] in state['products']:
                return '已有 SKU 详情'
            task = detail_tasks.get(row['url'], {})
            label = status_labels.get(task.get('status'), '待采')
            return e(label + (' · ' + task['reason'] if task.get('reason') else ''))
        body += ['<h2>指定商品</h2>', table(['平台', '商品原链接', '采集状态'], [
            [e(row['platform']), anchor(row['url'], state['products'].get(row['key'], {}).get('title') or row['url']),
             detail_status(row)] for row in targets
        ])]
    elif not supplier_targets and not cfg.get('purchase_targets'):
        body+=['<h2>搜索采集概况</h2>',table(['平台','已保存卡片记录','去重商品数','说明'],[
            [label,str(sum(c['platform']==platform for c in state['cards'])),str(len({c['key'] for c in state['cards'] if c['platform']==platform})),
             '卡片记录不等于已确认榜单；重复关键词、统计期未核及待排除商品保留证据，不计作完整前十'] for platform,label in (('shopee','Shopee'),('tiktok','TikTok'))])]
        body+=['<h2>两平台榜单</h2>']
        for platform in ('shopee','tiktok'):
            ranking=state['rankings'].get(platform,{})
            items=ranking.get('items',[])
            body+=['<h3>'+('Shopee' if platform=='shopee' else 'TikTok')+'</h3>',table(['名次','商品原链接','销量原文','数值／期间','采集时间'],[
                [str(p['rank']),anchor(p['url'],p['title']),e(p['sales']['raw']),e(sales_display(p['sales']))+' / '+e(human(p['sales']['period'])),e(p['captured_at'])] for p in items]) if items else '<p>尚未取得可验收榜单；没有以旧样本或默认搜索前十替代。</p>']
    body+=['<h2>'+str(acceptance['overseas_details'])+'件商品原始详情</h2><p>展开商品说明可核对平台原始字段。已确认的SKU配对会显示在同一行。</p>']
    used=set();index=0
    for platform in ('shopee','tiktok'):
        rows = [row for row in targets if row['platform'] == platform] if targets else state['rankings'].get(platform, {}).get('items', [])
        for ranked in rows:
            key=ranked['key']
            if key in used:continue
            index+=1;used.add(key)
            p=state['products'].get(key)
            paired=None;selected={};shown_offer=None
            for item in state.get('cross_platform_candidates',[]):
                if key not in (item['left'],item['right']) or item['status']!='page_specs_equal':continue
                other=item['right'] if item['left']==key else item['left']
                if other not in used and other in state['products']:
                    paired=state['products'][other];used.add(other)
                    selected[state['products'][item['left']]['platform']]=item.get('left_sku_id')
                    selected[state['products'][item['right']]['platform']]=item.get('right_sku_id')
                    break
            sides={platform:p or {**ranked,'variants':[]}}
            if paired:sides[paired['platform']]=paired
            for match in state.get('supplier_matches',[]):
                if match['anchor_key']!=key or match['status']!='page_specs_equal':continue
                if selected.get(platform) and match['retail_sku_id']!=selected[platform]:continue
                supplier=state['suppliers'].get(match['offer_id'])
                factory=state['factory_records'].get(match['offer_id'],{})
                if not supplier or (not targets and not factory.get('verdict',{}).get('manufacturer_verified')):continue
                sku=next((s for s in supplier['skus'] if s['sku_id']==match['supplier_sku_id']),None)
                if not sku:continue
                sides['1688']={'url':supplier['url'],'title':supplier.get('title'),'variants':[{
                    'sku_id':sku['sku_id'],'name':sku.get('specification') or ' / '.join(
                        f'{label} {value}' for label, value in sku.get('attributes', {}).items()),'currency':'CNY',
                    'price':sku['observed_price_cny'],'stock_available':sku.get('stock_available'),'specs':sku.get('specs',{})}],
                    'minimum_order_quantity':sku.get('sku_minimum_quantity') or supplier.get('minimum_order_quantity'),
                    'factory':factory,'quotes':[q for q in state['quotes'] if q.get('offer_id')==match['offer_id'] and q.get('sku_id')==sku['sku_id']],
                    'research_fields':{'商品属性及包装':supplier.get('spec_sections')}}
                selected[platform]=match['retail_sku_id']
                shown_offer=match['offer_id']
                break
            body+=['<section><h3>商品组 '+str(index)+' · '+e(ranked.get('title') or (p or {}).get('title') or ranked['url'])+'</h3>']
            cells=[]
            for label in ('shopee','tiktok','1688'):
                product=sides.get(label)
                if not product:
                    cells.append('尚未确认相同或高度相似商品<br><b>价格：未取得</b><br>商品链接：未取得')
                    continue
                cell=anchor(product['url'],'打开 '+label+' 原商品页')+'<br><small>'+e(product['url'])+'</small><p>'+e(product.get('title'))+'</p>'
                sale=product.get('sales',{})
                if label!='1688':cell+='<p>销量：'+e(sale.get('raw') if sale.get('raw') is not None else '未取得')+'；'+e(human(sale.get('period','期间未说明')))+'</p>'
                variants=product.get('variants',[])
                if selected.get(label):variants=[v for v in variants if v['sku_id']==selected[label]]
                if variants:
                    cell+=table(['SKU及完整选项','页面商品价／划线价','有库存'],[[e(v['sku_id'])+'<br>'+e(v.get('name')),e(v.get('currency'))+' '+e(v.get('price') if v.get('price') is not None else '未取得')+('<br>约¥'+e(format(Decimal(v['price'])/Decimal(fx[rate_key]),'.2f')) if v.get('price') is not None and v.get('currency')==currency and fx.get(rate_key) else '')+('<br>划线价：'+e(v['original_price']) if v.get('original_price') is not None else '')+'<br><small>优惠资格及结算条件未核实</small>',e(human(v.get('stock_available')))] for v in variants])
                    specs=variants[0].get('specs',{})
                    visible={k:v for k,v in specs.items() if not k.startswith('_')}
                    if visible:cell+='<p>已识别SKU规格：</p>'+spec_table(visible)
                else:cell+='<p>逐SKU价格：未取得</p>'
                if label=='1688':
                    factory_status = '生产商文件证据已核' if product.get('factory', {}).get('verdict', {}).get('manufacturer_verified') else '生产商文件待核'
                    cell+='<p>起购：'+e(product.get('minimum_order_quantity'))+'件；工厂：'+factory_status+'</p>'
                    record=product.get('factory',{}).get('record',{})
                    if record.get('report_url'):cell+=anchor(record['report_url'],'打开验厂证据')
                    valid=[q for q in product.get('quotes',[]) if q.get('verdict',{}).get('verified')]
                    cell+='<p>国内运费（'+('官方仓参考地区' if cfg['warehouse'].get('mode')=='official_transfer_warehouse_reference' else '已分配仓')+'）：'+('<br>'.join(str(q['quantity'])+'件：¥'+e(q['shipping_fee_cny']) for q in valid) if valid else '尚未取得绑定报价')+'</p>'
                fields=product.get('research_fields',{})
                cell+='<details><summary>更多商品属性及说明</summary>'+spec_table(fields)+'</details>'
                cells.append(cell)
            body+=[table(['Shopee价格／销量／链接','TikTok价格／销量／链接','1688价格／起购／运费／工厂／链接'],[cells])]
            if paired:
                chosen={label:next((v for v in product.get('variants',[]) if v['sku_id']==selected.get(label)),{}) for label,product in sides.items()}
                sp,tp=chosen.get('shopee',{}),chosen.get('tiktok',{})
                if sp.get('price') is not None and tp.get('price') is not None and sp.get('currency')==tp.get('currency')==currency:
                    body+=['<p><b>Shopee − TikTok 商品价差：</b>'+e(symbol)+e(format(Decimal(sp['price'])-Decimal(tp['price']),'.2f'))+'（所列具体SKU，不含运费及其他费用）</p>']
                if not fx.get(rate_key):body+=['<p>'+('人民币与泰铢尚未绑定本次汇率' if cfg['market']=='TH' else '人民币与'+e(currency)+'尚未绑定经验证的本次汇率')+'，不输出跨币种差价。</p>']
                elif chosen.get('1688',{}).get('price') is not None:
                    source_price=Decimal(chosen['1688']['price'])
                    body+=['<p>商品价差（参考人民币，不含运费及其他费用）：'+'；'.join(e(label)+' − 1688 = ¥'+e(format(Decimal(chosen[label]['price'])/Decimal(fx[rate_key])-source_price,'.2f')) for label in ('shopee','tiktok') if chosen.get(label,{}).get('price') is not None and chosen[label].get('currency')==currency)+'</p>']
            candidates=[c for c in state['supplier_candidates'] if c['anchor_key']==key and c['offer_id']!=shown_offer]
            if candidates:
                rows=[]
                for c in candidates:
                    supplier=state['suppliers'].get(c['offer_id'],{})
                    factory=state['factory_records'].get(c['offer_id'],{}).get('verdict',{})
                    finding = '尚未绑定到本组SKU；不可视为同款报价'
                    if targets:
                        matches = {m['supplier_sku_id'] for m in state.get('supplier_matches', [])
                                   if m['anchor_key'] == key and m['offer_id'] == c['offer_id'] and m['status'] == 'page_specs_equal'}
                        if matches:
                            bound_quotes = [q for q in state['quotes'] if q.get('offer_id') == c['offer_id']
                                            and q.get('sku_id') in matches and q.get('verdict', {}).get('verified')]
                            finding = '部分SKU页面规格相符，实物待核。'
                            finding += ''.join(f" SKU {q['sku_id']}，{q['quantity']}件国内运费 ¥{q['shipping_fee_cny']}。"
                                               for q in bound_quotes) or ' 国内运费待核。'
                    minimum = supplier.get('minimum_order_quantity')
                    rows.append([supplier_card_display(c),e(human(factory.get('status','未核实'))),
                                 e(minimum if minimum is not None else '未取得'),
                                 '<br>'.join(supplier_sku_display(sku) for sku in supplier.get('skus', [])) or '待补采',
                                 e(finding)])
                heading = '本组其他1688候选' if targets else '本组1688候选（未通过同款／工厂验收者不进入三平台主表）'
                body+=['<h4>'+heading+'</h4>',table(['候选原链接','工厂证据','商品起订量','SKU规格、观察价和库存','匹配状态'],rows)]
            body+=['</section>']
    if supplier_targets:
        rows = []
        detail_tasks = {task['url']: task for task in state['tasks'] if task['kind'] == 'supplier_detail'}
        for url in supplier_targets:
            offer = url.rsplit('/', 1)[1].removesuffix('.html')
            supplier = state['suppliers'].get(offer, {})
            task = detail_tasks.get(url, {})
            rows.append([anchor(url, supplier.get('title') or '货号 ' + offer),
                         e(task.get('reason') or dict((key, label) for label, key in progress).get(task.get('status'), '待采')),
                         '<br>'.join(supplier_sku_display(sku) for sku in supplier.get('skus', [])) or '待补采'])
        body += ['<h2>指定1688货源</h2>', table(['商品原链接', '采集状态', 'SKU规格、观察价和库存'], rows)]
    order_rows = [
        [anchor(task['url'], '1688 订购页'), e(row['name']), e('¥' + row['price']),
         e(str(row['stock']) + row['unit']), e(task.get('unbound_order_evidence', ''))]
        for task in state['tasks'] for row in task.get('unbound_order_rows', [])
    ]
    if order_rows:
        body += ['<h2>1688 可见订购行</h2><p>页面观察价和库存。SKU 编号待核，不能用于绑定数量报价。</p>',
                 table(['商品原链接', '页面选项', '观察单价', '页面库存', '采集记录'], order_rows)]
    if fx.get(rate_key):body+=['<h2>参考汇率</h2><p>1人民币 ≈ '+e(fx[rate_key])+('泰铢' if currency=='THB' else currency)+'；参考日期 '+e(fx.get('reference_date','未注明'))+'。仅用于商品价格换算，不是实际结算汇率。'+anchor(fx.get('source'),'汇率原始来源')+'</p>']
    body+=['<h2>目的仓与运费口径</h2><p>'+e(cfg['warehouse'].get('note',''))+'</p><p>'+anchor(cfg['warehouse'].get('source','https://seller.tiktokglobalshop.com'),'TikTok官方物流来源')+'</p>',
           '<p>本轮目的地区域：'+e(' / '.join(str(cfg['warehouse'].get(k) or '未定') for k in ('province','city','district')))+'</p>',
           '<p>运费必须与具体SKU、数量和省市区对应。官方仓参考运费与本店面单仓运费分别标注；没有刷新运费、仅有包邮广告或SKU模型运费参考时，不计为已获取。商品价格为页面观察价，采购资格及最终结算条件仍须审核。</p>',
           '<h2>采集任务状态</h2>',table(['平台','步骤','原页面','状态','原因'],[[e(t['platform']),e(t['kind']),anchor(t['url'],'打开页面'),e(t['status']),e(t.get('reason',''))] for t in state['tasks']]),
           '<p>此报告由脚本根据本次状态生成；程序测试结果不等于线上采集成功。修改品类关键词、字段与筛选规则后可新建任务。</p>']
    css='''body{font:15px/1.7 "Microsoft YaHei",sans-serif;color:#20302d;background:#f4f6f3;margin:0}main{max-width:1400px;margin:auto;padding:30px}h1{font-size:29px}h2{border-bottom:2px solid #a9c5b7;margin-top:35px}section{background:white;border:1px solid #cddbd2;border-radius:6px;padding:20px;margin:25px 0}.notice{background:#fff0d1;border-left:5px solid #b18222;padding:16px}table{width:100%;border-collapse:collapse;background:white;table-layout:fixed}th,td{border:1px solid #d6e0d9;padding:10px;vertical-align:top;overflow-wrap:anywhere}th{background:#e3ece6;text-align:left}.table-scroll{overflow:auto}a{color:#087562}pre{white-space:pre-wrap;font-size:12px;max-height:400px;overflow:auto}small{font-size:11px;color:#657a6c}@media(max-width:700px){main{padding:12px}table{min-width:800px}}@media print{body{background:white}section{break-before:page}table{font-size:9pt}pre{max-height:none}main{padding:0}}'''
    path=study.root/'report.html'
    path.write_text('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>'+e(cfg['name'])+'</title><style>'+css+'</style><main>'+''.join(body)+'</main></html>',encoding='utf-8')
    return path

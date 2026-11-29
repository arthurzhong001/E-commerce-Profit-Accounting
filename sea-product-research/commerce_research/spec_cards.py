"""Generate auditable product specification cards from retained collector output."""
import hashlib
import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from .config import load_job
from .models import CapturedPage
from .pipeline import csv_file, json_file
from .registry import Registry


def checked_path(root, relative, digest):
    file = (root / relative).resolve()
    file.relative_to(root.resolve())
    if not file.is_file() or hashlib.sha256(file.read_bytes()).hexdigest() != digest:
        raise ValueError('Evidence missing or changed: ' + relative)
    return file


def normalized_cm(raw):
    if not isinstance(raw, str):
        return None
    match = re.fullmatch(r'\s*(\d+(?:\.\d+)?(?:\s*[xX×*]\s*\d+(?:\.\d+)?){1,2})\s*(?:cm|ซม\.?)\s*', raw, re.I)
    if not match:
        return None
    values = re.split(r'\s*[xX×*]\s*', match[1])
    if any(Decimal(value) <= 0 for value in values):
        return None
    return {'values': values, 'unit': 'cm', 'axis_order': 'as_stated; not inferred', 'scope': 'product_not_shipping_package'}


def evidence_field(claim):
    return {'value':claim.get('value'), 'status':claim.get('status','not_returned'),
            'basis':claim.get('evidence_basis','seller_statement'), 'scope':'product',
            'evidence':claim.get('evidence',[]), 'note':claim.get('reason')}


def capture_time(value):
    parsed=datetime.fromisoformat(value.replace('Z','+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('Capture timestamp must include timezone')
    return parsed


def build_cards(config_path, out):
    config_path = Path(config_path).resolve()
    config = json.loads(config_path.read_text(encoding='utf-8'))
    job = load_job(config_path.parent / config['job'])
    registry = Registry()
    registry.validate(job)
    adapter = registry.adapters[job.adapter](job)
    wanted = set(config['product_ids'])
    if not wanted or any(not isinstance(p,str) or not p.isdigit() for p in wanted):
        raise ValueError('product_ids must contain nonempty numeric strings')
    if len(wanted) != len(config['product_ids']):
        raise ValueError('Duplicate product IDs')
    required=config['required_for_binding']
    if not required or not all(isinstance(k,str) and k for k in required):
        raise ValueError('required_for_binding must contain field names')
    reviews_path = config_path.parent / config['image_reviews']
    reviews = json.loads(reviews_path.read_text(encoding='utf-8'))
    snapshots = {}
    for name in config['source_runs']:
        root = (config_path.parent / name).resolve()
        products = json.loads((root/'products.json').read_text(encoding='utf-8'))
        captures = {c['evidence_id']:c for c in json.loads((root/'captures.json').read_text(encoding='utf-8'))}
        for product in products:
            if product['product_id'] not in wanted:
                continue
            ev = captures[product['evidence_id']]
            html = checked_path(root,ev['evidence_path'],ev['html_sha256'])
            response = checked_path(root,ev['responses_path'],ev['responses_sha256'])
            combined=hashlib.sha256((ev['html_sha256']+':'+ev['responses_sha256']).encode()).hexdigest()
            if combined!=ev['evidence_id']:
                raise ValueError('Evidence ID does not match content')
            page=CapturedPage(target=ev['target'],requested_url=ev['requested_url'],final_url=ev['final_url'],
                html=html.read_text(encoding='utf-8'),captured_at=ev['captured_at'],source=ev['source'],
                http_status=ev['http_status'],evidence_id=ev['evidence_id'],responses=json.loads(response.read_text(encoding='utf-8')))
            snapshot=adapter.parse(page)
            if snapshot.product_id != product['product_id'] or snapshot.product_id not in wanted:
                raise ValueError('Product index identity differs from evidence')
            previous=snapshots.get(snapshot.product_id)
            if previous is None or capture_time(page.captured_at) > capture_time(previous[0].evidence.captured_at):
                snapshots[snapshot.product_id]=(snapshot,{'run':str(root),'html':str(html),'responses':str(response),
                    'evidence_id':combined,'captured_at':page.captured_at,'source':page.source,
                    'original_capture':ev.get('diagnostics',{}).get('original_capture')})
    if wanted-set(snapshots):
        raise ValueError('Missing successful captures: '+str(sorted(wanted-set(snapshots))))
    cards=[]
    for product_id in config['product_ids']:
        snapshot,origin=snapshots[product_id]
        review=reviews.get(product_id,{})
        fields={key:evidence_field(snapshot.research_fields.get(key,{})) for key in config['fields']}
        dimensions=fields.get('product_dimensions',{})
        dimensions['normalized']=normalized_cm(dimensions.get('value'))
        count=fields.get('units_per_pack',{})
        if isinstance(count.get('value'),str) and re.fullmatch(r'[1-9]\d*',count['value']):
            count['raw_value']=count['value']
            count['value']=int(count['value'])
        for field, observation in review.get('fields',{}).items():
            evidence=[]
            for image in observation.get('images',[]):
                file=(reviews_path.parent/image['file']).resolve()
                if hashlib.sha256(file.read_bytes()).hexdigest()!=image['sha256']:
                    raise ValueError('Reviewed image changed: '+str(file))
                evidence.append({**image,'file':str(file)})
            if not evidence:
                raise ValueError('Visual field must reference retained image evidence')
            existing=fields.get(field)
            if existing and existing.get('value') is not None and existing['value']!=observation['value']:
                fields[field]={'value':None,'status':'not_verified','basis':'conflicting_text_and_image_review',
                               'evidence':[existing,observation]}
            else:
                fields[field]={'value':observation['value'],'status':'visual_observation','basis':'seller_image_review',
                               'scope':'product','evidence':evidence,'note':observation.get('note')}
                if existing and existing.get('value')==observation['value']:
                    fields[field]['supporting_text_evidence']=existing
        for field,limit in review.get('field_limits',{}).items():
            if field not in fields or not limit.get('note'):
                raise ValueError('Field limitation requires a known field and note')
            fields[field]['binding_sufficient']=False
            fields[field]['binding_limitation']=limit['note']
        missing=[field for field in required if fields.get(field,{}).get('value') is None
                 or fields[field].get('status') not in ('collected','visual_observation')
                 or fields[field].get('binding_sufficient') is False]
        if 'product_dimensions' in required and not normalized_cm(fields.get('product_dimensions',{}).get('value')):
            if 'product_dimensions' not in missing:missing.append('product_dimensions')
        if 'units_per_pack' in required:
            count=fields.get('units_per_pack',{}).get('value')
            if (type(count) is not int or count<=0) and 'units_per_pack' not in missing:missing.append('units_per_pack')
        card={'schema_version':'spec-card-v1','card_id':snapshot.shop_id+':'+snapshot.product_id,
              'platform':job.platform,'market':job.market.code,'product_id':snapshot.product_id,'shop_id':snapshot.shop_id,
              'title':snapshot.title,'url':snapshot.evidence.final_url,'origin':origin,'fields':fields,
              'variants':[{'sku_id':v.sku_id,'name':v.name,'attributes':v.attributes,'price':v.price,'currency':v.currency,
                           'stock_available':v.stock_available,'purchase_verified':v.purchase_verified} for v in snapshot.variants],
              'required_for_binding':config['required_for_binding'],'binding_blockers':missing,
              'ready_for_confirmed_supplier_binding':not missing,
              'ready_for_supplier_discovery':bool(fields.get('product_structure',{}).get('value')),
              'supplier_queries':review.get('supplier_queries',[]),'category_scope':review.get('category_scope','pending'),
              'warnings':review.get('warnings',[])+['Seller statements/images are not physical inspection',
                  'Product dimensions are not shipping-package dimensions','Images do not prove units per sale'],
              'supplier_binding':{'status':'not_started','offers':[],
                  'sku_applicability_verified':False,'matching_verified':False}}
        cards.append(card)
    out=Path(out).resolve();out.mkdir(parents=True,exist_ok=True)
    json_file(out/'cards.json',cards)
    json_file(out/'supplier_discovery_queue.json',[{'card_id':c['card_id'],'product_structure':c['fields'].get('product_structure'),
        'queries':c['supplier_queries'],'binding_blockers':c['binding_blockers'],'confirmed_binding_allowed':c['ready_for_confirmed_supplier_binding'],
        'status':'discovery_pending','offers':[]} for c in cards])
    rows=[{'card_id':c['card_id'],'title':c['title'],'product_structure':c['fields'].get('product_structure',{}).get('value'),
        **{key:c['fields'].get(key,{}).get('value') for key in config['fields']},
        'binding_blockers':c['binding_blockers'],'supplier_discovery_ready':c['ready_for_supplier_discovery'],
        'confirmed_binding_ready':c['ready_for_confirmed_supplier_binding'],'evidence_id':c['origin']['evidence_id']} for c in cards]
    csv_file(out/'cards.csv',rows,list(rows[0]) if rows else ['card_id'])
    index=['# 商品规格卡','', '以下为保留响应和商品图片中的证据，不代表实物检验。','']
    labels=config.get('field_labels',{})
    value_labels=config.get('value_labels',{})
    status_labels={'collected':'有卖家文字证据','visual_observation':'商品图片观察','not_returned':'未取得声明',
                   'not_verified':'待核实','not_parsed':'尚未解析'}
    for card in cards:
        lines=['# '+card['title'],'',f"- 商品：[{card['card_id']}]({card['url']})",
               '- 原始采集时间：'+card['origin']['captured_at'],'- 证据编号：'+card['origin']['evidence_id'],'',
               '| 字段 | 值 | 证据状态 |','|---|---|---|']
        for key,value in card['fields'].items():
            raw=value.get('value')
            text=(('是' if raw else '否') if isinstance(raw,bool) else value_labels.get(str(raw),str(raw))) if raw is not None else '未知'
            lines.append('| '+labels.get(key,key)+' | '+text.replace('|','\\|')+' | '+status_labels.get(value['status'],value['status'])+' |')
        lines+=['','## 字段依据','']
        for key,value in card['fields'].items():
            excerpts=[str(e['excerpt']) for e in value.get('evidence',[]) if isinstance(e,dict) and e.get('excerpt')]
            if excerpts:lines.append('- '+labels.get(key,key)+'：'+ '；'.join(dict.fromkeys(excerpts)))
            if value.get('binding_limitation'):lines.append('- '+labels.get(key,key)+' 限制：'+value['binding_limitation'])
        lines+=['','SKU 与产品声明的适用关系仍需逐项核验；图片里的整件外观不证明每个 SKU 的销售内容。']
        lines+=['','待补齐后才能确认绑定：'+('、'.join(labels.get(k,k) for k in card['binding_blockers']) or '无字段阻塞'),'',
                '## SKU','', '| SKU | 规格 | 标价 | 有货状态 |','|---|---|---|---|']
        for v in card['variants']:
            stock='有货' if v['stock_available'] is True else ('无货' if v['stock_available'] is False else '未知')
            name=str(v['name']).replace('|','\\|')
            lines.append(f"| {v['sku_id']} | {name} | {v['price']} {v['currency']} | {stock} |")
        lines+=['','## 局限','']+['- '+value_labels.get(note,note) for note in card['warnings']]
        gallery=reviews.get(card['product_id'],{}).get('gallery_file')
        if gallery:
            gallery=(reviews_path.parent/gallery).resolve()
            if not gallery.is_file():raise ValueError('Missing review gallery')
            lines+=['','## 商品图核对','',f"![商品图核对]({gallery.as_posix()})",'', '拼图仅供核对；原始单图路径和 SHA256 保存在 cards.json 的字段证据中。']
        file=out/(card['product_id']+'.md');file.write_text('\n'.join(lines)+'\n',encoding='utf-8')
        index.append(f"- [{card['card_id']}]({file.name})：{card['category_scope']}；待补："+'、'.join(labels.get(k,k) for k in card['binding_blockers']))
    (out/'README.md').write_text('\n'.join(index)+'\n',encoding='utf-8')
    json_file(out/'run.json',{'created_at':datetime.now(timezone.utc).isoformat(),'cards':len(cards),
        'source':'retained_evidence_reprocessing','fresh_product_capture':False,
        'confirmed_binding_ready':sum(c['ready_for_confirmed_supplier_binding'] for c in cards),
        'source_config_sha256':hashlib.sha256(config_path.read_bytes()).hexdigest(),
        'extraction_job_sha256':hashlib.sha256((config_path.parent/config['job']).read_bytes()).hexdigest(),
        'review_config_sha256':hashlib.sha256(reviews_path.read_bytes()).hexdigest()})
    return out,cards

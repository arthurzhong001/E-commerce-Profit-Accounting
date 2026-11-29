"""Project public product/supplier facts from scoped detail responses; omit buyer/contact state."""
import re
import json
from urllib.parse import urlsplit


def public_metadata(body):
    result={'supplier_names':[],'seller_member_ids':[],'attributes':[],'images':[]}
    stack=[(body,'$',0)];seen=set();visited=0
    while stack and visited<15000:
        value,path,depth=stack.pop();visited+=1
        if depth>15:continue
        if isinstance(value,dict):
            name=value.get('name')
            raw=value.get('value',value.get('values'))
            if isinstance(name,str) and re.search(r'材质|尺寸|规格|净重|重量|包装|产地|型号|货号|颜色|产品类别|品牌',name):
                if isinstance(raw,list):
                    raw=' / '.join(str(x.get('value',x.get('name',''))) if isinstance(x,dict) else str(x) for x in raw if isinstance(x,(str,int,float,dict)))
                if isinstance(raw,(str,int,float)):
                    item={'name':name,'value':str(raw),'path':path}
                    if item not in result['attributes']:result['attributes'].append(item)
            for key,v in value.items():
                field=path+'.'+str(key)
                if re.search(r'buyer|receiver|contact|cookie|token|password|session|account|receiveaddress',str(key),re.I):
                    continue
                if key in ('companyName','supplierName') and isinstance(v,str) and v.strip():
                    item={'value':v.strip(),'path':field}
                    if item not in result['supplier_names']:result['supplier_names'].append(item)
                if key in ('sellerMemberId','memberId') and isinstance(v,str) and v.startswith('b2b-'):
                    item={'value':v,'path':field}
                    if item not in result['seller_member_ids']:result['seller_member_ids'].append(item)
                if key in ('featureAttributes','productAttributes','attributes') and isinstance(v,list):
                    for i,attribute in enumerate(v[:150]):
                        if not isinstance(attribute,dict):continue
                        name=attribute.get('name');raw=attribute.get('value',attribute.get('values'))
                        if isinstance(raw,list):raw=' / '.join(str(x) for x in raw if isinstance(x,(str,int,float)))
                        if isinstance(name,str) and isinstance(raw,(str,int,float)):
                            item={'name':name,'value':str(raw),'path':field+'['+str(i)+']'}
                            if item not in result['attributes']:result['attributes'].append(item)
                if isinstance(v,(dict,list)):stack.append((v,field,depth+1))
                elif isinstance(v,str) and v.strip().startswith(('{','[')):
                    try:decoded=json.loads(v,parse_float=str)
                    except ValueError:decoded=None
                    if decoded is not None:stack.append((decoded,field+'.decoded',depth+1))
                elif isinstance(v,str) and 'alicdn.com' in v:
                    for url in re.findall(r'https?://[^\s"\'<>\\]+',v):
                        parsed=urlsplit(url)
                        if (parsed.hostname or '').endswith('.alicdn.com') and '/img/ibank/' in parsed.path:
                            safe='https://'+parsed.netloc+parsed.path
                            if safe not in seen:seen.add(safe);result['images'].append(safe)
        elif isinstance(value,list):
            for i,v in enumerate(value[:3000]):stack.append((v,path+'['+str(i)+']',depth+1))
    return result


def merge_metadata(records):
    names={entry['value'] for record in records for entry in record.get('supplier_names',[])}
    members={entry['value'] for record in records for entry in record.get('seller_member_ids',[])}
    attributes=[];images=[]
    for record in records:
        for item in record.get('attributes',[]):
            if item not in attributes:attributes.append(item)
        for item in record.get('images',[]):
            if item not in images:images.append(item)
    return {'supplier_name':next(iter(names)) if len(names)==1 else None,
            'supplier_name_candidates':sorted(names),'seller_member_id':next(iter(members)) if len(members)==1 else None,
            'attributes':attributes,'images':images,'source_scope':'normal responses of this product page'}

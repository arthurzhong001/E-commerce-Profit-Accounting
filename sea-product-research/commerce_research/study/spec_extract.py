"""Read explicit, SKU-scoped labels only; never assign product-wide sizes to variants."""
import re
from decimal import Decimal

LABELS={
 'width_mm':('宽','宽度','width','กว้าง','ความกว้าง'),
 'depth_mm':('深','深度','depth','ลึก','ความลึก'),
 'height_mm':('高','高度','height','สูง','ความสูง'),
 'layers':('层数','层','layers','number of tiers','จำนวนชั้น'),
 'material':('材质','material','วัสดุ'),
 'pack_quantity':('件数','套装件数','pack quantity','จำนวนชิ้น'),
 'installation':('安装方式','installation','วิธีติดตั้ง'),
 'adjustable':('是否可调','adjustable','ปรับได้'),
 'handle':('把手','handle','มือจับ'),
 'basket_structure':('篮筐结构','basket structure','โครงสร้างตะกร้า'),
}
ENUMS={
 'material':{'pp':'pp','聚丙烯':'pp','polypropylene':'pp','塑料':'plastic','plastic':'plastic','พลาสติก':'plastic',
             '不锈钢':'stainless_steel','stainless steel':'stainless_steel','สแตนเลส':'stainless_steel',
             '碳钢':'carbon_steel','carbon steel':'carbon_steel','iron':'iron','铁':'iron'},
 'installation':{'落地式':'free_standing','置地式':'free_standing','台面式':'free_standing','free standing':'free_standing',
                 'free-standing':'free_standing','วางบนพื้น':'free_standing','挂钩式':'hanging','hanging':'hanging'},
 'handle':{'有':'present','yes':'present','มี':'present','无':'absent','no':'absent','ไม่มี':'absent'},
 'adjustable':{'是':True,'yes':True,'true':True,'ได้':True,'否':False,'no':False,'false':False,'ไม่ได้':False},
 'basket_structure':{'网格':'mesh','mesh':'mesh','实底':'solid','solid':'solid'},
}

def parse_value(field,value):
    text=str(value).strip().casefold()
    if field.endswith('_mm'):
        m=re.fullmatch(r'(\d+(?:\.\d+)?)\s*(mm|cm|毫米|厘米|มม\.?|ซม\.?)',text)
        if not m:return None
        v=Decimal(m[1])*(10 if m[2] in ('cm','厘米','ซม','ซม.') else 1)
        return format(v.normalize(),'f') if v>0 else None
    if field in ('layers','pack_quantity'):
        m=re.fullmatch(r'(\d+)\s*(?:层|ชั้น|pcs?|件|ชิ้น)?',text)
        return int(m[1]) if m and int(m[1])>0 else None
    return ENUMS.get(field,{}).get(text)

def extract(variant,evidence_ref):
    attributes=variant.get('attributes',{})
    if not isinstance(attributes,dict):attributes={}
    values={};evidence={};conflicts=[]
    def put(field,raw,locator):
        value=parse_value(field,raw)
        if value is None:return
        if field in values and values[field]!=value:conflicts.append(field)
        values[field]=value;evidence.setdefault(field,[]).append({'ref':evidence_ref,'locator':locator,'raw':raw,'scope':'sku'})
    for label,raw in attributes.items():
        for field,aliases in LABELS.items():
            if str(label).strip().casefold() in aliases:put(field,raw,'attributes/'+str(label))
    # Named axes inside a SKU option are explicit; an unlabeled 30x40x50 is not.
    name=variant.get('name') or variant.get('specification') or ''
    if isinstance(name,str):
        for field in ('width_mm','depth_mm','height_mm'):
            pattern='(?:'+'|'.join(re.escape(x) for x in LABELS[field])+r')\s*[=:：]?\s*(\d+(?:\.\d+)?\s*(?:mm|cm|毫米|厘米|มม\.?|ซม\.?))'
            for m in re.finditer(pattern,name,re.I):put(field,m[1],'sku_option')
        for m in re.finditer(r'(?<!\d)(\d+)\s*(?:层|ชั้น|tiers?\b|layers?\b)',name,re.I):put('layers',m[1],'sku_option')
    for field in conflicts:values.pop(field,None)
    return {**values,'_evidence':evidence,'_conflicts':sorted(set(conflicts))}

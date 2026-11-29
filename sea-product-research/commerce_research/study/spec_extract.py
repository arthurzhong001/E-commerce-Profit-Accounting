"""Read explicit, SKU-scoped labels across SEA languages and general lightweight categories."""
import re
from decimal import Decimal

LABELS = {
    'width_mm': ('宽', '宽度', 'width', 'กว้าง', 'ความกว้าง', 'lebar', 'rộng', 'chiều rộng'),
    'depth_mm': ('深', '深度', '长', '长度', 'depth', 'length', 'ลึก', 'ความลึก', 'ยาว', 'panjang', 'dài', 'chiều dài'),
    'height_mm': ('高', '高度', '厚', '厚度', 'height', 'thickness', 'สูง', 'ความสูง', 'tinggi', 'cao', 'chiều cao'),
    'weight_g': ('重量', '净重', '毛重', '单重', 'weight', 'net weight', 'น้ำหนัก', 'berat', 'trọng lượng', 'khối lượng'),
    'capacity_ml': ('容量', '净含量', 'capacity', 'volume', 'ความจุ', 'ปริมาตร', 'kapasitas', 'isi', 'dung tích'),
    'power_w': ('功率', '额定功率', 'power', 'wattage', 'กำลังไฟ', 'daya', 'công suất'),
    'layers': ('层数', '层', 'layers', 'number of tiers', 'จำนวนชั้น', 'tingkat', 'tầng'),
    'material': ('材质', '面料', '外壳材质', 'material', 'วัสดุ', 'bahan', 'chất liệu'),
    'pack_quantity': ('件数', '套装件数', '数量', '包装数量', 'pack quantity', 'quantity', 'จำนวนชิ้น', 'jumlah', 'số lượng'),
    'installation': ('安装方式', '款式', 'installation', 'mounting', 'วิธีติดตั้ง'),
    'adjustable': ('是否可调', '可调节', 'adjustable', 'ปรับได้'),
    'handle': ('把手', '扶手', 'handle', 'มือจับ'),
    'basket_structure': ('篮筐结构', 'basket structure', 'โครงสร้างตะกร้า'),
}

ENUMS = {
    'material': {
        'pp': 'pp', '聚丙烯': 'pp', 'polypropylene': 'pp',
        'abs': 'abs', 'pc': 'pc', 'tpu': 'tpu', 'pet': 'pet', 'pvc': 'pvc',
        '硅胶': 'silicone', '食品级硅胶': 'silicone', 'silicone': 'silicone', 'ซิลิโคน': 'silicone', 'silikon': 'silicone',
        '塑料': 'plastic', 'plastic': 'plastic', 'พลาสติก': 'plastic', 'plastik': 'plastic', 'nhựa': 'plastic',
        '不锈钢': 'stainless_steel', '304不锈钢': 'stainless_steel', 'stainless steel': 'stainless_steel',
        'สแตนเลส': 'stainless_steel', 'inox': 'stainless_steel',
        '碳钢': 'carbon_steel', 'carbon steel': 'carbon_steel',
        '铝合金': 'aluminum_alloy', '铝': 'aluminum_alloy', 'aluminum': 'aluminum_alloy', 'aluminium': 'aluminum_alloy',
        'iron': 'iron', '铁': 'iron',
        '木': 'wood', '实木': 'wood', '竹': 'bamboo', 'wood': 'wood', 'bamboo': 'bamboo',
        '棉': 'cotton', '纯棉': 'cotton', 'cotton': 'cotton',
        '涤纶': 'polyester', '尼龙': 'nylon', 'polyester': 'polyester', 'nylon': 'nylon',
        '皮革': 'pu_leather', 'pu': 'pu_leather', 'pu皮': 'pu_leather',
    },
    'installation': {
        '落地式': 'free_standing', '置地式': 'free_standing', '台面式': 'free_standing',
        'free standing': 'free_standing', 'free-standing': 'free_standing', 'วางบนพื้น': 'free_standing',
        '挂钩式': 'hanging', '壁挂': 'wall_mount', '免打孔': 'adhesive_mount', 'hanging': 'hanging',
    },
    'handle': {'有': 'present', 'yes': 'present', 'มี': 'present', '无': 'absent', 'no': 'absent', 'ไม่มี': 'absent'},
    'adjustable': {'是': True, 'yes': True, 'true': True, 'ได้': True, '否': False, 'no': False, 'false': False, 'ไม่ได้': False},
    'basket_structure': {'网格': 'mesh', 'mesh': 'mesh', '实底': 'solid', 'solid': 'solid'},
}


def parse_value(field, value):
    text = str(value).strip().casefold()
    if field.endswith('_mm'):
        m = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(mm|cm|m|毫米|厘米|米|มม\.?|ซม\.?)', text)
        if not m:
            return None
        factor = 1000 if m[2] in ('m', '米') else 10 if m[2] in ('cm', '厘米', 'ซม', 'ซม.') else 1
        v = Decimal(m[1]) * factor
        return format(v.normalize(), 'f') if v > 0 else None
    if field == 'weight_g':
        m = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(g|kg|克|千克|公斤|กรัม|กก\.?)', text)
        if not m:
            return None
        factor = 1000 if m[2] in ('kg', '千克', '公斤', 'กก', 'กก.') else 1
        v = Decimal(m[1]) * factor
        return format(v.normalize(), 'f') if v > 0 else None
    if field == 'capacity_ml':
        m = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(ml|l|毫升|升|มล\.?|ลิตร)', text)
        if not m:
            return None
        factor = 1000 if m[2] in ('l', '升', 'ลิตร') else 1
        v = Decimal(m[1]) * factor
        return format(v.normalize(), 'f') if v > 0 else None
    if field == 'power_w':
        m = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(w|瓦)', text)
        if not m:
            return None
        v = Decimal(m[1])
        return format(v.normalize(), 'f') if v > 0 else None
    if field in ('layers', 'pack_quantity'):
        m = re.fullmatch(r'(\d+)\s*(?:层|ชั้น|pcs?|packs?|sets?|件|个|套|包|只|片|把|ชิ้น|bộ|cái)?', text)
        return int(m[1]) if m and int(m[1]) > 0 else None
    return ENUMS.get(field, {}).get(text)


def extract(variant, evidence_ref):
    attributes = variant.get('attributes', {})
    if not isinstance(attributes, dict):
        attributes = {}
    values = {}
    evidence = {}
    conflicts = []

    def put(field, raw, locator):
        value = parse_value(field, raw)
        if value is None:
            return
        if field in values and values[field] != value:
            conflicts.append(field)
        values[field] = value
        evidence.setdefault(field, []).append({'ref': evidence_ref, 'locator': locator, 'raw': raw, 'scope': 'sku'})

    for label, raw in attributes.items():
        for field, aliases in LABELS.items():
            if str(label).strip().casefold() in aliases:
                put(field, raw, 'attributes/' + str(label))
    name = variant.get('name') or variant.get('specification') or ''
    if isinstance(name, str):
        for field in ('width_mm', 'depth_mm', 'height_mm'):
            pattern = '(?:' + '|'.join(re.escape(x) for x in LABELS[field]) + r')\s*[=:：]?\s*(\d+(?:\.\d+)?\s*(?:mm|cm|毫米|厘米|มม\.?|ซม\.?))'
            for m in re.finditer(pattern, name, re.I):
                put(field, m[1], 'sku_option')
        for m in re.finditer(r'(?<!\d)(\d+(?:\.\d+)?\s*(?:g|kg|克|千克|公斤))\b', name, re.I):
            put('weight_g', m[1], 'sku_option')
        for m in re.finditer(r'(?<!\d)(\d+(?:\.\d+)?\s*(?:ml|毫升))\b', name, re.I):
            put('capacity_ml', m[1], 'sku_option')
        for m in re.finditer(r'(?<!\d)(\d+)\s*(?:pcs|pack|个装|件装|片装|只装|套装|ชิ้น)\b', name, re.I):
            put('pack_quantity', m[1], 'sku_option')
        for m in re.finditer(r'(?<!\d)(\d+)\s*(?:层|ชั้น|tiers?\b|layers?\b)', name, re.I):
            put('layers', m[1], 'sku_option')
    for field in conflicts:
        values.pop(field, None)
    return {**values, '_evidence': evidence, '_conflicts': sorted(set(conflicts))}

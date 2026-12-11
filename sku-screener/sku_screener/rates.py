"""Automated 2026 SEA cross-border logistics, tax, platform fee, risk detection, and profit engine."""

from __future__ import annotations

import json
import math
import re
import unicodedata
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, localcontext
from pathlib import Path
from typing import Any

from .paths import PROJECT_ROOT

DEFAULT_RATE_CARD_PATH = PROJECT_ROOT / 'configs' / 'sea_rate_cards_2026.json'
DIRECT_MAIL_MARKETS = ('TH', 'MY', 'VN', 'PH', 'SG')
PLATFORMS = ('tiktok', 'shopee')
PRICE_CONFIDENCE_VALUES = ('verified_variant', 'unverified_listing', 'unverified_range', 'simulated_target')
TRIAL_CASH_RESERVE_RATE = Decimal('0.25')


def _dec(value: Any, name: str = 'value') -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f'{name} 需要有效数值')
    d = Decimal(str(value).strip())
    if not d.is_finite():
        raise ValueError(f'{name} 需要有限数值')
    return d


def _fmt(value: Decimal, places: str = '0.01', rounding=ROUND_HALF_UP) -> str:
    return format(value.quantize(Decimal(places), rounding=rounding), 'f')


def calculate_trial_cash(goods_cny: Decimal, domestic_freight_cny: Decimal) -> tuple[Decimal, Decimal]:
    """Return the contingency and total first-batch cash, both in CNY."""
    cents = Decimal('0.01')
    subtotal = (
        goods_cny.quantize(cents, rounding=ROUND_HALF_UP)
        + domestic_freight_cny.quantize(cents, rounding=ROUND_HALF_UP)
    )
    reserve = (subtotal * TRIAL_CASH_RESERVE_RATE).quantize(cents, rounding=ROUND_HALF_UP)
    return reserve, subtotal + reserve


def _fmt_local(value: Decimal, currency: str) -> str:
    # VND and IDR typically use whole currency units in display.
    places = '1' if currency in ('VND', 'IDR') else '0.01'
    return format(value.quantize(Decimal(places), rounding=ROUND_HALF_UP), 'f')


CURRENCY_TOKEN_MAP: dict[str, str] = {
    'SGD': 'SGD', 'SG$': 'SGD', 'S$': 'SGD',
    'MYR': 'MYR', 'RM': 'MYR',
    'THB': 'THB', '฿': 'THB', 'บาท': 'THB',
    'PHP': 'PHP', '₱': 'PHP',
    'VND': 'VND', 'VNĐ': 'VND', '₫': 'VND', 'Đ': 'VND',
    'IDR': 'IDR', 'RP': 'IDR',
    'USD': 'USD', 'US$': 'USD',
    'CNY': 'CNY', 'RMB': 'CNY', '¥': 'CNY', '￥': 'CNY',
}
CURRENCY_PREFIX_RE = re.compile(
    r'(?i)(SGD|MYR|THB|PHP|VND|IDR|USD|CNY|RMB|SG\$|US\$|S\$|RM|Rp|VNĐ|บาท|[฿₱₫đ￥¥])'
)


def _parse_retail_price_input(
    raw_price: Decimal | float | str | None,
    explicit_confidence: str | None = None,
    expected_currency: str | None = None,
) -> tuple[Decimal | None, str, str | None]:
    """Parse single retail price or range string ('3.90-6.70') conservatively and validate currency."""
    if explicit_confidence == 'simulated_target':
        return None, 'simulated_target', None
    if raw_price is None or (isinstance(raw_price, str) and not raw_price.strip()):
        return None, 'simulated_target', None
    if isinstance(raw_price, (Decimal, int, float)) and not isinstance(raw_price, bool):
        val = _dec(raw_price, 'retail_price_local')
        if val <= 0:
            raise ValueError('retail_price_local 需要大于 0 的数值')
        conf = explicit_confidence if explicit_confidence in PRICE_CONFIDENCE_VALUES else 'verified_variant'
        return val, conf, None

    raw_text = str(raw_price).strip()
    if expected_currency:
        exp_cur = expected_currency.upper()
        for tok in CURRENCY_PREFIX_RE.findall(raw_text):
            mapped = CURRENCY_TOKEN_MAP.get(tok.upper()) or CURRENCY_TOKEN_MAP.get(tok)
            if mapped and mapped != exp_cur:
                raise ValueError(f'售价币种 ({mapped}) 与目标站点本币 ({exp_cur}) 不符：{raw_text}')
    cleaned = CURRENCY_PREFIX_RE.sub('', raw_text).replace(',', '').strip()
    range_m = re.match(r'^(\d+(?:\.\d+)?)\s*[-–—~～至]\s*(\d+(?:\.\d+)?)$', cleaned)
    if range_m:
        low_d = Decimal(range_m.group(1))
        high_d = Decimal(range_m.group(2))
        if low_d <= 0 or high_d <= 0:
            raise ValueError('retail_price_local 区间需要大于 0 的数值')
        chosen = min(low_d, high_d)
        return chosen, 'unverified_range', raw_text

    val = _dec(cleaned, 'retail_price_local')
    if val <= 0:
        raise ValueError('retail_price_local 需要大于 0 的数值')
    conf = explicit_confidence if explicit_confidence in PRICE_CONFIDENCE_VALUES else 'verified_variant'
    return val, conf, None


_AVIATION_RISK = re.compile(
    r'充电宝|移动电源|纯电池|打火机|压缩喷雾|酒精喷雾|香水|指甲油|'
    r'\b(?:power\s*bank|lithium\s+(?:ion\s+)?batter(?:y|ies)|cigarette lighter|aerosol|perfume|nail polish|'
    r'minyak wangi|bateri litium|bật lửa|pin lithium|nước hoa|sơn móng tay)\b|'
    r'พาวเวอร์แบง(?:ค์|ก์)|แบตเตอรี่ลิเธียม|ไฟแช็ก|สเปรย์อัดแก๊ส|น้ำหอม|ยาทาเล็บ'
)
_BATTERY_RISK = re.compile(
    r'充电|内置电池|带电池|电池供电|锂电|纽扣电池|电动|'
    r'\b(?:rechargeable|battery\s+(?:powered|operated)|built in battery|batter(?:y|ies)|'
    r'electric toothbrush|usb fan|bateri|boleh dicas|sikat gigi elektrik|sạc điện|chạy pin|bàn chải điện|baterya)\b|'
    r'แบตเตอรี่|ใช้ถ่าน|ชาร์จไฟ|แปรงสีฟันไฟฟ้า'
)
_LIQUID_RISK = re.compile(
    r'牙贴|液体|膏体|凝胶|精油|胶水|免钉胶(?!贴)|玻璃胶(?!枪)|喷雾|藤条香薰|无火香薰|洗发水|沐浴露|精华液|染发剂|'
    r'\b(?:liquid detergent|dishwashing liquid|scented oil|essential oil|shampoo|body wash|'
    r'liquid glue|super glue|uv gel|silicone sealant|cleaning spray|reed diffuser|hand sanitizer|toothpaste|hair dye|'
    r'cecair pencuci|syampu|minyak pati|'
    r'dầu gội|tinh dầu|nước giặt|kem đánh răng)\b|แชมพู|น้ำยาซักผ้า|เจลล้างมือ|น้ำมันหอมระเหย|ยาสีฟัน'
)
_MAGNETIC_RISK = re.compile(
    r'磁吸|强磁|磁力|带磁|\b(?:magnetic|magnets?|magnetik|bermagnet|nam châm|hít từ)\b|แม่เหล็ก'
)
_REGULATED_RISKS = (
    ('疑似仿牌', re.compile(r'仿牌|高仿|\b(?:counterfeit|knockoff|brand replica|1:1 replica|replica of (?:designer|luxury)|'
                          r'barangan tiruan|hàng nhái|hàng fake)\b|สินค้าเลียนแบบ|ของปลอม')),
    ('医疗器械或药品', re.compile(r'医疗器械|血压计|血糖仪|血氧仪|体温计|额温枪|医用口罩|验孕|处方药|膏药|'
                              r'\b(?:medical device|medical mask|blood pressure monitor|glucose meter|pulse oximeter|'
                              r'thermometers?|medicated patches?|pregnancy test|prescription medicine|alat perubatan|ubat|obat|gamot|'
                              r'thiết bị y tế|máy đo huyết áp|máy đo đường huyết|nhiệt kế|thuốc kê đơn|thuốc uống|miếng dán giảm đau)\b|'
                              r'เครื่องมือแพทย์|เครื่องวัดความดัน|เครื่องตรวจน้ำตาล|ชุดตรวจครรภ์|เครื่องวัดอุณหภูมิ|ยารักษาโรค|ยาแก้ปวด')),
    ('食品或保健品', re.compile(r'保健品|维生素|软糖|口服液|益生菌|零食|宠物粮|猫粮|狗粮|猫条|'
                           r'\b(?:snacks?|instant noodles|gummy supplements?|dietary supplements?|vitamins?|probiotics?|'
                           r'cat food|dog food|makanan ringan|makanan kucing|suplemen|thực phẩm chức năng|'
                           r'đồ ăn vặt|thức ăn cho mèo|pagkain ng aso)\b|อาหารเสริม|ขนมขบเคี้ยว|อาหารแมว')),
    ('带电或无线设备', re.compile(r'220v|插头|吹风机|卷发棒|直发器|电热|烧水壶|加湿器|蓝牙耳机|无线耳机|路由器|摄像头|冰箱|'
                             r'\b(?:hair dryer|humidifier|bluetooth earbuds|wireless headset|electric kettle|fridges?|refrigerators?|'
                             r'pengering rambut|máy sấy tóc|tai nghe bluetooth)\b|ไดร์เป่าผม|หูฟังบลูทูธ')),
    ('化妆品或个人护理品', re.compile(r'美白|牙贴|祛斑|祛痘|防晒霜|面膜|精华液|口红|眼影|染发剂|美瞳|隐形眼镜|'
                               r'洗面奶|面霜|乳液|护手霜|润唇膏|身体乳|'
                               r'\b(?:cosmetics?|skin\s*care|face (?:cream|wash|cleanser|serum)|hand cream|body lotion|lip balm|'
                               r'lipstick|eyeshadow|sunscreen|makeup foundation|gincu|pelindung matahari|krim (?:muka|pelembap)|'
                               r'penjagaan kulit|mỹ phẩm|son môi|kem chống nắng|kem dưỡng|sữa rửa mặt|pampahid sa balat|pangangalaga sa balat)\b|'
                               r'เครื่องสำอาง|ลิปสติก|ครีมกันแดด|ครีมบำรุง|โฟมล้างหน้า')),
    ('母婴入口用品', re.compile(r'奶瓶|奶嘴|咬胶|吸奶器|辅食|\b(?:baby feeding bottle|pacifier|breast pump|'
                           r'botol susu bayi|bình sữa em bé)\b|ขวดนมเด็ก|จุกนมหลอก')),
)
_NON_PRODUCT_TERMS = re.compile(
    r'无电|非电动|不带电|无磁|非磁性|不带磁|无需充电|不用充电|免充电|无需电池|不含电池|电池盒|电池收纳盒|电池保护套|'
    r'充电宝保护套|充电支架|充电线|电动牙刷替换头|电动牙刷刷头|蓝牙耳机保护套|摄像头支架|'
    r'凝胶(?:坐垫|座垫|鞋垫|靠垫)|空喷雾瓶|喷雾空瓶|喷雾分装瓶|空香水瓶|香水(?:空瓶|分装瓶|瓶分装用)|'
    r'洗发水(?:分装瓶|(?:瓶)?(?:壁挂架|挂架|置物架|支架))|猫粮(?:勺|铲|碗|收纳盒)|'
    r'吹风机(?:挂架|支架|收纳架)|路由器(?:收纳盒|支架)|插头(?:挂钩|收纳架)|隐形眼镜(?:收纳盒|盒)|冰箱(?:收纳盒|置物架)|'
    r'奶瓶(?:清洁刷|刷|架)|牙膏(?:挤压器|挤牙膏器)|化妆品收纳|口红收纳|食品级|食品袋|零食盒|'
    r'\b(?:non electric|non magnetic|battery free|(?:no|without) batter(?:y|ies)(?: required| included| needed)?|'
    r'batter(?:y|ies) not (?:required|included|needed)|battery (?:case|storage|holder|cover)|'
    r'(?:power\s*bank|bluetooth earbuds|hair dryer) (?:case|cover|holder|stand|pouch)|'
    r'(?:empty (?:cleaning )?spray|refillable spray) bottles?|(?:shampoo|body wash) (?:bottle )?(?:holders?|racks?)|'
    r'toothpaste (?:tube )?squeezers?|(?:cat|dog) food (?:bowls?|scoops?|storage bins?)|'
    r'gel (?:seat )?cushions?|(?:skincare|skin care) (?:organizers?|bags?)|(?:fridge|refrigerator) (?:organizers?|storage bins?)|'
    r'(?:baby (?:feeding )?|feeding )?bottle (?:cleaning )?brush(?:es)?|contact lens(?:es)? (?:cases?|holders?)|'
    r'router (?:storage )?(?:boxes|box|holders?|mounts?)|plug (?:hooks?|holders?)|'
    r'(?:medicine|pill) (?:boxes|box|organizers?|cases?)|kotak (?:ubat|obat)|lalagyan ng gamot|hộp đựng thuốc|'
    r'electric toothbrush (?:holder|replacement heads?)|'
    r'(?:empty|refillable) (?:glass )?perfume (?:bottles?|atomizers?)|perfume (?:bottles?|atomizers?) (?:empty|refillable)|'
    r'(?:snacks?|cosmetics?|makeup|lipstick) (?:grade|storage|organizer|container|bag|holder|box|case)|'
    r'cosmetics pouch|empty (?:lipstick |cosmetic )?tube|kotak bateri|botol (?:kosong minyak wangi|minyak wangi kosong)|'
    r'hộp đựng pin|lọ nước hoa rỗng)\b|กล่องใส่ถ่าน|ขวดน้ำหอมเปล่า|กล่องเก็บเครื่องสำอาง'
)
_SCREENING_CATEGORIES = {
    'food': '食品或保健品', 'beverage': '食品或保健品', 'supplements': '食品或保健品',
    'health supplements': '食品或保健品', 'cosmetics': '化妆品或个人护理品', 'medical': '医疗器械或药品',
    'medical devices': '医疗器械或药品', 'counterfeit': '疑似仿牌',
}


def detect_product_risks(
    product_name: str | None, category: str = 'general', *, has_battery: bool = False,
    is_liquid_or_paste: bool = False, is_magnetic: bool = False, regulated_category: str | None = None,
) -> dict[str, Any]:
    """Detect title and declared risks for the plain-goods sourcing policy."""
    text = unicodedata.normalize('NFKC', f'{product_name or ""} {category or ""}').casefold()
    # NFKC decomposes Thai sara am, which appears in local product terms.
    text = text.replace('\u0e4d\u0e32', '\u0e33')
    text = _NON_PRODUCT_TERMS.sub(' ', re.sub(r'[_‐‑–-]+', ' ', text))
    auto_battery = bool(_BATTERY_RISK.search(text))
    auto_liquid = bool(_LIQUID_RISK.search(text))
    auto_magnetic = bool(_MAGNETIC_RISK.search(text))
    auto_exothermic = bool(re.search(r'自发热|蒸汽眼罩|暖贴|暖宝宝|发热包|热敷贴|暖手宝|'
                                    r'\b(?:self heating|hand warmers?)\b|แผ่นให้ความร้อน', text))
    aviation_ban = bool(_AVIATION_RISK.search(text))
    commodity_trap = bool(re.search(r'抽纸|卷纸|垃圾袋|一次性口罩|棉签|洗脸巾|蒸汽眼罩|洗衣液|晾衣架', text))

    category_key = re.sub(r'[_-]+', ' ', str(category or '').strip().casefold())
    reg_cat = _SCREENING_CATEGORIES.get(category_key)
    if not reg_cat:
        reg_cat = next((label for label, pattern in _REGULATED_RISKS if pattern.search(text)), None)
    screening_block = (
        '航空禁限运高危品' if aviation_ban else
        regulated_category or reg_cat or
        ('带电商品' if has_battery or auto_battery else None) or
        ('液体或膏体' if is_liquid_or_paste or auto_liquid else None) or
        ('带磁商品' if is_magnetic or auto_magnetic else None) or
        ('自发热敏感品' if auto_exothermic else None)
    )

    extra_warnings: list[str] = []
    if auto_exothermic:
        extra_warnings.append('航空特货预警：暖手宝、蒸汽眼罩、暖贴等发热品需核查发热结构及运输渠道')
    if aviation_ban:
        extra_warnings.append('航空禁限运红线：纯电池/充电宝/压缩喷雾/高酒精香水属跨境空运禁限品，个人直邮极易退件扣货')
    if commodity_trap:
        extra_warnings.append('标品耗材海运垄断预警：此类低值抛重日用耗材通常由本土仓大卖整柜海运铺货，跨境空陆直邮单件运费占比过高，极难盈利')

    return {
        'auto_has_battery': auto_battery,
        'auto_is_liquid_or_paste': auto_liquid,
        'auto_is_magnetic': auto_magnetic,
        'auto_is_exothermic': auto_exothermic,
        'auto_regulated_category': reg_cat,
        'aviation_ban_risk': aviation_ban,
        'screening_block': screening_block,
        'commodity_trap': commodity_trap,
        'extra_warnings': extra_warnings,
    }


def load_rate_cards(path: Path | str | None = None) -> dict[str, Any]:
    target = Path(path) if path else DEFAULT_RATE_CARD_PATH
    data = json.loads(target.read_text(encoding='utf-8'))
    if data.get('schema_version') != 'sea-rate-cards-2026-v1':
        raise ValueError(f'无法识别费率配置文件：{target}')
    return data


def assess_parcel(
    weight_g: int | float | Decimal,
    dimensions_cm: list[float | int | Decimal] | tuple[float | int | Decimal, ...] | None = None,
    *,
    volumetric_divisor: int = 6000,
    has_battery: bool = False,
    is_liquid_or_paste: bool = False,
    is_magnetic: bool = False,
    is_exothermic: bool = False,
    fragile: bool = False,
    regulated_category: str | None = None,
    extra_warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Compute actual vs volumetric weight and lightweight cross-border suitability score."""
    actual_g = _dec(weight_g, 'weight_g')
    if actual_g <= 0:
        raise ValueError('weight_g 必须大于 0')
    volumetric_g = Decimal('0')
    dims_clean = None
    max_side_cm = Decimal('0')
    sum_sides_cm = Decimal('0')
    if dimensions_cm:
        if len(dimensions_cm) != 3:
            raise ValueError('dimensions_cm 需提供 [长, 宽, 高] 三个厘米数值')
        sides = [_dec(x, 'dimensions_cm') for x in dimensions_cm]
        if any(s <= 0 for s in sides):
            raise ValueError('dimensions_cm 长宽高必须大于 0')
        dims_clean = [format(s.normalize(), 'f') for s in sides]
        max_side_cm = max(sides)
        sum_sides_cm = sum(sides)
        volumetric_g = (sides[0] * sides[1] * sides[2] * Decimal('1000')) / Decimal(volumetric_divisor)

    chargeable_g = max(actual_g, volumetric_g)
    volumetric_ratio = (volumetric_g / actual_g) if volumetric_g > 0 else Decimal('1')
    is_special_goods = bool(has_battery or is_liquid_or_paste or is_magnetic or is_exothermic)

    warnings: list[str] = []
    score = 100
    if chargeable_g <= 300:
        pass
    elif chargeable_g <= 500:
        score -= 8
    elif chargeable_g <= 800:
        score -= 20
    elif chargeable_g <= 1500:
        score -= 40
        warnings.append(f'计费重 {int(chargeable_g.to_integral_value(ROUND_CEILING))}g 偏重，跨境空运/标准线运费占比高')
    else:
        score -= 65
        warnings.append(f'计费重 {int(chargeable_g.to_integral_value(ROUND_CEILING))}g 属重货/大件，直邮难敌海运整柜本土卖家')

    if volumetric_ratio >= Decimal('1.8'):
        score -= 30
        warnings.append(f'泡货陷阱：体积重({int(volumetric_g)}g)是实重({int(actual_g)}g)的 {_fmt(volumetric_ratio)} 倍，强烈建议淘汰或改折叠/真空包装')
    elif volumetric_ratio >= Decimal('1.35'):
        score -= 12
        warnings.append(f'轻泡货提示：按体积重 {int(volumetric_g)}g 计费（体积系数 {_fmt(volumetric_ratio)}x）')

    if max_side_cm > 45 or sum_sides_cm > 90:
        score -= 25
        warnings.append('包装尺寸接近或超过跨境小包标准限制（单边>45cm或三边和>90cm易加收超尺费）')

    if is_special_goods:
        score -= 15
        if not is_exothermic:
            warnings.append('含电/液体膏体/带磁属特货，需走特货渠道（跨境运费上浮约30%，且部分站点禁售纯电/喷雾）')
    if fragile:
        score -= 15
        warnings.append('易碎品跨境直邮破损仅退款率高，需加强气泡柱包装并提高售后准备金')
    if regulated_category:
        score -= 20
        warnings.append(f'强监管类目提示({regulated_category})：注意核查目标国准入备案/强制认证，新手小资金慎入')
    for w in (extra_warnings or []):
        if w not in warnings:
            warnings.append(w)
            score -= 10

    score = max(0, min(100, score))
    if chargeable_g <= 300 and volumetric_ratio < Decimal('1.4') and not is_special_goods and not regulated_category and score >= 85:
        grade, badge = 'A', '黄金轻小件'
    elif chargeable_g <= 800 and volumetric_ratio < Decimal('1.8') and score >= 65:
        grade, badge = 'B', '标准可售小件'
    elif chargeable_g <= 1500 and score >= 45:
        grade, badge = 'C', '偏重/特货谨慎件'
    else:
        grade, badge = 'D', '大件/泡货劝退'

    return {
        'actual_weight_g': _fmt(actual_g, '0.1'),
        'volumetric_weight_g': _fmt(volumetric_g, '0.1') if dims_clean else None,
        'chargeable_weight_g': int(chargeable_g.to_integral_value(rounding=ROUND_CEILING)),
        'volumetric_ratio': _fmt(volumetric_ratio, '0.01'),
        'dimensions_cm': dims_clean,
        'is_special_goods': is_special_goods,
        'regulated_category': regulated_category,
        'suitability_score': score,
        'grade': grade,
        'badge': badge,
        'warnings': warnings,
    }


def assess_order_parcel(
    weight_g: Any, dimensions_cm: Any, *, pieces_per_selling_unit: int, selling_units_per_order: int,
    **parcel_options: Any,
) -> dict[str, Any]:
    unit_weight_g = _dec(weight_g, 'weight_g') * pieces_per_selling_unit
    scaled_dims = None
    if dimensions_cm:
        sides = sorted(_dec(x, 'dimensions_cm') for x in dimensions_cm)
        scaled_dims = [sides[0] * pieces_per_selling_unit, *sides[1:]]
    parcel = assess_parcel(unit_weight_g, scaled_dims, **parcel_options)
    parcel['unit_chargeable_weight_g'] = parcel['chargeable_weight_g']
    parcel['selling_units_per_order'] = selling_units_per_order
    parcel['order_chargeable_weight_g'] = parcel['chargeable_weight_g'] * selling_units_per_order
    return parcel


def select_transit_warehouse(
    rate_cards: dict[str, Any],
    *,
    preferred_warehouse: str = 'auto',
    supplier_platform: str = '1688',
    supplier_province: str | None = None,
    batch_weight_kg: Decimal,
    explicit_batch_freight_cny: Decimal | None = None,
    explicit_freight_warehouse_id: str | None = None,
    explicit_freight_status: str | None = None,
    explicit_freight_quantity: int | None = None,
    required_pieces: int | None = None,
) -> dict[str, Any]:
    """Choose Yiwu vs Dongguan/Shenzhen warehouse and compute batch domestic shipping."""
    warehouses = rate_cards['warehouses']
    prov = (supplier_province or '').strip()
    if not prov and supplier_platform == 'yiwugo':
        prov = '浙江省'
    bound_wh = (explicit_freight_warehouse_id or '').strip().lower() or None
    status_in = (explicit_freight_status or 'estimated').strip().lower()

    effective_explicit = explicit_batch_freight_cny
    fallback_reason: str | None = None
    if effective_explicit is not None:
        if bound_wh is not None and bound_wh not in warehouses:
            effective_explicit = None
            fallback_reason = f'已录运费绑定的收货仓({bound_wh})无效，已切换为模型估算'
        elif status_in in ('confirmed', 'starting_from'):
            missing_qty = explicit_freight_quantity is None or int(explicit_freight_quantity) <= 0
            missing_wh = bound_wh is None
            if missing_qty or missing_wh:
                effective_explicit = None
                label = '已确认运费' if status_in == 'confirmed' else '页面起价'
                if missing_qty and missing_wh:
                    fallback_reason = f'{label}缺少适用件数和收货仓，已切换为模型估算'
                elif missing_qty:
                    fallback_reason = f'{label}缺少适用件数，已切换为模型估算'
                else:
                    fallback_reason = f'{label}缺少收货仓绑定，已切换为模型估算'
        if (
            effective_explicit is not None
            and explicit_freight_quantity is not None
            and required_pieces is not None
            and int(explicit_freight_quantity) != int(required_pieces)
        ):
            effective_explicit = None
            fallback_reason = f'已录运费仅对应 {int(explicit_freight_quantity)} 件，当前试水 {int(required_pieces)} 件，已切换为模型估算'

    def is_near(wh_key: str) -> bool:
        return bool(prov) and any(prov.startswith(p) or p.startswith(prov) for p in warehouses[wh_key]['near_provinces'])

    def estimate_for(wh_key: str) -> tuple[Decimal, str, str]:
        if effective_explicit is not None and (bound_wh is None or bound_wh == wh_key):
            return effective_explicit, 'explicit_supplier_quote', status_in
        near = is_near(wh_key)
        cfg = warehouses[wh_key]['domestic_express_cny']
        first = Decimal(cfg['near_first_kg' if near else 'far_first_kg'])
        step = Decimal(cfg['near_additional_kg' if near else 'far_additional_kg'])
        billable_kg = max(Decimal('1'), batch_weight_kg.to_integral_value(rounding=ROUND_CEILING))
        cost = first + max(Decimal('0'), billable_kg - Decimal('1')) * step
        return cost, ('regional_near_rate' if near else 'regional_standard_rate'), 'estimated'

    if preferred_warehouse in warehouses:
        chosen_key = preferred_warehouse
        freight, basis, freight_status = estimate_for(chosen_key)
        if fallback_reason is None and effective_explicit is not None and bound_wh is not None and bound_wh != chosen_key:
            fallback_reason = f'已录运费仅绑定 {bound_wh} 仓，当前使用 {chosen_key} 仓，已切换为模型估算'
    elif status_in == 'confirmed' and effective_explicit is not None and bound_wh is not None:
        chosen_key = bound_wh
        freight, basis, freight_status = estimate_for(chosen_key)
    else:
        candidates = []
        default_warehouse = 'yiwu' if supplier_platform == 'yiwugo' else 'dongguan'
        for key in ('yiwu', 'dongguan'):
            cost, basis, f_status = estimate_for(key)
            candidates.append((cost, not is_near(key), key != default_warehouse, key, basis, f_status))
        freight, _, _, chosen_key, basis, freight_status = min(candidates)
        if fallback_reason is None and effective_explicit is not None and bound_wh is not None and chosen_key != bound_wh:
            fallback_reason = f'已录运费仅绑定 {bound_wh} 仓，当前自动选用更优的 {chosen_key} 仓并按模型估算'

    wh_info = warehouses[chosen_key]
    return {
        'warehouse_id': chosen_key,
        'warehouse_name': wh_info['name'],
        'destination_region': f"{wh_info['province']}{wh_info['city']}{wh_info['district']}",
        'batch_domestic_freight_cny': freight,
        'freight_basis': basis,
        'freight_status': freight_status,
        'freight_fallback_reason': fallback_reason,
    }


def calculate_cross_border_shipping_cny(
    market_cfg: dict[str, Any],
    chargeable_weight_g: int,
    *,
    is_special_goods: bool = False,
    special_multiplier: Decimal = Decimal('1.30'),
) -> Decimal:
    """Compute seller cross-border shipping ('藏价') in CNY for one parcel."""
    ship = market_cfg['shipping_seller_cny']
    if chargeable_weight_g > ship['max_weight_g']:
        raise ValueError(f"包裹计费重 {chargeable_weight_g}g 超过跨境直邮上限 {ship['max_weight_g']}g")
    first_g = int(ship['first_weight_g'])
    step_g = int(ship['step_weight_g'])
    fee = Decimal(ship['first_fee_cny'])
    if chargeable_weight_g > first_g:
        steps = math.ceil((chargeable_weight_g - first_g) / step_g)
        fee += Decimal(steps) * Decimal(ship['step_fee_cny'])
    if is_special_goods:
        fee *= special_multiplier
    return fee


def _fmt_pct_rate(rate: Decimal) -> str:
    return _fmt(rate * Decimal('100'), '0.1').rstrip('0').rstrip('.') + '%'


def calculate_tax_local(
    market: str,
    market_cfg: dict[str, Any],
    sale_local: Decimal,
    *,
    category: str = 'general',
    rate_cards: dict[str, Any],
    seller_price_includes_tax: bool = False,
) -> tuple[Decimal, str]:
    """Calculate cross-border import tax / VAT / withholding deducted from seller revenue per selling unit."""
    rule = market_cfg['tax_rule']
    mode = rule['mode']
    currency = market_cfg['currency']
    if mode == 'cross_border_withheld':
        # Thailand 2026: import duty + 7% VAT withheld on cross-border parcels from 1 THB.
        duty_overrides = rate_cards.get('category_duty_overrides', {}).get(market, {})
        duty_rate = Decimal(duty_overrides.get(category, rule['default_import_duty_rate']))
        vat_rate = Decimal(rule['import_vat_rate'])
        factor = (Decimal('1') + duty_rate) * (Decimal('1') + vat_rate)
        tax = sale_local - (sale_local / factor)
        return tax, f"跨境清关代扣(关税{_fmt_pct_rate(duty_rate)}+VAT{_fmt_pct_rate(vat_rate)})"
    if mode == 'buyer_checkout_addon':
        # SG (9% OVR GST) & MY (10% LVG <= 500 MYR): Shopee/TikTok collect LVG/GST from buyer at checkout;
        # seller commission rates already include SST/GST, so pre-tax listing price is NOT deducted a second time.
        if 'lvg_rate' in rule:
            threshold = Decimal(rule['lvg_threshold_local'])
            addon_rate = Decimal(rule['lvg_rate'] if sale_local <= threshold else rule['high_value_tax_rate'])
            tax_name = f"{_fmt_pct_rate(addon_rate)} LVG低值税" if sale_local <= threshold else f"{_fmt_pct_rate(addon_rate)} 高值进口税"
        else:
            addon_rate = Decimal(rule.get('gst_rate', '0.09'))
            tax_name = f"{_fmt_pct_rate(addon_rate)} OVR GST"
        if seller_price_includes_tax:
            tax = sale_local - (sale_local / (Decimal('1') + addon_rate))
            return tax, f"按含税实付价还原扣除({tax_name})"
        buyer_total = sale_local * (Decimal('1') + addon_rate)
        return Decimal('0'), f"买家结账另付{tax_name}(卖家税前挂牌价不重复扣；买家结账约 {_fmt_local(buyer_total, currency)} {currency})"
    if mode == 'lvg_included_under_threshold':
        threshold = Decimal(rule['lvg_threshold_local'])
        rate = Decimal(rule['lvg_rate'] if sale_local <= threshold else rule['high_value_tax_rate'])
        tax = sale_local - (sale_local / (Decimal('1') + rate))
        label = f"LVG低值税{_fmt_pct_rate(rate)}" if sale_local <= threshold else f"高值进口税{_fmt_pct_rate(rate)}"
        return tax, label
    if mode == 'vat_and_withholding':
        vat = Decimal(rule['import_vat_rate'])
        pit = Decimal(rule.get('withholding_pit_rate', '0'))
        tax = sale_local * (vat + pit)
        return tax, f"VAT {_fmt_pct_rate(vat)}+代扣个税{_fmt_pct_rate(pit)}"
    if mode == 'de_minimis_threshold':
        threshold = Decimal(rule['de_minimis_local'])
        if sale_local <= threshold:
            wht = Decimal(rule.get('under_threshold_withholding_rate', '0'))
            return sale_local * wht, f"免进口关税(<={threshold} PHP)+预扣税{_fmt_pct_rate(wht)}"
        vat = Decimal(rule['over_threshold_vat_rate'])
        return sale_local - (sale_local / (Decimal('1') + vat)), f"超免税额VAT {_fmt_pct_rate(vat)}"
    if mode == 'gst_included':
        gst = Decimal(rule['gst_rate'])
        return sale_local - (sale_local / (Decimal('1') + gst)), '含9%进口GST还原'
    raise ValueError(f'Unknown tax mode: {mode}')


def calculate_platform_fee_local(
    platform_cfg: dict[str, Any],
    sale_local: Decimal,
    *,
    selling_units_per_order: int = 1,
    seller_stage: str = 'steady_state',
    custom_commission_rate: Decimal | None = None,
) -> tuple[Decimal, str]:
    """Calculate platform commission + tech fee + transaction fee + shipping program + fixed fee per selling unit."""
    if seller_stage not in ('steady_state', 'new_seller_waiver'):
        raise ValueError(f'Unknown seller_stage: {seller_stage}')
    if custom_commission_rate is not None:
        comm_rate = custom_commission_rate
    else:
        comm_rate = Decimal(platform_cfg['waiver_commission_rate' if seller_stage == 'new_seller_waiver' else 'commission_rate'])
    tx_rate = Decimal(platform_cfg['waiver_transaction_fee_rate' if seller_stage == 'new_seller_waiver' else 'transaction_fee_rate'])
    tech_rate = Decimal(platform_cfg.get('tech_or_service_fee_rate', '0'))
    total = sale_local * (comm_rate + tx_rate + tech_rate)

    parts = [f"佣金{_fmt(comm_rate*100)}%", f"手续费{_fmt(tx_rate*100)}%"]
    if tech_rate > 0:
        parts.append(f"技术/服务费{_fmt(tech_rate*100)}%")

    if 'shipping_program_rate' in platform_cfg:
        sp_rate = Decimal(platform_cfg['shipping_program_rate'])
        sp_fee = sale_local * sp_rate
        if 'shipping_program_cap_local' in platform_cfg:
            sp_fee = min(sp_fee, Decimal(platform_cfg['shipping_program_cap_local']))
        total += sp_fee
        parts.append(f"免运项目{_fmt(sp_rate*100)}%(封顶{platform_cfg['shipping_program_cap_local']})")

    fixed_order = Decimal(platform_cfg.get('fixed_fee_per_order_local', '0'))
    if fixed_order > 0:
        total += fixed_order / Decimal(selling_units_per_order)
        parts.append(f"固定费{_fmt(fixed_order)}/单")

    return total, ' + '.join(parts)


def evaluate_cross_border_case(
    *,
    market: str,
    platform: str,
    supplier_piece_price_cny: Decimal | float | str,
    weight_g: int | float | str,
    retail_price_local: Decimal | float | str | None = None,
    price_confidence: str | None = None,
    seller_price_includes_tax: bool = False,
    product_name: str | None = None,
    risk_context: str = '',
    dimensions_cm: list[float | int] | None = None,
    pieces_per_selling_unit: int = 1,
    selling_units_per_order: int = 1,
    batch_sets: int | None = None,
    moq_pieces: int = 1,
    supplier_platform: str = '1688',
    supplier_province: str | None = None,
    preferred_warehouse: str = 'auto',
    explicit_batch_freight_cny: Decimal | float | str | None = None,
    explicit_freight_warehouse_id: str | None = None,
    explicit_freight_status: str | None = None,
    explicit_freight_quantity: int | None = None,
    prep_and_pack_cny_per_order: Decimal | float | str | None = None,
    ad_and_affiliate_rate: Decimal | float | str | None = None,
    return_rate_override: Decimal | float | str | None = None,
    fx_per_cny_override: Decimal | float | str | None = None,
    category: str = 'general',
    has_battery: bool = False,
    is_liquid_or_paste: bool = False,
    is_magnetic: bool = False,
    fragile: bool = False,
    regulated_category: str | None = None,
    target_net_margin: Decimal | float | str = '0.10',
    min_profit_cny: Decimal | float | str = '3.00',
    max_trial_cash_cny: Decimal | float | str = '5000.00',
    rate_cards: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate full-chain cross-border profit, formula trace, & loss attribution for one (SKU, market, platform)."""
    cards = rate_cards or load_rate_cards()
    market = market.upper()
    platform = platform.lower()
    if market not in cards['markets']:
        raise ValueError(f'不支持的国家站点：{market}')
    market_cfg = cards['markets'][market]
    if not market_cfg.get('cross_border_direct_mail_supported', False):
        return {
            'market': market,
            'market_name': market_cfg['name_zh'],
            'platform': platform,
            'supported': False,
            'verdict': 'blocked_market',
            'verdict_label': '政策劝退(不做直邮)',
            'reason': market_cfg.get('restriction_reason', '该站点暂不支持小资金跨境直邮'),
        }
    if platform not in market_cfg['platforms']:
        raise ValueError(f'不支持的平台：{platform}')

    auto_risks = detect_product_risks(
        ' / '.join(filter(None, (product_name, risk_context))), category,
        has_battery=has_battery, is_liquid_or_paste=is_liquid_or_paste, is_magnetic=is_magnetic,
        regulated_category=regulated_category,
    )
    eff_battery = bool(has_battery or auto_risks['auto_has_battery'])
    eff_liquid = bool(is_liquid_or_paste or auto_risks['auto_is_liquid_or_paste'])
    eff_magnetic = bool(is_magnetic or auto_risks['auto_is_magnetic'])
    eff_exothermic = bool(auto_risks['auto_is_exothermic'])
    eff_regulated = regulated_category or auto_risks['auto_regulated_category']

    with localcontext() as ctx:
        ctx.prec = 38
        if pieces_per_selling_unit < 1 or selling_units_per_order < 1 or moq_pieces < 1:
            raise ValueError('每套件数、每单套数与起订量均须为正整数 (>= 1)')
        piece_price_cny = _dec(supplier_piece_price_cny, 'supplier_piece_price_cny')
        if piece_price_cny <= 0:
            raise ValueError('supplier_piece_price_cny 需要大于 0 的数值')
        parcel_unit = assess_order_parcel(
            weight_g, dimensions_cm,
            pieces_per_selling_unit=pieces_per_selling_unit,
            selling_units_per_order=selling_units_per_order,
            volumetric_divisor=int(cards['volumetric_divisor_cm3_per_kg']),
            has_battery=eff_battery,
            is_liquid_or_paste=eff_liquid,
            is_magnetic=eff_magnetic,
            is_exothermic=eff_exothermic,
            fragile=fragile,
            regulated_category=eff_regulated,
            extra_warnings=auto_risks['extra_warnings'],
        )
        parcel_unit['screening_block'] = auto_risks['screening_block']
        order_chargeable_g = parcel_unit['order_chargeable_weight_g']

        sets = batch_sets or int(cards['default_batch_sets'])
        required_pieces = max(sets * pieces_per_selling_unit, moq_pieces)
        actual_sets = required_pieces // pieces_per_selling_unit
        if actual_sets < 1:
            actual_sets = 1
            required_pieces = pieces_per_selling_unit
        leftover_pieces = required_pieces - actual_sets * pieces_per_selling_unit

        batch_weight_kg = (_dec(weight_g, 'weight_g') * Decimal(required_pieces)) / Decimal('1000')
        exp_freight = _dec(explicit_batch_freight_cny, 'explicit_batch_freight_cny') if explicit_batch_freight_cny is not None else None
        wh = select_transit_warehouse(
            cards,
            preferred_warehouse=preferred_warehouse,
            supplier_platform=supplier_platform,
            supplier_province=supplier_province,
            batch_weight_kg=batch_weight_kg,
            explicit_batch_freight_cny=exp_freight,
            explicit_freight_warehouse_id=explicit_freight_warehouse_id,
            explicit_freight_status=explicit_freight_status,
            explicit_freight_quantity=explicit_freight_quantity,
            required_pieces=required_pieces,
        )

        # Domestic costs per selling set (CNY):
        purchase_goods_cny = piece_price_cny * Decimal(required_pieces)
        goods_per_set_cny = purchase_goods_cny / Decimal(actual_sets)
        dom_freight_per_set_cny = wh['batch_domestic_freight_cny'] / Decimal(actual_sets)
        prep_per_order_cny = (
            _dec(prep_and_pack_cny_per_order, 'prep_and_pack_cny_per_order')
            if prep_and_pack_cny_per_order is not None
            else Decimal(cards['default_prep_and_pack_cny_per_order'])
        )
        prep_per_set_cny = prep_per_order_cny / Decimal(selling_units_per_order)
        landed_domestic_cny = goods_per_set_cny + dom_freight_per_set_cny + prep_per_set_cny

        # Cross-border shipping per selling set (CNY):
        ship_max_g = int(market_cfg['shipping_seller_cny']['max_weight_g'])
        if order_chargeable_g > ship_max_g:
            return {
                'market': market,
                'market_name': market_cfg['name_zh'],
                'platform': platform,
                'supported': False,
                'verdict': 'reject_overweight',
                'verdict_label': '淘汰(计费重超该国直邮上限)',
                'reason': f'包裹计费重 {order_chargeable_g}g 超过 {market} 跨境直邮上限 {ship_max_g}g',
            }
        special_mult = Decimal(cards['special_goods_shipping_multiplier'])
        order_cb_ship_cny = calculate_cross_border_shipping_cny(
            market_cfg,
            order_chargeable_g,
            is_special_goods=parcel_unit['is_special_goods'],
            special_multiplier=special_mult,
        )
        cb_ship_per_set_cny = order_cb_ship_cny / Decimal(selling_units_per_order)

        # Return / COD failure expected loss per completed/attempted unit (CNY):
        ret_rate = _dec(return_rate_override, 'return_rate') if return_rate_override is not None else Decimal(market_cfg['cod_and_return_rate'])
        if fragile:
            ret_rate += Decimal('0.03')
        unrecoverable_ratio = Decimal(market_cfg['unrecoverable_return_cost_ratio'])
        return_loss_cny = ret_rate * (landed_domestic_cny * unrecoverable_ratio + cb_ship_per_set_cny)

        hard_cost_cny = landed_domestic_cny + cb_ship_per_set_cny + return_loss_cny

        mid_fx = _dec(fx_per_cny_override, 'fx') if fx_per_cny_override is not None else Decimal(market_cfg['fx_per_cny_fallback'])
        haircut = Decimal(cards['fx_settlement_haircut'])
        effective_local_per_cny = mid_fx / (Decimal('1') - haircut)

        platform_cfg = market_cfg['platforms'][platform]
        ad_rate = (
            _dec(ad_and_affiliate_rate, 'ad_rate')
            if ad_and_affiliate_rate is not None
            else Decimal(cards['onboarding_summary'][platform]['default_ad_and_affiliate_rate'])
        )
        target_margin_dec = _dec(target_net_margin, 'target_net_margin')
        min_profit_cny_dec = _dec(min_profit_cny, 'min_profit_cny')
        max_trial_cash_dec = _dec(max_trial_cash_cny, 'max_trial_cash_cny')

        def eval_at_price(sale_local: Decimal, stage: str) -> dict[str, Any]:
            tax_local, tax_note = calculate_tax_local(
                market, market_cfg, sale_local,
                category=category, rate_cards=cards, seller_price_includes_tax=seller_price_includes_tax,
            )
            pf_local, pf_note = calculate_platform_fee_local(
                platform_cfg, sale_local, selling_units_per_order=selling_units_per_order, seller_stage=stage,
            )
            ad_local = sale_local * ad_rate
            net_payout_local = sale_local - tax_local - pf_local - ad_local
            net_payout_cny = (net_payout_local / mid_fx) * (Decimal('1') - haircut)
            fx_spread_loss_cny = (net_payout_local / mid_fx) * haircut if net_payout_local > 0 else Decimal('0')
            profit_cny = net_payout_cny - hard_cost_cny
            sale_cny_mid = sale_local / mid_fx
            margin = (profit_cny / sale_cny_mid) if sale_cny_mid > 0 else Decimal('0')
            roi = (profit_cny / landed_domestic_cny) if landed_domestic_cny > 0 else Decimal('0')

            payout_before_ad_cny = ((sale_local - tax_local - pf_local) / mid_fx) * (Decimal('1') - haircut)
            max_ad_cny_breakeven = payout_before_ad_cny - hard_cost_cny
            req_profit_cny = max(min_profit_cny_dec, sale_cny_mid * target_margin_dec)
            max_ad_cny_target = payout_before_ad_cny - hard_cost_cny - req_profit_cny
            breakeven_roas = (sale_cny_mid / max_ad_cny_breakeven) if max_ad_cny_breakeven > 0 else None

            return {
                'sale_local': sale_local,
                'sale_cny': sale_cny_mid,
                'tax_local': tax_local,
                'tax_cny': tax_local / mid_fx,
                'tax_note': tax_note,
                'platform_fee_local': pf_local,
                'platform_fee_cny': pf_local / mid_fx,
                'platform_fee_note': pf_note,
                'ad_local': ad_local,
                'ad_cny': ad_local / mid_fx,
                'net_payout_cny': net_payout_cny,
                'fx_spread_loss_cny': fx_spread_loss_cny,
                'profit_cny': profit_cny,
                'profit_local': profit_cny * effective_local_per_cny,
                'net_margin': margin,
                'unit_roi': roi,
                'meets_target': profit_cny >= req_profit_cny and profit_cny > 0,
                'profitable': profit_cny > 0,
                'max_cpa_order_cny': max_ad_cny_target * Decimal(selling_units_per_order),
                'max_cpa_order_local': max_ad_cny_target * effective_local_per_cny * Decimal(selling_units_per_order),
                'breakeven_ad_cny': max_ad_cny_breakeven,
                'breakeven_roas': breakeven_roas,
            }

        # Solve recommended minimum retail price (in local currency) hitting target_net_margin & min_profit_cny:
        low = Decimal('0.01')
        high = max(hard_cost_cny * effective_local_per_cny * Decimal('12'), Decimal('100'))
        while eval_at_price(high, 'steady_state')['profit_cny'] < max(min_profit_cny_dec, (high / mid_fx) * target_margin_dec):
            high *= Decimal('2')
            if high > Decimal('1e12'):
                break
        for _ in range(60):
            mid_p = (low + high) / Decimal('2')
            chk = eval_at_price(mid_p, 'steady_state')
            req = max(min_profit_cny_dec, chk['sale_cny'] * target_margin_dec)
            if chk['profit_cny'] >= req:
                high = mid_p
            else:
                low = mid_p
        currency = market_cfg['currency']
        step_quantum = Decimal('100') if currency == 'VND' else Decimal('1') if currency in ('THB', 'PHP', 'IDR') else Decimal('0.10')
        recommended_local = (high / step_quantum).to_integral_value(rounding=ROUND_CEILING) * step_quantum

        parsed_retail, resolved_confidence, range_raw = _parse_retail_price_input(
            retail_price_local, price_confidence, expected_currency=currency,
        )
        price_source = 'observed_market_price' if parsed_retail is not None else 'target_margin_simulated'
        evaluated_local = parsed_retail if parsed_retail is not None else recommended_local

        steady = eval_at_price(evaluated_local, 'steady_state')
        waiver = eval_at_price(evaluated_local, 'new_seller_waiver')

        # Solve max factory piece price (CNY) at evaluated_local in steady_state:
        req_cny = max(min_profit_cny_dec, steady['sale_cny'] * target_margin_dec)
        payout_after_ad_cny = ((evaluated_local - steady['tax_local'] - steady['platform_fee_local'] - steady['ad_local']) / mid_fx) * (Decimal('1') - haircut)
        fixed_nondom = cb_ship_per_set_cny * (Decimal('1') + ret_rate)
        dom_factor = Decimal('1') + ret_rate * unrecoverable_ratio
        max_landed_dom_cny = (payout_after_ad_cny - req_cny - fixed_nondom) / dom_factor
        max_goods_per_set_cny = max_landed_dom_cny - dom_freight_per_set_cny - prep_per_set_cny
        max_piece_price_cny = (max_goods_per_set_cny * Decimal(actual_sets)) / Decimal(required_pieces)

        trial_cash_reserve_cny, trial_inventory_cash_cny = calculate_trial_cash(
            purchase_goods_cny, wh['batch_domestic_freight_cny'],
        )
        markup_ratio = steady['sale_cny'] / goods_per_set_cny if goods_per_set_cny > 0 else Decimal('0')

        # Verdict with strict separation of verified_variant vs unverified_listing/range vs simulated_target
        if auto_risks['aviation_ban_risk']:
            verdict, verdict_label = 'reject_prohibited_shipping', '淘汰(航空禁限运高危品)'
        elif auto_risks['screening_block']:
            verdict, verdict_label = 'reject_sourcing_risk', f"淘汰({auto_risks['screening_block']})"
        elif parcel_unit['grade'] == 'D' and not steady['meets_target']:
            verdict, verdict_label = 'reject_bulky_or_loss', '淘汰(重泡货且亏损)'
        elif price_source == 'target_margin_simulated':
            verdict, verdict_label = 'price_simulation', f"建议定价 >= {_fmt_local(recommended_local, currency)} {currency}"
        elif resolved_confidence in ('unverified_range', 'unverified_listing'):
            basis_tag = '挂牌区间' if range_raw else '公开挂牌价'
            if steady['meets_target']:
                verdict, verdict_label = 'verify_variant_price', f'待核变体价(按{basis_tag}试算有空间，缺同规格实测价)'
            elif steady['profitable'] or waiver['meets_target']:
                verdict, verdict_label = 'thin_margin_negotiate', '薄利且变体未核(需核实同规格售价并压货价)'
            else:
                verdict, verdict_label = 'reject_unprofitable', f'淘汰(按{basis_tag}试算仍亏损)'
        elif steady['meets_target'] and parcel_unit['grade'] in ('A', 'B') and not eff_regulated:
            verdict, verdict_label = 'recommended_trial', '优先试卖(常态盈利+轻小件)'
        elif steady['meets_target']:
            verdict, verdict_label = 'conditional_trial', '可试卖(达标但需先核监管准入/特货渠道)'
        elif steady['profitable'] or waiver['meets_target']:
            verdict, verdict_label = 'thin_margin_negotiate', '薄利/仅免佣期达标(需压货价或提售价)'
        else:
            verdict, verdict_label = 'reject_unprofitable', '淘汰(扣除全费率后亏损)'

        # Explicit step-by-step formula trace (怎么计算的)
        ship_note = f"{order_chargeable_g}g{'×特货1.3倍' if parcel_unit['is_special_goods'] else ''}"
        formula_trace = {
            'step1_net_payout_cny': (
                f"售价 {_fmt_local(evaluated_local, currency)} {currency} (÷汇率{_fmt(mid_fx, '0.0001')} = ¥{_fmt(steady['sale_cny'])}) "
                f"− 税费 ¥{_fmt(steady['tax_cny'])} ({steady['tax_note']}) "
                f"− {platform}常态平台费 ¥{_fmt(steady['platform_fee_cny'])} ({steady['platform_fee_note']}) "
                f"− 广告达人预留 ¥{_fmt(steady['ad_cny'])} ({_fmt(ad_rate*100, '0.0')}%) "
                f"− 提现汇损 ¥{_fmt(steady['fx_spread_loss_cny'])} ({_fmt(haircut*100, '0.0')}%) "
                f"= 跨境回款净额 ¥{_fmt(steady['net_payout_cny'])}"
            ),
            'step2_hard_cost_cny': (
                f"拿货 ¥{_fmt(goods_per_set_cny)} (¥{_fmt(piece_price_cny)}×{pieces_per_selling_unit}件) "
                f"+ 国内快递摊销 ¥{_fmt(dom_freight_per_set_cny)} ({wh['warehouse_name']} ¥{_fmt(wh['batch_domestic_freight_cny'])}÷{actual_sets}套) "
                f"+ 代贴单包材 ¥{_fmt(prep_per_set_cny)} "
                f"+ 跨境直邮藏价 ¥{_fmt(cb_ship_per_set_cny)} ({ship_note}) "
                f"+ COD/退货损耗 ¥{_fmt(return_loss_cny)} (退货率{_fmt(ret_rate*100, '0.1')}%) "
                f"= 全链路硬成本 ¥{_fmt(hard_cost_cny)}"
            ),
            'step3_net_profit_cny': (
                f"常态净利 = ¥{_fmt(steady['net_payout_cny'])} − ¥{_fmt(hard_cost_cny)} = ¥{_fmt(steady['profit_cny'])} "
                f"(净利率 {_fmt(steady['net_margin']*100, '0.1')}%，免佣期净利 ¥{_fmt(waiver['profit_cny'])})；"
                f"达标需售 >= {_fmt_local(recommended_local, currency)} {currency} 或拿货单价 <= ¥{_fmt(max_piece_price_cny, rounding=ROUND_FLOOR)}"
            ),
        }

        # Explicit root-cause attribution (为什么没有利润 / 为什么暂缓备货)
        loss_reasons: list[str] = []
        sale_cny = steady['sale_cny']
        if price_source == 'target_margin_simulated':
            target_pct_txt = _fmt(target_margin_dec * Decimal('100'), '0.1').rstrip('0').rstrip('.')
            loss_reasons.append(
                f"缺海外同规格实测可购价：当前展示为按 {target_pct_txt}% 净利率倒推的达标售价 ({_fmt_local(recommended_local, currency)} {currency})，不能直接当盈利依据，需先核实该站是否有卖家在此价格以上持续出单"
            )
        elif resolved_confidence in ('unverified_range', 'unverified_listing'):
            if range_raw:
                loss_reasons.append(
                    f"海外挂牌价为未核实变体区间({range_raw})：多变体链接常以配件或小规格挂低价引流，需提取具体目标 SKU 价格"
                )
            else:
                loss_reasons.append(
                    f"海外公开挂牌价({_fmt_local(evaluated_local, currency)} {currency})尚未绑定具体目标变体：需确认该标价对应完整销售套及近期成交"
                )

        if price_source == 'observed_market_price' and not steady['meets_target']:
            gap_local = recommended_local - evaluated_local
            below_target_pct = (gap_local / recommended_local * Decimal('100')) if recommended_local > 0 else Decimal('0')
            hike_pct = (gap_local / evaluated_local * Decimal('100')) if evaluated_local > 0 else Decimal('0')
            loss_reasons.append(
                f"市场售价低于达标线：当前参照价 {_fmt_local(evaluated_local, currency)} {currency} 较达标线 {_fmt_local(recommended_local, currency)} {currency} 低 {_fmt(below_target_pct, '0.1')}%（需提价 +{_fmt(hike_pct, '0.1')}% 才达标）；"
                f"若不提价，工厂单价需从 ¥{_fmt(piece_price_cny)} 压至 ¥{_fmt(max_piece_price_cny, rounding=ROUND_FLOOR)}（负数代表白送货也无法覆盖运费与平台抽成）"
            )
            if markup_ratio < Decimal('3.8'):
                loss_reasons.append(
                    f"海内外溢价倍数偏低：海外售价折人民币(¥{_fmt(sale_cny)})仅为国内货值(¥{_fmt(goods_per_set_cny)})的 {_fmt(markup_ratio)}x（跨境直邮轻小件通常需 4x–7x 溢价）"
                )
            if sale_cny > 0:
                fulfill_share = (cb_ship_per_set_cny + prep_per_set_cny + dom_freight_per_set_cny) / sale_cny
                if fulfill_share >= Decimal('0.32'):
                    loss_reasons.append(
                        f"履约运费吃掉售价 {_fmt(fulfill_share*100, '0.1')}%：跨境藏价(¥{_fmt(cb_ship_per_set_cny)}) + 贴单包材(¥{_fmt(prep_per_set_cny)}) + 国内段(¥{_fmt(dom_freight_per_set_cny)}) 合计 ¥{_fmt(cb_ship_per_set_cny + prep_per_set_cny + dom_freight_per_set_cny)}（建议捆绑多件套卖或减轻克重）"
                    )
                fee_share = (steady['platform_fee_cny'] + steady['tax_cny'] + steady['ad_cny']) / sale_cny
                if fee_share >= Decimal('0.30'):
                    loss_reasons.append(
                        f"平台佣金+税费+获客吃掉售价 {_fmt(fee_share*100, '0.1')}%：平台费 ¥{_fmt(steady['platform_fee_cny'])} + 税费 ¥{_fmt(steady['tax_cny'])} + 广告达人 ¥{_fmt(steady['ad_cny'])}"
                    )

        if trial_inventory_cash_cny > max_trial_cash_dec:
            loss_reasons.append(
                f"起批资金门槛偏高：当前货源起订 {moq_pieces} 件，首批含缓冲需 ¥{_fmt(trial_inventory_cash_cny)}（超过上限 ¥{_fmt(max_trial_cash_dec)}，建议优先找 1–20 件低起订厂家）"
            )
        for w in parcel_unit['warnings']:
            if w not in loss_reasons:
                loss_reasons.append(w)

        return {
            'supported': True,
            'market': market,
            'market_name': market_cfg['name_zh'],
            'currency': currency,
            'platform': platform,
            'price_source': price_source,
            'price_confidence': resolved_confidence,
            'observed_price_range_raw': range_raw,
            'retail_price_local': _fmt_local(evaluated_local, currency),
            'retail_price_cny': _fmt(steady['sale_cny']),
            'recommended_min_price_local': _fmt_local(recommended_local, currency),
            'recommended_min_price_cny': _fmt(recommended_local / mid_fx),
            'markup_over_goods': _fmt(markup_ratio, '0.01'),
            'fx_mid_per_cny': _fmt(mid_fx, '0.0001'),
            'fx_settlement_haircut': _fmt(haircut, '0.0001'),
            'warehouse': {
                'id': wh['warehouse_id'],
                'name': wh['warehouse_name'],
                'region': wh['destination_region'],
                'batch_freight_cny': _fmt(wh['batch_domestic_freight_cny']),
                'basis': wh['freight_basis'],
                'freight_status': wh['freight_status'],
                'freight_fallback_reason': wh['freight_fallback_reason'],
            },
            'parcel': parcel_unit,
            'batch': {
                'purchase_pieces': required_pieces,
                'sellable_sets': actual_sets,
                'pieces_per_selling_unit': pieces_per_selling_unit,
                'leftover_pieces': leftover_pieces,
                'selling_units_per_order': selling_units_per_order,
                'purchase_goods_cny': _fmt(purchase_goods_cny),
                'batch_domestic_freight_cny': _fmt(wh['batch_domestic_freight_cny']),
                'trial_cash_reserve_rate': str(TRIAL_CASH_RESERVE_RATE),
                'trial_cash_reserve_cny': _fmt(trial_cash_reserve_cny),
                'trial_inventory_cash_cny': _fmt(trial_inventory_cash_cny),
            },
            'cost_breakdown_cny': {
                'goods_per_set_cny': _fmt(goods_per_set_cny),
                'domestic_freight_per_set_cny': _fmt(dom_freight_per_set_cny),
                'prep_and_pack_per_set_cny': _fmt(prep_per_set_cny),
                'landed_domestic_per_set_cny': _fmt(landed_domestic_cny),
                'cross_border_shipping_per_set_cny': _fmt(cb_ship_per_set_cny),
                'hard_cost_per_set_cny': _fmt(hard_cost_cny),
                'tax_per_set_cny': _fmt(steady['tax_cny']),
                'platform_fee_steady_cny': _fmt(steady['platform_fee_cny']),
                'platform_fee_waiver_cny': _fmt(waiver['platform_fee_cny']),
                'ad_and_affiliate_cny': _fmt(steady['ad_cny']),
                'return_and_cod_loss_cny': _fmt(return_loss_cny),
                'fx_spread_loss_cny': _fmt(steady['fx_spread_loss_cny']),
                'net_payout_steady_cny': _fmt(steady['net_payout_cny']),
            },
            'notes': {
                'tax': steady['tax_note'],
                'platform_steady': steady['platform_fee_note'],
                'waiver_policy': platform_cfg.get('waiver_note', ''),
                'market_hint': market_cfg['tax_rule']['note'],
            },
            'formula_trace': formula_trace,
            'loss_reasons': loss_reasons,
            'steady_state': {
                'profit_cny': _fmt(steady['profit_cny']),
                'profit_local': _fmt_local(steady['profit_local'], currency),
                'net_margin': _fmt(steady['net_margin'], '0.0001'),
                'net_margin_pct': _fmt(steady['net_margin'] * Decimal('100'), '0.1') + '%',
                'unit_roi_pct': _fmt(steady['unit_roi'] * Decimal('100'), '0.1') + '%',
                'meets_target': steady['meets_target'],
                'profitable': steady['profitable'],
                'max_cpa_order_cny': _fmt(steady['max_cpa_order_cny'], rounding=ROUND_FLOOR),
                'max_cpa_order_local': _fmt_local(steady['max_cpa_order_local'], currency),
                'breakeven_roas': _fmt(steady['breakeven_roas'], '0.01') if steady['breakeven_roas'] is not None else None,
            },
            'new_seller_waiver': {
                'profit_cny': _fmt(waiver['profit_cny']),
                'profit_local': _fmt_local(waiver['profit_local'], currency),
                'net_margin': _fmt(waiver['net_margin'], '0.0001'),
                'net_margin_pct': _fmt(waiver['net_margin'] * Decimal('100'), '0.1') + '%',
                'meets_target': waiver['meets_target'],
            },
            'limits': {
                'max_supplier_piece_price_cny': _fmt(max_piece_price_cny, rounding=ROUND_FLOOR),
                'target_net_margin_pct': _fmt(target_margin_dec * Decimal('100'), '0.1') + '%',
                'ad_budget_rate_pct': _fmt(ad_rate * Decimal('100'), '0.1') + '%',
                'return_rate_pct': _fmt(ret_rate * Decimal('100'), '0.1') + '%',
            },
            'verdict': verdict,
            'verdict_label': verdict_label,
        }

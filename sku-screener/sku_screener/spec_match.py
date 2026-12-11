"""Shared material, structure, and specification matching for overseas-to-domestic sourcing."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any

# Canonical material taxonomy: (key, zh_label, regex_pattern)
MATERIAL_GROUPS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        'copper',
        '全铜/黄铜',
        re.compile(
            r'全铜|纯铜|精铜|黄铜|紫铜|红铜|铜芯|铜质|铜制|铜合金|铜体|实心铜|'
            r'\b(?:solid\s+brass|brass|all[- ]?copper|pure\s+copper|copper)\b',
            re.I,
        ),
    ),
    (
        'stainless_steel',
        '不锈钢',
        re.compile(
            r'304不锈钢|316不锈钢|201不锈钢|不锈钢|'
            r'\b(?:stainless\s*steel|304\s*steel|inox)\b|สแตนเลส|สเตนเลส|keluli\s+tahan\s+karat',
            re.I,
        ),
    ),
    (
        'aluminum',
        '铝合金',
        re.compile(r'铝合金|太空铝|铝制|铝材|阳极氧化铝|\b(?:aluminum|aluminium)\b', re.I),
    ),
    (
        'zinc_alloy',
        '锌合金',
        re.compile(r'锌合金|\bzinc\s*alloy\b', re.I),
    ),
    (
        'carbon_steel',
        '碳钢',
        re.compile(r'碳钢|冷轧钢|烤漆钢|铁艺|铁质|铸铁|\b(?:carbon\s*steel|cast\s*iron)\b', re.I),
    ),
    (
        'silicone',
        '硅胶',
        re.compile(r'硅胶|矽胶|\bsilicone\b|\bsilicon\b(?!\s*carbide)|ซิลิโคน|silikon', re.I),
    ),
    (
        'rubber',
        '橡胶/TPR',
        re.compile(r'橡胶|丁腈|乳胶|胶塞|橡塑|\b(?:tpr|tpe|epdm|rubber|latex)\b', re.I),
    ),
    (
        'plastic',
        '塑料/ABS/PVC',
        re.compile(
            r'塑料|塑胶|亚克力|树脂|\b(?:abs|pvc|pp|pet|pc|ps|plastic|acrylic|resin)\b|'
            r'พลาสติก|nhựa|plastik',
            re.I,
        ),
    ),
    (
        'glass',
        '玻璃',
        re.compile(r'钢化玻璃|硼硅玻璃|玻璃|\b(?:tempered\s+glass|glass)\b', re.I),
    ),
    (
        'ceramic',
        '陶瓷',
        re.compile(r'陶瓷|瓷质|\b(?:ceramic|porcelain)\b', re.I),
    ),
    (
        'wood_bamboo',
        '木/竹',
        re.compile(r'实木|原木|木质|竹制|楠竹|\b(?:bamboo|wooden|wood)\b', re.I),
    ),
    (
        'fabric',
        '布艺/织物',
        re.compile(
            r'纯棉|涤纶|尼龙|牛津布|无纺布|帆布|超细纤维|微纤维|网布|'
            r'\b(?:cotton|polyester|nylon|canvas|microfib(?:er|re)|mesh\s*fabric)\b',
            re.I,
        ),
    ),
    (
        'foam',
        '海绵/EVA',
        re.compile(r'海绵|记忆棉|发泡|\b(?:eva|epe|foam|sponge)\b', re.I),
    ),
)

MATERIAL_LABELS: dict[str, str] = {key: label for key, label, _ in MATERIAL_GROUPS}
RIGID_MATERIALS: frozenset[str] = frozenset((
    'copper', 'stainless_steel', 'aluminum', 'zinc_alloy', 'carbon_steel', 'glass', 'ceramic',
))
METAL_MATERIALS: frozenset[str] = frozenset((
    'copper', 'stainless_steel', 'aluminum', 'zinc_alloy', 'carbon_steel',
))

# Strip color-only phrases so "古铜色" / "铜色" is never treated as copper material.
COLOR_ONLY_RE = re.compile(r'(?:古铜|红铜|青铜|黄铜|玫瑰铜|仿铜|铜|银|金属)色|bronze\s+color|copper\s+color', re.I)
PLATING_RE = re.compile(r'\b(?:brass|copper)[\s-]+plat(?:ed|ing)\b|\b(?:brass|copper)\s+finish\b|镀(?:黄铜|铜)', re.I)

# Strip incidental gasket/seal-ring phrases when a rigid/metal body material is also present.
INCIDENTAL_GASKET_RE = re.compile(
    r'(?:配|带|含|送|加|附)?(?:硅胶|橡胶|软胶)(?:密封圈|胶圈|垫圈|垫片|防滑垫|止水圈|护套|防水圈|防臭圈)|'
    r'\b(?:with\s+)?(?:silicone|rubber)[\s-]+(?:seal(?:[\s-]+rings?)?|gaskets?|o[\s-]*rings?|washers?)\b',
    re.I,
)

# Supplier name hints used only when a quote title/attributes omit explicit material.
SUPPLIER_MATERIAL_HINTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('rubber', re.compile(r'橡胶|橡塑|胶塞|密封件')),
    ('silicone', re.compile(r'硅胶|矽胶')),
    ('plastic', re.compile(r'塑胶|塑料|注塑')),
)

# Canonical structure / mechanism taxonomy: (key, zh_label, family_or_none, regex_pattern)
STRUCTURE_GROUPS: tuple[tuple[str, str, str | None, re.Pattern[str]], ...] = (
    (
        'popup',
        '弹跳/按压',
        'drain_mechanism',
        re.compile(r'弹跳|按压|弹簧芯|一键按压|\b(?:pop[- ]?up|push[- ]?type|bounce|spring[- ]?core)\b', re.I),
    ),
    (
        'gravity_flap',
        '重力翻板',
        'drain_mechanism',
        re.compile(r'重力|翻板|翘板|自闭|\b(?:gravity|flap)\b', re.I),
    ),
    (
        'magnetic',
        '磁吸/磁悬浮',
        'drain_mechanism',
        re.compile(r'磁悬浮|磁吸|强磁|\bmagnetic\b', re.I),
    ),
    (
        'water_seal',
        '深水封/U型',
        'drain_mechanism',
        re.compile(r'深水封|水封|u型水封|\bwater\s*seal\b', re.I),
    ),
    (
        'silicone_sleeve',
        '直排胶套/鸭嘴',
        'drain_mechanism',
        re.compile(r'鸭嘴|胶塞|变径套|v型硅胶|直排防臭套|软胶套', re.I),
    ),
    (
        'adhesive',
        '免打孔/自粘',
        'mounting',
        re.compile(r'免打孔|自粘|背胶|无痕贴|\b(?:self[- ]?adhesive|no[- ]?drill)\b', re.I),
    ),
    (
        'suction',
        '吸盘',
        'mounting',
        re.compile(r'吸盘|\bsuction\s*cup\b', re.I),
    ),
    (
        'clamp',
        '夹式',
        'mounting',
        re.compile(r'夹持|桌夹|夹式|\bclamp\b', re.I),
    ),
    (
        'foldable',
        '折叠',
        None,
        re.compile(r'可折叠|折叠|\b(?:foldable|folding)\b', re.I),
    ),
)

STRUCTURE_LABELS: dict[str, str] = {key: label for key, label, _, _ in STRUCTURE_GROUPS}
STRUCTURE_FAMILY: dict[str, str | None] = {key: family for key, _, family, _ in STRUCTURE_GROUPS}

SIZE_RE = re.compile(
    r'(?<![0-9A-Za-z.])\d+(?:\.\d+)?(?:\s*[-~～x×*]\s*\d+(?:\.\d+)?){0,2}\s*'
    r'(?:mm|cm|ml|l|g|kg|inch(?:es)?|in(?![\s-]*(?:\d|(?:stock|sg|my|ph|th|vn|id|(?:a[\s-]+)?'
    r'(?:packs?|box(?:es)?|sets?|bags?|bundles?|pairs?|pcs?|pieces?|units?|kits?))\b)))(?![A-Za-z])',
    re.I,
)

_SIZE_UNIT_SCALE: dict[str, tuple[str, float]] = {
    'mm': ('length', 1.0),
    'cm': ('length', 10.0),
    'in': ('length', 25.4),
    'inch': ('length', 25.4),
    'inches': ('length', 25.4),
    'g': ('weight', 1.0),
    'kg': ('weight', 1000.0),
    'ml': ('volume', 1.0),
    'l': ('volume', 1000.0),
}


def _parse_size_token(token: str) -> tuple[str, str, list[float]] | None:
    m = re.fullmatch(
        r'(\d+(?:\.\d+)?(?:[-~～x×*]\d+(?:\.\d+)?){0,2})(mm|cm|ml|l|g|kg|inch(?:es)?|in)',
        token.strip().lower(),
    )
    if not m:
        return None
    body, unit = m.group(1), m.group(2)
    family, scale = _SIZE_UNIT_SCALE[unit]
    if any(sep in body for sep in ('-', '~', '～')):
        nums = [float(x) * scale for x in re.split(r'[-~～]', body) if x]
        return (family, 'range', sorted(nums))
    if any(sep in body for sep in ('x', '×', '*')):
        nums = [float(x) * scale for x in re.split(r'[x×*]', body) if x]
        return (family, 'dims', sorted(nums))
    return (family, 'scalar', [float(body) * scale])


def _size_pair_compatible(
    t: tuple[str, str, list[float]],
    q: tuple[str, str, list[float]],
) -> bool:
    if t[0] != q[0]:
        return False
    _, t_kind, t_vals = t
    _, q_kind, q_vals = q

    def close(a: float, b: float) -> bool:
        return abs(a - b) <= max(1.0, max(a, b) * 0.10)

    if t_kind == 'scalar' and q_kind == 'scalar':
        return close(t_vals[0], q_vals[0])
    if t_kind == 'range' and q_kind == 'scalar':
        return (t_vals[0] - 1.0) <= q_vals[0] <= (t_vals[-1] + 1.0)
    if t_kind == 'scalar' and q_kind == 'range':
        return (q_vals[0] - 1.0) <= t_vals[0] <= (q_vals[-1] + 1.0)
    if t_kind == 'range' and q_kind == 'range':
        return not (q_vals[-1] < t_vals[0] - 1.0 or t_vals[-1] < q_vals[0] - 1.0)
    if t_kind == 'dims' and q_kind == 'dims':
        if len(t_vals) == len(q_vals):
            return all(close(a, b) for a, b in zip(t_vals, q_vals))
        return any(close(a, b) for a in t_vals for b in q_vals)
    if t_kind == 'dims' and q_kind == 'scalar':
        return any(close(a, q_vals[0]) for a in t_vals)
    if t_kind == 'scalar' and q_kind == 'dims':
        return any(close(t_vals[0], b) for b in q_vals)
    return False


def _norm_text(value: Any) -> str:
    if value is None:
        return ''
    return ' '.join(unicodedata.normalize('NFKC', str(value)).split())


def _extract_materials(text: str) -> list[str]:
    cleaned = PLATING_RE.sub(' ', COLOR_ONLY_RE.sub(' ', text))
    found: list[str] = [key for key, _, pat in MATERIAL_GROUPS if pat.search(cleaned)]
    if any(m in RIGID_MATERIALS for m in found):
        stripped = INCIDENTAL_GASKET_RE.sub(' ', cleaned)
        found = [key for key, _, pat in MATERIAL_GROUPS if pat.search(stripped)]
    return found


def _extract_structures(text: str) -> list[str]:
    return [key for key, _, _, pat in STRUCTURE_GROUPS if pat.search(text)]


def _extract_sizes(text: str) -> list[str]:
    sizes: list[str] = []
    for m in SIZE_RE.finditer(text):
        token = re.sub(r'\s+', '', m.group(0)).lower()
        if token not in sizes:
            sizes.append(token)
        if len(sizes) >= 6:
            break
    return sizes


def extract_spec_profile(text: str) -> dict[str, Any]:
    norm = _norm_text(text)
    materials = _extract_materials(norm)
    structures = _extract_structures(norm)
    sizes = _extract_sizes(norm)
    return {
        'materials': materials,
        'material_labels': [MATERIAL_LABELS[m] for m in materials],
        'structures': structures,
        'structure_labels': [STRUCTURE_LABELS[s] for s in structures],
        'sizes': sizes,
    }


def _row_get(obj: Mapping[str, Any] | Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    try:
        return obj[key]
    except (KeyError, IndexError, TypeError):
        return default


def build_sku_spec_profile(
    sku: Mapping[str, Any] | Any,
    listings: Sequence[Mapping[str, Any] | Any] = (),
    keyword: str = '',
) -> dict[str, Any]:
    """Build target spec profile. Explicit sku spec_* fields take precedence over text inference."""
    explicit_material = _norm_text(_row_get(sku, 'spec_material'))
    explicit_structure = _norm_text(_row_get(sku, 'spec_structure'))
    explicit_size = _norm_text(_row_get(sku, 'spec_size'))

    # Infer from title, listing titles, and optional explicit sourcing keyword (never from freeform notes).
    text_parts = [
        _norm_text(_row_get(sku, 'name_zh')),
        _norm_text(_row_get(sku, 'name_en')),
    ]
    for item in listings or ():
        title = _norm_text(_row_get(item, 'title'))
        if title:
            text_parts.append(title)
    if keyword:
        text_parts.append(_norm_text(keyword))
    inferred = extract_spec_profile(' '.join(p for p in text_parts if p))

    if explicit_material:
        exp_m = _extract_materials(explicit_material)
        materials = exp_m if exp_m else inferred['materials']
        material_labels = [MATERIAL_LABELS[m] for m in exp_m] if exp_m else [explicit_material]
    else:
        materials = inferred['materials']
        material_labels = inferred['material_labels']

    if explicit_structure:
        exp_s = _extract_structures(explicit_structure)
        structures = exp_s if exp_s else inferred['structures']
        structure_labels = [STRUCTURE_LABELS[s] for s in exp_s] if exp_s else [explicit_structure]
    else:
        structures = inferred['structures']
        structure_labels = inferred['structure_labels']

    if explicit_size:
        exp_sz = _extract_sizes(explicit_size)
        sizes = exp_sz if exp_sz else [explicit_size]
    else:
        sizes = inferred['sizes']

    return {
        'materials': materials,
        'material_labels': material_labels,
        'structures': structures,
        'structure_labels': structure_labels,
        'sizes': sizes,
        'explicit_material': explicit_material or None,
        'explicit_structure': explicit_structure or None,
        'explicit_size': explicit_size or None,
    }


def _attrs_to_text(quote_attrs: Mapping[str, Any] | None) -> str:
    if not isinstance(quote_attrs, Mapping):
        return ''
    parts: list[str] = []
    for k, v in quote_attrs.items():
        ks = _norm_text(k)
        vs = _norm_text(v)
        if ks and vs:
            parts.append(f'{ks}:{vs}')
        elif vs:
            parts.append(vs)
    return ' '.join(parts)


def parse_quote_metadata(quote: Mapping[str, Any] | Any) -> dict[str, Any]:
    """Extract quote title, variant, keyword, attributes, and combined searchable text safely."""
    raw_str = _row_get(quote, 'raw_json')
    raw: dict[str, Any] = {}
    if isinstance(raw_str, str) and raw_str.strip():
        try:
            parsed = json.loads(raw_str)
            if isinstance(parsed, dict):
                raw = parsed
        except ValueError:
            raw = {}
    elif isinstance(raw_str, Mapping):
        raw = dict(raw_str)

    title = _norm_text(raw.get('title'))
    variant = _norm_text(raw.get('variant') or raw.get('variant_label'))
    keyword = _norm_text(raw.get('keyword'))
    attrs = raw.get('attributes') if isinstance(raw.get('attributes'), dict) else None
    notes = _norm_text(_row_get(quote, 'notes'))
    supplier = _norm_text(_row_get(quote, 'supplier_name'))

    # Combine title + variant + attributes + notes (avoid using keyword alone as quote proof if title exists)
    text_pieces = [p for p in (title, variant, _attrs_to_text(attrs), notes) if p]
    return {
        'title': title or None,
        'variant': variant or None,
        'keyword': keyword or None,
        'attributes': attrs,
        'supplier': supplier,
        'text': ' '.join(text_pieces),
    }


def evaluate_quote_match(
    target: Mapping[str, Any],
    quote_text: str,
    *,
    quote_attrs: Mapping[str, Any] | None = None,
    quote_supplier: str = '',
) -> dict[str, Any]:
    """Compare a domestic quote against target SKU spec profile."""
    target_materials: list[str] = list(target.get('materials') or [])
    target_structures: list[str] = list(target.get('structures') or [])
    target_sizes: list[str] = list(target.get('sizes') or [])
    explicit_structure = _norm_text(target.get('explicit_structure'))
    explicit_size = _norm_text(target.get('explicit_size'))
    target_material_labels: list[str] = list(
        target.get('material_labels') or [MATERIAL_LABELS.get(m, m) for m in target_materials]
    )
    target_structure_labels: list[str] = list(
        target.get('structure_labels') or [STRUCTURE_LABELS.get(s, s) for s in target_structures]
    )

    combined = ' '.join(p for p in (_norm_text(quote_text), _attrs_to_text(quote_attrs)) if p)
    q_profile = extract_spec_profile(combined)
    q_materials: list[str] = q_profile['materials']
    q_structures: list[str] = q_profile['structures']
    q_sizes: list[str] = q_profile['sizes']

    reasons: list[str] = []
    has_mismatch = False
    has_unverified = False
    has_match = False

    # 1. Material evaluation
    if target_materials:
        if q_materials:
            if set(target_materials) & set(q_materials):
                has_match = True
            else:
                has_mismatch = True
                reasons.append(
                    f"材质不一致：目标为{'/'.join(target_material_labels)}，"
                    f"货源为{'/'.join(q_profile['material_labels'])}"
                )
        else:
            supplier_norm = _norm_text(quote_supplier)
            supplier_hint = next(
                (mat for mat, pat in SUPPLIER_MATERIAL_HINTS if pat.search(supplier_norm)),
                None,
            )
            if supplier_hint and supplier_hint not in target_materials and any(
                m in METAL_MATERIALS for m in target_materials
            ):
                has_mismatch = True
                q_materials = [supplier_hint]
                q_profile['material_labels'] = [MATERIAL_LABELS[supplier_hint]]
                reasons.append(
                    f"材质疑似冲突：目标为{'/'.join(target_material_labels)}，"
                    f"供应商「{supplier_norm}」主营偏向{MATERIAL_LABELS[supplier_hint]}"
                )
            else:
                has_unverified = True
                reasons.append(f"货源标题/属性未标明材质（目标：{'/'.join(target_material_labels)}）")
    else:
        has_unverified = True

    # 2. Structure / mechanism evaluation
    if target_structures:
        if q_structures:
            if set(target_structures) & set(q_structures):
                has_match = True
            else:
                # Conflict only when both belong to the same mutually exclusive family
                target_families = {STRUCTURE_FAMILY.get(s) for s in target_structures if STRUCTURE_FAMILY.get(s)}
                conflicting = [
                    s for s in q_structures
                    if STRUCTURE_FAMILY.get(s) and STRUCTURE_FAMILY.get(s) in target_families
                ]
                if conflicting:
                    has_mismatch = True
                    reasons.append(
                        f"结构/款式不一致：目标为{'/'.join(target_structure_labels)}，"
                        f"货源为{'/'.join(STRUCTURE_LABELS[s] for s in conflicting)}"
                    )
                else:
                    has_unverified = True
                    reasons.append(f"货源未明确标明结构（目标：{'/'.join(target_structure_labels)}）")
        else:
            has_unverified = True
            reasons.append(f"货源未标明结构/款式（目标：{'/'.join(target_structure_labels)}）")
    elif explicit_structure:
        has_unverified = True
        reasons.append(f"目标结构/配件（{explicit_structure}）无法仅靠材质自动确认，需人工核图确认同款")

    # 3. Dimension / size evaluation
    if target_sizes or explicit_size:
        parsed_t = [p for p in (_parse_size_token(s) for s in target_sizes) if p is not None]
        parsed_q = [p for p in (_parse_size_token(s) for s in q_sizes) if p is not None]
        if parsed_t:
            t_families = {p[0] for p in parsed_t}
            size_conflict = False
            size_missing = False
            for fam in sorted(t_families):
                t_fam = [p for p in parsed_t if p[0] == fam]
                q_fam = [p for p in parsed_q if p[0] == fam]
                if not q_fam:
                    size_missing = True
                elif not any(_size_pair_compatible(tp, qp) for tp in t_fam for qp in q_fam):
                    size_conflict = True
            if size_conflict:
                has_mismatch = True
                reasons.append(
                    f"尺寸规格不一致：目标为 {'/'.join(target_sizes)}，货源为 {'/'.join(q_sizes)}"
                )
            elif size_missing:
                has_unverified = True
                reasons.append(f"货源未标明关键尺寸（目标：{'/'.join(target_sizes)}）")
        elif explicit_size:
            if explicit_size.lower() not in combined.lower():
                has_unverified = True
                reasons.append(f"货源未标明关键规格（目标：{explicit_size}）")

    if has_mismatch:
        status = 'mismatch'
    elif (target_materials or target_structures) and has_match and not has_unverified:
        status = 'matched'
    else:
        status = 'unverified'
        if not target_materials and not target_structures and not reasons:
            reasons.append('海外商品尚未确认材质/结构，请对照原商品图核实同款')

    return {
        'status': status,
        'reasons': reasons,
        'quote_materials': q_materials,
        'quote_material_labels': q_profile['material_labels'],
        'quote_structures': q_structures,
        'quote_structure_labels': q_profile['structure_labels'],
        'quote_sizes': q_sizes,
        'target_materials': target_materials,
        'target_material_labels': target_material_labels,
        'target_structures': target_structures,
        'target_structure_labels': target_structure_labels,
        'target_sizes': target_sizes,
    }

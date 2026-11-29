"""Automated 2026 SEA cross-border logistics, tax, platform fee, and profit engine."""

from __future__ import annotations

import json
import math
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, localcontext
from pathlib import Path
from typing import Any

from .study.data_paths import PROJECT_ROOT

DEFAULT_RATE_CARD_PATH = PROJECT_ROOT / 'configs' / 'sea_rate_cards_2026.json'
DIRECT_MAIL_MARKETS = ('TH', 'MY', 'VN', 'PH', 'SG')
PLATFORMS = ('tiktok', 'shopee')


def _dec(value: Any, name: str = 'value') -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f'{name} 需要有效数值')
    d = Decimal(str(value).strip())
    if not d.is_finite():
        raise ValueError(f'{name} 需要有限数值')
    return d


def _fmt(value: Decimal, places: str = '0.01', rounding=ROUND_HALF_UP) -> str:
    return format(value.quantize(Decimal(places), rounding=rounding), 'f')


def _fmt_local(value: Decimal, currency: str) -> str:
    # VND and IDR typically use whole currency units in display.
    places = '1' if currency in ('VND', 'IDR') else '0.01'
    return format(value.quantize(Decimal(places), rounding=ROUND_HALF_UP), 'f')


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
    fragile: bool = False,
    regulated_category: str | None = None,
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
    is_special_goods = bool(has_battery or is_liquid_or_paste or is_magnetic)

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
        warnings.append('含电/液体膏体/带磁属特货，需走特货渠道（跨境运费上浮约30%，且部分站点禁售纯电/喷雾）')
    if fragile:
        score -= 15
        warnings.append('易碎品跨境直邮破损仅退款率高，需加强气泡柱包装并提高售后准备金')
    if regulated_category:
        score -= 20
        warnings.append(f'强监管类目提示({regulated_category})：注意核查目标国 FDA/TISI/SIRIM/PS 强制认证，新手小资金慎入')

    score = max(0, min(100, score))
    if chargeable_g <= 300 and volumetric_ratio < Decimal('1.4') and not is_special_goods and score >= 85:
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
        'suitability_score': score,
        'grade': grade,
        'badge': badge,
        'warnings': warnings,
    }


def select_transit_warehouse(
    rate_cards: dict[str, Any],
    *,
    preferred_warehouse: str = 'auto',
    supplier_platform: str = '1688',
    supplier_province: str | None = None,
    batch_weight_kg: Decimal,
    explicit_batch_freight_cny: Decimal | None = None,
) -> dict[str, Any]:
    """Choose Yiwu vs Dongguan/Shenzhen warehouse and compute batch domestic shipping."""
    warehouses = rate_cards['warehouses']
    prov = (supplier_province or '').strip()
    if not prov and supplier_platform == 'yiwugo':
        prov = '浙江省'

    def estimate_for(wh_key: str) -> tuple[Decimal, str]:
        wh = warehouses[wh_key]
        if explicit_batch_freight_cny is not None:
            return explicit_batch_freight_cny, 'explicit_supplier_quote'
        near = any(prov.startswith(p) or p.startswith(prov) for p in wh['near_provinces']) if prov else (wh_key == 'yiwu' and supplier_platform == 'yiwugo')
        cfg = wh['domestic_express_cny']
        first = Decimal(cfg['near_first_kg' if near else 'far_first_kg'])
        step = Decimal(cfg['near_additional_kg' if near else 'far_additional_kg'])
        billable_kg = max(Decimal('1'), batch_weight_kg.to_integral_value(rounding=ROUND_CEILING))
        cost = first + max(Decimal('0'), billable_kg - Decimal('1')) * step
        return cost, ('regional_near_rate' if near else 'regional_standard_rate')

    if preferred_warehouse in warehouses:
        chosen_key = preferred_warehouse
        freight, basis = estimate_for(chosen_key)
    else:
        candidates = []
        for key in ('yiwu', 'dongguan'):
            cost, basis = estimate_for(key)
            # Tie-breaker: Yiwugo defaults to Yiwu; otherwise Dongguan/Shenzhen for general 1688 unless East China.
            tie = 0 if (key == 'yiwu' and supplier_platform == 'yiwugo') else (1 if key == 'yiwu' else 0)
            candidates.append((cost, tie, key, basis))
        candidates.sort()
        freight, _, chosen_key, basis = candidates[0]

    wh_info = warehouses[chosen_key]
    return {
        'warehouse_id': chosen_key,
        'warehouse_name': wh_info['name'],
        'destination_region': f"{wh_info['province']}{wh_info['city']}{wh_info['district']}",
        'batch_domestic_freight_cny': freight,
        'freight_basis': basis,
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


def calculate_tax_local(
    market: str,
    market_cfg: dict[str, Any],
    sale_local: Decimal,
    *,
    category: str = 'general',
    rate_cards: dict[str, Any],
) -> tuple[Decimal, str]:
    """Calculate cross-border import tax / VAT / withholding per selling unit in local currency."""
    rule = market_cfg['tax_rule']
    mode = rule['mode']
    if mode == 'cross_border_withheld':
        # Thailand 2026: import duty + 7% VAT withheld on cross-border parcels from 1 THB.
        duty_overrides = rate_cards.get('category_duty_overrides', {}).get(market, {})
        duty_rate = Decimal(duty_overrides.get(category, rule['default_import_duty_rate']))
        vat_rate = Decimal(rule['import_vat_rate'])
        # Inclusive retail price decomposition: Retail = Net * (1 + duty) * (1 + vat)
        factor = (Decimal('1') + duty_rate) * (Decimal('1') + vat_rate)
        tax = sale_local - (sale_local / factor)
        return tax, f"含税还原(关税{int(duty_rate*100)}%+VAT{int(vat_rate*100)}%)"
    if mode == 'lvg_included_under_threshold':
        threshold = Decimal(rule['lvg_threshold_local'])
        rate = Decimal(rule['lvg_rate'] if sale_local <= threshold else rule['high_value_tax_rate'])
        tax = sale_local - (sale_local / (Decimal('1') + rate))
        label = f"LVG低值税{int(rate*100)}%" if sale_local <= threshold else f"高值进口税{int(rate*100)}%"
        return tax, label
    if mode == 'vat_and_withholding':
        vat = Decimal(rule['import_vat_rate'])
        pit = Decimal(rule.get('withholding_pit_rate', '0'))
        tax = sale_local * (vat + pit)
        return tax, f"VAT {int(vat*100)}%+代扣个税{int(pit*100)}%"
    if mode == 'de_minimis_threshold':
        threshold = Decimal(rule['de_minimis_local'])
        if sale_local <= threshold:
            wht = Decimal(rule.get('under_threshold_withholding_rate', '0'))
            return sale_local * wht, f"免进口关税(<={threshold} PHP)+预扣税{_fmt(wht*100, '0.1')}%"
        vat = Decimal(rule['over_threshold_vat_rate'])
        return sale_local - (sale_local / (Decimal('1') + vat)), f"超免税额VAT {int(vat*100)}%"
    if mode == 'gst_included':
        gst = Decimal(rule['gst_rate'])
        return sale_local - (sale_local / (Decimal('1') + gst)), f"含9%进口GST还原"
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
    dimensions_cm: list[float | int] | None = None,
    pieces_per_selling_unit: int = 1,
    selling_units_per_order: int = 1,
    batch_sets: int | None = None,
    moq_pieces: int = 1,
    supplier_platform: str = '1688',
    supplier_province: str | None = None,
    preferred_warehouse: str = 'auto',
    explicit_batch_freight_cny: Decimal | float | str | None = None,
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
    target_net_margin: Decimal | float | str = '0.18',
    min_profit_cny: Decimal | float | str = '3.00',
    rate_cards: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate full-chain cross-border profit & solve target price for one (SKU, market, platform) pair."""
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

    with localcontext() as ctx:
        ctx.prec = 38
        piece_price_cny = _dec(supplier_piece_price_cny, 'supplier_piece_price_cny')
        unit_Weight_g = _dec(weight_g, 'weight_g') * Decimal(pieces_per_selling_unit)
        scaled_dims = None
        if dimensions_cm:
            # Stack smallest dimension when multiple pieces form one selling set.
            sides = sorted(_dec(x, 'dimensions_cm') for x in dimensions_cm)
            scaled_dims = [sides[0] * Decimal(pieces_per_selling_unit), sides[1], sides[2]]

        parcel_unit = assess_parcel(
            unit_Weight_g,
            scaled_dims,
            volumetric_divisor=int(cards['volumetric_divisor_cm3_per_kg']),
            has_battery=has_battery,
            is_liquid_or_paste=is_liquid_or_paste,
            is_magnetic=is_magnetic,
            fragile=fragile,
            regulated_category=regulated_category,
        )
        # Order parcel weight scales by selling_units_per_order.
        order_chargeable_g = parcel_unit['chargeable_weight_g'] * selling_units_per_order

        sets = batch_sets or int(cards['default_batch_sets'])
        required_pieces = max(sets * pieces_per_selling_unit, moq_pieces)
        actual_sets = required_pieces // pieces_per_selling_unit
        if actual_sets < 1:
            actual_sets = 1
            required_pieces = pieces_per_selling_unit
        leftover_pieces = required_pieces - actual_sets * pieces_per_selling_unit

        batch_weight_kg = (unit_Weight_g * Decimal(required_pieces)) / Decimal('1000')
        exp_freight = _dec(explicit_batch_freight_cny, 'explicit_batch_freight_cny') if explicit_batch_freight_cny is not None else None
        wh = select_transit_warehouse(
            cards,
            preferred_warehouse=preferred_warehouse,
            supplier_platform=supplier_platform,
            supplier_province=supplier_province,
            batch_weight_kg=batch_weight_kg,
            explicit_batch_freight_cny=exp_freight,
        )

        # Domestic costs per selling set (CNY):
        goods_per_set_cny = (piece_price_cny * Decimal(required_pieces)) / Decimal(actual_sets)
        dom_freight_per_set_cny = wh['batch_domestic_freight_cny'] / Decimal(actual_sets)
        prep_per_order_cny = (
            _dec(prep_and_pack_cny_per_order, 'prep_and_pack_cny_per_order')
            if prep_and_pack_cny_per_order is not None
            else Decimal(cards['default_prep_and_pack_cny_per_order'])
        )
        prep_per_set_cny = prep_per_order_cny / Decimal(selling_units_per_order)
        landed_domestic_cny = goods_per_set_cny + dom_freight_per_set_cny + prep_per_set_cny

        # Cross-border shipping per selling set (CNY):
        order_cb_ship_cny = calculate_cross_border_shipping_cny(
            market_cfg,
            order_chargeable_g,
            is_special_goods=parcel_unit['is_special_goods'],
            special_multiplier=Decimal(cards['special_goods_shipping_multiplier']),
        )
        cb_ship_per_set_cny = order_cb_ship_cny / Decimal(selling_units_per_order)

        # Return / COD failure expected loss per completed/attempted unit (CNY):
        ret_rate = _dec(return_rate_override, 'return_rate') if return_rate_override is not None else Decimal(market_cfg['cod_and_return_rate'])
        if fragile:
            ret_rate += Decimal('0.03')
        unrecoverable_ratio = Decimal(market_cfg['unrecoverable_return_cost_ratio'])
        return_loss_cny = ret_rate * (landed_domestic_cny * unrecoverable_ratio + cb_ship_per_set_cny)

        hard_cost_cny = landed_domestic_cny + cb_ship_per_set_cny + return_loss_cny

        # FX: mid-rate & effective payout rate after withdrawal spread haircut.
        mid_fx = _dec(fx_per_cny_override, 'fx') if fx_per_cny_override is not None else Decimal(market_cfg['fx_per_cny_fallback'])
        haircut = Decimal(cards['fx_settlement_haircut'])
        # When converting local payout back to CNY, seller receives (1 - haircut) CNY per mid-rate unit,
        # which is equivalent to needing mid_fx / (1 - haircut) local units per 1 CNY of cost.
        effective_local_per_cny = mid_fx / (Decimal('1') - haircut)

        platform_cfg = market_cfg['platforms'][platform]
        ad_rate = (
            _dec(ad_and_affiliate_rate, 'ad_rate')
            if ad_and_affiliate_rate is not None
            else Decimal(cards['onboarding_summary'][platform]['default_ad_and_affiliate_rate'])
        )
        target_margin_dec = _dec(target_net_margin, 'target_net_margin')
        min_profit_cny_dec = _dec(min_profit_cny, 'min_profit_cny')

        def eval_at_price(sale_local: Decimal, stage: str) -> dict[str, Any]:
            tax_local, tax_note = calculate_tax_local(market, market_cfg, sale_local, category=category, rate_cards=cards)
            pf_local, pf_note = calculate_platform_fee_local(
                platform_cfg, sale_local, selling_units_per_order=selling_units_per_order, seller_stage=stage,
            )
            ad_local = sale_local * ad_rate
            net_payout_local = sale_local - tax_local - pf_local - ad_local
            # Convert local net payout (before CNY-denominated supply & shipping costs) to settled CNY:
            net_payout_cny = (net_payout_local / mid_fx) * (Decimal('1') - haircut)
            fx_spread_loss_cny = (net_payout_local / mid_fx) * haircut if net_payout_local > 0 else Decimal('0')
            profit_cny = net_payout_cny - hard_cost_cny
            sale_cny_mid = sale_local / mid_fx
            margin = (profit_cny / sale_cny_mid) if sale_cny_mid > 0 else Decimal('0')
            roi = (profit_cny / landed_domestic_cny) if landed_domestic_cny > 0 else Decimal('0')

            # Profit before ads (to compute Max CPA and Breakeven ROAS):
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

        # Binary search recommended minimum retail price (in local currency) that hits target_net_margin & min_profit_cny in steady_state:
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

        price_source = 'observed_market_price' if retail_price_local is not None else 'target_margin_simulated'
        evaluated_local = _dec(retail_price_local, 'retail_price_local') if retail_price_local is not None else recommended_local

        steady = eval_at_price(evaluated_local, 'steady_state')
        waiver = eval_at_price(evaluated_local, 'new_seller_waiver')

        # Solve max factory piece price (CNY) at evaluated_local in steady_state:
        req_cny = max(min_profit_cny_dec, steady['sale_cny'] * target_margin_dec)
        payout_after_ad_cny = ((evaluated_local - steady['tax_local'] - steady['platform_fee_local'] - steady['ad_local']) / mid_fx) * (Decimal('1') - haircut)
        # hard_cost_cny = (goods + dom_freight + prep) * (1 + ret_rate * unrecoverable_ratio) + cb_ship * (1 + ret_rate)
        fixed_nondom = cb_ship_per_set_cny * (Decimal('1') + ret_rate)
        dom_factor = Decimal('1') + ret_rate * unrecoverable_ratio
        max_landed_dom_cny = (payout_after_ad_cny - req_cny - fixed_nondom) / dom_factor
        max_goods_per_set_cny = max_landed_dom_cny - dom_freight_per_set_cny - prep_per_set_cny
        max_piece_price_cny = (max_goods_per_set_cny * Decimal(actual_sets)) / Decimal(required_pieces)

        trial_inventory_cash_cny = piece_price_cny * Decimal(required_pieces) + wh['batch_domestic_freight_cny']

        if parcel_unit['grade'] == 'D' and not steady['meets_target']:
            verdict, verdict_label = 'reject_bulky_or_loss', '淘汰(重泡货且亏损)'
        elif price_source == 'target_margin_simulated':
            verdict, verdict_label = 'price_simulation', f"建议定价 >= {_fmt_local(recommended_local, currency)} {currency}"
        elif steady['meets_target'] and parcel_unit['grade'] in ('A', 'B'):
            verdict, verdict_label = 'recommended_trial', '优先试卖(常态盈利+轻小件)'
        elif steady['meets_target']:
            verdict, verdict_label = 'conditional_trial', '可试卖(达标但留意物流/监管警告)'
        elif steady['profitable'] or waiver['meets_target']:
            verdict, verdict_label = 'thin_margin_negotiate', '薄利/仅免佣期达标(需压货价或提售价)'
        else:
            verdict, verdict_label = 'reject_unprofitable', '淘汰(扣除全费率后亏损)'

        markup_ratio = steady['sale_cny'] / goods_per_set_cny if goods_per_set_cny > 0 else Decimal('0')

        return {
            'supported': True,
            'market': market,
            'market_name': market_cfg['name_zh'],
            'currency': currency,
            'platform': platform,
            'price_source': price_source,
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
            },
            'parcel': parcel_unit,
            'batch': {
                'purchase_pieces': required_pieces,
                'sellable_sets': actual_sets,
                'pieces_per_selling_unit': pieces_per_selling_unit,
                'leftover_pieces': leftover_pieces,
                'selling_units_per_order': selling_units_per_order,
                'trial_inventory_cash_cny': _fmt(trial_inventory_cash_cny),
            },
            'cost_breakdown_cny': {
                'goods_per_set_cny': _fmt(goods_per_set_cny),
                'domestic_freight_per_set_cny': _fmt(dom_freight_per_set_cny),
                'prep_and_pack_per_set_cny': _fmt(prep_per_set_cny),
                'landed_domestic_per_set_cny': _fmt(landed_domestic_cny),
                'cross_border_shipping_per_set_cny': _fmt(cb_ship_per_set_cny),
                'tax_per_set_cny': _fmt(steady['tax_cny']),
                'platform_fee_steady_cny': _fmt(steady['platform_fee_cny']),
                'platform_fee_waiver_cny': _fmt(waiver['platform_fee_cny']),
                'ad_and_affiliate_cny': _fmt(steady['ad_cny']),
                'return_and_cod_loss_cny': _fmt(return_loss_cny),
                'fx_spread_loss_cny': _fmt(steady['fx_spread_loss_cny']),
            },
            'notes': {
                'tax': steady['tax_note'],
                'platform_steady': steady['platform_fee_note'],
                'waiver_policy': platform_cfg.get('waiver_note', ''),
                'market_hint': market_cfg['tax_rule']['note'],
            },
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

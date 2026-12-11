"""Multi-platform domestic Chinese factory sourcing & lowest-price aggregator.

Queries:
1. 1688 (via local Chrome/Edge CDP with optional interactive login wait)
2. 百度爱采购 (b2b.baidu.com — direct no-proxy + 9222 Chrome fallback; aggregates 搜好货, 卓采汇, 慧聪, 一呼百应, 找商网 & factories)
3. 义乌购 (yiwugo.com — direct no-proxy CSRF search API + top offer SKU/MOQ detail enrichment)

Enforces:
- Bait/accessory price isolation (< 35% of median or accessory keywords)
- Pack-count & core-tool consistency check (e.g. searching '10件套' isolates '3件套'; searching '带钳拉链包' isolates bare zipper sliders)
- Automatic export of `diagnostics.json` & `diagnostics.md` alongside `suppliers-comparison.md`
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from statistics import median
from typing import Any
from urllib.parse import quote

from ..diagnostics import render_diagnostics_markdown, summarize_diagnostics
from ..io import atomic_text, csv_file, json_file, safe_http_url
from ..spec_match import evaluate_quote_match, extract_spec_profile
from .baidu_b2b_client import search_baidu_b2b
from .yiwugo_client import fetch_yiwugo_detail, search_yiwugo

CN_NUM_MAP = {
    '一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5,
    '六': 6, '七': 7, '八': 8, '九': 9, '十': 10, '十二': 12,
}


def _dec(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    s = re.sub(r'^[¥￥\s]+', '', str(val).strip().replace(',', ''))
    m = re.match(r'^(\d+(?:\.\d+)?)', s)
    if not m:
        return None
    try:
        d = Decimal(m.group(1))
        return d if d > 0 and d.is_finite() else None
    except InvalidOperation:
        return None


def _parse_pack_ints(text: str) -> list[int]:
    nums: list[int] = []
    for m in re.finditer(r'(\d+)\s*(?:件套|件装|套件|个装|把装|支装|片装|规格|合1|合一|pcs|pc\b|件\b)', text, re.I):
        val = int(m.group(1))
        if 1 <= val <= 500:
            nums.append(val)
    for m in re.finditer(r'(十二|[一二两三四五六七八九十])\s*(?:件套|件装|套件|个装|把装|规格|合1|合一)', text):
        val = CN_NUM_MAP.get(m.group(1))
        if val:
            nums.append(val)
    if re.search(r'单只|单个|单把|单支|1pc\b', text, re.I):
        nums.append(1)
    return list(dict.fromkeys(nums))


def _infer_target_spec_constraints(keywords: list[str]) -> dict[str, Any]:
    joined = ' '.join(keywords)
    packs = [n for n in _parse_pack_ints(joined) if n >= 3]
    target_pack = packs[0] if len(set(packs)) == 1 else (max(packs) if packs else None)
    must_have_pliers = bool(re.search(r'钳', joined)) and bool(re.search(r'拉链', joined))
    return {
        'target_pack': target_pack,
        'must_have_pliers': must_have_pliers,
        'spec_profile': extract_spec_profile(joined),
    }


def _check_spec_mismatch(
    title: str,
    constraints: dict[str, Any],
    *,
    variant: Any = None,
    attributes: dict[str, Any] | None = None,
    shop_name: Any = None,
) -> str | None:
    if constraints.get('must_have_pliers') and re.search(r'拉链头|拉片', title) and not re.search(r'钳|套装|修理包|维修包', title):
        return '疑似仅含拉链头配件（未见安装钳/整套维修包）'
    target_pack = constraints.get('target_pack')
    if target_pack:
        found = _parse_pack_ints(title)
        if found and target_pack not in found:
            # Allow close pack counts only if target isn't explicitly contradicted by a much smaller set
            if all(n != target_pack for n in found):
                return f"件数规格不符：标题显示 {found} 件/规格（目标为 {target_pack} 件/规格）"
    spec_profile = constraints.get('spec_profile')
    if isinstance(spec_profile, dict) and (spec_profile.get('materials') or spec_profile.get('structures')):
        match = evaluate_quote_match(
            spec_profile,
            f"{title} {variant or ''}",
            quote_attrs=attributes if isinstance(attributes, dict) else None,
            quote_supplier=str(shop_name or ''),
        )
        if match['status'] == 'mismatch' and match['reasons']:
            return '；'.join(match['reasons'])
    return None


def _normalize_1688_cards(capture_payload: dict[str, Any], keyword: str) -> list[dict[str, Any]]:
    cards = (capture_payload.get('capture') or {}).get('cards') or []
    items: list[dict[str, Any]] = []
    for c in cards:
        if not isinstance(c, dict):
            continue
        price_d = _dec(c.get('price_raw'))
        if price_d is None:
            continue
        url = c.get('url') or ''
        oid_m = re.search(r'/offer/(\d+)\.html', url)
        text = str(c.get('card_text') or '')
        moq_m = re.search(r'(\d+)\s*[个件套包双只把片盒副条]\s*起批', text)
        loc_m = re.search(r'(广东|浙江|江苏|福建|河北|山东|河南|江西|湖南|湖北|安徽|上海|义乌|深圳|东莞|广州|揭阳|阳江|台州|温州|金华)[\u3400-\u9fff]{0,6}', text)
        loc = loc_m.group(0) if loc_m else None
        prov = None
        if loc:
            if any(k in loc for k in ('浙江', '义乌', '台州', '温州', '金华')):
                prov = '浙江省'
            elif any(k in loc for k in ('广东', '深圳', '东莞', '广州', '揭阳', '阳江')):
                prov = '广东省'
            elif '福建' in loc:
                prov = '福建省'
            elif '江苏' in loc:
                prov = '江苏省'
            elif '河北' in loc:
                prov = '河北省'
        items.append({
            'platform': '1688',
            'source_channel': '1688源头厂/批发',
            'offer_id': oid_m.group(1) if oid_m else url,
            'url': url,
            'title': str(c.get('title') or '').strip()[:180],
            'price_cny': format(price_d, '.2f'),
            'unit': '件',
            'moq': int(moq_m.group(1)) if moq_m else 2,
            'shop_name': None,
            'location': loc,
            'supplier_province': prov,
            'sold_raw': c.get('sold_raw'),
            'is_ad': bool(c.get('is_ad')),
            'keyword': keyword,
        })
    return items


def search_all_suppliers(
    keywords: list[str] | str,
    *,
    include_pattern: str | None = None,
    exclude_pattern: str | None = None,
    max_unit_price_cny: float | Decimal = 150.0,
    min_credible_price_cny: float | Decimal | None = None,
    limit_per_platform: int = 20,
    enrich_yiwugo_top: int = 4,
    include_1688: bool = True,
    strict_quotes: bool = False,
    cdp_port: int = 9222,
    wait_for_human_seconds: int = 90,
) -> dict[str, Any]:
    """Search 1688 + Baidu B2B + Yiwugo, enrich details, filter pack mismatches & bait prices, and rank lowest cost."""
    kw_list = [keywords] if isinstance(keywords, str) else list(keywords)
    kw_list = [k.strip() for k in kw_list if k and k.strip()]
    if not kw_list:
        raise ValueError('至少需要提供一个中文采购关键词')

    inc_re = re.compile(include_pattern, re.I) if include_pattern else None
    exc_re = re.compile(exclude_pattern, re.I) if exclude_pattern else None
    max_price = Decimal(str(max_unit_price_cny))
    explicit_min_price = Decimal(str(min_credible_price_cny)) if min_credible_price_cny is not None else None
    spec_constraints = _infer_target_spec_constraints(kw_list)

    channel_status: list[dict[str, Any]] = []
    raw_offers: list[dict[str, Any]] = []

    # 1. Yiwugo (Direct No-Proxy CSRF JSON API + Top Detail SKU/MOQ Enrichment)
    yw_count = 0
    yw_errors: list[str] = []
    for kw in kw_list:
        try:
            res = search_yiwugo(kw, limit=limit_per_platform)
            yw_items = res.get('items') or []
            enriched = 0
            for item in yw_items:
                if strict_quotes:
                    if enriched >= enrich_yiwugo_top:
                        continue
                    enriched += 1
                    try:
                        det = fetch_yiwugo_detail(item['offer_id'])
                    except Exception:
                        continue
                    quote = det.get('fixed_quote')
                    if quote:
                        item.update({
                            'moq': quote['moq'], 'price_cny': quote['price_cny'], 'unit': quote['unit'],
                            'title': det.get('title') or item.get('title'),
                            'shop_name': det.get('shop_name') or item.get('shop_name'),
                            'supplier_province': det.get('supplier_province') or item.get('supplier_province'),
                            'variant': quote.get('variant'),
                            'attributes': det.get('attributes') or None,
                            'packing_info': det.get('packing_info') or None,
                            'image_url': det.get('image_url') or item.get('image_url'),
                            'fixed_quote': True,
                        })
                elif enriched < enrich_yiwugo_top and (item.get('moq') is None or item.get('price_cny') is None):
                    try:
                        det = fetch_yiwugo_detail(item['offer_id'])
                        item['moq'] = det.get('moq_pieces') or item.get('moq') or 1
                        if det.get('min_unit_price_cny'):
                            item['price_cny'] = det['min_unit_price_cny']
                        if det.get('shop_name'):
                            item['shop_name'] = det['shop_name']
                        if det.get('skus'):
                            item['sku_summary'] = '; '.join(
                                f"{s['option_name']}:¥{s['unit_price_cny']}" for s in det['skus'][:4] if s.get('unit_price_cny')
                            )
                        enriched += 1
                    except Exception:
                        pass
                if not strict_quotes and item.get('moq') is None:
                    item['moq'] = 10
            raw_offers.extend(yw_items)
            yw_count += len(yw_items)
        except Exception as exc:
            yw_errors.append(f'{kw}: {type(exc).__name__}: {exc}')

    channel_status.append({
        'platform': 'yiwugo',
        'name': '义乌购 (yiwugo.com · 直连免代理)',
        'attempted': True,
        'status': 'ok' if yw_count > 0 else ('error' if yw_errors else 'empty'),
        'offers_captured': yw_count,
        'detail': '；'.join(yw_errors) if yw_errors else f'成功抓取 {yw_count} 条义乌商贸城档口报价（已自动补抓前排起订量与SKU价）',
    })

    # 2. Baidu AiCaigou (直连免代理 + 9222 Chrome 兜底)
    b2b_count = 0
    b2b_errors: list[str] = []
    upstream_sources: set[str] = set()
    b2b_transports: set[str] = set()
    for kw in kw_list:
        try:
            res = search_baidu_b2b(kw, limit=limit_per_platform, use_cdp_fallback=include_1688, cdp_port=cdp_port)
            b2b_items = res.get('items') or []
            if res.get('transport'):
                b2b_transports.add(res['transport'])
            for item in b2b_items:
                upstream_sources.add(item.get('source_channel', '百度爱采购'))
            raw_offers.extend(b2b_items)
            b2b_count += len(b2b_items)
        except Exception as exc:
            b2b_errors.append(f'{kw}: {type(exc).__name__}: {exc}')

    channel_status.append({
        'platform': 'baidu_b2b',
        'name': '百度爱采购全国工厂库 (搜好货/卓采汇/慧聪/工厂直供)',
        'attempted': True,
        'status': 'ok' if b2b_count > 0 else ('error' if b2b_errors else 'empty'),
        'offers_captured': b2b_count,
        'detail': '；'.join(b2b_errors) if (b2b_errors and b2b_count == 0) else (
            f"成功抓取 {b2b_count} 条全国工厂报价（通道：{','.join(sorted(b2b_transports)) or 'direct'}），"
            f"覆盖来源：{', '.join(sorted(upstream_sources))[:120]}"
        ),
    })

    # 3. 1688 (optional local CDP; degrades gracefully when browser_cdp is not bundled)
    if include_1688:
        try:
            from .browser_cdp import build_search_url, capture_url_via_cdp
        except ImportError:
            channel_status.append({
                'platform': '1688',
                'name': '1688 源头厂/跨境专供',
                'attempted': False,
                'status': 'unavailable',
                'offers_captured': 0,
                'detail': '当前精简版未内置旧 CDP 抓包模块，可使用工作台 1688 识图直达或 browser-helper 扩展推送报价',
            })
            build_search_url = None
            capture_url_via_cdp = None
        if build_search_url is not None and capture_url_via_cdp is not None:
            ali_count = 0
            ali_statuses: list[str] = []
            for kw in kw_list[:2]:
                try:
                    s_url = build_search_url('1688', 'CN', kw)
                    cap_res = capture_url_via_cdp(
                        s_url,
                        port=cdp_port,
                        wait_for_human_seconds=wait_for_human_seconds,
                        max_cards=limit_per_platform,
                    )
                    cap_status = (cap_res.get('capture') or {}).get('status') or cap_res.get('status')
                    if cap_status == 'ok':
                        ali_items = _normalize_1688_cards(cap_res, kw)
                        raw_offers.extend(ali_items)
                        ali_count += len(ali_items)
                        ali_statuses.append(f'{kw}: ok({len(ali_items)}条)')
                    else:
                        ali_statuses.append(f"{kw}: {cap_status} ({cap_res.get('action_required') or '需本机浏览器登录1688'})")
                except Exception as exc:
                    ali_statuses.append(f'{kw}: {type(exc).__name__}: {exc}')

            channel_status.append({
                'platform': '1688',
                'name': '1688 源头厂/跨境专供 (本机 Chrome/Edge CDP)',
                'attempted': True,
                'status': 'ok' if ali_count > 0 else 'gated_or_unavailable',
                'offers_captured': ali_count,
                'detail': '；'.join(ali_statuses),
            })
    else:
        channel_status.append({
            'platform': '1688',
            'name': '1688 源头厂/跨境专供',
            'attempted': False,
            'status': 'skipped',
            'offers_captured': 0,
            'detail': '本次指定了 --skip-1688，仅跑百度爱采购+义乌购免登录渠道',
        })

    # Deduplicate, filter, and check pack-count consistency
    deduped_same_spec: list[dict[str, Any]] = []
    spec_mismatch_offers: list[dict[str, Any]] = []
    filtered_out: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    for item in raw_offers:
        key = (item['platform'], str(item.get('offer_id') or item.get('url')))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        title = ' '.join(str(item[field]) for field in ('title', 'variant') if item.get(field))
        if strict_quotes and not item.get('fixed_quote'):
            filtered_out.append({**item, 'filter_reason': '未能确认同一规格在起订量的固定单价'})
            continue
        price_d = _dec(item.get('price_cny'))
        if price_d is None:
            filtered_out.append({**item, 'filter_reason': '无明确人民币标价'})
            continue
        if price_d > max_price:
            filtered_out.append({**item, 'filter_reason': f'单价 ¥{price_d} 超过轻小件设定上限 ¥{max_price}'})
            continue
        if inc_re and not inc_re.search(title):
            filtered_out.append({**item, 'filter_reason': '标题未命中包含规则'})
            continue
        if exc_re and exc_re.search(title):
            filtered_out.append({**item, 'filter_reason': '标题命中排除规则'})
            continue

        moq = int(item.get('moq') or 1)
        min_batch_cny = price_d * Decimal(moq)
        enriched_item = {
            **item,
            'price_cny': format(price_d, '.2f'),
            'moq': moq,
            'min_batch_cash_cny': format(min_batch_cny, '.2f'),
        }
        mismatch_reason = _check_spec_mismatch(
            title,
            spec_constraints,
            variant=item.get('variant'),
            attributes=item.get('attributes') if isinstance(item.get('attributes'), dict) else None,
            shop_name=item.get('shop_name'),
        )
        if mismatch_reason:
            spec_mismatch_offers.append({
                **enriched_item,
                'suspect_bait_or_accessory': True,
                'price_warning': mismatch_reason,
            })
        else:
            deduped_same_spec.append(enriched_item)

    # Detect suspicious bait/single-accessory prices (< 35% of same-spec & same-unit median)
    unit_prices: dict[str, list[Decimal]] = {}
    for x in deduped_same_spec:
        u_key = str(x.get('unit') or '件').strip() or '件'
        unit_prices.setdefault(u_key, []).append(Decimal(x['price_cny']))
    prices_list = [Decimal(x['price_cny']) for x in deduped_same_spec]
    global_med = Decimal(str(median(prices_list))) if len(prices_list) >= 4 else None
    has_pack_target = bool(spec_constraints.get('target_pack'))

    credible_offers: list[dict[str, Any]] = []
    suspect_bait_offers: list[dict[str, Any]] = [*spec_mismatch_offers]
    med_price = global_med
    for item in deduped_same_spec:
        p = Decimal(item['price_cny'])
        u_key = str(item.get('unit') or '件').strip() or '件'
        u_list = unit_prices.get(u_key) or []
        med_price = Decimal(str(median(u_list))) if len(u_list) >= 4 else global_med
        bait_floor = explicit_min_price if explicit_min_price is not None else (
            med_price * Decimal('0.35') if med_price is not None else Decimal('0')
        )
        offer_description = ' '.join(str(item[field]) for field in ('title', 'variant') if item.get(field))
        bait_pat = r'配件|替换装|单只|单个装|单把|散装|样品|定金|专拍|补差价' if has_pack_target else r'配件|替换装|样品|定金|专拍|补差价'
        accessory_hint = bool(re.search(bait_pat, offer_description))
        if (bait_floor > 0 and p < bait_floor) or accessory_hint:
            suspect_bait_offers.append({
                **item,
                'suspect_bait_or_accessory': True,
                'price_warning': (
                    f'疑似单件/配件引流价（¥{p} 显著低于同规格中位价 ¥{med_price:.2f} 或含配件词），需进详情核实是否为完整套装'
                    if med_price else '标题含单件/配件/样品词，需进详情核实规格'
                ),
            })
        else:
            credible_offers.append({**item, 'suspect_bait_or_accessory': False, 'price_warning': None})

    by_unit_price = sorted(credible_offers, key=lambda x: (Decimal(x['price_cny']), Decimal(x['min_batch_cash_cny'])))
    by_moq_cash = sorted(credible_offers, key=lambda x: (Decimal(x['min_batch_cash_cny']), Decimal(x['price_cny'])))
    credible_prices = [Decimal(x['price_cny']) for x in credible_offers]
    summary_med = Decimal(str(median(credible_prices))) if len(credible_prices) >= 4 else global_med

    return {
        'schema_version': 'suppliers-comparison-v2',
        'captured_at': datetime.now(timezone.utc).isoformat(),
        'keywords': kw_list,
        'inferred_spec_constraints': spec_constraints,
        'channel_status': channel_status,
        'summary': {
            'channels_attempted': sum(c['attempted'] for c in channel_status),
            'channels_succeeded': sum(c['status'] == 'ok' for c in channel_status),
            'raw_offers_total': len(raw_offers),
            'credible_offers': len(credible_offers),
            'suspect_or_mismatch_offers': len(suspect_bait_offers),
            'filtered_out_offers': len(filtered_out),
            'target_pack_detected': spec_constraints.get('target_pack'),
            'median_credible_price_cny': format(summary_med, '.2f') if summary_med is not None else None,
            'lowest_credible_unit_price_cny': by_unit_price[0]['price_cny'] if by_unit_price else None,
            'lowest_moq_batch_cash_cny': by_moq_cash[0]['min_batch_cash_cny'] if by_moq_cash else None,
        },
        'lowest_unit_price_top': by_unit_price[:20],
        'lowest_moq_cash_top': by_moq_cash[:20],
        'suspect_bait_offers': suspect_bait_offers[:20],
        'all_credible_offers': by_unit_price,
    }


def render_suppliers_markdown(report: dict[str, Any]) -> str:
    def cell(value: Any) -> str:
        return ' '.join(str(value or '-').splitlines()).replace('\\', '\\\\').replace('|', '\\|')

    def supplier_link(value: Any) -> str:
        url = safe_http_url(value)
        if url is None:
            return '-'
        return f"[查看货源]({quote(url, safe=':/?&=%#@;,+[]')})"

    s = report['summary']
    pack_note = f"（已自动按 `{s['target_pack_detected']}件/规格` 过滤异规件数）" if s.get('target_pack_detected') else ''
    lines = [
        f"# 国内多平台源头工厂比价报告（关键词：{' / '.join(report['keywords'])}）{pack_note}",
        '',
        '## 一、 国内各货源平台采集连通性与异常诊断',
        '',
        '| 货源平台 | 是否尝试 | 状态 | 抓到报价数 | 详细说明与异常处理提示 |',
        '| :--- | :---: | :---: | ---: | :--- |',
    ]
    for c in report['channel_status']:
        lines.append(
            f"| {cell(c['name'])} | {'是' if c['attempted'] else '否'} | `{c['status']}` | {c['offers_captured']} | {cell(c['detail'])} |"
        )

    lines.extend([
        '',
        f"- **有效同规格报价**：`{s['credible_offers']}` 条 ｜ **同规格中位价**：`¥{s['median_credible_price_cny'] or '-'}` ｜ **最低有效单价**：`¥{s['lowest_credible_unit_price_cny'] or '-'}` ｜ **最低首批起批资金**：`¥{s['lowest_moq_batch_cash_cny'] or '-'}`",
        '',
        '## 二、 全网最低进货单价榜（压低单件成本优先）',
        '',
        '| 排名 | 渠道来源 | 商品标题 | 单价(CNY) | 起订量 | 首批起订金 | 产地/发货地 | 店铺/厂家 | 规格备注 | 链接 |',
        '| ---: | :--- | :--- | ---: | ---: | ---: | :--- | :--- | :--- | :--- |',
    ])
    for idx, item in enumerate(report['lowest_unit_price_top'][:12], 1):
        link = supplier_link(item.get('url'))
        lines.append(
            f"| {idx} | `{cell(item['source_channel'])}` | {cell(item['title'][:42])} | **¥{item['price_cny']}**/{cell(item['unit'])} "
            f"| {item['moq']} | ¥{item['min_batch_cash_cny']} | {cell(item.get('location') or item.get('supplier_province'))} "
            f"| {cell(item.get('shop_name'))} | {cell(item.get('sku_summary'))} | {link} |"
        )

    lines.extend([
        '',
        '## 三、 小资金最低起批门槛榜（避免高起订压货）',
        '',
        '| 排名 | 渠道来源 | 商品标题 | 首批起订金 | 单价(CNY) | 起订量 | 产地/发货地 | 链接 |',
        '| ---: | :--- | :--- | ---: | ---: | ---: | :--- | :--- |',
    ])
    for idx, item in enumerate(report['lowest_moq_cash_top'][:10], 1):
        link = supplier_link(item.get('url'))
        lines.append(
            f"| {idx} | `{cell(item['source_channel'])}` | {cell(item['title'][:45])} | **¥{item['min_batch_cash_cny']}** "
            f"| ¥{item['price_cny']}/{cell(item['unit'])} | {item['moq']} | {cell(item.get('location') or item.get('supplier_province'))} | {link} |"
        )

    if report['suspect_bait_offers']:
        lines.extend([
            '',
            '## 四、 已自动隔离的异规件数 / 疑似配件引流低价（防止误拿少件套或配件算整套利润）',
            '',
        ])
        for item in report['suspect_bait_offers'][:10]:
            lines.append(f"- `¥{item['price_cny']}` · `{cell(item['source_channel'])}` · {cell(item['title'][:52])} —— *{cell(item['price_warning'])}*")

    lines.append('')
    return '\n'.join(lines)


def export_suppliers_comparison(report: dict[str, Any], out_dir: Path) -> dict[str, Any]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    json_file(out_dir / 'suppliers-comparison.json', report)
    cols = [
        'platform', 'source_channel', 'price_cny', 'unit', 'moq', 'min_batch_cash_cny',
        'location', 'supplier_province', 'shop_name', 'title', 'sku_summary',
        'suspect_bait_or_accessory', 'price_warning', 'url',
    ]
    csv_file(
        out_dir / 'suppliers-comparison.csv',
        [*report['all_credible_offers'], *report['suspect_bait_offers']],
        cols,
        bom=True,
    )
    with atomic_text(out_dir / 'suppliers-comparison.md') as handle:
        handle.write(render_suppliers_markdown(report))

    # Automatically persist standalone diagnostics snapshot alongside supplier report
    diag = summarize_diagnostics(limit=60, since_minutes=180)
    json_file(out_dir / 'diagnostics.json', diag)
    with atomic_text(out_dir / 'diagnostics.md') as handle:
        handle.write('# 货源采集运行诊断日志快照\n\n' + render_diagnostics_markdown(diag) + '\n')

    return {
        **report['summary'],
        'channel_status': [
            {'platform': c['platform'], 'status': c['status'], 'offers': c['offers_captured'], 'detail': c['detail']}
            for c in report['channel_status']
        ],
        'output': str(out_dir.resolve()),
        'markdown': str((out_dir / 'suppliers-comparison.md').resolve()),
        'csv': str((out_dir / 'suppliers-comparison.csv').resolve()),
        'diagnostics': str((out_dir / 'diagnostics.json').resolve()),
    }

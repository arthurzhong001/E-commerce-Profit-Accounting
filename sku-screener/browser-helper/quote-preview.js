// This function runs by value in an isolated tab. It only reads visible quote controls.
function collectQuotePreview(task, expectedUrl) {
  const page = new URL(location.href);
  const url = page.origin + page.pathname;
  const capture = {
    schema_version: 'normal-browser-capture-v1',
    captured_at: new Date().toISOString(),
    url,
    status: 'ok',
  };
  if (expectedUrl && expectedUrl !== url) return {page_changed: true};
  const offer = page.hostname === 'detail.1688.com' && page.pathname.match(/^\/offer\/(\d+)\.html$/)?.[1];
  if (page.protocol !== 'https:' || page.port || !offer) {
    return {...capture, status: 'unsupported_quote_page', reason: '请在 1688 商品订购区读取报价。'};
  }

  const visible = node => node?.getClientRects().length && getComputedStyle(node).visibility === 'visible';
  const nodes = (root, selector) => [...root.querySelectorAll(selector)].filter(visible);
  const rendered = node => (node?.innerText || '').trim();
  const compact = value => String(value ?? '').replace(/\s+/g, ' ').trim();
  const unique = values => [...new Set(values.filter(Boolean))];
  const id = value => /^\d{5,22}$/.test(value || '') && Number(value) > 0 ? value : null;
  const integer = '[0-9]+(?:,[0-9]{3})*';
  const unit = '[个件套包只组对箱卷把台片]';
  const number = '(' + integer + '(?:\\.[0-9]{1,2})?)';
  const currency = '(?:[¥￥]\\s*' + number + '|' + number + '\\s*元)';
  const amount = (text, label, discount = false) => {
    const sign = discount ? '[-−]?\\s*' : '';
    const pattern = new RegExp('(?:^|(?<=[\\s|｜0-9元个件套包只组对箱卷把台片]))(' + label + ')\\s*[:：]?\\s*' + sign + currency + '(?![0-9,.]|\\s*元?\\s*起|\\s*[/／])', 'gu');
    const matches = [...text.matchAll(pattern)].map(match => ({
      value: (match[2] || match[3]).replaceAll(',', ''),
      evidence: match[0].trim(),
    }));
    return new Set(matches.map(match => Number(match.value))).size === 1 ? matches[0] : null;
  };
  const qty = value => new RegExp('^' + integer + '$').test(value ?? '') && Number.isSafeInteger(Number(value.replaceAll(',', '')))
    ? Number(value.replaceAll(',', '')) : null;
  const summaryCount = new RegExp('(?:已选|共)\\s*(' + integer + ')\\s*款\\s*(' + integer + ')\\s*' + unit, 'u');
  const freightLabel = '另需运费|物流费用|配送费|运费|邮费';
  const payControls = /^(?:立即下单|立即订购|加采购车)$/;
  const optionText = value => {
    const text = compact(value);
    return text && text.length <= 120 && !/https?:|\d{11}|收货地址|手机号|联系人/.test(text) ? text : null;
  };

  function quoteSummary() {
    const controls = nodes(document, 'button,a,[role="button"]').filter(node => payControls.test(compact(rendered(node))));
    const summaries = new Map();
    for (const control of controls.slice(0, 20)) {
      for (let parent = control.parentElement, level = 0; parent && level < 8; parent = parent.parentElement, level++) {
        if (parent === document.body) break;
        const text = compact(rendered(parent));
        if (text.length > 1200) break;
        const goods = amount(text, '商品金额|货品金额');
        const selection = text.match(summaryCount);
        if (!goods || !selection) continue;
        const totalUnits = qty(selection[2]);
        // A free-shipping badge in a coupon or shipping-threshold block is not a quote.
        if (qty(selection[1]) !== 1) continue;
        const freight = amount(text, freightLabel);
        const free = text.match(/(?:^|(?<=[\s|｜0-9元：:]))(?:包邮|免运费|免邮费|运费全免)(?=$|[\s|｜])/u)?.[0];
        const explicitFree = Boolean(free && !/满\s*[¥￥]?\s*[\d,.]+[^\n]{0,12}(?:包邮|免运费)|首单[^\n]{0,16}(?:包邮|免运费)|不包邮|不免运费|免运费起/.test(text));
        const discount = amount(text, '已减|商品优惠|优惠金额|店铺优惠|平台优惠|优惠合计|优惠券|满减|立减', true);
        const promotion = text.match(/首单|首购|首件|新人|新客|限时|满减/u)?.[0] ||
          (!discount && text.match(/已减|商品优惠|优惠金额|店铺优惠|平台优惠|优惠合计|优惠券|立减/u)?.[0]) || null;
        const conflict = explicitFree && freight && Number(freight.value) > 0;
        const raw = {goods, freight: conflict ? null : freight, free: explicitFree && !conflict ? free : null,
          totalUnits, discount, promotion};
        summaries.set(JSON.stringify(raw), raw);
        break;
      }
    }
    return summaries.size === 1 ? summaries.values().next().value : null;
  }

  const namedOrderRows = '.industry-pro-sku-selection tr[data-row-key],.expand-view-list .expand-view-item,' +
    ':is(.sku-selection,.sku-selector,[data-module-name="skuSelection"],[data-module-name="skuSelector"],[data-testid="sku-selection"]) :is([data-sku-row],tr,[role="row"])';
  const qtyInput = 'input[role="spinbutton"],input[type="number"]';

  function rowSku(row, input) {
    const values = [];
    for (let element = input; element && element !== row; element = element.parentElement) {
      values.push(id(element.getAttribute('data-sku-id')), id(element.getAttribute('data-skuid')));
    }
    values.push(id(row.getAttribute('data-sku-id')), id(row.getAttribute('data-skuid')), id(row.getAttribute('data-row-key')));
    const observed = unique(values);
    return observed.length === 1 ? observed[0] : null;
  }

  function selectedDetailRow() {
    const observed = new Map();
    for (const row of nodes(document, namedOrderRows).slice(0, 300)) {
      let inputs = nodes(row, qtyInput);
      if (!inputs.length && row.matches('.expand-view-item')) inputs = nodes(row, 'input:not([type="hidden"])');
      if (inputs.length > 1) return null;
      if (inputs.length === 1 && !observed.has(inputs[0])) observed.set(inputs[0], row);
    }
    // Some compact layouts expose an inventory element but no row class or SKU attributes.
    for (const stock of nodes(document, 'od-text[i18n="sku-stock"]').slice(0, 120)) {
      for (let row = stock.parentElement, level = 0; row && level < 6; row = row.parentElement, level++) {
        const labels = nodes(row, '.item-label');
        const inventories = nodes(row, 'od-text[i18n="sku-stock"]');
        if (labels.length > 1 || inventories.length > 1) break;
        if (labels.length !== 1 || inventories[0] !== stock) continue;
        const rowInputs = nodes(row, qtyInput);
        const inputs = rowInputs.length ? rowInputs : nodes(row, 'input:not([type="hidden"])');
        if (inputs.length !== 1) continue;
        if (!observed.has(inputs[0])) observed.set(inputs[0], row);
        break;
      }
    }
    const selected = [];
    for (const [input, row] of observed) {
      const value = compact(input.value);
      const quantity = value === '' ? 0 : qty(value);
      if (quantity === null) return null;
      if (quantity > 0) selected.push({row, input, quantity});
    }
    if (selected.length !== 1) return null;
    const {row, input, quantity} = selected[0];
    const label = row.getAttribute('data-sku-name') || rendered(row.querySelector('.gyp-pro-table-title,[data-sku-name]'));
    const color = rendered(row.querySelector('.item-label'));
    let spec = null;
    for (let parent = row.parentElement, level = 0; color && parent && level < 7; parent = parent.parentElement, level++) {
      const text = rendered(parent);
      if (text.length > 8000) break;
      spec = text.match(/(?:^|\n)\s*(?:规格|尺寸|型号|容量|款式)\s*\n\s*(?:\d+\s*\n\s*)?([^\n]{1,32}?)\s*\n\s*(?:颜色|款式|规格)(?:\s|$)/u)?.[1]?.trim() || null;
      if (spec) break;
    }
    const priceNode = row.querySelector('.item-price-stock,[data-sku-price],[data-sku-field="price"],.gyp-pro-table-price span:first-child,.gyp-pro-table-price');
    const price = compact(rendered(priceNode));
    const priceValue = price.match(new RegExp('^' + currency + '$', 'u'));
    const inventory = compact(rendered(row.querySelector('od-text[i18n="sku-stock"],[data-sku-stock]')));
    const stock = qty(inventory.match(new RegExp('^库存\\s*[:：]?\\s*(' + integer + ')\\s*' + unit + '$'))?.[1]);
    return {
      sku: rowSku(row, input), option: optionText(label || (spec ? spec + ' > ' + color : color)), quantity,
      unitPrice: priceValue ? (priceValue[1] || priceValue[2]).replaceAll(',', '') : null,
      stockCoversQuantity: stock !== null ? stock >= quantity : null,
    };
  }

  function destination() {
    const selected = nodes(document, '.ant-popover.od-smart-popover a.address-item.active,[data-shipping-address][aria-selected="true"],.shipping-address .address-item.active');
    const controls = nodes(document, 'a.recieve-address,a.receive-address,[data-selected-shipping-address],.order-address .address-item.active');
    // Only retain the public administrative components of the selected address.
    const regions = unique((selected.length ? selected : controls).map(node => {
      const text = rendered(node).replace(/[\s,，]/g, '');
      const guangdong = text.match(/广东省?(东莞|深圳)市?([\u3400-\u9fff]{2,12}?(?:街道|镇|区))?/u);
      if (guangdong) return JSON.stringify({province: '广东省', city: guangdong[1] + '市', district: guangdong[2] || null});
      const yiwu = text.match(/浙江省?(?:金华市?)?义乌市?/u);
      if (yiwu) return JSON.stringify({province: '浙江省', city: '金华市', district: '义乌市'});
      const directCity = text.match(/(北京|上海|天津|重庆)市?(?:\1市?)?([\u3400-\u9fff]{2,8}?(?:区|县))/u);
      if (directCity) return JSON.stringify({province: directCity[1] + '市', city: directCity[1] + '市', district: directCity[2]});
      const provincePattern = '(黑龙江|内蒙古|广东|广西|浙江|江苏|福建|江西|湖南|湖北|河南|河北|山东|山西|陕西|甘肃|青海|四川|云南|贵州|安徽|辽宁|吉林|海南|宁夏|新疆|西藏)';
      const general = text.match(new RegExp(provincePattern + '(省|壮族自治区|回族自治区|维吾尔自治区|自治区)?([\\u3400-\\u9fff]{2,10}?市)([\\u3400-\\u9fff]{2,12}?(?:街道|市|区|县|镇))?', 'u'));
      const suffix = {广西: '壮族自治区', 内蒙古: '自治区', 宁夏: '回族自治区', 新疆: '维吾尔自治区', 西藏: '自治区'};
      return general ? JSON.stringify({province: general[1] + (general[2] || suffix[general[1]] || '省'), city: general[3], district: general[4] || null}) : null;
    }));
    return regions.length === 1 ? JSON.parse(regions[0]) : {province: null, city: null, district: null};
  }

  const summary = quoteSummary();
  const row = selectedDetailRow();
  const address = destination();
  const summaryQuantity = summary?.totalUnits ?? null;
  const quantityMatches = Boolean(row && summary && summaryQuantity === row.quantity);
  const numericFreight = summary?.freight?.value;
  const freeShipping = Boolean(summary?.free);
  const quote = {
    offer_id: offer,
    sku_id: row?.sku || null,
    option_name: row?.option || null,
    quantity: row?.quantity ?? null,
    summary_quantity: summaryQuantity,
    only_selected_sku_nonzero: quantityMatches,
    confirmed_snapshot: false,
    goods_amount_cny: quantityMatches ? summary.goods.value : null,
    goods_text: quantityMatches ? summary.goods.evidence : null,
    shipping_fee_cny: quantityMatches && (numericFreight !== undefined || freeShipping) ? numericFreight ?? '0' : null,
    shipping_text: quantityMatches ? summary?.freight?.evidence || summary?.free || null : null,
    explicit_free_shipping: Boolean(quantityMatches && freeShipping && (!numericFreight || Number(numericFreight) === 0)),
    destination: address,
    destination_text: Object.values(address).filter(Boolean).join(' '),
    unit_price_cny: row?.unitPrice ?? null,
    discount_cny: quantityMatches ? summary?.discount?.value ?? null : null,
    discount_text: quantityMatches ? summary.promotion ?? summary.discount?.evidence ?? null : null,
    stock_covers_quantity: row?.stockCoversQuantity ?? null,
    source_type: 'authorized_order_preview',
    source: '1688 商品页订购汇总',
    observation_type: 'supplier_detail_order_summary',
  };
  const requested = task?.context || {};
  const mismatch = (requested.offer_id && quote.offer_id && String(requested.offer_id) !== quote.offer_id) ||
    (requested.sku_id && quote.sku_id && String(requested.sku_id) !== quote.sku_id) ||
    (requested.quantity && quote.quantity && Number(requested.quantity) !== quote.quantity);
  if (mismatch) return {...capture, status: 'quote_selection_mismatch', reason: '当前规格或数量与任务不一致。'};
  return {...capture, quote};
}

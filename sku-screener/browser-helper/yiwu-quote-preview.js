// Read the selected Yiwugo variant and its visible purchase summary without editing the page.
function collectYiwugoQuotePreview(task, expectedUrl) {
  const page = new URL(location.href);
  const url = page.origin + page.pathname;
  const productId = ['www.yiwugo.com', 'yiwugo.com'].includes(page.hostname) &&
    page.pathname.match(/^\/product\/detail\/(\d+)\.html$/)?.[1];
  const checkout = ['www.yiwugo.com', 'yiwugo.com'].includes(page.hostname) &&
    page.pathname === '/neworder/immediateOrderConfirm.html';
  const capture = {schema_version: 'normal-browser-capture-v1', captured_at: new Date().toISOString(), url, status: 'ok'};
  if (expectedUrl && expectedUrl !== url) return {page_changed: true};
  if (page.protocol !== 'https:' || page.port || (!productId && !checkout)) {
    return {...capture, status: 'unsupported_quote_page', reason: '请在义乌购商品详情页读取报价。'};
  }

  const visible = node => Boolean(node?.getClientRects().length) && getComputedStyle(node).visibility === 'visible';
  const nodes = (root, selector) => [...root.querySelectorAll(selector)].filter(visible);
  const text = node => (node?.innerText || '').replace(/\s+/g, ' ').trim();
  const unique = values => [...new Set(values.filter(value => value !== null && value !== undefined))];
  const quantity = value => /^\d{1,8}$/.test(value || '') ? Number(value) : null;
  const cents = value => {
    const match = String(value).replaceAll(',', '').match(/^(\d{1,10})(?:\.(\d{1,2}))?$/);
    return match ? Number(match[1]) * 100 + Number((match[2] || '').padEnd(2, '0')) : null;
  };
  const money = value => (value / 100).toFixed(2);
  const optionName = value => value && value.length <= 120 && !/https?:|\d{11}|联系人|收货地址/.test(value) ? value : null;
  function extractCnRegion(rawText, strictOnly = false, allowProvince = false) {
    const src = String(rawText || '').trim();
    const prefix = strictOnly ? '^' : '(?:^|[\\s,，])';
    const end = strictOnly ? '$' : '';
    const sep = '[\\s,，/·>＞]*';
    const area = '[\\u3400-\\u9fff]{2,12}?(?:街道|区|县|镇|市|旗)';
    const provinces = '(黑龙江|内蒙古|广东|广西|浙江|江苏|福建|江西|湖南|湖北|河南|河北|山东|山西|陕西|甘肃|青海|四川|云南|贵州|安徽|辽宁|吉林|海南|宁夏|新疆|西藏)';
    const suffix = '(?:省|壮族自治区|回族自治区|维吾尔自治区|自治区)?';
    const suffixes = {广西: '壮族自治区', 内蒙古: '自治区', 宁夏: '回族自治区', 新疆: '维吾尔自治区', 西藏: '自治区'};
    const yiwu = new RegExp(prefix + '(?:浙江省?' + sep + ')?(?:金华市?' + sep + ')?义乌市?(?:' + sep + area + ')?' + end, 'u');
    if (yiwu.test(src)) return {province: '浙江省', city: '金华市', district: '义乌市'};
    const guangdong = src.match(new RegExp(prefix + '(?:广东省?' + sep + ')?(东莞|深圳)市?(?:' + sep + '(' + area + '))?' + end, 'u'));
    if (guangdong) return {province: '广东省', city: guangdong[1] + '市', district: guangdong[2] || null};
    const direct = src.match(new RegExp(prefix + '(北京|上海|天津|重庆)市?(?:' + sep + '\\1市?)?(?:' + sep + '(' + area + '))?' + end, 'u'));
    if (direct) return {province: direct[1] + '市', city: direct[1] + '市', district: direct[2] || null};
    const general = src.match(new RegExp(prefix + provinces + suffix + sep +
      '([\\u3400-\\u9fff]{2,10}?(?:市|自治州|地区|盟))(?:' + sep + '(' + area + '))?' + end, 'u'));
    if (general) return {province: general[1] + (suffixes[general[1]] || '省'), city: general[2], district: general[3] || null};
    const bareCity = allowProvince && src.match(new RegExp('^' + provinces + suffix + sep + '([\\u3400-\\u9fff]{2,8})$', 'u'));
    if (bareCity && !/(?:省|区|县|镇|街道)$/u.test(bareCity[2])) {
      return {province: bareCity[1] + (suffixes[bareCity[1]] || '省'), city: bareCity[2] + '市', district: null};
    }
    const province = allowProvince && src.match(new RegExp('^' + provinces + suffix + '$', 'u'))?.[1];
    return province ? {province: province + (suffixes[province] || '省'), city: null, district: null} : null;
  }

  function discountEvidence(value) {
    const labels = '已减|商品优惠|优惠金额|店铺优惠|平台优惠|优惠合计|优惠券|满减|立减';
    const amounts = unique([...value.matchAll(new RegExp('(?:' + labels + ')\\s*[:：]?\\s*[-−]?\\s*[¥￥]?\\s*([\\d,.]+)', 'gu'))]
      .map(match => cents(match[1])));
    const amount = amounts.length === 1 ? amounts[0] : null;
    const promotion = value.match(/首单|首购|首件|新人|新客|限时|满减/u)?.[0] ||
      (amount === null && value.match(new RegExp(labels, 'u'))?.[0]) || null;
    return {
      amount,
      text: promotion || (amount !== null ? '优惠金额：¥' + money(amount) : null),
    };
  }

  function checkoutPreview() {
    const canonicalProduct = link => {
      try {
        const href = new URL(link.href, location.href);
        const id = ['www.yiwugo.com', 'yiwugo.com'].includes(href.hostname) &&
          href.pathname.match(/^\/product\/detail\/(\d+)\.html$/)?.[1];
        return id ? {id, url: 'https://www.yiwugo.com/product/detail/' + id + '.html'} : null;
      } catch { return null; }
    };
    const links = nodes(document, 'a[href]').map(link => ({link, product: canonicalProduct(link)})).filter(item => item.product);
    const identities = unique(links.map(item => item.product.id));
    const identity = identities.length === 1 ? identities[0] : null;
    const productTitles = unique(links.filter(item => item.product.id === identity).map(item => text(item.link)).filter(Boolean));
    const shape = node => ({tag: String(node.tagName || '').toLowerCase(),
      class: typeof node.className === 'string' ? node.className.slice(0, 160) : ''});
    const ancestors = [];
    const rows = [];
    for (const {link, product} of links) {
      for (let node = link.parentElement, level = 0; node && level < 7 && node !== document.body; node = node.parentElement, level++) {
        const value = text(node);
        const localIds = unique(nodes(node, 'a[href]').map(canonicalProduct).filter(Boolean).map(item => item.id));
        const businessText = value.length <= 600 && !/收货地址|手机号|联系人|买家留言|\d{11}/.test(value) ? value : null;
        if (product.id === identity) ancestors.push({...shape(node), business_text: businessText});
        if (!identity || localIds.length !== 1 || localIds[0] !== identity || !businessText) continue;
        const withoutTitle = productTitles.reduce((value, title) => value.split(title).join(''), businessText).trim();
        const match = withoutTitle.match(/^(.{1,120}?)\s*[¥￥]\s*([\d,.]+)\s+(\d+)\s+[¥￥]\s*([\d,.]+)\s*$/);
        if (!match || !optionName(match[1].trim())) continue;
        rows.push({option: match[1].trim(), unit: cents(match[2]), quantity: quantity(match[3]), subtotal: cents(match[4])});
        break;
      }
    }
    const choices = unique(rows.map(row => JSON.stringify(row)));
    const row = choices.length === 1 ? JSON.parse(choices[0]) : null;
    // Inspect the confirmation text locally and retain only the labeled public amounts.
    const pageText = text(document.body);
    function labeled(label) {
      const values = unique([...pageText.matchAll(new RegExp('(?:^|\\s)' + label + '\\s*[:：]\\s*[¥￥]\\s*([\\d,.]+)(?![\\d,.]|\\s*元?\\s*起)', 'gu'))].map(match => cents(match[1])));
      return values.length === 1 ? values[0] : null;
    }
    const goods = labeled('商品合计');
    const pendingFreight = pageText.match(/(?:^|\s)运费合计\s*[:：]\s*(运费待议|运费另议|(?:运费)?到付)/u)?.[1];
    const explicitFree = /(?:^|\s)运费合计\s*[:：]\s*(?:包邮|免运费|免邮费)(?=$|[\s|｜])/u.test(pageText);
    const numericShipping = labeled('运费合计');
    const freightConflict = explicitFree && numericShipping !== null && numericShipping !== 0;
    const shipping = pendingFreight || freightConflict ? null : explicitFree ? 0 : numericShipping;
    const shippingText = pendingFreight ? '运费合计：' + pendingFreight :
      shipping !== null ? (explicitFree ? '运费合计：包邮' : '运费合计：¥' + money(shipping)) : null;
    const total = labeled('实付');
    const summaryStart = pageText.search(/商品合计\s*[:：]/u);
    const summaryEnd = pageText.indexOf('提交订单', Math.max(0, summaryStart));
    const discount = summaryStart < 0 ? discountEvidence('') :
      discountEvidence(pageText.slice(Math.max(0, summaryStart - 120), summaryEnd < 0 ? undefined : summaryEnd));
    const counts = unique([...pageText.matchAll(/共\s*(\d+)\s*件商品/gu)].map(match => quantity(match[1])));
    const count = counts.length === 1 ? counts[0] : null;

    const addressNodes = nodes(document, '.address-item.active,.address-item.selected,.address-item.checked,.address-list .active,[data-selected-shipping-address]');
    const selectedRadios = nodes(document, 'input[type="radio"]:checked');
    for (const radio of selectedRadios) {
      for (let node = radio.parentElement, level = 0; node && level < 4; node = node.parentElement, level++) {
        if (extractCnRegion(text(node))) { addressNodes.push(node); break; }
      }
    }
    let parsedRegions = addressNodes.map(node => extractCnRegion(text(node))).filter(Boolean);
    let selectionVerified = parsedRegions.length > 0;
    if (!parsedRegions.length) {
      parsedRegions = nodes(document, 'div,span,p,td,label')
        .map(node => text(node))
        .filter(value => value.length <= 80)
        .map(value => extractCnRegion(value, true))
        .filter(Boolean);
      selectionVerified = false;
    }
    const regionMap = new Map(parsedRegions.map(r => [Object.values(r).filter(Boolean).join(' '), r]));
    const regions = [...regionMap.keys()];
    const destination = regions.length === 1 ? regionMap.get(regions[0]) :
      {province: null, city: null, district: null};
    const addressShapes = [];
    for (const leaf of nodes(document, 'div,span,p,td,label').filter(node =>
      Boolean(extractCnRegion(text(node), true))).slice(0, 3)) {
      for (let node = leaf, level = 0; node && level < 4 && node !== document.body; node = node.parentElement, level++) {
        addressShapes.push({...shape(node),
          selected: node.getAttribute?.('aria-selected') === 'true' || node.getAttribute?.('aria-checked') === 'true',
          checked_radio_count: node.querySelectorAll('input[type="radio"]:checked').length});
      }
    }
    const matches = Boolean(identity && row && count === row.quantity && goods !== null && row.subtotal === goods);
    const amountsConsistent = !freightConflict && (shipping === null ? total === null || total >= goods : total === goods + shipping);
    const trustedAmounts = matches && amountsConsistent;
    const quote = {
      platform: 'yiwugo', product_id: identity, offer_id: identity,
      product_url: identity ? 'https://www.yiwugo.com/product/detail/' + identity + '.html' : null,
      sku_id: null, option_name: row?.option || null, quantity: row?.quantity ?? null,
      summary_quantity: count, only_selected_sku_nonzero: matches, confirmed_snapshot: false,
      unit_price_cny: row?.unit == null ? null : money(row.unit),
      checkout_amounts_consistent: amountsConsistent,
      goods_amount_cny: trustedAmounts ? money(goods) : null,
      goods_text: trustedAmounts ? '商品合计：¥' + money(goods) : null,
      shipping_fee_cny: trustedAmounts && shipping !== null ? money(shipping) : null,
      shipping_text: trustedAmounts ? shippingText : null,
      explicit_free_shipping: Boolean(trustedAmounts && explicitFree && shipping === 0),
      discount_cny: discount.amount === null ? null : money(discount.amount), discount_text: discount.text,
      destination, destination_text: regions.length === 1 ? regions[0] : '',
      destination_selection_verified: selectionVerified && regions.length === 1,
      stock_covers_quantity: null,
      source_type: 'authorized_order_preview', source: '义乌购确认订单页', observation_type: 'checkout_order_preview',
      summary_text: matches ? [
        '共' + count + '件商品', '商品合计：¥' + money(goods), shippingText,
        total !== null ? '实付：¥' + money(total) : null,
      ].filter(Boolean).join(' ') : null,
      total_amount_cny: trustedAmounts && shipping !== null && total !== null ? money(total) : null,
      goods_amount_basis: 'visible_checkout_goods_total',
    };
    return {...capture, quote, quote_diagnostics: {product_ids: identities,
      product_ancestors: ancestors.slice(0, 12), summary_quantity: count,
      goods_label_found: goods !== null, freight_label_found: shippingText !== null, payment_label_found: total !== null,
      address_selection_marker_found: selectionVerified, region_candidates: regions,
      address_ancestors: addressShapes}};
  }

  if (checkout) return checkoutPreview();
  const selectedRows = [];
  let invalidInput = false;
  for (const row of nodes(document, '.calculator .specification-box .item').slice(0, 300)) {
    const inputs = nodes(row, 'input.itemnum');
    if (!inputs.length) continue;
    const count = inputs.length === 1 ? quantity(inputs[0].value.trim() || '0') : null;
    if (count === null) invalidInput = true;
    if (!(count > 0)) continue;
    const option = optionName(text(row.querySelector('.name')));
    const amounts = unique(nodes(row, '.w-20 span').map(text).flatMap(value => {
      const match = value.match(/^[¥￥]\s*([\d,.]+)$/);
      return match ? [cents(match[1])] : [];
    }));
    const stock = text(row).match(/库存\s*(\d+)/)?.[1];
    selectedRows.push({option, quantity: count, unitCents: amounts.length === 1 ? amounts[0] : null,
      stock: stock === undefined ? null : quantity(stock), row});
  }
  const selected = !invalidInput && selectedRows.length === 1 ? selectedRows[0] : null;

  // The SSR state contains the public product-to-variant map. Extract only the matched ID.
  function selectedSku() {
    if (!selected?.option) return null;
    const identities = [];
    for (const script of document.querySelectorAll('script:not([src])')) {
      const raw = script.textContent || '';
      if (raw.length > 3_000_000 || !raw.includes('window.__INITIAL_STATE__')) continue;
      const json = raw.match(/^\s*window\.__INITIAL_STATE__\s*=\s*(\{[\s\S]*\})\s*;?\s*$/)?.[1];
      if (!json) continue;
      try {
        const state = JSON.parse(json);
        const product = state.products;
        if (String(product?.productDetailVO?.id) !== productId) continue;
        for (const sku of product.productPropertySkuBoList || []) {
          if (String(sku.productId) === productId && sku.propertyValues === selected.option &&
              /^\d{5,22}$/.test(String(sku.id)) &&
              (selected.unitCents === null || Number(sku.price) === selected.unitCents)) identities.push(String(sku.id));
        }
      } catch { /* Preserve the observed option if the public map is unavailable. */ }
    }
    return unique(identities).length === 1 ? identities[0] : null;
  }

  function summary() {
    const summaries = [];
    for (const node of nodes(document, '.calculator .total-box')) {
      const value = text(node);
      if (value.length > 600) continue;
      const count = value.match(/合计\s*(\d+)\s*[个件套包只组对箱卷把台片]/)?.[1];
      const total = value.match(/总计\s*[:：]\s*[¥￥]\s*([\d,.]+)(?![\d,.]|\s*起)/)?.[1];
      const totalCents = total === undefined ? null : cents(total);
      const freight = value.match(/[（(]\s*含运费\s*[:：]\s*([¥￥]?\s*[\d,.]+)\s*[）)]/)?.[1];
      const freightCents = freight === undefined ? null : cents(freight.replace(/[¥￥\s]/g, ''));
      const free = /[（(]\s*(?:免运费|包邮)\s*[）)]/.test(value);
      const pending = value.match(/运费待议|运费另议|(?:运费)?到付/u)?.[0] || null;
      const discount = discountEvidence(value);
      const fee = pending || (free && freightCents > 0) ? null : free ? 0 : freightCents;
      summaries.push({quantity: quantity(count), totalCents, fee, free: Boolean(free && fee === 0),
        goodsCents: fee !== null && totalCents !== null && totalCents >= fee ? totalCents - fee : null,
        discountCents: discount.amount, discountText: discount.text,
        evidence: value, pending});
    }
    const observed = unique(summaries.map(value => JSON.stringify(value)));
    return observed.length === 1 ? JSON.parse(observed[0]) : null;
  }

  function destination() {
    const destinations = unique(nodes(document, '.freight-box .ant-select-selection-selected-value').map(text).filter(Boolean));
    return extractCnRegion(destinations.join(' '), true, true) || {province: null, city: null, district: null};
  }

  const totals = summary();
  const address = destination();
  const matches = Boolean(selected && totals && selected.quantity === totals.quantity);
  let shippingText = matches ? totals.pending : null;
  if (matches && totals.fee !== null) {
    shippingText = totals.free ? '免运费' : '运费 ¥' + money(totals.fee);
  }
  const quote = {
    platform: 'yiwugo', product_id: productId, offer_id: productId, sku_id: selectedSku(),
    option_name: selected?.option || null, quantity: selected?.quantity ?? null,
    summary_quantity: totals?.quantity ?? null, only_selected_sku_nonzero: matches,
    confirmed_snapshot: false, unit_price_cny: selected?.unitCents == null ? null : money(selected.unitCents),
    goods_amount_cny: matches && totals.goodsCents !== null ? money(totals.goodsCents) : null,
    goods_text: matches && totals.goodsCents !== null ? '商品金额 ¥' + money(totals.goodsCents) : null,
    shipping_fee_cny: matches && totals.fee !== null ? money(totals.fee) : null,
    shipping_text: shippingText,
    explicit_free_shipping: Boolean(matches && totals.free),
    discount_cny: matches && totals.discountCents !== null ? money(totals.discountCents) : null,
    discount_text: matches ? totals.discountText : null,
    destination: address, destination_text: Object.values(address).filter(Boolean).join(' '),
    stock_covers_quantity: selected?.stock == null ? null : selected.stock >= selected.quantity,
    source_type: 'authorized_order_preview', source: '义乌购商品页订购汇总',
    observation_type: 'supplier_detail_order_summary',
    summary_text: totals?.evidence || null,
    total_amount_cny: matches && totals.fee !== null && totals.totalCents !== null ? money(totals.totalCents) : null,
    goods_amount_basis: 'visible_total_minus_explicit_included_freight',
  };
  const context = task?.context || {};
  if ((context.offer_id && String(context.offer_id) !== productId) ||
      (context.quantity && quote.quantity && Number(context.quantity) !== quote.quantity) ||
      (context.sku_id && quote.sku_id && String(context.sku_id) !== quote.sku_id)) {
    return {...capture, status: 'quote_selection_mismatch', reason: '当前规格或数量与任务不一致。'};
  }
  return {...capture, quote};
}

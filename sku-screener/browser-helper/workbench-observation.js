// Prepare only observations whose page and selected variant are bound to the evidence.
const workbenchShopeeMarkets = new Map([
  ['shopee.sg', 'SG'], ['shopee.com.my', 'MY'], ['shopee.ph', 'PH'],
  ['shopee.co.th', 'TH'], ['shopee.vn', 'VN'],
]);
const workbenchMarkets = new Set(workbenchShopeeMarkets.values());

function detectWorkbenchProduct(rawUrl) {
  let page;
  try {
    page = new URL(rawUrl);
  } catch {
    return null;
  }
  if (page.protocol !== 'https:' || page.username || page.password || page.port) return null;
  const hostname = page.hostname;
  const path = page.pathname.replace(/\/$/, '');
  const address = page.origin + path;
  const shopeeHost = hostname.replace(/^(?:www|m)\./, '');
  const shopeeMarket = workbenchShopeeMarkets.get(shopeeHost);
  if (shopeeMarket) {
    const match = path.match(/^\/product\/(\d+)\/(\d+)$/) || path.match(/^\/[^/]*-i\.(\d+)\.(\d+)$/);
    if (match) {
      return {
        kind: 'overseas', platform: 'shopee', market: shopeeMarket,
        url: 'https://' + shopeeHost + '/product/' + match[1] + '/' + match[2],
      };
    }
  }
  const subMatch = hostname.match(/^shop-([a-z]{2})\.tiktok\.com$/i);
  if (subMatch || hostname === 'shop.tiktok.com' || hostname === 'www.tiktok.com' || hostname === 'm.tiktok.com') {
    const tiktokPath = (hostname === 'www.tiktok.com' || hostname === 'm.tiktok.com') && path.startsWith('/shop/')
      ? path.slice(5)
      : (subMatch || hostname === 'shop.tiktok.com' ? path : '');
    const match = tiktokPath.match(/^\/(?:([a-z]{2})\/)?(?:pdp\/(?:[^/]+\/|[^/]*-)?|view\/product\/)(\d+)$/i);
    const regions = page.searchParams.getAll('region');
    const markets = new Set([match?.[1], subMatch?.[1]].filter(Boolean).concat(regions)
      .map(value => value.trim().toUpperCase()));
    if (match && markets.size <= 1 && [...markets].every(market => workbenchMarkets.has(market))) {
      const [market] = markets;
      const url = regions.length ? address + '?region=' + market : address;
      return {kind: 'overseas', platform: 'tiktok', ...(market ? {market} : {}), url};
    }
  }
  if (hostname === 'detail.1688.com') {
    const offer = path.match(/^\/offer\/(\d+)\.html$/)?.[1];
    if (offer) return {kind: 'supplier', platform: '1688', offer_id: offer, url: address};
  }
  if (hostname === 'www.yiwugo.com' || hostname === 'yiwugo.com') {
    const offer = path.match(/^\/product\/detail\/(\d+)\.html$/)?.[1];
    if (offer) {
      return {kind: 'supplier', platform: 'yiwugo', offer_id: offer, url: 'https://www.yiwugo.com' + path};
    }
    if (path === '/neworder/immediateOrderConfirm.html') {
      return {kind: 'supplier', platform: 'yiwugo', checkout: true, url: address};
    }
  }
  return null;
}

function workbenchRequiredText(value, label, maximum) {
  const normalized = typeof value === 'string' ? value.trim().replace(/\s+/gu, ' ') : '';
  if (!normalized || normalized.length > maximum) {
    throw Error('请填写' + label + '（最多 ' + maximum + ' 字）。');
  }
  return normalized;
}

function workbenchInteger(value, label, minimum, maximum) {
  if (!['number', 'string'].includes(typeof value) || !/^\d{1,10}$/.test(String(value).trim())) {
    throw Error(label + '必须为整数。');
  }
  const number = Number(value);
  if (number < minimum || number > maximum) throw Error(label + '超出允许范围。');
  return number;
}

function workbenchMoneyCents(value, label, minimum = 1n) {
  const amount = ['number', 'string'].includes(typeof value) &&
    String(value).trim().normalize('NFKC').match(/^(\d{1,10})(?:\.(\d{1,2}))?$/u);
  if (!amount) throw Error(label + '必须是单一金额，最多两位小数。');
  const cents = BigInt(amount[1]) * 100n + BigInt((amount[2] || '').padEnd(2, '0'));
  if (cents < minimum) throw Error(label + '必须大于零。');
  return cents;
}

function workbenchMoneyText(cents) {
  return String(cents / 100n) + '.' + String(cents % 100n).padStart(2, '0');
}

function workbenchDestinationRegion(quote) {
  if (quote.destination_selection_verified === false ||
      (quote.observation_type === 'checkout_order_preview' && quote.destination_selection_verified !== true)) {
    return null;
  }
  const {destination} = quote;
  if (!destination || typeof destination !== 'object') return null;
  const regionNames = [
    [destination.province, /^[\u3400-\u9fff]{1,18}(?:省|市|自治区)$/u],
    [destination.city, /^[\u3400-\u9fff]{1,18}(?:市|自治州|地区|盟)$/u],
    [destination.district, /^[\u3400-\u9fff]{1,18}(?:市|区|县|镇|街道|旗)$/u],
  ];
  return regionNames.map(([value, pattern]) => typeof value === 'string' && pattern.test(value.trim())
    ? value.trim() : '').filter(Boolean).join(' ') || null;
}

function readWorkbenchSupplierQuote(rawUrl, preview) {
  const page = detectWorkbenchProduct(rawUrl);
  const readPage = detectWorkbenchProduct(preview?.url);
  const quote = preview?.quote;
  if (page?.kind !== 'supplier' || readPage?.platform !== page.platform || readPage.url !== page.url ||
      preview.status !== 'ok' || quote?.confirmed_snapshot !== true || quote.source_type !== 'authorized_order_preview') {
    throw Error('请选定一个采购规格和数量，等订购汇总稳定后重新读取。');
  }
  if (quote.only_selected_sku_nonzero !== true || quote.stock_covers_quantity === false) {
    throw Error('请确认只选择一个有足够库存的规格，且订购汇总与所选数量一致。');
  }
  const source = page.checkout ? 'checkout_order_preview' : 'supplier_detail_order_summary';
  const product = page.checkout ? detectWorkbenchProduct(quote.product_url) : page;
  if (quote.observation_type !== source || !product?.offer_id || product.platform !== page.platform ||
      String(quote.offer_id) !== product.offer_id) {
    throw Error('未能把采购汇总与当前商品编号绑定。');
  }
  if ((quote.discount_cny != null && workbenchMoneyCents(quote.discount_cny, '优惠金额', 0n) > 0n) ||
      /首单|首购|首件|新人|新客|限时|满减/u.test(quote.discount_text || '') ||
      (quote.discount_cny == null && /已减|商品优惠|优惠金额|店铺优惠|平台优惠|优惠合计|优惠券|立减/u.test(quote.discount_text || ''))) {
    throw Error('当前预览含促销优惠，请核对并读取常态采购价。');
  }
  if (source === 'checkout_order_preview' && quote.checkout_amounts_consistent === false) {
    throw Error('结算实付金额与商品金额、运费无法核对，请检查订单汇总。');
  }
  const quantity = workbenchInteger(quote.quantity, '采购预览数量', 1, 100000000);
  if (quote.summary_quantity !== quantity) throw Error('订购汇总与所选数量不一致。');
  const goods = workbenchMoneyCents(quote.goods_amount_cny, '采购货款');
  const observedUnit = quote.unit_price_cny == null || quote.unit_price_cny === '' ? null :
    workbenchMoneyCents(quote.unit_price_cny, '所选规格单价');
  const unit = observedUnit ?? (page.platform === '1688' && goods % BigInt(quantity) === 0n ?
    goods / BigInt(quantity) : null);
  if (unit === null || unit <= 0n || unit * BigInt(quantity) !== goods) {
    throw Error('所选规格单价、数量与货款无法核对，请检查订购汇总。');
  }
  const variantId = /^\d{5,22}$/.test(quote.sku_id || '') ? String(quote.sku_id) : null;
  const variant = workbenchRequiredText(quote.option_name || (variantId && 'SKU ' + variantId), '采购规格', 160);
  const freight = quote.shipping_fee_cny == null || quote.shipping_fee_cny === '' ? null :
    workbenchMoneyCents(quote.shipping_fee_cny, '预览运费', 0n);
  const freightText = typeof quote.shipping_text === 'string' && quote.shipping_text.trim()
    ? quote.shipping_text.trim().slice(0, 120) : null;
  const destination = workbenchDestinationRegion(quote);
  const explicitFree = quote.explicit_free_shipping === true;
  const freightStr = freight !== null && freight > 0n ? workbenchMoneyText(freight) : (explicitFree ? '0.00' : null);
  return {
    url: product.url, variant, piece_price_cny: workbenchMoneyText(unit), quote_quantity: quantity,
    goods_amount_cny: workbenchMoneyText(goods), quote_source: source,
    ...(variantId ? {variant_id: variantId} : {}),
    ...(freightStr !== null ? {quote_freight_cny: freightStr} : {}),
    ...(freightText ? {quote_freight_text: freightText} : {}),
    ...(destination ? {quote_destination: destination} : {}),
    ...(explicitFree ? {quote_explicit_free_shipping: true} : {}),
  };
}

function prepareWorkbenchObservation(rawUrl, fields, capturedPreview) {
  const page = detectWorkbenchProduct(rawUrl);
  if (!page) throw Error('请打开支持站点的商品详情页。');
  if (fields?.confirmed !== true) throw Error('请先确认当前规格、数量及价格。');
  const title = workbenchRequiredText(fields.title, '商品标题', 500);
  const observation = {confirmed: true, kind: page.kind, platform: page.platform, url: page.url, title};
  if (page.kind === 'supplier') {
    const quote = readWorkbenchSupplierQuote(rawUrl, capturedPreview);
    const hasMoq = fields.moq_pieces != null && String(fields.moq_pieces).trim() !== '';
    return {
      ...observation, ...quote,
      moq_pieces: hasMoq ? workbenchInteger(fields.moq_pieces, '起订量', 1, quote.quote_quantity) : quote.quote_quantity,
      moq_basis: hasMoq ? 'operator_confirmed' : 'quoted_quantity',
    };
  }
  const selectedMarket = typeof fields.market === 'string' ? fields.market.trim().toUpperCase() : '';
  if (page.market && selectedMarket && page.market !== selectedMarket) {
    throw Error('选择的站点和商品链接不一致。');
  }
  const market = page.market || selectedMarket;
  if (!workbenchMarkets.has(market)) throw Error('请按商品页实际币种确认站点。');
  const variant = workbenchRequiredText(fields.variant, '当前可购买规格', 160);
  const priceCents = workbenchMoneyCents(fields.price_local, '当前规格售价');
  if (market === 'VN' && priceCents % 100n !== 0n) throw Error('越南盾售价请输入整数。');
  const price = workbenchMoneyText(priceCents);
  let monthlySales = {};
  if (fields.monthly_sales != null && String(fields.monthly_sales).trim() !== '') {
    if (fields.monthly_sales_confirmed !== true) throw Error('请确认销量为近 30 天或月销量。');
    monthlySales = {
      monthly_sales: workbenchInteger(fields.monthly_sales, '月销量', 0, 2147483647),
      monthly_sales_confirmed: true,
    };
  }
  return {...observation, market, variant, price_local: price, ...monthlySales};
}

if (typeof module !== 'undefined') {
  module.exports = {detectWorkbenchProduct, prepareWorkbenchObservation, readWorkbenchSupplierQuote};
}

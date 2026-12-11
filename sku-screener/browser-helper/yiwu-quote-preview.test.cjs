const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const {readWorkbenchSupplierQuote} = require('./workbench-observation.js');

const parser = fs.readFileSync(path.join(__dirname, 'yiwu-quote-preview.js'), 'utf8');
const url = 'https://www.yiwugo.com/product/detail/984173327.html';

function element(innerText = '', queries = {}) {
  return {
    innerText,
    getClientRects: () => [1],
    querySelectorAll(selector) { return queries[selector] || []; },
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; },
  };
}

function collect({summary = '合计 10 个 总计：¥67.00 (含运费：9)', province = '广东', count = '10', mixed = false} = {}) {
  const makeRow = (option, value, price, stock) => element(`${option} ¥${price} 库存${stock}`, {
    'input.itemnum': [{...element(), value}],
    '.name': [element(option)], '.w-20 span': [element('¥' + price), element('库存' + stock)],
  });
  const rows = [makeRow('金属款蓝色5CM', count, '5.80', 20995), makeRow('金属款橙色5CM', mixed ? '1' : '0', '5.80', 18783)];
  const state = {products: {productDetailVO: {id: 984173327}, productPropertySkuBoList: [
    {id: 515836920, productId: 984173327, propertyValues: '金属款蓝色5CM', price: 580},
    {id: 515836921, productId: 984173327, propertyValues: '金属款橙色5CM', price: 580},
  ]}};
  const script = {textContent: ' window.__INITIAL_STATE__= ' + JSON.stringify(state) + ';'};
  const document = element('运费免运费 快递¥6起', {
    '.calculator .specification-box .item': rows,
    '.calculator .total-box': summary ? [element(summary)] : [],
    '.freight-box .ant-select-selection-selected-value': [element(province)],
    'script:not([src])': [script],
  });
  return vm.runInNewContext(parser + '\ncollectYiwugoQuotePreview(null, "' + url + '");', {
    URL, document, location: {href: url + '?loc=35'}, getComputedStyle: () => ({visibility: 'visible'}),
  }).quote;
}

test('binds the real Yiwugo metal-blue variant, quantity, and included Guangdong freight', () => {
  const quote = collect();
  assert.equal(quote.offer_id, '984173327');
  assert.equal(quote.sku_id, '515836920');
  assert.equal(quote.option_name, '金属款蓝色5CM');
  assert.equal(quote.quantity, 10);
  assert.equal(quote.unit_price_cny, '5.80');
  assert.equal(quote.total_amount_cny, '67.00');
  assert.equal(quote.goods_amount_cny, '58.00');
  assert.equal(quote.shipping_fee_cny, '9.00');
  assert.equal(quote.destination.province, '广东省');
  assert.equal(quote.destination.city, null);
  assert.equal(quote.explicit_free_shipping, false);
  assert.equal(quote.confirmed_snapshot, false);
});

test('keeps default Zhejiang visible zero freight bound only to Zhejiang', () => {
  const quote = collect({province: '浙江', summary: '合计 10 个 总计：¥58.00 (免运费)'});
  assert.equal(quote.shipping_fee_cny, '0.00');
  assert.equal(quote.destination.province, '浙江省');
  assert.equal(quote.destination.city, null);
  assert.equal(quote.explicit_free_shipping, true);
});

test('does not use starting-price or hidden free-shipping badges as the selected freight', () => {
  for (const summary of ['', '合计 10 个 总计：¥58.00', '合计 10 个 总计：¥58.00 (运费待议)']) {
    const quote = collect({summary});
    assert.equal(quote.shipping_fee_cny, null);
    assert.equal(quote.goods_amount_cny, null);
    assert.equal(quote.total_amount_cny, null);
  }
  assert.equal(collect({summary: '合计 10 个 总计：¥58.00 (运费待议)'}).shipping_text, '运费待议');
});

test('keeps mixed selections and stale totals out of a single-variant quote', () => {
  assert.equal(collect({mixed: true}).quantity, null);
  const stale = collect({count: '30'});
  assert.equal(stale.summary_quantity, 10);
  assert.equal(stale.quantity, 30);
  assert.equal(stale.goods_amount_cny, null);
  assert.equal(stale.shipping_fee_cny, null);
});

function checkoutCapture({multipleProducts = false, markedAddress = true, negotiableFreight = false,
  regionText = '广东省,东莞市,洪梅镇', checkoutSummary} = {}) {
  const productId = negotiableFreight ? '926387648' : '984173327';
  const productUrl = 'https://www.yiwugo.com/product/detail/' + productId + '.html';
  const title = negotiableFreight ? '封箱器胶带打包器4.8cm宽度铁质加厚,刀头不锈钢' :
    '批发升级款金属透明胶带切割器5CM6CM马卡龙封箱器快递物流打包机';
  const imageLink = {...element(), href: productUrl};
  const titleLink = {...element(title), href: productUrl};
  const selection = negotiableFreight ? '尺码:红色 ¥ 4.00 10 ¥ 40.00' : '金属款蓝色5CM ¥ 5.80 10 ¥ 58.00';
  const row = {...element(title + ' ' + selection, {'a[href]': [imageLink, titleLink]}), tagName: 'DIV', className: 'order-product'};
  imageLink.parentElement = row;
  titleLink.parentElement = row;
  const address = element('用户姓名 13800000000 ' + regionText + ' 跨境集运分拨仓');
  const leafAddress = element(regionText);
  const summary = checkoutSummary ?? (negotiableFreight ? '小计（不含运费）：¥40.00 运费待议 商品合计：¥40.00 运费合计：运费待议 实付：¥40.00' :
    '小计（不含运费）：¥58.00 运费：¥9.00 商品合计：¥58.00 运费合计：¥9.00 实付：¥67.00');
  const body = element('用户姓名 13800000000 ' + regionText + ' ' + title + ' ' + selection +
    ' 买家留言 共10件商品 ' + summary + ' 提交订单');
  row.parentElement = body;
  const productLinks = [imageLink, titleLink];
  if (multipleProducts) productLinks.push({...element('另一个商品'), href: 'https://www.yiwugo.com/product/detail/926869419.html'});
  const document = {...element('', {
    'a[href]': productLinks,
    '.address-item.active,.address-item.selected,.address-item.checked,.address-list .active,[data-selected-shipping-address]': markedAddress ? [address] : [],
    'input[type="radio"]:checked': [],
    'div,span,p,td,label': [leafAddress],
  }), body};
  const checkoutUrl = 'https://www.yiwugo.com/neworder/immediateOrderConfirm.html';
  return vm.runInNewContext(parser + '\ncollectYiwugoQuotePreview(null, "' + checkoutUrl + '");', {
    URL, document, location: {href: checkoutUrl + '?isBuyNow=true'}, getComputedStyle: () => ({visibility: 'visible'}),
  });
}

test('reads the observed single-product confirmation layout without exporting recipient details', () => {
  const result = checkoutCapture();
  const quote = result.quote;
  assert.equal(quote.observation_type, 'checkout_order_preview');
  assert.equal(quote.product_url, 'https://www.yiwugo.com/product/detail/984173327.html');
  assert.equal(quote.option_name, '金属款蓝色5CM');
  assert.equal(quote.quantity, 10);
  assert.equal(quote.unit_price_cny, '5.80');
  assert.equal(quote.goods_amount_cny, '58.00');
  assert.equal(quote.shipping_fee_cny, '9.00');
  assert.equal(quote.total_amount_cny, '67.00');
  assert.equal(quote.destination.district, '洪梅镇');
  assert.equal(quote.destination_selection_verified, true);
  assert.equal(quote.sku_id, null);
  assert.doesNotMatch(JSON.stringify(result), /13800000000|用户姓名|买家留言/);
});

test('supports Yiwu and Shenzhen transit warehouse addresses on Yiwugo checkout', () => {
  const preview = checkoutCapture({regionText: '浙江省,金华市,义乌市'});
  const yiwu = preview.quote;
  assert.deepEqual({...yiwu.destination}, {province: '浙江省', city: '金华市', district: '义乌市'});
  assert.equal(yiwu.destination_selection_verified, true);
  const workbenchQuote = readWorkbenchSupplierQuote(preview.url, {...preview, quote: {...yiwu, confirmed_snapshot: true}});
  assert.equal(workbenchQuote.quote_destination, '浙江省 金华市 义乌市');
  assert.equal(workbenchQuote.quote_freight_cny, '9.00');

  const sz = checkoutCapture({regionText: '广东省,深圳市,宝安区'}).quote;
  assert.deepEqual({...sz.destination}, {province: '广东省', city: '深圳市', district: '宝安区'});
  assert.equal(sz.destination_selection_verified, true);
});

test('relays a selected Yiwu detail destination and validates checkout totals and promotions', () => {
  const detailQuote = collect({province: '浙江省义乌市稠城街道'});
  assert.equal(detailQuote.destination_text, '浙江省 金华市 义乌市');
  assert.equal(collect({province: '四川省成都市武侯区'}).destination_text, '四川省 成都市 武侯区');
  assert.equal(collect({province: '广东广州'}).destination_text, '广东省 广州市');
  const detailUrl = 'https://www.yiwugo.com/product/detail/984173327.html';
  const payload = readWorkbenchSupplierQuote(detailUrl, {url: detailUrl, status: 'ok', quote: {...detailQuote, confirmed_snapshot: true}});
  assert.equal(payload.quote_destination, '浙江省 金华市 义乌市');
  const checkout = summary => checkoutCapture({checkoutSummary: summary});
  const read = preview => readWorkbenchSupplierQuote(preview.url,
    {...preview, quote: {...preview.quote, confirmed_snapshot: true}});

  const free = checkout('商品合计：¥58.00 运费合计：包邮 实付：¥58.00');
  assert.equal(read(free).quote_freight_cny, '0.00');
  assert.equal(free.quote.explicit_free_shipping, true);
  const bareZero = checkout('商品合计：¥58.00 运费合计：¥0.00 实付：¥58.00');
  assert.equal(bareZero.quote.explicit_free_shipping, false);
  assert.equal(read(bareZero).quote_freight_cny, undefined);
  const mismatch = checkout('商品合计：¥58.00 运费合计：¥9.00 实付：¥66.00');
  assert.equal(mismatch.quote.total_amount_cny, null);
  assert.throws(() => read(mismatch), /实付金额/);
  const pendingShortfall = checkout('商品合计：¥58.00 运费合计：运费待议 实付：¥54.00');
  assert.throws(() => read(pendingShortfall), /实付金额/);
  const promo = checkout('商品合计：¥58.00 平台优惠：¥1.00 店铺优惠：¥2.00 运费合计：¥9.00 实付：¥64.00');
  assert.throws(() => read(promo), /促销优惠/);
  const contiguous = checkoutCapture({regionText: '广东深圳市南山区'});
  assert.equal(read(contiguous).quote_destination, '广东省 深圳市 南山区');
});

test('confirmation fallback marks address selection uncertain and rejects multiple products', () => {
  const preview = checkoutCapture({markedAddress: false});
  assert.equal(preview.quote.destination_selection_verified, false);
  const workbenchQuote = readWorkbenchSupplierQuote(preview.url, {...preview, quote: {...preview.quote, confirmed_snapshot: true}});
  assert.equal(workbenchQuote.quote_destination, undefined);
  const mixed = checkoutCapture({multipleProducts: true}).quote;
  assert.equal(mixed.product_id, null);
  assert.equal(mixed.quantity, null);
  assert.equal(mixed.goods_amount_cny, null);
});

test('keeps the confirmed goods and visible payment when merchant freight is negotiable', () => {
  const result = checkoutCapture({negotiableFreight: true});
  const quote = result.quote;
  assert.equal(quote.product_id, '926387648');
  assert.equal(quote.quantity, 10);
  assert.equal(quote.goods_amount_cny, '40.00');
  assert.equal(quote.shipping_fee_cny, null);
  assert.equal(quote.shipping_text, '运费合计：运费待议');
  assert.equal(quote.total_amount_cny, null);
  assert.equal(quote.explicit_free_shipping, false);
  assert.match(quote.summary_text, /共10件商品 商品合计：¥40.00 运费合计：运费待议 实付：¥40.00/);
});

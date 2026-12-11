const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');
const {readWorkbenchSupplierQuote} = require('./workbench-observation.js');

const parser = readFileSync(join(__dirname, 'quote-preview.js'), 'utf8');
const url = 'https://detail.1688.com/offer/581813552310.html';

// Model only the DOM access used by the parser. The compact order-region text
// and read-only controls come from the Huajie quote screenshots and SKU snippet.
function node(innerText = '', attrs = {}, queries = {}) {
  return {
    innerText,
    parentElement: null,
    getAttribute: name => attrs[name] ?? null,
    getClientRects: () => [1],
    matches: selector => selector === '.expand-view-item',
    querySelectorAll(selector) {
      return queries[Object.keys(queries).find(key => selector.includes(key))] || [];
    },
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; },
  };
}

function capture({quantity = 10, summaryQuantity = quantity, unit = 16, summary = '',
                   otherQuantity = 0, skuId, address = '广东省 东莞市 洪梅镇'} = {}) {
  const body = node('首单减1元且免运费 运费¥3起');
  const button = node('立即下单');
  const orderSummary = node(`已选${otherQuantity ? 2 : 1}款${summaryQuantity}套${summary}\n立即下单`);
  button.parentElement = orderSummary;
  orderSummary.parentElement = body;
  const skuList = node(`规格\n${quantity}\n3层\n颜色`);
  const row = (color, count, id) => {
    const label = node(color);
    const price = node(`¥${unit}`);
    const stock = node(color === '紫色' ? '库存9372套' : '库存9109套');
    const input = {...node(), value: String(count)};
    const result = node('', id ? {'data-sku-id': id} : {}, {
      'input[role="spinbutton"]': [input], '.item-label': [label],
      '.item-price-stock': [price], 'od-text[i18n="sku-stock"]': [stock],
    });
    result.parentElement = skuList;
    stock.parentElement = result;
    return {result, stock};
  };
  const purple = row('紫色', quantity, skuId);
  const blue = row('蓝色', otherQuantity);
  const document = {
    ...node('', {}, {
      'button,a': [button], '.expand-view-list': [purple.result, blue.result],
      'od-text[i18n="sku-stock"]': [purple.stock, blue.stock],
      'a.recieve-address': [node(address)],
    }), body,
  };
  return vm.runInNewContext(`${parser}\ncollectQuotePreview(null, '${url}');`, {
    document, location: {href: url + '?hotSaleSkuId=99999999'}, URL,
    getComputedStyle: () => ({visibility: 'visible'}),
  }).quote;
}

test('keeps 10-unit and 30-unit promotional summaries as separate observed quotes', () => {
  const ten = capture({summary: '商品金额: ¥159 已减¥1.00 包邮'});
  const thirty = capture({quantity: 30, unit: 15, summary: '商品金额: ¥449 已减¥1.00 包邮'});
  assert.equal(ten.option_name, '3层 > 紫色');
  assert.equal(ten.sku_id, null); // The URL's hot-sale SKU is not the observed selected row.
  assert.equal(ten.quantity, 10);
  assert.equal(ten.summary_quantity, 10);
  assert.equal(ten.goods_amount_cny, '159');
  assert.equal(thirty.quantity, 30);
  assert.equal(thirty.goods_amount_cny, '449');
  for (const quote of [ten, thirty]) {
    assert.equal(quote.discount_cny, '1.00');
    assert.equal(quote.shipping_text, '包邮');
    assert.equal(quote.shipping_fee_cny, '0');
    assert.equal(quote.explicit_free_shipping, true);
    assert.equal(quote.destination_text, '广东省 东莞市 洪梅镇');
    assert.equal(quote.confirmed_snapshot, false);
  }
});

test('reads a paid fee bound to the selected DOM SKU and omits unrelated address text', () => {
  const quote = capture({summary: ' 商品金额：￥160 另需运费：￥6.60', skuId: '5709569851346',
    address: '客户姓名 13900000000 广东省东莞市洪梅镇望沙路115号'});
  assert.equal(quote.sku_id, '5709569851346');
  assert.equal(quote.destination_text, '广东省 东莞市 洪梅镇');
  assert.equal(quote.goods_text, '商品金额：￥160');
  assert.equal(quote.shipping_fee_cny, '6.60');
  assert.equal(quote.shipping_text, '另需运费：￥6.60');
  assert.equal(quote.explicit_free_shipping, false);
  assert.equal(quote.stock_covers_quantity, true);
  const workbenchQuote = readWorkbenchSupplierQuote(url, {url, status: 'ok', quote: {...quote, confirmed_snapshot: true}});
  assert.equal(workbenchQuote.quote_destination, '广东省 东莞市 洪梅镇');
  assert.equal(workbenchQuote.quote_freight_cny, '6.60');
  assert.doesNotMatch(JSON.stringify(workbenchQuote), /客户姓名|13900000000|望沙路/);
});

test('ignores the top-page from-price and suppresses quotes with conflicting freight or quantities', () => {
  assert.equal(capture({summary: ' 商品金额：¥160'}).shipping_fee_cny, null);
  assert.equal(capture({summary: ' 商品金额：¥160 运费¥3起'}).shipping_fee_cny, null);
  assert.equal(capture({summary: ' 商品金额：¥160 运费¥3 包邮'}).shipping_fee_cny, null);
  assert.equal(capture({summary: ' 商品金额：¥160 运费¥3', summaryQuantity: 30}).goods_amount_cny, null);
  assert.equal(capture({summary: ' 商品金额：¥160 运费¥3', otherQuantity: 1}).only_selected_sku_nonzero, false);
});

test('retains the promotion marker when the displayed discount amount is ambiguous', () => {
  const quote = capture({summary: ' 商品金额：¥158 已减¥1 已减¥2 包邮'});
  assert.equal(quote.discount_cny, null);
  assert.equal(quote.discount_text, '已减');
});

test('relays selected city addresses without a province suffix and rejects ambiguous offers', () => {
  for (const [address, region] of [
    ['广东深圳市宝安区', '广东省 深圳市 宝安区'],
    ['广东深圳南山区', '广东省 深圳市 南山区'],
    ['浙江金华义乌', '浙江省 金华市 义乌市'],
  ]) {
    const quote = capture({summary: '商品金额：¥160 运费 ¥8', address});
    const payload = readWorkbenchSupplierQuote(url, {url, status: 'ok', quote: {...quote, confirmed_snapshot: true}});
    assert.equal(payload.quote_destination, region);
  }
  const promo = capture({summary: '商品金额：¥160 商品优惠 ¥1 优惠金额 ¥2 运费 ¥8'});
  assert.throws(() => readWorkbenchSupplierQuote(url, {url, status: 'ok', quote: {...promo, confirmed_snapshot: true}}), /促销优惠/);
  const negative = capture({summary: '商品金额：¥160 店铺优惠¥0.00 平台优惠-¥5.00 运费 ¥8'});
  assert.throws(() => readWorkbenchSupplierQuote(url, {url, status: 'ok', quote: {...negative, confirmed_snapshot: true}}), /促销优惠/);
  const zero = capture({summary: '商品金额：¥160 运费 ¥0.00'});
  assert.equal(zero.explicit_free_shipping, false);
  assert.equal(readWorkbenchSupplierQuote(url, {url, status: 'ok', quote: {...zero, confirmed_snapshot: true}}).quote_freight_cny, undefined);
  assert.equal(capture({summary: '商品金额：¥160 运费 5元起'}).shipping_fee_cny, null);
});

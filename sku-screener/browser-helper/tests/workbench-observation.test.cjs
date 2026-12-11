const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const {
  detectWorkbenchProduct, prepareWorkbenchObservation, readWorkbenchSupplierQuote,
} = require('../workbench-observation.js');

const url1688 = 'https://detail.1688.com/offer/689462523523.html';
const overseasFields = {title: 'Cable clip', variant: 'White / 3 pack', price_local: '12.80', confirmed: true};
const supplierFields = {title: '3 层理线夹', confirmed: true, moq_pieces: 10};

test('1688 tier scan skips layout reads on unrelated containers', () => {
  const parser = fs.readFileSync(path.join(__dirname, '../collect.js'), 'utf8');
  const url = 'https://detail.1688.com/offer/689462523523.html';
  const unrelated = [
    {textContent: '品牌简介'},
    {textContent: '商品详情'.repeat(500) + ' ¥5 10件起批'},
  ];
  for (const node of unrelated) {
    Object.defineProperty(node, 'innerText', {get: () => assert.fail('Unrelated container forced a layout read')});
  }
  const tier = {textContent: '¥4.50 10件起批', innerText: '¥4.50 10件起批'};
  const document = {
    title: '理线夹', body: {}, getElementById: () => null, querySelector: () => null,
    querySelectorAll: selector => selector.includes('price-column') ? [...unrelated, tier] : [],
  };
  const task = {url, kind: 'supplier_detail', platform: '1688', context: {}};
  const collected = vm.runInNewContext(parser + '\ncollectPage(task, task.url);', {
    URL, window: {}, location: {href: url}, document, task,
  });
  assert.equal(collected.status, 'ok');
  assert.deepEqual(Array.from(collected.supplier_overview.ladder_prices, tier => ({...tier})), [
    {min_qty: 10, price_cny: '4.50'},
  ]);
});

test('legacy TikTok search cards preserve the scoped storefront across host aliases', () => {
  const parser = fs.readFileSync(path.join(__dirname, '../collect.js'), 'utf8');
  const url = 'https://shop-my.tiktok.com/s?q=clip';
  const links = [
    'https://shop-my.tiktok.com/pdp/111111111111111',
    'https://www.tiktok.com/shop/pdp/222222222222222',
    'https://shop-sg.tiktok.com/my/pdp/333333333333333',
  ].map(href => ({
    href, innerText: 'Cable clip RM 10.00', closest: () => null,
    querySelector: selector => selector === 'img' ? {alt: 'Cable clip'} : null,
  }));
  const root = {querySelectorAll: () => links};
  const document = {title: 'Search', querySelector: () => root, querySelectorAll: () => []};
  const task = {url, kind: 'search', platform: 'tiktok', context: {container_selectors: ['main']}};
  const collected = vm.runInNewContext(parser + '\ncollectPage(task, task.url);', {
    URL, location: {href: url}, document, task,
  });
  assert.equal(collected.status, 'ok');
  assert.deepEqual(Array.from(collected.cards, card => card.url), [
    'https://shop.tiktok.com/my/pdp/111111111111111',
    'https://shop.tiktok.com/my/pdp/222222222222222',
  ]);
});

function supplierPreview(changes = {}, url = url1688) {
  return {
    url, status: 'ok',
    quote: {
      offer_id: '689462523523', sku_id: '1234567890', option_name: '3 层 / 紫色',
      quantity: 20, summary_quantity: 20, only_selected_sku_nonzero: true, confirmed_snapshot: true,
      source_type: 'authorized_order_preview', observation_type: 'supplier_detail_order_summary',
      unit_price_cny: '4.50', goods_amount_cny: '90.00', shipping_fee_cny: '6.00',
      ...changes,
    },
  };
}

test('supported Shopee and TikTok product pages resolve without retaining tracking parameters', () => {
  for (const [host, market] of [
    ['shopee.sg', 'SG'], ['shopee.com.my', 'MY'], ['shopee.ph', 'PH'],
    ['shopee.co.th', 'TH'], ['shopee.vn', 'VN'],
  ]) {
    const product = detectWorkbenchProduct('https://www.' + host + '/Cable-Clip-i.123.456?tracking=hidden');
    assert.deepEqual(product, {
      kind: 'overseas', platform: 'shopee', market, url: 'https://' + host + '/product/123/456',
    });
  }
  const product = detectWorkbenchProduct('https://shop.tiktok.com/vn/pdp/cable-clip/1234567?tracking=hidden');
  assert.equal(product.market, 'VN');
  assert.equal(product.url, 'https://shop.tiktok.com/vn/pdp/cable-clip/1234567');
  for (const url of [
    'https://shopee.co.id/product/123/456', 'https://shopee.sg/search?keyword=clip',
    'https://shop.tiktok.com/us/pdp/clip/1234567', 'https://www.tiktok.com/@creator/video/123',
    'http://shopee.sg/product/123/456', 'https://shopee.sg.fake.test/product/123/456',
    'https://user:secret@shopee.sg/product/123/456',
  ]) assert.equal(detectWorkbenchProduct(url), null);
});

test('a verified overseas observation requires an exact current price and optional confirmed monthly count', () => {
  const product = 'https://shopee.sg/product/123/456';
  const result = prepareWorkbenchObservation(product, overseasFields);
  assert.deepEqual(result, {
    kind: 'overseas', platform: 'shopee', market: 'SG', url: product, title: 'Cable clip',
    variant: 'White / 3 pack', price_local: '12.80', confirmed: true,
  });
  assert.throws(() => prepareWorkbenchObservation(product, {...overseasFields, confirmed: false}), /先确认/);
  assert.throws(() => prepareWorkbenchObservation(product, {...overseasFields, market: 'PH'}), /不一致/);
  assert.throws(() => prepareWorkbenchObservation(product, {...overseasFields, price_local: '2.00–12.80'}), /单一金额/);
  assert.throws(() => prepareWorkbenchObservation(product, {...overseasFields, monthly_sales: 97}), /月销量/);
  const zero = prepareWorkbenchObservation(product, {
    ...overseasFields, monthly_sales: '0', monthly_sales_confirmed: true,
  });
  assert.equal(zero.monthly_sales, 0);
  assert.equal(zero.monthly_sales_confirmed, true);
});

test('a TikTok product page without a storefront needs an explicit market', () => {
  const url = 'https://www.tiktok.com/shop/pdp/cable-clip/1234567';
  assert.throws(() => prepareWorkbenchObservation(url, overseasFields), /确认站点/);
  assert.equal(prepareWorkbenchObservation(url, {...overseasFields, market: 'TH'}).market, 'TH');
  assert.throws(() => prepareWorkbenchObservation(url, {...overseasFields, market: 'VN'}), /越南盾售价请输入整数/);
  assert.equal(prepareWorkbenchObservation(url, {...overseasFields, market: 'VN', price_local: '120000'}).price_local, '120000.00');
});

test('TikTok observation preserves the region query and rejects inconsistent market evidence', () => {
  const base = 'https://shop.tiktok.com/pdp/cable-clip/1234567';
  const observed = prepareWorkbenchObservation(base + '?region=my&utm_source=test&region=MY', overseasFields);
  assert.equal(observed.market, 'MY');
  assert.equal(observed.url, base + '?region=MY');
  assert.throws(() => prepareWorkbenchObservation(base + '?region=MY', {...overseasFields, market: 'SG'}), /不一致/);
  for (const url of [
    'https://shop-my.tiktok.com/sg/pdp/1234567',
    'https://shop.tiktok.com/sg/pdp/1234567?region=MY',
    base + '?region=MY&region=SG', base + '?region=',
  ]) assert.equal(detectWorkbenchProduct(url), null);
});

test('a stable supplier quote records the scope and uses captured price and variant', () => {
  const result = prepareWorkbenchObservation(url1688, {
    ...supplierFields, variant: 'ignore a manual replacement', piece_price_cny: '0.01',
  }, supplierPreview());
  assert.equal(result.variant, '3 层 / 紫色');
  assert.equal(result.variant_id, '1234567890');
  assert.equal(result.piece_price_cny, '4.50');
  assert.equal(result.quote_quantity, 20);
  assert.equal(result.goods_amount_cny, '90.00');
  assert.equal(result.moq_pieces, 10);
  assert.equal(result.moq_basis, 'operator_confirmed');
  assert.equal(result.quote_freight_cny, '6.00');
  assert.equal('batch_freight_cny' in result, false);
  const withDest = prepareWorkbenchObservation(url1688, supplierFields, supplierPreview({
    shipping_text: '运费 ¥6.00', destination: {province: '广东省', city: '东莞市', district: '洪梅镇'},
  }));
  assert.equal(withDest.quote_freight_text, '运费 ¥6.00');
  assert.equal(withDest.quote_destination, '广东省 东莞市 洪梅镇');
  const freeShip = prepareWorkbenchObservation(url1688, supplierFields, supplierPreview({
    shipping_fee_cny: null, explicit_free_shipping: true, shipping_text: '包邮',
    destination: {province: '浙江省', city: '金华市', district: '义乌市'},
  }));
  assert.equal(freeShip.quote_freight_cny, '0.00');
  assert.equal(freeShip.quote_explicit_free_shipping, true);
  assert.equal(freeShip.quote_destination, '浙江省 金华市 义乌市');
  const fallback = prepareWorkbenchObservation(url1688, {...supplierFields, moq_pieces: ''}, supplierPreview());
  assert.equal(fallback.moq_pieces, 20);
  assert.equal(fallback.moq_basis, 'quoted_quantity');
});

test('supplier evidence rejects range, promotion, arithmetic, and identity mismatches', () => {
  for (const changes of [
    {confirmed_snapshot: false}, {only_selected_sku_nonzero: false}, {stock_covers_quantity: false},
    {summary_quantity: 40}, {unit_price_cny: '2.00–4.50'}, {goods_amount_cny: '88.50'},
    {discount_cny: '1.00'}, {discount_text: '新人优惠'}, {offer_id: '1234567890'},
  ]) assert.throws(() => readWorkbenchSupplierQuote(url1688, supplierPreview(changes)));
  assert.throws(() => prepareWorkbenchObservation(url1688, {...supplierFields, moq_pieces: 21}, supplierPreview()), /超出/);
  assert.equal(readWorkbenchSupplierQuote(url1688, supplierPreview({unit_price_cny: null})).piece_price_cny, '4.50');
  assert.throws(() => readWorkbenchSupplierQuote(
    url1688, supplierPreview({unit_price_cny: null, goods_amount_cny: '90.01'}),
  ));
});

test('Yiwugo checkout exports the product URL and verified amounts only', () => {
  const checkout = 'https://www.yiwugo.com/neworder/immediateOrderConfirm.html';
  const product = 'https://www.yiwugo.com/product/detail/123456789.html';
  const preview = supplierPreview({
    offer_id: '123456789', product_url: product, sku_id: null, observation_type: 'checkout_order_preview',
    shipping_fee_cny: null, destination_text: 'private checkout data',
  }, checkout);
  const result = prepareWorkbenchObservation(checkout + '?order=private', supplierFields, preview);
  assert.equal(result.url, product);
  assert.equal(result.platform, 'yiwugo');
  assert.equal(result.quote_source, 'checkout_order_preview');
  assert.equal('quote_freight_cny' in result, false);
  assert.equal(JSON.stringify(result).includes('private'), false);
});

const helper = fs.readFileSync(path.join(__dirname, '..', 'workbench-observation.js'), 'utf8');
const worker = fs.readFileSync(path.join(__dirname, '..', 'worker.js'), 'utf8');

async function readWorkerQuote({change = false, active = true, yiwugo = false, destinationVerified = true} = {}) {
  const checkout = 'https://www.yiwugo.com/neworder/immediateOrderConfirm.html';
  const activeUrl = yiwugo ? checkout : url1688;
  let listener;
  let reads = 0;
  let requests = 0;
  const context = vm.createContext({
    URL,
    importScripts() {},
    collectQuotePreview() {},
    collectYiwugoQuotePreview() {},
    setTimeout(callback) { callback(); },
    fetch() { requests += 1; throw Error('Local quote reading must not use the network.'); },
    chrome: {
      tabs: {
        get: async () => ({active: reads === 0 || active, url: activeUrl}),
      },
      scripting: {
        executeScript: async ({target, func}) => {
          assert.equal(func.name, yiwugo ? 'collectYiwugoQuotePreview' : 'collectQuotePreview');
          if (reads) assert.deepEqual([...target.documentIds], ['document-1']);
          reads += 1;
          const quote = supplierPreview({
            shipping_fee_cny: change && reads === 2 ? '5.00' : '6.00',
            destination: yiwugo
              ? {province: '浙江省', city: '金华市', district: '义乌市'}
              : {province: '广东省', city: '东莞市', district: '洪梅镇'},
            destination_text: 'user order address',
            ...(yiwugo ? {destination_selection_verified: destinationVerified,
              product_url: 'https://www.yiwugo.com/product/detail/689462523523.html',
              observation_type: 'checkout_order_preview'} : {}),
          }, activeUrl);
          return [{documentId: 'document-1', result: {...quote, quote_diagnostics: 'do not return'}}];
        },
      },
      runtime: {
        id: 'owned-extension',
        getURL: page => 'chrome-extension://owned-extension/' + page,
        onMessage: {addListener(callback) { listener = callback; }},
      },
    },
  });
  vm.runInContext(helper, context);
  vm.runInContext(worker, context);
  const result = await new Promise(resolve => listener({
    action: 'workbench-read-quote', tabId: 1, expectedUrl: activeUrl,
  }, {id: 'owned-extension', url: 'chrome-extension://owned-extension/popup.html'}, resolve));
  return {result, reads, requests, activeUrl};
}

test('workbench reads two snapshots from the same document locally with an allowlisted response', async () => {
  const {result, reads, requests} = await readWorkerQuote();
  assert.equal(reads, 2);
  assert.equal(requests, 0);
  assert.equal(result.preview.quote.confirmed_snapshot, true);
  assert.equal(result.preview.quote.goods_amount_cny, '90.00');
  assert.equal('destination_text' in result.preview.quote, false);
  assert.equal('quote_diagnostics' in result.preview, false);
  const observation = prepareWorkbenchObservation(url1688, supplierFields, result.preview);
  assert.equal(observation.quote_destination, '广东省 东莞市 洪梅镇');
  assert.equal(observation.quote_freight_cny, '6.00');
});

test('workbench relays an explicitly selected Yiwugo region and keeps uncertain freight unbound', async () => {
  for (const destinationVerified of [true, false]) {
    const {result, activeUrl} = await readWorkerQuote({yiwugo: true, destinationVerified});
    assert.equal(result.preview.quote.destination_selection_verified, destinationVerified);
    const observation = prepareWorkbenchObservation(activeUrl, supplierFields, result.preview);
    assert.equal(observation.quote_destination, destinationVerified ? '浙江省 金华市 义乌市' : undefined);
    assert.equal(observation.quote_freight_cny, '6.00');
    assert.doesNotMatch(JSON.stringify(observation), /user order address/);
  }
});

test('workbench rejects changing prices or a switched tab without posting anything', async () => {
  const changed = await readWorkerQuote({change: true});
  assert.match(changed.result.error, /仍在变化/);
  assert.equal(changed.requests, 0);
  const switched = await readWorkerQuote({active: false});
  assert.match(switched.result.error, /已切换/);
  assert.equal(switched.requests, 0);
});

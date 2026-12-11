const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const worker = fs.readFileSync(path.join(__dirname, '..', 'worker.js'), 'utf8');
const url = 'https://detail.1688.com/offer/689462523523.html';

function setup({changeFee = false, yiwugo = false} = {}) {
  const activeUrl = yiwugo ? 'https://www.yiwugo.com/product/detail/984173327.html' : url;
  const calls = [];
  const pairing = {schema_version: 'study-pairing-v1', endpoint: 'http://127.0.0.1:12345', token: 'mock-local-pairing'};
  let listener;
  let reads = 0;
  vm.runInNewContext(worker, {
    URL,
    importScripts() {},
    collectPage() {},
    collectQuotePreview() {},
    collectYiwugoQuotePreview() {},
    setTimeout(callback) { callback(); },
    chrome: {
      storage: {local: {get: async () => ({pairing})}},
      tabs: {get: async () => ({active: true, url: activeUrl})},
      scripting: {executeScript: async ({func, target, args}) => {
        if (func.name === 'collectPage') {
          return [{documentId: 'doc', result: args[0] ? {url: activeUrl, status: 'ok'} : {url: activeUrl}}];
        }
        assert.deepEqual([...target.documentIds], ['doc']);
        reads += 1;
        return [{result: {url: activeUrl, status: 'ok', quote: {
          offer_id: '689462523523', sku_id: null, option_name: '3层 / 紫色', quantity: 30,
          destination: {province: '广东省', city: '东莞市', district: null},
          goods_amount_cny: '449', shipping_fee_cny: changeFee && reads === (yiwugo ? 2 : 3) ? '3' : '0',
        }}}];
      }},
      runtime: {
        id: 'owned-extension',
        getURL: page => 'chrome-extension://owned-extension/' + page,
        onMessage: {addListener(callback) { listener = callback; }},
      },
    },
    fetch: async (endpoint, options) => {
      const route = new URL(endpoint).pathname;
      const body = JSON.parse(options.body);
      calls.push({route, body});
      const result = route === '/claim' ?
        {task: {id: 'task', attempts: 1, platform: '1688', kind: body.kind || 'supplier_detail'}} :
        {task_status: 'done'};
      return {ok: true, json: async () => result};
    },
  });
  const send = action => new Promise(resolve => listener(
    {action, tabId: 1}, {id: 'owned-extension', url: 'chrome-extension://owned-extension/popup.html'}, resolve
  ));
  return {calls, send};
}

test('quote button binds the observed purchase selection and saves a stable preview', async () => {
  const {calls, send} = setup();
  const result = await send('capture-quote');
  assert.match(result.message, /订单报价已保存/);
  assert.deepEqual(calls.map(call => call.route), ['/claim', '/result']);
  assert.equal(calls[0].body.kind, 'quote');
  assert.equal(calls[0].body.quote_probe.quantity, 30);
  assert.equal(calls[1].body.capture.quote.shipping_fee_cny, '0');
  assert.equal(calls[1].body.capture.quote.confirmed_snapshot, true);
});

test('quote button releases a claim if the price changes while reading', async () => {
  const {calls, send} = setup({changeFee: true});
  assert.match((await send('capture-quote')).error, /仍在变化/);
  assert.deepEqual(calls.map(call => call.route), ['/claim', '/release']);
});

test('the original capture button keeps the supplier detail path', async () => {
  const {calls, send} = setup();
  const result = await send('capture-current');
  assert.equal(result.message, '本页已保存。');
  assert.deepEqual(calls[0].body, {url});
  assert.equal(calls[1].body.capture.quote, undefined);
});

test('Yiwugo uses its platform quote reader and purchase endpoint', async () => {
  const {calls, send} = setup({yiwugo: true});
  const result = await send('capture-quote');
  assert.equal(result.message, '义乌购订单报价已保存。');
  assert.deepEqual(calls.map(call => call.route), ['/purchase-preview']);
  assert.equal(calls[0].body.capture.quote.confirmed_snapshot, true);
});

test('Yiwugo rejects a changing preview before sending a quote', async () => {
  const {calls, send} = setup({yiwugo: true, changeFee: true});
  const result = await send('capture-quote');
  assert.match(result.error, /仍在变化/);
  assert.equal(calls.length, 0);
});

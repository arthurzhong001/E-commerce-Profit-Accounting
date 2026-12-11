'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const {createWorkbenchClient, normalizePairing} = require('../workbench-client.js');

const token = 'c'.repeat(43);
const json = (data, status = 200) => ({ok: status === 200, status, json: async () => data});

test('accepts only a numeric loopback port and a workbench token', () => {
  assert.deepEqual(normalizePairing({token}), {port: 8765, token});
  assert.deepEqual(normalizePairing({port: ' 41234 ', token: ` ${token} `}), {port: 41234, token});
  for (const port of [0, 65536, -1, '127.0.0.1:8765', 'https://external.invalid', '8765/other']) {
    assert.throws(() => normalizePairing({port, token}), /65535/);
  }
  for (const invalidToken of ['12', 'c'.repeat(44), `${'c'.repeat(42)}/`]) {
    assert.throws(() => normalizePairing({token: invalidToken}), /43/);
  }
});

test('uses fixed loopback routes without redirects, cookies or a token in the URL', async () => {
  const requests = [];
  const client = createWorkbenchClient({port: 48123, token}, async (input, options) => {
    requests.push({url: new URL(input), options});
    if (options.method === 'GET') return json({items: [{id: 7, name_zh: 'Sample'}]});
    return json({sku_id: 7, kind: 'overseas', observation_id: 4, workbench_path: 'https://external.invalid'});
  });
  assert.deepEqual(await client.listSkus('a&b #1'), [{id: 7, name_zh: 'Sample'}]);
  assert.equal(requests[0].url.pathname, '/api/ingest/browser/skus');
  assert.equal(requests[0].url.searchParams.get('q'), 'a&b #1');
  const payload = {sku_id: 7, observation: {kind: 'overseas', confirmed: true}};
  assert.equal((await client.ingest(payload)).observation_id, 4);
  assert.equal(requests[1].url.pathname, '/api/ingest/browser');
  assert.deepEqual(JSON.parse(requests[1].options.body), payload);
  for (const {url, options} of requests) {
    assert.equal(url.origin, 'http://127.0.0.1:48123');
    assert.equal(options.headers.Authorization, `Bearer ${token}`);
    assert.equal(options.redirect, 'error');
    assert.equal(options.credentials, 'omit');
    assert.equal(options.cache, 'no-store');
    assert.ok(!url.href.includes(token));
    assert.ok(!options.body?.includes(token));
  }
  assert.equal(client.skuUrl(7), 'http://127.0.0.1:48123/?sku=7');
  assert.throws(() => client.skuUrl('7&next=https://external.invalid'));
});

test('redacts echoed credentials and reports failed or uncertain writes', async () => {
  const invalidToken = createWorkbenchClient({token}, async () => json({error: token}, 401));
  await assert.rejects(invalidToken.listSkus(), (error) => error.status === 401 && !error.message.includes(token));
  const denied = createWorkbenchClient({token}, async () => json({error: `denied ${token}`}, 403));
  await assert.rejects(denied.ingest({}), {status: 403, message: 'denied ****'});
  const unreachable = createWorkbenchClient({token}, async () => { throw new Error('network timeout'); });
  await assert.rejects(unreachable.listSkus(), /无法连接/);
  await assert.rejects(unreachable.ingest({}), /按原商品和原 SKU 信息重新推送/);
  const missingReceipt = createWorkbenchClient({token}, async () => json({ok: true}));
  await assert.rejects(missingReceipt.ingest({}), /未收到工作台保存确认/);
});

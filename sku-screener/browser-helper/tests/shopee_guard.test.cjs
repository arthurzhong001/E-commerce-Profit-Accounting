'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const workerSrc = fs.readFileSync(path.join(__dirname, '..', 'worker.js'), 'utf8');

function createWorkerSandbox({
  tabUrl = 'https://shopee.com.my/search?keyword=sink',
  probeResult = null,
  discoveryResult = {source_type: 'shopee_my_list', page_url: tabUrl, items: [{title: 'Guard'}]},
  claimResponse = {task: null, status: {task_counts: {pending: 0}}, reason: 'no_matching_task'},
  initialStorage = {},
} = {}) {
  const pairing = {schema_version: 'study-pairing-v1', endpoint: 'http://127.0.0.1:18765', token: 'mock-local-pairing-token'};
  const storage = {pairing, ...initialStorage};
  const executeScriptCalls = [];
  const fetchCalls = [];
  let currentTabUrl = tabUrl;
  let currentProbe = probeResult;
  let currentDiscovery = discoveryResult;
  let listener = null;

  const ctx = {
    URL,
    Date,
    Math,
    Number,
    Set,
    JSON,
    Error,
    Promise,
    setTimeout(cb) { cb(); },
    importScripts() {},
    collectPage() {},
    collectQuotePreview() {},
    collectYiwugoQuotePreview() {},
    detectWorkbenchProduct() { return null; },
    readWorkbenchSupplierQuote() {},
    chrome: {
      storage: {
        local: {
          async get(keys) {
            if (!keys) return {...storage};
            if (typeof keys === 'string') {
              return Object.prototype.hasOwnProperty.call(storage, keys) ? {[keys]: storage[keys]} : {};
            }
            const out = {};
            for (const k of keys) {
              if (Object.prototype.hasOwnProperty.call(storage, k)) out[k] = storage[k];
            }
            return out;
          },
          async set(obj) {
            Object.assign(storage, JSON.parse(JSON.stringify(obj)));
          },
        },
      },
      tabs: {
        async get(id) { return {id, active: true, url: currentTabUrl}; },
      },
      scripting: {
        async executeScript(spec) {
          executeScriptCalls.push({
            target: spec.target,
            files: spec.files ? [...spec.files] : null,
            funcName: spec.func ? spec.func.name : null,
            args: spec.args ? [...spec.args] : null,
          });
          if (spec.files) return [{result: null}];
          if (spec.func === ctx.collectPage) {
            const res = typeof currentProbe === 'function'
              ? currentProbe(spec.args, currentTabUrl)
              : (currentProbe || {url: currentTabUrl, reason: null});
            return [{documentId: 'doc-1', result: res}];
          }
          return [{result: typeof currentDiscovery === 'function' ? currentDiscovery(spec.args, currentTabUrl) : currentDiscovery}];
        },
      },
      runtime: {
        id: 'owned-ext',
        getURL: page => `chrome-extension://owned-ext/${page}`,
        onMessage: {addListener(cb) { listener = cb; }},
      },
    },
    fetch: async (endpoint, options) => {
      const route = new URL(endpoint).pathname;
      const body = options?.body ? JSON.parse(options.body) : undefined;
      fetchCalls.push({route, body});
      let payload = {status: {task_counts: {pending: 0}}};
      if (route === '/claim') payload = claimResponse;
      if (route === '/result') payload = {task_status: 'done'};
      if (route === '/access-block') payload = {status: {persistent_pauses: [{platform: 'shopee', reason: body?.reason}]}};
      return {ok: true, status: 200, async json() { return payload; }};
    },
  };

  vm.runInNewContext(workerSrc, ctx);
  const send = request => new Promise(resolve => listener(
    request,
    {id: 'owned-ext', url: 'chrome-extension://owned-ext/popup.html'},
    resolve,
  ));
  return {
    ctx,
    storage,
    executeScriptCalls,
    fetchCalls,
    send,
    setTabUrl(url) { currentTabUrl = url; },
    setProbe(val) { currentProbe = val; },
    setDiscovery(val) { currentDiscovery = val; },
  };
}

test('1. Shopee hard cooldown still bypasses TikTok, 1688, and Yiwugo domains', async () => {
  const {ctx, storage} = createWorkerSandbox();
  const t0 = Date.parse('2026-12-12T10:00:00Z');
  await ctx.recordShopeeGuardEvent('https://shopee.com.my/search?keyword=cat', 'verification_required', t0);

  const shopeeCheck = await ctx.checkShopeeGuard('https://shopee.com.my/search?keyword=dog', t0 + 60_000);
  assert.equal(shopeeCheck.ok, false);
  assert.equal(shopeeCheck.code, 'shopee_cooldown_active');

  for (const nonShopee of [
    'https://www.tiktok.com/search?q=racuntiktok',
    'https://shop.tiktok.com/my/pdp/1729384756192837465',
    'https://detail.1688.com/offer/689462523523.html',
    'https://www.yiwugo.com/product/detail/984173327.html',
    'http://shopee.com.my/search?keyword=http',
    'https://notshopee.com.my/search?keyword=fake',
  ]) {
    const check = await ctx.checkShopeeGuard(nonShopee, t0 + 60_000);
    assert.equal(check.ok, true);
    assert.equal(check.bypassed, true);
    assert.equal(await ctx.recordShopeeGuardEvent(nonShopee, 'ok', t0 + 60_000), null);
  }
  assert.equal(storage.shopeeGuardState.count, 0);
});

test('2. Shopee 20-second minimum interval throttles fast requests and unlocks on expiry', async () => {
  const {ctx} = createWorkerSandbox();
  const t0 = Date.parse('2026-12-12T10:00:00Z');
  await ctx.recordShopeeGuardEvent('https://shopee.com.my/search?keyword=brush', 'ok', t0);

  const tooFast = await ctx.checkShopeeGuard('https://shopee.com.my/search?keyword=mat', t0 + 5_000);
  assert.equal(tooFast.ok, false);
  assert.equal(tooFast.code, 'shopee_too_fast');
  assert.match(tooFast.error, /15 秒/);

  const stillFast = await ctx.checkShopeeGuard('https://shopee.com.my/search?keyword=mat', t0 + 19_999);
  assert.equal(stillFast.ok, false);
  assert.equal(stillFast.code, 'shopee_too_fast');

  const allowed = await ctx.checkShopeeGuard('https://shopee.com.my/search?keyword=mat', t0 + 20_000);
  assert.equal(allowed.ok, true);
});

test('3. Shopee daily 18-page soft limit blocks 19th request and resets on next natural day', async () => {
  const {ctx} = createWorkerSandbox();
  const base = Date.parse('2026-12-12T08:00:00Z');
  for (let i = 0; i < 18; i += 1) {
    const res = await ctx.recordShopeeGuardEvent('https://shopee.sg/search?keyword=pet', 'ok', base + i * 25_000);
    assert.equal(res.count, i + 1);
  }
  const blocked = await ctx.checkShopeeGuard('https://shopee.sg/search?keyword=pet', base + 19 * 25_000);
  assert.equal(blocked.ok, false);
  assert.equal(blocked.code, 'shopee_daily_limit_reached');
  assert.match(blocked.error, /18\/18/);

  const nextDay = Date.parse('2026-12-13T00:05:00Z');
  const nextCheck = await ctx.checkShopeeGuard('https://shopee.sg/search?keyword=pet', nextDay);
  assert.equal(nextCheck.ok, true);
  assert.equal(nextCheck.guard.day, '2026-12-13');
  assert.equal(nextCheck.guard.count, 0);
});

test('4. Hard block triggers 4h cross-site lock (MY->SG), survives midnight rollover, and supports resetShopeeGuard', async () => {
  for (const reason of ['platform_access_unavailable', 'verification_required', 'rate_limited']) {
    const {ctx} = createWorkerSandbox();
    const t0 = Date.parse('2026-12-12T22:30:00Z');
    await ctx.recordShopeeGuardEvent('https://shopee.com.my/search?keyword=a', 'ok', t0 - 60_000);
    const locked = await ctx.recordShopeeGuardEvent('https://shopee.com.my/search?keyword=b', reason, t0);
    assert.equal(locked.locked, true);
    assert.equal(locked.lastReason, reason);
    assert.equal(locked.remainingMinutes, 240);
    assert.equal(locked.count, 1);

    // Cross-day + cross-site (MY -> SG) 2 hours later: count resets to 0, unexpired lock stays active
    const tNextDay = Date.parse('2026-12-13T00:30:00Z');
    const sgCheck = await ctx.checkShopeeGuard('https://shopee.sg/search?keyword=c', tNextDay);
    assert.equal(sgCheck.ok, false);
    assert.equal(sgCheck.code, 'shopee_cooldown_active');
    assert.equal(sgCheck.guard.day, '2026-12-13');
    assert.equal(sgCheck.guard.count, 0);
    assert.equal(sgCheck.guard.locked, true);
    assert.equal(sgCheck.guard.lastReason, reason);
    assert.equal(sgCheck.guard.remainingMinutes, 120);

    // After 4 hours lock expires naturally
    const tExpired = Date.parse('2026-12-13T02:30:00Z');
    const expiredCheck = await ctx.checkShopeeGuard('https://shopee.sg/search?keyword=c', tExpired);
    assert.equal(expiredCheck.ok, true);
    assert.equal(expiredCheck.guard.locked, false);
    assert.equal(expiredCheck.guard.lastReason, null);
  }

  // Manual reset clears lock while preserving daily count
  const {ctx} = createWorkerSandbox();
  const t1 = Date.parse('2026-12-12T12:00:00Z');
  await ctx.recordShopeeGuardEvent('https://shopee.com.my/search?keyword=x', 'ok', t1);
  await ctx.recordShopeeGuardEvent('https://shopee.com.my/search?keyword=y', 'ok', t1 + 30_000);
  await ctx.recordShopeeGuardEvent('https://shopee.com.my/search?keyword=z', 'rate_limited', t1 + 60_000);
  const reset = await ctx.resetShopeeGuard(t1 + 90_000);
  assert.equal(reset.locked, false);
  assert.equal(reset.lockedUntil, 0);
  assert.equal(reset.lastReason, null);
  assert.equal(reset.count, 2);
});

test('5. login_required triggers 30-minute soft cooldown and recovers after expiry', async () => {
  const {ctx} = createWorkerSandbox();
  const t0 = Date.parse('2026-12-12T14:00:00Z');
  const snap = await ctx.recordShopeeGuardEvent('https://shopee.ph/buyer/login', 'login_required', t0);
  assert.equal(snap.locked, true);
  assert.equal(snap.lastReason, 'login_required');
  assert.equal(snap.remainingMinutes, 30);

  const midCheck = await ctx.checkShopeeGuard('https://shopee.co.th/search?keyword=pet', t0 + 10 * 60_000);
  assert.equal(midCheck.ok, false);
  assert.equal(midCheck.code, 'shopee_cooldown_active');
  assert.equal(midCheck.guard.remainingMinutes, 20);

  const recovered = await ctx.checkShopeeGuard('https://shopee.vn/search?keyword=pet', t0 + 30 * 60_000);
  assert.equal(recovered.ok, true);
  assert.equal(recovered.guard.locked, false);
});

test('6. E2E message flow: probe verification_required trips breaker with zero further script injections', async () => {
  const shopeeUrl = 'https://shopee.com.my/search?keyword=silicone+sink';
  const sb = createWorkerSandbox({
    tabUrl: shopeeUrl,
    probeResult: {url: shopeeUrl, reason: 'verification_required'},
  });

  // 1) discovery-capture probe detects verification_required -> trips lock and NEVER injects content_discovery.js
  const firstRes = await sb.send({action: 'discovery-capture', tabId: 1, mode: 'list'});
  assert.match(firstRes.error, /已触发 Shopee 风控熔断/);
  assert.match(firstRes.error, /平台要求验证/);
  assert.equal(sb.executeScriptCalls.length, 1);
  assert.equal(sb.executeScriptCalls[0].funcName, 'collectPage');
  assert.equal(sb.executeScriptCalls.some(c => c.files?.includes('content_discovery.js')), false);

  // 2) shopee-guard-status reports active lock
  const statusLocked = await sb.send({action: 'shopee-guard-status'});
  assert.equal(statusLocked.guard.locked, true);
  assert.equal(statusLocked.guard.lastReason, 'verification_required');
  assert.ok(statusLocked.guard.remainingMinutes > 0);

  // 3) Subsequent discovery-capture AND capture-current are blocked BEFORE any executeScript call
  const secondDiscovery = await sb.send({action: 'discovery-capture', tabId: 1, mode: 'list'});
  assert.match(secondDiscovery.error, /已触发 Shopee 风控熔断/);
  const blockedCapture = await sb.send({action: 'capture-current', tabId: 1});
  assert.match(blockedCapture.error, /已触发 Shopee 风控熔断/);
  assert.equal(sb.executeScriptCalls.length, 1);

  // 4) TikTok discovery-capture still succeeds while Shopee lock is active
  sb.setTabUrl('https://www.tiktok.com/search?q=cleaning');
  sb.setDiscovery({source_type: 'tiktok_my_video', page_url: 'https://www.tiktok.com/search?q=cleaning', items: [{title: 'Hack'}]});
  const ttRes = await sb.send({action: 'discovery-capture', tabId: 1, mode: 'list'});
  assert.equal(ttRes.error, undefined);
  assert.equal(ttRes.source_type, 'tiktok_my_video');
  assert.equal(ttRes.items.length, 1);

  // 5) shopee-guard-reset clears lock and status reflects unlocked state
  const resetRes = await sb.send({action: 'shopee-guard-reset'});
  assert.equal(resetRes.message, '已手动解除 Shopee 冷却锁。');
  assert.equal(resetRes.guard.locked, false);
  assert.equal(resetRes.guard.lastReason, null);

  const statusAfter = await sb.send({action: 'shopee-guard-status'});
  assert.equal(statusAfter.guard.locked, false);
  assert.equal(statusAfter.guard.lastReason, null);
});

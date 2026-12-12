importScripts('collect.js', 'quote-preview.js', 'yiwu-quote-preview.js', 'workbench-observation.js');

const supportedHosts = new Set([
  'shopee.co.th', 'shopee.com.my', 'shopee.vn', 'shopee.ph', 'shopee.sg', 'shopee.co.id',
  'shop.tiktok.com', 'login.taobao.com',
  'www.yiwugo.com', 'yiwugo.com',
]);
let busy = false;

const SHOPEE_GUARD_STORAGE_KEY = 'shopeeGuardState';
const SHOPEE_HARD_COOLDOWN_MS = 4 * 60 * 60 * 1000;
const SHOPEE_LOGIN_COOLDOWN_MS = 30 * 60 * 1000;
const SHOPEE_DAILY_SOFT_LIMIT = 18;
const SHOPEE_MIN_INTERVAL_MS = 20 * 1000;
const SHOPEE_HARD_BLOCK_REASONS = new Set([
  'verification_required',
  'platform_access_unavailable',
  'rate_limited',
]);
const SHOPEE_HOST_RE = /(?:^|\.)shopee\.(?:com\.my|sg|ph|co\.th|vn)$/i;
const SHOPEE_REASON_LABELS = {
  verification_required: '平台要求验证',
  platform_access_unavailable: '平台访问不可用',
  rate_limited: '平台限流',
  login_required: '平台要求登录',
};

function isShopeeUrl(rawUrl) {
  try {
    const url = new URL(rawUrl);
    return url.protocol === 'https:' && SHOPEE_HOST_RE.test(url.hostname);
  } catch {
    return false;
  }
}

function formatShopeeGuardStatus(state, now = Date.now()) {
  const locked = Boolean(state.lockedUntil && state.lockedUntil > now);
  const remainingMinutes = locked ? Math.max(1, Math.ceil((state.lockedUntil - now) / 60000)) : 0;
  return {
    day: state.day,
    count: state.count,
    dailyLimit: SHOPEE_DAILY_SOFT_LIMIT,
    locked,
    lockedUntil: locked ? state.lockedUntil : 0,
    remainingMinutes,
    lastReason: locked ? (state.lastReason || null) : null,
  };
}

async function getShopeeGuardState(now = Date.now()) {
  const today = new Date(now).toISOString().slice(0, 10);
  const stored = (await chrome.storage.local.get(SHOPEE_GUARD_STORAGE_KEY))?.[SHOPEE_GUARD_STORAGE_KEY] || {};
  const rawLockedUntil = Number(stored.lockedUntil);
  const hasActiveLock = Number.isFinite(rawLockedUntil) && rawLockedUntil > now;
  const lockedUntil = hasActiveLock ? rawLockedUntil : 0;
  const lastReason = hasActiveLock && typeof stored.lastReason === 'string' && stored.lastReason
    ? stored.lastReason : null;
  if (stored.day !== today) {
    return {day: today, count: 0, lastAt: 0, lockedUntil, lastReason};
  }
  const count = Number.isInteger(stored.count) && stored.count >= 0 ? stored.count : 0;
  const rawLastAt = Number(stored.lastAt);
  const lastAt = Number.isFinite(rawLastAt) && rawLastAt > 0 ? rawLastAt : 0;
  return {day: today, count, lastAt, lockedUntil, lastReason};
}

async function getShopeeGuardStatus(now = Date.now()) {
  return formatShopeeGuardStatus(await getShopeeGuardState(now), now);
}

async function checkShopeeGuard(rawUrl, now = Date.now()) {
  if (!isShopeeUrl(rawUrl)) return {ok: true, bypassed: true, guard: null};
  const state = await getShopeeGuardState(now);
  const guard = formatShopeeGuardStatus(state, now);
  if (guard.locked) {
    const reasonText = SHOPEE_REASON_LABELS[guard.lastReason] || guard.lastReason || '风险限制';
    return {
      ok: false,
      code: 'shopee_cooldown_active',
      error: `已触发 Shopee 风控熔断（${reasonText}），请立即停止刷新与访问，剩余冷却约 ${guard.remainingMinutes} 分钟。`,
      guard,
    };
  }
  if (state.lastAt > 0 && now >= state.lastAt && (now - state.lastAt) < SHOPEE_MIN_INTERVAL_MS) {
    const waitSec = Math.max(1, Math.ceil((SHOPEE_MIN_INTERVAL_MS - (now - state.lastAt)) / 1000));
    return {
      ok: false,
      code: 'shopee_too_fast',
      error: `操作过快，为保护账号请等待 ${waitSec} 秒后再抓取下一个 Shopee 页面。`,
      guard,
    };
  }
  if (state.count >= SHOPEE_DAILY_SOFT_LIMIT) {
    return {
      ok: false,
      code: 'shopee_daily_limit_reached',
      error: `今日已抓取 ${state.count}/${SHOPEE_DAILY_SOFT_LIMIT} 个 Shopee 页面，已达安全阈值，建议改用 CSV 导入或次日继续。`,
      guard,
    };
  }
  return {ok: true, guard};
}

async function recordShopeeGuardEvent(rawUrl, outcome = 'ok', now = Date.now()) {
  if (!isShopeeUrl(rawUrl)) return null;
  const state = await getShopeeGuardState(now);
  state.lastAt = now;
  if (SHOPEE_HARD_BLOCK_REASONS.has(outcome)) {
    state.lockedUntil = Math.max(state.lockedUntil || 0, now + SHOPEE_HARD_COOLDOWN_MS);
    state.lastReason = outcome;
  } else if (outcome === 'login_required') {
    state.lockedUntil = Math.max(state.lockedUntil || 0, now + SHOPEE_LOGIN_COOLDOWN_MS);
    state.lastReason = 'login_required';
  } else {
    state.count += 1;
  }
  await chrome.storage.local.set({[SHOPEE_GUARD_STORAGE_KEY]: state});
  return formatShopeeGuardStatus(state, now);
}

async function resetShopeeGuard(now = Date.now()) {
  const state = await getShopeeGuardState(now);
  state.lockedUntil = 0;
  state.lastReason = null;
  await chrome.storage.local.set({[SHOPEE_GUARD_STORAGE_KEY]: state});
  return formatShopeeGuardStatus(state, now);
}

function validPairing(pairing) {
  if (pairing?.schema_version !== 'study-pairing-v1' || typeof pairing.token !== 'string' ||
      pairing.token.length < 16 || pairing.token.length > 128) return false;
  const endpoint = /^http:\/\/127\.0\.0\.1:(\d{1,5})$/.exec(pairing.endpoint);
  return endpoint && Number(endpoint[1]) > 0 && Number(endpoint[1]) <= 65535;
}

async function api(path, body, pairingOverride) {
  const pairing = pairingOverride || (await chrome.storage.local.get('pairing')).pairing;
  if (!validPairing(pairing)) throw Error('请先选择本机研究批次的连接文件。');
  const response = await fetch(pairing.endpoint + path, {
    method: body === undefined ? 'GET' : 'POST',
    credentials: 'omit',
    redirect: 'error',
    headers: {'Content-Type': 'application/json', 'X-Study-Token': pairing.token},
    ...(body === undefined ? {} : {body: JSON.stringify(body)}),
  });
  if (!response.ok) throw Error('本机接力未接受请求（HTTP ' + response.status + '）。');
  return response.json();
}

function permitted(raw) {
  try {
    const url = new URL(raw);
    return url.protocol === 'https:' && !url.username && !url.password && !url.port &&
      (supportedHosts.has(url.hostname) || url.hostname === '1688.com' || url.hostname.endsWith('.1688.com') ||
        /^shop-(sg|my|ph|th|vn|id)\.tiktok\.com$/.test(url.hostname) ||
        (['www.tiktok.com', 'm.tiktok.com'].includes(url.hostname) && url.pathname.startsWith('/shop/')));
  } catch {
    return false;
  }
}

const discoveryHosts = new Set([
  'shopee.com.my', 'www.shopee.com.my', 'm.shopee.com.my',
  'shopee.sg', 'www.shopee.sg', 'm.shopee.sg',
  'tiktok.com', 'www.tiktok.com', 'm.tiktok.com',
]);

const discoveryShopeePdpRe = /^https:\/\/(?:www\.|m\.)?shopee\.(?:com\.my|sg)\/(?:[^?#]*-i\.\d+\.\d+|product\/\d+\/\d+)(?:[/?#]|$)/i;

function permittedDiscovery(raw) {
  try {
    const url = new URL(raw);
    return url.protocol === 'https:' && !url.username && !url.password && !url.port &&
      discoveryHosts.has(url.hostname.toLowerCase());
  } catch {
    return false;
  }
}

async function captureDiscovery(tabId, mode) {
  if (!['list', 'reviews'].includes(mode)) throw Error('不支持的发现抓取模式。');
  const tab = await chrome.tabs.get(tabId);
  if (!tab.active || !permittedDiscovery(tab.url)) {
    throw Error('当前页面不支持上游发现抓取（仅限 Shopee MY/SG 与 TikTok 网页版）。');
  }
  if (mode === 'reviews' && !discoveryShopeePdpRe.test(tab.url)) {
    throw Error('请先打开具体 Shopee MY/SG 商品详情页再抓取 1–3 星差评。');
  }
  const preGuard = await checkShopeeGuard(tab.url);
  if (!preGuard.ok) throw Error(preGuard.error);
  if (isShopeeUrl(tab.url) && typeof collectPage === 'function') {
    const [probe] = await chrome.scripting.executeScript({
      target: {tabId}, func: collectPage, args: [null, null],
    });
    const blockReason = probe?.result?.reason;
    if (blockReason) {
      const guard = await recordShopeeGuardEvent(tab.url, blockReason);
      const reasonText = SHOPEE_REASON_LABELS[blockReason] || blockReason;
      if (guard?.locked) {
        throw Error(`已触发 Shopee 风控熔断（${reasonText}），请立即停止刷新与访问，剩余冷却约 ${guard.remainingMinutes} 分钟。`);
      }
      throw Error(`Shopee 页面访问受限（${reasonText}），已终止本次抓取。`);
    }
  }
  await chrome.scripting.executeScript({target: {tabId}, files: ['content_discovery.js']});
  const [res] = await chrome.scripting.executeScript({
    target: {tabId},
    func: captureMode => {
      const api = globalThis.DiscoveryExtract;
      if (!api) throw new Error('发现抓取脚本未加载。');
      return captureMode === 'reviews'
        ? api.extractDiscoveryReviews(document, location.href)
        : api.extractDiscoveryList(document, location.href);
    },
    args: [mode],
  });
  if (res?.error) throw Error(res.error.message || String(res.error));
  if (!res?.result) throw Error('未能从当前页面提取到发现数据。');
  if (res.result.error) throw Error(res.result.error);
  const guard = await recordShopeeGuardEvent(tab.url, 'ok');
  return guard ? {...res.result, guard} : res.result;
}

async function readQuote(tabId, documentId, task, url) {
  const isYiwugo = ['www.yiwugo.com', 'yiwugo.com'].includes(new URL(url).hostname);
  const [read] = await chrome.scripting.executeScript({
    target: {tabId, documentIds: [documentId]},
    func: isYiwugo ? collectYiwugoQuotePreview : collectQuotePreview, args: [task, url],
  });
  if (!read?.result || read.result.page_changed || read.result.url !== url) {
    throw Error('页面在补采期间发生变化。');
  }
  return read.result;
}

// A workbench quote stays inside the extension until the popup confirms and sends it.
async function readWorkbenchQuote(tabId, expectedUrl) {
  const tab = await chrome.tabs.get(tabId);
  const product = detectWorkbenchProduct(tab.url);
  if (!tab.active || product?.kind !== 'supplier' || tab.url !== expectedUrl) {
    throw Error('请回到当前 1688 或义乌购采购页，重新读取报价。');
  }
  const page = new URL(tab.url);
  const url = page.origin + page.pathname;
  const reader = product.platform === 'yiwugo' ? collectYiwugoQuotePreview : collectQuotePreview;
  const [probe] = await chrome.scripting.executeScript({target: {tabId}, func: reader, args: [null, url]});
  const first = probe?.result;
  if (!probe?.documentId || first?.url !== url || first.status !== 'ok' || !first.quote) {
    throw Error('未读到采购汇总。请先选好一个规格和数量。');
  }
  await new Promise(resolve => setTimeout(resolve, 450));
  const current = await chrome.tabs.get(tabId);
  if (!current.active || current.url !== expectedUrl) throw Error('采购页已切换，请重新读取。');
  const second = await readQuote(tabId, probe.documentId, null, url);
  if (second.status !== first.status || JSON.stringify(second.quote) !== JSON.stringify(first.quote)) {
    throw Error('规格、数量或金额仍在变化，请等页面更新后重新读取。');
  }
  const fields = [
    'offer_id', 'product_url', 'sku_id', 'option_name', 'quantity', 'summary_quantity',
    'only_selected_sku_nonzero', 'stock_covers_quantity', 'source_type', 'observation_type',
    'goods_amount_cny', 'unit_price_cny', 'shipping_fee_cny', 'shipping_text',
    'explicit_free_shipping', 'destination', 'destination_selection_verified', 'discount_cny', 'discount_text',
    'checkout_amounts_consistent',
  ];
  const quote = Object.fromEntries(fields.map(field => [field, second.quote[field]]));
  const preview = {url, status: second.status, quote: {...quote, confirmed_snapshot: true}};
  readWorkbenchSupplierQuote(expectedUrl, preview);
  return {preview};
}

async function captureTab(tabId, quoteMode = false) {
  const tab = await chrome.tabs.get(tabId);
  if (!tab.active || !permitted(tab.url)) throw Error('请先打开要补采的当前平台商品页或搜索页。');
  const preGuard = await checkShopeeGuard(tab.url);
  if (!preGuard.ok) throw Error(preGuard.error);
  const [probe] = await chrome.scripting.executeScript({
    target: {tabId}, func: collectPage, args: [null, null],
  });
  if (!probe?.documentId || !permitted(probe.result?.url) || new URL(tab.url).origin !== new URL(probe.result.url).origin) {
    throw Error('页面已变化，请在目标页面重新点击补采。');
  }
  const {url, reason} = probe.result;
  if (reason) {
    const guard = await recordShopeeGuardEvent(url, reason);
    const state = await api('/access-block', {url, reason});
    const reasonText = SHOPEE_REASON_LABELS[reason] || reason;
    const message = guard?.locked
      ? `已触发 Shopee 风控熔断（${reasonText}），请立即停止刷新与访问，剩余冷却约 ${guard.remainingMinutes} 分钟。`
      : '已记录平台访问受限。请通过平台处理，接力不会自动重试。';
    return {state: state.status || state, message, ...(guard ? {guard} : {})};
  }

  let quoteProbe;
  const isYiwugo = ['www.yiwugo.com', 'yiwugo.com'].includes(new URL(url).hostname);
  if (quoteMode) {
    if (new URL(url).hostname !== 'detail.1688.com' && !isYiwugo) {
      throw Error('请在 1688 或义乌购商品详情的订购汇总区采集运费。');
    }
    const preview = await readQuote(tabId, probe.documentId, null, url);
    if (!preview.quote?.offer_id || !Number.isInteger(preview.quote?.quantity)) {
      if (isYiwugo && preview.quote_diagnostics) {
        const state = await api('/purchase-diagnostic', {capture: preview});
        return {state, message: '页面结构已保存，商品行仍需适配。我会查看本机记录继续修复。'};
      }
      return {message: preview.reason || 'quote_not_visible'};
    }
    const {offer_id, sku_id, option_name, quantity, destination} = preview.quote;
    quoteProbe = {offer_id, sku_id, option_name, quantity, destination};
    if (isYiwugo) {
      await new Promise(resolve => setTimeout(resolve, 450));
      if (!(await chrome.tabs.get(tabId)).active) throw Error('当前标签已切换，请回到采购页重新采集。');
      const capture = await readQuote(tabId, probe.documentId, null, url);
      if (JSON.stringify(capture.quote) !== JSON.stringify(preview.quote) || capture.status !== preview.status) {
        throw Error('采购选项、数量或金额仍在变化，请在预览更新完成后再次采集。');
      }
      capture.quote.confirmed_snapshot = true;
      const state = await api('/purchase-preview', {capture});
      if (capture.quote.shipping_fee_cny === null && /待议|另议|到付/u.test(capture.quote.shipping_text || '')) {
        return {state, message: '义乌购预览已保存。运费待商家报价，含运费总额待核。'};
      }
      return {state, message: state.purchase_preview?.blockers?.length ?
        '义乌购报价已保存，目的地区或金额仍有待核项，详见批次报告。' : '义乌购订单报价已保存。'};
    }
  } else if (isYiwugo) {
    throw Error('请选好义乌购商品数量后点击「采集订单运费」。');
  }

  const claim = await api('/claim', quoteMode ? {url, kind: 'quote', quote_probe: quoteProbe} : {url});
  const task = claim.task;
  if (!task) {
    const guard = await recordShopeeGuardEvent(url, 'ok');
    return {state: claim.status, message: claim.reason || '当前页面没有可采任务。', ...(guard ? {guard} : {})};
  }
  const attempt = {task_id: task.id, attempt: task.attempts};
  try {
    const current = await chrome.tabs.get(tabId);
    if (!current.active) throw Error('当前标签已切换，请回到商品页重新点击补采。');
    let capture;
    if (quoteMode && task.kind === 'quote') {
      const first = await readQuote(tabId, probe.documentId, task, url);
      await new Promise(resolve => setTimeout(resolve, 450));
      if (!(await chrome.tabs.get(tabId)).active) throw Error('当前标签已切换，请回到订单预览页重新采集。');
      capture = await readQuote(tabId, probe.documentId, task, url);
      const {offer_id, sku_id, option_name, quantity, destination} = capture.quote || {};
      if (JSON.stringify({offer_id, sku_id, option_name, quantity, destination}) !== JSON.stringify(quoteProbe) ||
          !capture.quote || first.status !== capture.status ||
          JSON.stringify(first.quote) !== JSON.stringify(capture.quote)) {
        throw Error('采购选项、数量或金额仍在变化，请在预览更新完成后再次采集。');
      }
      capture.quote.confirmed_snapshot = true;
    } else if (!quoteMode && task.kind !== 'quote') {
      const {keyword, container_selectors, max_cards, category_pattern, product_category} = task.context || {};
      const pageTask = {kind: task.kind, platform: task.platform, url,
        context: {keyword, container_selectors, max_cards, category_pattern, product_category}};
      const [read] = await chrome.scripting.executeScript({
        target: {tabId, documentIds: [probe.documentId]},
        // The 1688 inline public SKU model lives in page script context.
        world: task.kind === 'supplier_detail' ? 'MAIN' : 'ISOLATED',
        func: collectPage,
        args: [JSON.parse(JSON.stringify(pageTask)), url],
      });
      if (!read?.result || read.result.page_changed) throw Error('页面在补采期间发生变化。');
      capture = read.result;
    } else {
      throw Error('补采类型和任务不一致，请刷新本机批次后重新连接。');
    }
    if (JSON.stringify(capture).length > 3_000_000) throw Error('页面商品数据超过单次采集大小限制。');
    const state = await api('/result', {...attempt, capture});
    const guard = await recordShopeeGuardEvent(url, capture?.status || 'ok');
    const message = state.task_status === 'done' ? (quoteMode ? '订单报价已保存，详见批次报告。' : '本页已保存。') :
      state.task_reason || state.task_status || capture.status;
    return {state, message, ...(guard ? {guard} : {})};
  } catch (error) {
    try { await api('/release', attempt); }
    catch { throw Error(error.message + ' 本机暂未确认释放任务，请查看接力状态。'); }
    throw error;
  }
}

chrome.runtime.onMessage.addListener((request, sender, respond) => {
  if (sender.id !== chrome.runtime.id || sender.url !== chrome.runtime.getURL('popup.html')) return false;
  (async () => {
    if (request.action === 'shopee-guard-status') return {guard: await getShopeeGuardStatus()};
    if (request.action === 'status') return {state: await api('/status')};
    if (busy) throw Error('当前操作尚未完成。');
    busy = true;
    try {
      if (request.action === 'shopee-guard-reset') {
        return {guard: await resetShopeeGuard(), message: '已手动解除 Shopee 冷却锁。'};
      }
      if (request.action === 'pair') {
        if (!validPairing(request.pairing)) throw Error('连接文件格式不符。');
        const {schema_version, endpoint, token} = request.pairing;
        const pairing = {schema_version, endpoint, token};
        const state = await api('/status', undefined, pairing);
        await chrome.storage.local.set({pairing});
        return {state, message: '已连接本机研究批次。'};
      }
      if (['capture-current', 'capture-quote'].includes(request.action) && Number.isInteger(request.tabId)) {
        return await captureTab(request.tabId, request.action === 'capture-quote');
      }
      if (request.action === 'workbench-read-quote' && Number.isInteger(request.tabId)) {
        return await readWorkbenchQuote(request.tabId, request.expectedUrl);
      }
      if (request.action === 'discovery-capture' && Number.isInteger(request.tabId)) {
        return await captureDiscovery(request.tabId, request.mode);
      }
      throw Error('未识别的操作。');
    } finally {
      busy = false;
    }
  })().then(respond, error => respond({error: error.message}));
  return true;
});

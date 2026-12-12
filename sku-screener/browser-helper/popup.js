const pairingInput = document.getElementById('pairing');
const captureButton = document.getElementById('capture');
const captureQuoteButton = document.getElementById('capture-quote');
const refreshButton = document.getElementById('refresh');
const statusBox = document.getElementById('status');
const shopeeGuardBanner = document.getElementById('shopee-guard-banner');

const labels = {
  platform_paused: '该平台已暂停。确认平台恢复后，从项目命令行解除暂停。',
  no_matching_task: '当前页没有待补采任务。请从本机批次报告打开待补采链接。',
  task_already_claimed: '此任务正在处理，请刷新状态。',
  product_skus_not_visible: '本页未显示可绑定商品的 SKU 数据',
  supplier_model_unavailable: '本页未读到可绑定的 1688 SKU 或可识别的订购行。',
  supplier_order_rows_unbound: '已保存页面上的规格、单价和库存。SKU 编号待核，详情见批次报告。',
  supplier_model_conflict: '本页识别到相互冲突的 1688 SKU 数据。',
  scoped_search_cards_not_found: '没有读到当前搜索结果。等商品卡片显示后可再次补采。',
  supplier_search_no_relevant_cards: '搜索结果中没有符合本批次标题条件的候选。',
  product_data_not_visible: '本页未显示可识别的商品数据',
  manual_browser_kind_unsupported: '本页类型不支持手动补采',
  quote_not_visible: '未找到订购汇总。请先选定一个规格和数量，让货款和运费显示。',
  quote_preview_saved_with_blockers: '预览已保存。规格、地区或金额仍有待核项，详见批次报告。',
  quote_offer_not_in_batch: '此商品还不在本机批次中。请先在批次配置加入这条 1688 商品链接。',
  quote_offer_identity_unverified: '未能核对当前 1688 商品编号，请从本机批次报告打开原商品。',
  quote_quantity_unverified: '未能核对当前采购数量，请在商品页选好数量再采集。',
  quote_selected_order_row_missing: '未能识别所选规格，请只选择一个规格再采集。',
  task_already_captured: '这条预览或商品已保存，详见批次报告。',
  verification_required: '平台要求验证',
  login_required: '平台要求登录',
  platform_access_unavailable: '平台访问不可用',
  rate_limited: '平台限流',
  shopee_cooldown_active: '已触发 Shopee 风控熔断，请等待冷却结束后再操作。',
  shopee_too_fast: 'Shopee 抓取间隔过短，请稍等片刻再抓取下一页。',
  shopee_daily_limit_reached: '今日 Shopee 抓取次数已达安全上限，建议改用 CSV 导入或次日继续。',
};

function render(result) {
  if (result?.error) {
    statusBox.textContent = result.error;
    return;
  }
  const lines = [labels[result?.message] || result?.message || '已连接本机研究批次。'];
  const state = result?.state;
  const counts = state?.task_counts;
  if (counts) {
    lines.push('待补采 ' + counts.pending + ' · 处理中 ' + counts.running + ' · 已暂停 ' + counts.paused +
      ' · 未采全 ' + counts.failed + ' · 已保存 ' + counts.done);
  }
  if (Number.isInteger(state?.purchase_previews_saved)) {
    lines.push('已保存义乌购报价 ' + state.purchase_previews_saved + ' 笔');
  }
  if (Array.isArray(state?.persistent_pauses)) {
    for (const pause of state.persistent_pauses) {
      lines.push(pause.platform + ' ' + pause.market + '：' + (labels[pause.reason] || pause.reason));
    }
  }
  statusBox.textContent = lines.join('\n');
}

function renderShopeeGuard(guard) {
  if (!shopeeGuardBanner) return;
  shopeeGuardBanner.replaceChildren();
  if (!guard) {
    shopeeGuardBanner.textContent = '';
    return;
  }
  const textNode = document.createElement('div');
  if (guard.locked) {
    const reasonText = labels[guard.lastReason] || guard.lastReason || '风险限制';
    shopeeGuardBanner.style.background = '#fdecec';
    shopeeGuardBanner.style.color = '#8a2522';
    shopeeGuardBanner.style.borderColor = '#e5a4a2';
    textNode.textContent = `Shopee 安全护栏：已熔断（${reasonText}）· 剩余约 ${guard.remainingMinutes} 分钟 · 今日 ${guard.count}/${guard.dailyLimit} 次`;
    shopeeGuardBanner.append(textNode);
    const unlockBtn = document.createElement('button');
    unlockBtn.type = 'button';
    unlockBtn.textContent = '确认恢复并解锁';
    unlockBtn.style.cssText = 'margin:6px 0 0;padding:4px 8px;font-size:12px;background:#8a2522;color:#fff;border:0;border-radius:4px;cursor:pointer';
    unlockBtn.addEventListener('click', async () => {
      if (!window.confirm('确认 Shopee 账号验证已解除且页面访问已恢复正常？解锁后请放慢手动浏览频率。')) return;
      unlockBtn.disabled = true;
      try {
        const res = await chrome.runtime.sendMessage({action: 'shopee-guard-reset'});
        if (res?.error) {
          statusBox.textContent = res.error;
        } else {
          if (res?.message) statusBox.textContent = res.message;
          if (res?.guard) renderShopeeGuard(res.guard);
          else await refreshShopeeGuard();
        }
      } catch (err) {
        statusBox.textContent = err?.message || String(err);
      } finally {
        unlockBtn.disabled = false;
      }
    });
    shopeeGuardBanner.append(unlockBtn);
    return;
  }
  if (guard.count >= guard.dailyLimit) {
    shopeeGuardBanner.style.background = '#fff6e0';
    shopeeGuardBanner.style.color = '#7a4f01';
    shopeeGuardBanner.style.borderColor = '#e6c26e';
    textNode.textContent = `Shopee 安全护栏：今日已抓取 ${guard.count}/${guard.dailyLimit} 次（已达安全上限），建议改用 CSV 导入或次日继续。`;
    shopeeGuardBanner.append(textNode);
    return;
  }
  shopeeGuardBanner.style.background = '#edf4ef';
  shopeeGuardBanner.style.color = '#17392f';
  shopeeGuardBanner.style.borderColor = '#b8ccc1';
  textNode.textContent = `Shopee 安全护栏：正常 · 今日已抓取 ${guard.count}/${guard.dailyLimit} 次`;
  shopeeGuardBanner.append(textNode);
}

async function refreshShopeeGuard() {
  if (!shopeeGuardBanner) return;
  try {
    const res = await chrome.runtime.sendMessage({action: 'shopee-guard-status'});
    if (res?.guard) renderShopeeGuard(res.guard);
  } catch {
    // Ignore transient service worker wakeup errors.
  }
}

async function run(makeRequest) {
  const controls = [pairingInput, captureButton, captureQuoteButton, refreshButton];
  for (const control of controls) control.disabled = true;
  try {
    const request = await makeRequest();
    if (request) {
      const result = await chrome.runtime.sendMessage(request);
      render(result);
      if (result?.guard) renderShopeeGuard(result.guard);
    }
  } catch (error) {
    render({error: error.message});
  } finally {
    for (const control of controls) control.disabled = false;
    refreshShopeeGuard();
  }
}

pairingInput.addEventListener('change', () => run(async () => {
  const file = pairingInput.files[0];
  if (!file) return null;
  if (file.size > 8192) throw Error('本机连接文件大小异常。');
  try { return {action: 'pair', pairing: JSON.parse(await file.text())}; }
  catch { throw Error('连接文件格式不符。'); }
  finally { pairingInput.value = ''; }
}));

function captureCurrent(action) {
  return run(async () => {
    const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
    if (!Number.isInteger(tab?.id)) throw Error('未找到要补采的当前标签。');
    return {action, tabId: tab.id};
  });
}

captureButton.addEventListener('click', () => captureCurrent('capture-current'));
captureQuoteButton.addEventListener('click', () => captureCurrent('capture-quote'));

refreshButton.addEventListener('click', () => run(() => ({action: 'status'})));
run(() => ({action: 'status'}));
refreshShopeeGuard();

function initWorkbenchPopup() {
  const byId = (name) => document.getElementById(`workbench-${name}`);
  const panel = byId('panel');
  const productBox = byId('product');
  const pairingSettings = byId('pairing-settings');
  const pairStatus = byId('pair-status');
  const port = byId('port');
  const token = byId('token');
  const pushForm = byId('push-form');
  const pushControls = byId('push-controls');
  const title = byId('title');
  const market = byId('market');
  const monthly = byId('sales');
  const monthlyConfirmed = byId('sales-confirm');
  const confirmObservation = byId('confirm');
  const target = byId('target');
  const skuQuery = byId('sku-query');
  const skuSelect = byId('sku');
  const status = byId('status');
  const openSku = byId('open-sku');
  const marketCurrencies = {SG: 'SGD', MY: 'MYR', PH: 'PHP', TH: 'THB', VN: 'VND'};
  const productPlatforms = {shopee: 'Shopee', tiktok: 'TikTok Shop', '1688': '1688', yiwugo: '义乌购'};
  let initialized = false;
  let trustedStorage = false;
  let busy = false;
  let client = null;
  let page = null;
  let quote = null;

  function setStatus(box, message, error = false) {
    box.textContent = message;
    box.classList.toggle('workbench-error', error);
  }

  function showFields(name, visible) {
    const fields = byId(name);
    fields.hidden = !visible;
    fields.disabled = !visible;
  }

  function syncView() {
    const overseas = page?.product.kind === 'overseas';
    pushForm.hidden = !page;
    pushControls.disabled = busy || !client;
    byId('pair-submit').disabled = busy || !trustedStorage;
    port.disabled = busy;
    token.disabled = busy;
    showFields('overseas', overseas);
    showFields('supplier', Boolean(page && !overseas));
    showFields('existing', target.value === 'existing');
    showFields('new', target.value === 'new');
    byId('submit').disabled = !overseas && !quote;
    byId('price-label').textContent = marketCurrencies[market.value]
      ? `当前实付商品单价（${marketCurrencies[market.value]}）` : '当前实付商品单价';
    const price = byId('price');
    price.step = market.value === 'VN' ? '1' : '0.01';
    price.min = price.step;
    const hasSales = monthly.value !== '';
    byId('sales-confirm-row').hidden = !hasSales;
    monthlyConfirmed.required = hasSales;
  }

  function unpair(message) {
    client = null;
    pairingSettings.open = true;
    setStatus(pairStatus, message, true);
  }

  async function runWorkbench(action, feedback = status) {
    if (busy) return;
    busy = true;
    syncView();
    try {
      await action();
    } catch (error) {
      if (error.status === 401 && feedback !== pairStatus) unpair(error.message);
      setStatus(feedback, error.message, true);
    } finally {
      busy = false;
      syncView();
    }
  }

  async function getPage() {
    const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
    if (!Number.isInteger(tab?.id)) return null;
    const product = detectWorkbenchProduct(tab.url);
    return product ? {tab: {id: tab.id, url: tab.url, title: tab.title}, product} : null;
  }

  async function currentPage() {
    const active = await getPage();
    if (!active || active.tab.id !== page.tab.id || active.tab.url !== page.tab.url) {
      confirmObservation.checked = false;
      throw new Error('当前商品页已变化。请在目标商品页重新打开扩展。');
    }
    return active;
  }

  function showSkuChoices(items) {
    const previous = skuSelect.value;
    const placeholder = document.createElement('option');
    placeholder.value = '';
    placeholder.textContent = items.length ? '请选择 SKU' : '无符合条件的 SKU';
    skuSelect.replaceChildren(placeholder);
    for (const item of items) {
      if (!Number.isSafeInteger(item?.id) || item.id < 1) continue;
      const option = document.createElement('option');
      option.value = String(item.id);
      option.textContent = `#${item.id} ${item.name_zh || item.slug || ''}`;
      skuSelect.append(option);
    }
    if (Array.from(skuSelect.options).some((option) => option.value === previous)) skuSelect.value = previous;
  }

  async function findSkus() {
    await runWorkbench(async () => {
      setStatus(status, '正在筛选本机 SKU…');
      showSkuChoices(await client.listSkus(skuQuery.value));
      setStatus(status, skuSelect.options.length > 1 ? '请选择要关联的 SKU。' : '无匹配 SKU，可更改筛选条件或新建。');
    });
  }

  async function readQuote(active) {
    const result = await chrome.runtime.sendMessage({
      action: 'workbench-read-quote', tabId: active.tab.id, expectedUrl: active.tab.url,
    });
    if (result?.error) throw new Error(result.error);
    return {preview: result?.preview, quote: readWorkbenchSupplierQuote(active.tab.url, result?.preview)};
  }

  function showQuote(result) {
    quote = result;
    const info = result.quote;
    byId('moq').max = String(info.quote_quantity);
    const freight = info.quote_freight_cny == null ? '' : ` · 预览运费 ¥${info.quote_freight_cny}`;
    const destination = info.quote_destination ? ` · 收货地 ${info.quote_destination}` : (freight ? ' · 收货地待核' : '');
    setStatus(byId('quote-status'), `已读到 ${info.variant} · 选中 ${info.quote_quantity} 件 · 商品金额 ¥${info.goods_amount_cny} · 单价 ¥${info.piece_price_cny}${freight}${destination}`);
  }

  panel.addEventListener('toggle', async () => {
    if (!panel.open || initialized) return;
    initialized = true;
    await runWorkbench(async () => {
      try {
        page = await getPage();
        if (!page) {
          setStatus(productBox, '请在支持的 Shopee、TikTok Shop 或国内采购商品页使用。');
        } else {
          const {product, tab} = page;
          const platform = productPlatforms[product.platform] || product.platform;
          setStatus(productBox, `当前页 · ${platform}${product.market ? ` ${product.market}` : ''}`);
          title.value = product.checkout ? '' : String(tab.title || '').trim().slice(0, 500);
          byId('new-name').value = title.value.slice(0, 240);
          market.value = product.market || '';
          market.disabled = Boolean(product.market);
          byId('confirm-text').textContent = product.kind === 'overseas'
            ? ' 我已在当前页选中填写的规格，并核实填写的是该变体当前可购的当地商品单价。'
            : ' 我已核实当前订购区中的规格、数量、商品金额及所填的起订量。';
        }
      } catch (error) {
        setStatus(productBox, error.message, true);
      }
      try {
        await chrome.storage.local.setAccessLevel({accessLevel: 'TRUSTED_CONTEXTS'});
        trustedStorage = true;
        const {storageKey, createWorkbenchClient} = WorkbenchClient;
        const stored = (await chrome.storage.local.get(storageKey))[storageKey];
        if (!stored) {
          pairingSettings.open = true;
          setStatus(pairStatus, '粘贴配对码后即可选择或新建 SKU。');
          return;
        }
        const connection = createWorkbenchClient(stored);
        port.value = String(stored.port);
        if (page) showSkuChoices(await connection.listSkus());
        client = connection;
        setStatus(pairStatus, `已配对本机端口 ${stored.port}。`);
      } catch (error) {
        unpair(trustedStorage ? error.message : '扩展无法限制配对码的存储访问，请更新 Chrome 或 Edge 后重试。');
      }
    });
  });

  byId('pair-form').addEventListener('submit', (event) => {
    event.preventDefault();
    if (!trustedStorage || busy) return;
    const entered = token.value;
    token.value = '';
    return runWorkbench(async () => {
      setStatus(pairStatus, '正在验证本机配对…');
      const {storageKey, normalizePairing, createWorkbenchClient} = WorkbenchClient;
      const pairing = normalizePairing({port: port.value, token: entered});
      const connection = createWorkbenchClient(pairing);
      const items = await connection.listSkus();
      await chrome.storage.local.set({[storageKey]: pairing});
      client = connection;
      if (page) {
        skuSelect.value = '';
        showSkuChoices(items);
      }
      setStatus(pairStatus, `已保存本机端口 ${pairing.port} 的配对。`);
      setStatus(status, '');
    }, pairStatus);
  });

  target.addEventListener('change', syncView);
  byId('find-sku').addEventListener('click', findSkus);
  skuQuery.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') {
      event.preventDefault();
      return findSkus();
    }
  });

  for (const name of ['title', 'market', 'price', 'variant', 'moq']) {
    byId(name).addEventListener('input', () => {
      confirmObservation.checked = false;
      syncView();
    });
  }
  monthly.addEventListener('input', () => {
    monthlyConfirmed.checked = false;
    syncView();
  });

  byId('read-quote').addEventListener('click', () => runWorkbench(async () => {
    quote = null;
    confirmObservation.checked = false;
    setStatus(byId('quote-status'), '正在核对当前订购报价…');
    showQuote(await readQuote(await currentPage()));
  }, byId('quote-status')));

  pushForm.addEventListener('submit', (event) => {
    event.preventDefault();
    if (!client || busy || !pushForm.reportValidity()) return;
    return runWorkbench(async () => {
      openSku.hidden = true;
      const active = await currentPage();
      const fields = {title: title.value, confirmed: confirmObservation.checked};
      let preview;
      if (active.product.kind === 'supplier') {
        if (!quote) throw new Error('请先读取当前订购区的选中报价。');
        let fresh;
        try {
          fresh = await readQuote(active);
        } catch (error) {
          quote = null;
          confirmObservation.checked = false;
          setStatus(byId('quote-status'), error.message, true);
          throw error;
        }
        if (JSON.stringify(quote.quote) !== JSON.stringify(fresh.quote)) {
          showQuote(fresh);
          confirmObservation.checked = false;
          throw new Error('选中报价已变化。请按刚读取的报价重新确认。');
        }
        preview = fresh.preview;
        fields.moq_pieces = byId('moq').value;
      } else {
        Object.assign(fields, {
          market: market.value,
          variant: byId('variant').value,
          price_local: byId('price').value,
          monthly_sales: monthly.value,
          monthly_sales_confirmed: monthlyConfirmed.checked,
        });
      }
      const observation = prepareWorkbenchObservation(active.tab.url, fields, preview);
      if (active.product.kind === 'supplier' && byId('select-quote').checked) observation.select_quote = true;
      const payload = {observation};
      if (target.value === 'existing') {
        payload.sku_id = Number(skuSelect.value);
        if (!Number.isSafeInteger(payload.sku_id) || payload.sku_id < 1) throw new Error('请选择一个已有 SKU。');
      } else {
        const name = byId('new-name').value.trim();
        if (!name) throw new Error('请输入新 SKU 名称。');
        const weight = byId('weight').value;
        payload.new_sku = {name_zh: name, ...(weight ? {weight_g: weight} : {})};
      }
      setStatus(status, '正在推送并重算工作台…');
      const result = await client.ingest(payload);
      confirmObservation.checked = false;
      openSku.href = client.skuUrl(result.sku_id);
      openSku.hidden = false;
      setStatus(status, `已保存到 SKU #${result.sku_id}，工作台已重新测算。`);
    });
  });
}

initWorkbenchPopup();

function initDiscoveryPopup() {
  const categoryEl = document.getElementById('discovery-category');
  const listBtn = document.getElementById('discovery-capture-list');
  const reviewBtn = document.getElementById('discovery-capture-reviews');
  const statusEl = document.getElementById('discovery-status');
  if (!categoryEl || !listBtn || !reviewBtn || !statusEl) return;

  const CATEGORY_STORAGE_KEY = 'skuDiscoveryCategory';
  chrome.storage.local.get(CATEGORY_STORAGE_KEY).then(saved => {
    const val = saved?.[CATEGORY_STORAGE_KEY];
    if (val && Array.from(categoryEl.options).some(o => o.value === val)) {
      categoryEl.value = val;
    }
  }).catch(() => {});
  categoryEl.addEventListener('change', () => {
    chrome.storage.local.set({[CATEGORY_STORAGE_KEY]: categoryEl.value}).catch(() => {});
  });

  function openPairingPanel() {
    const wbPanel = document.getElementById('workbench-panel');
    const pairSettings = document.getElementById('workbench-pairing-settings');
    if (wbPanel) wbPanel.open = true;
    if (pairSettings) pairSettings.open = true;
  }

  async function runDiscoveryCapture(mode) {
    const selectedCategory = categoryEl.value;
    listBtn.disabled = true;
    reviewBtn.disabled = true;
    categoryEl.disabled = true;
    statusEl.className = 'status';
    statusEl.textContent = mode === 'list' ? '正在抓取当前搜索列表…' : '正在抓取当前商品 1–3 星差评…';
    try {
      const stored = await chrome.storage.local.get(WorkbenchClient.storageKey);
      const pairing = stored?.[WorkbenchClient.storageKey];
      if (!pairing) {
        openPairingPanel();
        throw new Error('尚未配对本机工作台，请先在上方「推送到本机 SKU 工作台」中填写端口与 43 位配对码。');
      }
      const client = WorkbenchClient.createWorkbenchClient(pairing);
      const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
      if (!tab?.id) throw new Error('未找到当前活动标签页。');
      const captured = await chrome.runtime.sendMessage({action: 'discovery-capture', tabId: tab.id, mode});
      if (!captured || captured.error) throw new Error(captured?.error || '页面抓取失败。');
      if (mode === 'list' && (!Array.isArray(captured.items) || captured.items.length === 0)) {
        throw new Error('当前页面未提取到商品卡片，请先向下滚动加载列表后再试。');
      }
      if (mode === 'reviews' && (!Array.isArray(captured.reviews) || captured.reviews.length === 0)) {
        throw new Error('当前商品页未提取到 1–3 星差评，请先切换至 1–3 星筛选标签并滚动加载评价后再试。');
      }
      const payload = {
        mode,
        category_bucket: selectedCategory,
        source_type: captured.source_type,
        page_url: captured.page_url,
        ...(mode === 'list' ? {items: captured.items} : {product: captured.product, reviews: captured.reviews || []}),
      };
      const res = await client.ingestDiscovery(payload);
      if (mode === 'list') {
        statusEl.textContent = `列表已入库：新增 ${res.inserted} 条，去重跳过 ${res.deduped} 条（status=new）。`;
      } else {
        statusEl.textContent = `差评已入库：新增差评 ${res.reviews_inserted} 条，去重 ${res.reviews_deduped} 条（候选新建 ${res.inserted}）。`;
      }
    } catch (err) {
      if (err?.status === 401 || /401|未授权|配对/.test(err?.message || '')) {
        openPairingPanel();
      }
      statusEl.className = 'status workbench-error';
      statusEl.textContent = err?.message || String(err);
    } finally {
      listBtn.disabled = false;
      reviewBtn.disabled = false;
      categoryEl.disabled = false;
      refreshShopeeGuard();
    }
  }

  listBtn.addEventListener('click', () => runDiscoveryCapture('list'));
  reviewBtn.addEventListener('click', () => runDiscoveryCapture('reviews'));
}

initDiscoveryPopup();

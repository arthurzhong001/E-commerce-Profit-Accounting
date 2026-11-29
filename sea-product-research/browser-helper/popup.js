const pairingInput = document.getElementById('pairing');
const captureButton = document.getElementById('capture');
const captureQuoteButton = document.getElementById('capture-quote');
const refreshButton = document.getElementById('refresh');
const statusBox = document.getElementById('status');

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

async function run(makeRequest) {
  const controls = [pairingInput, captureButton, captureQuoteButton, refreshButton];
  for (const control of controls) control.disabled = true;
  try {
    const request = await makeRequest();
    if (request) render(await chrome.runtime.sendMessage(request));
  } catch (error) {
    render({error: error.message});
  } finally {
    for (const control of controls) control.disabled = false;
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

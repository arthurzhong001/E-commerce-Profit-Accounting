'use strict';

const STAGE_LABELS = {
  inbox: '待筛', sourcing: '寻源中', verifying: '待核价',
  shortlist: '候选池', sampling: '已打样', rejected: '已淘汰',
};
const LISTING_CONFIDENCE_LABELS = new Map([
  ['verified_variant', '实测同规格变体价'], ['unverified_listing', '公开挂牌价'],
  ['unverified_range', '区间价'], ['simulated_target', '反推模拟价'],
]);
const LISTING_SOURCE_LABELS = new Map([
  ['apify', 'Apify'], ['apify_reverse', 'Apify 反查待核规格'], ['manual', '手工录入'], ['csv_import', 'CSV 导入'], ['web_import', '网页导入'],
  ['browser_helper', '浏览器扩展核价'],
]);
const PLATFORM_LABELS = new Map([['shopee', 'Shopee'], ['tiktok', 'TikTok Shop']]);
const MARKET_SEARCH = [
  {market: 'SG', label: 'SG 新加坡', language: 'en'},
  {market: 'MY', label: 'MY 马来西亚', language: 'ms'},
  {market: 'PH', label: 'PH 菲律宾', language: 'en'},
  {market: 'TH', label: 'TH 泰国', language: 'th'},
  {market: 'VN', label: 'VN 越南', language: 'vi'},
];

const state = {
  bucket: 'recommended', markets: 'MY,SG', search: '',
  selectedId: null, items: [], settings: null, activeDetail: null,
  bucketCounts: null, sourcing: new Map(), batchPollTimer: null,
};

const $ = (id) => document.getElementById(id);

function esc(v) {
  return String(v ?? '').replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
}

function toast(msg) {
  const el = $('toast');
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { el.hidden = true; }, 3200);
}

async function api(url, opts = {}) {
  const res = await fetch(url, {
    headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const error = new Error(data.error || `请求失败 (${res.status})`);
    error.status = res.status;
    throw error;
  }
  return data;
}

function fmtMoney(v) {
  return v == null ? '-' : `¥${Number(v).toFixed(2)}`;
}
function fmtPct(v) {
  return v == null ? '-' : `${(Number(v) * 100).toFixed(1)}%`;
}

function trialCashBreakdown(batch) {
  if (batch?.trial_cash_reserve_cny == null) return '';
  return `货款 ${fmtMoney(batch.purchase_goods_cny)} + 国内运费 ${fmtMoney(batch.batch_domestic_freight_cny)} + 包材及退货损耗缓冲 ${fmtMoney(batch.trial_cash_reserve_cny)}（${fmtPct(batch.trial_cash_reserve_rate)}）`;
}

function sendJson(url, body, method = 'POST') {
  return api(url, {method, body: JSON.stringify(body)});
}

function workFeedback(element, message, error = false) {
  element.textContent = message;
  element.dataset.error = String(error);
}

let listRequestSeq = 0;

function switchBucket(bucket) {
  state.bucket = bucket;
  $('stageTabs').querySelectorAll('.tab').forEach((t) => {
    t.classList.toggle('active', t.getAttribute('data-bucket') === bucket);
  });
  loadList();
}

async function loadList() {
  const reqSeq = ++listRequestSeq;
  const params = new URLSearchParams();
  if (state.bucket) params.set('bucket', state.bucket);
  if (state.markets) {
    if (state.markets.includes(',')) params.set('markets', state.markets);
    else params.set('market', state.markets);
  }
  if (state.search.trim()) params.set('search', state.search.trim());
  const data = await api(`/api/skus?${params.toString()}`);
  if (reqSeq !== listRequestSeq) return;
  state.items = data.items || [];
  state.settings = data.settings;
  state.bucketCounts = data.bucket_counts || { recommended: 0, needs_sourcing: 0, rejected: 0 };

  const s = data.settings;
  const capMode = s.strict_capital_gate ? '硬上限' : '弱参考';
  $('settingsBadge').textContent =
    `净利>=¥${s.min_profit_cny} 且 净利率>=${Math.round(Number(s.target_net_margin) * 100)}% · 首批库存(${capMode})<=¥${s.max_trial_cash_cny}`;
  $('kpiRecommended').textContent = state.bucketCounts.recommended || 0;
  $('kpiNeedsSourcing').textContent = state.bucketCounts.needs_sourcing || 0;
  $('kpiRejected').textContent = state.bucketCounts.rejected || 0;

  document.querySelectorAll('[data-bcnt]').forEach((el) => {
    const k = el.getAttribute('data-bcnt');
    el.textContent = state.bucketCounts[k] || 0;
  });

  renderTable();
  if (state.selectedId && state.items.some((x) => x.id === state.selectedId)) {
    await loadDetail(state.selectedId);
  } else if (state.items.length > 0) {
    await loadDetail(state.items[0].id);
  } else {
    state.selectedId = null;
    state.activeDetail = null;
    $('detailPanel').innerHTML = '<div class="empty-detail">点击左侧任意商品查看费用拆解、真实报价与核价操作。</div>';
  }
}

function renderTable() {
  const tbody = $('skuTableBody');
  if (!state.items.length) {
    if (state.bucket === 'recommended') {
      const pendingCnt = state.bucketCounts?.needs_sourcing || 0;
      tbody.innerHTML = `<tr><td colspan="5" class="empty-banner">
        <strong>当前暂无真实达标的推荐商品</strong>
        <p>系统绝不使用假设采购价冒充达标。当前筛选范围有 <strong>${pendingCnt}</strong> 款待查国内工厂价商品。</p>
        <div class="empty-actions">
          <button type="button" class="btn btn-primary" data-empty-action="batch">立即免费自动寻源（爱采购+义乌购）</button>
          <button type="button" class="btn" data-empty-action="sourcing">查看待查 1688 列表</button>
        </div>
      </td></tr>`;
      return;
    }
    tbody.innerHTML = '<tr><td colspan="5" class="empty">当前筛选条件下没有匹配商品</td></tr>';
    return;
  }
  tbody.innerHTML = state.items.map((r) => {
    const l = r.primary_listing;
    const q = r.active_quote;
    const selCls = r.id === state.selectedId ? 'selected' : '';
    const mkt = l?.market || r.best_market || '-';
    const plat = PLATFORM_LABELS.get(l?.platform || r.best_platform) || (l?.platform || r.best_platform || '-');
    const wText = r.weight_g ? `${r.weight_g}g` : '缺实重(待测)';

    let overseasCell = '<span class="sku-slug">无海外观测</span>';
    if (l) {
      const lUrl = listingUrl(l.url);
      const linkHtml = lUrl ? `<a class="ext-link" href="${esc(lUrl)}" target="_blank" rel="noopener noreferrer">链接↗</a>` : '';
      const salesTxt = l.monthly_sales != null ? `月销 ${l.monthly_sales}` : (l.sales_raw ? `累计 ${l.sales_raw}` : '无销量');
      const price = r.active_snapshot_id ? r.retail_price_local : l.price_local;
      overseasCell = `<div><strong>${esc(l.currency || '')} ${esc(price ?? '-')}</strong>${linkHtml}</div><span class="sku-slug">${esc(salesTxt)}</span>`;
    }

    let factoryCell = '<span class="sku-slug">-</span>';
    const url1688 = listingUrl(r.search_1688_url);
    const link1688 = url1688 ? `<a class="ext-link" href="${esc(url1688)}" target="_blank" rel="noopener noreferrer">1688↗</a>` : '';
    if (q) {
      const qUrl = listingUrl(q.url);
      const qLink = qUrl ? `<a class="ext-link" href="${esc(qUrl)}" target="_blank" rel="noopener noreferrer">工厂↗</a>` : '';
      factoryCell = `<div><strong>¥${Number(q.piece_price_cny).toFixed(2)}</strong>${qLink}</div><span class="sku-slug">${esc(q.platform || '')} · MOQ ${q.moq_pieces || 1}</span>`;
    } else if (r.max_piece_price_cny != null) {
      factoryCell = `<div>上限 ≤ <strong>¥${Number(r.max_piece_price_cny).toFixed(2)}</strong>${link1688}</div><span class="sku-slug">单件裸货上限（已扣默认国内运费估算）</span>`;
    } else if (r.max_piece_price_range) {
      const rg = r.max_piece_price_range;
      const ceilings = [50, 150, 250].map((g) => `${g}g≤¥${Number(rg[`w${g}`]).toFixed(2)}`).join(' / ');
      factoryCell = `<div>${ceilings}${link1688}</div><span class="sku-slug">待测实重后查 1688</span>`;
    }

    const profitCell = (r.quote_count > 0 && r.best_profit_cny != null)
      ? `<strong>${fmtMoney(r.best_profit_cny)}</strong><span class="sku-slug">${fmtPct(r.best_net_margin)}</span>`
      : '<span class="sku-slug">-</span>';

    let badge = '<span class="tier-badge tier-sourcing">待查 1688</span>';
    if (r.result_bucket === 'recommended') {
      badge = r.verify_tier === 'verified_sample'
        ? '<span class="tier-badge tier-verified">已核实可拿样</span>'
        : '<span class="tier-badge tier-prelim">利润初筛通过（待补终审证据）</span>';
    } else if (r.result_bucket === 'rejected') {
      badge = '<span class="tier-badge tier-rejected">已淘汰</span>';
    }

    return `
      <tr class="${selCls}" data-id="${r.id}">
        <td>
          <span class="sku-name">${esc(r.name_zh)}</span>
          <span class="sku-slug">#${r.id} · ${esc(mkt)} / ${esc(plat)} · ${esc(wText)}</span>
        </td>
        <td>${overseasCell}</td>
        <td>${factoryCell}</td>
        <td class="num">${profitCell}</td>
        <td>${badge}<span class="reason-txt">${esc(r.reason_summary || '')}</span></td>
      </tr>`;
  }).join('');
}

async function pollBatchSourcing(jobId) {
  const bar = $('batchSourceBar');
  const txt = $('batchSourceText');
  const prog = $('batchSourceProgress');
  const btn = $('btnBatchSource');
  clearTimeout(state.batchPollTimer);
  bar.hidden = false;
  btn.disabled = true;
  try {
    const job = await api(`/api/pipeline/source-batch/${encodeURIComponent(jobId)}`);
    const total = Math.max(1, job.total || 1);
    const pct = Math.round(((job.done || 0) / total) * 100);
    prog.value = pct;
    txt.textContent = `免费寻源进度：${job.done}/${job.total}（已入库报价 ${job.imported_total} 条，新达标 ${job.passed_count} 款）`;
    if (job.status === 'running') {
      state.batchPollTimer = setTimeout(() => pollBatchSourcing(jobId), 1200);
      return;
    }
    btn.disabled = false;
    toast(`寻源完成：处理 ${job.total} 款，入库 ${job.imported_total} 条报价，达标 ${job.passed_count} 款`);
    setTimeout(() => { bar.hidden = true; }, 4000);
    await loadList();
  } catch (err) {
    btn.disabled = false;
    bar.hidden = true;
    toast(`批量寻源状态查询失败：${err.message}`);
  }
}

async function startBatchSourcing(extra = {}) {
  const markets = state.markets ? state.markets.split(',').filter(Boolean) : [];
  try {
    const job = await sendJson('/api/pipeline/source-batch', {
      markets: markets.length ? markets : undefined,
      limit: 20,
      only_missing_quotes: true,
      ...extra,
    });
    if (!job.total) {
      toast('当前筛选范围内没有需要补查报价的商品');
      return;
    }
    await pollBatchSourcing(job.job_id);
  } catch (err) {
    toast(err.message);
  }
}

async function finishImport(summary, result) {
  const message = result.sourcing_warning
    ? `${summary} 自动寻源未启动。${result.sourcing_warning}`
    : summary;
  $('modalImport').close();
  toast(message);
  if (result.sourcing_job?.job_id) pollBatchSourcing(result.sourcing_job.job_id);
  try {
    await loadList();
  } catch (err) {
    toast(`${message} 列表刷新失败。${err.message}`);
  }
}

async function loadDetail(id) {
  state.selectedId = id;
  const markets = state.markets;
  const query = markets ? `?markets=${encodeURIComponent(markets)}` : '';
  const det = await api(`/api/skus/${id}${query}`);
  if (state.selectedId !== id || state.markets !== markets) return;
  state.activeDetail = det;
  renderTable();
  renderDetail(det);
}

function listingUrl(value) {
  try {
    const url = new URL(value);
    if ((url.protocol === 'http:' || url.protocol === 'https:') && !url.username && !url.password) {
      return url.href;
    }
  } catch {
    // Imported observations may have missing or malformed links.
  }
  return '';
}

function isSearchPageUrl(href) {
  try {
    const u = new URL(href);
    const host = u.hostname.toLowerCase();
    const path = u.pathname.toLowerCase();
    if (host === 's.1688.com' && (path.includes('offer_search') || path.includes('/search'))) return true;
    if ((host === 'www.yiwugo.com' || host === 'yiwugo.com') && path.startsWith('/search/')) return true;
    if (host === 'b2b.baidu.com' && (path === '/s' || path.startsWith('/s/'))) return true;
  } catch {
    return false;
  }
  return false;
}

function renderListings(listings) {
  if (!listings.length) return '<div class="snap-meta">暂无海外在售观测。</div>';
  return listings.map((listing) => {
    const platform = PLATFORM_LABELS.get(listing.platform) || listing.platform;
    const source = LISTING_SOURCE_LABELS.get(listing.source) || listing.source || '待核实';
    const url = listingUrl(listing.url);
    const price = listing.price_local;
    const hasPrice = price != null && String(price).trim() !== '';
    const isApify = listing.source === 'apify' || listing.source === 'apify_reverse';
    const isApifyRange = isApify && listing.price_confidence === 'unverified_range';
    const priceText = hasPrice ? `${price} ${listing.currency || '当地币'}${isApifyRange ? ' 起' : ''}` : '待核实';
    const confidence = LISTING_CONFIDENCE_LABELS.get(listing.price_confidence) || '待核实';
    let variant = '';
    if (listing.source === 'browser_helper' && listing.price_confidence === 'verified_variant' && listing.raw_json) {
      try {
        const evidence = JSON.parse(listing.raw_json);
        if (typeof evidence?.variant === 'string' && evidence.variant.trim()) {
          variant = `已核变体 ${evidence.variant.trim()}`;
        } else if (typeof evidence?.variant_id === 'string' && evidence.variant_id.trim()) {
          variant = `已核变体 ID ${evidence.variant_id.trim()}`;
        }
      } catch {
        // Older or imported records may lack structured variant evidence.
      }
    }
    const priceEvidence = [confidence, variant].filter(Boolean).join(' · ');
    const sales = listing.monthly_sales == null ? '待核实' : `${listing.monthly_sales} 件`;
    const priceDate = listing.price_observed_at ? String(listing.price_observed_at).slice(0, 10) : '';
    const salesCutoff = listing.sales_window_end ? String(listing.sales_window_end).slice(0, 10) : '';
    const salesDate = listing.sales_observed_at ? String(listing.sales_observed_at).slice(0, 10) : '';
    const obsDateParts = [
      priceDate ? `价 ${priceDate}` : (hasPrice ? '价 待核日期' : ''),
      salesCutoff
        ? `销止 ${salesCutoff}`
        : (salesDate ? `销 ${salesDate}` : (listing.monthly_sales != null ? '销 待核日期' : '')),
    ].filter(Boolean).join(' · ');
    const salesSource = LISTING_SOURCE_LABELS.get(listing.sales_evidence_source);
    const rawSales = (isApify || salesSource) && listing.monthly_sales == null
      ? String(listing.sales_raw ?? '').trim() : '';
    return `
      <div class="snap-card listing-card">
        <div class="snap-top">
          <strong>${esc(listing.market)} / ${esc(platform)}</strong>
          ${url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">查看商品</a>` : ''}
        </div>
        ${listing.title ? `<div class="snap-meta">${esc(listing.title)}</div>` : ''}
        <div class="snap-meta">售价 <strong>${esc(priceText)}</strong>${hasPrice ? ` · ${esc(priceEvidence)}` : ''} · 月销 ${esc(sales)} · 来源 ${esc(source)}${obsDateParts ? ` · ${esc(obsDateParts)}` : ''}</div>
        ${salesSource ? `<div class="snap-meta">销量沿用 ${esc(salesSource)} 观测 #${esc(listing.sales_evidence_listing_id)}</div>` : ''}
        ${rawSales ? `<div class="snap-meta">原始销量 ${esc(rawSales)}（统计周期未确认）</div>` : ''}
      </div>`;
  }).join('');
}

const verifyTargetByQuote = new Map();

function _listingShortLabel(l) {
  let variant = '';
  if (l.raw_json) {
    try {
      const ev = JSON.parse(l.raw_json);
      variant = String(ev?.variant || ev?.variant_id || '').trim();
    } catch { /* ignore */ }
  }
  const pLabel = PLATFORM_LABELS.get(l.platform) || l.platform;
  const priceStr = l.price_local != null && String(l.price_local).trim() !== ''
    ? `${l.price_local} ${l.currency || ''}`.trim()
    : '待核价';
  return `${l.market} · ${pLabel}${variant ? ` · ${variant}` : ''} (${priceStr})`;
}

function renderDetail(det) {
  const { sku, quotes, snapshots, listings = [] } = det;
  const bestSnap = snapshots.find((s) => s.id === det.active_snapshot_id);
  const primaryTargets = [];
  const seenChannels = new Set();
  for (const l of listings) {
    const ck = `${String(l.market || '').toUpperCase()}:${String(l.platform || '').toLowerCase()}`;
    if (!seenChannels.has(ck)) {
      seenChannels.add(ck);
      primaryTargets.push(l);
    }
  }
  const quotesById = new Map(quotes.map((q) => [q.id, q]));
  const activeQuote = (bestSnap && bestSnap.supplier_quote_id ? quotesById.get(bestSnap.supplier_quote_id) : null)
    || quotes.find((q) => q.is_selected)
    || quotes[0];
  const measurementQuote = quotesById.get(det.measurement_quote_id);
  const measuredWeight = measurementQuote ? measurementQuote.packed_weight_g : sku.weight_g;
  const measuredDims = (measurementQuote ? measurementQuote.package_dimensions_cm : sku.dimensions_cm) || [];
  const detailTierHtml = det.auto_rejection_reason || sku.stage === 'rejected'
    ? `<span class="tier-badge tier-rejected">已淘汰${det.auto_rejection_reason ? `（${esc(det.auto_rejection_reason)}）` : ''}</span>`
    : det.verify_tier === 'verified_sample'
    ? '<span class="tier-badge tier-verified">已核实可拿样</span>'
    : (det.verify_tier === 'prelim_profitable'
      ? `<span class="tier-badge tier-prelim">利润初筛通过（待补：${esc((det.missing_sample_checks || []).join(' / ') || '终审证据')}）</span>`
      : '');
  const stageOpts = Object.entries(STAGE_LABELS)
    .map(([k, v]) => `<option value="${k}" ${sku.stage === k ? 'selected' : ''}>${v}</option>`).join('');

  const quotesHtml = quotes.length
    ? quotes.map((q) => {
      const qUrl = listingUrl(q.url);
      const qImg = listingUrl(q.image_url);
      const isSearch = qUrl && isSearchPageUrl(qUrl);
      const sm = q.spec_match || null;
      const svStatus = q.spec_verified_status || 'unverified';
      const svStale = Boolean(q.spec_verified_stale);
      const svEffective = svStatus === 'confirmed_same' && !svStale;
      const isMismatch = svStatus === 'mismatch' || (!svEffective && sm && sm.status === 'mismatch');
      const smBadge = sm
        ? (sm.status === 'matched'
          ? '<span class="badge badge-warn">材质初配(待核规格)</span>'
          : (sm.status === 'mismatch'
            ? '<span class="badge badge-fail">自动检出不符</span>'
            : '<span class="badge badge-warn">材质/规格待核</span>'))
        : '';
      const svBadge = svEffective
        ? '<span class="badge badge-pass">已人工确认同款</span>'
        : (svStale
          ? '<span class="badge badge-fail">规格已变更，需重核</span>'
          : (svStatus === 'mismatch'
            ? '<span class="badge badge-fail">已人工标错规格</span>'
            : '<span class="badge badge-warn">未人工核规格</span>'));
      const fsLabels = { confirmed: '已确认运费', starting_from: '页面起价(未核实)', estimated: '估算运费' };
      const whLabels = { dongguan: '东莞仓', yiwu: '义乌仓' };
      const freightInfo = q.batch_freight_cny != null && q.batch_freight_cny !== ''
        ? `整批运费 ¥${q.batch_freight_cny} · ${fsLabels[q.freight_status] || '估算运费'}${q.freight_quantity ? ` · ${q.freight_quantity}件` : ''}${q.freight_warehouse_id ? ` → ${whLabels[q.freight_warehouse_id] || q.freight_warehouse_id}` : ''}`
        : '整批运费未填(走模型估算)';
      const chips = [
        ...((sm && sm.quote_material_labels) || []),
        ...((sm && sm.quote_structure_labels) || []),
        ...((sm && sm.quote_sizes) || []),
      ];
      const mismatchMsg = isMismatch && (q.spec_verified_note || (sm && sm.reasons?.length))
        ? (q.spec_verified_note || sm.reasons.join('；'))
        : '';
      const linkHtml = qUrl
        ? (isSearch
          ? `<span class="badge badge-warn">搜索页参考</span><a class="quote-link" href="${esc(qUrl)}" target="_blank" rel="noopener noreferrer">打开搜索页</a>`
          : `<a class="quote-link" href="${esc(qUrl)}" target="_blank" rel="noopener noreferrer">查看货源</a>`)
        : '<span class="quote-no-link">无链接</span>';
      const savedTargetId = verifyTargetByQuote.get(q.id);
      const selectedTarget = primaryTargets.find((l) => l.id === savedTargetId)
        || primaryTargets.find((l) => bestSnap && l.id === bestSnap.market_listing_id)
        || primaryTargets[0]
        || null;
      const targetSelectHtml = primaryTargets.length
        ? `<select class="btn btn-sm" data-verify-target="${esc(q.id)}" title="选择要核对的海外站点观测" style="max-width:260px">${primaryTargets.map((t) => (
          `<option value="${esc(t.id)}" data-market="${esc(t.market)}" data-platform="${esc(t.platform)}" ${selectedTarget && selectedTarget.id === t.id ? 'selected' : ''}>${esc(_listingShortLabel(t))}</option>`
        )).join('')}</select>`
        : '';
      const chVerifs = Array.isArray(q.spec_verifications) ? q.spec_verifications : [];
      const chBadgesHtml = (primaryTargets.length > 1 || chVerifs.length > 1) && chVerifs.length
        ? `<span class="snap-meta">${chVerifs.map((v) => {
          const stText = v.status === 'confirmed_same'
            ? (v.stale ? '已失效' : '已确认')
            : (v.status === 'mismatch' ? '错规格' : '待核');
          const vSuffix = v.listing_variant ? `(${v.listing_variant})` : '';
          return `${esc(v.market)}/${esc(v.platform)}${esc(vSuffix)}:${stText}`;
        }).join(' · ')}</span>`
        : '';
      const multiTarget = primaryTargets.length > 1;
      const verifyBtns = `
        <div class="quote-verify-bar" style="margin-top:4px;display:flex;gap:6px;flex-wrap:wrap;align-items:center">
          <span class="snap-meta">${esc(freightInfo)}</span>
          ${chBadgesHtml}
          ${targetSelectHtml}
          ${(multiTarget || !svEffective) ? `<button class="btn btn-sm" data-verify-quote="${esc(q.id)}" data-verify-status="confirmed_same">确认同款规格</button>` : ''}
          ${(multiTarget || svStatus !== 'mismatch') ? `<button class="btn btn-sm" data-verify-quote="${esc(q.id)}" data-verify-status="mismatch">标为错规格</button>` : ''}
          ${(multiTarget || svStatus !== 'unverified') ? `<button class="btn btn-sm" data-verify-quote="${esc(q.id)}" data-verify-status="unverified">退回待核</button>` : ''}
        </div>`;
        const qWeightTag = q.packed_weight_g != null
          ? `<span class="badge ${q.weight_verified_valid ? 'badge-pass' : 'badge-warn'}">${esc(q.packed_weight_g)}g${q.weight_verified_valid ? ' 实测' : ' 待核'}</span>`
          : (q.weight_verified_stale ? '<span class="badge badge-warn">克重/尺寸待复核</span>' : '');
      return `
      <div class="quote-row${isMismatch ? ' quote-row-mismatch' : ''}">
        <div class="quote-body">
          ${qImg ? `<img class="quote-thumb" src="${esc(qImg)}" alt="" loading="lazy" />` : ''}
          <div class="quote-main">
            <div class="snap-top">
              <span><strong>¥${esc(q.piece_price_cny)}</strong> · MOQ ${esc(q.moq_pieces)} · ${esc(q.platform)} · ${esc(q.province || '未知省')} ${esc(q.supplier_name || '')} ${svBadge} ${smBadge} ${qWeightTag}</span>
              <span class="quote-actions">${linkHtml}${q.is_selected ? '<span class="badge badge-pass">当前选用</span>' : `<button class="btn btn-sm" data-sel-quote="${esc(q.id)}"${mismatchMsg ? ` data-quote-mismatch="${esc(mismatchMsg)}"` : ''}>选用此价</button>`}</span>
            </div>
            ${q.quote_title ? `<p class="quote-title">${esc(q.quote_title)}</p>` : ''}
            ${chips.length ? `<div class="quote-chips">${chips.map((c) => `<span class="spec-chip">${esc(c)}</span>`).join('')}</div>` : ''}
            ${verifyBtns}
            ${q.spec_verified_note ? `<p class="snap-meta">核验备注：${esc(q.spec_verified_note)}</p>` : ''}
            ${mismatchMsg ? `<p class="snap-meta quote-mismatch">⚠ ${esc(mismatchMsg)}</p>` : ''}
            ${q.notes ? `<p class="snap-meta quote-notes">${esc(q.notes)}</p>` : ''}
          </div>
        </div>
      </div>`;
    }).join('')
    : '<div class="snap-meta">暂无国内报价，请在下方录入进货价后自动算五国利润。</div>';

  const snapsHtml = snapshots.length
    ? snapshots.map((s) => {
      const badge = s.side_hustle_pass
        ? '<span class="badge badge-pass">PASS</span>'
        : '<span class="badge badge-fail">FAIL</span>';
      const trace = (s.result && s.result.formula_trace) || {};
      const reasons = ((s.gate_flags && s.gate_flags.reasons) || []).join('；');
      const cashBreakdown = trialCashBreakdown(s.result?.batch);
      const boundQ = s.supplier_quote_id ? quotesById.get(s.supplier_quote_id) : null;
      const boundInfo = boundQ ? `报价 #${boundQ.id} ¥${boundQ.piece_price_cny} (${boundQ.platform})` : '';
      return `
        <div class="snap-card ${s.side_hustle_pass ? 'pass' : ''}">
          <div class="snap-top">
            <div>${badge} <strong>${esc(s.market)}/${esc(s.platform)}</strong> · 售价 ${esc(s.retail_price_local)} (达标>=${esc(s.recommended_min_price_local)})</div>
            <div>净利 <strong>${fmtMoney(s.steady_profit_cny)}</strong> (${fmtPct(s.steady_net_margin)}) · 首批资金 ${fmtMoney(s.trial_inventory_cash_cny)} · 分 ${Number(s.side_hustle_score).toFixed(1)}</div>
          </div>
          <div class="snap-meta">${esc(s.verdict_label)}${boundInfo ? ` · 关联 ${esc(boundInfo)}` : ''}${reasons ? ` · 门禁：${esc(reasons)}` : ''}</div>
          <details>
            <summary style="cursor:pointer;font-size:12px;margin-top:4px;color:#2563eb">查看三步公式与归因</summary>
            <div class="snap-trace">
              <div>1) ${esc(trace.step1_net_payout_cny || '-')}</div>
              <div>2) ${esc(trace.step2_hard_cost_cny || '-')}</div>
              <div>3) ${esc(trace.step3_net_profit_cny || '-')}</div>
              ${cashBreakdown ? `<div>首批资金为 ${esc(cashBreakdown)}</div>` : ''}
            </div>
          </details>
        </div>`;
    }).join('')
    : '<div class="snap-meta">暂无测算快照（请确认已填克重与至少一条国内报价）。</div>';

  $('detailPanel').innerHTML = `
    <div class="detail-head">
      <div>
        <h2>${esc(sku.name_zh)}</h2>
        <span class="sku-slug">#${sku.id} · ${esc(sku.slug)}</span> ${detailTierHtml}
      </div>
      <div style="display:flex;gap:6px">
        <select id="detStage">${stageOpts}</select>
        <button class="btn btn-sm btn-danger-outline" id="btnDeleteSku">删除</button>
      </div>
    </div>

    <div class="sec listing-observations">
      <h4>海外在售观测 (${listings.length})</h4>
      ${renderListings(listings)}
    </div>

    <div class="inline-grid">
      <label>克重 (g)${measurementQuote ? ` · 报价 #${measurementQuote.id}` : ''}<input id="detWeight" type="number" step="1" value="${esc(measuredWeight ?? '')}" placeholder="${esc(measurementQuote && sku.weight_g != null ? `估算 ${sku.weight_g}` : '')}" /></label>
      <label>克重/尺寸状态<select id="detWeightStatus">
        <option value="estimated" ${(sku.weight_status || 'estimated') !== 'confirmed' ? 'selected' : ''}>估重/待实测</option>
        <option value="confirmed" ${sku.weight_status === 'confirmed' ? 'selected' : ''}>已确认实测</option>
      </select></label>
      <label>每套件数<input id="detPieces" type="number" step="1" value="${esc(sku.pieces_per_selling_unit)}" /></label>
      <label>测款套数<input id="detBatch" type="number" step="1" value="${esc(sku.batch_sets ?? '')}" placeholder="默认${state.settings.batch_sets}" /></label>
    </div>
    <div class="inline-grid" style="margin-top:8px">
      <label>包装长 (cm)<input id="detDimL" type="number" step="0.1" min="0.1" value="${esc(measuredDims[0] ?? '')}" placeholder="${esc(measurementQuote && sku.dimensions_cm?.[0] != null ? `估算 ${sku.dimensions_cm[0]}` : '如 13')}" /></label>
      <label>包装宽 (cm)<input id="detDimW" type="number" step="0.1" min="0.1" value="${esc(measuredDims[1] ?? '')}" placeholder="${esc(measurementQuote && sku.dimensions_cm?.[1] != null ? `估算 ${sku.dimensions_cm[1]}` : '如 8')}" /></label>
      <label>包装高 (cm)<input id="detDimH" type="number" step="0.1" min="0.1" value="${esc(measuredDims[2] ?? '')}" placeholder="${esc(measurementQuote && sku.dimensions_cm?.[2] != null ? `估算 ${sku.dimensions_cm[2]}` : '如 2')}" /></label>
    </div>
    <p class="snap-meta">灰色「估算」仅供参考。确认实测前，请填写当前报价商品的含包装克重和长、宽、高，即使实测值与估算相同。</p>
    <p id="detWeightHint" class="snap-meta spec-hint-warn" style="display:none;margin-top:6px">克重、包装尺寸或每套件数已修改，状态已退回「估重/待实测」。填入新实测值后，请重新选择「已确认实测」再保存。</p>
    <div class="inline-grid" style="margin-top:8px">
      <label>材质（核图填写）<input id="detMaterial" maxlength="120" value="${esc(sku.spec_material ?? '')}" placeholder="如：全铜 / 304不锈钢 / 硅胶" /></label>
      <label>结构/款式<input id="detStructure" maxlength="120" value="${esc(sku.spec_structure ?? '')}" placeholder="如：弹跳 / 重力翻板 / 折叠" /></label>
      <label>关键规格/尺寸<input id="detSpecSize" maxlength="120" value="${esc(sku.spec_size ?? '')}" placeholder="如：32-45mm通用" /></label>
    </div>
    ${!(sku.spec_profile && sku.spec_profile.materials && sku.spec_profile.materials.length)
      ? '<p class="snap-meta spec-hint-warn">⚠ 当前标题未包含明确材质，建议先对照上方原商品图填写「材质 / 结构」后保存，避免寻源抓到低价替代材质。</p>'
      : ''}
    <div style="margin-top:8px">
      <textarea id="detNotes" placeholder="人工核价/寻源备注…">${esc(sku.notes)}</textarea>
      <button class="btn btn-primary btn-sm" id="btnSaveSku" style="margin-top:6px">保存规格与备注并重算</button>
    </div>

    <div class="sec">
      <h4>实时调价试算（不修改数据库）</h4>
      <div class="sim-box">
        <div class="inline-grid">
          <label>站点<select id="simMarket">
            ${['SG','MY','PH','TH','VN'].map((m) => `<option value="${m}" ${bestSnap && bestSnap.market === m ? 'selected' : ''}>${m}</option>`).join('')}
          </select></label>
          <label>平台<select id="simPlatform">
            <option value="shopee" ${bestSnap && bestSnap.platform === 'shopee' ? 'selected' : ''}>Shopee</option>
            <option value="tiktok" ${bestSnap && bestSnap.platform === 'tiktok' ? 'selected' : ''}>TikTok</option>
          </select></label>
          <label>当地售价<input id="simRetail" type="number" step="0.01" value="${esc(bestSnap ? bestSnap.retail_price_local : '')}" /></label>
          <label>国内单价(¥)<input id="simCost" type="number" step="0.01" value="${esc(activeQuote ? activeQuote.piece_price_cny : '')}" /></label>
          <label>克重(g)<input id="simWeight" type="number" step="1" value="${esc(sku.weight_g ?? 100)}" /></label>
          <label>月销(选填)<input id="simSales" type="number" step="1" placeholder="30~1500" /></label>
        </div>
        <button class="btn btn-primary btn-sm" id="btnRunSim" style="margin-top:8px">立即试算</button>
        <div class="sim-out" id="simOut"></div>
      </div>
    </div>

    <div class="sec">
      <h4>国内货源报价 (${quotes.length})</h4>
      <form id="formSourceDomestic" class="source-form">
        <label class="source-keyword">中文寻源关键词<input id="sourceKeyword" maxlength="120" required /></label>
        <div class="workflow-actions">
          <button type="button" class="btn btn-sm" id="btnSourceTranslate">从海外标题生成关键词</button>
          <button type="submit" class="btn btn-sm btn-primary" id="btnSourceDomestic">一键免费寻源</button>
          <a id="sourceKeywordLink" target="_blank" rel="noopener noreferrer" hidden>1688 搜关键词</a>
          <a id="sourceImageLink" target="_blank" rel="noopener noreferrer" hidden>查看原商品图</a>
          <a id="sourceUploadLink" target="_blank" rel="noopener noreferrer" hidden>去 1688 上传图片搜同款</a>
        </div>
        <p class="work-feedback" id="sourceTranslateFeedback" role="status"></p>
        <p class="work-feedback" id="sourceJobFeedback" role="status"></p>
      </form>
      ${quotesHtml}
      <div class="inline-grid" style="margin-top:8px">
        <label>新进货价(¥)<input id="qPrice" type="number" step="0.01" placeholder="7.50" /></label>
        <label>MOQ<input id="qMoq" type="number" value="5" /></label>
        <label>发货省<input id="qProv" placeholder="广东省" /></label>
        <label>货源链接(选填)<input id="qUrl" placeholder="https://..." /></label>
        <label>整批运费(¥)<input id="qFreight" type="number" step="0.01" min="0" placeholder="包邮填0" /></label>
        <label>运费口径<select id="qFreightStatus">
          <option value="estimated">估算运费</option>
          <option value="starting_from">页面起价</option>
          <option value="confirmed">已确认运费</option>
        </select></label>
        <label>对应采购件数<input id="qFreightQty" type="number" min="1" step="1" placeholder="${esc((sku.batch_sets || state.settings.batch_sets || 15) * (sku.pieces_per_selling_unit || 1))}" /></label>
        <label>收货中转仓<select id="qFreightWh">
          <option value="">自动匹配</option>
          <option value="dongguan">东莞/深圳仓</option>
          <option value="yiwu">义乌仓</option>
        </select></label>
      </div>
      <button class="btn btn-sm" id="btnAddQuote" style="margin-top:6px">新增并选用此报价</button>
    </div>

    <div class="sec">
      <h4>补充海外在售观测价</h4>
      <div class="inline-grid">
        <label>站点<select id="lMarket"><option>SG</option><option>MY</option><option>PH</option><option>TH</option><option>VN</option></select></label>
        <label>平台<select id="lPlatform"><option value="shopee">Shopee</option><option value="tiktok">TikTok</option></select></label>
        <label>当地售价<input id="lPrice" type="number" step="0.01" placeholder="12.90" /></label>
        <label>月销<input id="lSales" type="number" step="1" placeholder="200" /></label>
        <label>置信度<select id="lConf"><option value="unverified_listing" selected>公开挂牌价</option><option value="verified_variant">实测同规格变体价</option></select></label>
        <label>目标变体(核实价必填)<input id="lVariant" placeholder="如：透明单条 / 12mm黑色" /></label>
        <label>商品链接(核实价必填)<input id="lUrl" placeholder="https://..." /></label>
      </div>
      <button class="btn btn-sm" id="btnAddListing" style="margin-top:6px">保存海外观测并重算</button>
    </div>

    <div class="sec">
      <h4>五国×双平台利润矩阵 (${snapshots.length})</h4>
      ${snapsHtml}
    </div>`;

  bindDetailEvents(det);
  bindDomesticSourcing(det);
}

function setExternalLink(id, value) {
  const anchor = $(id);
  const href = listingUrl(value);
  anchor.hidden = !href;
  if (href) anchor.href = href;
  else anchor.removeAttribute('href');
}

function updateSourceLinks(source) {
  const keyword = source.keyword.trim();
  const search = new URL('https://s.1688.com/selloffer/offer_search.htm');
  search.searchParams.set('keywords', keyword);
  search.searchParams.set('charset', 'utf8');
  const links = source.translation?.links || {};
  const translatedSearch = keyword === source.translation?.keywords?.zh && links.keyword_url;
  const image = links.source_image_url || source.imageUrl;
  setExternalLink('sourceKeywordLink', keyword ? translatedSearch || search.href : '');
  setExternalLink('sourceImageLink', image);
  setExternalLink('sourceUploadLink', links.image_url || (image ? 'https://www.1688.com/' : ''));
}

function bindDomesticSourcing(det) {
  const skuId = det.sku.id;
  const source = state.sourcing.get(skuId) || {keyword: String(det.sku.name_zh || '').slice(0, 120)};
  state.sourcing.set(skuId, source);
  const listings = det.listings || [];
  const title = listings.find((item) => item.title)?.title || det.sku.name_zh;
  source.imageUrl = listings.map((item) => listingUrl(item.image_url)).find(Boolean) || '';
  const endpoint = `/api/skus/${skuId}/source-domestic`;

  function syncView() {
    const keyword = $('sourceKeyword');
    if (state.activeDetail?.sku.id !== skuId || !keyword) return;
    const busy = Boolean(source.translating || source.sourcing);
    if (keyword.value !== source.keyword) keyword.value = source.keyword;
    keyword.disabled = Boolean(source.translating);
    keyword.required = source.job?.status !== 'running';
    $('btnSourceTranslate').disabled = busy;
    $('btnSourceDomestic').disabled = busy;
    $('btnSourceDomestic').textContent = source.job?.status === 'running' ? '查看寻源进度' : '一键免费寻源';
    updateSourceLinks(source);
    workFeedback($('sourceTranslateFeedback'), source.translationMessage || '', source.translationError);
    const hasMaterial = Boolean(det.sku.spec_profile?.materials?.length);
    const defaultTip = !source.jobMessage
      ? (source.keyword.trim() && !/[\u3400-\u9fff]/.test(source.keyword)
        ? '提示：当前关键词不含中文，请先点“从海外标题生成关键词”或输入简短中文词再一键寻源。'
        : (!hasMaterial
          ? '提醒：当前商品尚未确认材质，建议先查看原商品图并在上方填写「材质 / 结构」后再一键寻源。'
          : ''))
      : '';
    workFeedback($('sourceJobFeedback'), source.jobMessage || defaultTip, source.jobError);
  }

  $('sourceKeyword').oninput = (event) => {
    source.keyword = event.target.value;
    updateSourceLinks(source);
  };

  $('btnSourceTranslate').onclick = async () => {
    if (source.translating || source.sourcing) return;
    source.translating = true;
    source.translationError = false;
    source.translationMessage = '正在生成中文关键词…';
    syncView();
    try {
      const translation = await sendJson('/api/translate', {
        title, image_url: source.imageUrl || null, target_languages: ['zh'],
      });
      source.translation = translation;
      if (translation.keywords?.zh) {
        const mat = ($('detMaterial')?.value || det.sku.spec_material || '').trim();
        const struct = ($('detStructure')?.value || det.sku.spec_structure || '').trim();
        let kw = translation.keywords.zh.trim();
        const prefixes = [];
        if (mat && !kw.includes(mat)) prefixes.push(mat);
        if (struct && !kw.includes(struct)) prefixes.push(struct);
        if (prefixes.length) kw = `${prefixes.join(' ')} ${kw}`;
        source.keyword = kw.slice(0, 120);
      }
      source.translationMessage = [
        translation.mode === 'llm' ? '兼容接口已生成关键词。' : '本地助手已生成关键词，可手动修订。',
        translation.specs?.length ? `规格 ${translation.specs.join('、')}。` : '',
        translation.selling_points?.length ? `卖点 ${translation.selling_points.join('、')}。` : '',
        translation.warning,
        translation.spec_warning,
      ].filter(Boolean).join(' ');
    } catch (err) {
      source.translationMessage = err.message;
      source.translationError = true;
    } finally {
      source.translating = false;
      syncView();
    }
  };

  $('formSourceDomestic').onsubmit = async (event) => {
    event.preventDefault();
    if (source.sourcing || source.translating) return;
    const keyword = source.keyword.trim();
    if (!keyword && source.job?.status !== 'running') {
      source.jobMessage = '请输入中文寻源关键词。';
      source.jobError = true;
      syncView();
      return;
    }
    source.sourcing = true;
    source.jobError = false;
    source.jobMessage = '后台正在搜索百度爱采购和义乌购…';
    syncView();
    try {
      if (source.job?.status !== 'running') source.job = await sendJson(endpoint, {keyword});
      for (let attempt = 0; source.job.status === 'running' && attempt < 120; attempt++) {
        if (!state.sourcing.has(skuId)) return;
        await new Promise((resolve) => setTimeout(resolve, 1000));
        if (!state.sourcing.has(skuId)) return;
        source.job = await api(`${endpoint}/${encodeURIComponent(source.job.job_id)}`);
      }
      if (!state.sourcing.has(skuId)) return;
      if (source.job.status === 'running') {
        source.jobMessage = '后台仍在寻源，可继续查看进度。';
        return;
      }
      if (source.job.status !== 'completed') throw new Error(source.job.error || '国内寻源未完成。');
      const added = source.job.result?.imported || 0;
      const kept = (source.job.result?.candidates || []).filter((c) => c.kept_existing).length;
      if (added) {
        source.jobMessage = `寻源完成，入库或更新 ${added} 条报价，已重算利润。`;
      } else if (kept) {
        source.jobMessage = `寻源完成，命中 ${kept} 条已存在报价（未重复写入）。`;
      } else {
        source.jobMessage = source.job.result?.hint || '寻源完成，本次没有新增或更新报价。';
      }
      if (source.job.result?.spec_warning && (added || kept)) {
        source.jobMessage += ` ${source.job.result.spec_warning}`;
      }
      try {
        if (state.selectedId === skuId) {
          await loadList();
        } else {
          toast(`SKU #${skuId} ${source.jobMessage}`);
        }
      } catch (err) {
        source.jobMessage += ` 刷新工作台失败。${err.message}`;
        source.jobError = true;
      }
    } catch (err) {
      if (err.status === 404) source.job = null;
      source.jobMessage = err.message;
      source.jobError = true;
    } finally {
      source.sourcing = false;
      syncView();
    }
  };

  syncView();
}


function bindDetailEvents(det) {
  const sid = det.sku.id;
  const activeSnap = det.snapshots.find((s) => s.id === det.active_snapshot_id);
  const activeQuote = (activeSnap && activeSnap.supplier_quote_id
    ? det.quotes.find((q) => q.id === activeSnap.supplier_quote_id)
    : null) || det.quotes.find((q) => q.is_selected) || det.quotes[0];

  const initialWeight = $('detWeight').value;
  const initialDims = ['detDimL', 'detDimW', 'detDimH'].map((id) => $(id).value);
  const initialWeightStatus = $('detWeightStatus').value;
  const origWeight = initialWeight === '' ? null : Number(initialWeight);
  const origDims = initialDims.every((v) => v !== '') ? initialDims.map(Number) : null;
  const origPieces = Number(det.sku.pieces_per_selling_unit || 1);
  let weightReconfirmed = false;

  const hasWeightMeasurementChanged = () => {
    const wRaw = $('detWeight').value.trim();
    const curW = wRaw === '' ? null : Number(wRaw);
    if (curW !== origWeight) return true;
    const curPieces = Number($('detPieces').value || 1);
    if (curPieces !== origPieces) return true;
    const rawDims = [$('detDimL').value.trim(), $('detDimW').value.trim(), $('detDimH').value.trim()];
    const curDims = rawDims.some((v) => v !== '') ? rawDims.map((v) => (v === '' ? NaN : Number(v))) : null;
    if ((curDims === null) !== (origDims === null)) return true;
    if (curDims && origDims && curDims.some((v, idx) => v !== origDims[idx])) return true;
    return false;
  };

  ['detWeight', 'detDimL', 'detDimW', 'detDimH', 'detPieces'].forEach((elId) => {
    const el = $(elId);
    if (!el) return;
    const onMeasureChange = () => {
      weightReconfirmed = false;
      if (hasWeightMeasurementChanged() && $('detWeightStatus').value === 'confirmed') {
        $('detWeightStatus').value = 'estimated';
        if ($('detWeightHint')) $('detWeightHint').style.display = 'block';
      } else if (!hasWeightMeasurementChanged() && $('detWeightHint')) {
        $('detWeightHint').style.display = 'none';
      }
    };
    el.addEventListener('input', onMeasureChange);
    el.addEventListener('change', onMeasureChange);
  });

  $('detWeightStatus').onchange = () => {
    weightReconfirmed = hasWeightMeasurementChanged() && $('detWeightStatus').value === 'confirmed';
    if ($('detWeightHint') && weightReconfirmed) $('detWeightHint').style.display = 'none';
  };

  $('detStage').onchange = async (e) => {
    const prevStage = det.sku.stage;
    try {
      await api(`/api/skus/${sid}`, { method: 'PATCH', body: JSON.stringify({ stage: e.target.value }) });
      toast('阶段已更新');
      await loadList();
    } catch (err) {
      e.target.value = prevStage;
      toast(err.message);
    }
  };

  $('btnSaveSku').onclick = async () => {
    const dimVals = [$('detDimL').value.trim(), $('detDimW').value.trim(), $('detDimH').value.trim()];
    const hasAnyDim = dimVals.some((v) => v !== '');
    if (hasAnyDim && dimVals.some((v) => v === '' || Number(v) <= 0)) {
      return toast('包装长/宽/高请同时填写大于 0 的数值，或全部留空');
    }
    const wChanged = hasWeightMeasurementChanged();
    const nextWeightStatus = (wChanged && !weightReconfirmed)
      ? 'estimated'
      : ($('detWeightStatus').value || 'estimated');
    const weight = $('detWeight').value;
    if (nextWeightStatus === 'confirmed' && (wChanged || nextWeightStatus !== initialWeightStatus) &&
        (Number(weight) <= 0 || !hasAnyDim)) {
      return toast('确认实测需填写当前报价的含包装克重和包装长、宽、高');
    }
    try {
      await api(`/api/skus/${sid}`, {
        method: 'PATCH',
        body: JSON.stringify({
          expected_quote_id: det.measurement_quote_id,
          ...(weight !== initialWeight ? { weight_g: weight || null } : {}),
          ...(dimVals.some((v, i) => v !== initialDims[i]) ? { dimensions_cm: hasAnyDim ? dimVals.map(Number) : null } : {}),
          ...(wChanged || nextWeightStatus !== initialWeightStatus ? { weight_status: nextWeightStatus } : {}),
          confirm_weight_change: Boolean(wChanged && weightReconfirmed && nextWeightStatus === 'confirmed'),
          pieces_per_selling_unit: $('detPieces').value || 1,
          batch_sets: $('detBatch').value || null,
          spec_material: $('detMaterial').value.trim() || null,
          spec_structure: $('detStructure').value.trim() || null,
          spec_size: $('detSpecSize').value.trim() || null,
          notes: $('detNotes').value,
        }),
      });
      toast(wChanged && nextWeightStatus !== 'confirmed'
        ? '已保存并重算（测量值变更，克重状态已退回估重/待实测）'
        : '已保存并完成五国重算');
      await loadList();
    } catch (err) { toast(err.message); }
  };

  $('btnDeleteSku').onclick = async () => {
    if (!confirm(`确定删除「${det.sku.name_zh}」吗？`)) return;
    try {
      await api(`/api/skus/${sid}`, { method: 'DELETE' });
      state.sourcing.delete(sid);
      state.selectedId = null;
      toast('已删除 SKU');
      await loadList();
    } catch (err) { toast(err.message); }
  };

  $('btnRunSim').onclick = async () => {
    if (!$('simCost').value.trim() || !$('simWeight').value.trim()) {
      return toast('试算需填写国内进货单价和克重');
    }
    try {
      const sim = await api('/api/simulate', {
        method: 'POST',
        body: JSON.stringify({
          market: $('simMarket').value,
          platform: $('simPlatform').value,
          product_name: det.sku.name_zh,
          category: det.sku.category || 'general',
          supplier_platform: activeQuote ? activeQuote.platform : '1688',
          supplier_piece_price_cny: $('simCost').value,
          weight_g: $('simWeight').value,
          dimensions_cm: det.sku.dimensions_cm || null,
          pieces_per_selling_unit: det.sku.pieces_per_selling_unit,
          selling_units_per_order: det.sku.selling_units_per_order || 1,
          moq_pieces: activeQuote ? activeQuote.moq_pieces : 1,
          batch_sets: det.sku.batch_sets || state.settings.batch_sets,
          supplier_province: activeQuote ? activeQuote.province : null,
          explicit_batch_freight_cny: activeQuote && activeQuote.batch_freight_cny !== null && activeQuote.batch_freight_cny !== undefined && activeQuote.batch_freight_cny !== '' ? activeQuote.batch_freight_cny : null,
          explicit_freight_warehouse_id: activeQuote ? (activeQuote.freight_warehouse_id || null) : null,
          explicit_freight_status: activeQuote ? (activeQuote.freight_status || null) : null,
          explicit_freight_quantity: activeQuote && activeQuote.freight_quantity !== null && activeQuote.freight_quantity !== undefined ? activeQuote.freight_quantity : null,
          has_battery: Boolean(det.sku.has_battery),
          is_liquid_or_paste: Boolean(det.sku.is_liquid_or_paste),
          is_magnetic: Boolean(det.sku.is_magnetic),
          fragile: Boolean(det.sku.fragile),
          regulated_category: det.sku.regulated_category || null,
          retail_price_local: $('simRetail').value,
          monthly_sales: $('simSales').value || null,
        }),
      });
      if (!sim.supported) {
        $('simOut').textContent = sim.result.reason || '该站点不支持直邮';
        return;
      }
      const r = sim.result;
      const badge = sim.side_hustle_pass ? '按当前输入试算达标' : '按当前输入试算未达标';
      const reasons = (sim.gate_flags.reasons || []).join('；');
      const cashBreakdown = trialCashBreakdown(r.batch);
      $('simOut').innerHTML = `
        <div><strong>${badge}</strong> · 常态净利 <strong>¥${esc(r.steady_state.profit_cny)}</strong> (${esc(r.steady_state.net_margin_pct)}) · 达标底价 >= ${esc(r.recommended_min_price_local)} ${esc(r.currency)} · 首批资金 ${fmtMoney(r.batch.trial_inventory_cash_cny)} · 评分 ${sim.side_hustle_score}</div>
        ${cashBreakdown ? `<div>首批资金为 ${esc(cashBreakdown)}</div>` : ''}
        <div>${esc(r.formula_trace.step1_net_payout_cny)}</div>
        <div>${esc(r.formula_trace.step2_hard_cost_cny)}</div>
        <div>${esc(r.formula_trace.step3_net_profit_cny)}</div>
        ${reasons ? `<div style="color:#b91c1c">门禁：${esc(reasons)}</div>` : ''}`;
    } catch (err) { toast(err.message); }
  };

  $('btnAddQuote').onclick = async () => {
    const price = $('qPrice').value.trim();
    if (!price) return toast('请填写进货单价');
    const freightRaw = $('qFreight').value.trim();
    const freightQtyRaw = $('qFreightQty').value.trim();
    try {
      await api(`/api/skus/${sid}/quotes`, {
        method: 'POST',
        body: JSON.stringify({
          piece_price_cny: price,
          moq_pieces: Number($('qMoq').value || 1),
          province: $('qProv').value.trim() || null,
          url: $('qUrl').value.trim() || null,
          batch_freight_cny: freightRaw === '' ? null : freightRaw,
          freight_status: $('qFreightStatus').value || 'estimated',
          freight_quantity: freightQtyRaw === '' ? null : Number(freightQtyRaw),
          freight_warehouse_id: $('qFreightWh').value || null,
          is_selected: true,
        }),
      });
      toast('国内报价已保存并重算');
      await loadList();
    } catch (err) { toast(err.message); }
  };

  $('detailPanel').querySelectorAll('[data-verify-target]').forEach((sel) => {
    sel.onchange = () => {
      const qid = Number(sel.getAttribute('data-verify-target'));
      if (qid && sel.value) verifyTargetByQuote.set(qid, Number(sel.value));
    };
  });

  $('detailPanel').querySelectorAll('[data-verify-quote]').forEach((btn) => {
    btn.onclick = async () => {
      const qid = Number(btn.getAttribute('data-verify-quote'));
      const status = btn.getAttribute('data-verify-status');
      const targetSel = $('detailPanel').querySelector(`[data-verify-target="${qid}"]`);
      const targetOpt = targetSel && targetSel.selectedOptions ? targetSel.selectedOptions[0] : null;
      const targetPayload = {};
      if (targetSel && targetSel.value) {
        const lid = Number(targetSel.value);
        verifyTargetByQuote.set(qid, lid);
        targetPayload.market_listing_id = lid;
        if (targetOpt?.getAttribute('data-market')) targetPayload.market = targetOpt.getAttribute('data-market');
        if (targetOpt?.getAttribute('data-platform')) targetPayload.platform = targetOpt.getAttribute('data-platform');
      }
      let note;
      if (status === 'confirmed_same') {
        note = prompt('可选：填写核验通过的关键规格（如长宽厚度/耳塞层数/含收纳盒）', '') ?? undefined;
      } else if (status === 'mismatch') {
        note = prompt('请填写规格不符原因（如尺寸/配件不一致）', '') ?? undefined;
      }
      try {
        await api(`/api/skus/${sid}/quotes/${qid}`, {
          method: 'PATCH',
          body: JSON.stringify({
            spec_verified_status: status,
            ...targetPayload,
            ...(note !== undefined ? { spec_verified_note: note } : {}),
          }),
        });
        toast('规格核验状态已更新并重算');
        await loadList();
      } catch (err) { toast(err.message); }
    };
  });

  $('detailPanel').querySelectorAll('[data-sel-quote]').forEach((btn) => {
    btn.onclick = async () => {
      const mismatch = btn.getAttribute('data-quote-mismatch');
      if (mismatch && !confirm(`该货源材质/规格与当前商品不符（${mismatch}），仍要选用吗？`)) return;
      try {
        const updatedDet = await api(`/api/skus/${sid}/quotes`, {
          method: 'POST',
          body: JSON.stringify({ select_quote_id: Number(btn.getAttribute('data-sel-quote')) }),
        });
        const needWeightRecheck = updatedDet?.sku && updatedDet.sku.weight_status !== 'confirmed';
        toast(needWeightRecheck ? '已切换当前国内报价并重算（请复核该报价的实测克重与包装尺寸）' : '已切换当前国内报价并重算');
        await loadList();
      } catch (err) { toast(err.message); }
    };
  });

  $('btnAddListing').onclick = async () => {
    const price = $('lPrice').value.trim();
    if (!price) return toast('请填写海外当地售价');
    try {
      await api(`/api/skus/${sid}/listings`, {
        method: 'POST',
        body: JSON.stringify({
          market: $('lMarket').value,
          platform: $('lPlatform').value,
          price_local: price,
          monthly_sales: $('lSales').value || null,
          price_confidence: $('lConf').value,
          variant: $('lVariant').value.trim() || null,
          url: $('lUrl').value.trim() || null,
          is_primary: true,
        }),
      });
      toast('海外观测已保存并重算');
      await loadList();
    } catch (err) { toast(err.message); }
  };
}

function setupApifyEvents() {
  const panel = $('apifyPanel');
  const budgetLabel = $('apifyBudgetLabel');
  const budgetBar = $('apifyBudgetBar');
  const feedback = $('apifyFeedback');
  const configFeedback = $('apifyConfigFeedback');
  const actorPlatform = $('apifyActorPlatform');
  const actorId = $('apifyActorId');
  const mapping = $('apifyActorMapping');
  const token = $('apifyToken');
  const tokenStatus = $('apifyTokenStatus');
  const searchButton = $('btnApifySearch');
  const submitButtons = [searchButton, $('btnApifyActor'), $('btnApifyToken')];
  const usd = new Intl.NumberFormat('en-US', {
    style: 'currency', currency: 'USD', minimumFractionDigits: 2, maximumFractionDigits: 4,
  });
  let pending = false;
  let status = null;

  function setPending(value) {
    pending = value;
    submitButtons.forEach((button) => { button.disabled = value; });
  }

  function showFeedback(el, text, error = false) {
    el.textContent = text;
    el.dataset.error = String(error);
    el.hidden = !text;
  }

  function fillActorFields() {
    const actor = status?.platforms?.[actorPlatform.value];
    actorId.value = actor?.actor_id || '';
    mapping.value = JSON.stringify(actor?.input_mapping || {}, null, 2);
  }

  function renderStatus(data) {
    const initialized = status !== null;
    status = data;
    const used = Number(data.used_usd);
    const limit = Number(data.limit_usd);
    const remaining = data.remaining_usd ?? Math.max(0, limit - used);
    budgetLabel.textContent = `${data.month_key}（UTC）本机预留估算 ${usd.format(used)} / ${usd.format(limit)} · 可预留 ${usd.format(remaining)}`;
    budgetBar.value = limit > 0 ? Math.min(100, 100 * used / limit) : 100;
    budgetBar.hidden = false;
    tokenStatus.textContent = data.token_masked ? `已配置 ${data.token_masked}` : '尚未配置 Token';
    if (!initialized) fillActorFields();
  }

  async function loadStatus() {
    try {
      renderStatus(await api('/api/apify/status'));
    } catch (err) {
      budgetLabel.textContent = `无法读取 Apify 月度额度。${err.message}`;
      budgetBar.hidden = true;
      tokenStatus.textContent = '无法读取 Token 状态';
    }
  }

  panel.ontoggle = async () => {
    if (!panel.open || pending) return;
    setPending(true);
    try {
      await loadStatus();
    } finally {
      setPending(false);
    }
  };

  $('formApifySearch').onsubmit = async (e) => {
    e.preventDefault();
    if (pending) return;
    const keyword = $('apifyKeyword').value.trim();
    if (!keyword) return showFeedback(feedback, '请输入搜索关键词。', true);
    const refresh = $('apifyRefresh');
    const request = {
      platform: $('apifyPlatform').value,
      market: $('apifyMarket').value,
      keyword,
      limit: Number($('apifyLimit').value),
      refresh: refresh.checked,
      auto_source: Boolean($('apifyAutoSource')?.checked),
    };
    refresh.checked = false;
    setPending(true);
    searchButton.textContent = '采集中…';
    showFeedback(feedback, '正在采集并写入工作台…');

    try {
      const res = await api('/api/apify/search', { method: 'POST', body: JSON.stringify(request) });
      renderStatus(res);
      const changes = `入库或更新 ${res.imported} 个 SKU`;
      const summary = res.cache_hit
        ? `命中本地缓存。读取 ${res.items_returned} 条，${changes}。`
        : `Apify 采集完成。收到 ${res.items_returned} 条，本次过滤 ${res.skipped} 条，${changes}。`;
      showFeedback(feedback, summary);
      await finishImport(summary, res);
    } catch (err) {
      showFeedback(feedback, err.message, true);
      await loadStatus();
    } finally {
      setPending(false);
      searchButton.textContent = '采集并入库';
    }
  };

  async function saveConfig(data, message) {
    setPending(true);
    showFeedback(configFeedback, '正在保存…');
    try {
      renderStatus(await api('/api/apify/config', { method: 'PUT', body: JSON.stringify(data) }));
      showFeedback(configFeedback, message);
    } catch (err) {
      showFeedback(configFeedback, err.message, true);
    } finally {
      setPending(false);
    }
  }

  actorPlatform.onchange = fillActorFields;
  $('formApifyActor').onsubmit = (e) => {
    e.preventDefault();
    if (pending) return;
    const id = actorId.value.trim();
    if (!id) return showFeedback(configFeedback, '请输入 Actor ID。', true);
    let fields;
    try {
      fields = JSON.parse(mapping.value);
    } catch {
      return showFeedback(configFeedback, '请输入有效的 JSON 字段映射。', true);
    }
    if (!fields || typeof fields !== 'object' || Array.isArray(fields)) {
      return showFeedback(configFeedback, '输入字段映射必须是 JSON 对象。', true);
    }
    saveConfig({ platform: actorPlatform.value, actor_id: id, input_mapping: fields }, '已保存 Actor 配置。');
  };

  $('formApifyToken').onsubmit = (e) => {
    e.preventDefault();
    if (pending) return;
    const value = token.value.trim();
    if (!value) return showFeedback(configFeedback, '请输入 Apify Token。', true);
    token.value = '';
    saveConfig({ token: value }, '已保存本地 Apify Token。');
  };
}

function showReverseWorkspace(reverse) {
  $('boardWorkspace').hidden = reverse;
  $('reverseWorkspace').hidden = !reverse;
  if ($('moreMenu')) $('moreMenu').open = false;
}

function setupReverseLookup() {
  const productFields = $('reverseProductFields');
  const queryFields = $('reverseQueryFields');
  const queryRows = $('reverseQueryRows');
  const estimateFeedback = $('reverseEstimateFeedback');
  const keywordsFeedback = $('reverseKeywordsFeedback');
  const searchFeedback = $('reverseSearchFeedback');
  const resultsList = $('reverseResults');
  const openSku = $('btnOpenReverseSku');
  let product = null;
  let savedSkuId = null;
  let pending = false;

  function setPending(value) {
    pending = value;
    productFields.disabled = value;
    queryFields.disabled = value;
    openSku.disabled = value;
  }

  function clearSearchResult() {
    workFeedback(searchFeedback, '');
    resultsList.hidden = true;
    resultsList.textContent = '';
    openSku.hidden = true;
    savedSkuId = null;
  }

  function clearEstimate() {
    product = null;
    workFeedback(estimateFeedback, '');
    workFeedback(keywordsFeedback, '');
    $('reverseEstimateTable').hidden = true;
    $('reverseSearchSection').hidden = true;
    clearSearchResult();
  }

  function renderEstimate(data) {
    $('reverseEstimateRows').innerHTML = data.channels.map((channel) => {
      const price = channel.recommended_min_price_local == null
        ? channel.verdict_label || '待核实' : `${channel.recommended_min_price_local} ${channel.currency || ''}`;
      const cash = channel.trial_inventory_cash_cny == null ? '待核实' : fmtMoney(channel.trial_inventory_cash_cny);
      const cashBreakdown = trialCashBreakdown(channel.batch);
      const cashLabel = esc(channel.capital_ok === false ? `${cash}（超上限）` : cash);
      const cashCell = cashBreakdown
        ? `<details><summary>${cashLabel}</summary>${esc(cashBreakdown)}</details>`
        : cashLabel;
      return `<tr><td>${esc(channel.market)}</td><td>${esc(PLATFORM_LABELS.get(channel.platform) || channel.platform)}</td><td>${esc(price)}</td><td>${cashCell}</td></tr>`;
    }).join('');
    queryRows.innerHTML = MARKET_SEARCH.map(({market, label}) => `<tr>
      <th scope="row">${label}</th>
      <td><input type="text" id="reverseKeyword${market}" value="${esc(data.market_keywords?.[market] || '')}" maxlength="200" aria-label="${label} 搜索关键词" /></td>
      ${Array.from(PLATFORM_LABELS, ([platform, name]) => `<td><input type="checkbox" data-query-market="${market}" data-query-platform="${platform}" aria-label="${label} ${name}" /></td>`).join('')}
    </tr>`).join('');
    $('reverseEstimateTable').hidden = false;
    $('reverseSearchSection').hidden = false;
  }

  $('btnBoardWorkspace').onclick = () => showReverseWorkspace(false);
  $('btnReverseWorkspace').onclick = () => showReverseWorkspace(true);

  $('formReverseEstimate').oninput = clearEstimate;
  $('formReverseEstimate').onsubmit = async (event) => {
    event.preventDefault();
    if (pending) return;
    clearEstimate();
    let title = $('reverseTitle').value.trim();
    let supplierUrl = $('reverseSupplierUrl').value.trim();
    if (!supplierUrl && listingUrl(title)) {
      supplierUrl = title;
      title = '';
    }
    if (!title && !supplierUrl) {
      workFeedback(estimateFeedback, '请输入国内商品名称或商品链接。', true);
      return;
    }
    const request = {
      title,
      supplier_url: supplierUrl || null,
      piece_price_cny: $('reverseCost').value,
      weight_g: Number($('reverseWeight').value),
      moq_pieces: Number($('reverseMoq').value),
    };
    setPending(true);
    workFeedback(estimateFeedback, '正在计算各通道的达标售价…');
    try {
      const data = await sendJson('/api/reverse-lookup/estimate', request);
      renderEstimate(data);
      product = request;
      workFeedback(estimateFeedback, '试算完成。达标售价为反推估算，需结合海外同规格实价核价。');
      if (!title) workFeedback(keywordsFeedback, '链接录入模式，请手动填写所选站点的搜索关键词。');
    } catch (err) {
      workFeedback(estimateFeedback, err.message, true);
    } finally {
      setPending(false);
    }
  };

  $('btnPrepareReverseKeywords').onclick = async () => {
    if (pending || !product) return;
    if (!product.title) {
      workFeedback(keywordsFeedback, '请手动填写站点关键词，或补充商品名称后重新试算。', true);
      return;
    }
    setPending(true);
    workFeedback(keywordsFeedback, '正在生成站点关键词…');
    try {
      const translation = await sendJson('/api/translate', {title: product.title, target_languages: ['en', 'ms', 'th', 'vi']});
      for (const {market, language} of MARKET_SEARCH) {
        if (translation.keywords?.[language]) $(`reverseKeyword${market}`).value = translation.keywords[language].slice(0, 200);
      }
      const mode = translation.mode === 'llm' ? '兼容接口' : '本地助手';
      workFeedback(keywordsFeedback, [`${mode}已生成关键词，可手动修订。`, translation.warning].filter(Boolean).join(' '));
    } catch (err) {
      workFeedback(keywordsFeedback, err.message, true);
    } finally {
      setPending(false);
    }
  };

  $('formReverseSearch').onsubmit = async (event) => {
    event.preventDefault();
    if (pending || !product) return;
    const limit = Number($('reverseLimit').value);
    const queries = Array.from(queryRows.querySelectorAll('[data-query-market]:checked'), (checkbox) => {
      const {queryMarket: market, queryPlatform: platform} = checkbox.dataset;
      return {market, platform, keyword: $(`reverseKeyword${market}`).value.trim(), limit};
    });
    if (!queries.length) {
      workFeedback(searchFeedback, '请勾选至少一个站点与平台的通道。', true);
      return;
    }
    const missing = queries.find((query) => !query.keyword);
    if (missing) {
      workFeedback(searchFeedback, `请填写 ${missing.market} 的搜索关键词。`, true);
      $(`reverseKeyword${missing.market}`).focus();
      return;
    }
    clearSearchResult();
    setPending(true);
    workFeedback(searchFeedback, `正在逐一反查 ${queries.length} 个通道，可能需要几分钟…`);
    try {
      const data = await sendJson('/api/reverse-lookup/search', {...product, queries});
      savedSkuId = data.sku_id;
      openSku.hidden = !savedSkuId;
      resultsList.innerHTML = data.results.map((result) => {
        const channel = `${result.market} / ${PLATFORM_LABELS.get(result.platform) || result.platform}`;
        if (result.error) return `<li data-error="true"><strong>${esc(channel)}</strong> · ${esc(result.error)}</li>`;
        const source = result.cache_hit ? '命中缓存' : '采集完成';
        return `<li><strong>${esc(channel)}</strong> · ${source} · 读取 ${esc(result.items_returned ?? 0)} 条，纳入 ${esc(result.imported ?? 0)} 条观测</li>`;
      }).join('');
      resultsList.hidden = !data.results.length;
      const {failed, completed, observations} = data.summary;
      const hasExistingPrices = data.detail?.listings?.some((item) => item.price_local != null);
      let observationMessage = '本次未找到可纳入的海外观测。';
      if (observations > 0) observationMessage = `已纳入 ${observations} 条公开观测，打样前请核实同规格可购价。`;
      else if (hasExistingPrices) observationMessage += '可在 SKU 详情查看已有价格观测。';
      const summary = [
        savedSkuId ? `已保存 SKU #${savedSkuId}。` : '',
        `完成 ${completed} 个通道，${failed} 个通道失败。`,
        observationMessage,
      ].filter(Boolean).join(' ');
      workFeedback(searchFeedback, summary, failed > 0);
      try {
        await loadList();
      } catch (err) {
        workFeedback(searchFeedback, `${summary} 刷新工作台失败。${err.message}`, true);
      }
    } catch (err) {
      workFeedback(searchFeedback, err.message, true);
    } finally {
      setPending(false);
    }
  };

  openSku.onclick = async () => {
    if (!savedSkuId) return;
    showReverseWorkspace(false);
    try {
      await loadDetail(savedSkuId);
    } catch (err) {
      toast(err.message);
    }
  };
}

function setupLlmSettings() {
  const dialog = $('modalLlm');
  const fields = $('llmFields');
  const save = $('btnSaveLlm');
  const base = $('llmBaseUrl');
  const model = $('llmModel');
  const key = $('llmApiKey');
  const clearKey = $('llmClearKey');
  const feedback = $('llmFeedback');
  const keyStatus = $('llmKeyStatus');
  let pending = false;

  function setPending(value) {
    pending = value;
    fields.disabled = value;
    save.disabled = value;
  }

  function fill(data) {
    base.value = data.base_url || '';
    model.value = data.model || '';
    keyStatus.textContent = data.api_key_masked ? `已配置 ${data.api_key_masked}。留空会保留密钥。` : '尚未配置 API Key';
    clearKey.checked = false;
    clearKey.disabled = !data.api_key_masked;
    key.disabled = false;
    workFeedback(feedback, data.enabled ? '兼容接口已启用。' : '当前使用本地助手。');
  }

  let llmLoaded = false;
  $('btnOpenLlm').onclick = async () => {
    if (pending) return;
    llmLoaded = false;
    $('formLlm').reset();
    keyStatus.textContent = '';
    workFeedback(feedback, '正在读取翻译设置…');
    dialog.showModal();
    setPending(true);
    try {
      fill(await api('/api/llm/settings'));
      llmLoaded = true;
    } catch (err) {
      workFeedback(feedback, `读取失败（已锁定保存防覆盖密钥）：${err.message}`, true);
    } finally {
      setPending(false);
      $('btnSaveLlm').disabled = !llmLoaded;
    }
  };

  dialog.onclose = () => { key.value = ''; llmLoaded = false; };
  clearKey.onchange = () => { key.disabled = clearKey.checked; };
  $('formLlm').onsubmit = async (event) => {
    event.preventDefault();
    if (pending || !llmLoaded) return;
    const settings = {base_url: base.value.trim(), model: model.value.trim()};
    if (clearKey.checked) settings.api_key = '';
    else if (key.value.trim()) settings.api_key = key.value.trim();
    key.value = '';
    setPending(true);
    try {
      const data = await sendJson('/api/llm/settings', settings, 'PUT');
      fill(data);
      workFeedback(feedback, data.enabled ? '已保存，兼容接口已启用。' : '已保存，当前使用本地助手。');
    } catch (err) {
      workFeedback(feedback, err.message, true);
    } finally {
      setPending(false);
    }
  };
}

function setupBrowserPairing() {
  const endpoint = '/api/browser-pairing';
  const dialog = $('modalBrowserPairing');
  const copy = $('btnCopyBrowserPairing');
  const reveal = $('btnRevealBrowserPairing');
  const rotate = $('btnRotateBrowserPairing');
  const secret = $('browserPairingSecret');
  const tokenInput = $('browserPairingToken');
  const feedback = $('browserPairingFeedback');
  let session = 0;
  let ready = false;
  let pending = false;

  function showToken(token = '') {
    tokenInput.value = token;
    secret.hidden = !token;
    reveal.setAttribute('aria-expanded', String(Boolean(token)));
    reveal.textContent = token ? '隐藏配对码' : '显示配对码';
  }

  function updateButtons() {
    for (const button of [copy, reveal, rotate]) button.disabled = !ready || pending;
  }

  function showStatus(data) {
    $('browserPairingPort').textContent = data.port || '—';
    $('browserPairingMasked').textContent = data.token_masked || '—';
  }

  function isActive(expectedSession) {
    return dialog.open && session === expectedSession;
  }

  $('btnOpenBrowserPairing').onclick = async () => {
    const opening = ++session;
    ready = false;
    pending = true;
    showToken();
    showStatus({});
    updateButtons();
    workFeedback(feedback, '正在读取配对状态…');
    dialog.showModal();
    try {
      const data = await api(endpoint);
      if (!isActive(opening)) return;
      showStatus(data);
      ready = true;
      workFeedback(feedback, data.paired ? '' : '首次显示或复制时会生成配对码。');
    } catch {
      if (isActive(opening)) workFeedback(feedback, '无法读取配对状态。请关闭后重试。', true);
    } finally {
      if (isActive(opening)) {
        pending = false;
        updateButtons();
      }
    }
  };

  dialog.onclose = () => {
    if (!dialog.open) {
      session++;
      showToken();
    }
  };

  async function requestToken(action, apply) {
    if (!ready || pending) return;
    const opening = session;
    pending = true;
    updateButtons();
    workFeedback(feedback, '');
    try {
      const data = await sendJson(endpoint, { action });
      if (!isActive(opening)) return;
      showStatus(data);
      if (typeof data.token !== 'string' || !data.token) throw new Error();
      await apply(data.token, opening);
    } catch {
      if (isActive(opening)) workFeedback(feedback, '无法完成配对码操作，请重试。', true);
    } finally {
      if (isActive(opening)) {
        pending = false;
        updateButtons();
      }
    }
  }

  const clipboardHelp = '无法访问剪贴板。请显示配对码后手动复制。';
  copy.onclick = () => {
    if (!navigator.clipboard?.writeText) {
      workFeedback(feedback, clipboardHelp, true);
      return;
    }
    return requestToken('reveal', async (token, opening) => {
      if (!secret.hidden) showToken(token);
      try {
        await navigator.clipboard.writeText(token);
        if (isActive(opening)) workFeedback(feedback, '已复制。请粘贴到 browser-helper 的工作台配对设置。');
      } catch {
        if (isActive(opening)) workFeedback(feedback, clipboardHelp, true);
      }
    });
  };

  reveal.onclick = () => {
    if (!secret.hidden) {
      showToken();
      return;
    }
    return requestToken('reveal', (token) => {
      showToken(token);
      tokenInput.focus();
      tokenInput.select();
    });
  };

  rotate.onclick = () => {
    if (!confirm('更换后，旧配对码立即失效。请在扩展中重新配对。确认更换？')) return;
    showToken();
    return requestToken('rotate', () => {
      workFeedback(feedback, '配对码已更换。请复制新配对码并更新扩展设置。');
    });
  };
}

function setupGlobalEvents() {
  $('moreMenu')?.querySelectorAll('.menu-item').forEach((item) => {
    item.addEventListener('click', () => { $('moreMenu').open = false; });
  });

  $('skuTableBody').onclick = (e) => {
    if (e.target.closest('a.ext-link')) return;
    const emptyAct = e.target.closest('button[data-empty-action]');
    if (emptyAct) {
      const act = emptyAct.getAttribute('data-empty-action');
      if (act === 'sourcing') switchBucket('needs_sourcing');
      else if (act === 'batch') startBatchSourcing();
      return;
    }
    const tr = e.target.closest('tr[data-id]');
    if (tr) loadDetail(Number(tr.getAttribute('data-id')));
  };

  $('stageTabs').onclick = (e) => {
    const btn = e.target.closest('button[data-bucket]');
    if (!btn) return;
    switchBucket(btn.getAttribute('data-bucket'));
  };

  $('filterMarket').onchange = (e) => { state.markets = e.target.value; loadList(); };
  $('btnBatchSource').onclick = () => startBatchSourcing();
  let searchTimer = null;
  $('filterSearch').oninput = (e) => {
    state.search = e.target.value;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(loadList, 200);
  };

  $('btnOpenApifyConfig').onclick = () => {
    workFeedback($('importFeedback'), '');
    $('apifyPanel').open = true;
    if ($('apifySettingsDetails')) $('apifySettingsDetails').open = true;
    $('modalImport').showModal();
  };

  document.querySelectorAll('[data-close]').forEach((btn) => {
    btn.onclick = () => btn.closest('dialog').close();
  });

  function fileToBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const res = String(reader.result || '');
        const idx = res.indexOf(',');
        resolve(idx >= 0 ? res.slice(idx + 1) : res);
      };
      reader.onerror = () => reject(new Error('读取文件失败'));
      reader.readAsDataURL(file);
    });
  }

  $('btnOpenImport').onclick = () => {
    workFeedback($('importFeedback'), '');
    $('modalImport').showModal();
  };
  const dz = $('dropZone');
  dz.onclick = (e) => { if (e.target !== $('importFileInput')) $('importFileInput').click(); };
  dz.ondragover = (e) => { e.preventDefault(); dz.classList.add('drag'); };
  dz.ondragleave = () => dz.classList.remove('drag');
  dz.ondrop = (e) => {
    e.preventDefault();
    dz.classList.remove('drag');
    if (e.dataTransfer.files.length) $('importFileInput').files = e.dataTransfer.files;
  };
  let importPending = false;
  $('formImport').onsubmit = async (e) => {
    e.preventDefault();
    if (importPending) return;
    const file = $('importFileInput').files[0];
    if (!file) return workFeedback($('importFeedback'), '请先选择一个 CSV/TSV/JSON 文件', true);
    importPending = true;
    $('btnSubmitImport').disabled = true;
    workFeedback($('importFeedback'), '正在导入并核算五国利润…');
    try {
      const content_base64 = await fileToBase64(file);
      const res = await api('/api/import', {
        method: 'POST',
        body: JSON.stringify({
          filename: file.name,
          content_base64,
          default_market: $('importMarket').value || null,
          default_platform: $('importPlatform').value || null,
          auto_source: Boolean($('importAutoSource')?.checked),
        }),
      });
      $('importFileInput').value = '';
      await finishImport(`导入完成：${res.summary.imported_skus} 个 SKU，${res.summary.listings_upserted} 条海外观测`, res);
    } catch (err) {
      workFeedback($('importFeedback'), err.message, true);
    } finally {
      importPending = false;
      $('btnSubmitImport').disabled = false;
    }
  };

  $('btnOpenAdd').onclick = () => {
    workFeedback($('addFeedback'), '');
    $('modalAdd').showModal();
  };
  let addPending = false;
  $('formAdd').onsubmit = async (e) => {
    e.preventDefault();
    if (addPending) return;
    addPending = true;
    $('btnSubmitAdd').disabled = true;
    workFeedback($('addFeedback'), '正在保存并测算…');
    try {
      const det = await api('/api/skus', {
        method: 'POST',
        body: JSON.stringify({
          name_zh: $('addName').value.trim(),
          weight_g: $('addWeight').value,
          supplier_price_cny: $('addCost').value || null,
          moq_pieces: $('addMoq').value || 1,
          supplier_province: $('addProvince').value.trim() || null,
          batch_freight_cny: $('addFreight').value.trim() === '' ? null : $('addFreight').value.trim(),
          market: $('addMarket').value || null,
          platform: $('addPlatform').value,
          retail_price_local: $('addRetail').value || null,
          monthly_sales: $('addSales').value || null,
        }),
      });
      $('modalAdd').close();
      $('formAdd').reset();
      state.selectedId = det.sku.id;
      toast('已新增 SKU 并完成测算');
      await loadList();
    } catch (err) {
      workFeedback($('addFeedback'), err.message, true);
    } finally {
      addPending = false;
      $('btnSubmitAdd').disabled = false;
    }
  };

  $('btnOpenSettings').onclick = () => {
    const s = state.settings;
    if (!s) return toast('门槛尚未加载完成，请先刷新页面');
    workFeedback($('settingsFeedback'), '');
    $('setMargin').value = s.target_net_margin;
    $('setMinProfit').value = s.min_profit_cny;
    $('setMaxCash').value = s.max_trial_cash_cny;
    $('setBatchSets').value = s.batch_sets;
    $('setMinSales').value = s.min_monthly_sales;
    $('setMaxSales').value = s.max_monthly_sales;
    $('setMinCumSales').value = s.min_cumulative_sales ?? 300;
    $('setMinWeight').value = s.min_weight_g;
    $('setMaxWeight').value = s.max_weight_g;
    if ($('setStrictCapital')) $('setStrictCapital').checked = Boolean(s.strict_capital_gate);
    $('modalSettings').showModal();
  };
  let settingsPending = false;
  $('formSettings').onsubmit = async (e) => {
    e.preventDefault();
    if (settingsPending) return;
    settingsPending = true;
    $('btnSubmitSettings').disabled = true;
    workFeedback($('settingsFeedback'), '正在校验并全库重算…');
    try {
      await api('/api/settings', {
        method: 'PUT',
        body: JSON.stringify({
          target_net_margin: $('setMargin').value.trim(),
          min_profit_cny: $('setMinProfit').value.trim(),
          max_trial_cash_cny: $('setMaxCash').value.trim(),
          strict_capital_gate: Boolean($('setStrictCapital')?.checked),
          batch_sets: Number($('setBatchSets').value),
          min_monthly_sales: Number($('setMinSales').value),
          max_monthly_sales: Number($('setMaxSales').value),
          min_cumulative_sales: Number($('setMinCumSales').value),
          min_weight_g: Number($('setMinWeight').value),
          max_weight_g: Number($('setMaxWeight').value),
        }),
      });
      $('modalSettings').close();
      toast('稳健副业档门槛已更新并全库重算');
      await loadList();
    } catch (err) {
      workFeedback($('settingsFeedback'), err.message, true);
    } finally {
      settingsPending = false;
      $('btnSubmitSettings').disabled = false;
    }
  };

  const doExport = (fmt) => {
    const p = new URLSearchParams({ format: fmt });
    if (state.markets) {
      if (state.markets.includes(',')) p.set('markets', state.markets);
      else p.set('market', state.markets);
    }
    if (state.search.trim()) p.set('search', state.search.trim());
    if (state.bucket === 'recommended') p.set('pass_only', '1');
    window.location.href = `/api/export?${p.toString()}`;
  };
  $('btnExportCsv').onclick = () => doExport('csv');
  $('btnExportMd').onclick = () => doExport('md');

  $('btnResetData').onclick = async () => {
    if (!confirm('确定清空库中所有测试 SKU、报价与测算记录吗？（稳健副业档门槛配置会保留）')) return;
    try {
      const res = await api('/api/reset-data', { method: 'POST', body: JSON.stringify({ confirm: true }) });
      state.selectedId = null;
      state.sourcing.clear();
      toast(`已清空 ${res.cleared_skus} 条测试 SKU 数据`);
      await loadList();
    } catch (err) { toast(err.message); }
  };
}

async function loadInitialWorkbench() {
  await loadList();
  const rawId = new URLSearchParams(window.location.search).get('sku') || '';
  const skuId = /^\d+$/.test(rawId) ? Number(rawId) : 0;
  if (skuId <= 0 || !Number.isSafeInteger(skuId) || skuId === state.selectedId) return;

  const previousId = state.selectedId;
  try {
    await loadDetail(skuId);
  } catch (err) {
    state.selectedId = previousId;
    toast(err.status === 404 ? '链接指向的 SKU 已不存在。' : err.message);
  }
}

setupGlobalEvents();
setupApifyEvents();
setupReverseLookup();
setupLlmSettings();
setupBrowserPairing();
loadInitialWorkbench().catch((err) => toast(err.message));

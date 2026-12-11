// Serialized by chrome.scripting, so all browser-side helpers are local to this function.
function collectPage(task, expectedUrl) {
  const page = new URL(location.href);
  const originPath = page.origin + page.pathname;
  const shopeeHosts = ['shopee.co.th', 'shopee.com.my', 'shopee.vn', 'shopee.ph', 'shopee.sg', 'shopee.co.id'];
  const text = node => (node?.innerText || node?.textContent || '').trim();
  const fieldsByRoute = {
    '/search': ['keyword', 'sortBy', 'page'],
    '/selloffer/offer_search.htm': ['keywords'],
  };
  const pageTikTok = tiktokRoute(page);
  const allowedFields = pageTikTok?.path.match(/^\/(?:[a-z]{2}\/)?s\/?$/i) ? ['q', 'region'] :
    pageTikTok && /\/(?:pdp\/|view\/product\/)/i.test(pageTikTok.path) ? ['region'] :
      fieldsByRoute[page.pathname.replace(/\/$/, '')] || [];
  // Keep the raw encoding of search parameters: 1688 uses non-UTF8 keywords.
  const query = page.search.slice(1).split('&').filter(pair => allowedFields.includes(pair.split('=')[0]));
  const url = originPath + (query.length ? '?' + query.join('&') : '');

  function gate() {
    if (shopeeHosts.includes(page.hostname) && /^\/verify\/traffic\/error(?:\/|$)/.test(page.pathname)) {
      return 'platform_access_unavailable';
    }
    if (['login.1688.com', 'login.taobao.com'].includes(page.hostname) || /^\/buyer\/login(?:\/|$)/.test(page.pathname)) {
      return 'login_required';
    }
    if (/\/(?:verify|captcha|punish|security-check)(?:\/|$)|_____tmd_____/.test(page.pathname)) {
      return 'verification_required';
    }
    const headings = [document.title, ...[...document.querySelectorAll('h1,h2,[role=dialog]')].map(text)].join(' ');
    if (/verify you are human|security (?:check|verification)|完成验证|安全验证|ยืนยันว่าคุณเป็นมนุษย์|xác minh bạn là con người/i.test(headings)) {
      return 'verification_required';
    }
    if (/\btoo many requests\b|\brate limit exceeded\b/i.test(headings)) return 'rate_limited';
    if (shopeeHosts.includes(page.hostname)) {
      const notice = text(document.body).slice(0, 4000);
      if (/\bpage unavailable\b/i.test(notice) && /sorry, something went wrong\.\s*please go back and try again/i.test(notice)) {
        return 'platform_access_unavailable';
      }
    }
    return null;
  }

  const blocked = gate();
  if (!task) return {url: blocked ? originPath : url, title: document.title.slice(0, 200), reason: blocked};
  if (url !== expectedUrl && !blocked) return {page_changed: true, observed_url: url};
  const capture = {
    schema_version: 'normal-browser-capture-v1',
    captured_at: new Date().toISOString(),
    url: blocked ? originPath : url,
    page_title: document.title.slice(0, 200),
    status: 'ok',
  };
  const ttFail = !blocked ? tiktokFailure(task, capture) : null;
  capture.status = blocked || ttFail || 'ok';
  if (capture.status !== 'ok') {
    capture.url = originPath;
    return capture;
  }

  function tiktokRoute(url) {
    const hostCode = url.hostname.match(/^shop-([a-z]{2})\.tiktok\.com$/i)?.[1];
    const mainSite = ['www.tiktok.com', 'm.tiktok.com'].includes(url.hostname) && url.pathname.startsWith('/shop/');
    if (!hostCode && url.hostname !== 'shop.tiktok.com' && !mainSite) return null;
    const path = mainSite ? url.pathname.slice(5) : url.pathname;
    const pathCode = path.match(/^\/([a-z]{2})(?:\/|$)/i)?.[1];
    const regions = new Set([hostCode, pathCode].filter(Boolean).concat(url.searchParams.getAll('region'))
      .map(value => value.trim().toLowerCase()));
    if (regions.size > 1 || [...regions].some(value => !/^(th|my|vn|ph|sg|id)$/.test(value))) return null;
    return {path, market: [...regions][0]};
  }

  function tiktokFailure(task, out){
    if(task.platform!=='tiktok')return null;
    const requested=tiktokRoute(new URL(task.url||location.href))?.market;
    const actual=pageTikTok?.market;
    const enterMethod=page.searchParams.get('enter_method');
    if (!pageTikTok) return 'region_ip_mismatch';
    if(requested&&actual&&requested!==actual){
      if(out)out.observed_region=actual.toUpperCase();
      return 'region_ip_mismatch';
    }
    if(enterMethod==='region_not_match'){
      if(out&&actual)out.observed_region=actual.toUpperCase();
      return task.kind==='detail'?'product_unavailable_in_market':'region_ip_mismatch';
    }
    if(task.kind!=='detail')return null;
    const notice=[...document.querySelectorAll('h1,h2,[role=alert],[role=dialog]')].map(text).join(' ');
    if(/此国家或地区未提供的商品|此商品在你的国家或地区不可用|product is not available in your country or region|สินค้านี้ไม่พร้อมจำหน่ายในประเทศหรือภูมิภาค|sản phẩm này không có sẵn/i.test(notice)){
      return 'product_unavailable_in_market';
    }
    return null;
  }
  function publicProduct(url,platform){try{const u=new URL(url,location.href);if(u.protocol!=='https:'&&!(platform==='1688'&&u.protocol==='http:'))return null;
    if(platform==='shopee'&&shopeeHosts.includes(u.hostname)&&u.hostname===location.hostname){const m=u.pathname.match(/\/product\/(\d+)\/(\d+)/)||u.pathname.match(/-i\.(\d+)\.(\d+)$/);if(m)return u.origin+'/product/'+m[1]+'/'+m[2];}
    if(platform==='tiktok'){
      const route=tiktokRoute(u);
      const id=route?.path.match(/^\/(?:[a-z]{2}\/)?(?:pdp\/(?:[^/]+\/|[^/]*-)?|view\/product\/)(\d{15,21})\/?$/i)?.[1];
      const market=pageTikTok?.market;
      if(id&&market&&(!route.market||route.market===market))return 'https://shop.tiktok.com/'+market+'/pdp/'+id;
    }
    if(platform==='1688'&&u.hostname==='detail.1688.com'&&/^\/offer\/\d+\.html$/.test(u.pathname))return 'https://detail.1688.com'+u.pathname;
  }catch{}return null;}
  function sold(s){
    const m=s.match(/(?:每月|月售|近30天|最近30天)?\s*(?:ขายแล้ว|จำหน่ายแล้ว|已售出|已售|售出|sold|terjual|naibenta|đã bán)\s*([\d,.]+\s*(?:[kKmM千萬万亿億]|พัน|หมื่น|แสน|ล้าน|ribu|rb|juta|jt|nghìn|ngàn|triệu|tr)?\+?)([^\n]{0,24})/i)||s.match(/([\d,.]+\s*(?:[kKmM千萬万亿億]|พัน|หมื่น|แสน|ล้าน|ribu|rb|juta|jt|nghìn|ngàn|triệu|tr)?\+?)\s*(?:sold|terjual|naibenta|đã bán|ขายแล้ว|จำหน่ายแล้ว|已售出|已售|售出)([^\n]{0,24})/i);
    if(!m)return {raw:null,phrase:null,period:'unknown'};
    const period=/30\s*(?:วัน|days|hari|araw|ngày|天)/i.test(m[0])?'last_30_days':/每月|月售|เดือน|month|bulan|buwan|tháng/i.test(m[0])?'monthly':'platform_display_total';
    return {raw:m[1].replace(/\s+/g,''),phrase:m[0],period};
  }
  function boundedTikTokResults(task){
    const kw=(task.context.keyword||'').toLowerCase();
    const heading=[...document.querySelectorAll('h1,h2,[role=heading]')].find(n=>(!kw||text(n).toLowerCase().includes(kw))&&/搜索结果|search results|ผลการค้นหา|hasil pencarian|hasil carian|mga resulta/i.test(text(n)));
    const end=[...document.querySelectorAll('p,span,div,h2')].find(n=>/^(No more products|没有更多商品|相关类目|Related categories|Recommended for you|为你推荐|推荐商品|สินค้าที่คุณอาจสนใจ)$/i.test(text(n))&&(!heading||(heading.compareDocumentPosition(n)&Node.DOCUMENT_POSITION_FOLLOWING)));
    if(heading){
      const range=document.createRange();
      range.setStartAfter(heading);
      if(end)range.setEndBefore(end);
      else if(document.body.lastChild)range.setEndAfter(document.body.lastChild);
      const root=range.commonAncestorContainer.nodeType===Node.ELEMENT_NODE?range.commonAncestorContainer:range.commonAncestorContainer.parentElement;
      return {root,range,basis:{type:end?'search_heading_to_end_marker':'search_heading_open_ended',heading:text(heading),end_marker:end?text(end):null}};
    }
    const fallbackRoot=document.querySelector('main')||document.body;
    if(fallbackRoot&&fallbackRoot.querySelector('a[href*="/pdp/"]')){
      return {root:fallbackRoot,range:null,basis:{type:'tiktok_main_pdp_links'}};
    }
    return null;
  }
  function cards(task){
    const context=task.context;let root=null,bounds=null,relaxedSupplier=false;
    const limit = Math.min(context.max_cards || 60, 200);
    if(task.kind==='supplier_search'){
      root=document.querySelector('[class*="resultWrap--"] [class*="offerList--"]');
      if(!root){
        root=document.querySelector('[class*="offerList"],[class*="offer-list"],[class*="feeds-wrapper"],#sm-offer-list,main')||document.body;
        relaxedSupplier=true;
      }
    }
    else for(const selector of context.container_selectors||[]){root=document.querySelector(selector);if(root)break;}
    if(!root&&task.platform==='tiktok'){bounds=boundedTikTokResults(task);root=bounds?.root;}
    if(!root)return [];
    const result=[],seen=new Set();
    for(const a of root.querySelectorAll('a[href]')){
      if(bounds?.range&&!bounds.range.intersectsNode(a))continue;
      const url=publicProduct(a.href,task.platform);if(!url||seen.has(url))continue;
      let node=a;
      if(task.kind==='supplier_search'){
        if(!relaxedSupplier&&![...a.classList].some(c=>c.startsWith('offerCard--')))continue;
        if(relaxedSupplier){
          for(let cand=a,d=0;cand&&root.contains(cand)&&d<6;cand=cand.parentElement,d++){
            const offers=new Set([...cand.querySelectorAll('a[href]')].map(x=>publicProduct(x.href,'1688')).filter(Boolean));
            if(offers.size>1)break;
            if(cand.querySelector('img')&&offers.size===1)node=cand;
          }
        }
        const image=node.querySelector('img');
        if(!image||![image.currentSrc,image.src,image.dataset.src].some(src=>{
          try{const u=new URL(src,location.href);return u.hostname.endsWith('.alicdn.com');}catch{return false;}
        }))continue;
      }
      else node=a.closest('.shopee-search-item-result__item,[data-testid*="product-card"],[data-e2e*="product-card"],[class*="ProductCard"]')||a;
      if(task.platform==='tiktok'){
        for(let candidate=a.parentElement,depth=0;candidate&&root.contains(candidate)&&depth<8;candidate=candidate.parentElement,depth++){
          const identities=new Set([...candidate.querySelectorAll('a[href]')].map(x=>publicProduct(x.href,'tiktok')).filter(Boolean));
          if(identities.size>1)break;
          if(candidate.querySelector('img')&&identities.size===1)node=candidate;
        }
      }
      const s=text(node);if(!node.querySelector('img')||s.length>3000)continue;
      const img = node.querySelector('img');
      const supplierCard = task.kind === 'supplier_search';
      const titleNode = node.querySelector(supplierCard ? '[class*="offerTitle"],[class*="title--"],[class*="titleText"]' :
        '[class*="name"],[class*="title"]');
      const listingTitle = (supplierCard && (a.getAttribute('title') || titleNode?.getAttribute('title') || text(titleNode))) ||
        img?.alt || a.getAttribute('title') || text(titleNode) || s.split('\n').find(x => x.length > 12) || s;
      const markedAd = supplierCard
        ? [...node.querySelectorAll('span,small,[aria-label]')].some(label => label.getClientRects().length &&
          /^(?:广告|推广|Sponsored)$/i.test(label.getAttribute('aria-label') || text(label)))
        : /โฆษณา|sponsored|广告|推广|iklan/i.test(s);
      seen.add(url);
      const count=sold(s);
      result.push({url,title:listingTitle.slice(0,500),image_url:img?.currentSrc||img?.src||null,position:result.length+1,card_text:s,
        is_ad:markedAd,ad_basis:'scoped_rendered_card_ad_label',
        sold_raw:count.raw,sold_phrase:count.phrase,sold_period:count.period,scope_basis:bounds?.basis||{type:relaxedSupplier?'fallback_supplier_container':'configured_search_container'},
        price_raw:(s.match(/(?:S\$|฿|¥|￥|₱|RM|Rp|₫)\s*[\d,.]+(?:\s*\.\s*\d+)?|[\d,.]+\s*₫/i)||[])[0]?.replace(/\s/g,'')||null});
      if(result.length>=limit)break;
    }
    return result;
  }
  function tiktokProduct() {
    const id = pageTikTok?.path.match(/\/(?:pdp\/(?:[^/]+\/|[^/]*-)?|view\/product\/)(\d{15,21})\/?$/i)?.[1];
    const script = document.getElementById('__MODERN_ROUTER_DATA__');
    const empty = {product_html: '', images: []};
    if (!id || !script || script.textContent.length > 8_000_000) return empty;
    let source;
    try { source = JSON.parse(script.textContent); } catch { return empty; }
    const output = {loaderData: {}};
    const imageUrls = new Set();
    for (const [key, node] of Object.entries(source?.loaderData || {})) {
      const components = Object.values(node?.page_config?.components_map || {});
      const matches = [];
      for (const component of components) {
        if (component?.component_type !== 'product_info') continue;
        const info = component.component_data?.product_info;
        if (publicId(info?.product_id) !== id || !Array.isArray(info.skus)) continue;
        const visible = fields(info, ['product_id', 'seller_id', 'title', 'sold_count', 'sold_count_note', 'default_sku_id']);
        visible.price = fields(info.price, ['currency', 'real_price']);
        visible.specifications = Array.isArray(info.specifications) ? info.specifications.slice(0, 100)
          .map(spec => fields(spec, ['name', 'value'])) : [];
        visible.desc_blocks = Array.isArray(info.desc_blocks) ? info.desc_blocks.slice(0, 100)
          .filter(block => typeof block?.text === 'string').map(block => fields(block, ['type', 'text'])) : [];
        for (const image of Array.isArray(info.images) ? info.images.slice(0, 50) : []) {
          const src = publicImage(image?.url_list?.[0]);
          if (src) imageUrls.add(src);
        }
        visible.skus = info.skus.slice(0, 2000).filter(row => publicId(row?.sku_id)).map(row => ({
          ...fields(row, ['sku_id', 'stock', 'status', 'pdp_button_area_id']),
          price: fields(row.price, ['currency_name', 'sale_price_decimal', 'origin_price_decimal', 'sale_price_format']),
          unavailable_info: row.unavailable_info && typeof row.unavailable_info === 'object' ?
            Object.keys(row.unavailable_info).length > 0 : Boolean(row.unavailable_info),
          sku_sale_props: Array.isArray(row.sku_sale_props) ? row.sku_sale_props.slice(0, 30)
            .map(prop => fields(prop, ['prop_name', 'prop_value'])) : [],
        }));
        matches.push({component_type: 'product_info', component_data: {product_info: visible}});
      }
      if (matches.length) {
        output.loaderData[key] = {
          region_info: fields(node.region_info, ['sale_region']),
          page_config: {components_map: matches},
        };
      }
    }
    if (!Object.keys(output.loaderData).length) return empty;
    const payload = JSON.stringify(output).replace(/</g, '\\u003c');
    return {
      product_html: '<script id="__MODERN_ROUTER_DATA__" type="application/json">' + payload + '</script>',
      images: [...imageUrls],
    };
  }
  function sections(){return [...document.querySelectorAll('.od-collapse-module')].filter(n=>/^(商品属性|包装信息)$/.test(text(n.querySelector('.collapse-header h1')))).map(n=>({heading:text(n.querySelector('.collapse-header h1')),text:text(n).slice(0,16000)}));}
  function factory(){
    const scope=document.querySelector('.company-info,.company-detail,[class*="companyOverview"]');if(!scope)return {};
    const s=text(scope),mode=s.match(/经营模式\s*[：:]?\s*(生产加工|经销批发|招商代理|商业服务)/),name=text(scope.querySelector('[class*="companyName"],[class*="company-name"]'));
    return {legal_name:name||null,business_mode:mode?.[1]||null,source_url:location.origin+location.pathname,report_current:null,affiliated_factory:null,
      badges:[...scope.querySelectorAll('img[alt]')].map(x=>x.alt).filter(x=>/工厂|认证|验厂/.test(x)).slice(0,10),
      evidence_note:'未自动从徽章或店名推断制造商身份；缺少验厂报告时保持未核'};
  }
  function factoryReport(task){
    const value=label=>{const n=[...document.querySelectorAll('th,td,dt,dd,label,span')].find(n=>text(n)===label);if(!n)return null;const candidate=text(n.nextElementSibling)||text(n.parentElement).replace(label,'').trim();return candidate.length<=500?candidate:null;};
    const record={...factory(),legal_name:value('企业名称')||value('公司名称'),business_scope:value('经营范围'),
      business_mode:value('经营模式'),production_address:value('生产地址')||value('工厂地址'),
      report_legal_name:value('被验企业名称')||value('认证企业名称'),report_issuer:value('验厂机构')||value('认证机构'),
      report_date:value('验厂日期')||value('报告日期'),report_valid_until:value('有效期至'),
      product_category:null,affiliated_factory:null,report_current:null};
    const produced=value('生产产品')||value('主营产品'),relation=value('与工厂关系')||value('工厂关系');
    if(produced&&task.context.category_pattern&&new RegExp(task.context.category_pattern,'i').test(produced))record.product_category=task.context.product_category;
    if(/^(自有工厂|本企业生产|本企业制造)$/.test(relation||'')&&record.legal_name&&record.legal_name===record.report_legal_name)record.affiliated_factory=false;
    if(/^(关联工厂|合作工厂)$/.test(relation||''))record.affiliated_factory=true;
    const date=s=>{const m=(s||'').match(/^(\d{4})[年/.-](\d{1,2})[月/.-](\d{1,2})日?$/);return m?new Date(+m[1],+m[2]-1,+m[3],23,59,59).getTime():NaN;};
    if(record.report_date&&record.report_valid_until)record.report_current=date(record.report_date)<=Date.now()&&date(record.report_valid_until)>=Date.now();
    const links=[...document.querySelectorAll('a[href]')];
    record.report_url=public1688Page(links.find(a=>/验厂报告|认证报告/.test(text(a)))?.href);
    record.production_evidence_url=public1688Page(links.find(a=>/生产车间|生产设备|车间实景/.test(text(a)))?.href);
    // No inferred certification, category, affiliation or validity from a badge.
    return record;
  }

  function publicImage(value) {
    if (typeof value !== 'string' || !value) return null;
    try {
      const image = new URL(value, page);
      return image.protocol === 'https:' && !image.username && !image.password ? image.origin + image.pathname : null;
    } catch {
      return null;
    }
  }

  function public1688Page(value) {
    try {
      const url = new URL(value);
      return url.protocol === 'https:' && !url.username && !url.password && !url.port &&
        url.hostname.endsWith('.1688.com') ? url.origin + url.pathname : null;
    } catch {
      return null;
    }
  }

  function publicId(value) {
    if (typeof value !== 'string' && !(typeof value === 'number' && Number.isSafeInteger(value))) return null;
    const id = String(value);
    return /^\d{1,25}$/.test(id) ? id : null;
  }

  function fields(record, keys) {
    return Object.fromEntries(keys.map(key => [key, record?.[key]]).filter(([, value]) =>
      value === null || ['string', 'number', 'boolean'].includes(typeof value)));
  }

  function skuId(value) {
    const id = publicId(value);
    return id && /[1-9]/.test(id) ? id : null;
  }

  function skuLabel(value) {
    return typeof value === 'string' ? value.trim().replace(/&gt;|&#62;/gi, '>').slice(0, 500) : '';
  }

  function skuAttributes(pairs) {
    const attributes = new Map();
    for (const [name, value] of pairs.slice(0, 30)) {
      const key = skuLabel(name), label = skuLabel(value);
      if (!key || !label) continue;
      if (attributes.has(key) && attributes.get(key) !== label) return {};
      attributes.set(key, label);
    }
    return Object.fromEntries(attributes);
  }

  function visibleSkuRows() {
    const scope = ':is(.industry-pro-sku-selection,.sku-selection,.sku-selector,[data-module-name="skuSelection"],[data-module-name="skuSelector"],[data-testid="sku-selection"])';
    const rows = document.querySelectorAll(
      `.industry-pro-sku-selection tr[data-row-key],${scope} :is(tr,[role="row"],[data-sku-row])[data-sku-id]`,
    );
    const observed = new Map();
    let size = 0, truncated = rows.length > 2000;
    for (const row of [...rows].slice(0, 2000)) {
      const id = skuId(row.getAttribute('data-sku-id') ?? row.getAttribute('data-row-key'));
      if (!id || !row.getClientRects().length || getComputedStyle(row).visibility !== 'visible') continue;
      const table = row.closest('table');
      const headers = [...(table?.querySelectorAll('thead tr:last-child th,thead tr:last-child td') || [])];
      const aligned = headers.length === row.cells?.length && headers.every(cell => cell.colSpan === 1);
      const column = key => {
        if (!aligned) return '';
        const index = headers.findIndex(node => key.test(text(node)));
        return index < 0 ? '' : text(row.cells?.[index]);
      };
      const amounts = row.querySelectorAll('.gyp-pro-table-price span');
      const price = row.getAttribute('data-sku-price-cny') ??
        (text(row.querySelector('[data-sku-field="price"]')) || column(/^(?:单价|价格|批发价)$/) || text(amounts[0]));
      const stock = row.getAttribute('data-sku-stock') ??
        (text(row.querySelector('[data-sku-field="stock"]')) || column(/^(?:库存|可售库存|可售数量)$/) || text(amounts[1]));
      const minimum = row.getAttribute('data-sku-minimum-quantity') ??
        (text(row.querySelector('[data-sku-field="minimum-quantity"]')) || column(/^(?:起订量|最小起订量)$/));
      const props = [...row.querySelectorAll('[data-sku-prop-name]')].map(node =>
        [node.getAttribute('data-sku-prop-name'), node.getAttribute('data-sku-prop-value') ?? text(node)]);
      const attributeHeader = /^(?:规格|型号|规格型号|颜色|尺寸|尺码|款式|样式|材质|长度|宽度|包装|层数|容量)$/;
      if (aligned) headers.forEach((header, i) => {
        if (attributeHeader.test(text(header))) props.push([text(header), text(row.cells[i])]);
      });
      const attributes = skuAttributes(props);
      const name = skuLabel(row.getAttribute('data-sku-name') || text(row.querySelector('.gyp-pro-table-title,[data-sku-name]')) ||
        column(/^(?:规格|商品规格|SKU规格|规格型号)$/i) || Object.values(attributes).join(' > '));
      const priceText = price.trim().match(/^(?:[¥￥]\s*)?((?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?)(?:\s*元)?(?:\s*\/\s*(?:件|个|套|包|只|组|对|箱))?$/)?.[1];
      const count = value => value.trim().match(/^(?:(?:库存|可售库存|可售数量|起订量|最小起订量)\s*[:：]?\s*)?(\d+|\d{1,3}(?:,\d{3})+)(?:\s*(?:件|个|套|包|只|组|对|箱))?$/)?.[1] || '';
      const record = {
        sku_id: id, name, attributes,
        price_text: Number(priceText?.replace(/,/g, '')) > 0 ? priceText : '',
        stock_text: count(stock),
        minimum_quantity_text: count(minimum),
      };
      if (!name && !record.price_text && !record.stock_text && !record.minimum_quantity_text) continue;
      const identity = JSON.stringify(record);
      if (observed.has(identity)) continue;
      size += identity.length + 1;
      if (size > 600_000) {
        truncated = true;
        break;
      }
      observed.set(identity, record);
    }
    return {rows: [...observed.values()], truncated};
  }

  function visibleColorOrders() {
    if (page.hostname !== 'detail.1688.com') return [];
    const visible = node => node.getClientRects().length && getComputedStyle(node).visibility === 'visible';
    const ancestors = function* (node, limit) {
      for (let depth = 0; node && depth < limit; depth++, node = node.parentElement) yield node;
    };
    const numeric = '(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)';
    const stockLabel = new RegExp('^库存\\s*[:：]?\\s*' + numeric + '\\s*[件个套包只组对箱]$');
    const money = new RegExp('^[¥￥]\\s*(' + numeric + '(?:\\.[0-9]+)?)$');
    const stockValue = new RegExp('^库存\\s*[:：]?\\s*(' + numeric + ')\\s*([件个套包只组对箱])$');
    const singleSpec = /(?:^|\n)规格\s*\n\s*(\d{1,2}\s*层)\s*\n\s*颜色(?:\s|$)/;
    const readSpec = node => {
      for (const section of ancestors(node, 6)) {
        if ((section.textContent || '').length > 8_000) break;
        const rendered = section.innerText || '';
        if (rendered.length > 8_000) break;
        const spec = rendered.match(singleSpec)?.[1];
        if (spec) return spec;
      }
      return '';
    };
    const rejectsColor = /库存|规格|颜色|起批|运费/;
    const orderRecord = (row, color, price, stock, unit, spec) => {
      const attributes = spec ? {'规格': spec, '颜色': color} : {'颜色': color};
      const sku_id = skuId(row.getAttribute('data-sku-id') ?? row.getAttribute('data-skuid'));
      return {sku_id, name: Object.values(attributes).join(' > '), attributes,
        price_text: price, stock_text: stock, unit};
    };

    // In this layout, stock is rendered by a custom element rather than a table cell.
    const stockNodes = [...document.querySelectorAll('od-text[i18n="sku-stock"]')].filter(visible).slice(0, 120);
    const structured = new Map();
    for (const stockNode of stockNodes) {
      const stock = text(stockNode).match(stockValue);
      if (!stock) continue;
      for (const row of ancestors(stockNode.parentElement, 6)) {
        const labels = [...row.querySelectorAll('.item-label')].filter(visible);
        const prices = [...row.querySelectorAll('.item-price-stock')].filter(node => visible(node) && money.test(text(node)));
        const stocks = [...row.querySelectorAll('od-text[i18n="sku-stock"]')].filter(visible);
        if (labels.length > 1 || prices.length > 1 || stocks.length > 1) break;
        if (!labels.length || !prices.length || stocks[0] !== stockNode) continue;
        const color = text(labels[0]);
        const price = text(prices[0]).match(money)[1];
        if (!color || color.length > 60 || rejectsColor.test(color) || Number(price.replace(/,/g, '')) <= 0) break;
        const record = orderRecord(row, color, price, stock[1], stock[2], readSpec(row));
        structured.set(JSON.stringify(record), record);
        break;
      }
    }
    if (structured.size) return [...structured.values()];

    const rowPattern = new RegExp('^([^¥￥+−]{1,60}?)\\s*[¥￥]\\s*(' + numeric + '(?:\\.[0-9]+)?)' +
      '\\s*库存\\s*[:：]?\\s*(' + numeric + ')\\s*([件个套包只组对箱])' +
      '(?:\\s*[-−]?(?:\\s*' + numeric + ')?\\s*[+＋]?)?$', 'u');
    const colorHeadings = [...document.querySelectorAll('div,span,label,dt')]
      .filter(node => node.childElementCount === 0 && node.textContent?.trim() === '颜色' && visible(node)).slice(0, 8);
    for (const heading of colorHeadings) {
      const spec = readSpec(heading.parentElement);
      for (const group of ancestors(heading.parentElement, 6)) {
        if ((group.textContent || '').length > 8_000) break;
        const rows = new Map();
        const labels = [...group.querySelectorAll('span,div,td')]
          .filter(node => {
            const raw = node.textContent || '';
            return raw.length <= 120 && raw.includes('库存') && visible(node) &&
              stockLabel.test(node.innerText?.trim() || '');
          }).slice(0, 120);
        for (const label of labels) {
          for (const row of ancestors(label.parentElement, 5)) {
            if (row === group || !group.contains(row) || row.contains(heading)) break;
            const match = (row.innerText || '').trim().replace(/\s+/g, ' ').match(rowPattern);
            if (!match || !visible(row)) continue;
            const [, color, price, stock, unit] = match;
            const cleanColor = color.trim();
            if (!cleanColor || rejectsColor.test(cleanColor) || Number(price.replace(/,/g, '')) <= 0) break;
            const record = orderRecord(row, cleanColor, price, stock, unit, spec);
            rows.set(JSON.stringify(record), record);
            break;
          }
        }
        if (rows.size) return [...rows.values()];
      }
    }
    return [];
  }

  function supplierModels() {
    const offer = page.pathname.match(/^\/offer\/(\d+)\.html$/)?.[1];
    if (page.hostname !== 'detail.1688.com' || !offer) return {status: 'inline_offer_unconfirmed', records: []};
    const roots = [{value: window.context, source: 'window.context', ids: []}];
    for (const id of ['__INIT_DATA__', '__INITIAL_STATE__', '__NEXT_DATA__']) {
      if (window[id] && typeof window[id] === 'object') roots.push({value: window[id], source: 'window.' + id, ids: []});
      const script = document.getElementById(id);
      if (script?.type === 'application/json' && script.textContent.length <= 8_000_000) {
        try { roots.push({value: JSON.parse(script.textContent), source: id, ids: []}); } catch { /* Incomplete JSON. */ }
      }
    }
    const wrappers = ['result', 'data', 'props', 'pageProps', 'offerDetail', 'offerData', 'detailData', 'skuSelectorBizModel', 'skuSelectorModel', 'skuModel'];
    const identities = value => [value?.offerId, value?.offer_id].filter(id => id != null);
    const records = new Map();
    let mapFound = false, offerConfirmed = false, truncated = false, remaining = 1_800_000;
    for (let index = 0; index < roots.length && index < 60; index++) {
      const {value, ids, source} = roots[index];
      if (!value || typeof value !== 'object' || Array.isArray(value)) continue;
      const parentIds = [...ids, ...identities(value)];
      for (const key of wrappers) {
        const child = value[key];
        if (child && typeof child === 'object' && !Array.isArray(child) && child !== value && roots.length < 60) {
          roots.push({value: child, source: source + '.' + key, ids: parentIds});
        }
      }
      const selector = value.skuSelectorModel || value;
      const trade = selector.tradeModel;
      for (const key of ['skuInfoMap', 'skuMap', 'skuList']) {
        const matrix = value[key];
        if (!matrix || typeof matrix !== 'object') continue;
        mapFound = true;
        const observedIds = [...parentIds, ...identities(selector), ...identities(trade)];
        if (!observedIds.length || observedIds.some(id => publicId(id) !== offer)) continue;
        offerConfirmed = true;
        const axes = value.skuProps ?? selector.skuProps;
        const rows = new Map(), conflictingIds = new Set();
        const entries = Object.entries(matrix);
        let rowsSize = 0;
        if (entries.length > 2000) truncated = true;
        for (const [rowKey, raw] of entries.slice(0, 2000)) {
          const row = raw?.skuInfo ?? raw;
          if (!row || typeof row !== 'object' || Array.isArray(row)) continue;
          const explicitId = row.skuId ?? row.sku_id ?? raw.skuId ?? raw.sku_id;
          const rowId = skuId(explicitId ?? (key === 'skuInfoMap' && !Array.isArray(matrix) ? rowKey : null));
          if (!rowId || identities(raw).concat(identities(row)).some(id => publicId(id) !== offer)) continue;
          const result = projectSupplierSku(row, rowKey, rowId, axes, key === 'skuInfoMap');
          if (!result) continue;
          rowsSize += JSON.stringify(result).length + rowId.length + 5;
          if (rowsSize > remaining - 20_000) {
            truncated = true;
            break;
          }
          if (rows.has(rowId) && JSON.stringify(rows.get(rowId)) !== JSON.stringify(result)) conflictingIds.add(rowId);
          else rows.set(rowId, result);
        }
        for (const id of conflictingIds) rows.delete(id);
        if (!rows.size) continue;
        const images = Array.isArray(selector.mainImageList) ? selector.mainImageList.slice(0, 50) : [];
        const tiers = trade?.offerPriceModel?.currentPrices;
        const model = {
          skuInfoMap: Object.fromEntries(rows),
          tradeModel: fields(trade, ['beginAmount', 'unit', 'supportOnePieceRetail']),
          images: images.map(row => publicImage(typeof row === 'string' ? row : row?.imageUrl || row?.url || row?.fullPath)).filter(Boolean),
          offerPriceTiers: Array.isArray(tiers) ? tiers.slice(0, 100).map(row => fields(row, ['beginAmount', 'price'])) : [],
        };
        const signature = JSON.stringify(model);
        if (records.has(signature)) continue;
        if (signature.length > remaining) {
          truncated = true;
          continue;
        }
        remaining -= signature.length;
        records.set(signature, {
          offer_id: offer, identity_basis: 'inline_offer_id', source: originPath + '#' + source + '.' + key, model,
        });
        if (records.size >= 6) return {status: 'ok', records: [...records.values()], truncated: true};
      }
    }
    const status = records.size ? 'ok' : !mapFound ? 'inline_model_absent' :
      offerConfirmed ? 'inline_sku_rows_unusable' : 'inline_offer_unconfirmed';
    return {status, records: [...records.values()], truncated};
  }

  function projectSupplierSku(row, rowKey, id, axes, legacyMoney) {
    const specs = row.attributes ?? row.specAttrs ?? row.saleProps;
    const parts = skuLabel(row.specAttrs) || skuLabel(typeof specs === 'string' ? specs : row.specName || row.skuName);
    const named = Array.isArray(specs) ? specs.map(prop =>
      [prop?.propName ?? prop?.name ?? prop?.prop, prop?.propValue ?? prop?.value]) :
      specs && typeof specs === 'object' ? Object.entries(specs) : [];
    let attributes = skuAttributes(named);
    let name = parts || Object.values(attributes).join(' > ');
    if (!Object.keys(attributes).length) {
      attributes = attributesFromMatrix(axes, name, rowKey);
      if (!name) name = Object.values(attributes).join(' > ');
    }
    const decimal = (value, requireCurrency = false) => {
      if (!['number', 'string'].includes(typeof value)) return undefined;
      const money = String(value).trim().match(/^(?:([¥￥])\s*)?(\d+(?:\.\d+)?)$/);
      return money && (!requireCurrency || money[1]) && Number(money[2]) > 0 ? money[2] : undefined;
    };
    const integer = value => ['number', 'string'].includes(typeof value) && /^\d+$/.test(String(value).trim()) ?
      String(value).trim() : undefined;
    const amounts = {
      price: decimal(row.priceCny) ?? decimal(row.price, !legacyMoney),
      discountPrice: decimal(row.discountPriceCny) ?? decimal(row.discountPrice, !legacyMoney),
      multiPrice: decimal(row.multiPriceCny) ?? decimal(row.multiPrice, !legacyMoney),
      canBookCount: integer(row.canBookCount ?? row.stock),
      beginAmount: integer(row.beginAmount ?? row.minimumQuantity),
    };
    return name || Object.values(amounts).some(value => value !== undefined) ?
      {skuId: id, specAttrs: name, attributes, ...amounts} : null;
  }

  function attributesFromMatrix(axes, name, rowKey) {
    if (!Array.isArray(axes) || !axes.length || axes.length > 30) return {};
    const axisNames = axes.map(axis => skuLabel(axis?.prop ?? axis?.name));
    if (axisNames.some(label => !label) || new Set(axisNames).size !== axes.length) return {};
    const names = (name || skuLabel(rowKey)).split(/\s*>\s*/).filter(Boolean);
    const parts = rowKey.split(';').filter(Boolean);
    const encodedIds = parts.length === axes.length && parts.every(part => /^\d+:\d+$/.test(part)) ?
      new Map(parts.map(part => part.split(':'))) : new Map();
    const labels = axes.map((axis, index) => {
      const options = axis?.value ?? axis?.values ?? axis?.options;
      if (!Array.isArray(options)) return '';
      const labelOf = option => skuLabel(typeof option === 'string' ? option : option?.name ?? option?.label);
      if (encodedIds.size === axes.length) {
        const key = publicId(axis.pid ?? axis.propId);
        if (!key || !encodedIds.has(key)) return '';
        const matches = options.slice(0, 1000).filter(option => publicId(option?.vid ?? option?.valueId) === encodedIds.get(key));
        return matches.length === 1 ? labelOf(matches[0]) : '';
      }
      const label = names[index];
      return names.length === axes.length && options.slice(0, 1000).some(option => labelOf(option) === label) ? label : '';
    });
    return labels.every(Boolean) ? skuAttributes(axisNames.map((axis, i) => [axis, labels[i]])) : {};
  }

  function shopeeEmbeddedPdp() {
    const product = publicProduct(originPath, 'shopee');
    const expected = product && new URL(product).pathname.split('/').slice(-2);
    const script = document.getElementById('__NEXT_DATA__');
    if (!expected || script?.type !== 'application/json' || script.textContent.length > 6_000_000) return null;
    let state;
    try { state = JSON.parse(script.textContent); } catch { return null; }
    // Accept a real already-rendered PDP contract, never infer SKU fields from JSON-LD,
    // option labels, product price or a recommendation.
    const pageProps = state?.props?.pageProps;
    const matches = [state?.data, pageProps?.data, pageProps?.productDetail?.data].filter(data =>
      data?.detail_level === 0 && !data.removed_fields && publicId(data.item?.shop_id) === expected[0] &&
      publicId(data.item?.item_id) === expected[1] && Array.isArray(data.item?.models));
    if (matches.length !== 1) return null;
    const data = matches[0];
    const item = {
      ...fields(data.item, ['shop_id', 'item_id', 'title', 'currency', 'price', 'description', 'image', 'is_unavailable', 'is_pre_order', 'overall_purchase_limit', 'min_purchase_limit', 'max_quantity']),
      models: data.item.models.slice(0, 1000).filter(row => publicId(row?.model_id)).map(row => ({
        ...fields(row, ['model_id', 'name', 'price', 'price_before_discount', 'stock', 'has_stock', 'sold']),
        extinfo: {tier_index: Array.isArray(row.extinfo?.tier_index) ?
          row.extinfo.tier_index.map(value => Number.isInteger(value) ? value : null) : []},
      })),
    };
    if (Array.isArray(data.item.tier_variations)) {
      item.tier_variations = data.item.tier_variations.slice(0, 10).map(tier => ({
        name: typeof tier?.name === 'string' ? tier.name : null,
        options: Array.isArray(tier?.options) ? tier.options.slice(0, 1000).map(value => typeof value === 'string' ? value : null) : [],
      }));
    }
    return {url: originPath + '#__NEXT_DATA__', body: {data: {
      item,
      detail_level: 0,
      product_review: fields(data.product_review, ['historical_sold', 'historical_sold_display', 'sold_count_display', 'rating_star', 'total_rating_count']),
    }}};
  }

  if (task.kind === 'search' || task.kind === 'supplier_search') {
    capture.cards = cards(task).map(card => ({...card, image_url: publicImage(card.image_url)}));
    capture.sort_observed = [...document.querySelectorAll('[aria-selected=true],.shopee-sort-by-options__option--selected')]
      .map(node => text(node).slice(0, 150)).filter(Boolean).slice(0, 5);
    if (!capture.cards.length) capture.status = 'scoped_search_cards_not_found';
  } else if (task.kind === 'detail' && task.platform === 'tiktok') {
    Object.assign(capture, tiktokProduct());
    if (!capture.product_html) capture.status = 'product_data_not_visible';
  } else if (task.kind === 'detail' && task.platform === 'shopee') {
    const pdp = shopeeEmbeddedPdp();
    capture.responses = pdp ? [pdp] : [];
    const bodySample = text(document.querySelector('main') || document.body).slice(0, 6000);
    const priceMatch = bodySample.match(/(?:S\$|฿|₱|RM|Rp|₫)\s*[\d,.]+(?:\s*[-~]\s*(?:S\$|฿|₱|RM|Rp|₫)?\s*[\d,.]+)?|[\d,.]+\s*₫(?:\s*[-~]\s*[\d,.]+\s*₫)?/);
    const variantButtons = [...document.querySelectorAll('button.product-variation,[class*="product-variation"],section button[aria-label]')]
      .map(node => text(node))
      .filter(v => v && v.length <= 80 && !/^(加入购物车|立即购买|add to cart|buy now|chat now|follow|share)$/i.test(v))
      .slice(0, 40);
    const uniqueVariants = [...new Set(variantButtons)];
    capture.retail_dom = {
      title: (text(document.querySelector('h1')) || document.title).slice(0, 500),
      image_url: publicImage(document.querySelector('meta[property="og:image"]')?.content),
      visible_price_text: priceMatch ? priceMatch[0].replace(/\s+/g, ' ').trim() : null,
      price_is_unverified_range: Boolean(priceMatch && /[-~]/.test(priceMatch[0])) || (!pdp && uniqueVariants.length > 1),
      variant_buttons: uniqueVariants,
      source_scope: 'public_listing_display',
    };
    capture.images = capture.retail_dom.image_url ? [capture.retail_dom.image_url] : [];
    if (!pdp) capture.status = 'product_skus_not_visible';
  } else if (task.kind === 'supplier_detail') {
    const inline = supplierModels();
    const visible = visibleSkuRows();
    const colorOrders = visibleColorOrders();
    capture.supplier_models = inline.records;
    capture.supplier_dom = {
      title: document.title.slice(0, 500),
      sku_rows: [...visible.rows, ...colorOrders.filter(row => row.sku_id)],
      unbound_order_rows: colorOrders.filter(row => !row.sku_id),
    };
    capture.spec_sections = sections();
    capture.factory = factory();
    capture.factory_links = [...new Set([...document.querySelectorAll('a[href]')]
      .filter(link => /验厂报告|工厂档案|实力档案|公司档案/.test(text(link)))
      .map(link => public1688Page(link.href)).filter(Boolean))].slice(0, 2);
    const topText = text(document.querySelector('[class*="od-pc-offer-price"],[class*="step-price"],[class*="price-box"],main') || document.body).slice(0, 5000);
    const ladder = [];
    const seenTier = new Set();
    for (const node of document.querySelectorAll('[class*="price-item"],[class*="step-price-item"],[class*="price-column"],tr,div')) {
      const raw = node.textContent || '';
      if (raw.length > 512 || !/[¥￥]/.test(raw) || !/(?:起批|及以上|[≥>=])/.test(raw)) continue;
      const t = text(node).replace(/\s+/g, ' ');
      if (t.length > 120) continue;
      const pm = t.match(/[¥￥]\s*(\d+(?:\.\d{1,2})?)/);
      const qm = t.match(/(?:[≥>=]+\s*(\d+)|(\d+)\s*(?:-\s*\d+\s*)?[个件套包双只把片盒副条]\s*起批|(\d+)\s*[个件套包双只把片盒副条]及以上)/);
      const qty = Number(qm?.[1] || qm?.[2] || qm?.[3] || 0);
      if (pm && qty > 0 && Number(pm[1]) > 0) {
        const key = qty + ':' + pm[1];
        if (!seenTier.has(key)) { seenTier.add(key); ladder.push({min_qty: qty, price_cny: pm[1]}); }
      }
      if (ladder.length >= 8) break;
    }
    const moqMatch = topText.match(/(\d+)\s*([个件套包双只把片盒副条])\s*起批/);
    const topPriceMatch = topText.match(/[¥￥]\s*(\d+(?:\.\d{1,2})?)/);
    const specCombined = capture.spec_sections.map(s => s.text).join('\n');
    const kgMatch = specCombined.match(/(?:单件重量|跨境包裹重量|单位重量|毛重|重量)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*kg/i);
    const gMatch = specCombined.match(/(?:单件重量|跨境包裹重量|单位重量|毛重|净重|重量)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*(?:g|克)\b/i);
    const dimMatch = specCombined.match(/(\d+(?:\.\d+)?)\s*(?:cm)?\s*[*xX×]\s*(\d+(?:\.\d+)?)\s*(?:cm)?\s*[*xX×]\s*(\d+(?:\.\d+)?)\s*cm/i);
    capture.supplier_overview = {
      headline_price_cny: topPriceMatch ? topPriceMatch[1] : null,
      moq_pieces: moqMatch ? Number(moqMatch[1]) : (ladder[0]?.min_qty || null),
      moq_unit: moqMatch ? moqMatch[2] : null,
      ladder_prices: ladder.sort((a, b) => a.min_qty - b.min_qty),
      supports_dropship: /一件代发|代发包邮|分销代发/.test(topText),
      packed_weight_g: kgMatch ? Math.round(Number(kgMatch[1]) * 1000) : (gMatch ? Math.round(Number(gMatch[1])) : null),
      dimensions_cm: dimMatch ? [Number(dimMatch[1]), Number(dimMatch[2]), Number(dimMatch[3])] : null,
    };
    capture.supplier_diagnostics = {
      inline_snapshot_status: inline.status, inline_model_count: inline.records.length, visible_sku_count: capture.supplier_dom.sku_rows.length,
      visible_color_order_count: colorOrders.length, ladder_tier_count: ladder.length,
      inline_rows_truncated: Boolean(inline.truncated), visible_rows_truncated: visible.truncated,
    };
  } else if (task.kind === 'factory') {
    capture.factory = factoryReport(task);
  } else {
    capture.status = 'manual_browser_kind_unsupported';
  }
  return capture;
}

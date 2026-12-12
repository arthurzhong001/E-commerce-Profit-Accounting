'use strict';

(function exposeDiscoveryExtract(global) {
  const SHOPEE_PDP_RE = /(?:^|\/)(?:[^/?#]*-i\.\d+\.\d+|product\/\d+\/\d+)(?:[/?#]|$)/i;

  function detectDiscoverySource(rawUrl) {
    try {
      const u = new URL(rawUrl);
      if (u.protocol !== 'https:' || u.username || u.password || u.port) return null;
      const host = u.hostname.toLowerCase();
      if (host === 'shopee.com.my' || host === 'www.shopee.com.my' || host === 'm.shopee.com.my') {
        return {source_type: 'shopee_my_list', currency: 'MYR', site: 'shopee_my'};
      }
      if (host === 'shopee.sg' || host === 'www.shopee.sg' || host === 'm.shopee.sg') {
        return {source_type: 'shopee_sg_list', currency: 'SGD', site: 'shopee_sg'};
      }
      if (host === 'tiktok.com' || host === 'www.tiktok.com' || host === 'm.tiktok.com') {
        let pathQuery = u.pathname + u.search;
        try { pathQuery = decodeURIComponent(pathQuery); } catch {}
        const isSg = /(?:\bsingapore\b|#?tiktoksg|\bsg\b)/i.test(pathQuery);
        return isSg
          ? {source_type: 'tiktok_sg_video', currency: 'SGD', site: 'tiktok'}
          : {source_type: 'tiktok_my_video', currency: 'MYR', site: 'tiktok'};
      }
      return null;
    } catch {
      return null;
    }
  }

  const VOUCHER_RE = /(?:off|voucher|rebate|cashback|coin|min\.?\s*spend|baucar|diskaun|save|jimat|potongan|shipping|penghantaran|spaylater|ansuran|installment|\/bln|\/month|分期|优惠|满减)/i;
  const BADGE_ALT_RE = /^(?:preferred\+?|mall|shopee|flag|icon|logo|free shipping|cod)$/i;

  function findFirstRealPrice(raw, regex, currency) {
    let m;
    while ((m = regex.exec(raw)) !== null) {
      const start = Math.max(0, m.index - 22);
      const end = Math.min(raw.length, m.index + m[0].length + 22);
      const ctx = raw.slice(start, end);
      if (VOUCHER_RE.test(ctx)) continue;
      const n = Number(m[1].replace(/,/g, ''));
      if (Number.isFinite(n) && n > 0) return {price: n, currency};
    }
    return null;
  }

  function parsePrice(text, defaultCurrency) {
    const raw = String(text || '');
    const sg = findFirstRealPrice(raw, /S\$\s*([\d,]+(?:\.\d{1,2})?)/gi, 'SGD');
    if (sg) return sg;
    const my = findFirstRealPrice(raw, /RM\s*([\d,]+(?:\.\d{1,2})?)/gi, 'MYR');
    if (my) return my;
    return {price: null, currency: defaultCurrency || null};
  }

  function parseSalesHint(text, cardEl) {
    const m = String(text || '').match(
      /(?:^|\s)((?:每月售出|已售(?:出)?|月销)\s*[\d.,]+\s*[万千kKmM]?\+?件?|[\d.,]+\s*(?:rb|k|m|万)?\+?\s*(?:sold|terjual|views?|likes?)(?:\/month)?)/i,
    );
    if (m) return m[1].replace(/\s+/g, ' ').trim();
    const viewEl = cardEl?.querySelector?.('[data-e2e="video-views"], [data-e2e="like-count"]');
    const rawCount = textOf(viewEl);
    if (rawCount && /^[\d.,]+\s*[kKmM万]?$/.test(rawCount)) {
      const label = viewEl?.getAttribute?.('data-e2e') === 'like-count' ? 'likes' : 'views';
      return `${rawCount} ${label}`;
    }
    return null;
  }

  function pickCardImage(card, pageUrl, skipAvatar) {
    const imgs = Array.from(card?.querySelectorAll?.('img') || []);
    for (const im of imgs) {
      const alt = String(im?.getAttribute?.('alt') || '').trim();
      const cls = String(im?.getAttribute?.('class') || '').toLowerCase();
      const src = im?.getAttribute?.('data-src') || im?.getAttribute?.('src') || im?.src || '';
      if (!src || src.startsWith('data:')) continue;
      if (BADGE_ALT_RE.test(alt)) continue;
      if (skipAvatar && (cls.includes('avatar') || /avatar/i.test(alt) || /avatar/i.test(src))) continue;
      return absUrl(src, pageUrl);
    }
    const fallback = card?.querySelector?.('img[src]');
    const fbSrc = fallback?.getAttribute?.('src') || fallback?.src || '';
    if (fbSrc && !fbSrc.startsWith('data:')) return absUrl(fbSrc, pageUrl);
    const srcEl = card?.querySelector?.('picture source[srcset], source[srcset]');
    const srcset = String(srcEl?.getAttribute?.('srcset') || '').trim();
    const firstSrc = srcset ? srcset.split(',')[0].trim().split(/\s+/)[0] : '';
    return firstSrc && !firstSrc.startsWith('data:') ? absUrl(firstSrc, pageUrl) : null;
  }

  function cleanTikTokTitle(raw) {
    return String(raw || '')
      .replace(/^.+?\s+使用\s+.+?\s+的\s+.+?\s+创作的\s*/, '')
      .replace(/^.+?\s+created\s+by\s+.+?\s+with\s+.+?['’]s\s+original\s+sound\s*/i, '')
      .replace(/\s+/g, ' ')
      .trim();
  }

  function absUrl(href, baseUrl) {
    if (!href) return null;
    try { return new URL(href, baseUrl).href; } catch { return null; }
  }

  function textOf(el) {
    const raw = (typeof el?.innerText === 'string' && el.innerText.trim()) ? el.innerText : el?.textContent;
    return String(raw || '').replace(/\s+/g, ' ').trim();
  }

  function extractSearchKeyword(rawUrl) {
    try {
      const u = new URL(rawUrl);
      const kw = u.searchParams.get('keyword') || u.searchParams.get('q') || u.searchParams.get('k');
      if (kw && kw.trim()) return kw.replace(/\s+/g, ' ').trim().toLowerCase().slice(0, 120);
      const mTag = u.pathname.match(/\/tag\/([^/?#]+)/i);
      if (mTag) return decodeURIComponent(mTag[1]).replace(/\s+/g, ' ').trim().toLowerCase().slice(0, 120);
    } catch {}
    return null;
  }

  function extractDiscoveryList(doc, pageUrl, maxItems = 30) {
    const src = detectDiscoverySource(pageUrl);
    if (!src) throw new Error('当前页面不在发现抓取白名单内（仅支持 Shopee MY/SG 与 TikTok 网页版）。');
    const items = [];
    const seen = new Set();

    if (src.site.startsWith('shopee')) {
      const emptyEl = doc.querySelector?.('.shopee-search-empty-result-section, [class*="empty-result"]');
      const bodyText = textOf(doc.body).slice(0, 2500);
      if (
        emptyEl ||
        /(?:no\s+results?\s+found|try\s+different\s+or\s+more\s+general\s+keywords|未找到相关商品|找不到任何商品|tiada\s+keputusan)/i.test(bodyText)
      ) {
        throw new Error('当前搜索词在 Shopee 无精准结果，已自动拦截下方「猜你喜欢」推荐卡片，避免脏数据污染。');
      }
      let nodes = Array.from(doc.querySelectorAll('li.shopee-search-item-result__item, [data-sqe="item"]') || []);
      if (!nodes.length) {
        nodes = Array.from(doc.querySelectorAll('a[href*="-i."], a[href*="/product/"]') || []);
      }
      for (const node of nodes) {
        if (items.length >= maxItems) break;
        const isAnchor = node.tagName === 'A';
        const card = isAnchor
          ? (node.closest?.('li, [data-sqe="item"], [class*="item"], [class*="card"]') || node.parentElement || node)
          : node;
        const linkEl = isAnchor
          ? node
          : (card.querySelector?.('a[href*="-i."], a[href*="/product/"]') || card.querySelector?.('a[href]'));
        const sourceUrl = absUrl(linkEl?.getAttribute?.('href') || linkEl?.href, pageUrl);
        if (!sourceUrl || !SHOPEE_PDP_RE.test(sourceUrl) || seen.has(sourceUrl)) continue;
        const fullText = textOf(card);
        const titleEl = card.querySelector?.('[data-sqe="name"], .line-clamp-2, [class*="line-clamp"]');
        let bestAlt = '';
        for (const im of Array.from(card.querySelectorAll?.('img[alt]') || [])) {
          const alt = String(im?.getAttribute?.('alt') || '').replace(/\s+/g, ' ').trim();
          if (alt.length >= 6 && !BADGE_ALT_RE.test(alt) && alt.length > bestAlt.length) bestAlt = alt;
        }
        const title = (textOf(titleEl) || bestAlt || fullText).slice(0, 220);
        if (!title) continue;
        const priceEl = card.querySelector?.('[data-sqe="price"], .price');
        const priceText = textOf(priceEl);
        let nonStrikeText = fullText;
        for (const st of Array.from(card.querySelectorAll?.('del, s, [class*="line-through"], [class*="original"]') || [])) {
          const stText = textOf(st);
          if (stText) nonStrikeText = nonStrikeText.replace(stText, ' ');
        }
        const priceInfo = (priceText && parsePrice(priceText, src.currency).price !== null)
          ? parsePrice(priceText, src.currency)
          : parsePrice(nonStrikeText, src.currency);
        const nonTitleText = fullText.replace(title, ' ');
        const overseasHint = /(?:海外|中国大陆|中国台湾|韩国|日本|印尼|泰国|越南|\b(?:overseas|mainland\s*china|china|korea|japan|indonesia|thailand|vietnam)\b)/i.test(nonTitleText);
        const localHint = /(?:\b(?:local|malaysia|selangor|kuala\s*lumpur|singapore|penang|pulau\s*pinang|johor|perak|melaka|kedah|sabah|sarawak|negeri\s*sembilan|pahang|terengganu|kelantan|putrajaya|labuan|perlis|penghantaran\s*tempatan|stok\s*sedia)\b|本地|马来西亚|雪兰莪|吉隆坡|槟城|柔佛|霹雳|马六甲|吉打|沙巴|砂拉越|森美兰|彭亨|登嘉楼|吉兰丹|布城|新加坡|现货)/i.test(nonTitleText);
        seen.add(sourceUrl);
        items.push({
          source_type: src.source_type,
          source_url: sourceUrl,
          title,
          thumbnail_url: pickCardImage(card, pageUrl, false),
          observed_price_local: priceInfo.price,
          observed_currency: priceInfo.currency,
          observed_sales_hint: parseSalesHint(fullText, card),
          is_local_seller_hint: overseasHint ? 0 : (localHint ? 1 : 0),
        });
      }
    } else {
      const nodes = Array.from(doc.querySelectorAll('[data-e2e="search_top-item"], [data-e2e="search_video-item"], [data-e2e="challenge-item"], [data-e2e="explore-item"], a[href*="/video/"]') || []);
      for (const node of nodes) {
        if (items.length >= maxItems) break;
        const linkEl = node.tagName === 'A' ? node : node.querySelector?.('a[href*="/video/"]');
        const sourceUrl = absUrl(linkEl?.getAttribute?.('href') || linkEl?.href, pageUrl);
        if (!sourceUrl || !sourceUrl.includes('/video/') || seen.has(sourceUrl)) continue;
        const card = node.tagName === 'A'
          ? (node.closest?.('[data-e2e*="item"], article, li') || node.parentElement || node)
          : node;
        const fullText = textOf(card);
        const capEl = card.querySelector?.('[data-e2e="search-card-video-caption"], [data-e2e="search-card-desc"]');
        const thumb = pickCardImage(card, pageUrl, true);
        const imgEl = card.querySelector?.('img[alt]');
        const rawTitle = textOf(capEl) || imgEl?.getAttribute?.('alt') || fullText || sourceUrl;
        const title = (cleanTikTokTitle(rawTitle) || rawTitle).slice(0, 220);
        if (!title) continue;
        const priceInfo = parsePrice(fullText, src.currency);
        seen.add(sourceUrl);
        items.push({
          source_type: src.source_type,
          source_url: sourceUrl,
          title,
          thumbnail_url: thumb,
          observed_price_local: priceInfo.price,
          observed_currency: priceInfo.currency,
          observed_sales_hint: parseSalesHint(fullText, card),
          is_local_seller_hint: null,
        });
      }
    }
    return {source_type: src.source_type, page_url: pageUrl, search_keyword: extractSearchKeyword(pageUrl), items};
  }

  function extractDiscoveryReviews(doc, pageUrl) {
    const src = detectDiscoverySource(pageUrl);
    if (!src || !src.site.startsWith('shopee') || !SHOPEE_PDP_RE.test(pageUrl)) {
      return {error: '请先打开具体 Shopee MY/SG 商品详情页（URL 含 -i.<shop>.<item> 或 /product/<shop>/<item>）再抓取差评。'};
    }
    const titleEl = doc.querySelector?.('h1, [data-sqe="name"], title');
    const title = (textOf(titleEl) || String(doc.title || '')).replace(/\s*\|\s*Shopee.*$/i, '').trim().slice(0, 220);
    const scopedPriceEl = doc.querySelector?.('[data-sqe="price"], .pqTWkA, .G27FPf');
    const priceInfo = scopedPriceEl ? parsePrice(textOf(scopedPriceEl), src.currency) : {price: null, currency: src.currency};

    const activeTabEl = doc.querySelector?.('.product-rating-overview__filter--active, [class*="rating-overview__filter--active"], [class*="filter--active"][role="button"]');
    const activeTabText = textOf(activeTabEl);
    const activeTabMatch = activeTabText.match(/([1-3])\s*(?:star|bintang|[颗顆]?星)/i);
    const activeTabStar = activeTabMatch ? Number(activeTabMatch[1]) : 0;

    let revNodes = Array.from(doc.querySelectorAll('.shopee-product-rating, [data-cmid], [data-testid="review-item"], .product-rating-overview__review') || []);
    if (!revNodes.length) {
      revNodes = Array.from(doc.querySelectorAll('.shopee-product-comment-list > div') || []);
    }
    const reviews = [];
    for (const rn of revNodes) {
      const starsAttr = rn.getAttribute?.('data-star-rating');
      let star = activeTabStar >= 1 && activeTabStar <= 3 ? activeTabStar : 0;
      if (!star && starsAttr) {
        star = Number(starsAttr);
      }
      if (!star) {
        const activeStars = (rn.querySelectorAll?.('.icon-rating-solid--active, [class*="rating-solid--active"]') || []).length;
        star = activeStars > 0
          ? activeStars
          : (rn.querySelectorAll?.('.icon-rating-solid, svg[class*="rating-solid"], [data-star="filled"]') || []).length;
      }
      if (star < 1 || star > 3) continue;
      const dateEl = rn.querySelector?.('.shopee-product-rating__time, [data-testid="review-date"], time');
      const rawInner = typeof rn.innerText === 'string' && rn.innerText.trim() ? rn.innerText : '';
      const fullCardText = rawInner || textOf(rn);
      const dateMatch = fullCardText.match(/\b(20\d{2}-\d{2}-\d{2}(?:\s+\d{2}:\d{2})?)\b/);
      const reviewDate = textOf(dateEl) || (dateMatch ? dateMatch[1] : null);

      const contentEl = rn.querySelector?.('.shopee-product-rating__content, [data-testid="review-text"], .review-content');
      let reviewText = textOf(contentEl);
      if (!reviewText) {
        if (rawInner && rawInner.includes('\n')) {
          const lines = rawInner.split(/\r?\n/).map(l => l.trim()).filter(Boolean);
          let startIdx = 0;
          for (let i = 0; i < lines.length; i++) {
            if (/\b20\d{2}-\d{2}-\d{2}\b/.test(lines[i]) || /(?:规格|Variation|Variasi)\s*[:：]/i.test(lines[i])) {
              startIdx = i + 1;
            }
          }
          const kept = [];
          for (let i = startIdx; i < lines.length; i++) {
            const line = lines[i];
            if (/^(?:卖家回复|賣家回覆|Seller'?s?\s+Response|Respons\s+Penjual)/i.test(line)) break;
            if (/^(?:有帮助？?|有用|Helpful\??|匿名检举评论|检举评论|檢舉評論|Report\s+Abuse|此评论是自动翻译的[。.]?|This\s+review\s+has\s+been\s+automatically\s+translated\.?|\d{1,2}:\d{2}|\d+)$/i.test(line)) continue;
            kept.push(line);
          }
          reviewText = kept.join(' ').replace(/\s+/g, ' ').trim();
        } else {
          let fallback = textOf(rn);
          for (const metaSel of ['.shopee-product-rating__author-name', '.shopee-product-rating__time', '[data-testid="review-date"]', 'time', '.shopee-product-rating__variation', '[class*="seller-response"]']) {
            const mEl = rn.querySelector?.(metaSel);
            const mTxt = textOf(mEl);
            if (mTxt) fallback = fallback.replace(mTxt, ' ');
          }
          fallback = fallback
            .replace(/(?:此评论是自动翻译的[。.]?|This\s+review\s+has\s+been\s+automatically\s+translated\.?|有帮助？?|匿名检举评论|检举评论|Helpful\??|Report\s+Abuse)/gi, ' ')
            .replace(/\s+/g, ' ')
            .trim();
          reviewText = fallback;
        }
      }
      if (!reviewText || reviewText.length < 4) continue;
      reviews.push({
        star_rating: star,
        review_text: reviewText.slice(0, 1500),
        review_date: reviewDate,
        review_lang: null,
      });
    }
    if (!reviews.length) {
      const diag = `（页面检测到评价节点 ${revNodes.length} 条，当前选中标签「${activeTabText || '未识别'}」）`;
      return {error: `当前商品页未提取到 1–3 星差评，请先切换至 1–3 星筛选标签并滚动加载评价区后再试${diag}。`};
    }
    const allVisibleDates = [];
    for (const rn of revNodes) {
      const rawTxt = (typeof rn.innerText === 'string' && rn.innerText) || textOf(rn);
      const dm = rawTxt.match(/\b(20\d{2}-\d{2}-\d{2})\b/);
      if (dm) allVisibleDates.push(dm[1]);
    }
    const latestReviewDate = allVisibleDates.length ? allVisibleDates.slice().sort().pop() : null;
    const cutoffMs = Date.now() - 30 * 86400 * 1000;
    const recent30d = allVisibleDates.length
      ? allVisibleDates.filter(d => Date.parse(`${d}T00:00:00Z`) >= cutoffMs).length
      : null;

    return {
      source_type: src.source_type,
      page_url: pageUrl,
      product: {
        source_type: src.source_type,
        source_url: pageUrl,
        title,
        thumbnail_url: null,
        observed_price_local: priceInfo.price,
        observed_currency: priceInfo.currency,
        observed_sales_hint: null,
        recent_30d_reviews: recent30d,
        latest_review_date: latestReviewDate,
      },
      reviews,
    };
  }

  const api = {detectDiscoverySource, extractDiscoveryList, extractDiscoveryReviews};
  if (typeof module === 'object' && module.exports) module.exports = api;
  else global.DiscoveryExtract = api;
})(globalThis);

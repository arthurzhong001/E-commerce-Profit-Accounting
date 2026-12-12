'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const extract = require('../content_discovery.js');
const clientApi = require('../workbench-client.js');

function makeNode({tagName = 'DIV', text = '', attrs = {}, children = {}} = {}) {
  return {
    tagName,
    textContent: text,
    href: attrs.href,
    src: attrs.src,
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null;
    },
    querySelector(sel) {
      for (const part of sel.split(',').map(s => s.trim())) {
        if (children[part]) return Array.isArray(children[part]) ? children[part][0] : children[part];
      }
      return null;
    },
    querySelectorAll(sel) {
      for (const part of sel.split(',').map(s => s.trim())) {
        if (children[part]) return Array.isArray(children[part]) ? children[part] : [children[part]];
      }
      return [];
    },
  };
}

test('extractDiscoveryList parses Shopee MY/SG search cards and TikTok tag cards', () => {
  const myCard = makeNode({
    text: 'Silicone Window Groove Brush RM36.50 1.2k sold Selangor Local',
    children: {
      'a[href]': makeNode({tagName: 'A', attrs: {href: '/Brush-i.101.202'}}),
      '[data-sqe="name"]': makeNode({text: 'Silicone Window Groove Brush'}),
      'img[src]': makeNode({tagName: 'IMG', attrs: {src: 'https://cf.shopee.com.my/img1.jpg'}}),
    },
  });
  const myDoc = makeNode({children: {'li.shopee-search-item-result__item': [myCard]}});
  const myRes = extract.extractDiscoveryList(myDoc, 'https://shopee.com.my/search?keyword=brush');
  assert.equal(myRes.source_type, 'shopee_my_list');
  assert.equal(myRes.items.length, 1);
  assert.equal(myRes.items[0].observed_price_local, 36.5);
  assert.equal(myRes.items[0].observed_currency, 'MYR');
  assert.equal(myRes.items[0].observed_sales_hint, '1.2k sold');
  assert.equal(myRes.items[0].is_local_seller_hint, 1);

  const sgCard = makeNode({
    text: 'Reusable Pet Hair Roller S$19.90 450 sold',
    children: {
      'a[href]': makeNode({tagName: 'A', attrs: {href: '/Roller-i.303.404'}}),
      '[data-sqe="name"]': makeNode({text: 'Reusable Pet Hair Roller'}),
      'img[src]': makeNode({tagName: 'IMG', attrs: {src: 'https://cf.shopee.sg/img2.jpg'}}),
    },
  });
  const sgDoc = makeNode({children: {'li.shopee-search-item-result__item': [sgCard]}});
  const sgRes = extract.extractDiscoveryList(sgDoc, 'https://shopee.sg/search?keyword=pet');
  assert.equal(sgRes.items[0].observed_currency, 'SGD');
  assert.equal(sgRes.items[0].observed_price_local, 19.9);

  const ttCard = makeNode({
    text: '#racuntiktok window brush hack 250k views',
    children: {
      'a[href*="/video/"]': makeNode({tagName: 'A', attrs: {href: '/@demo/video/7123456789'}}),
      'img[src]': makeNode({tagName: 'IMG', attrs: {src: 'https://p16.tiktokcdn.com/v1.jpg', alt: 'Window Brush Hack'}}),
    },
  });
  const ttDoc = makeNode({children: {'[data-e2e="search_top-item"]': [ttCard]}});
  const ttRes = extract.extractDiscoveryList(ttDoc, 'https://www.tiktok.com/search?q=racuntiktok');
  assert.equal(ttRes.source_type, 'tiktok_my_video');
  assert.equal(ttRes.items.length, 1);
  assert.equal(ttRes.items[0].source_url, 'https://www.tiktok.com/@demo/video/7123456789');
  assert.equal(ttRes.items[0].observed_sales_hint, '250k views');
});

test('extractDiscoveryReviews captures only 1-3 star reviews on Shopee PDP', () => {
  const rev2 = makeNode({
    attrs: {'data-star-rating': '2'},
    children: {
      '.shopee-product-rating__content': makeNode({text: 'Handle snaps easily when scrubbing'}),
      '.shopee-product-rating__time': makeNode({text: '2026-12-01'}),
    },
  });
  const rev5 = makeNode({
    attrs: {'data-star-rating': '5'},
    children: {'.shopee-product-rating__content': makeNode({text: 'Love it very much'})},
  });
  const doc = makeNode({
    children: {
      h1: makeNode({text: 'Gap Cleaning Brush Set'}),
      '[data-sqe="price"]': makeNode({text: 'RM32.00'}),
      '.shopee-product-rating': [rev2, rev5],
    },
  });
  doc.body = makeNode({text: 'SPayLater RM2.50/bln Gap Cleaning Brush Set RM32.00 500 sold'});
  const out = extract.extractDiscoveryReviews(doc, 'https://shopee.com.my/Brush-i.101.202');
  assert.equal(out.product.title, 'Gap Cleaning Brush Set');
  assert.equal(out.product.observed_price_local, 32);
  assert.equal(out.product.thumbnail_url, null);
  assert.equal(out.reviews.length, 1);
  assert.equal(out.reviews[0].star_rating, 2);
});

test('worker permittedDiscovery isolates TikTok web allowlist from legacy permitted()', () => {
  const workerSrc = fs.readFileSync(path.join(__dirname, '..', 'worker.js'), 'utf8');
  const ctx = {
    URL,
    importScripts() {},
    chrome: {
      runtime: {id: 'ext', getURL: p => `chrome-extension://ext/${p}`, onMessage: {addListener() {}}},
      storage: {local: {}},
      tabs: {},
      scripting: {},
    },
    fetch: async () => { throw new Error('no network'); },
  };
  vm.runInNewContext(workerSrc, ctx);
  assert.equal(ctx.permittedDiscovery('https://www.tiktok.com/tag/racuntiktok'), true);
  assert.equal(ctx.permittedDiscovery('https://shopee.com.my/search?keyword=cat'), true);
  assert.equal(ctx.permittedDiscovery('https://example.com/foo'), false);
  // Original permitted() must still reject non-/shop/ TikTok pages
  assert.equal(ctx.permitted('https://www.tiktok.com/tag/racuntiktok'), false);
});

test('WorkbenchClient.ingestDiscovery posts with Bearer auth and redacts token on error', async () => {
  const token = 'A'.repeat(43);
  let capturedReq = null;
  const client = clientApi.createWorkbenchClient({port: 8765, token}, async (url, opts) => {
    capturedReq = {url, opts};
    return {ok: true, status: 200, async json() { return {ok: true, inserted: 2, deduped: 1}; }};
  });
  const res = await client.ingestDiscovery({mode: 'list', category_bucket: 'home_cleaning', items: []});
  assert.equal(capturedReq.url, 'http://127.0.0.1:8765/api/discovery/ingest');
  assert.equal(capturedReq.opts.headers.Authorization, `Bearer ${token}`);
  assert.equal(res.inserted, 2);

  const errClient = clientApi.createWorkbenchClient({port: 8765, token}, async () => ({
    ok: false, status: 400, async json() { return {error: `bad token ${token}`}; },
  }));
  await assert.rejects(() => errClient.ingestDiscovery({mode: 'bad'}), err => !err.message.includes(token));
});

test('real-DOM edge cases: voucher price skip, badge alt skip, active star tab fallback, TikTok parent caption', () => {
  // 1. Shopee card with RM5 OFF Voucher + Preferred badge img before product title
  const card = makeNode({
    text: 'RM5 OFF Voucher Min. Spend RM20 Silicone Sink Splash Guard RM38.90 800 sold',
    children: {
      'a[href]': makeNode({tagName: 'A', attrs: {href: '/Splash-i.11.22'}}),
      'img[alt]': [
        makeNode({tagName: 'IMG', attrs: {alt: 'Preferred'}}),
        makeNode({tagName: 'IMG', attrs: {alt: 'Silicone Sink Splash Guard Kitchen Mat'}}),
      ],
      'img[src]': makeNode({tagName: 'IMG', attrs: {src: 'https://cf.shopee.com.my/s.jpg'}}),
    },
  });
  const doc1 = makeNode({children: {'li.shopee-search-item-result__item': [card]}});
  const r1 = extract.extractDiscoveryList(doc1, 'https://shopee.com.my/search?keyword=sink');
  assert.equal(r1.items[0].observed_price_local, 38.9);
  assert.equal(r1.items[0].title, 'Silicone Sink Splash Guard Kitchen Mat');

  // 2. Shopee PDP active "2 Star" filter tab fallback when star SVG classes are obfuscated
  const rev = makeNode({
    children: {'.shopee-product-rating__content': makeNode({text: 'Suction cups keep slipping off'})},
  });
  const doc2 = makeNode({
    children: {
      h1: makeNode({text: 'Silicone Sink Splash Guard'}),
      '.product-rating-overview__filter--active': makeNode({text: '2 Star (14)'}),
      '[data-cmid]': [rev],
    },
  });
  doc2.body = makeNode({text: 'Silicone Sink Splash Guard RM38.90'});
  const r2 = extract.extractDiscoveryReviews(doc2, 'https://shopee.com.my/Splash-i.11.22');
  assert.equal(r2.reviews.length, 1);
  assert.equal(r2.reviews[0].star_rating, 2);

  // 3. TikTok bare link climbs to parent card for sibling caption
  const link = makeNode({tagName: 'A', text: '180K views', attrs: {href: '/@cat/video/998877'}});
  const parentCard = makeNode({
    text: '180K views Amazing cat hair remover brush #racuntiktok',
    children: {'[data-e2e="search-card-desc"]': makeNode({text: 'Amazing cat hair remover brush #racuntiktok'})},
  });
  link.parentElement = parentCard;
  const doc3 = makeNode({children: {'a[href*="/video/"]': [link]}});
  const r3 = extract.extractDiscoveryList(doc3, 'https://www.tiktok.com/search?q=singapore+pet');
  assert.equal(r3.source_type, 'tiktok_sg_video');
  assert.equal(r3.items[0].title, 'Amazing cat hair remover brush #racuntiktok');
});

test('P0/P1 regressions: TikTok link order & no bare-decimal price, Shopee fallback container, MY/CN sales, PDP/0-review guard', () => {
  // 1. TikTok card with /@handle link before /video/ and decimal "Part 2.50" in caption
  const ttCard = makeNode({
    text: 'Part 2.50 kitchen hack 11.11 sale',
    children: {
      'a[href]': makeNode({tagName: 'A', attrs: {href: '/@creator'}}),
      'a[href*="/video/"]': makeNode({tagName: 'A', attrs: {href: '/@creator/video/778899'}}),
      '[data-e2e="video-views"]': makeNode({text: '250.3K', attrs: {'data-e2e': 'video-views'}}),
    },
  });
  const ttDoc = makeNode({children: {'[data-e2e="search_video-item"]': [ttCard]}});
  const ttOut = extract.extractDiscoveryList(ttDoc, 'https://tiktok.com/tag/tiktoksg');
  assert.equal(ttOut.source_type, 'tiktok_sg_video');
  assert.equal(ttOut.items.length, 1);
  assert.equal(ttOut.items[0].source_url, 'https://tiktok.com/@creator/video/778899');
  assert.equal(ttOut.items[0].observed_price_local, null);
  assert.equal(ttOut.items[0].observed_sales_hint, '250.3K views');

  // 2. Shopee fallback <a> climbs to parent card, parses Malay "10rb+ terjual", skips title "Malaysia" for localHint
  const shopeeAnchor = makeNode({tagName: 'A', text: 'Brush', attrs: {href: '/Malaysia-Style-Brush-i.55.66'}});
  const shopeeParent = makeNode({
    text: 'Malaysia Style Brush RM35.00 10rb+ terjual',
    children: {'[data-sqe="name"]': makeNode({text: 'Malaysia Style Brush'})},
  });
  shopeeAnchor.parentElement = shopeeParent;
  const shDoc = makeNode({children: {'a[href*="-i."]': [shopeeAnchor]}});
  const shOut = extract.extractDiscoveryList(shDoc, 'https://m.shopee.com.my/search?keyword=brush');
  assert.equal(shOut.items.length, 1);
  assert.equal(shOut.items[0].observed_price_local, 35);
  assert.equal(shOut.items[0].observed_sales_hint, '10rb+ terjual');
  assert.equal(shOut.items[0].is_local_seller_hint, 0);

  // 3. Shopee reviews reject non-PDP URL and 0-review PDP, and never fall back to whole-body price
  const searchDoc = makeNode({children: {}});
  const nonPdp = extract.extractDiscoveryReviews(searchDoc, 'https://shopee.com.my/search?keyword=brush');
  assert.ok(nonPdp.error);

  const emptyPdp = makeNode({children: {h1: makeNode({text: 'Some Brush'})}});
  emptyPdp.body = makeNode({text: 'Shipping RM4.90'});
  const zeroRev = extract.extractDiscoveryReviews(emptyPdp, 'https://shopee.com.my/Some-Brush-i.11.22');
  assert.ok(zeroRev.error);
  assert.match(zeroRev.error, /评价节点 0 条/);

  // 4. Chinese UI "2 颗星 (5)" active tab and .icon-rating-solid--active stars
  const cnRev = makeNode({
    children: {'.shopee-product-rating__content': makeNode({text: '吸盘不太牢，贴瓷砖会滑落'})},
  });
  const cnDoc = makeNode({
    children: {
      h1: makeNode({text: 'Silicone Splash Guard'}),
      '.product-rating-overview__filter--active': makeNode({text: '2 颗星 (5)'}),
      '.shopee-product-comment-list > div': [cnRev],
    },
  });
  const cnOut = extract.extractDiscoveryReviews(cnDoc, 'https://shopee.com.my/Guard-i.11.22');
  assert.equal(cnOut.reviews.length, 1);
  assert.equal(cnOut.reviews[0].star_rating, 2);

  const svgRev = makeNode({
    children: {
      '.icon-rating-solid--active': [makeNode(), makeNode()],
      '.icon-rating-solid': [makeNode(), makeNode(), makeNode(), makeNode(), makeNode()],
      '.shopee-product-rating__content': makeNode({text: 'Too short for double sink'}),
    },
  });
  const svgDoc = makeNode({
    children: {
      h1: makeNode({text: 'Silicone Splash Guard'}),
      '.shopee-product-rating': [svgRev],
    },
  });
  const svgOut = extract.extractDiscoveryReviews(svgDoc, 'https://shopee.com.my/Guard-i.11.22');
  assert.equal(svgOut.reviews.length, 1);
  assert.equal(svgOut.reviews[0].star_rating, 2);

  // 5. Real Shopee innerText review cleaning: skip no-comment rating, extract pure body + review_date
  const emptyRating = makeNode({});
  emptyRating.innerText = 'm*****m\n2026-07-31 23:49 | 规格: Grey,4in*24in/10*60cm\n0:12\n有帮助？\n匿名检举评论';
  const realRating = makeNode({});
  realRating.innerText = 'w*****l\n2026-04-28 08:45 | 规格: Transparent,4in*14in/10*35cm\nFunction: 35cm vs 50cm are not the same design.\n此评论是自动翻译的。\n有帮助？\n匿名检举评论';
  const liveRevDoc = makeNode({
    children: {
      h1: makeNode({text: 'Silicone Sink Splash Guard'}),
      '.product-rating-overview__filter--active': makeNode({text: '3 颗星 (6)'}),
      '.shopee-product-rating': [emptyRating, realRating],
    },
  });
  const liveRevOut = extract.extractDiscoveryReviews(liveRevDoc, 'https://shopee.com.my/Guard-i.182712235.43374494569');
  assert.equal(liveRevOut.reviews.length, 1);
  assert.equal(liveRevOut.reviews[0].review_date, '2026-04-28 08:45');
  assert.equal(liveRevOut.reviews[0].review_text, 'Function: 35cm vs 50cm are not the same design.');

  // 6. Real TikTok Chinese alt prefix stripping
  const ttAltCard = makeNode({
    text: '11.6K',
    children: {
      'a[href*="/video/"]': makeNode({tagName: 'A', attrs: {href: '/@gw/video/7691600980168756532'}}),
      'img[alt]': makeNode({tagName: 'IMG', attrs: {alt: 'GW Shark 使用 GW Shark 的 原声 - GW Shark 创作的 Satu rumah bersih dengan ni je!'}}),
      'source[srcset]': makeNode({tagName: 'SOURCE', attrs: {srcset: 'https://p19.tiktokcdn.com/cover.jpg 1x'}}),
    },
  });
  const ttAltDoc = makeNode({children: {'[data-e2e="search_top-item"]': [ttAltCard]}});
  const ttAltOut = extract.extractDiscoveryList(ttAltDoc, 'https://www.tiktok.com/search?q=racuntiktok+cleaning');
  assert.equal(ttAltOut.items[0].title, 'Satu rumah bersih dengan ni je!');
  assert.equal(ttAltOut.items[0].thumbnail_url, 'https://p19.tiktokcdn.com/cover.jpg');
});

test('extractDiscoveryList blocks Shopee 0-result recommendation fallback and parses CN/MY sales & origins', () => {
  const emptyDoc = makeNode({
    children: {
      '.shopee-search-empty-result-section': makeNode({text: 'No results found'}),
      'li.shopee-search-item-result__item': [
        makeNode({
          text: 'SKINTIFIC Sunscreen RM29.90 8k sold',
          children: {'a[href]': makeNode({tagName: 'A', attrs: {href: '/Skintific-i.1.2'}})},
        }),
      ],
    },
  });
  assert.throws(
    () => extract.extractDiscoveryList(emptyDoc, 'https://shopee.com.my/search?keyword=drain+hair+catcher'),
    /无精准结果/,
  );

  const cnMyCard = makeNode({
    text: 'Silicone Splash GuardRM29.904.9每月售出5千+件中国大陆',
    children: {
      'a[href]': makeNode({tagName: 'A', attrs: {href: '/Guard-i.11.22'}}),
      '[data-sqe="name"]': makeNode({text: 'Silicone Splash Guard'}),
    },
  });
  cnMyCard.innerText = 'Silicone Splash Guard\nRM 29.90\n4.9\n每月售出5千+件\n中国大陆';

  const penangCard = makeNode({
    text: 'Sink Mat RM32.00 每月售出15件 Pulau Pinang',
    children: {
      'a[href]': makeNode({tagName: 'A', attrs: {href: '/Mat-i.33.44'}}),
      '[data-sqe="name"]': makeNode({text: 'Sink Mat'}),
    },
  });
  const doc = makeNode({children: {'li.shopee-search-item-result__item': [cnMyCard, penangCard]}});
  const out = extract.extractDiscoveryList(doc, 'https://shopee.com.my/search?keyword=silicone+sink');
  assert.equal(out.items.length, 2);
  assert.equal(out.items[0].observed_sales_hint, '每月售出5千+件');
  assert.equal(out.items[0].is_local_seller_hint, 0);
  assert.equal(out.items[1].observed_sales_hint, '每月售出15件');
  assert.equal(out.items[1].is_local_seller_hint, 1);
});

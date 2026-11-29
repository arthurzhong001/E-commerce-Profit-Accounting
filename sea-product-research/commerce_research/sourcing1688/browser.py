"""Normal persistent Chrome and bounded read-only quantity previews. No private API replay."""
import json
import re
import time
from datetime import datetime, timezone
from decimal import Decimal
from html import unescape
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from ..browser_process import ensure_profile_owner
from ..recovery import CaptureFailure, FileLease
from ..pipeline import json_file
from .parser import decode_payload, number, offer_target, project_model, response_offer_id


DEFAULT_SELECTORS={
    'sku_rows':'.industry-pro-sku-selection tr[data-row-key]',
    'named_sku_rows':'.expand-view-list .expand-view-item',
    'sku_name':'.gyp-pro-table-title',
    'sku_price_stock':'.gyp-pro-table-price span',
    'quantity_input':'input[role="spinbutton"]',
    'delivery_region':'a.recieve-address',
}

# Only business fields are returned. Full page HTML, contacts and receiveAddress are not exported.
READ_DOM=r'''selectors => {
    const d=window.context?.result?.data || {};
    const body=document.body?.innerText || '';
    const nodes=[...document.querySelectorAll(selectors.sku_rows)];
    const packs=d.productPackInfo?.fields?.pieceWeightScale?.pieceWeightScaleInfo;
    return {
      title:d.productTitle?.fields?.subject || d.subject || document.querySelector('h1')?.innerText || document.title,
      supplier_name:d.tempModel?.companyName || null,
      shipping_origin_region:{province:d.freightInfo?.sendProvinceText || null,city:d.freightInfo?.sendCityText || null},
      package_info_raw:(Array.isArray(packs)?packs:[]).filter(p=>p&&typeof p==='object').slice(0,20000).map(p=>({
        sku_id:p.skuId==null?null:String(p.skuId),specification:p.sku1 || null,
        length:p.length??null,width:p.width??null,height:p.height??null,weight:p.weight??null,volume:p.volume??null
      })),
      mixed_batch_text:body.split('\n').filter(t=>t.includes('混批')).slice(0,6).map(t=>t.slice(0,150)).join('; '),
      visible_sku_count:nodes.length,
      sku_rows:nodes.slice(0,20000).map(row=>{
        const amounts=[...row.querySelectorAll(selectors.sku_price_stock)];
        return {sku_id:row.getAttribute('data-row-key'),name:row.querySelector(selectors.sku_name)?.textContent?.trim(),
                price_text:amounts[0]?.textContent?.trim(),stock_text:amounts[1]?.textContent?.trim()};
      }),
      inline_model:d.skuSelectorBizModel || null,
      inline_offer_id:d.offerId==null?null:String(d.offerId)
    };
}'''


def now():return datetime.now(timezone.utc).isoformat()


class BrowserCollector:
    def __init__(self, config):
        self.config=config
        self.profile=Path(config['profile_dir'])
        self.selectors={**DEFAULT_SELECTORS,**config.get('selectors',{})}
        self.context=self.driver=self.lease=None
        self.last_navigation_at=0

    def __enter__(self):
        from playwright.sync_api import sync_playwright
        self.lease=FileLease(self.profile.with_suffix('.lock'))
        self.lease.__enter__()
        try:
            ensure_profile_owner(self.profile)
            self.profile.mkdir(parents=True,exist_ok=True)
            self.driver=sync_playwright().start()
            options={'headless':self.config.get('headless',False),'locale':'zh-CN'}
            if self.config.get('executable_path'):options['executable_path']=self.config['executable_path']
            else:options['channel']=self.config.get('channel','chrome')
            self.context=self.driver.chromium.launch_persistent_context(str(self.profile),**options)
            return self
        except BaseException:
            self.__exit__(None,None,None)
            raise

    def __exit__(self,*args):
        try:
            if self.context:self.context.close()
        finally:
            try:
                if self.driver:self.driver.stop()
            finally:
                if self.lease:self.lease.__exit__(None,None,None)

    def prepare_session(self, url):
        page=self.context.new_page()
        page.goto(url,wait_until='domcontentloaded',timeout=self.config['timeout_ms'])
        input('请在此专用窗口手动完成登录/验证。完成后按 Enter 保存并关闭窗口：')
        self.check_page(page)

    def check_page(self, page):
        p=urlsplit(page.url)
        if p.hostname in ('login.1688.com','login.taobao.com'):
            raise CaptureFailure('login_required','page_check',pause_session=True)
        if re.search(r'_____tmd_____|/punish|/verify|/captcha',p.path,re.I):
            raise CaptureFailure('verification_required','page_check',pause_session=True)
        state=page.evaluate(r'''() => ({
          captcha:window._config_?.action==='captcha',
          text:(document.body?.innerText || '').slice(0,16000)
        })''')
        # Standalone page prompts; mentions buried in product descriptions do not trigger this check.
        text=state['text'].strip()
        if state['captcha'] or (len(text)<2500 and re.search(r'请拖动.*滑块|请完成.*验证|访问过于频繁|访问异常|安全验证|验证码',text)):
            raise CaptureFailure('verification_required','page_check',pause_session=True)
        if len(text)<2500 and re.search(r'请先登录|扫码登录|密码登录',text):
            raise CaptureFailure('login_required','page_check',pause_session=True)

    def wait_for_manual_verification(self,page,target):
        """Wait in this window; only the user can complete a real site challenge."""
        from playwright.sync_api import Error as PlaywrightError
        try:self.check_page(page);return False
        except CaptureFailure as exc:
            if not self.config.get('manual_verification') or exc.kind not in ('verification_required','login_required'):
                raise
        def status(value):
            record={'status':value,'offer_id':target['offer_id'],'url':target['url'],'at':now(),
                    'browser_mode':'playwright','instruction':'keep this collecting window open'}
            json_file(self.profile.parent/'manual-verification.json',record)
            print(json.dumps(record,ensure_ascii=False),flush=True)
        status('manual_verification_required_keep_window_open')
        deadline=time.monotonic()+600
        while time.monotonic()<deadline:
            try:
                page.wait_for_timeout(1000)
                self.check_page(page)
                identity,_=offer_target(page.url,self.config.get('allow_local_fixtures',False))
                if identity!=target['offer_id']:continue
            except CaptureFailure as exc:
                if exc.kind not in ('verification_required','login_required'):raise
                continue
            except ValueError:continue
            except PlaywrightError:
                if page.is_closed():
                    raise CaptureFailure('browser_window_closed','page_check',pause_session=True)
                continue  # User navigation can replace the page while its state is being read.
            status('verification_page_cleared_waiting_for_product_model')
            return True
        raise CaptureFailure('manual_verification_timeout','page_check',pause_session=True)

    def capture(self, target):
        page=self.context.new_page()
        models=[]
        notes=[]
        observation_limit=self.config['max_quantity_probes']
        response_count=0

        def receive(response):
            nonlocal response_count
            parsed=urlsplit(response.url)
            host=parsed.hostname or ''
            local=self.config.get('allow_local_fixtures') and host in ('127.0.0.1','localhost')
            if not local and not (host=='1688.com' or host.endswith('.1688.com')):return
            if 'queryofferskuselectormodel' not in parsed.path.lower():return
            if response_count>=50:return
            response_count+=1
            try:
                if response.status in (401,403,429):
                    notes.append({'kind':'api_http_access_error','http_status':response.status})
                    return
                declared=response.header_value('content-length')
                if declared and declared.isdigit() and int(declared)>6000000:
                    notes.append({'kind':'response_too_large'});return
                raw=response.body()
                if len(raw)>6000000:notes.append({'kind':'response_too_large'});return
                body=decode_payload(raw.decode('utf-8',errors='replace'))
                model=project_model(body)
                if model is None:return
                identity=response_offer_id(response.url,body)
                if identity!=target['offer_id']:
                    notes.append({'kind':'unbound_or_other_offer_model'});return
                models.append({'offer_id':identity,'identity_basis':'response_offer_id',
                               'source':urlunsplit((parsed.scheme,parsed.netloc,parsed.path,'','')),
                               'model':model})
            except Exception as exc:
                notes.append({'kind':'response_read_failed','error_type':type(exc).__name__})

        def load(reload=False):
            delay=self.config['min_interval_seconds']-(time.monotonic()-self.last_navigation_at)
            if delay>0:page.wait_for_timeout(delay*1000)
            self.last_navigation_at=time.monotonic()
            models.clear()
            response=page.reload(wait_until='domcontentloaded',timeout=self.config['timeout_ms']) if reload else page.goto(
                target['url'],wait_until='domcontentloaded',timeout=self.config['timeout_ms'])
            if response and response.status>=400:
                raise CaptureFailure('http_'+str(response.status),'navigation',pause_session=response.status in (401,403,429))
            if self.wait_for_manual_verification(page,target):
                notes.append({'kind':'manual_verification_in_same_window_used'})
            actual,_=offer_target(page.url,self.config.get('allow_local_fixtures',False))
            if actual!=target['offer_id']:raise CaptureFailure('product_redirect_mismatch','navigation')
            deadline=time.monotonic()+self.config['timeout_ms']/1000
            dom={}
            dom_seen_at=None
            while time.monotonic()<deadline:
                self.check_page(page)
                dom=page.evaluate(READ_DOM,self.selectors)
                inline=dom.pop('inline_model',None)
                inline_id=dom.pop('inline_offer_id',None)
                if inline and inline_id==target['offer_id']:
                    projected=project_model({'data':{'skuSelectorBizModel':inline}})
                    if projected:models.append({'offer_id':inline_id,'identity_basis':'inline_offer_id',
                                               'source':'window.context.result.data.skuSelectorBizModel','model':projected})
                if any(m['model'].get('skuInfoMap') for m in models):return dom
                if dom.get('sku_rows'):
                    if dom_seen_at is None:dom_seen_at=time.monotonic()
                    if time.monotonic()-dom_seen_at>=min(3,self.config['timeout_ms']/2000):return dom
                page.wait_for_timeout(200)
            return dom

        page.on('response',receive)
        try:
            # Check restriction/login before target parsing, including navigation redirects.
            try:dom=load()
            except ValueError:
                self.check_page(page)
                raise
            baseline_models=list(models)
            from .parser import normalize_capture
            initial={'offer_id':target['offer_id'],'models':baseline_models,'dom':dom}
            parsed=normalize_capture(initial,target)
            skus=parsed.get('skus',[])
            quotes=[]
            for sku in skus:
                for quantity in target['quantities']:
                    if len(quotes)>=observation_limit:
                        notes.append({'kind':'quantity_probe_limit_reached'});break
                    if sku.get('available_quantity') is not None and sku['available_quantity']<quantity:
                        quotes.append({'sku_id':sku['sku_id'],'quantity':quantity,'status':'insufficient_stock'});continue
                    sku_moq=sku.get('sku_minimum_quantity')
                    if sku_moq and quantity<sku_moq:
                        quotes.append({'sku_id':sku['sku_id'],'quantity':quantity,'status':'below_sku_moq'});continue
                    try:
                        if quotes:load(reload=True)
                        quotes.append(self.probe_quantity(page,sku['sku_id'],quantity,sku.get('specification')))
                    except CaptureFailure:raise
                    except Exception as exc:
                        self.check_page(page)
                        quotes.append({'sku_id':sku['sku_id'],'quantity':quantity,'status':'quantity_probe_failed',
                                       'error_type':type(exc).__name__})
                if len(quotes)>=observation_limit:break
            return {'schema_version':'1688-capture-v1','offer_id':target['offer_id'],'url':target['url'],
                    'captured_at':now(),'source':'owned_local_fixture_browser' if self.config.get('allow_local_fixtures') else 'normal_persistent_browser',
                    'fresh_capture':True,'market_capture':not self.config.get('allow_local_fixtures',False),
                    'authentication_context':self.config.get('authentication_context','not_verified'),
                    'expected_delivery_region':self.config.get('delivery_region'),
                    'models':baseline_models,'dom':dom,'quantity_observations':quotes,'diagnostics':notes}
        finally:
            page.remove_listener('response',receive)
            page.close()

    def probe_quantity(self, page, sku_id, quantity, specification=None):
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        rows=page.locator(self.selectors['sku_rows'])
        # Only numeric IDs are accepted before constructing this CSS attribute selector.
        if not sku_id.isdigit():raise ValueError('Non-numeric SKU ID')
        row=page.locator(self.selectors['sku_rows']+'[data-row-key="'+sku_id+'"]')
        result={'sku_id':sku_id,'quantity':quantity,'binding_verified':False,'destination_verified':False}
        row_binding='visible_sku_id'
        named_rows=page.locator(self.selectors['named_sku_rows']).filter(visible=True)
        if row.count()==0 and named_rows.count()==0:
            try:
                row.or_(named_rows).first.wait_for(state='visible',timeout=min(7000,self.config['quote_timeout_ms']))
            except PlaywrightTimeout:
                self.check_page(page)
        if row.count()==0 and isinstance(specification,str) and specification.strip():
            # The compact layout exposes a variant label but no SKU ID in the DOM.
            # Bind only when its complete label matches a single row.
            label=unescape(specification).strip()
            matches=named_rows.filter(has=page.get_by_text(label,exact=True))
            if matches.count()==1:
                rows=named_rows
                row=matches
                row_binding='unique_exact_variant_label'
        if row.count()!=1:
            region_count=page.locator(self.selectors['delivery_region']).count()
            return {**result,'status':'sku_layout_unsupported','evidence':{
                'listed_quantity_rows':rows.count(),'matching_quantity_rows':row.count(),
                'delivery_region_controls':region_count,
                'visible_quantity_inputs':page.locator(self.selectors['quantity_input']+':visible').count()}}
        count=row.locator(self.selectors['quantity_input'])
        if count.count()!=1:return {**result,'status':'quantity_input_unavailable'}
        expected=self.config.get('delivery_region')
        region=page.locator(self.selectors['delivery_region'])
        def region_matches(displayed):
            compact=re.sub(r'\s+','',displayed)
            if expected=='广东省东莞市洪梅镇':
                return all(name in compact for name in ('广东','东莞','洪梅'))
            return bool(expected and re.sub(r'\s+','',expected) in compact)
        selected_region_summary=None
        def destination_matches():
            displayed=region.first.inner_text(timeout=2000) if region.count() else ''
            return region_matches(displayed) or bool(displayed and displayed==selected_region_summary)
        address_check='current_selection'
        if expected and not destination_matches() and region.count()==1 and region.is_visible():
            # Select a unique existing address only in this product's quote picker.
            try:
                region.click(timeout=3000)
                choices=page.locator('.ant-popover.od-smart-popover:visible a.address-item:visible')
                active=page.locator('.ant-popover.od-smart-popover:visible a.address-item.active:visible')
                matching=[]
                address_deadline=time.monotonic()+5
                while time.monotonic()<address_deadline:
                    matching=[choice for choice in choices.all() if region_matches(choice.inner_text(timeout=1000))]
                    if matching:
                        break
                    page.wait_for_timeout(250)
                if active.count()==1 and region_matches(active.inner_text(timeout=1500)):
                    selected_region_summary=region.inner_text(timeout=2000)
                    address_check='active_saved_address_verified'
                elif len(matching)==1:
                    matching[0].click(timeout=3000)
                    page.wait_for_timeout(600)
                    # The collapsed control can abbreviate the address. Verify the active saved row.
                    if not choices.first.is_visible():
                        region.click(timeout=3000)
                    active.first.wait_for(state='visible',timeout=2500)
                    if active.count()==1 and region_matches(active.inner_text(timeout=1500)):
                        selected_region_summary=region.inner_text(timeout=2000)
                        address_check='active_saved_address_verified'
                    else:
                        address_check='saved_address_selection_not_verified'
                else:
                    address_check='matching_saved_address_ambiguous' if matching else 'matching_saved_address_absent'
                if choices.first.is_visible():
                    region.click(timeout=3000)
            except PlaywrightTimeout:
                address_check='saved_address_selection_not_verified'
            self.check_page(page)
        if expected and not destination_matches():
            return {**result,'status':'delivery_region_not_configured','evidence':{
                'delivery_region_controls':region.count(),'requested_region':expected,
                'sku_row_binding':row_binding,'address_check':address_check}}
        def quantity_value(value):
            # An untouched compact input is blank rather than a displayed zero.
            if row_binding=='unique_exact_variant_label' and value.strip()=='':return 0
            return number(value,integer=True)
        if quantity_value(count.input_value())!=0:return {**result,'status':'initial_quantity_not_zero'}
        before=page.locator('body').inner_text(timeout=3000)
        before_goods=re.findall(r'商品金额\s*[：:]?\s*[¥￥]\s*([\d,]+(?:\.\d+)?)',before)
        count.fill(str(quantity),timeout=3000)
        count.press('Tab',timeout=3000)
        deadline=time.monotonic()+self.config['quote_timeout_ms']/1000
        previous=None;stable_since=None;last_goods=None
        while time.monotonic()<deadline:
            self.check_page(page)
            actual=number(count.input_value(),integer=True)
            other=rows.locator(self.selectors['quantity_input']).evaluate_all('(els)=>els.map(e=>e.value)')
            quantities=[quantity_value(v) for v in other]
            isolated=actual==quantity and all(v is not None for v in quantities) and sum(v!=0 for v in quantities)==1
            # Capture only labeled totals; generic currency signs and shop-wide free-shipping banners are ignored.
            text=page.locator('body').inner_text(timeout=3000)
            goods=re.findall(r'商品金额\s*[：:]?\s*[¥￥]\s*([\d,]+(?:\.\d+)?)',text)
            freight=re.findall(r'另需运费\s*[：:]?\s*[¥￥]\s*([\d,]+(?:\.\d+)?)',text)
            destination=destination_matches()
            state=(actual,isolated,tuple(goods),tuple(freight),destination)
            if state!=previous:previous=state;stable_since=time.monotonic()
            updated=[Decimal(v.replace(',','')) for v in goods]!=[Decimal(v.replace(',','')) for v in before_goods]
            if isolated and updated and len(set(goods))==1 and stable_since and time.monotonic()-stable_since>=0.8:
                last_goods={**result,'status':'shipping_not_returned','binding_verified':True,
                            'destination_verified':destination,'goods_amount_cny':number(goods[0]),
                            'evidence':{'quantity_input':str(actual),'only_one_nonzero_visible_sku':True,
                                        'sku_row_binding':row_binding,
                                        'address_check':address_check,
                                        'goods_label':'商品金额','freshness':'stable_UI_after_edit; shipping_not_returned'}}
            if isolated and updated and len(set(goods))==1 and len(set(freight))==1 and stable_since and time.monotonic()-stable_since>=0.8:
                return {**result,'status':'observed','binding_verified':True,'destination_verified':destination,
                        'goods_amount_cny':number(goods[0]),'shipping_fee_cny':number(freight[0]),
                        'evidence':{'quantity_input':str(actual),'only_one_nonzero_visible_sku':True,
                                    'sku_row_binding':row_binding,
                                    'address_check':address_check,
                                    'goods_amount_changed_after_quantity_edit':True,
                                    'goods_label':'商品金额','shipping_label':'另需运费',
                                    'freshness':'stable_UI_after_edit; server_and_checkout_not_verified'}}
            page.wait_for_timeout(200)
        return last_goods or {**result,'status':'quantity_or_shipping_not_confirmed'}

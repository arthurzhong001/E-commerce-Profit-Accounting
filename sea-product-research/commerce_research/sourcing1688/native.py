"""Normal Chrome business-response collection over the standard loopback CDP interface."""
import base64
import http.client
import json
import re
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urlsplit, urlunsplit

from ..browser_process import NativeChrome
from ..cdp_source import CDPClient
from ..recovery import CaptureFailure, FileLease
from .parser import decode_payload, project_model, response_offer_id
from .metadata import public_metadata, merge_metadata
from ..pipeline import json_file


class BusinessText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True);self.skip=0;self.text=[]
    def handle_starttag(self,tag,attrs):
        if tag in ('script','style'):self.skip+=1
    def handle_endtag(self,tag):
        if tag in ('script','style') and self.skip:self.skip-=1
    def handle_data(self,data):
        if not self.skip and data.strip():self.text.append(data.strip())


class NativeCollector:
    """Observe normal responses without Runtime evaluation or injected page helpers.

    This source currently collects models and rendered condition excerpts. It does not
    change SKU quantities; model freight stays an unbound reference.
    """
    def __init__(self,config):
        self.config=config;self.browser=self.lease=None;self.endpoint=None

    def __enter__(self):
        from pathlib import Path
        import os
        executable=self.config.get('executable_path')
        if not executable:
            candidates=[Path(os.environ.get(name,''))/'Google/Chrome/Application/chrome.exe'
                        for name in ('PROGRAMFILES','PROGRAMFILES(X86)','LOCALAPPDATA')]
            executable=next((str(p) for p in candidates if p.is_file()),None)
        self.lease=FileLease(Path(self.config['profile_dir']).with_suffix('.lock'))
        self.lease.__enter__()
        self.browser=NativeChrome(executable,self.config['profile_dir'],self.config.get('headless',False),'ephemeral')
        try:self.endpoint=urlsplit(self.browser.start());return self
        except BaseException:self.__exit__(None,None,None);raise

    def __exit__(self,*args):
        if self.browser:
            try:
                if self.endpoint:
                    connection=http.client.HTTPConnection(self.endpoint.hostname,self.endpoint.port,timeout=2)
                    try:
                        connection.request('GET','/json/version')
                        version=json.loads(connection.getresponse().read(65536))
                    finally:connection.close()
                    client=CDPClient(version['webSocketDebuggerUrl'])
                    try:client.call('Browser.close',timeout=2)
                    finally:client.ws.close()
                    self.browser.process.wait(timeout=5)
            except Exception:pass
            self.browser.close()
        if self.lease:self.lease.__exit__(None,None,None)

    def capture(self,target):
        connection=http.client.HTTPConnection(self.endpoint.hostname,self.endpoint.port,timeout=5)
        try:
            connection.request('PUT','/json/new?about:blank');reply=connection.getresponse()
            if reply.status!=200:raise CaptureFailure('browser_tab_creation_failed','startup')
            tab=json.loads(reply.read(65536))
        finally:connection.close()
        client=CDPClient(tab['webSocketDebuggerUrl'])
        models=[];metadata=[];pending={};notes=[];document_url=target['url'];html='';manual_waiting=False;manual_used=False
        def manual_status(status):
            from pathlib import Path
            path=Path(self.config['profile_dir']).parent/'manual-verification.json'
            record={'status':status,'offer_id':target['offer_id'],'url':target['url'],
                    'at':datetime.now(timezone.utc).isoformat()}
            json_file(path,record)
            print(json.dumps(record,ensure_ascii=False),flush=True)
        try:
            client.call('Network.enable',{'maxTotalBufferSize':20000000,'maxResourceBufferSize':6000000})
            client.call('Page.enable')
            client.call('Page.navigate',{'url':target['url']})
            deadline=time.monotonic()+self.config['timeout_ms']/1000
            ready_at=None
            while time.monotonic()<deadline:
                if ready_at and time.monotonic()-ready_at>=1:break
                event=client.event(0.2)
                if not event:continue
                method,p=event['method'],event.get('params',{})
                if method=='Page.frameNavigated' and not p['frame'].get('parentId'):
                    u=urlsplit(p['frame']['url']);document_url=urlunsplit((u.scheme,u.netloc,u.path,'',''))
                    if re.search(r'_____tmd_____|/punish|/captcha|/verify',u.path):
                        if self.config.get('manual_verification'):
                            if not manual_waiting:
                                manual_waiting=True;manual_used=True;deadline=time.monotonic()+600
                                manual_status('manual_verification_required_keep_window_open')
                            continue
                        raise CaptureFailure('verification_required','page_check',pause_session=True)
                    if u.hostname in ('login.1688.com','login.taobao.com'):
                        raise CaptureFailure('login_required','page_check',pause_session=True)
                elif method=='Network.responseReceived':
                    r=p['response'];u=urlsplit(r['url'])
                    if p.get('type')=='Document' and int(r['status']) in (401,403,429):
                        raise CaptureFailure('http_'+str(int(r['status'])),'navigation',pause_session=True)
                    host=u.hostname or ''
                    if not (host=='1688.com' or host.endswith('.1688.com') or (
                            self.config.get('allow_local_fixtures') and host in ('127.0.0.1','localhost'))):continue
                    if any(key in u.path.lower() for key in ('queryofferskuselectormodel','mmga.offerdetail.service','moga.pc.shopcard')):
                        if len(pending)+len(models)<50:pending[p['requestId']]=r['url']
                elif method=='Network.loadingFinished' and p['requestId'] in pending:
                    url=pending.pop(p['requestId'])
                    if p.get('encodedDataLength',0)>6000000:continue
                    response=client.call('Network.getResponseBody',{'requestId':p['requestId']})
                    raw=base64.b64decode(response['body']) if response.get('base64Encoded') else response['body'].encode()
                    if len(raw)>6000000:continue
                    payload=decode_payload(raw.decode('utf-8',errors='replace'))
                    if 'queryofferskuselectormodel' not in url.lower():
                        metadata.append(public_metadata(payload))
                        continue
                    model=project_model(payload)
                    if model and response_offer_id(url,payload)==target['offer_id']:
                        u=urlsplit(url)
                        models.append({'offer_id':target['offer_id'],'identity_basis':'response_offer_id',
                                       'source':urlunsplit((u.scheme,u.netloc,u.path,'','')),'model':model})
                        if manual_waiting:
                            manual_waiting=False;manual_status('verified_product_response_received')
                        if ready_at is None:ready_at=time.monotonic()
            root=client.call('DOM.getDocument',{'depth':0})['root']['nodeId']
            html=client.call('DOM.getOuterHTML',{'nodeId':root})['outerHTML']
            if re.search(r'window\._config_\s*=\s*\{[^{}]{0,500}(?:["\']action["\']|\baction)\s*:\s*["\']captcha["\']',html):
                raise CaptureFailure('verification_required','page_check',pause_session=True)
            frame=client.call('Page.getFrameTree')['frameTree']['frame']
            from .parser import offer_target
            try:
                observed_offer,_=offer_target(frame['url'],self.config.get('allow_local_fixtures',False))
            except ValueError:
                observed_offer=None
            if observed_offer!=target['offer_id']:
                raise CaptureFailure('product_redirect_mismatch','navigation')
            match=re.search(r'<title[^>]*>(.*?)</title>',html,re.I|re.S)
            title=match[1].strip() if match else None
            text_parser=BusinessText();text_parser.feed(html)
            text=' '.join(text_parser.text)
            labels=[]
            try:
                tree=client.call('Page.getFrameTree')['frameTree']
                frames=[tree]
                for branch in frames:
                    frames.extend(branch.get('childFrames',[]))
                    try:
                        nodes=client.call('Accessibility.getFullAXTree',{'frameId':branch['frame']['id']})['nodes']
                        for n in nodes:
                            if n.get('ignored') or n.get('role',{}).get('value') not in ('StaticText','heading','button','link'):continue
                            label=n.get('name',{}).get('value','')
                            if re.search(r'混批|起批|起订|运费|批发|代发|发货',label) and len(label)<180 and not re.search(r'收货地址|手机号|账号|验证码',label):
                                if label not in labels:labels.append(label)
                    except Exception:pass
                    if len(frames)>20:break
            except Exception:pass
            text+=' '+' ; '.join(labels)
            # Keep short business-condition excerpts, not full page or account/address text.
            excerpts=[]
            for match in re.finditer(r'.{0,12}(?:混批|起批|起订量).{0,60}',text):
                excerpt=match.group(0)
                excerpt=re.sub(r'(?<!\d)1\d{10}(?!\d)','[phone omitted]',excerpt)
                if excerpt not in excerpts:excerpts.append(excerpt)
                if len(excerpts)>=10:break
            return {'schema_version':'1688-capture-v1','offer_id':target['offer_id'],'url':target['url'],
                    'captured_at':datetime.now(timezone.utc).isoformat(),'source':'native_cdp_business_responses',
                    'fresh_capture':True,'market_capture':not self.config.get('allow_local_fixtures',False),
                    'authentication_context':self.config.get('authentication_context','not_verified'),
                    'models':models,'metadata_records':metadata,'dom':{**merge_metadata(metadata),'title':title,'mixed_batch_text':' ; '.join(excerpts),
                                        'trade_condition_excerpts':excerpts,'business_labels':labels[:50]},
                    'quantity_observations':[],'expected_delivery_region':self.config.get('delivery_region'),
                    'diagnostics':{'runtime_evaluation_used':False,'cdp_methods':sorted(client.methods),
                                   'manual_verification_in_same_window_used':manual_used,
                                   'quantity_previews':'not_supported_by_native_source; model freight remains unbound'}}
        finally:
            try:client.call('Page.close',timeout=2)
            except Exception:pass
            client.ws.close()

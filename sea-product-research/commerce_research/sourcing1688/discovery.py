"""Discover public product links rendered by a normal 1688 search page."""
import http.client
import json
import re
import time
import base64
from urllib.parse import unquote
from html.parser import HTMLParser
from urllib.parse import urljoin,urlsplit

from ..cdp_source import CDPClient
from ..recovery import CaptureFailure
from .parser import offer_target
from .parser import decode_payload


def scoped_card_facts(node,max_nodes=600):
    """Read identifiers only inside one bounded product-card subtree."""
    nodes=[node];seen=0;ids=set();evidence=[];texts=[]
    while nodes and seen<max_nodes:
        entry=nodes.pop();seen+=1
        attrs=dict(zip(entry.get('attributes',[])[::2],entry.get('attributes',[])[1::2]))
        if entry.get('nodeType')==3 and entry.get('nodeValue','').strip():texts.append(entry['nodeValue'].strip())
        for key,value in attrs.items():
            decoded=unquote(value)
            found=re.findall(r'(?:offerId|offerid|offer_id|itemId|item_id|resourceId)[^0-9]{0,10}(\d{9,20})(?!\d)',decoded)
            found+=re.findall(r'(?:https?:)?//(?:detail\.|m\.)1688\.com/offer/(\d+)\.html',decoded)
            if re.search(r'offer.?id|item.?id',key,re.I) and decoded.isdigit():found.append(decoded)
            ids.update(found)
            if found:evidence.append({'attribute':key,'offer_ids':found,'class':attrs.get('class')})
        nodes.extend(entry.get('children',[]));nodes.extend(entry.get('shadowRoots',[]))
    return ids,evidence,texts


def browser_tabs(collector):
    connection=http.client.HTTPConnection(collector.endpoint.hostname,collector.endpoint.port,timeout=5)
    try:
        connection.request('GET','/json/list');return json.loads(connection.getresponse().read())
    finally:connection.close()


def discover_visible_image_results(collector,url,limit=12,screenshot_path=None,click_fallback=False,max_scrolls=0,
                                   caption_pattern=r'粘毛|黏毛|除毛'):
    """Read individual image-result cards; optional explicit fallback opens their pictures.

    Global tracker IDs and unrelated page recommendations are never accepted as result links.
    """
    connection=http.client.HTTPConnection(collector.endpoint.hostname,collector.endpoint.port,timeout=5)
    try:
        connection.request('PUT','/json/new?about:blank');tab=json.loads(connection.getresponse().read())
    finally:connection.close()
    client=CDPClient(tab['webSocketDebuggerUrl']);results={};attempted=set();scrolls=0;title=None;card_samples=[]
    try:
        client.call('Page.enable');client.call('Page.navigate',{'url':url})
        ready=time.monotonic()+10
        while time.monotonic()<ready:client.event(0.2)
        while len(results)<limit and scrolls<=max_scrolls:
            document=client.call('DOM.getDocument',{'depth':-1,'pierce':True})['root']
            html=client.call('DOM.getOuterHTML',{'nodeId':document['nodeId']})['outerHTML']
            if re.search(r'window\._config_\s*=\s*\{[^{}]{0,500}(?:["\']action["\']|\baction)\s*:\s*["\']captcha["\']',html):
                raise CaptureFailure('verification_required','discovery',pause_session=True)
            match=re.search(r'<title[^>]*>(.*?)</title>',html,re.S|re.I)
            title=match[1] if match else title
            ax=client.call('Accessibility.getFullAXTree')['nodes'];anchor_bottom=None
            for entry in ax:
                if entry.get('name',{}).get('value','').strip()=='找到以下货源' and entry.get('backendDOMNodeId'):
                    try:
                        quad=client.call('DOM.getBoxModel',{'backendNodeId':entry['backendDOMNodeId']})['model']['content']
                        anchor_bottom=max(quad[1::2]);break
                    except Exception:pass
            if anchor_bottom is None:raise CaptureFailure('image_result_heading_missing','discovery')
            metrics=client.call('Page.getLayoutMetrics')
            viewport=metrics.get('cssVisualViewport',metrics['visualViewport'])
            page_x,page_y=viewport.get('pageX',0),viewport.get('pageY',0)
            width,height=viewport['clientWidth'],viewport['clientHeight']
            nodes=[(document,[])];images=[]
            while nodes:
                entry,ancestors=nodes.pop();attributes=dict(zip(entry.get('attributes',[])[::2],entry.get('attributes',[])[1::2]))
                src=attributes.get('src',attributes.get('data-src',''))
                if entry.get('nodeName')=='IMG' and 'alicdn.com' in src and '/img/ibank/' in src:
                    try:
                        quad=client.call('DOM.getBoxModel',{'nodeId':entry['nodeId']})['model']['content']
                        left,right=min(quad[::2]),max(quad[::2]);top,bottom=min(quad[1::2]),max(quad[1::2])
                        x,y=(left+right)/2-page_x,(top+bottom)/2-page_y
                        key=(src,round(left),round(top))
                        has_result_card=any('searchOfferWrapper--' in dict(zip(p.get('attributes',[])[::2],p.get('attributes',[])[1::2])).get('class','') for p in ancestors[-7:])
                        if right-left>100 and bottom-top>100 and top>anchor_bottom+70 and has_result_card and key not in attempted:
                            scoped_ids=set();evidence=[];parent_samples=[];card_text=[]
                            for parent in reversed(ancestors[-7:]):
                                attrs=dict(zip(parent.get('attributes',[])[::2],parent.get('attributes',[])[1::2]))
                                try:
                                    box=client.call('DOM.getBoxModel',{'nodeId':parent['nodeId']})['model']['content']
                                    if max(box[::2])-min(box[::2])>2*(right-left) or max(box[1::2])-min(box[1::2])>3*(bottom-top)+150:break
                                except Exception:continue
                                parent_samples.append({'class':attrs.get('class'),'attribute_names':list(attrs)})
                                ids,proof,texts=scoped_card_facts(parent)
                                scoped_ids.update(ids);evidence.extend(proof);card_text.extend(texts)
                            caption=' '.join(dict.fromkeys(card_text))[:1800]
                            if len(card_samples)<12:card_samples.append({'image':src,'parents':parent_samples,'ids':sorted(scoped_ids),'card_text':caption})
                            images.append((top,left,key,x,y,src,scoped_ids,evidence,caption))
                    except Exception:pass
                nodes.extend((child,ancestors+[entry]) for child in entry.get('children',[]))
                nodes.extend((child,ancestors+[entry]) for child in entry.get('shadowRoots',[]))
                if entry.get('contentDocument'):nodes.append((entry['contentDocument'],ancestors+[entry]))
            images.sort(key=lambda item:(item[0],item[1]))
            if screenshot_path:
                from pathlib import Path
                Path(screenshot_path).parent.mkdir(parents=True,exist_ok=True)
                Path(screenshot_path).write_bytes(base64.b64decode(client.call('Page.captureScreenshot',{'format':'png'})['data']))
            if not images:
                if scrolls>=max_scrolls:break
                client.call('Input.dispatchMouseEvent',{'type':'mouseWheel','x':width/2,'y':height*0.75,'deltaX':0,'deltaY':500})
                scrolls+=1;until=time.monotonic()+2
                while time.monotonic()<until:client.event(0.1)
                continue
            for _,_,key,x,y,src,scoped_ids,scope_evidence,caption in images:
                if len(results)>=limit:break
                attempted.add(key)
                if re.search(r'广告|推广',caption):continue
                if caption_pattern and not re.search(caption_pattern,caption):continue
                if len(scoped_ids)==1:
                    identity=next(iter(scoped_ids))
                    results.setdefault(identity,{'offer_id':identity,'url':'https://detail.1688.com/offer/'+identity+'.html',
                        'card_images':[src],'card_text':caption,'source_class':'rendered_image_result_card',
                        'evidence':{'image_search_url':url,'image_source':src,'card_attributes':scope_evidence}})
                    continue
                if not click_fallback:continue
                before={t['id'] for t in browser_tabs(collector)}
                client.call('Input.dispatchMouseEvent',{'type':'mouseMoved','x':x,'y':y})
                client.call('Input.dispatchMouseEvent',{'type':'mousePressed','x':x,'y':y,'button':'left','clickCount':1})
                client.call('Input.dispatchMouseEvent',{'type':'mouseReleased','x':x,'y':y,'button':'left','clickCount':1})
                until=time.monotonic()+8;new=[];found=None
                while time.monotonic()<until:
                    client.event(0.2)
                    tabs=browser_tabs(collector);new=[t for t in tabs if t['id'] not in before and t.get('type')=='page']
                    for opened in new:
                        parsed=urlsplit(opened.get('url',''))
                        if re.search(r'_____tmd_____|/punish|/verify|/captcha',parsed.path):
                            raise CaptureFailure('verification_required','discovery',pause_session=True)
                        try:identity,canonical=offer_target(opened.get('url',''))
                        except ValueError:continue
                        found={'offer_id':identity,'url':canonical,'card_images':[src],
                               'card_text':opened.get('title',''),'source_class':'clicked_visible_image_result',
                               'evidence':{'image_search_url':url,'image_source':src,'point_css':[x,y]}}
                        break
                    if found:break
                for opened in new:
                    try:
                        opened_client=CDPClient(opened['webSocketDebuggerUrl'])
                        try:opened_client.call('Page.close',timeout=2)
                        finally:opened_client.ws.close()
                    except Exception:pass
                if found:results.setdefault(found['offer_id'],found)
                until=time.monotonic()+collector.config['min_interval_seconds']
                while time.monotonic()<until:client.event(0.1)
            if len(attempted)>30:break
        return {'requested_url':url,'title':title,'candidates':list(results.values()),
                'scope':'individual visible image-result cards below the result heading; global tracker IDs excluded',
                'inspected_result_pictures':len(attempted),'card_scope_samples':card_samples,'cdp_methods':sorted(client.methods)}
    finally:
        try:client.call('Page.close',timeout=2)
        except Exception:pass
        client.ws.close()


class OfferLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True);self.cards=[];self.current=None;self.level=0
    def handle_starttag(self,tag,attrs):
        attrs=dict(attrs)
        if tag=='a':
            if self.current is not None:self.cards.append(self.current)
            self.current={'href':attrs.get('href'),'text':[],'images':[],'class':attrs.get('class','')}
        elif tag=='img' and self.current is not None:
            for key in ('src','data-src','data-lazy-src'):
                value=attrs.get(key)
                if value and 'alicdn.com' in value:self.current['images'].append(value)
    def handle_endtag(self,tag):
        if tag=='a' and self.current is not None:self.cards.append(self.current);self.current=None
    def handle_data(self,text):
        if self.current is not None and text.strip():self.current['text'].append(text.strip())


def payload_cards(body):
    stack=[body];cards=[];count=0
    while stack and count<20000:
        value=stack.pop();count+=1
        if isinstance(value,list):stack.extend(value[:3000])
        elif isinstance(value,dict):
            identity=next((value[k] for k in ('offerId','offerid','offer_id','itemId') if value.get(k) is not None),None)
            title=next((value.get(k) for k in ('title','subject','offerTitle','itemTitle','primaryTitle') if isinstance(value.get(k),str)),None)
            for key in ('offerUrl','detailUrl','detail_url','url','targetUrl'):
                link=value.get(key)
                if not isinstance(link,str):continue
                try:linked,_=offer_target(urljoin('https://detail.1688.com',link))
                except ValueError:continue
                if identity is None:identity=linked
            if identity is None and value.get('type') in ('offer','OFFER'):
                identity=value.get('id',value.get('resourceId'))
            if identity is not None and str(identity).isdigit() and len(str(identity))>=9:
                cards.append({'offer_id':str(identity),'url':'https://detail.1688.com/offer/'+str(identity)+'.html',
                              'card_text':title or '', 'card_images':[],'source_class':'normal_search_response'})
            for child in value.values():
                if isinstance(child,(dict,list)):stack.append(child)
                elif isinstance(child,str):
                    for linked in re.findall(r'(?:https?:)?//(?:detail\.|m\.)1688\.com/offer/(\d+)\.html',unquote(child)):
                        cards.append({'offer_id':linked,'url':'https://detail.1688.com/offer/'+linked+'.html',
                                      'card_text':title or '', 'card_images':[],'source_class':'observed_product_url_in_search_response'})
                    if child.strip().startswith(('{','[')):
                        decoded=decode_payload(child)
                        if decoded is not None:stack.append(decoded)
    return cards


def discover_links(collector,url,limit=30,screenshot_path=None):
    connection=http.client.HTTPConnection(collector.endpoint.hostname,collector.endpoint.port,timeout=5)
    try:
        connection.request('PUT','/json/new?about:blank');reply=connection.getresponse();tab=json.loads(reply.read())
    finally:connection.close()
    client=CDPClient(tab['webSocketDebuggerUrl']);results={};title=None;last_change=0;final_url=url;pending={};network=[];shapes=[]
    try:
        client.call('Network.enable',{'maxTotalBufferSize':30000000,'maxResourceBufferSize':10000000})
        client.call('Page.enable');client.call('Page.navigate',{'url':url})
        deadline=time.monotonic()+collector.config['timeout_ms']/1000;last_read=0
        while time.monotonic()<deadline:
            event=client.event(0.2)
            if event and event['method']=='Network.responseReceived':
                info=event['params'];response=info['response'];u=urlsplit(response['url'])
                if info.get('type') in ('Fetch','XHR') and len(network)<100:
                    network.append({'host':u.hostname,'path':u.path,'status':int(response['status'])})
                if (u.hostname or '').endswith('.1688.com') and info.get('type') in ('Fetch','XHR') and re.search(r'search|image|img|offer|cupid|recommend',u.path,re.I):
                    pending[info['requestId']]=True
            elif event and event['method']=='Network.loadingFinished' and event['params']['requestId'] in pending:
                request_id=event['params']['requestId'];pending.pop(request_id)
                if event['params'].get('encodedDataLength',0)<10000000:
                    try:
                        response=client.call('Network.getResponseBody',{'requestId':request_id})
                        raw=base64.b64decode(response['body']) if response.get('base64Encoded') else response['body'].encode()
                        if len(raw)<10000000:
                            decoded=decode_payload(raw.decode('utf-8',errors='replace'))
                            if len(shapes)<10:
                                def schema(v,depth=0):
                                    if depth>8:return type(v).__name__
                                    if isinstance(v,dict):return {k:schema(x,depth+1) for k,x in list(v.items())[:30]}
                                    if isinstance(v,list):return [len(v)]+[schema(x,depth+1) for x in v[:1]]
                                    if isinstance(v,str) and v.strip().startswith(('{','[')):
                                        inner=decode_payload(v)
                                        if inner is not None:return {'json_string':schema(inner,depth+1)}
                                    return type(v).__name__
                                shapes.append(schema(decoded))
                            for item in payload_cards(decoded):
                                if item['offer_id'] not in results:results[item['offer_id']]=item;last_change=time.monotonic()
                    except Exception:pass
            if event and event['method']=='Page.frameNavigated' and not event.get('params',{}).get('frame',{}).get('parentId'):
                final_url=event['params']['frame']['url'];parsed=urlsplit(final_url)
                if re.search(r'_____tmd_____|/punish|/verify|/captcha',parsed.path):
                    raise CaptureFailure('verification_required','discovery',pause_session=True)
                if parsed.hostname in ('login.1688.com','login.taobao.com'):
                    raise CaptureFailure('login_required','discovery',pause_session=True)
            if time.monotonic()-last_read<0.8:continue
            last_read=time.monotonic()
            document=client.call('DOM.getDocument',{'depth':-1,'pierce':True})['root']
            node=document['nodeId']
            html=client.call('DOM.getOuterHTML',{'nodeId':node})['outerHTML']
            if re.search(r'window\._config_\s*=\s*\{[^{}]{0,500}(?:["\']action["\']|\baction)\s*:\s*["\']captcha["\']',html):
                raise CaptureFailure('verification_required','discovery',pause_session=True)
            match=re.search(r'<title[^>]*>(.*?)</title>',html,re.S|re.I)
            if match:title=match[1].strip()
            links=OfferLinks();links.feed(html)
            stack=[document]
            while stack:
                entry=stack.pop()
                attributes=dict(zip(entry.get('attributes',[])[::2],entry.get('attributes',[])[1::2]))
                for value in attributes.values():
                    for identity in re.findall(r'(?:offerId|offerid|offer_id|itemId)[^0-9]{0,8}(\d{9,16})',value):
                        if identity not in results:
                            results[identity]={'offer_id':identity,'url':'https://detail.1688.com/offer/'+identity+'.html',
                                               'card_text':'','card_images':[],'source_class':'rendered_product_id_attribute'}
                if entry.get('nodeName')=='A' and attributes.get('href'):
                    links.cards.append({'href':attributes['href'],'text':[],'images':[],'class':attributes.get('class','')})
                stack.extend(entry.get('children',[]));stack.extend(entry.get('shadowRoots',[]))
                if entry.get('contentDocument'):stack.append(entry['contentDocument'])
            previous=len(results)
            for card in links.cards:
                if not card['href']:continue
                try:identity,canonical=offer_target(urljoin(final_url,card['href']))
                except ValueError:continue
                item={'offer_id':identity,'url':canonical,'card_text':' '.join(card['text'])[:1500],
                      'card_images':list(dict.fromkeys(card['images'])),'source_class':card['class']}
                if identity not in results:results[identity]=item
            if len(results)!=previous:last_change=time.monotonic()
            if len(results)>=limit or (results and time.monotonic()-last_change>2):break
        if screenshot_path:
            screenshot=client.call('Page.captureScreenshot',{'format':'png'})
            from pathlib import Path
            Path(screenshot_path).parent.mkdir(parents=True,exist_ok=True)
            Path(screenshot_path).write_bytes(base64.b64decode(screenshot['data']))
        return {'requested_url':url,'final_url':final_url,'title':title,'candidates':list(results.values())[:limit],'network':network,'response_shapes':shapes,
                'scope':'public product links on the supplied search page; candidates require independent verification',
                'cdp_methods':sorted(client.methods)}
    finally:
        try:client.call('Page.close',timeout=2)
        except Exception:pass
        client.ws.close()

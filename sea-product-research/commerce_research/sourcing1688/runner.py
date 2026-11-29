"""Configurable batches, evidence hashing, bounded resume, JSON and CSV exports."""
import hashlib
import json
import math
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ..pipeline import csv_file, json_file
from ..recovery import CaptureFailure, FileLease
from .parser import digest_document, normalize_capture, offer_target


ROOT=Path(__file__).resolve().parents[2]


def load_config(path=None, urls=None, quantities=None, sku_ids=None, allow_local_fixtures=False):
    path=Path(path).resolve() if path else None
    raw=json.loads(path.read_text(encoding='utf-8')) if path else {}
    base=path.parent if path else ROOT
    config={
        'profile_dir':str((base/raw.get('profile_dir',('../' if path else '')+'.research-sessions/1688/CN/sourcing.profile')).resolve()),
        'channel':raw.get('channel','chrome'),'headless':raw.get('headless',False),
        'browser_mode':raw.get('browser_mode','playwright'),
        'authentication_context':raw.get('authentication_context','not_verified'),
        'manual_verification':raw.get('manual_verification',False),
        'timeout_ms':raw.get('timeout_ms',30000),'quote_timeout_ms':raw.get('quote_timeout_ms',8000),
        'min_interval_seconds':raw.get('min_interval_seconds',3),
        'max_quantity_probes':raw.get('max_quantity_probes',30),
        'resume_max_age_seconds':raw.get('resume_max_age_seconds',21600),
        'delivery_region':raw.get('delivery_region'),
        'selectors':raw.get('selectors',{}),'allow_local_fixtures':bool(allow_local_fixtures),
    }
    if raw.get('executable_path'):config['executable_path']=raw['executable_path']
    if type(config['headless']) is not bool:raise ValueError('headless must be boolean')
    if type(config['manual_verification']) is not bool:raise ValueError('manual_verification must be boolean')
    if config['manual_verification'] and config['headless']:raise ValueError('Manual verification needs a visible browser')
    if config['browser_mode'] not in ('playwright','native-cdp'):raise ValueError('Unknown browser_mode')
    if config['authentication_context'] not in ('not_verified','user_confirmed_logged_in'):
        raise ValueError('Unknown authentication_context')
    for key,low,high in [('timeout_ms',100,120000),('quote_timeout_ms',100,30000),('max_quantity_probes',0,300)]:
        value=config[key]
        if type(value) is not int or not low<=value<=high:raise ValueError('Invalid '+key)
    for key in ('min_interval_seconds','resume_max_age_seconds'):
        value=config[key]
        if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value) or value<0:
            raise ValueError('Invalid '+key)
    if config['min_interval_seconds']>60:raise ValueError('min_interval_seconds exceeds 60')
    if config['delivery_region'] is not None and (not isinstance(config['delivery_region'],str) or not config['delivery_region'].strip()):
        raise ValueError('delivery_region must be a nonempty broad region, or null')
    if not isinstance(config['selectors'],dict) or not all(isinstance(k,str) and isinstance(v,str) and v for k,v in config['selectors'].items()):
        raise ValueError('selectors must map names to nonempty CSS selectors')
    raw_targets=[{'url':url} for url in urls] if urls else raw.get('targets',[])
    if not isinstance(raw_targets,list):raise ValueError('targets must be a list')
    targets=[];seen=set()
    for target in raw_targets:
        if isinstance(target,str):target={'url':target}
        if not isinstance(target,dict):raise ValueError('Invalid target')
        identity,url=offer_target(target['url'],allow_local_fixtures)
        if identity in seen:raise ValueError('Duplicate offer ID: '+identity)
        seen.add(identity)
        counts=quantities if quantities is not None else target.get('quantities',raw.get('quantities',[1]))
        ids=sku_ids if sku_ids is not None else target.get('sku_ids',[])
        if not isinstance(counts,list) or not counts or len(counts)>20 or any(type(q) is not int or not 1<=q<=1000000 for q in counts):
            raise ValueError('quantities must contain 1 to 20 positive integer quantities')
        if not isinstance(ids,list) or any(not isinstance(s,str) or not s.isdigit() for s in ids):
            raise ValueError('sku_ids must contain numeric strings')
        targets.append({'offer_id':identity,'url':url,'quantities':list(dict.fromkeys(counts)),'sku_ids':list(dict.fromkeys(ids))})
    if len(targets)>200:raise ValueError('Batch limit: 200 offers')
    config['targets']=targets
    return config


class ReplayCollector:
    def __init__(self,path):
        self.path=Path(path).resolve()
        manifest=json.loads(self.path.read_text(encoding='utf-8'))
        self.entries=manifest['captures']
        self.calls=[]

    def __enter__(self):return self
    def __exit__(self,*args):pass

    def capture(self,target):
        self.calls.append(target['offer_id'])
        entry=self.entries[target['offer_id']]
        path=(self.path.parent/entry['file']).resolve()
        path.relative_to(self.path.parent)
        if hashlib.sha256(path.read_bytes()).hexdigest()!=entry['sha256']:raise ValueError('Replay capture hash mismatch')
        value=json.loads(path.read_text(encoding='utf-8'))
        value['fresh_capture']=False
        value['source']='retained_capture_replay'
        return value


def export_results(directory, state):
    products=[]
    for entry in state['items'].values():
        relative=entry.get('result_path')
        if not relative:continue
        path=(directory/relative).resolve();path.relative_to(directory)
        if hashlib.sha256(path.read_bytes()).hexdigest()!=entry['result_sha256']:
            raise ValueError('Result changed; refusing mixed exports')
        products.append(json.loads(path.read_text(encoding='utf-8')))
    skus=[{**row,'captured_at':p.get('captured_at'),'evidence_id':p.get('evidence_id')} for p in products for row in p['skus']]
    quotes=[{**row,'captured_at':p.get('captured_at'),'evidence_id':p.get('evidence_id')} for p in products for row in p['quantity_quotes']]
    tiers=[{'offer_id':p['offer_id'],**t,'evidence_id':p.get('evidence_id')} for p in products for t in p.get('offer_price_tiers',[])]
    json_file(directory/'products.json',products)
    json_file(directory/'skus.json',skus)
    json_file(directory/'quantity_quotes.json',quotes)
    json_file(directory/'price_tiers.json',tiers)
    json_file(directory/'errors.json',[{'offer_id':key,**v} for key,v in state['items'].items() if v.get('status') not in ('collected',)])
    columns=['offer_id','sku_id','specification','observed_price_cny','base_price_cny','discount_price_cny','multi_price_cny',
             'available_quantity','stock_available','sku_minimum_quantity','source','captured_at','evidence_id']
    csv_file(directory/'skus.csv',skus,columns)
    csv_file(directory/'quantity_quotes.csv',quotes,list(quotes[0]) if quotes else ['offer_id','sku_id','quantity'])
    csv_file(directory/'price_tiers.csv',tiers,list(tiers[0]) if tiers else ['offer_id','minimum_quantity','unit_price_cny'])
    product_rows=[{k:v for k,v in p.items() if k not in ('skus','quantity_quotes','offer_price_tiers')} for p in products]
    csv_file(directory/'products.csv',product_rows,list(dict.fromkeys(k for row in product_rows for k in row)) if product_rows else ['offer_id'])
    paused=bool(state.get('session_error')) or any(v.get('status')=='paused' for v in state['items'].values())
    pending=len(state['targets'])-len(state['items'])
    failed=sum(v.get('status')!='collected' for v in state['items'].values())
    meta={'schema_version':'1688-run-v1','status':'paused' if paused else ('partial' if pending or failed else 'complete'),
          'source_mode':state['source_mode'],'products':len(products),'skus':len(skus),'quantity_quotes':len(quotes),
          'fresh_market_products':sum(bool(p.get('fresh_capture') and p.get('market_capture')) for p in products),
          'fields_complete_products':sum(p.get('fields_complete',False) for p in products),
          'pending_offers':pending,'verified_checkout_prices':0,
          'session_error':state.get('session_error'),
          'note':'complete means all product captures accepted; field completeness is reported separately'}
    json_file(directory/'run.json',meta)
    return meta


def run_batch(config,out,collector_factory=None,replay=None,resume=None):
    if not config['targets']:raise ValueError('Supply at least one product URL')
    source_mode='replay' if replay else ('local_fixture_browser' if config.get('allow_local_fixtures') else 'browser')
    implementation=digest_document({name:hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
                                    for name in ('runner.py','parser.py','browser.py','native.py','metadata.py')})
    fingerprint=digest_document({'config':config,'source_mode':source_mode,'implementation_sha256':implementation,
                                 'replay_manifest_sha256':hashlib.sha256(Path(replay).read_bytes()).hexdigest() if replay else None})
    if resume:
        directory=Path(resume).resolve()
        state=json.loads((directory/'checkpoint.json').read_text(encoding='utf-8'))
        if state['fingerprint']!=fingerprint:raise ValueError('Resume configuration differs')
        created=datetime.fromisoformat(state['created_at'])
        if (datetime.now(timezone.utc)-created).total_seconds()>config['resume_max_age_seconds']:
            raise ValueError('Resume evidence expired; start a new run for fresh prices')
    else:
        directory=Path(out).resolve()/(datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8])
        directory.mkdir(parents=True)
        state={'fingerprint':fingerprint,'created_at':datetime.now(timezone.utc).isoformat(),
               'targets':config['targets'],'source_mode':source_mode,'implementation_sha256':implementation,'items':{}}
    (directory/'evidence').mkdir(exist_ok=True)
    with FileLease(directory/'.run.lock'):
        # Verify successful evidence before skipping, including when no browser launch is necessary.
        for entry in state['items'].values():
            if entry.get('status')!='collected':continue
            for name,digest in ((entry['evidence_path'],entry['evidence_id']),(entry['result_path'],entry['result_sha256'])):
                path=(directory/name).resolve();path.relative_to(directory)
                if hashlib.sha256(path.read_bytes()).hexdigest()!=digest:raise ValueError('Resume evidence changed')
        pending=[t for t in config['targets'] if state['items'].get(t['offer_id'],{}).get('status')!='collected']
        if not pending:return directory,export_results(directory,state)
        state.pop('session_error',None)
        if collector_factory is None:
            if replay:collector_factory=lambda:ReplayCollector(replay)
            else:
                if config['browser_mode']=='native-cdp':
                    from .native import NativeCollector
                    collector_factory=lambda:NativeCollector(config)
                else:
                    from .browser import BrowserCollector
                    collector_factory=lambda:BrowserCollector(config)
        json_file(directory/'checkpoint.json',state)
        started=False
        try:
            with collector_factory() as collector:
                started=True
                for index,target in enumerate(pending):
                    if index and not replay:time.sleep(config['min_interval_seconds'])
                    try:
                        capture=collector.capture(target)
                        result=normalize_capture(capture,target)
                        evidence_path='evidence/'+target['offer_id']+'.json'
                        json_file(directory/evidence_path,capture)
                        evidence_id=hashlib.sha256((directory/evidence_path).read_bytes()).hexdigest()
                        result.update(evidence_id=evidence_id,evidence_path=evidence_path,
                                      source=capture.get('source'),fresh_capture=capture.get('fresh_capture',False),
                                      market_capture=capture.get('market_capture',False))
                        result_path='evidence/'+target['offer_id']+'.result.json'
                        json_file(directory/result_path,result)
                        entry={'status':result['capture_status'],'evidence_path':evidence_path,'evidence_id':evidence_id,
                               'result_path':result_path,'result_sha256':hashlib.sha256((directory/result_path).read_bytes()).hexdigest()}
                    except CaptureFailure as exc:
                        entry={'status':'paused' if exc.pause_session else 'failed','error':exc.kind,'stage':exc.stage}
                    except Exception as exc:
                        entry={'status':'failed','error_type':type(exc).__name__}
                    state['items'][target['offer_id']]=entry
                    json_file(directory/'checkpoint.json',state)
                    export_results(directory,state)
                    if entry['status']=='paused':break
        except Exception as exc:
            # Startup/profile failures produce a reviewable report without exposing URLs, tokens or account details.
            if not started:
                state['items'][pending[0]['offer_id']]={'status':'paused','error':getattr(exc,'kind','browser_startup_failed'),
                                                       'error_type':type(exc).__name__}
            else:
                state['session_error']={'error':'session_cleanup_or_export_failed','error_type':type(exc).__name__}
            json_file(directory/'checkpoint.json',state)
        return directory,export_results(directory,state)

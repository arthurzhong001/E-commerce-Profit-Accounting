"""Resumable study state; a failed acquisition never becomes a completed ranking."""
import copy
import json
import re
import threading
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, unquote_to_bytes, urlsplit

from ..config import Job
from ..models import CapturedPage, MarketProfile
from ..pipeline import json_file
from ..registry import Registry
from ..recovery import CaptureFailure
from ..sourcing1688.parser import normalize_capture, number
from .rules import (
    SHOPEE_HOSTS, digest, factory_verdict, freight_verdict, product_identity, sales,
    structural_match, supplier_offer_urls, top_sales,
)
from .quote_preview import check_quote_preview, quote_claim_context, write_reviewed_preview_quotes
from .purchase_preview import canonical_yiwugo_url
from .spec_extract import extract as extract_specs
from .sourcing_queries import eligible_supplier_cards, rank_supplier_cards, supplier_queries
from .access_store import ACCESS_PAUSE_REASONS, AccessStore, page_scope


PAGE_CAPTURE_KINDS = {'search', 'detail', 'supplier_search', 'supplier_detail', 'factory'}
CLAIM_LEASE_SECONDS = 120


def now():
    return datetime.now(timezone.utc).isoformat()


def _query_pairs(query):
    def decode(component):
        raw = unquote_to_bytes(component.replace('+', ' '))
        for encoding in ('utf-8', 'gbk'):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                pass
        raise ValueError('Search URL has unsupported character encoding')
    return sorted((decode(key), decode(value)) for key, _, value in
                  (part.partition('=') for part in query.split('&') if part))


def _matches_page(task, url, page, market):
    if task['kind'] in ('detail', 'supplier_detail', 'quote'):
        try:
            return product_identity(task['platform'], url, market)[0] == product_identity(
                task['platform'], task['url'], market)[0]
        except ValueError:
            return False
    requested = urlsplit(task['url'])
    return (page.hostname == requested.hostname and page.path.rstrip('/') == requested.path.rstrip('/')
            and _query_pairs(page.query) == _query_pairs(requested.query))


def _restore_interrupted_task(task, reason=None):
    was_done = task.pop('recapturing_completed_quote', False)
    task['status'] = 'done' if was_done else 'pending'
    if reason and not was_done:
        task['reason'] = reason
    task.pop('lease_expires_at', None)


class Study:
    def __init__(self, config_path, root, resume=False, *, access_store=None):
        self.lock = threading.RLock()
        self.access_store = (access_store if isinstance(access_store, AccessStore) else
                             AccessStore(access_store) if access_store is not None else None)
        self.config_path = Path(config_path).resolve()
        self.config = json.loads(self.config_path.read_text(encoding='utf-8'))
        if self.config.get('schema_version') != 'product-study-v1' or self.config.get('market') not in SHOPEE_HOSTS:
            raise ValueError('Supported markets are TH, MY, PH and ID')
        if type(self.config.get('top_n')) is not int or not 1 <= self.config['top_n'] <= 50:
            raise ValueError('top_n must be 1..50')
        supplier_limit = self.config.get('supplier_candidates_per_product', 5)
        if type(supplier_limit) is not int or not 1 <= supplier_limit <= 200:
            raise ValueError('supplier_candidates_per_product must be 1..200')
        for key in ('supplier_include_title_pattern', 'supplier_exclude_title_pattern', 'supplier_priority_title_pattern'):
            if self.config.get(key) is not None:
                try:
                    re.compile(self.config[key], re.I)
                except (re.error, TypeError) as exc:
                    raise ValueError(f'{key} must be a valid title pattern') from exc
        self.retail_targets = self.read_retail_targets()
        self.purchase_targets = [canonical_yiwugo_url(url)[0] for url in self.config.get('purchase_targets', [])]
        self.supplier_targets = supplier_offer_urls(self.config['supplier_targets']) if 'supplier_targets' in self.config else []
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root/'evidence').mkdir(exist_ok=True)
        if resume:
            self.state = json.loads((self.root/'state.json').read_text(encoding='utf-8'))
            if self.state['config_sha256'] != digest(self.config):
                raise ValueError('Configuration changed; start a separate study')
            for task in self.state['tasks']:
                if task.get('evidence'):
                    path = (self.root/task['evidence']).resolve(); path.relative_to(self.root)
                    if digest(json.loads(path.read_text(encoding='utf-8'))) != task['evidence_sha256']:
                        raise ValueError('Retained capture changed')
                if task['status'] == 'running':
                    _restore_interrupted_task(task)
            self.refresh_supplier_candidates()
        else:
            if (self.root/'state.json').exists():
                raise ValueError('Study already exists; use --resume')
            self.state = {'schema_version':'product-study-state-v1', 'created_at':now(),
                          'config_sha256':digest(self.config), 'phase':'sales_discovery',
                          'tasks':[], 'cards':[], 'rankings':{}, 'products':{}, 'supplier_candidates':[],
                          'suppliers':{}, 'factory_records':{}, 'quotes':[], 'blockers':[],
                          'live_end_to_end_verified':False, 'profit_calculated':False}
            if self.retail_targets:
                self.state['phase'] = 'overseas_details'
                self.state['retail_targets'] = list(self.retail_targets.values())
                for target in self.retail_targets.values():
                    self.add_task('detail', target['platform'], target['url'])
            elif self.supplier_targets or self.config.get('purchase_targets'):
                self.state['phase'] = 'supplier_qualification'
            else:
                for platform, settings in self.config['platforms'].items():
                    for keyword in self.config['keywords']:
                        self.add_task('search', platform, settings['search_template'].format(keyword=quote(keyword, safe='')),
                                      keyword=keyword, container_selectors=settings.get('container_selectors', []),
                                      max_cards=self.config.get('max_cards_per_search', 60))
            if self.supplier_targets:
                self.state['supplier_targets'] = self.supplier_targets
                for url in self.supplier_targets:
                    self.add_task('supplier_detail', '1688', url, offer_id=product_identity('1688', url)[1])
        self.save()
        if resume and any(row.get('manual_preview') for row in self.state['quotes']):
            write_reviewed_preview_quotes(self.root, self.state['quotes'])

    def set_access_store(self, access_store):
        store = access_store if isinstance(access_store, AccessStore) else AccessStore(access_store)
        with self.lock:
            if self.access_store and self.access_store.path != store.path:
                raise ValueError('Study is already bound to another pause database')
            self.access_store = store
            self.save()

    def _persistent_pauses(self):
        return self.access_store.list(self.config['market']) if self.access_store else []

    def _paused_platforms(self, persistent=None):
        entries = self._persistent_pauses() if persistent is None else persistent
        return {row['platform'] for row in entries} | {
            task['platform'] for task in self.state['tasks'] if task['status'] == 'paused'}

    def _reconcile_manual_state(self):
        """Only a local explicit recovery can reopen a task paused by access policy."""
        market = self.config['market']
        for task in self.state['tasks']:
            if task['status'] == 'running' and task.get('lease_expires_at'):
                if now() >= task['lease_expires_at']:
                    _restore_interrupted_task(task, 'capture_lease_expired')
            elif task['status'] == 'paused':
                reason = task.get('reason')
                if reason not in ACCESS_PAUSE_REASONS:
                    task['status'] = 'failed'
                    continue
                entry = self.access_store.get(task['platform'], market)
                if entry and entry['cleared_at'] and entry['cleared_at'] > task.get('finished_at', ''):
                    task['status'] = 'pending'
                    task.pop('reason', None)
                    blocker = task['platform'] + ':' + task['kind'] + ':' + reason
                    self.state['blockers'] = [key for key in self.state['blockers'] if key != blocker]

    def claim_page(self, url, *, kind=None, quote_probe=None):
        """Bind an already-open page to a preselected task, without browsing it."""
        if not self.access_store:
            raise ValueError('Manual capture requires a persistent pause database')
        if kind not in (None, 'quote'):
            raise ValueError('Unknown manual capture kind')
        platform, page = page_scope(url, self.config['market'])
        with self.lock:
            self._reconcile_manual_state()
            self.advance()
            reason = 'no_matching_task'
            task = None
            if platform in self._paused_platforms():
                reason = 'platform_paused'
            elif any(row['status'] == 'running' for row in self.state['tasks']):
                reason = 'task_already_claimed'
            else:
                if kind == 'quote':
                    matches, reason = self._manual_quote_tasks(platform, page, url, quote_probe)
                else:
                    matches = [row for row in self.state['tasks'] if row['platform'] == platform
                               and row['kind'] in PAGE_CAPTURE_KINDS
                               and _matches_page(row, url, page, self.config['market'])]
                task = next((row for row in matches if row['status'] == 'pending'), None)
                if not task:
                    task = next((row for row in matches if row['status'] == 'failed'), None)
                if not task and kind == 'quote':
                    task = next((row for row in matches if row['status'] == 'done'), None)
                    if task:
                        task['recapturing_completed_quote'] = True
                if task:
                    started = datetime.now(timezone.utc)
                    task.update(status='running', attempts=task['attempts'] + 1, started_at=started.isoformat(),
                                lease_expires_at=(started + timedelta(seconds=CLAIM_LEASE_SECONDS)).isoformat())
                    task.pop('reason', None)
                    reason = None
                elif matches:
                    reason = 'task_already_captured'
            self.save()
            return {'task': copy.deepcopy(task), 'reason': reason, 'status': self.public_status()}

    def _manual_quote_tasks(self, platform, page, url, probe):
        if platform != '1688' or not any(
                row['kind'] == 'supplier_detail' and _matches_page(row, url, page, self.config['market'])
                for row in self.state['tasks']):
            return [], 'quote_offer_not_in_batch'
        _, offer_id, _, canonical_url = product_identity('1688', url)
        try:
            context = quote_claim_context(probe, offer_id, self.config.get('warehouse') or {})
        except ValueError as exc:
            return [], str(exc)
        return [self.add_task('quote', '1688', canonical_url, **context)], None

    def record_access_block(self, url, reason):
        with self.lock:
            market = self.config['market']
            platform, _ = page_scope(url, market, gateway=True)
            self.access_store.record(platform, market, reason, url)
            self.advance()
            self.save()
            return self.public_status()

    def read_retail_targets(self):
        if 'retail_targets' not in self.config:
            return {}
        raw = self.config['retail_targets']
        if not isinstance(raw, dict) or raw.keys() - {'shopee', 'tiktok'}:
            raise ValueError('retail_targets must map shopee and/or tiktok to lists of product URLs')
        targets = {}
        for platform, urls in raw.items():
            if not isinstance(urls, list) or len(urls) > 50:
                raise ValueError('retail_targets must contain at most 50 URLs per platform')
            for url in urls:
                if not isinstance(url, str):
                    raise ValueError('retail_targets entries must be product URL strings')
                key, _, _, canonical_url = product_identity(platform, url.strip(), self.config['market'])
                targets[key] = {'key': key, 'platform': platform, 'url': canonical_url}
        if not targets:
            raise ValueError('retail_targets requires at least one product URL')
        return targets

    def add_task(self, kind, platform, url, **context):
        parsed = urlsplit(url)
        allowed = {'shopee':(SHOPEE_HOSTS[self.config['market']],), 'tiktok':('shop.tiktok.com',),
                   '1688':('detail.1688.com','s.1688.com','www.1688.com','air.1688.com')}
        origin_ok=parsed.hostname in allowed.get(platform,()) or (platform=='1688' and (parsed.hostname or '').endswith('.1688.com'))
        if platform not in allowed or parsed.scheme != 'https' or not origin_ok or parsed.username or parsed.port not in (None,443):
            raise ValueError('Task origin not permitted')
        key = digest({'kind':kind,'platform':platform,'url':url,'context':context})[:24]
        existing = next((task for task in self.state['tasks'] if task['id'] == key), None)
        if existing is not None:
            return existing
        task = {'id':key,'kind':kind,'platform':platform,'url':url,
                'context':context,'status':'pending','attempts':0}
        self.state['tasks'].append(task)
        return task

    def save(self):
        if self.state['phase']=='sales_discovery':self.refresh_rankings()
        self.state.update(self.completion())
        json_file(self.root/'state.json', self.state)
        json_file(self.root/'acceptance.json', self.acceptance())

    def acceptance(self):
        n = self.config['top_n']
        ranks = self.state['rankings']
        count = {p:len(ranks.get(p,{}).get('items',[])) for p in ('shopee','tiktok')}
        blocked = [t for t in self.state['tasks'] if t['status'] in ('paused','failed')]
        persistent_pauses = self._persistent_pauses()
        paused_platforms = sorted(self._paused_platforms(persistent_pauses))
        task_counts = {status: sum(t['status'] == status for t in self.state['tasks'])
                       for status in ('pending', 'running', 'paused', 'failed', 'done', 'not_selected')}
        valid_quotes = [q for q in self.state['quotes'] if q.get('verdict', {}).get('verified') is True]
        result = {'requested_ranked_products':0 if self.retail_targets or self.supplier_targets or self.config.get('purchase_targets') else n*2,'ranked_products':count,
                'rankings_complete':all(ranks.get(p,{}).get('status') == 'complete_within_declared_scope' for p in ('shopee','tiktok')),
                'ranking_scope':self.config['ranking_scope'], 'national_category_top10_verified':False,
                'overseas_details':len(self.state['products']), 'supplier_details':len(self.state['suppliers']),
                'verified_factories':sum(r.get('verdict',{}).get('manufacturer_verified') is True for r in self.state['factory_records'].values()),
                'verified_freight_quotes':len(valid_quotes),
                'assigned_warehouse_quotes':sum(q['verdict'].get('warehouse_assignment_verified') is True for q in valid_quotes),
                'reference_warehouse_quotes':sum(q['verdict'].get('quote_scope') == 'official_reference_destination'
                                                 and q['verdict'].get('warehouse_assignment_verified') is not True for q in valid_quotes),
                'manual_quote_drafts':sum(q.get('manual_preview') is True and not q['verdict']['verified']
                                          for q in self.state['quotes']),
                'task_counts':task_counts, 'paused_platforms':paused_platforms,
                'persistent_pauses':persistent_pauses,
                'dispatchable_pending_tasks':sum(t['status'] == 'pending' and t['platform'] not in paused_platforms
                                                 and (not self.access_store or t['kind'] in PAGE_CAPTURE_KINDS)
                                                 for t in self.state['tasks']),
                'phase':self.state['phase'],'paused_or_failed_tasks':len(blocked),
                'three_platform_complete':self.state.get('three_platform_complete',False),
                'live_end_to_end_verified':self.state.get('live_end_to_end_verified',False),
                'blockers':self.state['blockers'], 'profit_calculated':False}
        if self.retail_targets:
            result['targeted_products'] = {
                platform: {
                    'requested': sum(target['platform'] == platform for target in self.retail_targets.values()),
                    'captured': sum(target['platform'] == platform and key in self.state['products']
                                    for key, target in self.retail_targets.items()),
                } for platform in ('shopee', 'tiktok')
            }
            result['targeted_complete'] = self.state.get('targeted_complete', False)
        if self.supplier_targets:
            result['supplier_targets'] = {
                'requested': len(self.supplier_targets),
                'captured': sum(product_identity('1688', url)[1] in self.state['suppliers']
                                for url in self.supplier_targets),
            }
        if self.purchase_targets:
            captured = {r.get('product_url') for r in self.state.get('purchase_previews', [])}
            result['purchase_targets'] = {'requested': len(set(self.purchase_targets)),
                                          'captured': len(captured.intersection(self.purchase_targets))}
        return result

    def has_qualified_supply(self, key, retail_sku_id, *, require_factory):
        for supply in self.state.get('supplier_matches', []):
            if supply['anchor_key'] != key or supply['retail_sku_id'] != retail_sku_id or supply['status'] != 'page_specs_equal':
                continue
            offer = supply['offer_id']
            if require_factory and not self.state['factory_records'].get(offer, {}).get('verdict', {}).get('manufacturer_verified'):
                continue
            product = self.state['suppliers'].get(offer, {})
            sku = next((s for s in product.get('skus', []) if s['sku_id'] == supply['supplier_sku_id']), {})
            moq = sku.get('sku_minimum_quantity') or product.get('minimum_order_quantity')
            if not isinstance(moq, int) or moq < 1 or sku.get('observed_price_cny') is None:
                continue
            required = {moq, *[q for q in self.config.get('quote_quantities', [10]) if q >= moq]}
            observed = {q['quantity'] for q in self.state['quotes'] if q.get('offer_id') == offer
                        and q.get('sku_id') == sku['sku_id'] and q.get('verdict', {}).get('verified')
                        and not q.get('promotion_observed')}
            if required <= observed:
                return True
        return False

    def completion(self):
        if self.retail_targets:
            ready = [key for key in self.retail_targets if any(
                sku.get('price') is not None and sku.get('stock_available') is True and sku.get('is_pre_order') is not True
                and self.has_qualified_supply(key, sku['sku_id'], require_factory=False)
                for sku in self.state['products'].get(key, {}).get('variants', [])
            )]
            return {'targeted_complete': len(ready) == len(self.retail_targets),
                    'three_platform_complete': False, 'complete_anchor_keys': sorted(ready),
                    'live_end_to_end_verified': False}
        anchors=[r for ranking in self.state['rankings'].values() for r in ranking.get('items',[])]
        rankings_ok=all(self.state['rankings'].get(p,{}).get('status')=='complete_within_declared_scope' for p in ('shopee','tiktok'))
        ready=[]
        for anchor in anchors:
            key=anchor['key'];product=self.state['products'].get(key)
            if not product:continue
            cross=[m for m in self.state.get('cross_platform_candidates',[]) if key in (m['left'],m['right']) and m['status']=='page_specs_equal']
            for match in cross:
                own_sku=match['left_sku_id'] if match['left']==key else match['right_sku_id']
                other_key=match['right'] if match['left']==key else match['left']
                other_sku=match['right_sku_id'] if match['left']==key else match['left_sku_id']
                own=next((s for s in product['variants'] if s['sku_id']==own_sku),{})
                other=next((s for s in self.state['products'].get(other_key,{}).get('variants',[]) if s['sku_id']==other_sku),{})
                if not all(s.get('price') is not None and s.get('stock_available') is True and s.get('is_pre_order') is not True for s in (own,other)):continue
                if self.has_qualified_supply(key, own_sku, require_factory=True):
                    ready.append(key)
                    break
        complete=rankings_ok and len(set(ready))==self.config['top_n']*2
        return {'three_platform_complete':complete,'complete_anchor_keys':sorted(set(ready)),
                'live_end_to_end_verified':complete and all(t.get('capture_channel')=='normal_browser_relay' for t in self.state['tasks'] if t['status']=='done')}

    def next_task(self):
        """Offline archive replay helper. Live browser capture always uses claim_page."""
        with self.lock:
            paused = self._paused_platforms()
            if any(t['status']=='running' for t in self.state['tasks']):
                return None
            self.advance()
            for task in self.state['tasks']:
                if task['status']=='pending' and task['platform'] not in paused:
                    task['status']='running';task['attempts']+=1;task['started_at']=now();self.save()
                    return copy.deepcopy(task)
            self.save()
            return None

    def retry_paused(self, platform=None):
        """Resume a platform after the user confirms that access has recovered."""
        with self.lock:
            paused = [t for t in self.state['tasks'] if t['status'] == 'paused']
            if platform is None:
                platforms = {t['platform'] for t in paused}
                if len(platforms) != 1:
                    raise ValueError('Choose exactly one paused platform')
                platform = platforms.pop()
            selected = [t for t in paused if t['platform'] == platform]
            if not selected:
                raise ValueError('The selected platform is not paused')
            keys = {t['platform'] + ':' + t['kind'] + ':' + t.get('reason', '') for t in selected}
            for task in selected:
                task['status'] = 'pending'
                task.pop('reason', None)
            self.state['blockers'] = [key for key in self.state['blockers'] if key not in keys]
            self.save()

    def _running_task(self, task_id, attempt):
        task = next((row for row in self.state['tasks'] if row['id'] == task_id), None)
        if not task or task['status'] != 'running':
            raise ValueError('Capture is not bound to a running task')
        if attempt is not None and (type(attempt) is not int or attempt != task['attempts'] or
                                    not task.get('lease_expires_at') or task['lease_expires_at'] <= now()):
            raise ValueError('Capture attempt is stale or has expired')
        return task

    def release_task(self, task_id, attempt=None):
        """Return only the matching interrupted claim to the queue."""
        with self.lock:
            task = self._running_task(task_id, attempt)
            _restore_interrupted_task(task, 'capture_interrupted')
            self.save()

    def receive(self, task_id, capture, channel='imported_or_test_capture', *, attempt=None):
        with self.lock:
            task = self._running_task(task_id, attempt)
            if capture.get('schema_version') != 'normal-browser-capture-v1':
                raise ValueError('Unknown browser capture contract')
            status = capture.get('status')
            failed = status in ACCESS_PAUSE_REASONS
            if attempt is not None:
                observed_platform, final = page_scope(capture.get('url'), self.config['market'], gateway=failed)
                # Error-only callbacks can omit search query strings. Successful data
                # must resolve to the precise identity or search that was claimed.
                if observed_platform != task['platform'] or (status == 'ok' and not _matches_page(
                        task, capture['url'], final, self.config['market'])):
                    raise ValueError('Capture page differs from the current claim')
                if failed:
                    record = self.access_store.record(task['platform'], self.config['market'], status, capture['url'])
                    capture = {'schema_version': capture['schema_version'], 'captured_at': record['observed_at'],
                               'url': record['url'], 'status': status}
            else:
                final = urlsplit(capture.get('url', ''))
                requested = urlsplit(task['url'])
                if final.hostname != requested.hostname and not (task['platform'] == '1688' and final.hostname in (
                        's.1688.com', 'air.1688.com', 'detail.1688.com', 'www.1688.com', 'login.1688.com', 'login.taobao.com')):
                    raise ValueError('Browser final origin differs from task')
            relative = 'evidence/'+task_id+'-attempt-'+str(task['attempts'])+'.json'
            json_file(self.root/relative,capture)
            task.pop('lease_expires_at', None)
            task.pop('recapturing_completed_quote', None)
            task.update(evidence=relative,evidence_sha256=digest(capture),finished_at=now(),capture_channel=channel)
            manual_quote = task['kind'] == 'quote' and task['context'].get('manual_preview')
            if manual_quote:
                self.state['quotes'] = [row for row in self.state['quotes'] if row.get('task_id') != task_id]
            if status != 'ok':
                task.update(status='paused' if failed else 'failed', reason=status or 'capture_incomplete')
                self.state['blockers'].append(task['platform']+':'+task['kind']+':'+task['reason'])
            else:
                try:
                    if task['kind'] in ('detail','supplier_detail','quote') and product_identity(task['platform'],capture['url'],self.config['market'])[0] != product_identity(task['platform'],task['url'],self.config['market'])[0]:
                        raise ValueError('Capture product differs from task')
                    self.ingest(task,capture)
                    task['status']='done'
                    task.pop('reason', None)
                except CaptureFailure as exc:
                    task.update(status='paused' if attempt is None and exc.pause_session else 'failed', reason=exc.kind)
                    self.state['blockers'].append(task['platform']+':'+task['kind']+':'+task['reason'])
                except (ValueError, KeyError, TypeError) as exc:
                    task.update(status='failed',reason=type(exc).__name__+':'+str(exc)[:180])
                    self.state['blockers'].append(task['platform']+':'+task['kind']+':'+task['reason'])
            if task['kind'] == 'supplier_search':
                self.refresh_supplier_candidates()
            self.advance();self.save()
            result = {**self.public_status(), 'task_status': task['status'], 'task_reason': task.get('reason')}
            if task['kind'] == 'quote':
                quote_row = next((row for row in self.state['quotes'] if row.get('evidence_ref') == relative), None)
                if quote_row:
                    result['quote_verdict'] = quote_row['verdict']
                if manual_quote:
                    write_reviewed_preview_quotes(self.root, self.state['quotes'])
            return result

    def ingest(self, task, cap):
        platform, kind = task['platform'],task['kind']
        if kind=='search':
            cards=cap.get('cards',[])
            if not cards:raise ValueError('No scoped product cards captured')
            collected=[]
            for raw in cards:
                key,pid,shop,url=product_identity(platform,raw['url'],self.config['market'])
                title=raw.get('title') or ''
                category=bool(re.search(self.config['include_title_pattern'],title,re.I)) and not bool(re.search(self.config.get('exclude_title_pattern','(?!)'),title,re.I))
                row={'key':key,'platform':platform,'product_id':pid,'shop_id':shop,'url':url,'title':title,
                     'sales':sales(raw.get('sold_raw'),raw.get('sold_period','unknown')),
                     'is_ad':raw.get('is_ad'),'category_match':category,'captured_at':cap['captured_at'],
                     'evidence_ref':task['evidence'],'keyword':task['context']['keyword'],
                     'image_url':raw.get('image_url'),'listing_price_raw':raw.get('price_raw'),
                     'listing_position':raw.get('position'),'sort_observed':cap.get('sort_observed'),
                     'sold_phrase':raw.get('sold_phrase'),'scope_basis':raw.get('scope_basis')}
                collected.append(row)
            self.state['cards']=[c for c in self.state['cards'] if not (c['platform']==platform and c.get('keyword')==task['context']['keyword'])]+collected
        elif kind=='detail':
            key,pid,shop,url=product_identity(platform,task['url'],self.config['market'])
            code=self.config['market']
            currency,locale,timezone_name={'TH':('THB','th-TH','Asia/Bangkok'),'MY':('MYR','ms-MY','Asia/Kuala_Lumpur'),'PH':('PHP','en-PH','Asia/Manila'),'ID':('IDR','id-ID','Asia/Jakarta')}[code]
            settings=self.config['platforms'][platform]
            divisor=('100000' if platform=='shopee' else '1') if code=='TH' else None
            if settings.get('price_scale_verified') is True:
                divisor=settings.get('price_divisor')
            job=Job('normal-browser-study',MarketProfile(code,currency,locale,timezone_name,origin='https://'+SHOPEE_HOSTS[code] if platform=='shopee' else 'https://shop.tiktok.com'),
                    {'key':self.config['family']},{'plugin':'replay'},'shopee-pdp-v1' if platform=='shopee' else 'tiktok-seo-pdp-v2',
                    'attributes',[url],1,0,self.root,platform=platform,adapter_options={'price_divisor':divisor})
            page=CapturedPage(url,url,cap['url'],cap.get('product_html',''),cap['captured_at'],'normal-browser-relay',
                              responses=cap.get('responses',[]),evidence_path=str(self.root/task['evidence']),evidence_id=task['evidence_sha256'])
            snapshot=Registry().adapters[job.adapter](job).parse(page)
            data=asdict(snapshot);data.pop('evidence',None)
            data.update(key=key,platform=platform,url=url,captured_at=cap['captured_at'],evidence_ref=task['evidence'],
                        images=cap.get('images',[]),specs=cap.get('sku_specs',{}),raw_spec_sections=cap.get('spec_sections',[]),
                        sales=sales(snapshot.product_sold_count_raw,self.config.get('sales_period_by_platform',{}).get(platform,'lifetime' if platform=='shopee' else 'platform_display_total')))
            if not data['variants']:raise ValueError('Detail contains no identifiable SKU')
            for variant in data['variants']:
                variant['specs']=cap.get('sku_specs',{}).get(variant['sku_id']) or extract_specs(variant,task['evidence'])
            self.state['products'][key]=data
        elif kind=='supplier_search':
            if not next(eligible_supplier_cards(cap.get('cards') or [], self.config), None):
                raise CaptureFailure('supplier_search_no_relevant_cards')
        elif kind=='supplier_detail':
            key,pid,_,url=product_identity('1688',task['url'])
            visible_orders = []
            for row in cap.get('supplier_dom', {}).get('unbound_order_rows', [])[:120]:
                if not isinstance(row, dict):
                    continue
                name = row.get('name')
                price = number(row.get('price_text'))
                stock = number(row.get('stock_text'), integer=True)
                unit = row.get('unit')
                if isinstance(name, str) and name.strip() and price is not None and stock is not None and unit in ('件', '个', '套', '包', '只', '组', '对', '箱'):
                    visible_orders.append({'name': name[:120], 'price': price, 'stock': stock, 'unit': unit})
            if visible_orders:
                task['unbound_order_rows'] = visible_orders
                task['unbound_order_evidence'] = task['evidence']
            raw={'offer_id':pid,'captured_at':cap['captured_at'],'models':cap.get('supplier_models',[]),
                 'dom':cap.get('supplier_dom',{}),'quantity_observations':[]}
            result=normalize_capture(raw,{'offer_id':pid,'url':url,'quantities':[],'sku_ids':[]})
            if not result['skus']:
                raise CaptureFailure('supplier_order_rows_unbound' if visible_orders else 'supplier_model_unavailable')
            result.update(evidence_ref=task['evidence'], spec_sections=cap.get('spec_sections', []),
                          specs=cap.get('sku_specs', {}), capture_diagnostics=cap.get('supplier_diagnostics', {}))
            for sku in result['skus']:
                # A name can repeat an option with conflicting explicit attribute evidence.
                conflicting_attributes = any(field.startswith('attribute:') for field in sku['observation_conflicts'])
                scoped_sku = {**sku, 'specification': None} if conflicting_attributes else sku
                sku['specs'] = cap.get('sku_specs', {}).get(sku['sku_id']) or extract_specs(scoped_sku, task['evidence'])
            self.state['suppliers'][pid]=result
            factory=cap.get('factory',{})
            self.state['factory_records'][pid]={'record':factory,'evidence_ref':task['evidence'],
                'verdict':factory_verdict(factory,self.config['family'])}
            for url in cap.get('factory_links',[])[:2]:
                self.add_task('factory','1688',url,offer_id=pid,product_category=self.config['family'],
                              category_pattern=self.config.get('factory_category_pattern','置物架|收纳架|厨房架' if self.config['family']=='kitchen-storage-rack' else '(?!)'))
        elif kind=='factory':
            pid=task['context']['offer_id'];factory=cap.get('factory',{})
            self.state['factory_records'][pid]={'record':factory,'evidence_ref':task['evidence'],
                'verdict':factory_verdict(factory,self.config['family'])}
        elif kind=='quote':
            context = task['context']
            raw = cap.get('quote')
            if not isinstance(raw, dict):
                raise CaptureFailure('quote_summary_not_visible')
            row = {**raw, 'evidence_ref': task['evidence']}
            if context.get('manual_preview'):
                verdict, destination, promotion = check_quote_preview(
                    row, self.config.get('warehouse') or {}, context, cap.get('captured_at'), task.get('started_at'))
                row.update(manual_preview=True, task_id=task['id'], captured_at=cap.get('captured_at'),
                           capture_channel=task['capture_channel'], verified_destination=destination,
                           promotion_observed=promotion, verdict=verdict)
                self.state['quotes'].append(row)
                if not verdict['verified']:
                    raise CaptureFailure('quote_preview_saved_with_blockers')
            else:
                row['offer_id'] = context['offer_id']
                row['verdict'] = freight_verdict(row, self.config['warehouse'], context['sku_id'], context['quantity'])
                self.state['quotes'].append(row)

    def refresh_rankings(self):
            for platform in ('shopee','tiktok'):
                period=self.config.get('sales_period_by_platform',{}).get(platform,self.config['sales_period'])
                cards=[c for c in self.state['cards'] if c['platform']==platform]
                observed={c['sales']['period'] for c in cards if c['sales']['precision']!='unknown' and c.get('sold_phrase')}
                if period not in observed and len(observed)==1 and next(iter(observed))!='unknown':period=next(iter(observed))
                self.state['rankings'][platform]={**top_sales(cards,self.config['top_n'],period),'sales_period':period}

    def queue_supplier_searches(self, products):
        searches = {}
        for product in products:
            for query in supplier_queries(product, self.config['family'], self.config['supplier_keyword'],
                                          self.config.get('supplier_keywords')):
                searches.setdefault(query, []).append(product)
        card_limit = max(self.config.get('supplier_candidates_per_product', 5), 24)
        existing = {task['url']: task for task in self.state['tasks'] if task['kind'] == 'supplier_search'}
        for query, matches in searches.items():
            url = 'https://s.1688.com/selloffer/offer_search.htm?keywords=' + quote(query, encoding='gbk')
            anchors = [p['key'] for p in matches]
            images = {p['key']: (p.get('images') or [None])[0] for p in matches}
            if url in existing:
                context = existing[url]['context']
                previous_anchors = context.get('anchor_keys') or [context['anchor_key']]
                context['anchor_keys'] = list(dict.fromkeys((*previous_anchors, *anchors)))
                context.setdefault('reference_images', {}).update(images)
            else:
                self.add_task('supplier_search', '1688', url, anchor_keys=anchors, reference_images=images,
                              max_cards=card_limit)
        self.refresh_supplier_candidates()

    def refresh_supplier_candidates(self):
        """Rank retained search evidence for each anchor once all its searches have resolved."""
        searches_by_anchor = {}
        unsettled_anchors = set()
        search_ids = set()
        for task in self.state['tasks']:
            if task['kind'] != 'supplier_search':
                continue
            search_ids.add(task['id'])
            context = task['context']
            anchors = context.get('anchor_keys') or [context['anchor_key']]
            if task['status'] in ('pending', 'running', 'paused'):
                unsettled_anchors.update(anchors)
            evidence_ref = task.get('evidence')
            query = dict(_query_pairs(urlsplit(task['url']).query)).get('keywords')
            if not query:
                continue
            evidence = (self.root / evidence_ref) if evidence_ref and task['status'] == 'done' else None
            cards = []
            if evidence:
                capture = json.loads(evidence.read_text(encoding='utf-8'))
                cards = list(eligible_supplier_cards(capture.get('cards') or [], self.config))
            for anchor in anchors:
                searches_by_anchor.setdefault(anchor, []).append((query, evidence_ref, cards))

        old_candidates = self.state['supplier_candidates']
        def from_search(row):
            ref = row.get('evidence_ref') or ''
            return Path(ref).name.partition('-attempt-')[0] in search_ids

        previous = {row['offer_id'] for row in old_candidates if from_search(row)}
        old_by_offer = {(row['anchor_key'], row['offer_id']): row for row in old_candidates}
        candidates = [row for row in old_candidates if row['anchor_key'] not in searches_by_anchor]
        for anchor, searches in searches_by_anchor.items():
            ranked = [] if anchor in unsettled_anchors else rank_supplier_cards(searches, self.config)
            for row in ranked:
                previous_row = old_by_offer.get((anchor, row['offer_id']), {})
                candidates.append({**previous_row, **row, 'anchor_key': anchor,
                                   'match_status': previous_row.get('match_status', 'unreviewed_candidate')})
            ranked_offers = {row['offer_id'] for row in ranked}
            # Earlier batches can already have collected useful detail for an offer outside today's shortlist.
            candidates.extend({**row, 'rank': None} for row in old_candidates if row['anchor_key'] == anchor
                              and row['offer_id'] not in ranked_offers and
                              (row['offer_id'] in self.state['suppliers'] or not from_search(row)))
        self.state['supplier_candidates'] = candidates

        selected = {row['offer_id'] for row in candidates}
        selected.update(product_identity('1688', url)[1] for url in self.supplier_targets)
        scheduled = set()
        for task in self.state['tasks']:
            if task['kind'] != 'supplier_detail':
                continue
            offer = task['context']['offer_id']
            scheduled.add(offer)
            if offer in selected and task['status'] == 'not_selected':
                task['status'] = 'pending'
            elif offer in previous and offer not in selected and task['status'] in ('pending', 'failed'):
                task['status'] = 'not_selected'
        for row in candidates:
            if row.get('rank') is not None and row['offer_id'] not in scheduled:
                self.add_task('supplier_detail', '1688', row['url'], offer_id=row['offer_id'])
                scheduled.add(row['offer_id'])
        if searches_by_anchor:
            self.compare_suppliers()

    def compare_retail(self, products):
        fields = self.config.get('comparison_fields', None if self.config['family'] == 'kitchen-storage-rack' else [])
        self.state['cross_platform_candidates'] = [
            {'left': a['key'], 'right': b['key'], 'left_sku_id': av['sku_id'], 'right_sku_id': bv['sku_id'],
             **structural_match(av, bv, fields)}
            for a in products if a['platform'] == 'shopee'
            for b in products if b['platform'] == 'tiktok'
            for av in a.get('variants', []) for bv in b.get('variants', [])
        ]

    def compare_suppliers(self):
        fields = self.config.get('comparison_fields', None if self.config['family'] == 'kitchen-storage-rack' else [])
        comparisons = []
        for candidate in self.state['supplier_candidates']:
            anchor = self.state['products'].get(candidate['anchor_key'], {})
            supplier = self.state['suppliers'].get(candidate['offer_id'], {})
            for retail_sku in anchor.get('variants', []):
                for supplier_sku in supplier.get('skus', []):
                    comparisons.append({'anchor_key': candidate['anchor_key'], 'retail_sku_id': retail_sku['sku_id'],
                                        'offer_id': candidate['offer_id'], 'supplier_sku_id': supplier_sku['sku_id'],
                                        **structural_match(retail_sku, supplier_sku, fields)})
        self.state['supplier_matches'] = comparisons

    def queue_supplier_quotes(self):
        if self.access_store:
            return  # This browser mode performs only passive, manually triggered reads.
        warehouse = self.config['warehouse']
        if not (warehouse.get('assignment_verified') or warehouse.get('reference_destination_verified')):
            return
        matched = {(m['offer_id'], m['supplier_sku_id']) for m in self.state['supplier_matches']
                   if m['status'] == 'page_specs_equal'} if self.retail_targets else set()
        for offer, product in self.state['suppliers'].items():
            if not self.retail_targets and not self.state['factory_records'].get(offer, {}).get('verdict', {}).get('manufacturer_verified'):
                continue
            for sku in product['skus']:
                if self.retail_targets and (offer, sku['sku_id']) not in matched:
                    continue
                moq = sku.get('sku_minimum_quantity') or product.get('minimum_order_quantity')
                if not isinstance(moq, int) or moq < 1:
                    continue
                for quantity in sorted(set([moq, *self.config.get('quote_quantities', [10])])):
                    if quantity >= moq:
                        self.add_task('quote', '1688', product['url'], offer_id=offer,
                                      sku_id=sku['sku_id'], quantity=quantity, destination=warehouse)

    def advance_targeted(self):
        products = [self.state['products'][key] for key in self.retail_targets if key in self.state['products']]
        if not products:
            return
        sourced = {key for task in self.state['tasks'] if task['kind'] == 'supplier_search'
                   for key in (task['context'].get('anchor_keys') or [task['context']['anchor_key']])}
        new_products = [product for product in products if product['key'] not in sourced]
        if new_products and (self.config.get('supplier_keyword') or self.config.get('supplier_keywords')):
            self.compare_retail(products)
            self.queue_supplier_searches(new_products)
            self.state['phase'] = 'supplier_sourcing'
            return

        self.compare_suppliers()
        self.queue_supplier_quotes()
        warehouse = self.config['warehouse']
        if not (warehouse.get('assignment_verified') or warehouse.get('reference_destination_verified')):
            self.state['blockers'] = list(dict.fromkeys(self.state['blockers'] + ['目的地区域尚未确认，国内运费未绑定']))
        self.state['phase'] = 'completed' if self.completion()['targeted_complete'] else 'supplier_qualification'

    def advance(self):
        paused = self._paused_platforms()
        if any(t['status']=='running' or (t['status']=='pending' and t['platform'] not in paused and
                                         (not self.access_store or t['kind'] in PAGE_CAPTURE_KINDS))
               for t in self.state['tasks']):
            return
        if self.retail_targets:
            self.advance_targeted()
            return
        phase=self.state['phase']
        if phase=='sales_discovery':
            self.refresh_rankings()
            if not all(len(self.state['rankings'][p]['items'])==self.config['top_n'] for p in ('shopee','tiktok')):
                for platform,ranking in self.state['rankings'].items():
                    if platform not in paused and len(ranking['items'])==self.config['top_n']:
                        for card in ranking['items']:self.add_task('detail',platform,card['url'])
                self.state['blockers']=list(dict.fromkeys(self.state['blockers']+['两平台各10件及可比较销量证据未齐；不启动1688找货']))
                return
            self.state['phase']='overseas_details'
            self.state['blockers']=[b for b in self.state['blockers'] if not b.startswith('两平台各10件')]
            for rank in self.state['rankings'].values():
                for card in rank['items']:self.add_task('detail',card['platform'],card['url'])
        elif phase=='overseas_details':
            expected={r['key'] for rank in self.state['rankings'].values() for r in rank['items']}
            if expected-set(self.state['products']):
                self.state['blockers']=list(dict.fromkeys(self.state['blockers']+['海外前20件的SKU详情未齐']))
                return
            self.state['phase']='supplier_sourcing'
            self.state['blockers']=[b for b in self.state['blockers'] if not b.startswith('海外前20件')]
            products = [self.state['products'][key] for key in sorted(expected)]
            self.compare_retail(products)
            self.queue_supplier_searches(products)
        elif phase=='supplier_sourcing':
            self.state['phase']='supplier_qualification'
            self.compare_suppliers()
            self.state['blockers']=list(dict.fromkeys(self.state['blockers']+[
                '待核实每组1688相同/高度相似SKU，未确认候选不作同款价格',
                *([] if self.config['warehouse'].get('assignment_verified') or self.config['warehouse'].get('reference_destination_verified') else ['TikTok目的地区域尚未确认，国内运费未绑定'])]))
            self.queue_supplier_quotes()

        elif phase=='supplier_qualification' and self.completion()['three_platform_complete']:
            self.state['phase']='completed'

    def public_status(self):
        with self.lock:
            result = self.acceptance()
            if self.config.get('purchase_targets'):
                result['purchase_previews_saved'] = len(self.state.get('purchase_previews', []))
            result['tasks'] = [{k: t.get(k) for k in ('id', 'platform', 'kind', 'status', 'reason', 'url', 'attempts')}
                               for t in self.state['tasks']]
            return result

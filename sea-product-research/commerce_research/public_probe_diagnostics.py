"""Offline diagnosis of retained public probes; never connects to a site or declares valid quotes."""
import hashlib
import json
import re
from pathlib import Path
from urllib.parse import urlsplit


def classify_document(html, final_url, http_status):
    signals = {
        'explicit_captcha_action': bool(re.search(r'["\']action["\']\s*:\s*["\']captcha["\']',html)),
        'challenge_redirect_path': '_____tmd_____/punish' in html,
        'challenge_parameter_present': 'x5secdata=' in html,
        'javascript_redirect': bool(re.search(r'location\.(replace|assign)\s*\(',html)),
    }
    host=urlsplit(final_url).hostname
    if signals['explicit_captcha_action'] or (
            signals['challenge_redirect_path'] and signals['javascript_redirect']):
        status='verification_required'
    elif host in ('login.1688.com','login.taobao.com'):
        status='login_redirect'
    elif http_status==429:
        status='rate_limited'
    elif http_status>=500:
        status='server_error'
    elif http_status>=400:
        status='http_access_error'
    else:
        status='document_unclassified'
    return {'status':status,'signals':signals,
            'authentication_state':'login_redirect_observed' if status=='login_redirect' else 'unknown',
            'http_success_is_product_success':False,'quotes_verified':0,
            'retry_automatically':False,
            'cause_not_determined':['IP reputation','account restriction','browser fingerprint','login validity']}


def diagnose_probe(probe_path, html_path):
    probe_path,html_path=Path(probe_path),Path(html_path)
    probe=json.loads(probe_path.read_text(encoding='utf-8'))
    raw=html_path.read_bytes()
    digest=hashlib.sha256(raw).hexdigest()
    if digest!=probe['response_sha256']:
        raise ValueError('Retained response hash does not match probe')
    result=classify_document(raw.decode(probe.get('charset','utf-8'),errors='replace'),
                             probe['final_url'],probe['http_status'])
    return {**result,'source':'retained_probe_offline_analysis','fresh_capture':False,
            'probe_recorded_at':probe.get('recorded_at'),'cookies_sent':probe.get('cookies_sent'),
            'http_status':probe['http_status'],'response_bytes':len(raw),'response_sha256':digest,
            'probe_path':str(probe_path.resolve()),'html_path':str(html_path.resolve())}

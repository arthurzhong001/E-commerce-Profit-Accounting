"""Authenticated loopback bridge. No credentials or personal-browser profiles read."""
import json
import re
import secrets
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from ..pipeline import json_file
from .purchase_preview import save_purchase_diagnostic, save_purchase_preview
from .report import render


def serve(study, port=0, idle_minutes=45, reuse_connection=False, *, access_store):
    study.set_access_store(access_store)
    token=secrets.token_urlsafe(32)
    if reuse_connection:
        paired=json.loads((study.root/'浏览器连接文件.json').read_text(encoding='utf-8'))
        endpoint=urlsplit(paired['endpoint'])
        if (endpoint.scheme != 'http' or endpoint.hostname != '127.0.0.1' or not endpoint.port
                or endpoint.username or endpoint.password or endpoint.path or endpoint.query or endpoint.fragment
                or not isinstance(paired.get('token'), str) or len(paired['token']) < 24):
            raise ValueError('Invalid saved loopback pairing')
        port=endpoint.port;token=paired['token']
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass
        def allowed(self):
            origin=self.headers.get('Origin','')
            host=self.headers.get('Host','')
            return host=='127.0.0.1:'+str(self.server.server_port) and (
                not origin or re.fullmatch(r'chrome-extension://[a-p]{32}',origin))
        def answer(self,status,value):
            raw=json.dumps(value,ensure_ascii=False).encode()
            self.send_response(status)
            if self.allowed() and self.headers.get('Origin'):
                self.send_header('Access-Control-Allow-Origin',self.headers['Origin'])
                self.send_header('Vary','Origin')
            self.send_header('Content-Type','application/json; charset=utf-8')
            self.send_header('Content-Length',str(len(raw)))
            self.end_headers();self.wfile.write(raw)
        def do_OPTIONS(self):
            if not self.allowed():return self.answer(403,{'error':'origin_not_allowed'})
            self.send_response(204)
            self.send_header('Access-Control-Allow-Origin',self.headers.get('Origin',''))
            self.send_header('Access-Control-Allow-Headers','Content-Type,X-Study-Token')
            self.send_header('Access-Control-Allow-Methods','POST,GET,OPTIONS')
            self.end_headers()
        def authorized(self):
            return self.allowed() and secrets.compare_digest(self.headers.get('X-Study-Token',''),token)
        def do_GET(self):
            if not self.authorized():return self.answer(403,{'error':'not_paired'})
            if self.path!='/status':return self.answer(404,{'error':'unknown_path'})
            self.server.last_used=time.monotonic()
            self.answer(200,study.public_status())
        def do_POST(self):
            if not self.authorized():return self.answer(403,{'error':'not_paired'})
            if self.path not in ('/claim', '/result', '/access-block', '/release', '/purchase-preview', '/purchase-diagnostic'):
                return self.answer(404, {'error': 'unknown_path'})
            self.server.last_used=time.monotonic()
            try:
                length = int(self.headers.get('Content-Length', '0'))
                limit = 12_000_000 if self.path == '/result' else 65_536 if self.path in ('/purchase-preview', '/purchase-diagnostic') else 8192
                if not 0 < length <= limit:
                    raise ValueError('Invalid request size')
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError('Expected a request object')
                with study.lock:
                    if self.path == '/purchase-diagnostic':
                        result = save_purchase_diagnostic(study, body['capture'])
                    elif self.path == '/purchase-preview':
                        result = save_purchase_preview(study, body['capture'])
                    elif self.path == '/claim':
                        result = study.claim_page(body['url'], kind=body.get('kind'),
                                                  quote_probe=body.get('quote_probe'))
                    elif self.path == '/access-block':
                        result = study.record_access_block(body['url'], body['reason'])
                    else:
                        attempt = body['attempt']
                        if type(attempt) is not int or attempt < 1:
                            raise ValueError('A valid capture attempt is required')
                        if self.path == '/result':
                            if not isinstance(body['capture'], dict):
                                raise ValueError('Expected a capture object')
                            result = study.receive(body['task_id'], body['capture'],
                                                   channel='normal_browser_relay', attempt=attempt)
                        else:
                            study.release_task(body['task_id'], attempt)
                            result = study.public_status()
                    render(study)
            except (ValueError, KeyError, TypeError, StopIteration):
                return self.answer(400, {'error': 'invalid_page_capture_or_attempt'})
            self.answer(200, result)
    server=ThreadingHTTPServer(('127.0.0.1',port),Handler)
    server.timeout=1;server.last_used=time.monotonic()
    json_file(study.root/'浏览器连接文件.json',{'schema_version':'study-pairing-v1',
              'endpoint':'http://127.0.0.1:'+str(server.server_port),'token':token})
    render(study)
    print(json.dumps({'status':'waiting_for_manual_page_capture','connection_file':str(study.root/'浏览器连接文件.json'),
                      'report':str(study.root/'report.html'),'idle_timeout_minutes':idle_minutes},ensure_ascii=True),flush=True)
    try:
        while time.monotonic()-server.last_used<idle_minutes*60:
            server.handle_request()
    finally:
        server.server_close()

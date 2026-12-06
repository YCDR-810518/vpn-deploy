"""Hysteria 2 adapter. Auth, leases and usage share the existing agent ledger."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import sqlite3
import threading
import time
from urllib.request import Request, ProxyHandler, build_opener
from urllib.parse import urlsplit


class Hysteria:
    def __init__(self, config, database):
        self.config = config
        self.database = database
        self.opener = build_opener(ProxyHandler({}))
        api = urlsplit(config['hysteria_api'])
        if api.scheme != 'http' or api.hostname != '127.0.0.1' or api.path not in ('','/'):
            raise ValueError('Hysteria stats API must use loopback HTTP')
        self.server = None

    def request(self, path, body=None):
        request = Request(self.config['hysteria_api'].rstrip('/') + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={'Authorization':self.config['hysteria_api_secret'], 'Content-Type':'application/json'})
        with self.opener.open(request, timeout=3) as response:
            raw = response.read(4*1024*1024+1)
            if len(raw)>4*1024*1024:
                raise ValueError('Hysteria stats response too large')
            return json.loads(raw) if raw else None

    def users(self):
        with sqlite3.connect(self.database,timeout=3) as c:
            return {r[0] for r in c.execute('SELECT id FROM members WHERE enabled=1')}

    def add(self, identity, password, flow=''):
        # Authorization becomes visible when Agent.reconcile commits enabled=1.
        pass

    def remove(self, identity):
        self.request('/kick', [identity])

    def stats(self):
        data = self.request('/traffic')  # Never reset counters with clear=1.
        result = {}
        for identity, counters in data.items():
            for key, direction in [('tx','uplink'),('rx','downlink')]:
                value = counters.get(key)
                if not isinstance(value,int) or isinstance(value,bool) or value<0:
                    raise ValueError('Invalid Hysteria counter')
                result[f'user>>>{identity}>>>traffic>>>{direction}'] = value
        return result

    def authenticate(self, password):
        if not isinstance(password,str) or not 1<=len(password)<=200:
            return {'ok':False}
        with sqlite3.connect(self.database,timeout=2) as c:
            rows = c.execute('''SELECT id,uuid FROM members WHERE desired=1 AND enabled=1
                AND lease>? AND up+down<ceiling''', (int(time.time()),)).fetchall()
        for identity, expected in rows:
            if secrets.compare_digest(password, expected):
                return {'ok':True,'id':identity}
        return {'ok':False}

    def start_auth(self):
        adapter=self
        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                super().setup()
                self.connection.settimeout(3)
            def do_POST(self):
                result={'ok':False}
                try:
                    length=int(self.headers.get('Content-Length','0'))
                    if self.path!='/auth' or self.headers.get('Transfer-Encoding') or not 0<length<=4096:
                        self.send_error(400);return
                    payload=json.loads(self.rfile.read(length))
                    result=adapter.authenticate(payload.get('auth'))
                except (OSError,ValueError,AttributeError,sqlite3.Error):
                    pass  # Fail closed, never log passwords or request bodies.
                data=json.dumps(result).encode()
                self.send_response(200)
                self.send_header('Content-Type','application/json')
                self.send_header('Content-Length',str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            def log_message(self,*args):
                pass
        self.server=ThreadingHTTPServer(('127.0.0.1',int(self.config['hysteria_auth_port'])),Handler)
        self.server.daemon_threads=True
        threading.Thread(target=self.server.serve_forever,daemon=True).start()

    def close(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()

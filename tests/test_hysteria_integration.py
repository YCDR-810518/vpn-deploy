"""Real QUIC authentication, accounting, quota enforcement and stale-profile rejection."""
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import secrets
import ssl
import subprocess
import sys
import threading
import time

import httpx
import pytest
import yaml
from vpn_manager.agent import Agent
from vpn_manager.store import Store
from test_xray_integration import port,process,ready


def test_real_hysteria_download_meter_quota_revoke_resume_restart_and_lease(tmp_path):
 binary=os.environ.get('TEST_HYSTERIA')
 if not binary or not Path(binary).is_file():pytest.skip('Set TEST_HYSTERIA to verified official binary')
 udp,stats,auth,controller,clash,http=[port() for _ in range(6)]
 cert,key=tmp_path/'cert.pem',tmp_path/'key.pem'
 subprocess.run(['openssl','req','-x509','-newkey','ec','-pkeyopt','ec_paramgen_curve:prime256v1','-nodes',
  '-keyout',str(key),'-out',str(cert),'-days','1','-subj','/CN=test.invalid','-addext','subjectAltName=DNS:test.invalid'],check=True,capture_output=True)
 fp=hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).hexdigest()
 secret=secrets.token_urlsafe(32)
 server={'listen':f'127.0.0.1:{udp}','tls':{'cert':str(cert),'key':str(key)},
  'auth':{'type':'http','http':{'url':f'http://127.0.0.1:{auth}/auth'}},
  'trafficStats':{'listen':f'127.0.0.1:{stats}','secret':secret}}
 (tmp_path/'server.yaml').write_text(yaml.safe_dump(server))
 store=Store(tmp_path/'db');store.initialize(f'http://127.0.0.1:{controller}')
 code=store.create_node('local-hysteria2','hysteria2');store.group_set('test',['local-hysteria2'],True)
 config={'name':'local-hysteria2','protocol':'hysteria2','controller':f'http://127.0.0.1:{controller}',
  'database':str(tmp_path/'agent.db'),'enrollment':code,'pid_file':str(tmp_path/'pid'),
  'metadata':{'protocol':'hysteria2','server':'127.0.0.1','port':udp,'sni':'test.invalid','fingerprint':fp},
  'hysteria_api':f'http://127.0.0.1:{stats}','hysteria_api_secret':secret,'hysteria_auth_port':auth}
 (tmp_path/'agent.json').write_text(json.dumps(config))
 app=tmp_path/'api.py';app.write_text('import uvicorn\nfrom vpn_manager.api import create_app\nuvicorn.run(create_app('+repr(str(tmp_path/'db'))+'),host="127.0.0.1",port='+str(controller)+',access_log=False)')
 with process([sys.executable,str(app)],tmp_path/'controller.log'),process([binary,'server','-c',str(tmp_path/'server.yaml')],tmp_path/'hy2.log') as hy:
  ready(controller);ready(stats);(tmp_path/'pid').write_text(str(hy.pid))
  agent=Agent(tmp_path/'agent.json');agent.enroll();agent.xray.start_auth()
  origin=None
  try:
   agent.sample()
   link=store.create_subscription('c','test',30,128*1024)
   agent.sync();agent.sample();agent.sync()
   cfg,_=store.subscription_config(link.split('/s/')[1].split('/')[0])
   # Keep the loopback test origin behind Hysteria and avoid external rule downloads.
   cfg.pop('rule-providers', None)
   cfg['rules'] = ['MATCH,PROXY']
   identity=next(iter(agent.xray.users()))
   password=cfg['proxies'][0]['password']
   assert agent.xray.authenticate(password)=={'ok':True,'id':identity}
   cfg.update({'mixed-port':clash,'bind-address':'127.0.0.1','allow-lan':False,'mode':'rule','log-level':'silent'})
   (tmp_path/'client.yaml').write_text(yaml.safe_dump(cfg))
   class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
     payload=b'x'*262144
     self.send_response(200);self.send_header('Content-Length',str(len(payload)));self.end_headers();self.wfile.write(payload)
    def log_message(self,*args):pass
   origin=ThreadingHTTPServer(('127.0.0.1',http),Handler);threading.Thread(target=origin.serve_forever,daemon=True).start()
   def download(timeout=5):
    with httpx.Client(proxy=f'http://127.0.0.1:{clash}',trust_env=False,timeout=timeout) as client:
     return client.get(f'http://127.0.0.1:{http}/sample')
   with process(['/usr/bin/verge-mihomo','-d',str(tmp_path),'-f',str(tmp_path/'client.yaml')],tmp_path/'clash.log') as client_core:
    ready(clash)
    assert len(download().content)==262144
    agent.sample();agent.reconcile();agent.sync()
    with agent.transaction() as c:usage=dict(c.execute('SELECT up,down FROM members').fetchone())
    assert usage['down']>=262144 and usage['up']<usage['down']
    assert store.list_rows('subs')[0]['used']>=262144
    assert not agent.xray.authenticate(password)['ok']
    with httpx.Client(trust_env=False) as client:assert client.get(link).status_code==403
    try:response=download(3)
    except httpx.HTTPError:response=None
    assert response is None or response.status_code>=400
    store.change_subscription('c','add-quota',4*1024*1024)
    agent.sync();agent.sample();agent.sync()
    assert agent.xray.authenticate(password)['ok']
    assert len(download().content)==262144
    # Agent restart retains cumulative traffic and re-obtains a current lease.
    agent.xray.close();agent=Agent(tmp_path/'agent.json');agent.xray.start_auth()
    agent.sample();agent.sync();agent.sample();agent.sync()
    assert agent.xray.authenticate(password)['ok']
    assert store.list_rows('subs')[0]['used']>=524288
    # A real server restart resets raw counters, never the durable cumulative ledger.
    agent.sample();agent.sync()
    previous_used=store.list_rows('subs')[0]['used']
    hy.terminate();hy.wait(timeout=4)
    with process([binary,'server','-c',str(tmp_path/'server.yaml')],tmp_path/'hy2-restart.log') as restarted:
     ready(stats);(tmp_path/'pid').write_text(str(restarted.pid))
     agent.sample();agent.sync();agent.sample();agent.sync()
     assert store.list_rows('subs')[0]['used']>=previous_used
     # A cached QUIC connection can await its idle timeout after server restart.
     # Establish a fresh client to validate accounting across process epochs.
     client_core.terminate();client_core.wait(timeout=4)
     with process(['/usr/bin/verge-mihomo','-d',str(tmp_path),'-f',str(tmp_path/'client.yaml')],tmp_path/'client-restart.log'):
      ready(clash)
      assert len(download().content)==262144
      agent.sample();agent.sync()
      assert store.list_rows('subs')[0]['used']>=previous_used+262144
      # Controller outage cannot extend the authorization lease.
      agent.reconcile(now=int(time.time())+121)
      assert not agent.xray.authenticate(password)['ok']
      try:response=download(3)
      except httpx.HTTPError:response=None
      assert response is None or response.status_code>=400
  finally:
   agent.xray.close()
   if origin:origin.shutdown();origin.server_close()

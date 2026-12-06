"""Run actual Xray and mihomo against local HTTP endpoints, without Internet traffic."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import threading
import time
import zipfile

import httpx
import pytest
import yaml

from vpn_manager.agent import Agent
from vpn_manager.store import Store


def port():
    with socket.socket() as s:
        s.bind(('127.0.0.1',0)); return s.getsockname()[1]


@contextmanager
def process(command, log_path):
    with log_path.open('w') as log:
        child=subprocess.Popen(command,stdout=log,stderr=subprocess.STDOUT)
        try: yield child
        finally:
            child.terminate()
            try: child.wait(timeout=4)
            except subprocess.TimeoutExpired: child.kill(); child.wait()


def ready(number):
    for _ in range(60):
        try:
            with socket.create_connection(('127.0.0.1',number),timeout=.2): return
        except OSError: time.sleep(.1)
    raise AssertionError('Local process did not start')


def test_real_xray_registration_traffic_quota_and_old_profile_revocation(tmp_path):
    binary=os.environ.get('TEST_XRAY')
    mihomo=os.environ.get('TEST_MIHOMO','/usr/bin/verge-mihomo')
    if not binary or not Path(binary).is_file() or not Path(mihomo).is_file():
        pytest.skip('Set TEST_XRAY to the verified Xray 25.9.11 binary')
    api_port,proxy_port,controller_port,clash_port,http_port=[port() for _ in range(5)]
    db=tmp_path/'controller.sqlite3'
    store=Store(db); store.initialize('http://127.0.0.1:'+str(controller_port))
    code=store.create_node('tokyo'); store.group_set('test',['tokyo'],True)
    config={'api':{'tag':'api','services':['HandlerService','StatsService']},'stats':{},
        'policy':{'levels':{'0':{'statsUserUplink':True,'statsUserDownlink':True}}},
        'inbounds':[{'tag':'test-vless','listen':'127.0.0.1','port':proxy_port,'protocol':'vless',
                    'settings':{'clients':[],'decryption':'none'}},
                    {'tag':'api','listen':'127.0.0.1','port':api_port,'protocol':'dokodemo-door','settings':{'address':'127.0.0.1'}}],
        'outbounds':[{'protocol':'freedom','tag':'direct'}],
        'routing':{'rules':[{'type':'field','inboundTag':['api'],'outboundTag':'api'}]}}
    (tmp_path/'xray.json').write_text(json.dumps(config))
    agent_config={'name':'tokyo','controller':'http://127.0.0.1:'+str(controller_port),
        'database':str(tmp_path/'agent.db'),'enrollment':code,'inbound_tag':'test-vless','xray_api':f'127.0.0.1:{api_port}',
        'pid_file':str(tmp_path/'pid'),'metadata':{'server':'127.0.0.1','port':proxy_port,'sni':'example.com','public_key':'A'*43,'short_id':'00112233'}}
    (tmp_path/'agent.json').write_text(json.dumps(agent_config))
    app_script=tmp_path/'start_api.py'
    app_script.write_text('import uvicorn\nfrom vpn_manager.api import create_app\nuvicorn.run(create_app('+repr(str(db))+'),host="127.0.0.1",port='+str(controller_port)+',access_log=False)\n')
    import sys
    with process([binary,'run','-config',str(tmp_path/'xray.json')],tmp_path/'xray.log') as xray, process([sys.executable,str(app_script)],tmp_path/'controller.log'):
        ready(api_port); ready(controller_port)
        (tmp_path/'pid').write_text(str(xray.pid))
        agent=Agent(tmp_path/'agent.json'); agent.enroll(); agent.sample()
        link=store.create_subscription('c1','test',30,128*1024)
        agent.sync(); agent.sample(); agent.sync()
        member=next(iter(agent.xray.users()))
        assert member.startswith('vpn_')
        assert httpx.get(link).status_code==200
        private_uuid=store.subscription_config(link.split('/s/')[1].split('/')[0])[0]['proxies'][0]['uuid']
        clash={'mixed-port':clash_port,'allow-lan':False,'bind-address':'127.0.0.1','mode':'rule',
               'proxies':[{'name':'test','type':'vless','server':'127.0.0.1','port':proxy_port,'uuid':private_uuid,'tls':False,'network':'tcp'}],
               'proxy-groups':[{'name':'PROXY','type':'select','proxies':['test']}],'rules':['MATCH,PROXY']}
        (tmp_path/'clash.yaml').write_text(yaml.safe_dump(clash))
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                payload=b'x'*262144
                self.send_response(200); self.send_header('Content-Length',str(len(payload))); self.end_headers(); self.wfile.write(payload)
            def log_message(self,*args): pass
        server=ThreadingHTTPServer(('127.0.0.1',http_port),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        try:
            with process([mihomo,'-d',str(tmp_path),'-f',str(tmp_path/'clash.yaml')],tmp_path/'clash.log'):
                ready(clash_port)
                with httpx.Client(proxy=f'http://127.0.0.1:{clash_port}',trust_env=False,timeout=6) as client:
                    response=client.get(f'http://127.0.0.1:{http_port}/sample')
                assert len(response.content)==262144
                agent.sample(); agent.reconcile(); agent.sync()
                assert store.list_rows('subs')[0]['used']>=262144
                assert member not in agent.xray.users()
                with httpx.Client(proxy=f'http://127.0.0.1:{clash_port}',trust_env=False,timeout=3) as client:
                    try: failed=client.get(f'http://127.0.0.1:{http_port}/old')
                    except httpx.HTTPError: failed=None
                assert failed is None or failed.status_code>=400
                assert httpx.get(link).status_code==403
                store.change_subscription('c1','add-quota',1024*1024)
                agent.sync(); agent.sample(); agent.sync()
                assert member in agent.xray.users()
                # Management outage lease expiry revokes runtime users without rotating UUIDs.
                agent.reconcile(now=int(time.time())+121)
                assert member not in agent.xray.users()
        finally:
            server.shutdown(); server.server_close(); thread.join()

def test_actual_xray_blocks_client_access_to_loopback_management(tmp_path):
    from vpn_manager.adopt import protect_management
    from vpn_manager.xray import Xray
    import uuid
    binary=os.environ.get('TEST_XRAY')
    if not binary:pytest.skip('Set TEST_XRAY')
    api_port,proxy_port,clash_port,http_port=[port() for _ in range(4)]
    cfg={'api':{'tag':'api','services':['HandlerService','StatsService']},'stats':{},
         'inbounds':[{'tag':'public-vless','listen':'127.0.0.1','port':proxy_port,'protocol':'vless','settings':{'clients':[],'decryption':'none'}},
                     {'tag':'api','listen':'127.0.0.1','port':api_port,'protocol':'dokodemo-door','settings':{'address':'127.0.0.1'}}],
         'outbounds':[{'protocol':'freedom','tag':'direct'}],
         'routing':{'rules':[{'type':'field','inboundTag':['api'],'outboundTag':'api'}]}}
    protect_management(cfg,'public-vless');(tmp_path/'xray.json').write_text(json.dumps(cfg))
    identity='vpn_'+uuid.uuid4().hex;credential=str(uuid.uuid4())
    clash={'mixed-port':clash_port,'bind-address':'127.0.0.1','allow-lan':False,'mode':'rule','proxies':[{
        'name':'v','type':'vless','server':'127.0.0.1','port':proxy_port,'uuid':credential,'tls':False}],
        'proxy-groups':[{'name':'P','type':'select','proxies':['v']}],'rules':['MATCH,P']}
    (tmp_path/'clash.yaml').write_text(yaml.safe_dump(clash));hits=[]
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):hits.append(1);self.send_response(200);self.end_headers()
        def log_message(self,*args):pass
    origin=ThreadingHTTPServer(('127.0.0.1',http_port),Handler)
    threading.Thread(target=origin.serve_forever,daemon=True).start()
    try:
        with process([binary,'run','-config',str(tmp_path/'xray.json')],tmp_path/'xray.log'):
            ready(api_port);api=Xray(f'127.0.0.1:{api_port}','public-vless');api.add(identity,credential)
            with process(['/usr/bin/verge-mihomo','-d',str(tmp_path),'-f',str(tmp_path/'clash.yaml')],tmp_path/'clash.log'):
                ready(clash_port)
                for host in ('127.0.0.1','localhost'):
                    with httpx.Client(proxy=f'http://127.0.0.1:{clash_port}',trust_env=False,timeout=3) as client:
                        try:response=client.get(f'http://{host}:{http_port}/private')
                        except httpx.HTTPError:response=None
                        assert response is None or response.status_code>=400
                assert not hits
                assert identity in api.users()  # Dedicated management inbound still works.
    finally:origin.shutdown();origin.server_close()

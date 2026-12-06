import curses
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from vpn_manager.api import Metadata
from vpn_manager.hysteria import Hysteria
from vpn_manager.store import Store,GRANT_BYTES
from vpn_manager.tui import PickModal

V={'server':'192.0.2.1','port':443,'sni':'www.example.com','public_key':'A'*43,'short_id':'00'}
H={'protocol':'hysteria2','server':'192.0.2.1','port':443,'sni':'hy2.example.com','fingerprint':'AA:'*31+'AA'}

def test_mixed_protocol_same_ip_rename_and_shared_quota(tmp_path):
 s=Store(tmp_path/'store.db');s.initialize('https://sub.example.com')
 for n,m in [('tokyo',V),('tokyo-hysteria2',H)]:
  code=s.create_node(n,m.get('protocol','vless'));s.enroll(n,code,m,n*20)
 s.group_set('all',['tokyo','tokyo-hysteria2'],True)
 link=s.create_subscription('c','all',30,GRANT_BYTES*4)
 replies={}
 for n in ('tokyo','tokyo-hysteria2'):
  entry=s.sync(n,n*20,{'seq':1,'usage':[],'error':''})['members'][0]
  replies[n]=entry
  s.sync(n,n*20,{'seq':2,'usage':[{'id':entry['id'],'up':10,'down':100,'enabled':True,'revision':1}],'error':''})
 assert s.list_rows('subs')[0]['used']==220
 before=replies['tokyo']
 s.rename_node('tokyo','tokyo-vless')
 after=s.sync('tokyo-vless','tokyo'*20,{'seq':3,'usage':[],'error':''})['members'][0]
 assert before['id']==after['id'] and before['uuid']==after['uuid'] and after['ceiling']==before['ceiling']
 cfg,_=s.subscription_config(link.split('/s/')[1].split('/')[0])
 assert {p['name'] for p in cfg['proxies']}=={'tokyo-vless','tokyo-hysteria2'}
 assert {p['type'] for p in cfg['proxies']}=={'vless','hysteria2'}
 hp=next(p for p in cfg['proxies'] if p['type']=='hysteria2')
 assert hp['password']==replies['tokyo-hysteria2']['uuid'] and not hp['skip-cert-verify']
 s.change_subscription('c','suspend')
 assert not s.sync('tokyo-hysteria2','tokyo-hysteria2'*20,{'seq':3,'usage':[],'error':''})['members'][0]['enabled']
 assert s.list_rows('subs')[0]['used']==220
 with s.transaction(False) as c:assert not c.execute('PRAGMA foreign_key_check').fetchall()

def test_metadata_protocol_validation_and_enrollment_mismatch(tmp_path):
 assert Metadata(**V).protocol=='vless'
 assert Metadata(**H).protocol=='hysteria2'
 with pytest.raises(ValidationError):Metadata(**(H|{'fingerprint':''}))
 s=Store(tmp_path/'db');s.initialize('https://sub.example.com')
 code=s.create_node('h','hysteria2')
 with pytest.raises(ValueError):s.enroll('h',code,V,'secret'*10)

def test_auth_fails_closed_for_expired_over_quota_or_disabled(tmp_path):
 path=tmp_path/'agent.db'
 with sqlite3.connect(path) as c:
  c.execute('CREATE TABLE members(id TEXT,uuid TEXT,desired INTEGER,enabled INTEGER,lease INTEGER,up INTEGER,down INTEGER,ceiling INTEGER)')
  c.execute('INSERT INTO members VALUES(?,?,1,1,?,0,0,100)',('vpn_'+'a'*32,'pw',int(time.time())+60))
 a=Hysteria({'hysteria_api':'http://127.0.0.1:10000','hysteria_api_secret':'x'},path)
 assert a.authenticate('pw')['ok'] and not a.authenticate('wrong')['ok']
 for update in ['lease=0','up=100','enabled=0','desired=0']:
  with sqlite3.connect(path) as c:
   c.execute('UPDATE members SET lease=?,up=0,desired=1,enabled=1',(int(time.time())+60,))
   c.execute('UPDATE members SET '+update)
  assert not a.authenticate('pw')['ok']

def test_picker_filter_keeps_hidden_selection_and_bulk_operations():
 choices=[{'id':'tokyo-vless','label':'tokyo VLESS'},{'id':'hk-hysteria2','label':'hk Hysteria2'}]
 saved=[];p=PickModal('test',choices,saved.append)
 app=SimpleNamespace(modal=p)
 p.handle(' ',app)
 p.handle('h',app);p.handle('k',app);p.handle('\x01',app)
 assert p.selected=={'tokyo-vless','hk-hysteria2'}
 p.handle('\x0e',app)
 assert p.selected=={'tokyo-vless'}
 p.handle('\n',app)
 assert saved==[['tokyo-vless']] and app.modal is None
 p=PickModal('test',choices,saved.append);app.modal=p
 p.handle('\n',app);assert p.error and app.modal is p
 p.handle('\x1b',app);assert app.modal is None and len(saved)==1

@pytest.mark.parametrize('width,height',[(40,10),(80,24),(140,40)])
def test_picker_draw_selection_after_filter_and_resize(width,height):
 p=PickModal('选择节点',[{'id':str(i),'label':f'tokyo-{i}-hysteria2'} for i in range(30)],lambda x:None)
 p.index=29;p.offset=29
 class App:
  palette=SimpleNamespace(get=lambda n:0)
  def draw_box(self,*args):pass
  def put(self,y,x,*args):assert 0<=y<self.height and 0<=x<self.width
 app=App();app.width=width;app.height=height
 p.draw(app)
 p.query='tokyo-2-';p.draw(app)
 assert p.index==0 and p.offset==0

def test_reissue_keeps_current_agent_until_new_enrollment(tmp_path):
 s=Store(tmp_path/'db');s.initialize('https://sub.example.com')
 code=s.create_node('node');s.enroll('node',code,V,'old'*20)
 next_code=s.reissue_node('node')
 s.sync('node','old'*20,{'seq':1,'usage':[],'error':''})
 s.enroll('node',next_code,V,'new'*20)
 with pytest.raises(PermissionError):s.sync('node','old'*20,{'seq':2,'usage':[],'error':''})
 s.sync('node','new'*20,{'seq':2,'usage':[],'error':''})

def test_private_network_isolation_is_scoped_to_public_inbound_and_idempotent():
 from vpn_manager.adopt import protect_management
 cfg={'outbounds':[{'protocol':'freedom','tag':'direct'}],
      'routing':{'rules':[{'type':'field','inboundTag':['vpn-management'],'outboundTag':'vpn-management'}]}}
 protect_management(cfg,'vpn-reality');protect_management(cfg,'vpn-reality')
 assert len(cfg['routing']['rules'])==3
 assert 'domain:localhost' in cfg['routing']['rules'][0]['domain']
 rule=cfg['routing']['rules'][1]
 assert rule['inboundTag']==['vpn-reality'] and '127.0.0.0/8' in rule['ip']
 assert cfg['routing']['rules'][2]['outboundTag']=='vpn-management'
 assert cfg['routing']['domainStrategy']=='IPIfNonMatch'

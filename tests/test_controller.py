from concurrent.futures import ThreadPoolExecutor
import json
import time

from fastapi.testclient import TestClient
import pytest
import yaml

from vpn_manager.api import create_app
from vpn_manager.store import Store, GRANT_BYTES

META={'server':'192.0.2.1','port':443,'sni':'example.com','public_key':'A'*43,'short_id':'00112233'}


@pytest.fixture
def system(tmp_path):
    path=tmp_path/'controller.sqlite3'
    store=Store(path); store.initialize('https://sub.example.com')
    for node in ('tokyo','hk'):
        enrollment=store.create_node(node)
        store.enroll(node,enrollment,META,node*20)
    store.group_set('all',['tokyo','hk'],create=True)
    return store,TestClient(create_app(path))


def report(store,node,seq,usage=None):
    return store.sync(node,node*20,{'seq':seq,'usage':usage or [],'error':''})


def test_cross_node_quota_is_reserved_atomically_and_duplicate_reports_dont_regrant(system):
    store,_=system
    store.create_subscription('c1','all',30,GRANT_BYTES)
    with ThreadPoolExecutor(2) as executor:
        results=list(executor.map(lambda n:report(store,n,1),('tokyo','hk')))
    assert sum(r['members'][0]['ceiling'] for r in results)==GRANT_BYTES
    granted=next(node for node,r in zip(('tokyo','hk'),results) if r['members'][0]['ceiling'])
    before=report(store,granted,1)['members'][0]
    again=report(store,granted,1)['members'][0]
    assert before['ceiling']==again['ceiling']==GRANT_BYTES


def test_usage_idempotence_authorization_and_token_rotation(system):
    store,client=system
    link=store.create_subscription('c1','all',30,2*GRANT_BYTES)
    route='/s/'+link.split('/s/')[1]
    assert client.get(route).status_code==503
    member=report(store,'tokyo',1)['members'][0]
    sample={'id':member['id'],'up':1200,'down':3400,'enabled':True,'revision':member['revision']}
    report(store,'tokyo',2,[sample]); report(store,'tokyo',2,[sample])
    assert store.list_rows('subs')[0]['used']==4600
    response=client.get(route)
    assert response.status_code==200
    config = yaml.safe_load(response.text)
    assert config['proxies'][0]['uuid'] == member['uuid']
    assert config['proxy-groups'] == [{'name': 'PROXY', 'type': 'select', 'proxies': ['tokyo']}]
    assert config['rules'] == [
        'DOMAIN-SUFFIX,kucoin.eu,PROXY',
        'DOMAIN-SUFFIX,upbit.com,PROXY',
        'DOMAIN-SUFFIX,upbit.co.id,PROXY',
        'RULE-SET,crypto,PROXY',
        'RULE-SET,private-ip,DIRECT,no-resolve',
        'RULE-SET,cn-domain,DIRECT',
        'RULE-SET,cn-ip,DIRECT,no-resolve',
        'MATCH,PROXY',
    ]
    assert {name: provider['behavior'] for name, provider in config['rule-providers'].items()} == {
        'crypto': 'domain', 'private-ip': 'ipcidr', 'cn-domain': 'domain', 'cn-ip': 'ipcidr',
    }
    for provider in config['rule-providers'].values():
        assert provider['type'] == 'http'
        assert provider['format'] == 'mrs'
        assert provider['proxy'] == 'PROXY'
        assert provider['interval'] == 86400
    assert response.headers['cache-control']=='no-store'
    assert 'upload=1200' in response.headers['subscription-userinfo']
    next_link=store.change_subscription('c1','rotate-link')
    assert client.get(route).status_code==403
    assert client.get('/s/'+next_link.split('/s/')[1]).status_code==200
    regressed=sample|{'up':0}
    with pytest.raises(ValueError): report(store,'tokyo',3,[regressed])
    assert store.list_rows('subs')[0]['used']==4600


def test_suspension_revokes_all_members_and_keeps_unconfirmed_reservations(system):
    store,_=system
    store.create_subscription('c1','all',30,GRANT_BYTES)
    member=report(store,'tokyo',1)['members'][0]
    store.change_subscription('c1','suspend')
    decision=report(store,'tokyo',2)['members'][0]
    assert not decision['enabled']
    assert decision['ceiling']==member['ceiling']
    store.change_subscription('c1','resume')
    assert report(store,'tokyo',3)['members'][0]['enabled']
    store.revoke_node('tokyo')
    assert not report(store,'tokyo',4)['members'][0]['enabled']


def test_group_changes_and_credential_rotation_never_reuse_old_uuid(system):
    store,_=system
    store.create_subscription('c1','all',30,3*GRANT_BYTES)
    old=report(store,'tokyo',1)['members'][0]
    store.change_subscription('c1','rotate-credentials')
    members=report(store,'tokyo',2)['members']
    assert len(members)==2 and not members[0]['enabled']
    assert members[1]['uuid']!=old['uuid']
    store.group_set('all',['hk'])
    assert not any(m['enabled'] for m in report(store,'tokyo',3)['members'])
    assert report(store,'hk',1)['members'][0]['enabled']

def test_delete_revokes_cached_members_without_interrupting_other_subscriptions(system):
    store, client = system
    deleted_link = store.create_subscription('deleted', 'all', 30, 2 * GRANT_BYTES)
    other_link = store.create_subscription('other', 'all', 30, 2 * GRANT_BYTES)
    initial = {m['id']: m for m in report(store, 'tokyo', 1)['members']}
    with store.transaction(False) as c:
        member_ids = dict(c.execute('SELECT subscription,id FROM members WHERE node=?', ('tokyo',)))
    deleted, other = (initial[member_ids[name]] for name in ('deleted', 'other'))
    deleted_usage = {'id': deleted['id'], 'up': 17, 'down': 32, 'enabled': True,
                     'revision': deleted['revision']}
    other_usage = {'id': other['id'], 'up': 0, 'down': 0, 'enabled': True,
                   'revision': other['revision']}
    report(store, 'tokyo', 2, [deleted_usage, other_usage])
    with pytest.raises(ValueError, match='先按 s 停用'):
        store.prepare_subscription_deletion('deleted')

    store.change_subscription('deleted', 'suspend')
    version = store.prepare_subscription_deletion('deleted')
    store.delete_subscription('deleted', version)
    assert [row['name'] for row in store.list_rows('subs')] == ['other']
    assert client.get('/s/' + deleted_link.split('/s/')[1]).status_code == 403
    assert client.get('/s/' + other_link.split('/s/')[1]).status_code == 200
    latest = store.list_rows('audit')[0]
    assert latest['action'] == 'sub.delete'
    assert json.loads(latest['detail']) == {'name': 'deleted', 'group': 'all', 'upload': 17, 'download': 32}

    store.rename_node('tokyo', 'tokyo-vless')
    response = store.sync('tokyo-vless', 'tokyo' * 20, {
        'seq': 3, 'usage': [deleted_usage, other_usage], 'error': '',
    })
    decisions = {member['id']: member for member in response['members']}
    revoked = decisions[deleted['id']]
    assert (revoked['enabled'], revoked['uuid'], revoked['lease_until']) == (False, '', response['server_time'])
    assert decisions[other['id']]['enabled']
    with pytest.raises(ValueError, match='Unknown member'):
        report(store, 'hk', 1, [deleted_usage])

def test_delete_confirmation_expires_when_subscription_changes_or_is_recreated(system):
    store, _ = system
    store.create_subscription('c1', 'all', 30, GRANT_BYTES)
    store.change_subscription('c1', 'suspend')
    version = store.prepare_subscription_deletion('c1')
    store.change_subscription('c1', 'resume')
    with pytest.raises(ValueError, match='已变化'):
        store.delete_subscription('c1', version)
    store.change_subscription('c1', 'suspend')
    store.delete_subscription('c1', store.prepare_subscription_deletion('c1'))
    store.create_subscription('c1', 'all', 30, GRANT_BYTES)
    store.change_subscription('c1', 'suspend')
    with pytest.raises(ValueError, match='已变化'):
        store.delete_subscription('c1', version)
    assert store.list_rows('subs')[0]['name'] == 'c1'


def test_api_auth_body_validation_and_single_use_enrollment(system):
    store,client=system
    assert client.post('/agent/tokyo/sync',json={'seq':1,'usage':[]}).status_code==401
    assert client.post('/agent/hk/sync',headers={'Authorization':'Bearer '+('tokyo'*20)},json={'seq':1,'usage':[]}).status_code==403
    code=store.create_node('sg')
    body={'name':'sg','enrollment':code,'node_secret':'secret'*8,'metadata':META}
    assert client.post('/agent/enroll',json=body).status_code==200
    assert client.post('/agent/enroll',json=body).status_code==200  # retry lost response
    assert client.post('/agent/enroll',json=body|{'node_secret':'different'*8}).status_code==403
    assert client.post('/agent/tokyo/sync',json={'seq':-1,'usage':[]}).status_code==422
    assert client.post('/agent/tokyo/sync',content=b'x'*(1024*1024+1)).status_code==413


def test_quota_expiry_renewal_and_online_backup(system,tmp_path):
    store,_=system
    store.create_subscription('c1','all',1,100)
    member=report(store,'tokyo',1)['members'][0]
    report(store,'tokyo',2,[{'id':member['id'],'up':30,'down':70,'enabled':True,'revision':1}])
    assert not report(store,'tokyo',3)['members'][0]['enabled']
    store.change_subscription('c1','add-quota',100)
    assert report(store,'tokyo',4)['members'][0]['enabled']
    with store.transaction() as c: c.execute('UPDATE subscriptions SET expires=?',(int(time.time())-1,))
    assert not report(store,'tokyo',5)['members'][0]['enabled']
    store.change_subscription('c1','renew',30)
    assert report(store,'tokyo',6)['members'][0]['enabled']
    backup=tmp_path/'backup.db'
    store.backup(backup)
    assert Store(backup).list_rows('subs')==store.list_rows('subs')
    assert backup.stat().st_mode&0o777==0o600
    with pytest.raises(FileExistsError): store.backup(backup)

"""Durable controller state, serialized allocation and idempotent usage reports."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time
import uuid

GIB = 1024**3
GRANT_BYTES = 8 * 1024**2
LEASE_SECONDS = 120


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Store:
    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def transaction(self, write=True):
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA foreign_keys=ON')
        connection.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize(self, public_url):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with sqlite3.connect(self.path) as c:
            c.execute('PRAGMA journal_mode=WAL')
            c.executescript('''
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS nodes(
                    name TEXT PRIMARY KEY, enrollment_hash TEXT UNIQUE, enrollment_until INTEGER,
                    key_hash TEXT UNIQUE, enabled INTEGER NOT NULL DEFAULT 1,
                    metadata TEXT NOT NULL DEFAULT '{}', last_seen INTEGER, report_seq INTEGER DEFAULT -1,
                    confirmed_revision INTEGER DEFAULT 0, error TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS groups(name TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS group_nodes(
                    group_name TEXT REFERENCES groups(name), node TEXT REFERENCES nodes(name),
                    PRIMARY KEY(group_name,node));
                CREATE TABLE IF NOT EXISTS subscriptions(
                    name TEXT PRIMARY KEY, group_name TEXT NOT NULL REFERENCES groups(name),
                    token_hash TEXT UNIQUE NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                    expires INTEGER NOT NULL, quota INTEGER NOT NULL CHECK(quota>=0),
                    revision INTEGER NOT NULL DEFAULT 1);
                CREATE TABLE IF NOT EXISTS members(
                    id TEXT PRIMARY KEY, subscription TEXT NOT NULL REFERENCES subscriptions(name),
                    node TEXT NOT NULL REFERENCES nodes(name), uuid TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1, up INTEGER NOT NULL DEFAULT 0,
                    down INTEGER NOT NULL DEFAULT 0, ceiling INTEGER NOT NULL DEFAULT 0,
                    confirmed_enabled INTEGER NOT NULL DEFAULT 0, confirmed_revision INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS deleted_members(
                    id TEXT PRIMARY KEY, node TEXT NOT NULL REFERENCES nodes(name));
                CREATE TABLE IF NOT EXISTS audit(
                    id INTEGER PRIMARY KEY, at INTEGER NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL);
            ''')
            c.execute("INSERT OR IGNORE INTO settings VALUES('schema','1')")
            version = c.execute("SELECT value FROM settings WHERE key='schema'").fetchone()[0]
            if version != '1':
                raise ValueError('Unsupported database schema')
            c.execute("INSERT INTO settings VALUES('public_url',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (public_url.rstrip('/'),))
        os.chmod(self.path, 0o600)

    @staticmethod
    def audit(c, action, detail):
        c.execute('INSERT INTO audit(at,action,detail) VALUES(?,?,?)',
                  (int(time.time()), action, json.dumps(detail, ensure_ascii=False)))

    def create_node(self, name, protocol='vless'):
        if protocol not in ('vless', 'hysteria2'):
            raise ValueError('Unsupported protocol')
        token = secrets.token_urlsafe(32)
        with self.transaction() as c:
            c.execute('INSERT INTO nodes(name,enrollment_hash,enrollment_until,metadata) VALUES(?,?,?,?)',
                      (name, digest(token), int(time.time()) + 900, json.dumps({'protocol':protocol})))
            self.audit(c, 'node.create', {'name': name})
        return token

    def rename_node(self, old, new):
        """Keep credentials, sequence, usage and group membership while renaming."""
        with self.transaction() as c:
            c.execute('PRAGMA defer_foreign_keys=ON')
            if not c.execute('UPDATE nodes SET name=? WHERE name=?', (new, old)).rowcount:
                raise ValueError('Unknown node')
            c.execute('UPDATE group_nodes SET node=? WHERE node=?', (new, old))
            c.execute('UPDATE members SET node=? WHERE node=?', (new, old))
            c.execute('UPDATE deleted_members SET node=? WHERE node=?', (new, old))
            self.audit(c, 'node.rename', {'old':old,'new':new})

    def reissue_node(self, name):
        token=secrets.token_urlsafe(32)
        with self.transaction() as c:
            if not c.execute('UPDATE nodes SET enrollment_hash=?,enrollment_until=?,enabled=1 WHERE name=?',
                             (digest(token),int(time.time())+900,name)).rowcount:
                raise ValueError('Unknown node')
            self.audit(c,'node.reissue',{'name':name})
        return token

    def enroll(self, name, enrollment, metadata, node_secret):
        with self.transaction() as c:
            node = c.execute('SELECT * FROM nodes WHERE name=?', (name,)).fetchone()
            if not node or not node['enabled']:
                raise ValueError('Invalid enrollment')
            if json.loads(node['metadata']).get('protocol', 'vless') != metadata.get('protocol', 'vless'):
                raise ValueError('Enrollment protocol mismatch')
            # A retry after a lost successful response can use the same agent-generated secret.
            if node['key_hash'] and secrets.compare_digest(node['key_hash'], digest(node_secret)):
                return
            if (node['enrollment_hash'] != digest(enrollment) or
                    not node['enrollment_until'] or node['enrollment_until'] < time.time()):
                raise ValueError('Invalid or expired enrollment')
            c.execute('UPDATE nodes SET key_hash=?, enrollment_hash=NULL, enrollment_until=NULL, metadata=? WHERE name=?',
                      (digest(node_secret), json.dumps(metadata), name))
            self.audit(c, 'node.enroll', {'name': name})

    def group_set(self, name, nodes, create=False):
        with self.transaction() as c:
            if create:
                c.execute('INSERT INTO groups(name) VALUES(?)', (name,))
            if not c.execute('SELECT 1 FROM groups WHERE name=?', (name,)).fetchone():
                raise ValueError('Unknown group')
            for node in nodes:
                if not c.execute('SELECT 1 FROM nodes WHERE name=? AND enabled=1', (node,)).fetchone():
                    raise ValueError(f'Unknown or disabled node {node}')
            c.execute('DELETE FROM group_nodes WHERE group_name=?', (name,))
            c.executemany('INSERT INTO group_nodes VALUES(?,?)', [(name,n) for n in set(nodes)])
            c.execute('UPDATE subscriptions SET revision=revision+1 WHERE group_name=?', (name,))
            self.audit(c, 'group.set', {'name':name, 'nodes':nodes})

    def create_subscription(self, name, group, days, quota):
        token = secrets.token_urlsafe(32)
        with self.transaction() as c:
            c.execute('INSERT INTO subscriptions(name,group_name,token_hash,expires,quota) VALUES(?,?,?,?,?)',
                      (name, group, digest(token), int(time.time())+days*86400, quota))
            self.audit(c, 'sub.create', {'name':name,'group':group,'days':days,'quota':quota})
        return self.link(token)

    def link(self, token):
        with self.transaction(False) as c:
            base = c.execute("SELECT value FROM settings WHERE key='public_url'").fetchone()[0]
        return base + '/s/' + token + '/clash.yaml'

    def change_subscription(self, name, action, amount=None):
        token = None
        with self.transaction() as c:
            sub = c.execute('SELECT * FROM subscriptions WHERE name=?', (name,)).fetchone()
            if not sub:
                raise ValueError('Unknown subscription')
            if action in ('suspend', 'resume'):
                c.execute('UPDATE subscriptions SET enabled=?,revision=revision+1 WHERE name=?', (int(action=='resume'),name))
            elif action == 'renew':
                c.execute('UPDATE subscriptions SET expires=?,revision=revision+1 WHERE name=?',
                          (max(int(time.time()),sub['expires'])+amount*86400,name))
            elif action == 'add-quota':
                c.execute('UPDATE subscriptions SET quota=quota+?,revision=revision+1 WHERE name=?', (amount,name))
            elif action == 'rotate-link':
                token = secrets.token_urlsafe(32)
                c.execute('UPDATE subscriptions SET token_hash=? WHERE name=?', (digest(token),name))
            elif action == 'rotate-credentials':
                c.execute('UPDATE members SET active=0 WHERE subscription=?', (name,))
                c.execute('UPDATE subscriptions SET revision=revision+1 WHERE name=?', (name,))
            else:
                raise ValueError('Unknown operation')
            self.audit(c, 'sub.'+action, {'name':name,'amount':amount})
        return self.link(token) if token else None

    def prepare_subscription_deletion(self, name):
        with self.transaction(False) as c:
            sub = c.execute('SELECT enabled,token_hash,revision FROM subscriptions WHERE name=?', (name,)).fetchone()
        if not sub:
            raise ValueError('订阅已不存在，请刷新列表')
        if sub['enabled']:
            raise ValueError('请先按 s 停用订阅')
        return sub['token_hash'], sub['revision']

    def delete_subscription(self, name, expected_version):
        with self.transaction() as c:
            sub = c.execute('SELECT group_name,enabled,token_hash,revision FROM subscriptions WHERE name=?',
                            (name,)).fetchone()
            if not sub or (sub['token_hash'], sub['revision']) != expected_version:
                raise ValueError('订阅已变化，请刷新后重新选择')
            if sub['enabled']:
                raise ValueError('请先按 s 停用订阅')
            usage = c.execute('''SELECT coalesce(sum(up),0),coalesce(sum(down),0)
                FROM members WHERE subscription=?''', (name,)).fetchone()
            c.execute('INSERT INTO deleted_members SELECT id,node FROM members WHERE subscription=?', (name,))
            c.execute('DELETE FROM members WHERE subscription=?', (name,))
            c.execute('DELETE FROM subscriptions WHERE name=?', (name,))
            self.audit(c, 'sub.delete', {
                'name': name, 'group': sub['group_name'], 'upload': usage[0], 'download': usage[1],
            })

    @staticmethod
    def provision_members(c, node):
        subscriptions = c.execute('''SELECT s.name FROM subscriptions s JOIN group_nodes g
            ON s.group_name=g.group_name WHERE g.node=?''', (node,)).fetchall()
        for sub in subscriptions:
            if not c.execute('SELECT 1 FROM members WHERE subscription=? AND node=? AND active=1', (sub['name'],node)).fetchone():
                c.execute('INSERT INTO members(id,subscription,node,uuid) VALUES(?,?,?,?)',
                          ('vpn_'+uuid.uuid4().hex, sub['name'], node, str(uuid.uuid4())))

    def sync(self, name, secret, report):
        now = int(time.time())
        with self.transaction() as c:
            node = c.execute('SELECT * FROM nodes WHERE name=?', (name,)).fetchone()
            if not node or not node['key_hash'] or not secrets.compare_digest(node['key_hash'], digest(secret)):
                raise PermissionError('Node authentication failed')
            seq = report['seq']
            # Old requests cannot undo a newer acknowledgement or double-allocate allowance.
            fresh = seq > node['report_seq']
            revoked = []
            if fresh:
                for sample in report['usage']:
                    member = c.execute('SELECT * FROM members WHERE id=? AND node=?', (sample['id'],name)).fetchone()
                    if not member:
                        deleted = c.execute('SELECT 1 FROM deleted_members WHERE id=? AND node=?',
                                            (sample['id'],name)).fetchone()
                        if not deleted:
                            raise ValueError('Unknown member')
                        # Existing agents keep reporting removed members. Send a disabled entry
                        # so even an agent with a cached lease can revoke the old credential.
                        revoked.append({
                            'id': sample['id'], 'uuid': '', 'revision': sample['revision'],
                            'enabled': False, 'ceiling': 0, 'lease_until': now,
                        })
                        continue
                    up, down = sample['up'], sample['down']
                    if up < member['up'] or down < member['down']:
                        raise ValueError('Node usage went backwards; recovery requires review')
                    # Revoking new authentications does not prove older sessions have drained.
                    # Keep unused reservations rather than reassign an offline allowance twice.
                    ceiling = max(member['ceiling'],up+down)
                    c.execute('UPDATE members SET up=?,down=?,ceiling=?,confirmed_enabled=?,confirmed_revision=? WHERE id=?',
                              (up,down,ceiling,int(sample['enabled']),sample['revision'],sample['id']))
                c.execute('UPDATE nodes SET report_seq=?,last_seen=?,error=? WHERE name=?',
                          (seq,now,report['error'][:500],name))
            self.provision_members(c, name)
            output = []
            for member in c.execute('''SELECT m.*,s.enabled,s.expires,s.quota,s.revision,s.group_name
                FROM members m JOIN subscriptions s ON s.name=m.subscription WHERE m.node=?''', (name,)).fetchall():
                allowed_group = c.execute('SELECT 1 FROM group_nodes WHERE group_name=? AND node=?', (member['group_name'],name)).fetchone()
                total = c.execute('SELECT coalesce(sum(up+down),0) FROM members WHERE subscription=?', (member['subscription'],)).fetchone()[0]
                desired = bool(node['enabled'] and member['active'] and member['enabled'] and
                               member['expires'] > now and allowed_group and total < member['quota'])
                ceiling = member['ceiling']
                if desired:
                    reserved = c.execute('SELECT coalesce(sum(max(ceiling-up-down,0)),0) FROM members WHERE subscription=?', (member['subscription'],)).fetchone()[0]
                    available = max(0, member['quota']-total-reserved)
                    if fresh and ceiling-member['up']-member['down'] < GRANT_BYTES//2:
                        ceiling += min(GRANT_BYTES,available)
                        c.execute('UPDATE members SET ceiling=? WHERE id=?', (ceiling,member['id']))
                output.append({'id':member['id'],'uuid':member['uuid'],'revision':member['revision'],
                               'enabled':desired,'ceiling':ceiling,
                               'lease_until':min(now+LEASE_SECONDS,member['expires']) if desired else now})
            return {'members':output + revoked, 'server_time':now}

    def subscription_config(self, token):
        now = time.time()
        with self.transaction(False) as c:
            sub = c.execute('SELECT * FROM subscriptions WHERE token_hash=?', (digest(token),)).fetchone()
            if not sub or not sub['enabled'] or sub['expires'] <= now:
                raise PermissionError('Subscription unavailable')
            totals = c.execute('SELECT coalesce(sum(up),0),coalesce(sum(down),0) FROM members WHERE subscription=?', (sub['name'],)).fetchone()
            if sum(totals) >= sub['quota']:
                raise PermissionError('Subscription exhausted')
            nodes = c.execute('''SELECT m.*,n.metadata FROM members m JOIN nodes n ON m.node=n.name
                JOIN group_nodes g ON g.node=n.name WHERE m.subscription=? AND m.active=1 AND n.enabled=1
                AND m.confirmed_enabled=1 AND m.confirmed_revision=? AND g.group_name=?''',
                (sub['name'],sub['revision'],sub['group_name'])).fetchall()
            proxies = []
            for member in nodes:
                metadata = json.loads(member['metadata'])
                if metadata.get('protocol', 'vless') == 'hysteria2':
                    proxies.append({'name':member['node'],'type':'hysteria2','server':metadata['server'],
                        'port':metadata['port'],'password':member['uuid'],'sni':metadata['sni'],
                        'fingerprint':metadata['fingerprint'],'skip-cert-verify':False,'udp':True})
                    continue
                proxy = {'name':member['node'],'type':'vless','server':metadata['server'],'port':metadata['port'],
                    'uuid':member['uuid'],'network':'tcp','tls':True,'udp':True,'servername':metadata['sni'],
                    'client-fingerprint':'chrome','reality-opts':{'public-key':metadata['public_key'],'short-id':metadata['short_id']}}
                if metadata.get('flow'):
                    proxy['flow'] = metadata['flow']
                proxies.append(proxy)
            if not proxies:
                raise LookupError('Node authorization pending')
            ruleset_base = 'https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/meta/geo'
            rule_providers = {
                name: {
                    'type': 'http',
                    'behavior': behavior,
                    'format': 'mrs',
                    'url': f'{ruleset_base}/{path}.mrs',
                    'interval': 86400,
                    'proxy': 'PROXY',
                }
                for name, behavior, path in (
                    ('crypto', 'domain', 'geosite/category-cryptocurrency'),
                    ('private-ip', 'ipcidr', 'geoip/private'),
                    ('cn-domain', 'domain', 'geosite/cn'),
                    ('cn-ip', 'ipcidr', 'geoip/cn'),
                )
            }
            config = {
                'proxies': proxies,
                'proxy-groups': [{'name': 'PROXY', 'type': 'select', 'proxies': [p['name'] for p in proxies]}],
                'rule-providers': rule_providers,
                'rules': [
                    'DOMAIN-SUFFIX,kucoin.eu,PROXY',
                    'DOMAIN-SUFFIX,upbit.com,PROXY',
                    'DOMAIN-SUFFIX,upbit.co.id,PROXY',
                    'RULE-SET,crypto,PROXY',
                    'RULE-SET,private-ip,DIRECT,no-resolve',
                    'RULE-SET,cn-domain,DIRECT',
                    'RULE-SET,cn-ip,DIRECT,no-resolve',
                    'MATCH,PROXY',
                ],
            }
            return config, {'upload':totals[0],'download':totals[1],'total':sub['quota'],'expire':sub['expires']}

    def list_rows(self, kind):
        query = {
            'nodes':'''SELECT name,enabled,last_seen,error,
                coalesce(json_extract(metadata,'$.protocol'),'vless') protocol,
                json_extract(metadata,'$.server') server,json_extract(metadata,'$.port') port
                FROM nodes ORDER BY name''',
            'groups':'''SELECT g.name group_name,n.node FROM groups g LEFT JOIN group_nodes n
                ON g.name=n.group_name ORDER BY g.name,n.node''',
            'subs':'''SELECT s.name,s.group_name,s.enabled,s.expires,s.quota,s.revision,
                coalesce(sum(m.up+m.down),0) used,
                coalesce(sum(m.confirmed_enabled),0) enabled_on_nodes
                FROM subscriptions s LEFT JOIN members m ON s.name=m.subscription GROUP BY s.name ORDER BY s.name''',
            'audit':'SELECT * FROM audit ORDER BY id DESC LIMIT 30',
        }[kind]
        with self.transaction(False) as c:
            return [dict(row) for row in c.execute(query)]

    def revoke_node(self, name):
        with self.transaction() as c:
            if not c.execute('UPDATE nodes SET enabled=0 WHERE name=?', (name,)).rowcount:
                raise ValueError('Unknown node')
            self.audit(c, 'node.revoke', {'name':name})

    def backup(self, destination):
        destination = Path(destination)
        destination.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        fd = os.open(destination,os.O_CREAT|os.O_EXCL|os.O_RDWR,0o600)
        os.close(fd)
        try:
            with sqlite3.connect(self.path) as source, sqlite3.connect(destination) as target:
                source.backup(target)
        except BaseException:
            destination.unlink(missing_ok=True)
            raise

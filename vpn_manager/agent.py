"""Node-side reconciliation, durable counters and short authorization leases."""
import argparse
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import secrets
import signal
import sqlite3
import subprocess
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen, ProxyHandler, build_opener

import grpc

from .xray import Xray
from .hysteria import Hysteria

LOG=logging.getLogger('vpn-agent')


def save_json(path, value):
    path=Path(path)
    temporary=path.with_name(path.name+'.new')
    fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
    with os.fdopen(fd,'w') as stream:
        json.dump(value,stream)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


class Agent:
    def __init__(self, config_path):
        self.config_path=Path(config_path)
        self.config=json.loads(self.config_path.read_text())
        target=urlsplit(self.config['controller'])
        if target.scheme!='https' and not (target.scheme=='http' and target.hostname in ('127.0.0.1','localhost')):
            raise ValueError('Controller must use HTTPS or loopback HTTP')
        self.opener=build_opener(ProxyHandler({}))
        self.database=Path(self.config['database'])
        self.database.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        with sqlite3.connect(self.database) as c:
            c.execute('PRAGMA journal_mode=WAL')
            c.executescript('''CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY,value TEXT);
                CREATE TABLE IF NOT EXISTS members(id TEXT PRIMARY KEY,uuid TEXT,revision INTEGER,
                    up INTEGER DEFAULT 0,down INTEGER DEFAULT 0,base_up INTEGER DEFAULT 0,base_down INTEGER DEFAULT 0,
                    enabled INTEGER DEFAULT 0,desired INTEGER DEFAULT 0,ceiling INTEGER DEFAULT 0,
                    lease INTEGER DEFAULT 0);''')
            c.execute("INSERT OR IGNORE INTO state VALUES('seq','0')")
        os.chmod(self.database,0o600)
        self.protocol=self.config.get('protocol','vless')
        if self.protocol not in ('vless','hysteria2'): raise ValueError('Unsupported protocol')
        self.xray=(Hysteria(self.config,self.database) if self.protocol=='hysteria2' else
            Xray(self.config.get('xray_api','127.0.0.1:10085'),self.config['inbound_tag']))
        self.clean_start=True

    @contextmanager
    def transaction(self):
        with sqlite3.connect(self.database,timeout=10) as c:
            c.row_factory=sqlite3.Row
            c.execute('BEGIN IMMEDIATE')
            yield c

    def request(self, path, body, authenticated=True):
        headers={'Content-Type':'application/json'}
        if authenticated: headers['Authorization']='Bearer '+self.config['node_secret']
        request=Request(self.config['controller'].rstrip('/')+path,data=json.dumps(body).encode(),headers=headers)
        with self.opener.open(request,timeout=10) as response:
            return json.load(response)

    def enroll(self):
        if not self.config.get('enrollment'): return
        if not self.config.get('node_secret'):
            self.config['node_secret']=secrets.token_urlsafe(32)
            save_json(self.config_path,self.config)
        self.request('/agent/enroll',{'name':self.config['name'],'enrollment':self.config['enrollment'],
            'metadata':self.config['metadata'],'node_secret':self.config['node_secret']},False)
        del self.config['enrollment']
        save_json(self.config_path,self.config)
        LOG.info('Node enrollment confirmed')

    def epoch(self):
        pid_file=self.config.get('pid_file')
        # Xray's actual start time is also needed when the PID is recycled.
        pid=Path(pid_file).read_text().strip() if pid_file else subprocess.check_output(
            ['systemctl','show',self.config.get('service','xray.service'),'-p','MainPID','--value'],text=True,timeout=5).strip()
        if not pid.isdigit(): raise ValueError('Invalid Xray PID')
        stat=Path('/proc')/pid/'stat'
        start=stat.read_text().rsplit(')',1)[1].split()[19]
        boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        return f'{boot}:{pid}:{start}'

    def sample(self):
        epoch=self.epoch()
        stats=self.xray.stats()
        current=self.xray.users()
        with self.transaction() as c:
            old=c.execute("SELECT value FROM state WHERE key='epoch'").fetchone()
            restarted=bool(old and old['value']!=epoch)
            for member in c.execute('SELECT * FROM members').fetchall():
                up=stats.get(f"user>>>{member['id']}>>>traffic>>>uplink",0)
                down=stats.get(f"user>>>{member['id']}>>>traffic>>>downlink",0)
                base_up=0 if restarted else member['base_up']
                base_down=0 if restarted else member['base_down']
                if up<base_up or down<base_down:
                    raise ValueError('Backend counters regressed within the same process; manual review required')
                c.execute('UPDATE members SET up=up+?,down=down+?,base_up=?,base_down=?,enabled=? WHERE id=?',
                    (up-base_up,down-base_down,up,down,int(member['id'] in current),member['id']))
            c.execute("INSERT INTO state VALUES('epoch',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(epoch,))
        if restarted: LOG.warning('Backend restarted; last sampling tail may require accounting review')
        if self.clean_start:
            # Remove any runtime-managed users before obtaining fresh leases after an agent restart.
            for identity in current:
                if identity.startswith('vpn_'): self.xray.remove(identity)
            with self.transaction() as c: c.execute('UPDATE members SET enabled=0,lease=0')
            self.clean_start=False

    def reconcile(self, now=None):
        now=int(time.time()) if now is None else now
        current=self.xray.users()
        with self.transaction() as c:
            for member in c.execute('SELECT * FROM members').fetchall():
                desired=member['desired'] and member['lease']>now and member['up']+member['down']<member['ceiling']
                if desired and member['id'] not in current:
                    self.xray.add(member['id'],member['uuid'],self.config.get('flow',''))
                elif not desired and member['id'] in current:
                    self.xray.remove(member['id'])
                c.execute('UPDATE members SET enabled=? WHERE id=?',(int(bool(desired)),member['id']))

    def sync(self):
        with self.transaction() as c:
            seq=int(c.execute("SELECT value FROM state WHERE key='seq'").fetchone()[0])+1
            c.execute("UPDATE state SET value=? WHERE key='seq'",(str(seq),))
            rows=[dict(row) for row in c.execute('SELECT id,up,down,enabled,revision FROM members')]
        for row in rows: row['enabled']=bool(row['enabled'])
        body=self.request('/agent/'+self.config['name']+'/sync',{'seq':seq,'usage':rows,'error':''})
        if abs(body['server_time']-time.time())>30:
            raise ValueError('Controller and node clocks differ by over 30 seconds')
        with self.transaction() as c:
            for entry in body['members']:
                c.execute('''INSERT INTO members(id,uuid,revision,desired,ceiling,lease) VALUES(?,?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET uuid=excluded.uuid,revision=excluded.revision,
                    desired=excluded.desired,ceiling=excluded.ceiling,lease=excluded.lease''',
                    (entry['id'],entry['uuid'],entry['revision'],int(entry['enabled']),entry['ceiling'],entry['lease_until']))
        self.reconcile()

    def run(self, once=False):
        self.enroll()
        if self.protocol=='hysteria2': self.xray.start_auth()
        last_sync=0.0
        while True:
            try:
                self.sample()
                self.reconcile()
                if time.monotonic()-last_sync>=5:
                    self.sync()
                    last_sync=time.monotonic()
            except HTTPError as error:
                LOG.error('Controller HTTP status %s; existing leases continue to expire locally',error.code)
                if once: raise
            except (OSError,ValueError,grpc.RpcError,sqlite3.Error) as error:
                # URLs and gRPC bodies may contain credentials, log only exception type.
                LOG.error('Reconciliation failed (%s)',type(error).__name__)
                if once: raise
            if once: return
            time.sleep(2)


def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser(prog='vpn-agent')
    parser.add_argument('--config',default='/etc/vpn-manager/agent.json')
    parser.add_argument('--once',action='store_true')
    args=parser.parse_args()
    logging.basicConfig(level=logging.INFO,format='%(levelname)s %(message)s')
    Agent(args.config).run(args.once)


if __name__=='__main__': main()

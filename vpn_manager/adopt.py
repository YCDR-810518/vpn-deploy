"""Prepare a candidate Xray configuration and a local agent configuration."""
import argparse
import base64
from copy import deepcopy
import json
import ipaddress
import re
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from .agent import save_json


PRIVATE_NETWORKS=['0.0.0.0/8','10.0.0.0/8','100.64.0.0/10','127.0.0.0/8',
    '169.254.0.0/16','172.16.0.0/12','192.168.0.0/16','224.0.0.0/4','240.0.0.0/4',
    '::1/128','fc00::/7','fe80::/10','ff00::/8']


def protect_management(candidate, inbound_tag, hosts_path="/etc/hosts"):
    """Public clients must not tunnel to unauthed loopback administrative APIs."""
    outbounds=candidate.setdefault('outbounds',[])
    block=next((o['tag'] for o in outbounds if o.get('protocol')=='blackhole' and o.get('tag')),None)
    if not block:
        block='vpn-private-block'
        outbounds.append({'protocol':'blackhole','tag':block})
    routing=candidate.setdefault('routing',{})
    routing['domainStrategy']='IPIfNonMatch'
    rules=routing.setdefault('rules',[])
    rule={'type':'field','inboundTag':[inbound_tag],'ip':PRIVATE_NETWORKS,'outboundTag':block}
    if rule not in rules:
        # The separate administrative inbound retains its routing to the API.
        rules.insert(0,rule)
    # Routing DNS and the OS resolver can differ for localhost and /etc/hosts.
    # Block local names before IP rules so resolver fallback cannot bypass isolation.
    domains=['regexp:^[^.]+$','domain:localhost','domain:local','domain:internal','domain:lan','domain:home']
    try:
        for line in Path(hosts_path).read_text().splitlines():
            fields=line.split('#',1)[0].split()
            if len(fields)<2:continue
            try:address=ipaddress.ip_address(fields[0])
            except ValueError:continue
            if address.is_private or address.is_loopback or address.is_link_local:
                domains.extend('full:'+alias.lower() for alias in fields[1:]
                    if re.fullmatch(r'[A-Za-z0-9._-]+',alias))
    except OSError:pass
    domain_rule={'type':'field','inboundTag':[inbound_tag],
        'domain':sorted(set(domains)),'outboundTag':block}
    if domain_rule not in rules:rules.insert(0,domain_rule)


def prepare(original, server, api_port):
    candidate=deepcopy(original)
    vless=[i for i in candidate.get('inbounds',[]) if i.get('protocol')=='vless' and i.get('streamSettings',{}).get('security')=='reality']
    if len(vless)!=1:
        raise ValueError('Exactly one VLESS REALITY inbound is required for automatic adoption')
    inbound=vless[0]
    if inbound.get('listen') not in (None,'0.0.0.0','::'):
        raise ValueError('Unexpected inbound listen address')
    tag=inbound.setdefault('tag','vpn-reality')
    if 'api' in candidate:
        if candidate['api'].get('tag')!='vpn-management':
            raise ValueError('Existing custom Xray API requires manual integration')
    else:
        candidate['api']={'tag':'vpn-management','services':['HandlerService','StatsService']}
        candidate.setdefault('inbounds',[]).append({'tag':'vpn-management','listen':'127.0.0.1','port':api_port,
            'protocol':'dokodemo-door','settings':{'address':'127.0.0.1'}})
        candidate.setdefault('routing',{}).setdefault('rules',[]).insert(0,{'type':'field','inboundTag':['vpn-management'],'outboundTag':'vpn-management'})
    protect_management(candidate,tag)
    candidate.setdefault('stats',{})
    level=candidate.setdefault('policy',{}).setdefault('levels',{}).setdefault('0',{})
    level.update(statsUserUplink=True,statsUserDownlink=True)
    # Managed clients are rebuilt through API, static self-use clients are retained.
    clients=inbound.get('settings',{}).get('clients',[])
    if any(c.get('email','').startswith('vpn_') for c in clients):
        raise ValueError('Managed client prefix already in static configuration')
    reality=inbound['streamSettings']['realitySettings']
    private=reality['privateKey']
    raw=base64.urlsafe_b64decode(private+'='*((4-len(private)%4)%4))
    public=X25519PrivateKey.from_private_bytes(raw).public_key().public_bytes(Encoding.Raw,PublicFormat.Raw)
    metadata={'protocol':'vless','server':server,'port':int(inbound['port']),'sni':reality['serverNames'][0],
              'public_key':base64.urlsafe_b64encode(public).decode().rstrip('='),'short_id':reality['shortIds'][0]}
    flows={c.get('flow','') for c in clients}
    if len(flows)>1: raise ValueError('Mixed flows require manual integration')
    flow=next(iter(flows),'')
    metadata['flow']=flow
    return candidate,tag,metadata,flow


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--source',default='/usr/local/etc/xray/config.json')
    p.add_argument('--output',required=True)
    p.add_argument('--agent-config',required=True)
    p.add_argument('--server',required=True)
    p.add_argument('--name',required=True)
    p.add_argument('--controller',required=True)
    p.add_argument('--enrollment-file',required=True)
    p.add_argument('--api-port',type=int,default=10085)
    args=p.parse_args()
    original=json.loads(Path(args.source).read_text())
    candidate,tag,metadata,flow=prepare(original,args.server,args.api_port)
    save_json(args.output,candidate)
    config={'name':args.name,'controller':args.controller,'metadata':metadata,'inbound_tag':tag,
            'flow':flow,'xray_api':f'127.0.0.1:{args.api_port}','database':'/var/lib/vpn-agent/agent.sqlite3',
            'enrollment':Path(args.enrollment_file).read_text().strip()}
    save_json(args.agent_config,config)


if __name__=='__main__': main()

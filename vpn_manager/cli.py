"""Administrative CLI. Run on the controller via SSH."""
import argparse
from datetime import datetime
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import sys
from urllib.parse import urlsplit

from .store import GIB, Store


def name(value):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',value):
        raise argparse.ArgumentTypeError('名称使用 1–64 位英文、数字、下划线或连字符')
    return value


def positive(value):
    result = int(value)
    if not 0<result<36500:
        raise argparse.ArgumentTypeError('天数需在 1–36499 之间')
    return result


def gib(value):
    try:
        amount = Decimal(value)*GIB
        if not amount.is_finite() or not 0<amount<=2**60:
            raise ValueError
        return int(amount)
    except (ValueError,InvalidOperation):
        raise argparse.ArgumentTypeError('请输入有效的正数 GiB') from None


def public_url(value):
    url = urlsplit(value)
    if url.username or url.password or url.query or url.fragment or url.path not in ('','/'):
        raise argparse.ArgumentTypeError('请输入 HTTPS 域名根地址')
    if not url.hostname or (url.scheme!='https' and not (url.scheme=='http' and url.hostname in ('127.0.0.1','localhost'))):
        raise argparse.ArgumentTypeError('公网地址必须使用 HTTPS，回环测试允许 HTTP')
    return value.rstrip('/')


def parser():
    p = argparse.ArgumentParser(prog='vpnctl')
    p.add_argument('--database',default=os.environ.get('VPN_DATABASE','/var/lib/vpn-manager/controller.sqlite3'))
    commands=p.add_subparsers(dest='command',required=True)
    initialize=commands.add_parser('init'); initialize.add_argument('--public-url',required=True,type=public_url)
    for item in ('status','menu','tui','audit'):
        commands.add_parser(item)
    backup=commands.add_parser('backup'); backup.add_argument('destination')
    nodes=commands.add_parser('node').add_subparsers(dest='operation',required=True)
    nodes.add_parser('list')
    for item in ('create','revoke','reissue'):
        child=nodes.add_parser(item); child.add_argument('name',type=name)
        if item=='create': child.add_argument('--protocol',choices=('vless','hysteria2'),default='vless')
    child=nodes.add_parser('rename'); child.add_argument('old',type=name); child.add_argument('new',type=name)
    groups=commands.add_parser('group').add_subparsers(dest='operation',required=True)
    groups.add_parser('list')
    for item in ('create','set'):
        child=groups.add_parser(item); child.add_argument('name',type=name); child.add_argument('--nodes',required=True)
    subs=commands.add_parser('sub').add_subparsers(dest='operation',required=True)
    subs.add_parser('list')
    for item in ('create','usage','renew','add-quota','suspend','resume','rotate-link','rotate-credentials'):
        child=subs.add_parser(item); child.add_argument('name',type=name)
        if item=='create':
            child.add_argument('--group',required=True,type=name)
            child.add_argument('--days',required=True,type=positive)
            child.add_argument('--quota-gib',required=True,type=gib)
        elif item=='renew':
            child.add_argument('--days',required=True,type=positive)
        elif item=='add-quota':
            child.add_argument('--gib',required=True,type=gib)
    return p


def output(rows):
    print(json.dumps(rows,ensure_ascii=False,indent=2))


def menu(database):
    while True:
        print('\n1 节点列表  2 订阅列表  3 开通  4 续期  5 加量  6 暂停  7 恢复  8 状态  0 退出')
        selected=input('选择操作：').strip()
        if selected=='0': return
        actions={'1':['node','list'],'2':['sub','list'],'8':['status']}
        if selected in actions:
            args=actions[selected]
        elif selected in ('3','4','5','6','7'):
            sub=input('订阅名称：').strip()
            args=['sub',{'3':'create','4':'renew','5':'add-quota','6':'suspend','7':'resume'}[selected],sub]
            if selected=='3': args+=['--group',input('节点组：').strip(),'--days',input('有效天数：').strip(),'--quota-gib',input('总额度 GiB：').strip()]
            if selected=='4': args+=['--days',input('增加天数：').strip()]
            if selected=='5': args+=['--gib',input('增加 GiB：').strip()]
        else:
            continue
        try:
            main(['--database',str(database),*args])
        except SystemExit:
            continue


def main(argv=None):
    os.umask(0o077)
    args=parser().parse_args(argv)
    store=Store(args.database)
    try:
        if args.command=='init':
            store.initialize(args.public_url); print('管理端数据库已初始化。')
        elif args.command in ('menu', 'tui'):
            if args.command == 'tui' or (sys.stdin.isatty() and sys.stdout.isatty()):
                from .tui import main as tui_main
                raise SystemExit(tui_main(['--database', str(args.database)]))
            menu(args.database)
        elif args.command=='backup':
            store.backup(args.destination); print('备份已完成。')
        elif args.command=='node':
            if args.operation=='list': output(store.list_rows('nodes'))
            elif args.operation in ('create','reissue'):
                print('15 分钟内单次注册接入码，请保密保存。')
                print(store.create_node(args.name,args.protocol) if args.operation=='create' else store.reissue_node(args.name))
            elif args.operation=='rename':
                store.rename_node(args.old,args.new)
                print('节点已改名；请同步修改节点端 agent 配置的 name 并重启对应 agent。')
            else: store.revoke_node(args.name); print('节点撤销已提交，离线节点将在授权到期后拒绝新连接。')
        elif args.command=='group':
            if args.operation=='list': output(store.list_rows('groups'))
            else: store.group_set(args.name,[name(n) for n in args.nodes.split(',')],args.operation=='create'); print('节点组已更新，等待节点同步。')
        elif args.command=='sub':
            if args.operation in ('list','usage'):
                rows=store.list_rows('subs')
                if args.operation=='usage':
                    rows=[r for r in rows if r['name']==args.name]
                    if not rows: raise ValueError('Unknown subscription')
                for row in rows:
                    row['expires_local']=datetime.fromtimestamp(row['expires']).astimezone().isoformat()
                    row['used_gib']=round(row['used']/GIB,6)
                output(rows)
            elif args.operation=='create':
                print(store.create_subscription(args.name,args.group,args.days,args.quota_gib))
                print('授权待节点确认，稍后再导入链接。')
            else:
                value=getattr(args,'days',getattr(args,'gib',None))
                link=store.change_subscription(args.name,args.operation,value)
                print(link or '变更已提交，等待节点执行确认。')
        elif args.command=='audit': output(store.list_rows('audit'))
        else:
            output({'nodes':store.list_rows('nodes'),'subscriptions':store.list_rows('subs'),
                    'limitations':['周期计量允许超额尾差','撤销主要限制新连接','现有自用凭据迁移后保持独立']})
    except (ValueError,sqlite3.Error,OSError,argparse.ArgumentTypeError) as error:
        raise SystemExit(f'操作失败：{error}') from None


if __name__=='__main__': main()

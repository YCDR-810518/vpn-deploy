#!/usr/bin/env bash
# Install one independently managed Hysteria 2 endpoint. Never changes Xray.
set -euo pipefail
umask 077
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
name=''; server=''; controller=''; enrollment_file=''; tls_name=''
port=443; auth_port=18591; stats_port=18592
version=v2.14.0
while (($#)); do
  case "$1" in
    --name) name=$2; shift 2;;
    --server) server=$2; shift 2;;
    --controller-url) controller=$2; shift 2;;
    --enrollment-file) enrollment_file=$2; shift 2;;
    --tls-name) tls_name=$2; shift 2;;
    --port) port=$2; shift 2;;
    --auth-port) auth_port=$2; shift 2;;
    --stats-port) stats_port=$2; shift 2;;
    -h|--help)
      cat <<'HELP'
在节点服务器执行（必须有完整仓库；先在控制器生成 hysteria2 接入码）：
sudo bash install-hysteria2.sh --name hk-hysteria2 --server VPS_IPV4 \
  --controller-url https://sub.example.com --enrollment-file /root/hy2-enrollment
可选 --tls-name hy2.example.com --port 443 --auth-port 18591 --stats-port 18592
默认生成十年有效的专用自签证书；订阅固定 SHA256 指纹，无需 DNS 或跳过验证。
只安装节点服务和 agent，不在其它服务器上安装控制面板。
HELP
      exit 0;;
    *) echo "未知参数：$1" >&2; exit 1;;
  esac
done
[[ $EUID == 0 ]] || { echo '请使用 sudo 或 root。' >&2; exit 1; }
[[ $name =~ ^[A-Za-z0-9_-]{1,64}$ && $name == *-hysteria2 && -n $server && -n $controller && -s $enrollment_file ]] || { echo '需要 --name（以 -hysteria2 结尾）、--server、--controller-url 和 --enrollment-file。' >&2; exit 1; }
for value in "$port" "$auth_port" "$stats_port"; do
  [[ $value =~ ^[1-9][0-9]{0,4}$ ]] && ((value<=65535)) || { echo '端口无效。' >&2; exit 1; }
done
[[ $auth_port != "$stats_port" ]] || { echo '授权端口与计量端口必须不同。' >&2; exit 1; }
[[ $server =~ ^[A-Za-z0-9.-]+$ ]] || { echo 'server 请填写 IPv4 或域名。' >&2; exit 1; }
tls_name=${tls_name:-$name.invalid}
[[ $tls_name =~ ^[A-Za-z0-9.-]+$ ]] || { echo 'TLS 名称无效。' >&2; exit 1; }
[[ ! -e /etc/vpn-manager/agents/$name.json && ! -e /etc/hysteria/$name ]] || { echo '该线路已安装，请不要重复覆盖身份和证书。' >&2; exit 1; }
[[ -z $(ss -H -lnu "sport = :$port") ]] || { echo 'UDP 监听端口已占用。' >&2; exit 1; }
for value in "$auth_port" "$stats_port"; do
  [[ -z $(ss -H -lnt "sport = :$value") ]] || { echo "本机 TCP $value 已占用。" >&2; exit 1; }
done
exec {lock_fd}>/run/lock/vpn-hysteria-install.lock
flock -n "$lock_fd" || { echo '另一个 Hysteria 安装正在运行。' >&2; exit 1; }
if [[ ! -x /opt/vpn-manager/current/venv/bin/vpn-agent ]]; then
  bash "$source_dir/install-manager.sh" --runtime
fi
python=/opt/vpn-manager/current/venv/bin/python
"$python" -c 'from vpn_manager.hysteria import Hysteria' || { echo '请先用此版本升级管理运行环境。' >&2; exit 1; }
export DEBIAN_FRONTEND=noninteractive
apt-get install -y -qq curl ca-certificates openssl >/dev/null
case $(uname -m) in x86_64) arch=amd64;; aarch64|arm64) arch=arm64;; *) echo '仅支持 amd64/arm64。'; exit 1;; esac
stage=$(mktemp -d /root/vpn-hysteria-install.XXXXXXXX)
installed=0; opened=0
cleanup() {
  status=$?
  trap - EXIT
  if ((status)); then
    systemctl disable --now "vpn-hysteria2@$name.service" "vpn-agent@$name.service" >/dev/null 2>&1 || true
    if ((opened)); then ufw --force delete allow "$port/udp" >/dev/null 2>&1 || true; fi
    if ((installed)); then rm -rf -- "/etc/hysteria/$name"; rm -f -- "/etc/vpn-manager/agents/$name.json"; fi
    echo "安装失败，日志/临时文件保留在 $stage；已注册的接入码需在控制器重新签发。" >&2
  else rm -rf -- "$stage"; fi
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
curl -q -fsSL --max-time 30 "https://api.github.com/repos/apernet/hysteria/releases/tags/app/$version" -o "$stage/release.json"
"$python" - "$stage/release.json" "$arch" >"$stage/asset.txt" <<'PY'
import json,sys,re
r=json.load(open(sys.argv[1]));a=next(x for x in r['assets'] if x['name']=='hysteria-linux-'+sys.argv[2])
assert re.fullmatch(r'sha256:[a-f0-9]{64}',a.get('digest','')), 'Official SHA256 digest missing'
assert a['browser_download_url'].startswith(('https://github.com/HyNetworks/hysteria/releases/download/','https://github.com/apernet/hysteria/releases/download/'))
print(a['browser_download_url']);print(a['digest'].split(':')[1])
PY
mapfile -t asset < "$stage/asset.txt"
curl -q -fsSL --max-time 120 "${asset[0]}" -o "$stage/hysteria"
printf '%s  %s\n' "${asset[1]}" "$stage/hysteria" | sha256sum -c -
install -d -m 755 /usr/local/lib/vpn-hysteria
install -m 755 "$stage/hysteria" "/usr/local/lib/vpn-hysteria/hysteria-$version"
if ! id vpn-hysteria >/dev/null 2>&1; then useradd --system --home /var/lib/hysteria --shell /usr/sbin/nologin vpn-hysteria; fi
install -d -m 755 /etc/hysteria
install -d -m 750 -o root -g vpn-hysteria "/etc/hysteria/$name"
install -d -m 700 /etc/vpn-manager/agents
installed=1
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
  -keyout "/etc/hysteria/$name/key.pem" -out "/etc/hysteria/$name/cert.pem" \
  -days 3650 -subj "/CN=$tls_name" -addext "subjectAltName=DNS:$tls_name" >"$stage/openssl.log" 2>&1
"$python" - "$name" "$server" "$controller" "$enrollment_file" "$tls_name" "$port" "$auth_port" "$stats_port" <<'PY'
import json,sys,secrets,subprocess
from pathlib import Path
import yaml
from vpn_manager.cli import public_url
from vpn_manager.agent import Agent,save_json
name,server,controller,enrollment_file,tls_name,port,auth_port,stats_port=sys.argv[1:]
public_url(controller)
fingerprint=subprocess.check_output(['openssl','x509','-noout','-fingerprint','-sha256','-in',f'/etc/hysteria/{name}/cert.pem'],text=True).strip().split('=',1)[1]
secret=secrets.token_urlsafe(32)
config={'name':name,'protocol':'hysteria2','controller':controller,'database':f'/var/lib/vpn-agent/{name}/agent.sqlite3',
        'enrollment':Path(enrollment_file).read_text().strip(),'service':f'vpn-hysteria2@{name}.service',
        'metadata':{'protocol':'hysteria2','server':server,'port':int(port),'sni':tls_name,'fingerprint':fingerprint},
        'hysteria_auth_port':int(auth_port),'hysteria_api':f'http://127.0.0.1:{stats_port}','hysteria_api_secret':secret}
path=f'/etc/vpn-manager/agents/{name}.json'
save_json(path,config)
server_config={'listen':'0.0.0.0:'+port,
    'tls':{'cert':f'/etc/hysteria/{name}/cert.pem','key':f'/etc/hysteria/{name}/key.pem'},
    'auth':{'type':'http','http':{'url':f'http://127.0.0.1:{auth_port}/auth'}},
    'trafficStats':{'listen':f'127.0.0.1:{stats_port}','secret':secret},
    'acl':{'inline':['reject(127.0.0.0/8)','reject(10.0.0.0/8)','reject(172.16.0.0/12)','reject(192.168.0.0/16)',
                    'reject(169.254.0.0/16)','reject(::1/128)','reject(fc00::/7)','reject(fe80::/10)','direct(all)']},
    'outbounds':[{'name':'direct','type':'direct','direct':{'mode':'4'}}]}
Path(f'/etc/hysteria/{name}/server.yaml').write_text(yaml.safe_dump(server_config))
Agent(path).enroll()
PY
chown root:vpn-hysteria "/etc/hysteria/$name/"{server.yaml,cert.pem,key.pem}
chmod 640 "/etc/hysteria/$name/"{server.yaml,cert.pem,key.pem}
cat > /etc/systemd/system/vpn-agent@.service <<'EOF'
[Unit]
Description=VPN Hysteria reconciliation agent %i
After=network-online.target
Wants=network-online.target vpn-hysteria2@%i.service
[Service]
User=root
UMask=0077
ExecStart=/opt/vpn-manager/current/venv/bin/vpn-agent --config /etc/vpn-manager/agents/%i.json
Restart=on-failure
RestartSec=3
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ReadWritePaths=/var/lib/vpn-agent /etc/vpn-manager
[Install]
WantedBy=multi-user.target
EOF
cat > /etc/systemd/system/vpn-hysteria2@.service <<EOF
[Unit]
Description=Managed Hysteria 2 endpoint %i
After=network-online.target vpn-agent@%i.service
Wants=network-online.target
BindsTo=vpn-agent@%i.service
PartOf=vpn-agent@%i.service
[Service]
User=vpn-hysteria
Group=vpn-hysteria
UMask=0077
StateDirectory=hysteria/%i
WorkingDirectory=/var/lib/hysteria/%i
ExecStart=/usr/local/lib/vpn-hysteria/hysteria-$version server -c /etc/hysteria/%i/server.yaml
Restart=on-failure
RestartSec=3
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
LimitNOFILE=65535
[Install]
WantedBy=multi-user.target
EOF
if command -v ufw >/dev/null && LC_ALL=C ufw status | head -1 | grep -qx 'Status: active'; then
  if ! LC_ALL=C ufw status | awk -v p="$port/udp" '$1==p && $2=="ALLOW" && $3=="Anywhere" {found=1} END{exit !found}'; then
    ufw allow "$port/udp" comment "vpn-hysteria2-$name"
    opened=1
  fi
elif command -v firewall-cmd >/dev/null && firewall-cmd --state >/dev/null 2>&1; then
  echo "请先在当前 firewalld 策略中开放 $port/udp，然后重试；安装器不会覆盖现有策略。" >&2
  exit 1
else
  echo "未检测到活动 UFW，请确认主机防火墙及云安全组允许 UDP $port。"
fi
systemctl daemon-reload
systemctl enable --now "vpn-agent@$name.service" "vpn-hysteria2@$name.service"
sleep 4
systemctl is-active --quiet "vpn-agent@$name.service"
systemctl is-active --quiet "vpn-hysteria2@$name.service"
"$python" - "$name" <<'PY'
from vpn_manager.agent import Agent
import sys
agent=Agent('/etc/vpn-manager/agents/'+sys.argv[1]+'.json')
agent.xray.stats()
print('Hysteria 计量 API 已验证。')
PY
printf '已安装 %s，UDP %s。请在控制器的节点组中勾选该线路，等待同步后刷新订阅。\n' "$name" "$port"
echo '云安全组也需允许此 UDP 端口。接入码文件已使用，可手动删除。'

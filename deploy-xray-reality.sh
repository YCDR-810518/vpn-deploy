#!/usr/bin/env bash
# VLESS + REALITY 交互式部署脚本（Debian / Ubuntu，amd64）
set -euo pipefail
umask 077

UNIT=xray.service
UNIT_FILE=/etc/systemd/system/xray.service
XRAY_BIN=/usr/local/bin/xray
CONFIG_DIR=/usr/local/etc/xray
ASSET_DIR=/usr/local/share/xray
OUTPUT_DIR=/root
LOCK_FILE=/run/lock/xray-reality-deploy.lock

fail() { printf '错误：%s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'HELP'
用法：sudo bash deploy-xray-reality.sh [--non-interactive] [--replace-existing]

默认在终端中询问客户端连接地址、Xray 端口、伪装站、SNI 和防火墙选项。
环境变量可提供初始值：SERVER_ADDR、PORT、DEST、SNI、XRAY_VER、OPEN_FIREWALL。
无人值守模式使用 --non-interactive，建议显式提供 SERVER_ADDR。
SERVER_ADDR=auto 会通过 api.ipify.org 查询公网 IPv4，需要预先安装 curl。
已有部署默认保留。只有显式选择覆盖时，才会备份并更换节点凭据。
HELP
}

interactive=1
replace=0
while (( $# )); do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --non-interactive) interactive=0 ;;
    --replace-existing) replace=1 ;;
    *) fail "未知参数 $1。使用 --help 查看用法。" ;;
  esac
  shift
done

(( EUID == 0 )) || fail "请用 sudo bash $0 运行。"
if (( interactive )) && [[ ! -t 0 ]]; then
  fail '交互部署需要终端。SSH 远程命令可加 -t，无人值守请显式使用 --non-interactive。'
fi
for cmd in apt-get dpkg ip ss systemctl flock; do
  command -v "$cmd" >/dev/null || fail "缺少 $cmd。ip/ss 由 iproute2 提供。"
done
[[ $(dpkg --print-architecture) == amd64 ]] || fail '此脚本使用 Xray 的 Linux amd64 发布包。'
systemctl show -p SystemState --value >/dev/null || fail '需要可访问的 systemd 系统服务管理器。'
exec {lock_fd}>"$LOCK_FILE"
flock -n "$lock_fd" || fail '另一个部署进程正在运行。'

XRAY_VER=${XRAY_VER:-25.9.11}
PORT=${PORT:-443}
DEST=${DEST:-www.samsung.com}
SNI=${SNI:-}
SERVER_ADDR=${SERVER_ADDR:-}
OPEN_FIREWALL=${OPEN_FIREWALL:-}
[[ $XRAY_VER =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail 'XRAY_VER 格式应为 25.9.11。'

CONFIG_FILE=$CONFIG_DIR/config.json
CLIENT_FILE=$OUTPUT_DIR/clash-config.yaml
LINK_FILE=$OUTPUT_DIR/vless-link.txt
files=("$XRAY_BIN" "$CONFIG_FILE" "$UNIT_FILE" "$ASSET_DIR/geoip.dat" "$ASSET_DIR/geosite.dat" "$CLIENT_FILE" "$LINK_FILE")

fragment=$(systemctl show -p FragmentPath --value "$UNIT" 2>/dev/null || true)
[[ -z $fragment || $fragment == "$UNIT_FILE" ]] || fail "Xray 由其他服务单元管理：$fragment"
existing=0
for file in "${files[@]}"; do
  [[ ! -L $file ]] || fail "由符号链接管理的文件请手动处理：$file"
  if [[ -e $file ]]; then
    [[ -f $file ]] || fail "预期是普通文件：$file"
    existing=1
  fi
done
if [[ -e $UNIT_FILE && ! -f $CONFIG_FILE ]]; then
  fail "已有服务单元缺少 $CONFIG_FILE，请先恢复原配置。"
fi
if (( existing && ! interactive && ! replace )); then
  fail '检测到已有 Xray 文件。使用交互模式复核，或显式提供 --replace-existing。'
fi

read_answer() {
  printf '%s' "$1" >&2
  IFS= read -r REPLY || fail '输入已结束，部署取消。'
}

read_setting() {
  local name=$1 label=$2 validator=$3 default_value=${!1} value
  while true; do
    if [[ -n $default_value ]]; then
      read_answer "$label [$default_value]："
    else
      read_answer "$label："
    fi
    value=${REPLY:-$default_value}
    if "$validator" "$value"; then
      printf -v "$name" '%s' "$value"
      return
    fi
    printf '输入无效，请检查后重试。\n' >&2
  done
}

valid_dns_name() {
  local label
  local -a labels
  [[ ${#1} -le 253 && $1 =~ [A-Za-z] && $1 =~ ^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*$ ]] || return 1
  IFS=. read -r -a labels <<< "$1"
  for label in "${labels[@]}"; do
    [[ ${#label} -le 63 && $label != -* && $label != *- ]] || return 1
  done
}

valid_ipv4() {
  local octet
  local -a octets
  [[ $1 =~ ^(0|[1-9][0-9]{0,2})(\.(0|[1-9][0-9]{0,2})){3}$ ]] || return 1
  IFS=. read -r -a octets <<< "$1"
  for octet in "${octets[@]}"; do
    (( octet <= 255 )) || return 1
  done
  (( octets[0] > 0 && octets[0] < 224 ))
}

valid_server_input() {
  [[ $1 == auto ]] || valid_ipv4 "$1" || valid_dns_name "$1"
}

resolve_server_addr() {
  [[ $SERVER_ADDR == auto ]] || return 0
  local detected
  if command -v curl >/dev/null &&
     detected=$(curl -4fsS --max-time 8 https://api.ipify.org) &&
     valid_ipv4 "$detected"; then
    SERVER_ADDR=$detected
  else
    printf '无法探测公网 IPv4。请填写客户端可达的 IPv4 或域名。\n' >&2
    return 1
  fi
}

port_listeners() {
  ss -H -ltnp "sport = :$1"
}

only_pid_listens() {
  local listeners=$1 pid=$2 line
  [[ -n $listeners && $pid =~ ^[1-9][0-9]*$ ]] || return 1
  while IFS= read -r line; do
    [[ $line == *"pid=$pid,"* ]] || return 1
  done <<< "$listeners"
}

available_port() {
  local candidate=$1 listeners pid
  [[ $candidate =~ ^[1-9][0-9]{0,4}$ ]] && (( candidate <= 65535 )) || return 1
  listeners=$(port_listeners "$candidate") || return 1
  [[ -n $listeners ]] || return 0
  if (( existing )); then
    pid=$(systemctl show -p MainPID --value "$UNIT" 2>/dev/null || true)
    only_pid_listens "$listeners" "$pid" && return 0
  fi
  printf 'TCP %s 已被占用，请选择其他端口。\n' "$candidate" >&2
  return 1
}

ufw_active=0
firewalld_active=0
if command -v ufw >/dev/null && LC_ALL=C ufw status | grep -Fx 'Status: active' >/dev/null; then
  ufw_active=1
fi
if command -v firewall-cmd >/dev/null && firewall-cmd --state >/dev/null 2>&1; then firewalld_active=1; fi
firewalls=()
if (( ufw_active )); then firewalls+=(UFW); fi
if (( firewalld_active )); then firewalls+=(firewalld); fi

if (( interactive )); then
  printf '\nVLESS + REALITY 部署向导（Xray %s）\n' "$XRAY_VER"
  if (( existing )); then
    printf '检测到已有 Xray 文件。继续会备份文件并更换节点凭据，客户端需重新导入。\n'
    read_answer '输入 REPLACE 继续，直接回车取消：'
    [[ $REPLY == REPLACE ]] || { printf '部署已取消。\n'; exit 0; }
  fi
  printf '\n本机 IPv4 地址如下。VMware NAT 测试请填写宿主机可达的客机 IP，VPS 请填写公网地址。\n'
  ip -brief -4 address show scope global
  while true; do
    read_setting SERVER_ADDR '客户端连接地址（IPv4、域名，或 auto 探测公网 IPv4）' valid_server_input
    resolve_server_addr && break
    SERVER_ADDR=''
  done
  read_setting PORT 'Xray 监听端口' available_port
  read_setting DEST 'REALITY 伪装站域名（仅域名）' valid_dns_name
  SNI=${SNI:-$DEST}
  read_setting SNI '客户端 SNI' valid_dns_name
  if (( ${#firewalls[@]} )) && [[ -z $OPEN_FIREWALL ]]; then
    while true; do
      read_answer "是否在已启用的 ${firewalls[*]} 中放行 TCP $PORT？[y/N]："
      case "${REPLY,,}" in
        y|yes) OPEN_FIREWALL=yes; break ;;
        n|no|'') OPEN_FIREWALL=no; break ;;
        *) printf '请输入 y 或 n。\n' >&2 ;;
      esac
    done
  fi
else
  SERVER_ADDR=${SERVER_ADDR:-auto}
  valid_server_input "$SERVER_ADDR" && resolve_server_addr || fail '请通过 SERVER_ADDR 提供可用的 IPv4 或域名。'
  available_port "$PORT" || fail 'PORT 必须是 1–65535 之间未被其他服务占用的端口。'
  SNI=${SNI:-$DEST}
  valid_dns_name "$DEST" && valid_dns_name "$SNI" || fail 'DEST 和 SNI 必须是域名。'
  OPEN_FIREWALL=${OPEN_FIREWALL:-yes}
fi

OPEN_FIREWALL=${OPEN_FIREWALL:-no}
[[ $OPEN_FIREWALL == yes || $OPEN_FIREWALL == no ]] || fail 'OPEN_FIREWALL 只接受 yes 或 no。'
firewall_summary='保留现有防火墙规则'
if (( ${#firewalls[@]} )) && [[ $OPEN_FIREWALL == yes ]]; then
  firewall_summary="在 ${firewalls[*]} 放行 TCP $PORT"
elif (( ! ${#firewalls[@]} )); then
  firewall_summary='未检测到活动的 UFW/firewalld，请核对主机防火墙和云安全组'
fi
printf '\n部署摘要\n  客户端地址：%s:%s\n  伪装站：%s:443\n  SNI：%s\n  Xray：%s\n  防火墙：%s\n' \
  "$SERVER_ADDR" "$PORT" "$DEST" "$SNI" "$XRAY_VER" "$firewall_summary"
if (( interactive )); then
  read_answer '开始部署？[y/N]：'
  [[ ${REPLY,,} == y || ${REPLY,,} == yes ]] || { printf '部署已取消。\n'; exit 0; }
fi

tmp=$(mktemp -d)
backup=''
pending=''
applying=0
enable_started=0
was_active=0

cleanup() {
  local status=$? file saved recovery_failed=0
  trap - EXIT
  set +e
  if (( status != 0 && applying )); then
    printf '部署失败，正在恢复安装前的 Xray 文件和服务状态。\n' >&2
    if (( enable_started )); then
      systemctl disable "$UNIT" >/dev/null 2>&1 || recovery_failed=1
    fi
    systemctl stop "$UNIT" >/dev/null 2>&1 || true
    for file in "${files[@]}"; do
      saved=$backup/${file##*/}
      if [[ -f $saved ]]; then
        cp --remove-destination -a -- "$saved" "$file" || recovery_failed=1
      else
        rm -f -- "$file" || recovery_failed=1
      fi
    done
    systemctl daemon-reload || recovery_failed=1
    if (( was_active )); then
      systemctl start "$UNIT" || recovery_failed=1
    fi
    if (( recovery_failed )); then
      printf '自动恢复未完全成功，请检查 systemctl status %s。\n' "$UNIT" >&2
    fi
  fi
  if [[ -n $pending ]]; then rm -f -- "$pending"; fi
  if (( ! recovery_failed )) || [[ $backup != "$tmp/"* ]]; then
    rm -rf -- "$tmp"
  else
    printf '暂存目录已保留：%s\n' "$tmp" >&2
  fi
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

install_file() {
  local source=$1 target=$2 mode=$3 owner=${4:-0} group=${5:-0}
  pending=$(mktemp "${target%/*}/.xray-deploy.XXXXXX")
  install -m "$mode" -o "$owner" -g "$group" -- "$source" "$pending"
  mv -fT -- "$pending" "$target"
  pending=''
}

printf '\n==> 1/5 安装依赖并检查伪装站\n'
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq curl unzip ca-certificates openssl >/dev/null
if ! timeout 15 openssl s_client -connect "$DEST:443" -servername "$SNI" \
    -tls1_3 -alpn h2 -verify_hostname "$SNI" -verify_return_error \
    </dev/null >"$tmp/tls.log" 2>&1 || ! grep -q '^ALPN protocol: h2' "$tmp/tls.log"; then
  grep -Ei 'verify error|error:|ALPN protocol:' "$tmp/tls.log" >&2 || true
  fail "从服务器到 $DEST:443 的 TLS 1.3、h2 或 SNI 证书检查失败。"
fi

printf '==> 2/5 下载并校验 Xray %s\n' "$XRAY_VER"
release_url="https://github.com/XTLS/Xray-core/releases/download/v$XRAY_VER/Xray-linux-64.zip"
curl -fsSL -m 180 -o "$tmp/xray.zip" "$release_url"
if [[ $XRAY_VER == 25.9.11 ]]; then
  sha256=e3e26d15b0306401a6ec80e46bf165669c0fc2ac32626f19ad35071bd721115c
else
  curl -fsSL -m 30 -o "$tmp/xray.dgst" "$release_url.dgst"
  sha256=$(awk '/^SHA(2-)?256[[:space:]]*=/ {print $NF; exit}' "$tmp/xray.dgst")
fi
[[ $sha256 =~ ^[0-9A-Fa-f]{64}$ ]] || fail '发布包的 SHA-256 无法解析。'
printf '%s  %s\n' "$sha256" "$tmp/xray.zip" | sha256sum -c --status || fail '发布包的 SHA-256 校验失败。'
unzip -q "$tmp/xray.zip" -d "$tmp/x"
[[ -x $tmp/x/xray && -f $tmp/x/geoip.dat && -f $tmp/x/geosite.dat ]] || fail 'Xray 发布包缺少程序或数据文件。'

printf '==> 3/5 生成凭据并校验候选配置\n'
UUID=$("$tmp/x/xray" uuid)
key_output=$("$tmp/x/xray" x25519)
read -r PRIV PUB <<< "$(awk '
  /^PrivateKey:|^Private key:/ {priv=$NF}
  /^Password:|^Password \(PublicKey\):|^Public key:/ {pub=$NF}
  END {print priv, pub}
' <<< "$key_output")"
unset key_output
[[ $UUID =~ ^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$ ]] || fail '生成的 UUID 无效。'
[[ $PRIV =~ ^[A-Za-z0-9_-]{43}$ && $PUB =~ ^[A-Za-z0-9_-]{43}$ ]] || fail 'Xray 密钥输出格式无法识别。'
SHORT_ID=$(openssl rand -hex 8)

cat > "$tmp/config.json" <<EOF
{
  "log": { "loglevel": "warning", "access": "none" },
  "dns": {
    "servers": [
      { "address": "https://1.1.1.1/dns-query", "skipFallback": true },
      { "address": "https://8.8.8.8/dns-query", "skipFallback": true }
    ],
    "queryStrategy": "UseIPv4"
  },
  "inbounds": [
    {
      "listen": "0.0.0.0",
      "port": ${PORT},
      "protocol": "vless",
      "settings": {
        "clients": [ { "id": "${UUID}", "email": "default" } ],
        "decryption": "none"
      },
      "streamSettings": {
        "network": "tcp",
        "security": "reality",
        "realitySettings": {
          "show": false,
          "dest": "${DEST}:443",
          "xver": 0,
          "serverNames": ["${SNI}"],
          "privateKey": "${PRIV}",
          "shortIds": ["${SHORT_ID}"]
        }
      },
      "sniffing": { "enabled": true, "destOverride": ["http", "tls", "quic"] }
    }
  ],
  "outbounds": [
    { "protocol": "freedom", "tag": "direct", "settings": { "domainStrategy": "UseIP" } },
    { "protocol": "blackhole", "tag": "block" }
  ]
}
EOF

cat > "$tmp/xray.service" <<'EOF'
[Unit]
Description=Xray Service
After=network.target nss-lookup.target

[Service]
User=root
ExecStart=/usr/local/bin/xray run -config /usr/local/etc/xray/config.json
Restart=on-failure
RestartSec=5
LimitNOFILE=1000000

[Install]
WantedBy=multi-user.target
EOF

cat > "$tmp/clash-config.yaml" <<EOF
# Clash Verge / mihomo 配置
proxies:
  - name: "vps-reality"
    type: vless
    server: "${SERVER_ADDR}"
    port: ${PORT}
    uuid: "${UUID}"
    network: tcp
    tls: true
    udp: true
    servername: "${SNI}"
    client-fingerprint: chrome
    reality-opts:
      public-key: "${PUB}"
      short-id: "${SHORT_ID}"

proxy-groups:
  - name: "PROXY"
    type: select
    proxies:
      - vps-reality

rules:
  - MATCH,PROXY
EOF

LINK="vless://${UUID}@${SERVER_ADDR}:${PORT}?encryption=none&security=reality&sni=${SNI}&fp=chrome&pbk=${PUB}&sid=${SHORT_ID}&type=tcp&headerType=none#vps-reality"

cat > "$tmp/vless-link.txt" <<EOF
${LINK}
EOF


"$tmp/x/xray" run -test -config "$tmp/config.json" >/dev/null || fail 'Xray 候选配置校验失败。'
available_port "$PORT" || fail "安装前复核发现 TCP $PORT 已不可用。"

printf '==> 4/5 安装文件并验证服务监听\n'
if (( existing )); then
  backup=$(mktemp -d "$OUTPUT_DIR/xray-reality-backup.XXXXXX")
  printf '安装前备份目录：%s\n' "$backup"
else
  backup=$tmp/backup
  mkdir -- "$backup"
fi
for file in "${files[@]}"; do
  if [[ -f $file ]]; then
    cp -a -- "$file" "$backup/${file##*/}"
    printf '%s\t%s\n' "${file##*/}" "$file" >> "$backup/files.tsv"
  fi
done
if systemctl is-active --quiet "$UNIT"; then was_active=1; fi

config_mode=600
config_owner=0
config_group=0
if [[ -f $CONFIG_FILE ]]; then
  read -r config_mode config_owner config_group < <(stat -c '%a %u %g' "$CONFIG_FILE")
fi
new_unit=0
if [[ ! -f $UNIT_FILE ]]; then new_unit=1; fi

applying=1
if [[ ! -d $CONFIG_DIR ]]; then install -d -m 750 -- "$CONFIG_DIR"; fi
if [[ ! -d $ASSET_DIR ]]; then install -d -m 755 -- "$ASSET_DIR"; fi
install_file "$tmp/x/xray" "$XRAY_BIN" 755
install_file "$tmp/x/geoip.dat" "$ASSET_DIR/geoip.dat" 644
install_file "$tmp/x/geosite.dat" "$ASSET_DIR/geosite.dat" 644
install_file "$tmp/config.json" "$CONFIG_FILE" "$config_mode" "$config_owner" "$config_group"
if (( new_unit )); then install_file "$tmp/xray.service" "$UNIT_FILE" 644; fi

systemctl daemon-reload
if ! systemctl restart "$UNIT"; then
  journalctl -u "$UNIT" -n 20 --no-pager >&2 || true
  fail 'Xray 启动失败。'
fi
listening=0
for attempt in {1..5}; do
  sleep 1
  pid=$(systemctl show -p MainPID --value "$UNIT" 2>/dev/null || true)
  listeners=$(port_listeners "$PORT")
  if systemctl is-active --quiet "$UNIT" && only_pid_listens "$listeners" "$pid"; then
    listening=1
    break
  fi
done
if (( ! listening )); then
  journalctl -u "$UNIT" -n 20 --no-pager >&2 || true
  fail "未确认 Xray 正在监听 TCP $PORT。"
fi
install_file "$tmp/clash-config.yaml" "$CLIENT_FILE" 600
install_file "$tmp/vless-link.txt" "$LINK_FILE" 600
if (( new_unit )); then
  enable_started=1
  systemctl enable "$UNIT" >/dev/null
fi
applying=0

printf '==> 5/5 检查防火墙并输出客户端文件\n'
firewall_failed=0
if [[ $OPEN_FIREWALL == yes ]]; then
  if (( ufw_active )) && ! ufw allow "$PORT/tcp"; then firewall_failed=1; fi
  if (( firewalld_active )); then
    if ! firewall-cmd --permanent --add-port="$PORT/tcp" || ! firewall-cmd --add-port="$PORT/tcp"; then
      firewall_failed=1
    fi
  fi
fi
printf '\nXray 正在监听 TCP %s。\n  客户端地址：%s:%s\n  Clash 配置：%s\n  VLESS 链接：%s\n' \
  "$PORT" "$SERVER_ADDR" "$PORT" "$CLIENT_FILE" "$LINK_FILE"
if (( firewall_failed )); then
  fail "Xray 已安装，但防火墙放行失败。请手动核对 TCP $PORT。"
fi
printf '请在客户端导入新配置后验证连接，并核对云安全组（如有）。\n'

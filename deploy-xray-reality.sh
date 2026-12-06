#!/usr/bin/env bash
# VLESS + REALITY 交互式部署脚本（Debian / Ubuntu，amd64）
set -euo pipefail
umask 077

# Management modes require the full repository checkout.
case "${1:-}" in
  --install-manager|--install-agent|--adopt-managed)
    manager_mode=$1
    shift
    manager_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
    [[ -f $manager_dir/install-manager.sh ]] || { echo '管理安装请下载完整仓库，按 README 执行 install-manager.sh。' >&2; exit 1; }
    if [[ $manager_mode == --install-manager ]]; then
      exec bash "$manager_dir/install-manager.sh" --controller "$@"
    fi
    exec bash "$manager_dir/install-manager.sh" --node "$@"
    ;;
esac


UNIT=xray.service
UNIT_FILE=/etc/systemd/system/xray.service
XRAY_BIN=/usr/local/bin/xray
CONFIG_DIR=/usr/local/etc/xray
ASSET_DIR=/usr/local/share/xray
OUTPUT_DIR=/root
LOCK_FILE=/run/lock/xray-reality-deploy.lock
SSHD_DROPIN=/etc/ssh/sshd_config.d/00-vpn-deploy-key-only.conf
FAIL2BAN_DROPIN=/etc/fail2ban/jail.d/90-vpn-deploy-sshd.local
APT_PERIODIC=/etc/apt/apt.conf.d/90-vpn-deploy-periodic

fail() { printf '错误：%s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'HELP'
用法：sudo bash deploy-xray-reality.sh [--non-interactive] [--replace-existing]
      sudo bash deploy-xray-reality.sh --secure-existing [--non-interactive] [--ssh-key-only]

默认在终端中询问客户端连接地址、Xray 端口、伪装站、SNI 和防火墙选项。
新安装的 Xray 默认降权运行。基础加固可启用 fail2ban、自动更新和防火墙。
--secure-existing 为本脚本安装的节点补做加固，保留凭据和客户端配置。
--ssh-key-only 显式启用仅公钥 SSH，要求当前管理会话已用公钥成功登录。
环境变量可提供初始值：SERVER_ADDR、PORT、DEST、SNI、XRAY_VER、HARDEN、OPEN_FIREWALL。
sudo 环境中可通过 XRAY_SSH_CONNECTION 显式传入当前 SSH_CONNECTION。
无人值守模式使用 --non-interactive，建议显式提供 SERVER_ADDR。
SERVER_ADDR=auto 会通过 api.ipify.org 查询公网 IPv4，需要预先安装 curl。
已有部署默认保留。只有显式选择覆盖时，才会备份并更换节点凭据。
HELP
}

interactive=1
replace=0
secure_existing=0
ssh_key_only=0
while (( $# )); do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --non-interactive) interactive=0 ;;
    --replace-existing) replace=1 ;;
    --secure-existing) secure_existing=1 ;;
    --ssh-key-only) ssh_key_only=1 ;;
    *) fail "未知参数 $1。使用 --help 查看用法。" ;;
  esac
  shift
done
if (( secure_existing && replace )); then fail '--secure-existing 和 --replace-existing 不能一起使用。'; fi
if (( ssh_key_only && ! secure_existing )); then fail '请先从宿主机验证公钥登录，再用 --secure-existing --ssh-key-only。'; fi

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
PORT=${PORT:-}
DEST=${DEST:-www.samsung.com}
SNI=${SNI:-}
SERVER_ADDR=${SERVER_ADDR:-}
OPEN_FIREWALL=${OPEN_FIREWALL:-}
HARDEN=${HARDEN:-}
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
if [[ -f /etc/vpn-manager/managed-node ]] && (( ! secure_existing )); then
  fail '此节点已受 vpnctl 管理。升级管理程序请使用 install-manager.sh --upgrade-agent。'
fi
if (( existing && ! interactive && ! replace && ! secure_existing )); then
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

read_yes_no() {
  local name=$1 label=$2 default_value=$3
  while true; do
    read_answer "$label"
    case "${REPLY,,}" in
      y|yes) printf -v "$name" yes; return ;;
      n|no) printf -v "$name" no; return ;;
      '') printf -v "$name" '%s' "$default_value"; return ;;
      *) printf '请输入 y 或 n。\n' >&2 ;;
    esac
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
  valid_port "$candidate" || return 1
  listeners=$(port_listeners "$candidate") || return 1
  [[ -n $listeners ]] || return 0
  if (( existing )); then
    pid=$(systemctl show -p MainPID --value "$UNIT" 2>/dev/null || true)
    only_pid_listens "$listeners" "$pid" && return 0
  fi
  printf 'TCP %s 已被占用，请选择其他端口。\n' "$candidate" >&2
  return 1
}

current_xray_listens() {
  local pid listeners
  pid=$(systemctl show -p MainPID --value "$UNIT") && listeners=$(port_listeners "$PORT") &&
    systemctl is-active --quiet "$UNIT" && only_pid_listens "$listeners" "$pid"
}

wait_for_xray() {
  local attempt
  for attempt in {1..5}; do
    sleep 1
    if current_xray_listens; then return 0; fi
  done
  return 1
}

valid_port() {
  [[ $1 =~ ^[1-9][0-9]{0,4}$ ]] && (( $1 <= 65535 ))
}

valid_session_ip() {
  valid_ipv4 "$1" || [[ $1 == *:* && $1 =~ ^[A-Fa-f0-9:]+$ ]]
}

ssh_source=''
ssh_client_port=''
ssh_local=''
ssh_port=''
ssh_account=${SUDO_USER:-}
ssh_context=0
read -r ssh_source ssh_client_port ssh_local ssh_port extra <<< "${XRAY_SSH_CONNECTION:-${SSH_CONNECTION:-}}"
if [[ -z $extra ]] && valid_session_ip "$ssh_source" && valid_session_ip "$ssh_local" &&
   valid_port "$ssh_client_port" && valid_port "$ssh_port"; then
  ssh_context=1
fi
if (( ssh_key_only )); then
  [[ $ssh_account =~ ^[A-Za-z_][A-Za-z0-9_.-]*$ && $ssh_account != root ]] && (( ssh_context )) ||
    fail '请以普通管理账号经 SSH 登录，再通过 sudo 传入当前 SSH_CONNECTION。'
  if ! journalctl -u ssh.service --since '30 min ago' -o cat --no-pager |
      grep -F "Accepted publickey for $ssh_account from $ssh_source port $ssh_client_port ssh2" >/dev/null; then
    fail '未在 SSH 日志中确认当前会话用了公钥。请从本机重新建立一次仅公钥连接，再运行本模式。'
  fi
fi

ufw_active=0
firewalld_active=0
if command -v ufw >/dev/null && LC_ALL=C ufw status | grep -Fx 'Status: active' >/dev/null; then
  ufw_active=1
fi
if command -v firewall-cmd >/dev/null && firewall-cmd --state >/dev/null 2>&1; then firewalld_active=1; fi
firewalls=()
if (( ufw_active )); then firewalls+=(UFW); fi
if (( firewalld_active )); then firewalls+=(firewalld); fi

if (( secure_existing )); then
  [[ -f $UNIT_FILE && -f $CONFIG_FILE && -x $XRAY_BIN ]] || fail '未找到本脚本管理的 Xray 安装。'
  [[ -f $CLIENT_FILE && -f $LINK_FILE ]] || fail '未找到已生成的客户端文件。'
  PORT=${PORT:-$(awk '/^    port: [0-9]+$/ {print $2; exit}' "$CLIENT_FILE")}
  valid_port "$PORT" && current_xray_listens || fail '未确认已有 Xray 正在监听。请核对客户端文件中的 port，必要时显式传入 PORT。'
  if [[ -z $SERVER_ADDR ]]; then
    SERVER_ADDR=$(awk '/^    server: / {gsub(/"/, "", $2); print $2; exit}' "$CLIENT_FILE")
  fi
  HARDEN=yes
  printf '\n现有 Xray 加固向导，保留客户端凭据与端口 TCP %s。\n' "$PORT"
elif (( interactive )); then
  PORT=${PORT:-443}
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
else
  PORT=${PORT:-443}
  SERVER_ADDR=${SERVER_ADDR:-auto}
  valid_server_input "$SERVER_ADDR" && resolve_server_addr || fail '请通过 SERVER_ADDR 提供可用的 IPv4 或域名。'
  available_port "$PORT" || fail 'PORT 必须是 1–65535 之间未被其他服务占用的端口。'
  SNI=${SNI:-$DEST}
  valid_dns_name "$DEST" && valid_dns_name "$SNI" || fail 'DEST 和 SNI 必须是域名。'
fi

if (( interactive )) && [[ -z $HARDEN ]]; then
  read_yes_no HARDEN '应用基础加固（fail2ban、APT 自动更新）？[Y/n]：' yes
fi
HARDEN=${HARDEN:-no}
[[ $HARDEN == yes || $HARDEN == no ]] || fail 'HARDEN 只接受 yes 或 no。'
if (( interactive )) && [[ -z $OPEN_FIREWALL ]]; then
  if (( ${#firewalls[@]} )); then
    read_yes_no OPEN_FIREWALL "在活动的 ${firewalls[*]} 中放行 TCP $PORT？[y/N]：" no
  elif [[ $HARDEN == yes ]] && (( ssh_context )); then
    read_yes_no OPEN_FIREWALL "启用 UFW（SSH $ssh_source → TCP $ssh_port，Xray TCP $PORT）？[y/N]：" no
  fi
elif (( ! interactive && ${#firewalls[@]} )); then
  OPEN_FIREWALL=${OPEN_FIREWALL:-yes}
fi
OPEN_FIREWALL=${OPEN_FIREWALL:-no}
[[ $OPEN_FIREWALL == yes || $OPEN_FIREWALL == no ]] || fail 'OPEN_FIREWALL 只接受 yes 或 no。'
new_ufw=0
firewall_summary='保留现有防火墙规则'
if (( ${#firewalls[@]} )) && [[ $OPEN_FIREWALL == yes ]]; then
  firewall_summary="在 ${firewalls[*]} 放行 TCP $PORT"
elif [[ $OPEN_FIREWALL == yes && $HARDEN == yes ]] && (( ssh_context )); then
  new_ufw=1
  firewall_summary="启用 UFW，放行 $ssh_source → SSH TCP $ssh_port，以及 Xray TCP $PORT"
elif [[ $OPEN_FIREWALL == yes && $HARDEN == yes ]]; then
  fail '启用新 UFW 需要已知的当前 SSH 来源与端口。请经 SSH 传入 XRAY_SSH_CONNECTION，或设置 OPEN_FIREWALL=no。'
elif (( ! ${#firewalls[@]} )); then
  firewall_summary='未检测到活动的 UFW/firewalld，请核对主机防火墙和云安全组'
fi
if (( secure_existing )); then
  printf '\n加固摘要\n  Xray：TCP %s，凭据保留\n' "$PORT"
else
  printf '\n部署摘要\n  客户端地址：%s:%s\n  伪装站：%s:443\n  SNI：%s\n  Xray：%s\n' "$SERVER_ADDR" "$PORT" "$DEST" "$SNI" "$XRAY_VER"
fi
printf '  基础加固：%s\n  防火墙：%s\n' "$HARDEN" "$firewall_summary"
printf '  SSH 登录方式：%s\n' "$([[ $ssh_key_only == 1 ]] && printf '切换为仅公钥' || printf '保留现有设置')"
if (( interactive )); then
  read_answer '应用以上设置？[y/N]：'
  [[ ${REPLY,,} == y || ${REPLY,,} == yes ]] || { printf '部署已取消。\n'; exit 0; }
fi

tmp=$(mktemp -d)
backup=''
pending=''
pending_security_path=''
pending_security_unit=''
applying=0
enable_started=0
was_active=0

cleanup() {
  local status=$? file saved recovery_failed=0
  trap - EXIT
  set +e
  if [[ -n $pending_security_path ]]; then
    printf '安装已中断，正在恢复尚未验证的服务设置。\n' >&2
    restore_managed_file "$pending_security_path" || recovery_failed=1
    if [[ $pending_security_unit == "$UNIT" ]]; then
      systemctl daemon-reload && systemctl restart "$UNIT" || recovery_failed=1
    elif [[ $pending_security_unit == ssh.service ]]; then
      sshd -t && systemctl reload ssh.service || recovery_failed=1
    fi
  fi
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
  if (( ! recovery_failed )) || [[ $backup != "$tmp/"* && -z $pending_security_path ]]; then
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
  pending=$(mktemp "${target%/*}/.xray-deploy.XXXXXX") || return 1
  if ! install -m "$mode" -o "$owner" -g "$group" -- "$source" "$pending" || ! mv -fT -- "$pending" "$target"; then
    rm -f -- "$pending"
    pending=''
    return 1
  fi
  pending=''
}

managed_marker='# Managed by vpn-deploy'

install_managed_file() {
  local target=$1 staged=$tmp/${1##*/} previous=$tmp/previous.${1##*/}
  if [[ -e $target || -L $target ]]; then
    if [[ -L $target || ! -f $target || $(head -n 1 -- "$target") != "$managed_marker" ]]; then
      printf '保留现有自定义文件：%s\n' "$target" >&2
      return 1
    fi
    cp -a -- "$target" "$previous" || return 1
  fi
  mkdir -p -- "${target%/*}" || return 1
  { printf '%s\n' "$managed_marker"; cat; } >"$staged" || return 1
  install_file "$staged" "$target" 644
}

restore_managed_file() {
  local target=$1 previous=$tmp/previous.${1##*/}
  if [[ -f $previous ]]; then
    cp --remove-destination -a -- "$previous" "$target"
  else
    rm -f -- "$target"
  fi
}

xray_security_settings() {
  cat <<EOF
User=xray
DynamicUser=yes
LoadCredential=xray.json:$CONFIG_FILE
ExecStart=$XRAY_BIN run -config %d/xray.json
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
EOF
}

secure_running_xray() {
  local unit_user dropin=$UNIT_FILE.d/60-vpn-deploy-security.conf
  unit_user=$(systemctl show -p User --value "$UNIT") || return 1
  if [[ -n $unit_user && $unit_user != root && $unit_user != 0 ]]; then
    printf 'Xray 当前已经由非 root 账户 %s 运行。\n' "$unit_user"
    return 0
  fi
  if ! grep -Fx "ExecStart=$XRAY_BIN run -config $CONFIG_FILE" "$UNIT_FILE" >/dev/null ||
     [[ -n $(systemctl show -p DropInPaths --value "$UNIT") ]]; then
    printf '发现自定义 Xray 启动方式，请手工检查服务的降权设置。\n' >&2
    return 1
  fi
  install_managed_file "$dropin" <<< "$(printf '[Service]\nExecStart=\n'; xray_security_settings)" || return 1
  pending_security_path=$dropin
  pending_security_unit=$UNIT
  if systemctl daemon-reload && systemctl restart "$UNIT" && wait_for_xray &&
     [[ $(systemctl show -p User --value "$UNIT") == xray ]]; then
    pending_security_path=''
    printf 'Xray 已降权并重新监听 TCP %s。\n' "$PORT"
    return 0
  fi
  printf 'Xray 降权验证失败，正在恢复原服务配置。\n' >&2
  if ! restore_managed_file "$dropin" || ! systemctl daemon-reload || ! systemctl restart "$UNIT" || ! wait_for_xray; then
    printf 'Xray 服务恢复未完成，请从控制台检查 systemctl status %s。\n' "$UNIT" >&2
  fi
  pending_security_path=''
  return 1
}

enable_updates() {
  apt-get install -y -qq unattended-upgrades >/dev/null || return 1
  install_managed_file "$APT_PERIODIC" <<'EOF' || return 1
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF
  if systemctl enable --now apt-daily.timer apt-daily-upgrade.timer >/dev/null &&
     [[ $(apt-config shell PERIODIC APT::Periodic::Unattended-Upgrade) == "PERIODIC='1'" ]]; then
    printf '已启用 APT 自动更新，更新范围沿用发行版及本机 APT 配置。\n'
  else
    restore_managed_file "$APT_PERIODIC" || true
    return 1
  fi
}

enable_ssh_fail2ban() {
  local jail_port=$ssh_port attempt
  if ! command -v sshd >/dev/null; then
    printf '未发现 sshd，跳过 SSH fail2ban。\n'
    return 0
  fi
  if (( ! ssh_context )); then
    jail_port=$(sshd -T | awk '/^port [0-9]+$/ {ports = ports sep $2; sep=","} END {print ports}') || return 1
  fi
  [[ $jail_port =~ ^[0-9]+(,[0-9]+)*$ ]] || return 1
  apt-get install -y -qq fail2ban python3-systemd >/dev/null || return 1
  install_managed_file "$FAIL2BAN_DROPIN" <<EOF || return 1
[sshd]
enabled = true
port = $jail_port
backend = systemd
bantime = 15m
findtime = 10m
maxretry = 5
EOF
  if fail2ban-client -t >/dev/null && systemctl enable --now fail2ban.service >/dev/null; then
    for attempt in {1..5}; do
      if fail2ban-client ping >/dev/null 2>&1; then break; fi
      sleep 1
    done
    if fail2ban-client reload >/dev/null && fail2ban-client status sshd >/dev/null; then
      printf '已启用 SSH fail2ban（TCP %s）。\n' "$jail_port"
      return 0
    fi
  fi
  restore_managed_file "$FAIL2BAN_DROPIN" || true
  fail2ban-client reload >/dev/null 2>&1 || true
  return 1
}

apply_ssh_key_only() {
  local conn="host=$ssh_source,addr=$ssh_source,laddr=$ssh_local,lport=$ssh_port" settings root_settings
  install_managed_file "$SSHD_DROPIN" <<'EOF' || return 1
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
EOF
  pending_security_path=$SSHD_DROPIN
  pending_security_unit=ssh.service
  if sshd -t && settings=$(sshd -T -C "user=$ssh_account,$conn") &&
     root_settings=$(sshd -T -C "user=root,$conn") &&
     grep -Fx 'pubkeyauthentication yes' <<< "$settings" >/dev/null &&
     grep -Fx 'passwordauthentication no' <<< "$settings" >/dev/null &&
     grep -Fx 'kbdinteractiveauthentication no' <<< "$settings" >/dev/null &&
     grep -Fx 'permitrootlogin no' <<< "$root_settings" >/dev/null &&
     systemctl reload ssh.service && systemctl is-active --quiet ssh.service; then
    pending_security_path=''
    printf '已启用仅公钥 SSH。请保留当前会话，并从宿主机另开一个窗口验证。\n'
  else
    printf 'SSH 配置验证或重载失败，正在恢复原设置。\n' >&2
    if ! restore_managed_file "$SSHD_DROPIN" || ! sshd -t || ! systemctl reload ssh.service; then
      printf 'SSH 设置恢复未完成，请从控制台检查 ssh.service。\n' >&2
    fi
    pending_security_path=''
    return 1
  fi
}

enable_new_ufw() {
  local existing_rules ruleset_dump
  if systemctl is-active --quiet nftables.service || systemctl is-active --quiet netfilter-persistent.service; then
    printf '检测到其他防火墙管理服务，请手工配置端口。\n' >&2
    return 1
  fi
  apt-get install -y -qq ufw >/dev/null || return 1
  if [[ -z $(port_listeners "$ssh_port") ]]; then
    printf '未确认当前 SSH 端口正在监听，跳过启用 UFW。\n' >&2
    return 1
  fi
  for ruleset_dump in iptables-save ip6tables-save; do
    existing_rules=$("$ruleset_dump") || return 1
    if grep -E '^-A |^:(INPUT|FORWARD|OUTPUT) (DROP|REJECT)' <<< "$existing_rules" >/dev/null; then
      printf '检测到已有防火墙规则，请手工检查 SSH 和 Xray 放行。\n' >&2
      return 1
    fi
  done
  if command -v nft >/dev/null; then
    existing_rules=$(nft list ruleset) || return 1
    if grep -E '^[[:space:]]*chain ' <<< "$existing_rules" >/dev/null; then
      printf '检测到已有 nftables 链，请手工配置放行。\n' >&2
      return 1
    fi
  fi
  ufw allow from "$ssh_source" to any port "$ssh_port" proto tcp &&
    ufw allow "$PORT/tcp" && ufw default deny incoming && ufw default allow outgoing &&
    ufw --force enable && LC_ALL=C ufw status | grep -Fx 'Status: active' >/dev/null
}

apply_firewall() {
  if [[ $OPEN_FIREWALL != yes ]]; then return 0; fi
  if (( new_ufw )); then
    enable_new_ufw || return 1
    printf 'UFW 已启用。保持当前 SSH 会话，另开窗口验证登录。\n'
  else
    if (( ufw_active )); then ufw allow "$PORT/tcp" || return 1; fi
    if (( firewalld_active )); then
      firewall-cmd --permanent --add-port="$PORT/tcp" && firewall-cmd --add-port="$PORT/tcp" || return 1
    fi
  fi
}

finish_deployment() {
  local export_host='管理账号@服务器地址' export_port=22 listener_missing=0
  if [[ $ssh_account =~ ^[A-Za-z_][A-Za-z0-9_.-]*$ ]] && { valid_ipv4 "$SERVER_ADDR" || valid_dns_name "$SERVER_ADDR"; }; then
    export_host=$ssh_account@$SERVER_ADDR
  fi
  if (( ssh_context )); then export_port=$ssh_port; fi
  if current_xray_listens; then
    printf '\nXray 正在监听 TCP %s。\n' "$PORT"
  else
    printf '\n未确认 Xray 仍监听 TCP %s，请检查 systemctl status %s。\n' "$PORT" "$UNIT" >&2
    listener_missing=1
  fi
  printf '  Clash 配置：%s\n  VLESS 链接：%s\n' "$CLIENT_FILE" "$LINK_FILE"
  printf '\n在宿主机打开新终端，执行下列命令通过 SSH 下载。若 SSH 使用不同地址，请修改 HOST。\n'
  printf 'HOST=%q\nSSH_PORT=%q\n' "$export_host" "$export_port"
  cat <<'DOWNLOAD'
CLIENT_DIR=$(mktemp -d "$HOME/vpn-client.XXXXXXXX") &&
  EXPORT_DIR=".vpn-deploy-export.${CLIENT_DIR##*.}" &&
  ssh -t -p "$SSH_PORT" "$HOST" "EXPORT_DIR=$EXPORT_DIR"' && install -d -m 700 "$HOME/$EXPORT_DIR" && sudo install -m 600 -o "$(id -u)" -g "$(id -g)" /root/clash-config.yaml /root/vless-link.txt "$HOME/$EXPORT_DIR/"' &&
  scp -P "$SSH_PORT" "$HOST:$EXPORT_DIR/clash-config.yaml" "$HOST:$EXPORT_DIR/vless-link.txt" "$CLIENT_DIR/" &&
  chmod 600 "$CLIENT_DIR/clash-config.yaml" "$CLIENT_DIR/vless-link.txt" &&
  printf '客户端文件目录：%s\n' "$CLIENT_DIR" &&
  ssh -p "$SSH_PORT" "$HOST" "EXPORT_DIR=$EXPORT_DIR"' && rm -f -- "$HOME/$EXPORT_DIR/clash-config.yaml" "$HOME/$EXPORT_DIR/vless-link.txt" && rmdir -- "$HOME/$EXPORT_DIR"'
DOWNLOAD
  printf '\n将下载目录里的 Clash YAML 导入客户端，核对服务状态与出口。\n'
  return "$listener_missing"
}

apply_security_and_finish() {
  local -a errors=()
  local apt_ready=1
  printf '\n==> 检查基础加固和防火墙\n'
  if [[ $HARDEN == yes ]]; then
    if (( existing )) && ! secure_running_xray; then errors+=('Xray 降权'); fi
    if (( secure_existing )) && ! apt-get update -qq; then
      errors+=('APT 软件源刷新')
      apt_ready=0
    else
      enable_updates || errors+=('APT 自动更新')
    fi
  fi
  apply_firewall || errors+=('防火墙')
  if [[ $HARDEN == yes ]] && (( apt_ready )); then enable_ssh_fail2ban || errors+=('SSH fail2ban'); fi
  if (( ssh_key_only )) && ! apply_ssh_key_only; then errors+=('仅公钥 SSH'); fi
  finish_deployment || errors+=('Xray 监听')
  if (( ${#errors[@]} )); then
    printf '\n以下加固步骤需要复核：%s\n' "${errors[*]}" >&2
    return 1
  fi
}

export DEBIAN_FRONTEND=noninteractive
if (( secure_existing )); then
  apply_security_and_finish
  exit
fi

printf '\n==> 1/5 安装依赖并检查伪装站\n'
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

cat > "$tmp/xray.service" <<EOF
[Unit]
Description=Xray Service
After=network.target nss-lookup.target

[Service]
$(xray_security_settings)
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
if ! wait_for_xray; then
  journalctl -u "$UNIT" -n 20 --no-pager >&2 || true
  fail "未确认 Xray 正在监听 TCP $PORT。"
fi
if (( new_unit )) && [[ $(systemctl show -p User --value "$UNIT") != xray ]]; then
  fail 'Xray 的有效运行用户不是 xray，请检查现有 systemd 覆盖设置。'
fi
install_file "$tmp/clash-config.yaml" "$CLIENT_FILE" 600
install_file "$tmp/vless-link.txt" "$LINK_FILE" 600
if (( new_unit )); then
  enable_started=1
  systemctl enable "$UNIT" >/dev/null
fi
applying=0

printf '==> 5/5 应用安全设置并输出客户端文件\n'
apply_security_and_finish

#!/usr/bin/env bash
# Install the controller or adopt one Xray node from a reviewed repository checkout.
set -euo pipefail
umask 077
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
role=''
public_url=''
controller_url=''
node_name=''
server=''
enrollment_file=''
api_port=10085
while (($#)); do
  case "$1" in
    --controller) role=controller; shift ;;
    --node) role=node; shift ;;
    --upgrade-agent) role=upgrade-agent; shift ;;
    --runtime) role=runtime; shift ;;
    --public-url) public_url=$2; shift 2 ;;
    --controller-url) controller_url=$2; shift 2 ;;
    --name) node_name=$2; shift 2 ;;
    --server) server=$2; shift 2 ;;
    --enrollment-file) enrollment_file=$2; shift 2 ;;
    --api-port) api_port=$2; shift 2 ;;
    -h|--help)
      cat <<'HELP'
管理端：sudo bash install-manager.sh --controller --public-url https://sub.example.com
管理面板：安装后运行 sudo vpn-tui（或 sudo vpnctl tui）
仅安装公共运行环境（Hysteria 2 安装器调用）：sudo bash install-manager.sh --runtime
已有节点纳管：sudo bash install-manager.sh --node --name tokyo-vless --server VPS_IP --controller-url https://sub.example.com --enrollment-file /root/node-enrollment
同机节点可用 http://127.0.0.1:8080 作为 --controller-url。
升级节点程序：sudo bash install-manager.sh --upgrade-agent
--node 会添加 localhost Xray API、校验配置并重启一次 Xray。
需要完整仓库目录和 pyproject.toml、vpn_manager 包。
HELP
      exit 0 ;;
    *) printf '未知参数：%s\n' "$1" >&2; exit 1 ;;
  esac
done
[[ $EUID == 0 ]] || { echo '请使用 sudo 或 root 执行。' >&2; exit 1; }
[[ -f $source_dir/pyproject.toml && -d $source_dir/vpn_manager ]] || { echo '请在完整仓库目录执行。' >&2; exit 1; }
[[ $role == controller || $role == node || $role == upgrade-agent || $role == runtime ]] || { echo '请选择 --controller、--node、--upgrade-agent 或 --runtime。' >&2; exit 1; }
exec {lock_fd}>/run/lock/vpn-manager-install.lock
flock -n "$lock_fd" || { echo '另一个安装进程正在运行。' >&2; exit 1; }
if [[ $role == controller ]]; then
  [[ -n $public_url ]] || { echo '需要 --public-url。' >&2; exit 1; }
elif [[ $role == node ]]; then
  [[ -n $node_name && -n $server && -n $controller_url && -s $enrollment_file ]] || { echo '缺少节点参数或接入码文件。' >&2; exit 1; }
  [[ ! -e /etc/vpn-manager/agent.json ]] || { echo '已有节点身份，请使用 --upgrade-agent。' >&2; exit 1; }
  [[ $api_port =~ ^[1-9][0-9]{0,4}$ ]] && ((api_port<=65535)) || exit 1
  [[ -x /usr/local/bin/xray && -f /usr/local/etc/xray/config.json ]] || { echo '先部署 Xray。' >&2; exit 1; }
  [[ -z $(ss -H -ltn "sport = :$api_port") ]] || { echo 'API 端口已被占用。' >&2; exit 1; }
fi
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3-venv python3-pip ca-certificates curl >/dev/null
install -d -m 755 /opt/vpn-manager/releases
release=$(mktemp -d /opt/vpn-manager/releases/release.XXXXXXXX)
chmod 755 "$release"
old_target=''
if [[ -L /opt/vpn-manager/current ]]; then old_target=$(readlink -f /opt/vpn-manager/current); fi
config_changed=0
backup=''
activated=0
cleanup() {
  status=$?
  trap - EXIT
  set +e
  if ((status)); then
    if ((activated)) && [[ -n $old_target ]]; then
      ln -s "$old_target" /opt/vpn-manager/rollback
      mv -fT /opt/vpn-manager/rollback /opt/vpn-manager/current
      if [[ $role == controller ]]; then systemctl restart vpn-controller.service; fi
      if [[ $role == upgrade-agent || $role == runtime ]]; then systemctl restart vpn-agent.service; fi
    elif ((activated)); then
      systemctl stop vpn-controller.service vpn-agent.service 2>/dev/null || true
      rm -f /opt/vpn-manager/current
    fi
    if ((config_changed)); then
      cp -a "$backup/config.json" /usr/local/etc/xray/config.json
      systemctl restart xray.service
      rm -f /etc/vpn-manager/agent.json
    fi
    printf '安装失败。备份目录：%s\n' "${backup:-尚未修改 Xray}" >&2
  fi
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
# Program files need to be readable by the dedicated controller account.
(
  umask 022
  python3 -m venv "$release/venv"
  "$release/venv/bin/python" -m pip install --disable-pip-version-check -r "$source_dir/requirements-manager.txt" > "$release/install.log" 2>&1
  "$release/venv/bin/python" -m pip install --disable-pip-version-check --no-deps "$source_dir" >> "$release/install.log" 2>&1
)
"$release/venv/bin/python" -m vpn_manager.cli --help >/dev/null
ln -s "$release" /opt/vpn-manager/next
mv -fT /opt/vpn-manager/next /opt/vpn-manager/current
activated=1
if [[ $role == runtime ]]; then echo '公共运行环境已安装。'; exit 0; fi
install -d -m 700 /etc/vpn-manager
if [[ $role == controller ]]; then
  if ! id vpn-manager >/dev/null 2>&1; then useradd --system --home /var/lib/vpn-manager --shell /usr/sbin/nologin vpn-manager; fi
  install -d -m 700 -o vpn-manager -g vpn-manager /var/lib/vpn-manager
  if [[ -f /var/lib/vpn-manager/controller.sqlite3 ]]; then
    backup=$(mktemp -d /root/vpn-manager-upgrade.XXXXXXXX)
    /opt/vpn-manager/current/venv/bin/python -m vpn_manager.cli backup "$backup/controller.sqlite3"
  fi
  runuser -u vpn-manager -- /opt/vpn-manager/current/venv/bin/vpnctl init --public-url "$public_url"
  cat > /usr/local/bin/vpnctl <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
if [[ $EUID == 0 ]]; then
  exec runuser -u vpn-manager -- /opt/vpn-manager/current/venv/bin/vpnctl "$@"
fi
exec /opt/vpn-manager/current/venv/bin/vpnctl "$@"
EOF
  chmod 755 /usr/local/bin/vpnctl
  cat > /usr/local/bin/vpn-tui <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
if [[ ${1:-} == -h || ${1:-} == --help ]]; then
  cat <<'HELP'
用法：vpn-tui
通过 SSH 打开管理面板。按键：1-6 切换视图，↑↓ 移动，Enter 详情，
c 新建，r 续期/刷新，a 加量，s 暂停/恢复，d 删除停用订阅，l 换链接，K 换凭据，
b 备份，? 帮助，q 退出。
HELP
  exit 0
fi
export TERM="${TERM:-xterm-256color}"
export LANG="${LANG:-C.UTF-8}"
export LC_ALL="${LC_ALL:-$LANG}"
if [[ $EUID == 0 ]]; then
  exec runuser -u vpn-manager -- /opt/vpn-manager/current/venv/bin/vpnctl tui "$@"
fi
exec /opt/vpn-manager/current/venv/bin/vpnctl tui "$@"
EOF
  chmod 755 /usr/local/bin/vpn-tui
  cat > /etc/systemd/system/vpn-controller.service <<'EOF'
[Unit]
Description=VPN subscription and node controller
After=network.target
[Service]
User=vpn-manager
Group=vpn-manager
UMask=0077
ExecStart=/opt/vpn-manager/current/venv/bin/uvicorn vpn_manager.api:app --host 127.0.0.1 --port 8080 --no-access-log
Restart=on-failure
RestartSec=3
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ReadWritePaths=/var/lib/vpn-manager
[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable --now vpn-controller.service
  systemctl restart vpn-controller.service
  healthy=0
  for attempt in {1..10}; do
    if curl -q --noproxy '*' -fsS http://127.0.0.1:8080/healthz >/dev/null; then healthy=1; break; fi
    sleep 1
  done
  ((healthy)) || { journalctl -u vpn-controller -n 15 --no-pager; exit 1; }
  echo '管理端已启动。运行 sudo vpnctl menu。订阅域名还需配置 Tunnel 并验收。'
else
  install -d -m 700 /var/lib/vpn-agent
  if [[ $role == node ]]; then
    backup=$(mktemp -d /root/vpn-node-adoption.XXXXXXXX)
    cp -a /usr/local/etc/xray/config.json "$backup/config.json"
    systemctl cat xray.service > "$backup/xray.service.txt"
    /opt/vpn-manager/current/venv/bin/python -m vpn_manager.adopt --output "$backup/candidate.json" \
      --agent-config "$backup/agent.json" --name "$node_name" --server "$server" \
      --controller "$controller_url" --enrollment-file "$enrollment_file" --api-port "$api_port"
    /usr/local/bin/xray run -test -config "$backup/candidate.json" >/dev/null
    /opt/vpn-manager/current/venv/bin/python -c 'import sys;from vpn_manager.agent import Agent;Agent(sys.argv[1]).enroll()' "$backup/agent.json"
    config_changed=1
    config_temp=$(mktemp /usr/local/etc/xray/.vpn-candidate.XXXXXXXX)
    cp --preserve=mode,ownership /usr/local/etc/xray/config.json "$config_temp"
    cat "$backup/candidate.json" > "$config_temp"
    mv -fT "$config_temp" /usr/local/etc/xray/config.json
    install -m 600 "$backup/agent.json" /etc/vpn-manager/agent.json
    systemctl restart xray.service
  fi
  cat > /etc/systemd/system/vpn-agent.service <<'EOF'
[Unit]
Description=VPN node reconciliation agent
After=network-online.target xray.service
Wants=network-online.target
Requires=xray.service
[Service]
User=root
UMask=0077
ExecStart=/opt/vpn-manager/current/venv/bin/vpn-agent --config /etc/vpn-manager/agent.json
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
  systemctl daemon-reload
  systemctl enable --now vpn-agent.service
  systemctl restart vpn-agent.service
  sleep 3
  systemctl is-active --quiet xray.service
  systemctl is-active --quiet vpn-agent.service
  agent_secret_check=/etc/vpn-manager/agent.json
  [[ -s $agent_secret_check ]] || exit 1
  /opt/vpn-manager/current/venv/bin/python -c 'from vpn_manager.agent import Agent;a=Agent("/etc/vpn-manager/agent.json"); print("Xray API 已确认，当前用户数：",len(a.xray.users()))'
  install -m 600 /dev/null /etc/vpn-manager/managed-node
  config_changed=0
  printf '节点已启动。迁移备份：%s\n' "${backup:-原节点配置保留}"
fi

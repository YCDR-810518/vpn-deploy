# Xray VLESS REALITY 交互式部署

在运行 systemd 的 Debian 或 Ubuntu amd64 服务器上安装 Xray，并生成 Clash Verge 或 mihomo 客户端配置。

## 从本机一行启动

先确认能 SSH 登录服务器，且管理账号可用 `sudo`。服务器需要 `curl` 和 `sha256sum`，精简 Debian 缺少 `curl` 时可在服务器上先执行 `sudo apt-get update && sudo apt-get install -y curl`。

在**本机终端**执行下面一行，把 `管理账号@服务器地址` 换成实际 SSH 地址。若使用指定密钥，可在 `ssh -t` 后添加 `-i /路径/私钥`。

```bash
ssh -t 管理账号@服务器地址 'f=$(mktemp) && trap "rm -f -- \"\$f\"" EXIT && curl -q --proto "=https" -fsSL https://raw.githubusercontent.com/YCDR-810518/vpn-deploy/2e59e77591706be9fbce636bf2f85c2dae8e04a9/deploy-xray-reality.sh -o "$f" && printf "%s  %s\n" f445dce6bcd63779a8f2663cdb9783c2fd33a76f3e1f3e6fdcfe6f12884f88de "$f" | sha256sum -c --status && sudo bash "$f"'
```

服务器会下载固定提交中的脚本，先核对 SHA-256，再以 `sudo` 启动向导。`ssh -t` 让你可以直接在本机回答提示。

### 已经登录服务器时

在服务器终端直接执行。

```bash
(f=$(mktemp) && trap 'rm -f -- "$f"' EXIT && curl -q --proto '=https' -fsSL https://raw.githubusercontent.com/YCDR-810518/vpn-deploy/2e59e77591706be9fbce636bf2f85c2dae8e04a9/deploy-xray-reality.sh -o "$f" && printf 'f445dce6bcd63779a8f2663cdb9783c2fd33a76f3e1f3e6fdcfe6f12884f88de  %s\n' "$f" | sha256sum -c --status && sudo bash "$f")
```

## 在向导中填写参数

1. 客户端连接地址填客户端可达的地址。VPS 用公网 IPv4 或域名。VMware NAT 实验用宿主机可达的客机 IPv4，重装后在客机用 `ip -br -4 addr` 确认。
2. 监听端口默认是 TCP `443`。伪装站默认是 `www.samsung.com`，SNI 默认跟随伪装站。VPS 的云安全组需要允许客户端访问所选端口。
3. 核对摘要，输入 `y` 开始安装，直接回车取消。覆盖已有部署时需输入 `REPLACE` 并再次确认，脚本会备份旧文件后生成新凭据。

## 取回配置并验证

在服务器用 `systemctl is-active xray` 确认服务状态。然后在本机执行下面的命令取回客户端 YAML。文件会下载到权限受限的临时目录，下载成功后清理服务器上管理账号目录里的副本。如使用单独的 SSH 私钥，给这里的 `ssh` 和 `scp` 也加相同的 `-i` 参数。

```bash
HOST='管理账号@服务器地址'
CLIENT_DIR=$(mktemp -d)
ssh -t "$HOST" 'install -d -m 700 "$HOME/vpn-deploy" && sudo install -m 600 -o "$(id -u)" -g "$(id -g)" /root/clash-config.yaml "$HOME/vpn-deploy/clash-config.yaml"' &&
  scp "$HOST:vpn-deploy/clash-config.yaml" "$CLIENT_DIR/clash-config.yaml" &&
  chmod 600 "$CLIENT_DIR/clash-config.yaml" &&
  printf '客户端配置：%s\n' "$CLIENT_DIR/clash-config.yaml" &&
  ssh "$HOST" 'rm -f -- "$HOME/vpn-deploy/clash-config.yaml"'
```

将输出路径里的 YAML 导入 Clash Verge，选用规则模式。经 Clash 发出一次实际请求，确认日志命中 `PROXY[vps-reality]`。VPS 场景还要核对实际公网出口。

`/root/clash-config.yaml` 和 `/root/vless-link.txt` 含客户端凭据，请存放在仓库之外。

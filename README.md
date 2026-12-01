# Xray VLESS REALITY 交互式部署

适用于运行 systemd 的 Debian 或 Ubuntu amd64。部署脚本安装 Xray，生成 Clash YAML 和 VLESS 链接，并提供基础安全设置。

## 从本机一行启动

已有可用的 SSH、`sudo` 和 `curl` 时，在**宿主机终端**执行下面一行。把 `管理账号@服务器地址` 换成实际 SSH 地址，指定密钥时在 `ssh -t` 后加 `-i /路径/私钥`。

```bash
ssh -t 管理账号@服务器地址 'f=$(mktemp) && trap "rm -f -- \"\$f\"" EXIT && curl -q --proto "=https" -fsSL https://raw.githubusercontent.com/YCDR-810518/vpn-deploy/4a12b141666a76d4fe2f11b64f04abe87200f988/deploy-xray-reality.sh -o "$f" && printf "%s  %s\n" 988868c3f67d04daf268eecc8205f552073aa35faaa7e28826f930889e27ca5d "$f" | sha256sum -c --status && sudo env XRAY_SSH_CONNECTION="${SSH_CONNECTION:-}" bash "$f"'
```

服务器下载固定提交的脚本并校验 SHA-256。向导通过 SSH 终端读取输入。

## 初次部署指南

### 1 在 VMware 控制台确认地址和账号

在 `debian login:` 输入安装时创建的用户名，输入密码后等到类似 `管理账号@debian:~$` 的命令行提示符。密码输入时屏幕不会显示字符。主机名可以保留 `debian`。向导中的 SNI 默认是 `www.samsung.com`，而连接地址是客户端可达的客机 IPv4 或 VPS 地址。

```bash
ip -br -4 addr
systemctl is-active ssh
```

使用状态为 `UP` 的客机网卡地址，去掉末尾的 `/24` 等前缀长度。每次重装后重新确认地址。VPS 使用供应商提供的终端控制台和可达地址。

### 2 准备 SSH curl 和 sudo

如果 `sudo` 已可用，可在服务器控制台执行：

```bash
sudo apt-get update && sudo apt-get install -y openssh-server curl
sudo systemctl enable --now ssh
```

如果出现 `sudo: 未找到命令`，在服务器控制台运行 `su -`，输入安装时设置的 **root 密码**。看到 `root@debian:~#` 后执行下面的命令，替换 `你的管理账号`。

```bash
apt-get update && apt-get install -y sudo openssh-server curl && adduser 你的管理账号 sudo
systemctl enable --now ssh
exit
```

已有 SSH 会话时，退出并重新登录，让新增的组权限生效。

### 3 从宿主机验证首次 SSH 登录

先在**服务器控制台**查看 ED25519 主机密钥指纹：

```bash
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

再到**宿主机终端**连接：

```bash
ssh 管理账号@服务器地址
```

首次连接提示 `Are you sure you want to continue connecting` 时，对照服务器控制台的 `SHA256:...`。完全一致才输入 `yes`，随后输入普通管理账号密码。重装后如同一地址的旧指纹冲突，确认新指纹确实属于这台服务器后，在宿主机执行 `ssh-keygen -R 服务器地址`，再重连比对。

成功看到远端命令行后，执行下面的检查。出现 `/usr/bin/curl` 即可启动向导。

```bash
sudo -v && command -v curl
```

### 4 启动部署向导

可在宿主机使用上面的一行命令，也可以在当前已经登录的 **SSH 窗口**运行：

```bash
(f=$(mktemp) && trap 'rm -f -- "$f"' EXIT && curl -q --proto '=https' -fsSL https://raw.githubusercontent.com/YCDR-810518/vpn-deploy/4a12b141666a76d4fe2f11b64f04abe87200f988/deploy-xray-reality.sh -o "$f" && printf '988868c3f67d04daf268eecc8205f552073aa35faaa7e28826f930889e27ca5d  %s\n' "$f" | sha256sum -c --status && sudo env XRAY_SSH_CONNECTION="${SSH_CONNECTION:-}" bash "$f")
```

1. VMware NAT 填宿主机可达的客机 IPv4。VPS 填客户端可达的公网 IPv4 或域名。
2. Xray 监听端口默认是 `443`。伪装站和 SNI 分别回车可使用默认值。
3. 基础加固默认选中，配置 SSH fail2ban 和 APT 自动更新。新装的 Xray 始终使用非 root 身份运行。
4. 防火墙需要单独确认。已有 UFW 或 firewalld 时只追加 Xray 端口。启用新 UFW 前，向导会显示并先放行当前 SSH 来源和实际端口，再放行 Xray 端口。请核对摘要，并保留控制台或已有 SSH 会话。VPS 的云安全组需要另外核对。
5. 输入 `y` 开始。看到 `Xray 正在监听 TCP ...` 后，从宿主机另开窗口确认 SSH 可用，再取回客户端文件。

## 给已有安装补做加固

如果已经部署成功，在当前 SSH 窗口运行下面的命令。它保留原有 UUID、密钥、short ID 和下载文件。旧的 root 运行方式会尝试迁移，启动验证失败时恢复原服务设置。

```bash
(f=$(mktemp) && trap 'rm -f -- "$f"' EXIT && curl -q --proto '=https' -fsSL https://raw.githubusercontent.com/YCDR-810518/vpn-deploy/4a12b141666a76d4fe2f11b64f04abe87200f988/deploy-xray-reality.sh -o "$f" && printf '988868c3f67d04daf268eecc8205f552073aa35faaa7e28826f930889e27ca5d  %s\n' "$f" | sha256sum -c --status && sudo env XRAY_SSH_CONNECTION="${SSH_CONNECTION:-}" bash "$f" --secure-existing)
```

### 可选的仅公钥 SSH

确认普通账号可用 `sudo`，并保留当前会话或控制台。先在宿主机准备并上传公钥。已有 SSH 密钥可直接复用。

```bash
test -f "$HOME/.ssh/vpn-deploy-ed25519" || ssh-keygen -t ed25519 -f "$HOME/.ssh/vpn-deploy-ed25519"
ssh-copy-id -i "$HOME/.ssh/vpn-deploy-ed25519.pub" 管理账号@服务器地址
ssh -t -i "$HOME/.ssh/vpn-deploy-ed25519" -o IdentitiesOnly=yes -o PasswordAuthentication=no -o KbdInteractiveAuthentication=no 管理账号@服务器地址
```

只有第二个、仅允许公钥的连接成功后，才在该会话运行上一段加固命令，并在 `--secure-existing` 后加 `--ssh-key-only`。脚本会核对当前登录日志、验证生效配置，再关闭 SSH 密码和 root 登录。重新开窗口验证公钥登录后，再关闭旧会话。

## 通过 SSH 下载客户端文件

部署脚本末尾会打印可复制的下载命令。`scp` 使用 SSH 传输。下面从**宿主机终端**执行，并替换 `HOST` 和 `SSH_PORT`。若使用指定私钥，在 `ssh` 和 `scp` 中添加同样的 `-i` 参数。

```bash
HOST='管理账号@服务器地址'
SSH_PORT=22
CLIENT_DIR=$(mktemp -d "$HOME/vpn-client.XXXXXXXX") &&
  EXPORT_DIR=".vpn-deploy-export.${CLIENT_DIR##*.}" &&
  ssh -t -p "$SSH_PORT" "$HOST" "EXPORT_DIR=$EXPORT_DIR"' && install -d -m 700 "$HOME/$EXPORT_DIR" && sudo install -m 600 -o "$(id -u)" -g "$(id -g)" /root/clash-config.yaml /root/vless-link.txt "$HOME/$EXPORT_DIR/"' &&
  scp -P "$SSH_PORT" "$HOST:$EXPORT_DIR/clash-config.yaml" "$HOST:$EXPORT_DIR/vless-link.txt" "$CLIENT_DIR/" &&
  chmod 600 "$CLIENT_DIR/clash-config.yaml" "$CLIENT_DIR/vless-link.txt" &&
  printf '客户端文件目录：%s\n' "$CLIENT_DIR" &&
  ssh -p "$SSH_PORT" "$HOST" "EXPORT_DIR=$EXPORT_DIR"' && rm -f -- "$HOME/$EXPORT_DIR/clash-config.yaml" "$HOME/$EXPORT_DIR/vless-link.txt" && rmdir -- "$HOME/$EXPORT_DIR"'
```

命令下载两份文件到宿主机的 `~/vpn-client.*` 目录，成功后清理远端临时副本。导入目录里的 `clash-config.yaml`，用规则模式发出实际请求，确认日志命中 `PROXY[vps-reality]`。VPS 还应核对公网出口。`clash-config.yaml` 和 `vless-link.txt` 都含客户端凭据，请存放在仓库之外。

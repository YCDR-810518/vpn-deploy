# Xray VLESS REALITY 交互式部署

> 2026-12-06 更新：面板按「服务器 + 协议」管理独立线路，例如 `tokyo-vless`、`tokyo-hysteria2`；节点组支持搜索、多选、批量勾选。新增 `install-hysteria2.sh`，Hysteria 2 已接入订阅、计量、额度和停用机制。
>
> **新增服务器与双协议的实际步骤：[双协议与新增服务器指南](双协议与新增服务器指南.md)。** 只在一台服务器安装控制器，其它服务器安装节点服务和 agent。


适用于运行 systemd 的 Debian 或 Ubuntu amd64。脚本安装 Xray，生成 Clash YAML 和 VLESS 链接，并提供基础加固。

## 从本机一行启动

完成[初次部署指南](#初次部署指南)里的公钥登录验证后，在管理电脑运行下面一行。示例使用 SSH 别名 `vpn-vps`。

```bash
ssh -t vpn-vps 'f=$(mktemp) && trap "rm -f -- \"\$f\"" EXIT && curl -q --proto "=https" -fsSL https://raw.githubusercontent.com/YCDR-810518/vpn-deploy/4a12b141666a76d4fe2f11b64f04abe87200f988/deploy-xray-reality.sh -o "$f" && printf "%s  %s\n" 988868c3f67d04daf268eecc8205f552073aa35faaa7e28826f930889e27ca5d "$f" | sha256sum -c --status && sudo env XRAY_SSH_CONNECTION="${SSH_CONNECTION:-}" bash "$f"'
```

服务器会通过 HTTPS 从 GitHub 下载固定版本，校验 SHA-256，再打开交互向导。SSH 密钥用于连接 VPS。GitHub 仓库只需存放脚本和文档。

## 初次部署指南

### 1 在管理电脑准备 SSH 密钥

在你要用来管理服务器的电脑上生成或复用一对 SSH 密钥。SSH 客户端用私钥签名，VPS 用登记的公钥验证签名。

| 文件或凭据 | 放在哪里 | 用途 |
| --- | --- | --- |
| `~/.ssh/vpn-deploy-ed25519` | 管理电脑 | **登录私钥**。配置 `IdentityFile` 或运行 `ssh -i` 时用这个文件。 |
| `~/.ssh/vpn-deploy-ed25519.pub` | Vultr 的 **SSH Keys** 或 VPS 上目标账号的 `~/.ssh/authorized_keys` | **登录公钥**。复制以 `ssh-ed25519` 开头的整行。 |
| `/etc/ssh/ssh_host_ed25519_key.pub` | VPS | **服务器的主机公钥**。第一次连接时，对照它的指纹确认服务器身份。 |

上面是示例文件名。先运行 `ls ~/.ssh/*.pub` 查看自己的公钥文件。已有要用的密钥时沿用它的实际文件名。首次生成时运行下面的命令，如提示覆盖已有文件，请选择保留原文件。

```bash
mkdir -p ~/.ssh && chmod 700 ~/.ssh
ssh-keygen -t ed25519 -f ~/.ssh/vpn-deploy-ed25519
```

上传前用下面的命令查看公钥和指纹。Vultr 要粘贴的是第一条输出的整行。

```bash
cat ~/.ssh/vpn-deploy-ed25519.pub
ssh-keygen -lf ~/.ssh/vpn-deploy-ed25519.pub
```

如果私钥仍在，只丢了 `.pub` 文件，可以在本机用 `ssh-keygen -y -f ~/.ssh/vpn-deploy-ed25519` 重新打印公钥。登录私钥始终保存在管理电脑，Vultr 实例只需要你的登录公钥。换管理电脑时，可以为新电脑单独生成一对，把它的公钥追加到服务器，并在移除旧公钥前验证新电脑能登录。

### 2 选择新建实例或给已有机器添加公钥

**新建 Vultr VPS**。先在 Vultr 的 **SSH Keys → Add SSH Key** 添加公钥，再创建实例。镜像选 **Operating System → Debian 13 x64**，保留 **Public IPv4**，在 **Server Settings → SSH Keys** 选中刚添加的公钥。如果可用，启用 **Limited User Login**，以实例详情页显示的普通账号登录，通常是 `linuxuser`。如绑定了云防火墙，确认管理来源能访问 SSH 的 TCP `22`，使用节点的客户端能访问 Xray 的 TCP `443` 或你选用的端口。[Vultr 创建实例](https://docs.vultr.com/products/compute/instances/cloud-compute/provisioning) · [普通账号登录](https://docs.vultr.com/support/products/orchestration/ssh-keys/how-do-i-use-an-ssh-key-with-a-non-root-user-on-a-vultr-instance)

**已有 Vultr VPS 或 VMware 客机**。Vultr 的 **Add SSH Key** 用于登记供创建实例时选择的公钥。已有实例可以在 **View Console** 登录后直接追加。面板里的 **Reinstall SSH Keys** 会清空磁盘并重装。[Vultr 给已有实例添加公钥](https://docs.vultr.com/how-to-add-and-delete-ssh-keys)

全新的 VMware 客机先在控制台用 `ip -br -4 addr` 确认宿主机可达的客机 IP。精简 Debian 如果缺少 SSH 或 `curl`，可以在控制台使用 `sudo apt-get update && sudo apt-get install -y openssh-server curl`，再用 `sudo systemctl enable --now ssh` 启用 SSH。

如果出现 `sudo: 未找到命令`，在 VMware 控制台用安装时设置的 root 密码执行 `su -`，然后运行下面两行。完成后重新登录普通账号，让新增的组权限生效。

```bash
apt-get update && apt-get install -y sudo openssh-server curl && adduser 你的管理账号 sudo
systemctl enable --now ssh
```

需要给已有机器追加公钥时，在服务器控制台或已有会话切换到**实际用于 SSH 登录的普通账号**。运行下面三行，粘贴本机 `.pub` 的整行，回车，再按 **Ctrl+D**。已有公钥会保留。

```bash
umask 077
mkdir -p ~/.ssh && chmod 700 ~/.ssh
cat >> ~/.ssh/authorized_keys
```

回到命令提示符后运行 `chmod 600 ~/.ssh/authorized_keys`。

### 3 验证主机指纹和公钥登录

在**管理电脑**的 `~/.ssh/config` 添加下面一段，把示例 IPv4、账号和私钥路径换成实际值。Vultr VPS 使用实例详情页的公网 IPv4。已有同名条目时更新那一段。保存后运行 `chmod 600 ~/.ssh/config`。别名让登录、部署和下载共用同一套连接设置。[OpenSSH 配置说明](https://man.openbsd.org/ssh_config)

```sshconfig
Host vpn-vps
    HostName 203.0.113.10
    User linuxuser
    Port 22
    IdentityFile ~/.ssh/vpn-deploy-ed25519
    IdentitiesOnly yes
```

先在**服务器控制台**查看主机指纹：

```bash
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

再从**管理电脑**测试只用公钥登录：

```bash
ssh -o PreferredAuthentications=publickey vpn-vps
```

第一次连接时，将提示中的 ED25519 `SHA256:...` 与服务器控制台的输出逐字核对，完全一致再确认。提示 `Enter passphrase for key` 时，输入的是生成私钥时设置的口令。也可以直接指定私钥，省去别名配置：

```bash
ssh -i ~/.ssh/vpn-deploy-ed25519 -o IdentitiesOnly=yes -o PreferredAuthentications=publickey linuxuser@203.0.113.10
```

登录后在服务器检查 `sudo` 和 `curl`：

```bash
sudo -v && command -v curl
```

如果云实例缺少 `curl`，登录后运行 `sudo apt-get update && sudo apt-get install -y curl`。

### 4 启动部署向导

可以从管理电脑运行[一行启动命令](#从本机一行启动)。已通过 SSH 登录的情况下，可以在当前服务器窗口直接执行：

```bash
(f=$(mktemp) && trap 'rm -f -- "$f"' EXIT && curl -q --proto '=https' -fsSL https://raw.githubusercontent.com/YCDR-810518/vpn-deploy/4a12b141666a76d4fe2f11b64f04abe87200f988/deploy-xray-reality.sh -o "$f" && printf '988868c3f67d04daf268eecc8205f552073aa35faaa7e28826f930889e27ca5d  %s\n' "$f" | sha256sum -c --status && sudo env XRAY_SSH_CONNECTION="${SSH_CONNECTION:-}" bash "$f")
```

1. 客户端连接地址填客户端可达的公网 IPv4 或域名。VMware NAT 测试填客机 IPv4。
2. Xray 端口默认 `443`。伪装站和 SNI 分别回车可用默认值。
3. 基础加固默认选中，会配置 SSH fail2ban 和 APT 自动更新。新装的 Xray 使用非 root 身份。
4. 防火墙变更需要单独确认。已有 UFW 或 firewalld 时，可在向导中选择放行 Xray 端口。启用新 UFW 时，先放行当前 SSH 来源和端口，再放行 Xray。Vultr 云防火墙在控制台单独核对。
5. 确认摘要后输入 `y`。看到 `Xray 正在监听 TCP ...` 后，先另开终端复验 SSH，再下载客户端文件。

## SSH 报错怎么排查

| 报错 | 先检查什么 |
| --- | --- |
| `Identity file ... not accessible` | 核对本机密钥的实际文件名和路径，`-i` 使用私钥文件。 |
| `Connection closed` 或握手超时 | 如果本机开了 Clash TUN，先暂停 TUN 重试。需要继续排查时，从 Vultr **View Console** 检查 `sudo systemctl status ssh`、`sudo journalctl -u ssh -n 40 --no-pager` 和防火墙的 TCP `22`。 |
| `Permission denied (publickey)` | 核对 Vultr 实例显示的用户名，确认与本机私钥配对的那条公钥已放入该账号的 `authorized_keys`。 |
| `REMOTE HOST IDENTIFICATION HAS CHANGED` | 先确认是否确实重装或更换过实例，再从控制台核对新主机指纹。确认无误后，清除对应的旧记录，再重连核对。 |

[Vultr SSH 握手排查](https://docs.vultr.com/support/products/compute/instances/how-to-troubleshoot-ssh-protocol-issues)

## 给已有安装补做加固

加固现有节点时会保留 UUID、密钥、short ID 和已生成的客户端文件。使用下面的命令：

```bash
(f=$(mktemp) && trap 'rm -f -- "$f"' EXIT && curl -q --proto '=https' -fsSL https://raw.githubusercontent.com/YCDR-810518/vpn-deploy/4a12b141666a76d4fe2f11b64f04abe87200f988/deploy-xray-reality.sh -o "$f" && printf '988868c3f67d04daf268eecc8205f552073aa35faaa7e28826f930889e27ca5d  %s\n' "$f" | sha256sum -c --status && sudo env XRAY_SSH_CONNECTION="${SSH_CONNECTION:-}" bash "$f" --secure-existing)
```

要启用仅公钥 SSH，先保留控制台或原会话，另开终端成功执行 `ssh -o PreferredAuthentications=publickey vpn-vps`。在**新登录的公钥会话里**运行上一段加固命令，在 `--secure-existing` 后加入 `--ssh-key-only`。脚本会核对当前会话的登录日志，并验证生效配置后才关闭密码和 root 登录。再开一个终端验证公钥登录后，关闭原会话。

## 桌面目录里的脚本

本机目前用于测试的密钥文件是 `~/.ssh/debian_vm_test`。沿用它时，SSH 配置的 `IdentityFile` 填这个路径，上传的是同名的 `.pub` 文件。

这次 VMware 客机的示例登录是 `yaochen@172.16.48.130`。重装或 DHCP 地址变动后，以控制台显示为准。

`harden-server.sh` 是旧入口，现在转调 `deploy-xray-reality.sh --secure-existing`。启用仅公钥 SSH 仍需先验证公钥会话，并传入当前 SSH 连接信息。

如果要部署桌面目录里修改过的版本，先从宿主机上传本地脚本：

```bash
HOST=vpn-vps
SRC='/home/yc666/桌面/vpn-deploy'
ssh "$HOST" 'install -d -m 700 "$HOME/vpn-deploy"' &&
  scp "$SRC/deploy-xray-reality.sh" "$HOST:vpn-deploy/" &&
  ssh -t "$HOST" 'cd "$HOME/vpn-deploy" && sudo env XRAY_SSH_CONNECTION="${SSH_CONNECTION:-}" bash deploy-xray-reality.sh'
```

无人值守模式使用 `--non-interactive`。用 `HARDEN=yes` 启用基础软件加固，用 `OPEN_FIREWALL=yes` 明确选择防火墙变更。需要覆盖现有凭据时，才使用 `--replace-existing`。

## 文件

| 文件 | 用途 |
|---|---|
| `deploy-xray-reality.sh` | 服务端交互式部署脚本（在 Debian / Ubuntu 的 amd64 服务器上以 root 运行） |
| `harden-server.sh` | 旧加固入口，转调部署脚本的 `--secure-existing` |
| `clash-test-vm.yaml` | 本地虚拟机测试用的 Clash 配置（整份导入用） |
| `verge-global-script.js` | **自定义规则用这个**：粘贴到「全局扩展脚本」 |

## 自定义规则（重要）

你这版 Clash Verge 的「订阅」页只有 **Merge / Script** 全局扩展，没有独立的
「代理/代理组/规则」扩展卡片。因此请使用：

- `verge-global-script.js` —— 粘贴到「订阅 → 全局扩展脚本」，保存后重启内核

它会给订阅配置追加节点 `固定出口-VPS`、策略组 `固定出口组` 和交易所域名规则。同名定义会沿用订阅中已有的内容，应用后应核对组只包含预期节点，并确认规则位于兜底规则之前。

`verge-ext-*.yaml` 三个文件是给带独立扩展卡片的版本用的，**你这版用不上，忽略即可**。

### 如何按需增删（修改 `verge-global-script.js`）

只需改脚本里的三个地方，其余内容不要动。用文本编辑器打开文件，改完保存，
再回到 Clash Verge 的「全局扩展脚本」粘贴、保存、重启内核。

#### 1. 增删域名规则

找到 `var rules = [` 到 `];` 之间的部分，一行一条：

```js
var rules = [
  "DOMAIN-SUFFIX,binance.com,固定出口组",
  "DOMAIN-SUFFIX,okx.com,固定出口组",
  "IP-CIDR,1.2.3.4/32,固定出口组,no-resolve"
];
```

- **增加**：照着现有行复制一行，改域名，注意行尾加英文逗号 `,`（最后一行可以不加）。
- **删除**：整行删掉即可；也可以在该行前面加 `//` 注释掉，方便以后恢复。
- **规则类型**：`DOMAIN-SUFFIX`（域名及所有子域，最常用）、`DOMAIN`（精确匹配）、
  `DOMAIN-KEYWORD`（关键词）、`IP-CIDR`（IP 段）。
- 规则的第三个字段填写策略组名。这些规则使用 `固定出口组`。

#### 2. 增加指定 IP / 设备的规则

目标 IP 用 `IP-CIDR`。末尾的 `no-resolve` 表示这条规则不会主动触发 DNS 解析。设备来源 IP 用 `SRC-IP-CIDR`，该设备的流量需已进入 mihomo。

```js
"IP-CIDR,1.2.3.4/32,固定出口组,no-resolve",
"SRC-IP-CIDR,192.168.1.100/32,固定出口组",
```

#### 3. 正式 VPS 部署后替换节点凭据

按本次部署生成的 YAML 更新脚本开头 `var node = { ... }` 中的字段。

| 字段 | 替换为 |
|---|---|
| `server` | VPS 公网 IP（本地测试是 `172.16.48.128`） |
| `port` | 本次部署的监听端口 |
| `uuid` | 服务端 `/root/clash-config.yaml` 里的 `uuid` |
| `servername` | 同上文件 `servername`，对应部署时填写的 SNI |
| `public-key` | 同上文件 `reality-opts.public-key` |
| `short-id` | 同上文件 `reality-opts.short-id` |

VMware 重装后以客机当前 IP 和本次生成的配置为准。伪装站与 SNI 可以不同，客户端使用服务器配置实际接受的 SNI。

#### 4. 保存与验证

1.「订阅 → 全局扩展脚本」→ 粘贴 → **保存**
2. 重启内核（或重启 Clash Verge）
3.「代理」页确认出现 `固定出口组` 和 `固定出口-VPS`，并选中它们
4.「测试」页测延迟。用现有订阅做下面的出口测试时，先临时在 `rules` 开头加上 `"DOMAIN,www.cloudflare.com,固定出口组",`，保存并重新加载。验收后移除临时规则。

```bash
curl --noproxy '' --proxy http://127.0.0.1:7897 -fsS https://www.cloudflare.com/cdn-cgi/trace | grep -E '^ip=|^loc='
```

5.「日志」页搜 `固定出口组`，能看到 `match ... using 固定出口组[固定出口-VPS]` 即规则生效。

> 常见错误：漏了英文逗号、用了中文引号、把 `function main` 或 `return config;` 删掉。
> 改坏了可以点脚本窗口的「重置为默认值」恢复，再重新粘贴本文件。

## 加密货币场景补充说明

- **助记词、私钥、Keystore 绝不要放在 VPS 上，也不要经过任何网络传输。**
- 交易所 API Key：关闭提币权限、绑定 VPS 出口 IP、开启 2FA；只保存在本地。
- 代理只负责传输，**不要关闭目标站点的 TLS 证书校验**——VPS 本身不是可信节点。
- 独立配置使用 `MATCH,PROXY`，测试时所有进入该配置的请求走 Xray 节点。使用现有订阅时，核对目标域名命中只含自建节点的 `固定出口组`，并在节点不可达时验证目标请求失败。
- 定期在服务器上做：`apt list --upgradable`、检查 `last` 登录记录、轮换 UUID 和 shortId。
- 不要在 VPS 上安装钱包、浏览器、第三方面板或 Docker，避免扩大攻击面。

## 二、导入 Clash Verge

1. 「配置 / Profiles」→ 导入 → **本地文件** → 选择 `clash-config.yaml`
2. 启用该配置，在「代理」里选中 `vps-reality`
3. 需要固定出口的服务，把代理指向 `127.0.0.1:7897`（混合端口，HTTP/SOCKS 均可）

## 三、关键注意事项

### 1. Xray 与 mihomo 版本

目前脚本默认安装 **Xray 25.9.11**。旧测试记录中，**Xray 26.11.9 + mihomo 1.19.34** 报过 `REALITY authentication failed`。变更版本前，用目标版本组合验证连通性和实际规则命中。

### 2. 本地虚拟机测试的局限

虚拟机走 VMware NAT，脚本探测到的「公网 IP」其实是宿主机的出口 IP。
测试时在向导的「客户端连接地址」填写客机当前地址，例如 `172.16.48.128`。

虚拟机 IP 由 DHCP 分配，重启后可能变化，导入配置前先确认：

```bash
ip -br addr
```

### 3. 固定出口的注意事项

- 整份独立 YAML 使用 `MATCH,PROXY`。在现有订阅上使用全局脚本时，按目标域名逐项确认规则命中和故障行为。
- 只开「系统代理」不会覆盖后台服务、Docker 容器；这类场景需要 TUN 模式或单独设置代理环境变量。
- 目标平台若做 IP 信誉判断，数据中心 IP 仍可能被限制，这不是协议能解决的。

### 4. 安全

- 配置文件和链接等同于密码，不要外传。
- 服务端配置权限已设为 `600`。
- 建议后续加：`ufw` 只放行 22/443、SSH 禁用密码登录、定期更新系统。

## 通过 SSH 下载客户端文件

部署结尾会打印下载命令。使用 SSH 别名时，在管理电脑也可直接运行下列命令，`ssh` 和 `scp` 都会使用别名里的账号、端口和私钥。也可以把 `HOST` 换成 `管理账号@服务器地址`，并给下面每条 `ssh` 和 `scp` 添加同样的 `-i 私钥路径`。如果 SSH 使用非默认端口，`ssh` 用 `-p`，`scp` 用 `-P`。

```bash
HOST=vpn-vps
CLIENT_DIR=$(mktemp -d "$HOME/vpn-client.XXXXXXXX") &&
  EXPORT_DIR=".vpn-deploy-export.${CLIENT_DIR##*.}" &&
  ssh -t "$HOST" "EXPORT_DIR=$EXPORT_DIR"' && install -d -m 700 "$HOME/$EXPORT_DIR" && sudo install -m 600 -o "$(id -u)" -g "$(id -g)" /root/clash-config.yaml /root/vless-link.txt "$HOME/$EXPORT_DIR/"' &&
  scp "$HOST:$EXPORT_DIR/clash-config.yaml" "$HOST:$EXPORT_DIR/vless-link.txt" "$CLIENT_DIR/" &&
  chmod 600 "$CLIENT_DIR/clash-config.yaml" "$CLIENT_DIR/vless-link.txt" &&
  printf '客户端文件目录：%s\n' "$CLIENT_DIR" &&
  ssh "$HOST" "EXPORT_DIR=$EXPORT_DIR"' && rm -f -- "$HOME/$EXPORT_DIR/clash-config.yaml" "$HOME/$EXPORT_DIR/vless-link.txt" && rmdir -- "$HOME/$EXPORT_DIR"'
```

文件会下载到管理电脑的 `~/vpn-client.*`，成功后清理远端临时副本。

## 导入 Clash 和共享节点

在 Clash Verge Rev 选择 **订阅 → 新建 → 本地 → 选择文件**，导入 `clash-config.yaml`，启用新配置，再测试 `vps-reality`。顶部的远程订阅输入框接收 HTTP(S) 配置地址。需要用 `vless://` 时，使用支持单节点链接的客户端入口。[Clash Verge 本地配置导入](https://www.clashverge.dev/guide/profile.html)

在装有 Clash 的设备上通过混合代理端口测出口。若端口与示例不同，换成设置里的实际端口。VPS 场景应看到自己的 VPS 公网 IP。

```bash
curl --noproxy '' --proxy http://127.0.0.1:7897 --max-time 15 -fsS https://www.cloudflare.com/cdn-cgi/trace | grep '^ip='
```

给别人使用节点时，私下传送 `clash-config.yaml`，对方用兼容 VLESS REALITY 的客户端导入，并确保自己的网络能连到节点端口。这份配置会把进入 Clash 的流量交给 VPS。YAML 和 `vless-link.txt` 都含节点访问凭据，保存在仓库之外。共用同一份节点凭据会共用 VPS 出口和流量额度。需要单独撤销某人的节点权限时，给每个人配置独立 UUID。SSH 登录私钥只用于服务器管理。

## 订阅管理部署方案

面向多客户销售的「单管理端 + 多节点」架构、分阶段部署命令、额度规则和上线验收清单，见 [详细部署方案](详细部署方案.md)。

订阅域名（如 `sub.yvpn-faster-better.bid`）通过 Cloudflare Tunnel 暴露。DNS 必须是 **CNAME 指向 `<Tunnel UUID>.cfargotunnel.com`** 并开启橙云；**不要**添加指向 VPS IP 的 A 记录，否则会得到 521/522。安装与验收步骤见详细部署方案的阶段 E。

## 命令行 TUI 管理面板

管理端安装后，通过 SSH 运行：

```bash
ssh -t vpn-tokyo
sudo vpn-tui
```

也可以使用 `sudo vpnctl tui`；`sudo vpnctl menu` 在交互式终端里同样会打开 TUI。TUI 只依赖 Python 标准库 `curses`，不额外占资源。

完整的界面、按键、常见任务和故障排查见 [TUI 使用说明](TUI使用说明.md)。

| 视图 | 常用按键 |
| --- | --- |
| 概览 | `↑↓` 选择节点，`Enter` 进入节点视图，`r` 刷新，`b` 备份 |
| 节点 | `c` 新建，`i` 重发接入码，`x` 撤销，`Enter` 详情 |
| 节点组 | `c` 新建，`e` 编辑节点列表，`Enter` 详情 |
| 订阅 | `c` 开通，`u` 用量，`r` 续期，`a` 加量，`s` 暂停/恢复，`d` 删除停用，`l` 换链接，`K` 换凭据 |
| 全局 | `Tab` 切换视图，`1`–`6` 跳转，`?` 帮助，`q` 退出 |

订阅链接和节点接入码只在创建/轮换时显示一次。弹窗里按 `s` 保存到 `/var/lib/vpn-manager/exports/`（目录 `700`，文件 `600`），再通过 SSH 取回。不要把它们贴到聊天、截图或 Git。

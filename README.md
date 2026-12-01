# Xray VLESS REALITY 交互式部署

部署向导适用于运行 systemd 的 Debian 或 Ubuntu amd64 服务器。它会确认客户端连接地址、监听端口、伪装站和 SNI，安装 Xray，并生成适合 Clash Verge 或 mihomo 的客户端配置。

## 从 GitHub 启动部署

在服务器的交互终端执行。需要 `curl`、`sudo` 和系统自带的 `sha256sum`。精简 Debian 缺少 `curl` 时，先执行 `sudo apt-get update && sudo apt-get install -y curl`。

```bash
(f=$(mktemp) && trap 'rm -f -- "$f"' EXIT && curl --proto '=https' -fsSL https://raw.githubusercontent.com/YCDR-810518/vpn-deploy/main/deploy-xray-reality.sh -o "$f" && printf 'f445dce6bcd63779a8f2663cdb9783c2fd33a76f3e1f3e6fdcfe6f12884f88de  %s\n' "$f" | sha256sum -c --status && sudo bash "$f")
```

命令先下载并校验脚本，再从文件运行，终端仍可用于回答向导。也可以下载脚本后运行 `sudo bash deploy-xray-reality.sh`，用 `bash deploy-xray-reality.sh --help` 查看选项。维护者更新脚本时需同步更新命令里的 SHA-256。

## 在向导中填写参数

1. VPS 使用客户端可达的公网 IPv4 或域名。VMware NAT 测试使用宿主机可达的客机 IPv4。
2. 默认监听 TCP `443`，伪装站默认是 `www.samsung.com`，SNI 默认跟随伪装站。云安全组需要允许客户端访问所选端口。
3. 核对摘要，输入 `y` 开始安装。覆盖已有部署会要求输入 `REPLACE`，备份后生成新凭据。
4. 部署后，在服务器用 `systemctl status xray` 检查运行情况，并在客户端导入 `/root/clash-config.yaml`，用实际请求验收。

`/root/clash-config.yaml` 和 `/root/vless-link.txt` 含客户端凭据。使用 SSH 私下传输，并保存在仓库之外。

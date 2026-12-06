# Hysteria2 接入 vpn-agent 改造清单与接口定义

> 版本：v1 设计稿（2026-12-03）
> 适用代码：`manager-source.tar.gz` 中的 `vpn_manager/`（schema v1）
> 目标：在保留 Xray VLESS REALITY 的前提下，为每个节点增加 Hysteria2 线路，并复用现有的授权、计量、额度、撤销体系。
> 状态：**历史设计稿（已归档，不作为当前操作手册）**。2026-12-06 已采用「每协议一条独立节点/agent」实现 Hysteria 2，复用 schema1 的成员账本和额度分配；未采用本文提出的 schema2 双计数器方案。当前命令、文件与操作请见 [双协议与新增服务器指南](双协议与新增服务器指南.md)。下文保留原设计讨论，其中“当前”“尚未实现”等描述均指 2026-12-03 的基线。

**目录**

- [0. 一句话结论](#0-一句话结论)
- [1. 现状基线（基于当前源码）](#1-现状基线基于当前源码)
- [2. 目标架构](#2-目标架构)
- [3. 关键设计决策](#3-关键设计决策)
- [4. 文件级改动清单](#4-文件级改动清单)
- [5. 数据模型改造](#5-数据模型改造)
- [6. 接口定义](#6-接口定义)
- [7. 关键流程](#7-关键流程)
- [8. 部署与证书](#8-部署与证书)
- [9. 计量与额度](#9-计量与额度)
- [10. 安全要求](#10-安全要求)
- [11. 验收清单](#11-验收清单)
- [12. 兼容性、迁移与回滚](#12-兼容性迁移与回滚)
- [13. 监控与告警](#13-监控与告警)
- [14. 风险与开放问题](#14-风险与开放问题)
- [15. 实施顺序与工作量](#15-实施顺序与工作量)
- [16. 附录](#16-附录)
- [17. 最小实现建议（如果只做一版）](#17-最小实现建议如果只做一版)

---

## 0. 一句话结论

Hysteria2 不替代 Xray，而是作为同一节点上的**第二条 UDP 线路**：

- **Xray**：`TCP 443`，VLESS REALITY，继续负责稳定、抗 UDP 封锁的主线路。
- **Hysteria2**：`UDP 443`（或独立 UDP 端口），负责高丢包、大带宽、需要 Brutal 的场景。
- **vpn-agent**：新增一个本地 HTTP 授权端点、一个 Hysteria2 流量采样器、一个踢人客户端；计量结果并入现有 `members.up/down`，额度算法不变。
- **vpn-controller**：数据库加字段、订阅 YAML 加分支；额度仍按“上传 + 下载”总量计算，不需要重写账本。

---

## 1. 现状基线（基于当前源码）

这一节只描述**现在代码里已经存在的东西**，便于实现时对照，不要按目标设计误读。

### 1.1 管理端

`vpn_manager/store.py`：

- `Store.initialize()` 创建 schema `1`：
  - `settings`
  - `nodes(name, enrollment_hash, enrollment_until, key_hash, enabled, metadata, last_seen, report_seq, confirmed_revision, error)`
  - `groups` / `group_nodes`
  - `subscriptions(name, group_name, token_hash, enabled, expires, quota, revision)`
  - `members(id, subscription, node, uuid, active, up, down, ceiling, confirmed_enabled, confirmed_revision)`
  - `audit`
- `provision_members()` 为每个“订阅 × 节点”创建：
  - `id = 'vpn_' + uuid4().hex`
  - `uuid = str(uuid4())`
- `sync()`：
  - 以**节点级** `report.seq` 做幂等，旧 `seq` 不覆盖新确认。
  - 上报行格式：`{id, up, down, enabled, revision}`。
  - 用量只允许单调递增；回退直接报错，要求人工复核。
  - 授权额度按 `ceiling` 分批发放，每次最多 `GRANT_BYTES = 8 MiB`。
  - 租约 `LEASE_SECONDS = 120`，且不超过订阅到期时间。
- `subscription_config()`：
  - 只生成 `type: vless` 节点。
  - 节点公开信息来自 `nodes.metadata`：`server`、`port`、`sni`、`public_key`、`short_id`。
  - 只包含 `confirmed_enabled=1` 且 `confirmed_revision=当前 revision` 的成员。
- `change_subscription('rotate-credentials')`：
  - 把该订阅下所有 `members.active=0`，`revision+1`。
  - 下一次 `provision_members()` 会创建新的 `id`、新的 `uuid`。

`vpn_manager/api.py`：

- `POST /agent/enroll`：节点注册，`Metadata` 目前只接受 VLESS 字段。
- `POST /agent/{name}/sync`：节点上报，`Report` 目前只接受 `seq`、`usage`、`error`。
- `GET /s/{token}/clash.yaml`：订阅 YAML。
- `POST` 请求体上限 1 MiB。

### 1.2 节点端

`vpn_manager/agent.py`：

- 本地 SQLite：
  - `state(key, value)`，目前有 `seq`、`epoch`。
  - `members(id, uuid, revision, up, down, base_up, base_down, enabled, desired, ceiling, lease)`。
- `sample()`：
  - 通过 Xray Stats API 读取 `user>>>{id}>>>traffic>>>uplink/downlink`。
  - 用 `base_up/base_down` 记录上一次累计值，`up/down` 记录节点侧累计总量。
  - 用 `epoch = boot_id:pid:start_time` 检测 Xray 重启；重启后基线归零。
- `reconcile()`：
  - 根据 `desired`、`lease`、`ceiling` 决定是否 `xray.add()` / `xray.remove()`。
- `sync()`：
  - 每 5 秒向 controller 上报 `{seq, usage, error}`。
  - 把 controller 返回的 `{id, uuid, revision, enabled, ceiling, lease_until}` 写入本地。
- `run()`：
  - 每 2 秒采样 + reconcile，每 5 秒 sync。

`vpn_manager/xray.py`：

- 只实现 Xray Handler/Stats 的最小 gRPC 客户端，与 Hysteria2 无关。

`vpn_manager/adopt.py`：

- 从现有 Xray 配置提取 `metadata`：`server`、`port`、`sni`、`public_key`、`short_id`。
- 生成 `agent.json`：`name`、`controller`、`metadata`、`inbound_tag`、`flow`、`xray_api`、`database`、`enrollment`。

`install-manager.sh`：

- `--node` 纳管 Xray，安装 `vpn-agent.service`。
- 当前 `vpn-agent.service` 有 `Requires=xray.service`；加入 Hysteria2 后不能继续强依赖 Xray。

### 1.3 当前明确没有的东西

- 没有 Hysteria2 服务端安装、配置、证书、UDP 防火墙。
- 没有 Hysteria2 授权端点。
- 没有 Hysteria2 流量采样。
- 没有 Hysteria2 订阅节点生成。
- 没有 Hysteria2 的“踢人”能力。

---

## 2. 目标架构

### 2.1 组件关系

```text
                         ┌──────────────────────────────┐
                         │        vpn-controller        │
                         │  SQLite / 订阅 YAML / 额度    │
                         └──────────────┬───────────────┘
                                        │ HTTPS
                          节点拉授权 / 上报用量（5s）
                                        │
┌───────────────────────────────────────┴───────────────────────────────────────┐
│ 节点（东京 / 香港 / …）                                                        │
│                                                                               │
│  Xray ── TCP 443 ── VLESS REALITY ──┐                                         │
│                                      ├── vpn-agent ── Xray API 127.0.0.1:10085 │
│  Hysteria2 ── UDP 443 ───────────────┤        │                                │
│       │                              │        ├── HTTP auth 127.0.0.1:8081    │
│       │                              │        ├── trafficStats 127.0.0.1:9999 │
│       └── auth.http / trafficStats ──┘        └── kick                          │
│                                                                               │
└───────────────────────────────────────────────────────────────────────────────┘
```

### 2.2 数据流

1. **授权流**：客户端 → Hysteria2 → `POST 127.0.0.1:8081/v1/hy2/auth` → vpn-agent 查本地 SQLite → 返回 `{ok, id}`。
2. **计量流**：vpn-agent 每 2 秒 `GET 127.0.0.1:9999/traffic` → 计算增量 → 写入本地 `hy2_up/hy2_down` → 每 5 秒随 `up/down` 上报 controller。
3. **撤销流**：controller 返回 `desired=false` + `reason` → vpn-agent `POST /kick` → Hysteria2 断开该 `id` 的连接；同时 auth 端点后续拒绝。
4. **订阅流**：controller 生成 YAML，同一节点输出 `tokyo`（VLESS）和 `tokyo-HY2`（Hysteria2）两个 proxy。

### 2.3 同机端口

| 服务 | 协议 | 端口 | 暴露 |
|---|---|---|---|
| Xray VLESS REALITY | TCP | 443 | 公网 |
| Hysteria2 | UDP | 443（或 20000-40000） | 公网 |
| Xray API | gRPC | 127.0.0.1:10085 | 仅回环 |
| vpn-agent auth | HTTP | 127.0.0.1:8081 | 仅回环 |
| Hysteria2 trafficStats | HTTP | 127.0.0.1:9999 | 仅回环 |

TCP 443 与 UDP 443 不冲突，可以同时监听。

---

## 3. 关键设计决策

### D1：Hysteria2 是第二协议，不替代 Xray

- 保留 VLESS REALITY 作为默认线路：TCP 443，UDP 被封锁时仍可用。
- Hysteria2 作为可选线路：UDP，高丢包/大带宽场景使用。
- 订阅 YAML 同时输出两条；客户端可手动选择，或使用 `fallback` / `url-test` 组。

### D2：授权和计量全部走 Hysteria2 自己的本地接口

- 授权：`auth.type: http`，指向 `127.0.0.1:8081/v1/hy2/auth`。
- 计量：`trafficStats.listen: 127.0.0.1:9999`，agent 轮询 `/traffic`。
- 不使用 Xray StatsService 统计 Hysteria2；两者是不同进程、不同协议。
- **不引入新的公网管理端口**；auth/stats 只监听回环。

### D3：额度按聚合流量计算，保留分协议明细

- controller 的 `members.up/down` 继续表示**该成员在该节点的总上传/下载**，包含 VLESS + Hysteria2。
- 新增 `members.hy2_up/hy2_down` 只用于展示和排查；额度、ceiling、reserved 公式不变。
- 这样不需要重写额度账本，也不会出现“两条线路各花一份额度”的漏洞。

### D4：节点公开信息由 agent 心跳上报

- `agent.json` 是节点侧唯一配置源。
- vpn-agent 每次 sync 带上 `capabilities.hy2`，controller 合并进 `nodes.metadata['hy2']`。
- 这样新增/修改 Hysteria2 端口、域名、证书模式时，不需要重新注册节点。
- controller 只信任已通过 Bearer 密钥认证的节点上报。

### D5：每个成员单独生成 Hysteria2 密码

- 不复用 VLESS UUID 作为 Hysteria2 密码。
- 理由：两条线路可以独立轮换；一条线路泄漏时不必同时废掉另一条。
- `rotate-credentials` 首版仍然整体轮换（UUID + 密码一起换），后续可加 `--protocol`。

### D6：证书优先 ACME DNS-01，备用自签 + pin

- 因为你已经有域名，正式环境用 `hy2.example.com` 的 ACME 证书。
- 因为 TCP 443 已被 Xray 占用，ACME 用 **DNS-01**，不占 80/443。
- 测试环境可以用自签证书 + 客户端 `fingerprint` pin，和你现在订阅里的机场做法一致。
- 不建议长期使用 `skip-cert-verify: true` 且不 pin。

### D7：Brutal 默认关闭，按需开启

- 客户端不写 `up/down` → 使用 BBR，公平、稳定。
- 客户端写 `up/down` → 使用 Brutal，抢带宽。
- 服务端 `bandwidth` 只对 Brutal 生效；共享节点必须设置每客户端上限，避免一个用户打满。
- 如果不想让客户自行决定 Brutal，服务端可设 `ignoreClientBandwidth: true`，强制 BBR。

### D8：Hysteria2 支持“硬停”，但策略可配置

- `suspend`、`expired`、`over_quota`、`rotate`、`node_disabled`：可以 kick 现有连接。
- controller 离线导致的租约到期：只拒绝新连接，不主动 kick，保持与 Xray 现有行为一致。
- 通过 controller 下发的 `reason` 区分这两种情况，避免 agent 猜测。

---

## 4. 文件级改动清单

### 4.1 总表

| 文件 | 改动 | 必须 |
|---|---|---|
| `vpn_manager/store.py` | schema v2、成员密码、sync 扩展、订阅 YAML 分支、用量统计 | 是 |
| `vpn_manager/api.py` | `Metadata` / `Usage` / `Report` 增加可选字段 | 是 |
| `vpn_manager/agent.py` | 本地 schema v2、auth server、Hysteria2 采样、kick、sync 扩展 | 是 |
| `vpn_manager/hysteria.py` | **新增**：Hysteria2 stats 客户端、auth server、epoch、kick | 是 |
| `vpn_manager/adopt.py` | 合并 `/etc/vpn-manager/hy2.json` 到 agent 配置和 metadata | 是 |
| `vpn_manager/cli.py` | `node` 子命令、`sub usage --by-protocol` | 是 |
| `install-manager.sh` | 安装/纳管时可选启用 HY2；调整 systemd 依赖；UDP 防火墙 | 是 |
| `deploy-hysteria2.sh` | **新增**：独立安装 Hysteria2、证书、服务、本地配置（也可并入 install-manager） | 建议 |
| `deploy-xray-reality.sh` | 现有防火墙只放行 `$PORT/tcp`；增加 `$HY2_PORT/udp` 或提示 HY2 用独立脚本 | 建议 |
| `详细部署方案.md` | 增加双协议章节和验收项 | 建议 |
| `README.md` | 增加 Hysteria2 说明 | 建议 |

### 4.2 `vpn_manager/store.py`

需要修改的函数：

1. `initialize()`：
   - schema 从 `1` 升到 `2`。
   - 增加 v2 迁移函数 `_migrate_1_to_2(c)`。
   - 迁移必须幂等、可重入，失败回滚。
2. `provision_members()`：
   - 插入成员时生成 `hy2_password = secrets.token_urlsafe(24)`。
3. `sync()`：
   - 接受 `usage[].hy2_up/hy2_down`。
   - 校验 `hy2_up <= up`、`hy2_down <= down`。
   - 更新 `members.hy2_up/hy2_down`。
   - 合并 `report.capabilities.hy2` 到 `nodes.metadata`。
   - 只更新 `nodes.hy2_available`；**不要**在每次 sync 时改写管理员开关 `nodes.hy2_enabled`。
   - 返回 `hy2_password` 和 `reason`。
   - 计算 `reason`（见 6.4）。
4. `subscription_config()`：
   - 同时生成 VLESS 和 Hysteria2 proxy。
   - 只在 `hy2_available=1 AND hy2_enabled=1` 时输出 HY2。
   - 节点名冲突处理。
   - 可选生成 `AUTO` fallback 组。
5. `list_rows('nodes')`：
   - 增加 `hy2_available`、`hy2_enabled`。
6. `list_rows('subs')`：
   - 增加 `hy2_used`、`vless_used`。
7. 新增 `backfill_hy2_credentials()`：
   - 为 `hy2_password IS NULL` 的成员补密码。
   - 在迁移末尾调用一次，并在每次 `initialize()` 时幂等执行，覆盖“回滚到 v1 后又升级”产生的 NULL 行。

### 4.3 `vpn_manager/api.py`

1. `Metadata` 增加可选 `hy2` 字段（结构见附录 D）。
2. `Usage` 增加：
   ```python
   hy2_up: Count = 0
   hy2_down: Count = 0
   ```
3. `Report` 增加：
   ```python
   capabilities: Capabilities | None = None
   ```
4. 新增 `Hy2Capability`、`Capabilities` 模型。
5. 保持 `POST /agent/enroll`、`POST /agent/{name}/sync` 路径不变，避免节点升级顺序问题。

### 4.4 `vpn_manager/agent.py`

1. 本地 SQLite schema v2（见 5.2）。
2. `__init__()` 读取可选 `hy2` 配置：
   - 不存在或 `enabled=false` → 纯 VLESS 模式，行为与现在一致。
   - `enabled=true` → 启动 auth server，启用 HY2 采样和 kick。
3. 把 `epoch()` 重命名为 `xray_epoch()`，新增 `hy2_epoch()`。
   - 注意：`state` 里的键仍然保留 `epoch`，不要改成 `xray_epoch`；否则升级后第一次采样会误判 epoch 变化。只新增 `state['hy2_epoch']`。
4. `sample()` 拆成：
   - `sample_xray()`
   - `sample_hy2()`
   - 两者独立 try/except，一个失败不影响另一个。
5. `reconcile()` 拆成：
   - `reconcile_xray()`（保持现有逻辑）
   - `reconcile_hy2()`（kick 逻辑）
6. `sync()`：
   - 上报 `up = vless_up + hy2_up`、`down = vless_down + hy2_down`。
   - 附带 `hy2_up`、`hy2_down`。
   - 附带 `capabilities`。
   - 接收 `hy2_password`、`reason`。
   - `reason == 'ok'` 时把 `hy2_enabled` 置 1（恢复/新授权）；`reason in KICK_REASONS` 时保持当前值，交给 `reconcile_hy2()` 踢人成功后置 0；`pending` 等中间态保持 0，等下一次 sync。
7. `run()`：
   - 启动时先把所有成员 `hy2_enabled` 置 0，再启动 auth server（避免重启窗口内用旧授权接入）。
   - 首次采样执行 `clean_start`：与现有 Xray 一致，kick 所有已知 HY2 id，等首次 sync 重新授权。
   - 每 2 秒采样、reconcile；每 5 秒 sync。
   - auth server 线程异常不能杀死主循环；主循环退出时关闭 server。
8. 日志：
   - 只记录成员 `id`、决策、错误类型。
   - 绝不记录 `auth`（密码）、`hy2_password`、`stats_secret`。

### 4.5 `vpn_manager/hysteria.py`（新增）

建议类结构：

```python
class Hy2Stats:
    def __init__(self, base_url, secret, timeout=3): ...
    def traffic(self) -> dict[str, dict[str, int]]: ...
    def kick(self, ids: list[str]) -> None: ...
    def online(self) -> dict[str, int]: ...       # 可选，用于监控

class Hy2AuthServer:
    def __init__(self, listen, database, agent): ...
    def start(self): ...                          # ThreadingHTTPServer + 线程
    def stop(self): ...

def hy2_epoch(unit: str, pid_file: str | None) -> str: ...
```

要求：

- 只用标准库：`http.server`、`urllib.request`、`sqlite3`、`json`、`threading`。
- 不引入 FastAPI/uvicorn 到节点端。
- auth server 的数据库连接每请求新建，不要跨线程复用。
- auth server 绑定地址必须是回环；启动时用 `ipaddress.ip_address(host).is_loopback` 校验。
- stats 请求头是 `Authorization: <secret>`，不是 `Bearer`。
- kick 请求体是 JSON 数组，例如 `["vpn_ab12..."]`。

### 4.6 `vpn_manager/adopt.py`

1. 新增可选参数：
   ```text
   --hy2-config /etc/vpn-manager/hy2.json
   ```
2. 如果文件存在且 `enabled=true`：
   - 把 `hy2.public` 合并进 `metadata['hy2']`。
   - 把 `hy2` 块合并进 `agent.json`。
3. 如果不存在：
   - 不写 `hy2` 块，保持旧行为。
4. 不把 `stats_secret` 写进 `metadata`，它只属于 agent 和 Hysteria2。

### 4.7 `vpn_manager/cli.py`

新增/修改：

```bash
vpnctl node list
vpnctl node show tokyo
vpnctl node disable-hy2 tokyo
vpnctl node enable-hy2 tokyo
vpnctl sub usage c001 --by-protocol
```

说明：

- `node show` 输出 `nodes.metadata['hy2']`、`hy2_available`、`hy2_enabled`、最近一次 sync 的 HY2 错误。
- `disable-hy2` 只把 `nodes.hy2_enabled=0`，不停止 Hysteria2 服务；agent 后续 sync 不会把它改回 1；订阅下一次刷新后不再包含 HY2。
- `enable-hy2` 只允许在 `metadata['hy2']` 完整且 `hy2_available=1` 时执行。
- `usage --by-protocol` 输出 `used`、`vless_used`、`hy2_used`、`used_gib`。

### 4.8 `install-manager.sh`

1. 新增可选参数：
   ```text
   --hy2-domain hy2.example.com
   --hy2-port 443
   --hy2-cert acme|pin|insecure
   --hy2-email admin@example.com
   --hy2-cf-token-file /root/cf-token
   --hy2-up-mbps 100
   --hy2-down-mbps 500
   --hy2-obfs none|salamander
   --hy2-ports 20000-40000
   --hy2-hop-interval 30
   ```
2. 有 `--hy2-*` 参数时，调用 `deploy-hysteria2.sh`。
3. `vpn-agent.service` 依赖调整：
   - 现在是 `Requires=xray.service`。
   - 改为：
     ```ini
     After=network-online.target xray.service hysteria-server.service
     Wants=network-online.target hysteria-server.service
     ```
   - **不要** `Requires=hysteria-server.service`，否则 HY2 启动失败会拖死 Xray 的 agent。
4. `ReadWritePaths` 不需要加 `/etc/hysteria`；agent 只读配置、访问回环 HTTP。
5. 纳管顺序：
   1. 安装/纳管 Xray。
   2. 安装 Hysteria2，写 `/etc/vpn-manager/hy2.json`。
   3. `adopt.py` 合并 HY2 配置。
   4. 注册节点。
   5. 启动 `vpn-agent`。

### 4.9 `deploy-hysteria2.sh`（新增，建议）

职责：

1. 安装固定版本 Hysteria2（推荐 `app/v2.14.0`）。
2. 生成 `/etc/hysteria/config.yaml`。
3. 处理证书：
   - `acme`：写 Cloudflare Token 到 `/etc/hysteria/cloudflare.env`，配置 DNS-01。
   - `pin`：生成自签证书，输出 SHA-256 指纹。
   - `insecure`：生成自签证书，不输出指纹，明确警告。
4. 写 `/etc/vpn-manager/hy2.json`，结构如下（`public` 会进入订阅可见的 metadata，其余只留在节点）：
   ```json
   {
     "enabled": true,
     "public": {
       "server": "hy2.example.com",
       "port": 443,
       "sni": "hy2.example.com",
       "cert_mode": "acme",
       "fingerprint": null,
       "up_mbps": 100,
       "down_mbps": 500,
       "obfs": null,
       "ports": null,
       "hop_interval": 30
     },
     "auth_listen": "127.0.0.1:8081",
     "stats_url": "http://127.0.0.1:9999",
     "stats_secret": "至少32字节随机串",
     "unit": "hysteria-server.service",
     "pid_file": null
   }
   ```
5. 开 UDP 端口：
   ```bash
   ufw allow "${HY2_PORT:-443}/udp"
   # 或 firewalld
   firewall-cmd --permanent --add-port="${HY2_PORT:-443}/udp" && firewall-cmd --reload
   ```
   注意：现有 `deploy-xray-reality.sh` 只执行 `ufw allow "$PORT/tcp"` 和
   `firewall-cmd --add-port="$PORT/tcp"`；HY2 的 UDP 规则必须在
   `deploy-hysteria2.sh` 里单独加，不能假设 Xray 脚本已经放行。
6. 启动 `hysteria-server.service`。
7. 本地自检：
   ```bash
   ss -lunp | grep ':443\b'
   curl -fsS -H "Authorization: $SECRET" http://127.0.0.1:9999/traffic
   curl -fsS -X POST http://127.0.0.1:8081/v1/hy2/auth \
     -H 'Content-Type: application/json' \
     -d '{"addr":"127.0.0.1:12345","auth":"test","tx":0}'
   ```
8. 输出客户端参数摘要（不回显完整密码）。

---

## 5. 数据模型改造

### 5.1 controller schema v2

在 `Store.initialize()` 中把 `settings.schema` 升到 `2`。全新安装直接按 v2 建表；下面的 `ALTER TABLE` 只用于 v1 升级：

```sql
ALTER TABLE nodes ADD COLUMN hy2_available INTEGER NOT NULL DEFAULT 0;
ALTER TABLE nodes ADD COLUMN hy2_enabled INTEGER NOT NULL DEFAULT 1;

ALTER TABLE members ADD COLUMN hy2_password TEXT;
ALTER TABLE members ADD COLUMN hy2_up INTEGER NOT NULL DEFAULT 0;
ALTER TABLE members ADD COLUMN hy2_down INTEGER NOT NULL DEFAULT 0;

CREATE UNIQUE INDEX IF NOT EXISTS members_node_hy2_password
  ON members(node, hy2_password)
  WHERE hy2_password IS NOT NULL;
```

字段说明：

| 字段 | 含义 |
|---|---|
| `nodes.hy2_available` | agent 上报的能力位；1 表示节点已安装并启用 Hysteria2 |
| `nodes.hy2_enabled` | 管理员开关；0 时订阅不输出该节点的 HY2，但服务继续运行 |
| `members.hy2_password` | 该成员的 Hysteria2 密码；Hysteria2 auth 用它查成员 |
| `members.hy2_up` | 该成员 Hysteria2 上传字节数（展示用） |
| `members.hy2_down` | 该成员 Hysteria2 下载字节数（展示用） |
| `members.up/down` | **聚合**上传/下载，包含 VLESS + HY2，额度用它 |

迁移顺序：

1. `BEGIN IMMEDIATE`
2. 检查 `settings.schema`
3. `ALTER TABLE ...`（SQLite 不支持 `IF NOT EXISTS` 加列，用 `PRAGMA table_info` 判断）
4. `UPDATE settings SET value='2' WHERE key='schema'`
5. `backfill_hy2_credentials(c)`
6. `COMMIT`

注意：

- 整个迁移放在单个 `BEGIN IMMEDIATE` 事务里；SQLite 支持事务性 DDL，失败时 `ROLLBACK`。迁移前仍建议先 `vpnctl backup`。
- `backfill_hy2_credentials()` 用 Python 逐行生成，不要用 SQL 随机函数。
- 旧成员补密码后，下一次 sync 就会下发；旧 agent 会忽略该字段。

### 5.2 agent schema v2

在 `Agent.__init__()` 中把本地库升到 v2。全新节点直接按 v2 建表；下面的 `ALTER TABLE` 只用于已有节点升级：

```sql
ALTER TABLE members ADD COLUMN vless_up INTEGER NOT NULL DEFAULT 0;
ALTER TABLE members ADD COLUMN vless_down INTEGER NOT NULL DEFAULT 0;
ALTER TABLE members ADD COLUMN vless_base_up INTEGER NOT NULL DEFAULT 0;
ALTER TABLE members ADD COLUMN vless_base_down INTEGER NOT NULL DEFAULT 0;

ALTER TABLE members ADD COLUMN hy2_up INTEGER NOT NULL DEFAULT 0;
ALTER TABLE members ADD COLUMN hy2_down INTEGER NOT NULL DEFAULT 0;
ALTER TABLE members ADD COLUMN hy2_base_up INTEGER NOT NULL DEFAULT 0;
ALTER TABLE members ADD COLUMN hy2_base_down INTEGER NOT NULL DEFAULT 0;

ALTER TABLE members ADD COLUMN hy2_password TEXT;
ALTER TABLE members ADD COLUMN reason TEXT NOT NULL DEFAULT '';
ALTER TABLE members ADD COLUMN hy2_enabled INTEGER NOT NULL DEFAULT 0;

CREATE UNIQUE INDEX IF NOT EXISTS members_hy2_password
  ON members(hy2_password)
  WHERE hy2_password IS NOT NULL;
```

迁移旧数据：

```sql
UPDATE members
SET vless_up = up,
    vless_down = down,
    vless_base_up = base_up,
    vless_base_down = base_down
WHERE id NOT IN (SELECT id FROM members WHERE vless_up != 0 OR vless_down != 0);
```

实现时更稳妥的做法是给 `state` 加一个 `schema` 键：

```sql
INSERT OR IGNORE INTO state VALUES('schema','1');
INSERT OR IGNORE INTO state VALUES('hy2_epoch','');
-- 迁移完成后
UPDATE state SET value='2' WHERE key='schema';
```

只有 `schema != '2'` 时才执行上面的 `UPDATE`，避免重复迁移把真实 0 值覆盖。`state['hy2_epoch']` 用于 agent 重启后识别 Hysteria2 是否也重启过；仅存在内存里不够。

字段语义：

| 字段 | 含义 |
|---|---|
| `vless_up/down` | Xray 线路累计 |
| `vless_base_up/down` | 上一次 Xray 累计值，用于算增量 |
| `hy2_up/down` | Hysteria2 线路累计 |
| `hy2_base_up/down` | 上一次 Hysteria2 累计值 |
| `up/down` | 聚合缓存 = `vless + hy2`，供 sync 使用 |
| `hy2_password` | 该成员的 Hysteria2 密码 |
| `reason` | controller 下发的状态原因，用于决定是否 kick |
| `hy2_enabled` | 本 agent 认为该成员的 HY2 当前是否放行/未踢；**不要复用 Xray 的 `enabled`** |

`hy2_enabled` 与 `enabled` 必须分开：

- `enabled` 继续表示 Xray 运行时用户是否存在，`sample_xray()` / `reconcile_xray()` 使用。
- `hy2_enabled` 表示 Hysteria2 侧当前是否处于放行状态，`reconcile_hy2()` / kick 使用。
- 两者不要互相覆盖，否则一次 HY2 kick 会让 Xray 用户被误删。

每次 `sample_xray()` / `sample_hy2()` 更新分项后，都执行：

```sql
UPDATE members
SET up = vless_up + hy2_up,
    down = vless_down + hy2_down
WHERE id = ?;
```

### 5.3 `reason` 枚举

| `reason` | 含义 | 是否 kick |
|---|---|---|
| `ok` | 正常授权 | 否 |
| `pending` | 等待节点确认 | 否 |
| `lease` | 租约未到/控制器离线 | 否（只拒绝新连接） |
| `suspended` | 订阅暂停 | 是 |
| `expired` | 订阅到期 | 是 |
| `over_quota` | 超额 | 是 |
| `rotated` | 凭据轮换，旧成员失效 | 是 |
| `node_disabled` | 节点被撤销 | 是 |
| `group_removed` | 节点被移出组 | 是 |

`reason` 只用于 Hysteria2 的 kick 策略；Xray 仍按 `desired` 走 `RemoveUser`。

---

## 6. 接口定义

### 6.1 Hysteria2 → vpn-agent：授权

**端点**

```http
POST http://127.0.0.1:8081/v1/hy2/auth
Content-Type: application/json
```

**请求体（Hysteria2 发送）**

```json
{
  "addr": "203.0.113.10:44556",
  "auth": "成员的 Hysteria2 密码",
  "tx": 123456
}
```

字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `addr` | string | 客户端 IP:端口 |
| `auth` | string | 客户端密码，对应 `members.hy2_password` |
| `tx` | uint64 | 客户端声明的上传速率（字节/秒），仅用于参考，不参与计费 |

**成功响应**

```http
HTTP/1.1 200 OK
Content-Type: application/json

{"ok": true, "id": "vpn_ab12cd34ef5678901234567890abcdef"}
```

**拒绝响应**

```http
HTTP/1.1 200 OK
Content-Type: application/json

{"ok": false, "id": ""}
```

说明：

- Hysteria2 的 HTTP auth 客户端要求 **HTTP 200**；非 200 会被视为认证失败。
- 因此拒绝也返回 200 + `ok:false`，避免把“用户被停用”和“agent 故障”混在一起。
- `id` 必须等于 `members.id`，后续 `/traffic` 的 key 就是它。
- Hysteria2 只在**建立连接时**调用 auth，不会对每个请求调用。

**授权判定**

agent 在本地 SQLite 中按 `hy2_password` 查成员，必须同时满足：

```text
member.desired = 1
member.hy2_enabled = 1
member.lease > now
member.up + member.down < member.ceiling
```

其中 `up/down` 已经是 VLESS + HY2 聚合值。`hy2_enabled` 用于关闭 agent 重启到首次 sync 之间的窗口：启动时先置 0，首次 sync 拿到新租约后再置 1。可选再校验：

```text
reason = 'ok'
```

但注意：`reason='pending'` 的成员在首次同步时可能还没完成 Xray 确认；如果严格只允许 `ok`，新成员会晚 5 秒才能用 HY2。建议：

- 首版：只要 `desired=1`、`hy2_enabled=1`、租约有效、未超额就放行。
- 后续：如果要把 HY2 和 Xray 的确认状态严格对齐，再加 `reason='ok'`。

**安全要求**

- 只允许绑定 `127.0.0.1` 或 `::1`；启动时校验，配置成 `0.0.0.0` 直接拒绝启动。
- 不记录 `auth` 原文；日志只记录 `addr` 和 `id`。
- 单次查询必须走 `hy2_password` 索引；不要全表扫描。
- 请求体限制 4 KiB，超时 3 秒。
- 不在响应中返回余额、到期时间等内部信息。

**错误与降级**

| 情况 | 行为 |
|---|---|
| agent 未启动 | 连接被拒绝，Hysteria2 auth 失败，新连接无法建立 |
| 数据库锁 | 最多重试 1 次；仍失败则拒绝 |
| 密码不存在 | `{"ok":false}`，日志 info |
| 租约过期 | `{"ok":false}`，日志 info |
| 超额 | `{"ok":false}`，日志 warning |
| 节点被撤销 | controller 下发 `desired=0`，auth 拒绝 + kick |

### 6.2 vpn-agent → Hysteria2：流量统计

**端点**

```http
GET http://127.0.0.1:9999/traffic
Authorization: <trafficStats.secret>
```

**响应**

```json
{
  "vpn_ab12cd34ef5678901234567890abcdef": {"tx": 514, "rx": 4017},
  "vpn_1234abcd5678ef901234567890abcdef": {"tx": 7790, "rx": 446623}
}
```

字段方向（依据 Hysteria2 源码 `core/server/copy.go`、`core/server/config.go`）：

| 字段 | 含义 |
|---|---|
| `tx` | 客户端上传（server → 目标） |
| `rx` | 客户端下载（目标 → server → 客户端） |

计费只用 `tx + rx`，方向只用于展示。联调时建议用一次已知大小的上传/下载核对方向。

**采样算法**

```text
启动时：
  last_epoch = state['hy2_epoch']   # 没有则空串
每 2 秒：
  epoch = hy2_epoch()               # systemd MainPID 或 pidfile + /proc 启动时间
  stats = GET /traffic              # 不带 clear，保持累计
  if epoch != last_epoch:
      for each member:
          hy2_base_up = 0
          hy2_base_down = 0
      last_epoch = epoch
      state['hy2_epoch'] = epoch    # 与基线一起持久化

  for each (id, {tx, rx}) in stats:
      member = lookup(id)
      if not member: continue
      if tx < member.hy2_base_up or rx < member.hy2_base_down:
          raise "counters regressed within same process"
      d_up = tx - member.hy2_base_up
      d_down = rx - member.hy2_base_down
      member.hy2_up += d_up
      member.hy2_down += d_down
      member.hy2_base_up = tx
      member.hy2_base_down = rx
      member.up = member.vless_up + member.hy2_up
      member.down = member.vless_down + member.hy2_down
```

**为什么不用 `?clear=1`**

- `clear=1` 会在返回后清零；如果 agent 在“清零”和“写入 SQLite”之间崩溃，这段流量永久丢失。
- 使用累计值 + 自己算增量，崩溃恢复后最多重复计算一个采样周期，不会丢量。
- 重启 Hysteria2 后累计值归零；通过 `epoch` 识别并重置基线，和现有 Xray 逻辑一致。

**失败处理**

| 情况 | 行为 |
|---|---|
| `/traffic` 401 | 记录 `hy2 stats unauthorized`，不推进基线，下次重试 |
| 连接拒绝/超时 | 记录 `hy2 stats unavailable`，不推进基线，下次重试 |
| 某个 id 不在本地库 | 记录 warning，忽略该 id |
| 同一 epoch 内计数回退 | 记录 error，停止本轮 HY2 采样，要求人工复核 |
| Hysteria2 重启 | epoch 变化，基线归零，继续累计 |

**上报给 controller**

agent 仍然每 5 秒 sync，`usage` 中：

```json
{
  "id": "vpn_ab12...",
  "up": 123456789,
  "down": 987654321,
  "hy2_up": 23456789,
  "hy2_down": 87654321,
  "enabled": true,
  "revision": 7
}
```

其中 `up/down` 是聚合值，`hy2_up/down` 是其中 Hysteria2 的部分。

### 6.3 vpn-agent → Hysteria2：踢人

**端点**

```http
POST http://127.0.0.1:9999/kick
Authorization: <trafficStats.secret>
Content-Type: application/json

["vpn_ab12cd34ef5678901234567890abcdef"]
```

**响应**

```http
HTTP/1.1 200 OK
```

**触发条件**

`reconcile_hy2()` 每 2 秒执行：

```text
kick_ids = []
for member in local members:
    if member.reason in KICK_REASONS and member.hy2_enabled == 1:
        kick_ids.append(member.id)

if kick_ids:
    try:
        POST /kick
        for id in kick_ids:
            UPDATE members SET hy2_enabled = 0 WHERE id = ?
    except:
        # 不更新 hy2_enabled，下一轮重试
        log warning
```

`KICK_REASONS = {suspended, expired, over_quota, rotated, node_disabled, group_removed}`。

**为什么 kick 后还要 auth 拒绝**

- Hysteria2 客户端有自动重连逻辑。
- 只 kick 不拒绝，客户端会立刻重连，形成循环。
- 所以必须同时满足：
  1. controller 下发 `desired=0` / `reason` 为撤销类；
  2. agent auth 对 `desired=0` 或租约过期返回 `ok:false`。

**重试与幂等**

- `/kick` 可以重复调用；Hysteria2 用集合记录待踢 id。
- 失败时不要清除本地 `hy2_enabled`，下一轮继续尝试。
- 成功后 `hy2_enabled=0`；Xray 的 `reconcile_xray()` 和成员 `enabled` 不受影响。
- kick 是**协作式**的：Hysteria2 只是把 id 放进 `KickMap`，真正断开发生在该连接下一次流量记账时。完全空闲的连接可能要等下一个数据包才断；不要承诺“毫秒级硬停”。
- 因此 auth 拒绝必须独立生效，不能依赖 kick 的实时性。

### 6.4 vpn-agent → vpn-controller：sync 扩展

**请求（新增字段用可选，保证旧 controller 兼容）**

```json
{
  "seq": 12345,
  "usage": [
    {
      "id": "vpn_ab12...",
      "up": 123456789,
      "down": 987654321,
      "hy2_up": 23456789,
      "hy2_down": 87654321,
      "enabled": true,
      "revision": 7
    }
  ],
  "error": "",
  "capabilities": {
    "protocols": ["vless", "hysteria2"],
    "hy2": {
      "enabled": true,
      "server": "hy2.example.com",
      "port": 443,
      "sni": "hy2.example.com",
      "cert_mode": "acme",
      "fingerprint": null,
      "up_mbps": 100,
      "down_mbps": 500,
      "obfs": null,
      "ports": null,
      "hop_interval": 30,
      "version": "2.14.0"
    }
  }
}
```

**响应（新增字段）**

```json
{
  "members": [
    {
      "id": "vpn_ab12...",
      "uuid": "00000000-0000-4000-8000-000000000000",
      "revision": 7,
      "enabled": true,
      "ceiling": 8388608,
      "lease_until": 1790000000,
      "hy2_password": "生成的密码",
      "reason": "ok"
    }
  ],
  "server_time": 1790000000
}
```

**controller 侧校验**

1. 节点 Bearer 密钥校验（现有逻辑不变）。
2. `seq` 单调（现有逻辑不变）。
3. 每个 `usage`：
   - `id` 必须属于该节点。
   - `up/down` 不得小于 controller 已存值。
   - 若带 `hy2_up/down`：
     - 不得小于 controller 已存值。
     - `hy2_up <= up`、`hy2_down <= down`。
4. `capabilities.hy2`：
   - 只接受已认证节点。
   - `server`、`sni` 做长度和字符校验。
   - `port` 1–65535。
   - `cert_mode` 仅 `acme|pin|insecure`。
   - `pin` 模式必须有 64 位十六进制 `fingerprint`。
   - 写入 `nodes.metadata['hy2']`，并设置 `nodes.hy2_available = enabled`。
   - 不修改 `nodes.hy2_enabled`；管理员开关只能由 `vpnctl` 变更。
5. `reason` 计算（见下）。

**闸门与 `reason` 计算**

```python
if not node['enabled']:
    reason = 'node_disabled'
elif not member['active']:
    reason = 'rotated'
elif not sub_enabled:
    reason = 'suspended'
elif expires <= now:
    reason = 'expired'
elif total >= quota:
    reason = 'over_quota'
elif not allowed_group:
    reason = 'group_removed'
elif not member['confirmed_enabled']:
    reason = 'pending'
else:
    reason = 'ok'

desired = reason == 'ok'
lease_until = min(now + 120, expires) if desired else now
```

注意：当前代码里 `member['enabled']` 在 `SELECT m.*, s.enabled` 时可能解析到 `s.enabled`（订阅 enabled），实现 v2 时请显式写 `s.enabled AS sub_enabled`，避免歧义。

**兼容性**

- 旧 agent 不发送 `hy2_up/down`：controller 默认 0。
- 旧 agent 不发送 `capabilities`：controller 保持 `nodes.hy2_available=0`，订阅不输出 HY2。
- 旧 controller 收到新 agent 的多余字段：Pydantic 默认忽略，`up/down` 仍是聚合值，计费不受影响。
- 新 agent 收到旧 controller 的响应缺少 `hy2_password`：按 `None` 处理，HY2 auth 对该成员返回 `ok:false`。

### 6.5 订阅 YAML 输出

**节点命名**

- VLESS：`{node}`，例如 `tokyo`。
- Hysteria2：`{node}-HY2`，例如 `tokyo-HY2`。
- 如果节点名本身以 `-HY2` 结尾，拒绝创建，避免冲突。

**Hysteria2 字段**

```yaml
proxies:
  - name: tokyo
    type: vless
    server: 203.0.113.10
    port: 443
    uuid: 00000000-0000-4000-8000-000000000000
    network: tcp
    tls: true
    udp: true
    servername: www.samsung.com
    client-fingerprint: chrome
    reality-opts:
      public-key: AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA
      short-id: 0123456789abcdef

  - name: tokyo-HY2
    type: hysteria2
    server: hy2.example.com
    port: 443
    password: 成员专属密码
    sni: hy2.example.com
    skip-cert-verify: false
    up: 100 Mbps
    down: 500 Mbps
    # obfs: salamander
    # obfs-password: ...
    # ports: 20000-40000
    # hop-interval: 30
```

字段规则：

| 条件 | 输出 |
|---|---|
| `cert_mode=acme` | `skip-cert-verify: false`，无 `fingerprint` |
| `cert_mode=pin` | `skip-cert-verify: true` + `fingerprint: <sha256>` |
| `cert_mode=insecure` | `skip-cert-verify: true`，无 `fingerprint`（不推荐） |
| `up_mbps>0` / `down_mbps>0` | 输出 `up` / `down`，启用 Brutal |
| `up_mbps=0` / `down_mbps=0` | 不输出，使用 BBR |
| `obfs=salamander` | 输出 `obfs` + `obfs-password` |
| `ports` 非空 | 输出 `ports` + `hop-interval` |
| `nodes.hy2_available=0` 或 `nodes.hy2_enabled=0` | 不输出该节点 HY2 |
| `member.hy2_password` 为空 | 不输出该成员 HY2 |

**策略组**

首版保持简单：

```yaml
proxy-groups:
  - name: PROXY
    type: select
    proxies:
      - tokyo
      - tokyo-HY2
```

可选增加自动故障转移：

```yaml
  - name: AUTO
    type: fallback
    proxies:
      - tokyo
      - tokyo-HY2
    url: https://www.gstatic.com/generate_204
    interval: 300
```

注意：

- `PROXY` 是客户实际选择的组；`AUTO` 只是可选项。
- 对交易所固定出口场景，两个节点出口 IP 相同，切换不影响 API 白名单。
- 如果客户在 `PROXY` 中手动选 HY2，UDP 被封锁时不会自动回退；需要选 `AUTO` 或手动切回。

### 6.6 CLI 定义

```bash
# 查看节点 HY2 状态
vpnctl node show tokyo

# 临时停止对订阅输出 HY2（不停止服务）
vpnctl node disable-hy2 tokyo

# 恢复输出（要求 metadata['hy2'] 完整）
vpnctl node enable-hy2 tokyo

# 按协议查看用量
vpnctl sub usage c001 --by-protocol
```

输出示例：

```json
{
  "name": "c001",
  "used": 123456789,
  "vless_used": 100000000,
  "hy2_used": 23456789,
  "used_gib": 0.114,
  "expires_local": "2027-01-02T00:00:00+08:00"
}
```

### 6.7 安装参数

```bash
sudo bash install-manager.sh --node \
  --name tokyo \
  --server 203.0.113.10 \
  --controller-url https://sub.example.com \
  --enrollment-file /root/vpn-node-enrollment \
  --hy2-domain hy2.example.com \
  --hy2-port 443 \
  --hy2-cert acme \
  --hy2-email admin@example.com \
  --hy2-cf-token-file /root/cf-token \
  --hy2-up-mbps 100 \
  --hy2-down-mbps 500
```

不带任何 `--hy2-*` 时，行为与现在完全一致。

---

## 7. 关键流程

### 7.1 首次授权

```text
客户端 ── QUIC ──> Hysteria2
Hysteria2 ── POST /v1/hy2/auth {"addr","auth","tx"} ──> vpn-agent
vpn-agent ── SELECT ... WHERE hy2_password=? ──> agent.sqlite3
vpn-agent ── 200 {"ok":true,"id":"vpn_..."} ──> Hysteria2
Hysteria2 ── 233 / 认证成功 ──> 客户端
```

### 7.2 周期计量

```text
每 2s:
  agent ── GET /traffic (Authorization: secret) ──> Hysteria2
  agent ── 计算 tx/rx 增量 ──> agent.sqlite3
每 5s:
  agent ── POST /agent/{name}/sync {seq, usage, capabilities} ──> controller
  controller ── 更新 members.up/down/hy2_up/hy2_down ──> controller.sqlite3
```

### 7.3 暂停/超额/轮换

```text
controller: sub suspend / over quota / rotate-credentials
controller ── sync 响应 {"enabled":false,"reason":"suspended"} ──> agent
agent ── 更新 member.reason/desired ──> agent.sqlite3
agent ── POST /kick ["vpn_..."] ──> Hysteria2
Hysteria2 ── 断开连接
客户端 ── 自动重连 ──> Hysteria2
Hysteria2 ── auth ──> agent
agent ── {"ok":false} ──> 拒绝
```

### 7.4 controller 离线

```text
controller 不可达
agent 继续用上次 lease 放行
lease 到期后:
  auth 对 member.lease <= now 返回 ok:false（拒绝新连接）
  reason 仍是上次的 'ok'，所以不 kick 现有连接
controller 恢复后:
  sync 拿到新 lease/reason，恢复正常或执行撤销
```

### 7.5 Hysteria2 重启

```text
agent 检测 hy2_epoch 变化
  → 所有成员 hy2_base_up/down 归零
  → 用新的累计值继续算增量
  → agent.sqlite3 中的 hy2_up/down 不归零（历史总量保留）
  → 重启瞬间的尾差可能丢失，记录 warning
```

### 7.6 agent 重启

```text
agent.sqlite3 保留 up/down/hy2_up/hy2_down
Hysteria2 继续运行，累计值不归零
agent 重启后:
  → 读本地总量与 state['hy2_epoch']
  → epoch 一致则沿用 hy2_base；不一致则归零
  → 复用 clean_start 语义：先把 hy2_enabled 全置 0，并 kick 所有已知 id
  → 首次 sync 拿到新 lease 后再置 1
  → 不会重复计算重启前的流量
```

说明：`clean_start` 时 kick 是为了避免“agent 停机期间 controller 已撤销，但 HY2 旧连接还活着”。这与现有 Xray 启动时清空运行用户的策略一致；如果不想中断现有 HY2 连接，可以改为只置 `hy2_enabled=0` 并依赖 auth 拒绝新连接，但要明确这是弱化版。

---

## 8. 部署与证书

### 8.1 Cloudflare DNS

你截图里的“添加记录”对话框，给 Hysteria2 加一条：

| 项 | 值 |
|---|---|
| 类型 | `A` |
| 名称 | `hy2` |
| IPv4 地址 | 节点公网 IPv4 |
| 代理状态 | **关闭（灰云，仅 DNS）** |
| TTL | 自动 |

**必须把橙云“已代理”关掉。** 原因：

- Cloudflare 代理主要处理 HTTP/HTTPS/WebSocket；它不会把任意 UDP/QUIC 转发到源站。
- Hysteria2 是 UDP/QUIC；橙云会导致连接失败或 TLS/SNI 不匹配。
- 灰云只做 DNS 解析，客户端直连节点 IP，才是正确路径。

对比：

- `sub.example.com`：橙云 / Cloudflare Tunnel，用于订阅 HTTPS。
- `hy2.example.com`：灰云 / A 记录，用于 Hysteria2 UDP。
- Xray 用的 REALITY 域名：灰云 / A 记录（如果使用域名）。

### 8.2 ACME DNS-01

因为 Xray 已占用 TCP 443，Hysteria2 的 ACME 不要用 TLS-ALPN/HTTP-01，直接用 DNS-01：

1. Cloudflare 创建 API Token：
   - 权限：`Zone:Zone:Read` + `Zone:DNS:Edit`
   - 范围：只限 `example.com` 这个 Zone
2. 保存到节点（二选一）：
   - 直接把 Token 写进 `/etc/hysteria/config.yaml`（权限 600）；Hysteria2 不会自动读取 `.env`。
   - 或保存 `/etc/hysteria/cloudflare.env`，再由部署脚本用 `envsubst`/`sed` 渲染配置模板；不要指望 Hysteria2 自己展开环境变量。
   ```bash
   install -m 600 /dev/null /etc/hysteria/cloudflare.env
   cat > /etc/hysteria/cloudflare.env <<'EOF'
   CLOUDFLARE_API_TOKEN=...
   EOF
   ```
3. `/etc/hysteria/config.yaml`：
   ```yaml
   acme:
     domains:
       - hy2.example.com
     email: admin@example.com
     type: dns
     dns:
       name: cloudflare
       config:
         cloudflare_api_token: "渲染后的 Token"
   ```
4. 不需要开放 80/443 给 ACME；DNS-01 只调 Cloudflare API。
5. 证书自动续期由 Hysteria2 内置 certmagic 处理；如果用外部证书，续期后需要重启/重载 `hysteria-server.service`，按实际版本验证。

### 8.3 自签 + pin（测试/应急）

```bash
openssl req -x509 -nodes -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
  -keyout /etc/hysteria/key.pem \
  -out /etc/hysteria/cert.pem \
  -days 3650 -subj "/CN=hy2.example.com"

openssl x509 -noout -fingerprint -sha256 -in /etc/hysteria/cert.pem
```

客户端：

```yaml
skip-cert-verify: true
fingerprint: <上一步的 SHA256，去掉冒号>
```

注意：

- `fingerprint` 是证书 SHA-256，不是公钥 pin。
- 自签证书对主动探测不友好；正式销售建议 ACME。
- 你现有订阅里的机场就是 `skip-cert-verify + fingerprint` 模式，可以用它做兼容性验证。

### 8.4 Hysteria2 服务端配置模板

`/etc/hysteria/config.yaml`：

```yaml
listen: :443

# 二选一：ACME 或 tls
acme:
  domains:
    - hy2.example.com
  email: admin@example.com
  type: dns
  dns:
    name: cloudflare
    config:
      cloudflare_api_token: "..."

# 如果不用 ACME，改成：
# tls:
#   cert: /etc/hysteria/cert.pem
#   key: /etc/hysteria/key.pem

auth:
  type: http
  http:
    url: http://127.0.0.1:8081/v1/hy2/auth
    insecure: false

bandwidth:
  up: 100 mbps
  down: 500 mbps

ignoreClientBandwidth: false

trafficStats:
  listen: 127.0.0.1:9999
  secret: "生成的随机串"

masquerade:
  type: proxy
  proxy:
    url: https://www.samsung.com/
    rewriteHost: true

# 可选：UDP 混淆。开启后不能再伪装成标准 HTTP/3。
# obfs:
#   type: salamander
#   salamander:
#     password: "..."

# 可选：端口跳跃，需要 nftables/iptables 支持
# listen: :20000-40000
```

说明：

- `bandwidth.up` 是服务端上传 = 客户端下载；`down` 是服务端下载 = 客户端上传。
- `ignoreClientBandwidth: true` 会强制 BBR，客户端 `up/down` 失效。
- `masquerade` 建议指向一个真实站点，不要留空。
- `trafficStats.secret` 必须与 agent 配置一致。
- `auth.http.url` 只走回环。

### 8.5 防火墙

```bash
# UFW
ufw allow 443/udp

# firewalld
firewall-cmd --permanent --add-port=443/udp
firewall-cmd --reload
```

Vultr / 云厂商安全组：

- 入站 UDP 443（或你选的 UDP 端口/范围）。
- 不要放行 8081、9999、10085。
- SSH 仍然限制管理 IP。

验证：

```bash
ss -lntp | grep ':443\b'      # Xray TCP
ss -lunp | grep ':443\b'      # Hysteria2 UDP
ss -lntp | grep -E ':(8081|9999|10085)\b'   # 应只看到 127.0.0.1
```

### 8.6 服务依赖

`vpn-agent.service` 建议：

```ini
[Unit]
Description=VPN node reconciliation agent
After=network-online.target xray.service hysteria-server.service
Wants=network-online.target hysteria-server.service
[Service]
...
```

不要写 `Requires=hysteria-server.service`；HY2 故障时 Xray 仍应可用。

---

## 9. 计量与额度

### 9.1 计费口径

保持现有：

```text
单个成员已用 = members.up + members.down
             = (vless_up + hy2_up) + (vless_down + hy2_down)
订阅已用     = Σ 该订阅所有成员的 up + down
```

`hy2_up/hy2_down` 只是分项，不额外相加。

### 9.2 额度分配

现有公式不变：

```text
total     = Σ(up + down)                       # 该订阅所有成员
reserved  = Σ max(ceiling - up - down, 0)      # 该订阅所有成员
available = quota - total - reserved
grant     = min(8 MiB, available)
```

HY2 采样并入 `up/down` 后，多节点、多协议的额度仍然只花一份。

### 9.3 超额判定

- agent auth：`up + down < ceiling` 才放行新连接。
- agent reconcile：同样条件决定是否保持/踢出现有连接。
- controller：`total >= quota` 时 `reason='over_quota'`，下发 `desired=false`。
- 允许一个采样周期的尾差；不要承诺逐字节硬限额。

### 9.4 Brutal 的计费风险

- Brutal 会按客户端声明的 `up/down` 硬发；如果客户端填得过高，会浪费流量、挤占带宽。
- 服务端 `bandwidth` 只对 Brutal 生效，且是每客户端上限；共享节点必须设置。
- 如果不想让客户自行开启 Brutal，设 `ignoreClientBandwidth: true`，统一 BBR。
- 计费仍然按实际 `tx + rx`，不会因为 Brutal 少算；但客户可能短时间跑出很高用量，额度消耗更快。
- 参考现状：当前使用的订阅里，Hysteria2 节点都没有写 `up/down`，因此实际跑的是 BBR，不是 Brutal。首版按同样默认即可，避免一上来就改变客户体验。

### 9.5 并发与尾差

- Xray 和 HY2 各自在 2 秒采样中检查 `ceiling`，存在同时放行的可能。
- 最坏情况：两条线路各多跑一个采样周期的流量。
- 现有模型已接受“周期计量允许少量超额”；HY2 不改变这个前提。
- 如果要更严格，把 HY2 采样周期降到 1 秒，或在 auth 时预留一个小额度（例如 1 MiB）。

---

## 10. 安全要求

| 项 | 要求 |
|---|---|
| auth 监听 | 仅 `127.0.0.1:8081`，启动时校验回环 |
| stats 监听 | 仅 `127.0.0.1:9999` |
| stats secret | 至少 32 字节随机；600 权限；不进 Git |
| Hysteria2 配置 | `/etc/hysteria/config.yaml` 600，属主 `hysteria` 可读 |
| 证书私钥 | 600，属主 `hysteria` |
| Cloudflare Token | `/etc/hysteria/cloudflare.env` 600；最小权限；定期轮换 |
| agent.json | 600；包含 `stats_secret` |
| 日志 | 不记录密码、UUID、Token、stats secret |
| 订阅 YAML | 当密码对待；不公开、不截图、不进 Git |
| 防火墙 | 只放行 UDP 443；8081/9999/10085 不对公网 |
| 主动探测 | 正式环境用真实证书 + `masquerade`；自签 + pin 仅作备用 |
| 滥用 | 设置服务端 `bandwidth` 上限；监控长时间满速 UDP；必要时 `tc` 限速 |

补充：

- Hysteria2 auth HTTP 在回环上明文传输密码；公网 QUIC 段是加密的，回环段不出主机。
- 不要把 auth server 暴露到公网，也不要用 `0.0.0.0`。
- `trafficStats` 没有 TLS；只允许回环访问。
- `fingerprint` 和 `hy2_password` 都是敏感信息，日志中只记录前缀或哈希。
- `hy2_password` 在 controller 和 agent 的 SQLite 中是明文（auth 需要比对）；数据库文件和备份都按密钥对待，权限 600，不进入 Git/网盘。
- 订阅 YAML 中的 `password` 是明文；分发链接本身就是凭据，泄露后应执行 `vpnctl sub rotate-credentials`。

---

## 11. 验收清单

上线前逐项打勾：

### 11.1 基础连通

- [ ] `ss -lunp` 看到 Hysteria2 监听 UDP 443
- [ ] `ss -lntp` 看到 Xray 监听 TCP 443
- [ ] `ss -lntp` 看到 8081/9999/10085 只绑定 127.0.0.1
- [ ] 云安全组放行 UDP 443
- [ ] 客户端 `curl --proxy http://127.0.0.1:7897 https://www.cloudflare.com/cdn-cgi/trace` 返回节点 IP
- [ ] 关闭 UDP 443 后，VLESS REALITY 仍然可用
- [ ] 关闭 TCP 443 后，Hysteria2 仍然可用

### 11.2 授权

- [ ] `curl` 用正确密码调用 auth，返回 `{"ok":true,"id":"vpn_..."}`
- [ ] 错误密码返回 `{"ok":false}`
- [ ] 停用订阅后，auth 返回 `{"ok":false}`
- [ ] 租约过期后，auth 返回 `{"ok":false}`
- [ ] 超额后，auth 返回 `{"ok":false}`
- [ ] agent 停止时，新连接无法建立

### 11.3 计量

- [ ] 只跑 VLESS，`vpnctl sub usage --by-protocol` 中 `vless_used` 增长，`hy2_used` 不动
- [ ] 只跑 HY2，`hy2_used` 增长，`vless_used` 不动
- [ ] 同时跑两条，`used = vless_used + hy2_used`
- [ ] 重启 Hysteria2 后，不重复扣量，尾差有 warning
- [ ] 重启 agent 后，不重复扣量
- [ ] 重放旧 `seq`，不重复扣量
- [ ] 时钟偏差超过 30 秒，agent 报错并拒绝同步

### 11.4 撤销

- [ ] `sub suspend` 后，HY2 现有连接被 kick，重连被拒
- [ ] `sub resume` 后，HY2 可重新连接
- [ ] 超额后，HY2 被 kick，重连被拒
- [ ] `rotate-credentials` 后，旧密码 auth 失败，新 YAML 可用
- [ ] 节点被撤销后，HY2 auth 拒绝
- [ ] controller 离线 2 分钟：租约内已建立连接可用；租约到期后新连接被拒；现有连接不被 agent 主动 kick

### 11.5 订阅

- [ ] YAML 中同时出现 `tokyo` 和 `tokyo-HY2`
- [ ] `tokyo-HY2` 的 `server/port/sni/password/up/down` 正确
- [ ] `cert_mode=acme` 时没有 `skip-cert-verify: true`
- [ ] `cert_mode=pin` 时有 `fingerprint`
- [ ] `nodes.hy2_available=0` 或 `nodes.hy2_enabled=0` 时 YAML 不出现 HY2
- [ ] `member.hy2_password` 为空时 YAML 不出现 HY2
- [ ] mihomo 1.19.x 能解析并连接
- [ ] `PROXY` 组可手动切换两条线路

### 11.6 安全

- [ ] 公网扫描只看到 UDP 443，看不到 8081/9999/10085
- [ ] `journalctl -u vpn-agent` 中没有密码、UUID、Token
- [ ] `/etc/hysteria/config.yaml` 和证书私钥权限为 600
- [ ] `/etc/vpn-manager/agent.json` 权限为 600
- [ ] Cloudflare Token 只有单个 Zone 的 DNS 编辑权限
- [ ] 订阅 YAML 不进入 Git、聊天、截图

---

## 12. 兼容性、迁移与回滚

### 12.1 升级顺序

1. 备份 controller DB：
   ```bash
   vpnctl backup /root/vpn-backups/controller.$(date +%F-%H%M).sqlite3
   ```
2. 升级 controller 代码，执行 schema v2 迁移。
3. 升级 agent 代码（不启用 HY2 时行为不变）。
4. 安装 Hysteria2，写 `hy2.json`。
5. agent 重启，开始上报 `capabilities.hy2`。
6. controller 收到后设置 `hy2_available=1`；`hy2_enabled` 默认 1，订阅开始输出 HY2。若之前手动 `disable-hy2`，需再 `enable-hy2`。
7. 客户端刷新订阅。

### 12.2 兼容矩阵

| controller | agent | 结果 |
|---|---|---|
| v1 | v1 | 现状，纯 VLESS |
| v2 | v1 | 正常；`hy2_up=0`；`hy2_available=0`；不输出 HY2 |
| v1 | v2 | 正常；旧 controller 忽略 `capabilities/hy2_up`；`up/down` 仍是聚合值 |
| v2 | v2 | 双协议 |

### 12.3 回滚

快速回滚（不影响 Xray）：

```bash
vpnctl node disable-hy2 tokyo
systemctl stop hysteria-server
ufw delete allow 443/udp
```

- 订阅下一次刷新后只剩 VLESS。
- 已下载的旧 YAML 仍含 HY2；客户端尝试 HY2 会失败，但 VLESS 可用。
- 如果要让旧 YAML 也失效，执行 `vpnctl sub rotate-credentials`。

数据库回滚：

- schema v2 是加列，不删除旧列；v1 代码理论上能读，但不要长期混跑。
- 回滚前先备份；恢复备份后，旧 agent 继续工作。
- 不要把 `hy2_password` 写进日志或导出文件。

---

## 13. 监控与告警

建议最小指标：

| 指标 | 来源 | 告警 |
|---|---|---|
| `hysteria-server` active | systemd | 非 active 告警 |
| UDP 443 监听 | `ss -lunp` | 缺失告警 |
| auth 端点健康 | `curl 127.0.0.1:8081/healthz` | 连续失败告警 |
| stats 端点健康 | `curl -H Authorization ... /traffic` | 连续失败告警 |
| HY2 采样错误 | agent 日志 / sync `error` | 连续 3 次告警 |
| HY2 用量占比 | controller `hy2_used / used` | 异常突增排查 |
| kick 失败 | agent 日志 | 连续 3 次告警 |
| 证书到期 | `openssl x509 -enddate` | 30/7/1 天告警 |
| 节点 UDP 丢包/带宽 | 系统监控 | 接近上限告警 |

日志建议：

```text
HY2 auth ok id=vpn_ab12...
HY2 auth rejected reason=password addr=203.0.113.10:44556
HY2 stats ok members=12
HY2 stats error type=URLError
HY2 kick ok ids=1
HY2 kick error type=HTTPError
```

不要记录：

- `auth` / `hy2_password`
- `stats_secret`
- 完整订阅 Token
- 客户端完整证书指纹（可记录前 8 位）

---

## 14. 风险与开放问题

| # | 问题 | 建议 |
|---|---|---|
| 1 | HY2 和 VLESS 是否同价？ | 首版同价，按总量计费；后续可加倍率 |
| 2 | 默认开 Brutal 还是 BBR？ | 默认 BBR；客户显式设置 `up/down` 才开 Brutal |
| 3 | 服务端是否信任客户端带宽？ | 共享节点设置 `bandwidth` 上限；必要时 `ignoreClientBandwidth: true` |
| 4 | 是否复用 UUID 作为 HY2 密码？ | 不复用，独立密码，便于分协议轮换 |
| 5 | 端口跳跃是否默认开？ | 首版单端口 443；需要时再开范围 |
| 6 | 是否支持多 HY2 入口（多 IP/多域名）？ | v2 再做；首版一节点一入口 |
| 7 | IPv6 是否支持？ | 首版 IPv4；IPv6 作为后续 |
| 8 | 是否启用 obfs？ | 默认关闭；启用后失去 HTTP/3 伪装 |
| 9 | 是否生成 `AUTO` fallback 组？ | 可选；默认只生成 `PROXY`，避免改变客户习惯 |
| 10 | 证书续期失败怎么办？ | 监控到期；保留自签 + pin 应急方案 |
| 11 | controller 离线时是否 kick？ | 不 kick，只拒绝新连接；与 Xray 行为一致 |
| 12 | HY2 硬停是否对外承诺？ | 可以，但只在 `suspended/expired/over_quota/rotate` 时保证；网络故障除外 |

---

## 15. 实施顺序与工作量

| 阶段 | 内容 | 预计 |
|---|---|---|
| 0 | 备份、阅读本文、确认域名/证书方案 | 0.5 小时 |
| 1 | 独立安装 Hysteria2（固定密码 auth），手动客户端验证 | 0.5–1 天 |
| 2 | 新增 `vpn_manager/hysteria.py`：stats + auth + kick | 1–2 天 |
| 3 | agent schema v2、采样、reconcile、sync 扩展 | 1–2 天 |
| 4 | controller schema v2、sync 合并、订阅 YAML、CLI | 1–2 天 |
| 5 | 安装脚本、DNS/证书、防火墙、systemd | 0.5–1 天 |
| 6 | 验收清单、压测、回滚演练 | 1–2 天 |
| 7 | 文档、监控、上线 | 0.5 天 |

合计约 **5–9 个工作日**（一个熟悉现有代码的开发者）。建议先做阶段 1，确认当地网络对 UDP/QUIC 没有封锁，再投入 agent/controller 改造。

---

## 16. 附录

### A. Hysteria2 接口速查

| 接口 | 方法 | 认证 | 用途 |
|---|---|---|---|
| `/v1/hy2/auth` | POST | 仅回环 | 自定义 auth 后端 |
| `/traffic` | GET | `Authorization: secret` | 累计流量 |
| `/traffic?clear=1` | GET | 同上 | 读取并清零（不推荐） |
| `/kick` | POST | 同上 | 踢指定 id |
| `/online` | GET | 同上 | 在线客户端数 |

### B. 本地 curl 测试

```bash
# auth 允许
curl -fsS -X POST http://127.0.0.1:8081/v1/hy2/auth \
  -H 'Content-Type: application/json' \
  -d '{"addr":"127.0.0.1:12345","auth":"测试密码","tx":0}'

# auth 拒绝
curl -fsS -X POST http://127.0.0.1:8081/v1/hy2/auth \
  -H 'Content-Type: application/json' \
  -d '{"addr":"127.0.0.1:12345","auth":"错误密码","tx":0}'

# 流量
curl -fsS -H "Authorization: $STATS_SECRET" \
  http://127.0.0.1:9999/traffic

# 在线
curl -fsS -H "Authorization: $STATS_SECRET" \
  http://127.0.0.1:9999/online

# 踢人
curl -fsS -X POST -H "Authorization: $STATS_SECRET" \
  -H 'Content-Type: application/json' \
  -d '["vpn_ab12cd34ef5678901234567890abcdef"]' \
  http://127.0.0.1:9999/kick
```

### C. `agent.json` 示例

```json
{
  "name": "tokyo",
  "controller": "https://sub.example.com",
  "metadata": {
    "server": "203.0.113.10",
    "port": 443,
    "sni": "www.samsung.com",
    "public_key": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
    "short_id": "0123456789abcdef",
    "hy2": {
      "enabled": true,
      "server": "hy2.example.com",
      "port": 443,
      "sni": "hy2.example.com",
      "cert_mode": "acme",
      "fingerprint": null,
      "up_mbps": 100,
      "down_mbps": 500,
      "obfs": null,
      "ports": null,
      "hop_interval": 30
    }
  },
  "inbound_tag": "vpn-reality",
  "flow": "",
  "xray_api": "127.0.0.1:10085",
  "database": "/var/lib/vpn-agent/agent.sqlite3",
  "node_secret": "节点长期密钥",
  "hy2": {
    "enabled": true,
    "auth_listen": "127.0.0.1:8081",
    "stats_url": "http://127.0.0.1:9999",
    "stats_secret": "至少32字节随机串",
    "unit": "hysteria-server.service",
    "pid_file": null,
    "poll_interval_ms": 2000,
    "kick_timeout_ms": 3000
  }
}
```

### D. `nodes.metadata['hy2']` 示例

```json
{
  "enabled": true,
  "server": "hy2.example.com",
  "port": 443,
  "sni": "hy2.example.com",
  "cert_mode": "acme",
  "fingerprint": null,
  "up_mbps": 100,
  "down_mbps": 500,
  "obfs": null,
  "ports": null,
  "hop_interval": 30,
  "version": "2.14.0"
}
```

### E. 订阅 YAML 完整示例

```yaml
proxies:
  - name: tokyo
    type: vless
    server: 203.0.113.10
    port: 443
    uuid: 00000000-0000-4000-8000-000000000000
    network: tcp
    tls: true
    udp: true
    servername: www.samsung.com
    client-fingerprint: chrome
    reality-opts:
      public-key: AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA
      short-id: 0123456789abcdef

  - name: tokyo-HY2
    type: hysteria2
    server: hy2.example.com
    port: 443
    password: 成员专属密码
    sni: hy2.example.com
    skip-cert-verify: false
    up: 100 Mbps
    down: 500 Mbps

proxy-groups:
  - name: PROXY
    type: select
    proxies:
      - tokyo
      - tokyo-HY2

rules:
  - MATCH,PROXY
```

### F. 版本与参考

- Hysteria2 最新稳定版：`app/v2.14.0`（2026-11-15）。
- 关键变更：ACL 换 expr 引擎；UDP 转发性能优化；quic-go v0.65.0。
- 源码参考：
  - `core/server/copy.go`：tx/rx 方向。
  - `core/server/config.go`：TrafficLogger 语义。
  - `extras/auth/http.go`：HTTP auth 请求/响应。
  - `extras/trafficlogger/http.go`：`/traffic`、`/kick`、`/online`。
- 文档：
  - Hysteria2 Full Server Config
  - Hysteria2 Traffic Stats API
  - Hysteria2 HTTP Authentication
  - Hysteria2 ACME DNS Config
- 客户端：mihomo 1.19.x 已支持 `type: hysteria2`、`up/down`、`obfs`、`ports`、`fingerprint`。

---

## 17. 最小实现建议（如果只做一版）

如果不想一次做全，按下面顺序砍：

1. **只做 auth + stats + 订阅**，不做 kick：
   - 停用/超额只能拒绝新连接，现有连接继续。
   - 与现有 Xray 行为一致，实现量最小。
2. **加 kick**：
   - 停用/超额/轮换可以硬停，体验更好。
3. **加 per-protocol 统计和 CLI**：
   - 只影响展示，不影响计费。
4. **加安装脚本自动化**：
   - 最后做，先把手工流程跑通。

最小可用版本的关键路径：

```text
Hysteria2 服务端（固定密码）
  → agent auth 查本地库
  → agent 轮询 /traffic
  → sync 上报聚合 up/down
  → controller 生成 HY2 proxy
```

这条路径跑通后，再补 kick、证书自动化、CLI 和监控。

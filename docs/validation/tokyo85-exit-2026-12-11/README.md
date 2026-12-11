# 东京 85 出口部署验收

2026-12-11（UTC），在新的东京 KVM 实例 `NEW_EXIT_HOST`（2 vCPU、3.8 GiB、1 Gbit 对称）部署了 Wayvia 的 exit 角色，作为第三个日本出口候选。本次验收覆盖主机内一次性网络命名空间客户端到新出口。生产阿里云入口 `ENTRY_HOST`、现有订阅、`EXIT_HOST` 和 `OLD_EXIT_HOST` 两个出口均未改动。

| 检查 | 实测结果 |
| --- | --- |
| 软件 | Ubuntu 24.04.4 amd64，内核 6.8.0-136，Wayvia 0.1.0（与 166 同一 wheel，sha256 `adbe16e5…`），uv 0.9.7，sing-box 1.14.3，OpenVPN 2.6.19-0ubuntu0.24.04.5，nftables 1.0.9，ufw 0.36.2，certbot 5.8.0。安装器核对了仓库锁定组件的归档摘要。 |
| 配置 | 以 166 的生产配置为底，只改 `carrier.endpoint`、`carrier.server_name`、`vpn.expected_exit_ip` 为 `NEW_EXIT_HOST` 并引用新的 tls-crypt 密钥；承载 Hysteria2、VPN TCP、`shaping: {congestion_control: bbr, notsent_lowat: 131072}` 不变。本地与服务端 `validate` 均为 valid。 |
| 证书 | Let's Encrypt 短期 IP 证书（`--ip-address NEW_EXIT_HOST`，`shortlived`，ECDSA），有效 12-11 至 12-17。`wayvia-certificate-renew.timer` 每 4 小时执行 standalone http-01，部署钩子与 166 相同。VPN CA、服务端和客户端证书为本次新签（P-256，CA 5 年、叶子 1 年），CA 私钥留在管理员端。 |
| 事务 | `render --role exit` → `plan --baseline auto --exit-interface eth0` → `apply` → `confirm`，状态 ACTIVE，revision `317cb5732e76…`。七项证据健康：承载 UDP 监听、VPN 服务端身份、VPN 会话、出口地址（三个 HTTPS 回显共享 12 秒预算）、DNS、IPv6 防护、物理回程。 |
| 外部客户端 | 开发机所在网络不放行 UDP（抓包 0 包），无法从外部容器验证 Hysteria2。改在主机内建一次性网络命名空间（veth），用主机的 sing-box 与 OpenVPN 作客户端、一天期客户端证书登录。同机本地投递时服务端回包源地址变为 veth 地址，QUIC 会丢弃，故客户端连接 veth 对端地址、仍按 `NEW_EXIT_HOST` 校验证书。 |
| 隧道 | 客户端经 Hysteria2 → sing-box 仅放行 `127.0.0.1:1194` → OpenVPN（校验 CA 与服务端证书，tls-crypt）→ `tun0 10.77.0.2` → NAT。连续三轮 AWS Check IP、ipify、Cloudflare trace 均返回 `NEW_EXIT_HOST`、`loc=JP`；经隧道的 DNS 可解析。命名空间、veth、临时 ufw 规则在脚本退出时全部移除（核对计数 0）。 |
| 防火墙与转发 | 承载 TCP/UDP 443 仅允许来自 `ENTRY_HOST`；TCP 80 为 ACME 放行，平时无进程监听；OpenVPN 只监听 `127.0.0.1:1194`；允许 `10.77.0.0/24` 从 `tun0` 经 `eth0` 转发并 NAT。验证期间临时放行的来源已删除。 |
| 仓库验证 | `make check` 通过，766 项测试通过，3 条警告。`make demo`、`make test-configs`（11 份真实配置）、`make test-lab` 均通过，隔离实验在一次性 Linux 环境执行。 |
| 服务 | `wayvia-recover`、`wayvia-agent`、`wayvia-api`、`wayvia-monitor.timer`、`wayvia-certificate-renew.timer` 已启用并运行。部署后内存占用 634 MiB / 3914 MiB，磁盘 3.4 G / 50 G。 |

## 发现

- `wayvia secret import` 原样读取文件。承载凭据文件末尾带换行时，服务端密码变为 41 字节；客户端用同一文件会被 sing-box 拒绝（`http3: invalid http header field value for key "Hysteria-Auth"`），表现为握手超时或认证失败。已改为无换行的 40 字节并重做 import、render、plan、apply、confirm。密钥库只允许一次写入，替换需由 root 删除旧文件后重新导入。`docs/operations.md` 已补充说明。
- 安装器把 `/opt/wayvia/source/…` 和 wheel 视为自己的目标文件；预先把源码和组件放在 `/opt/wayvia` 下会触发 `resource_conflict`。暂存目录应放在 `/opt/wayvia` 之外。

## 范围与未覆盖

- 这是软件与隔离路径验收，不是生产验收。真实 `ENTRY_HOST → NEW_EXIT_HOST` 的承载未走通：只有此前的只读测量（白天 ICMP 约 50 ms、约 10% 丢包，TCP 下行 75–88 Mbps，上行受丢包压至约 0.4 Mbps）。切主线路前应在晚高峰复测 UDP 丢包。
- 阿里云入口当前运行的 0.1.0 不含 ADR 017 的 `carrier_profiles`。要让三个日本出口成为同一份配置里的三个承载方案，需先升级入口运行时，或沿用 166 切换时的并列配置方式手动切换。两者都未执行。
- 入口侧材料（VPN CA、客户端证书/私钥、tls-crypt、承载凭据）已以 `-85` 后缀留在管理员私有交接目录，未安装到任何生产主机。
- 主机仍允许 SSH 密码登录且正在被扫描，建议只保留公钥登录；本次未改。

[服务端验收快照（已脱敏）](acceptance.json)

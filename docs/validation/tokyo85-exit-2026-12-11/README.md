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

## 2026-12-11 06:20 UTC 阿里云入口升级并写入三个承载方案

用户要求把三台东京主机都放进阿里云入口对接的日本服务器列表，命名为 wayvia 主线路日本01/02/03。入口此前运行不含 ADR 017 的 0.1.0，因此先按[保留数据的滚动升级工具](../../operations.md)升级，再改配置。

| 步骤 | 结果 |
| --- | --- |
| 准备 | 入口 `/opt/wayvia/repository` 检出 `2abff2f`（干净）。上传与 85 同一个 wheel（sha256 `adbe16e5…`），组件沿用 10-20 部署时校验过的锁定归档。85 的入口侧材料以 `-85` 后缀安装：`vpn-ca-85`、`vpn-client-85`、`vpn-tls-crypt-85` 放入 `/etc/wayvia/secrets/`，`carrier-credential-85`（40 字节）导入控制面密钥库。 |
| 预检 | `deploy/upgrade.py --role ingress` 在受限 systemd 临时作业（MemoryHigh 640M、MemoryMax 768M、CPUQuota 100%、RuntimeMaxSec 600）中返回 `prepared`。 |
| 升级 | `--apply` 06:20:13–06:21:16 UTC，`deployed`，schema 4，原数据保留，备份 `/var/backups/wayvia/upgrade-2abff2f14421-ingress`，内存峰值 632 MiB。升级后 `wayvia carrier` 子命令可用，入口 ACTIVE（原代次），5 条设备记录不变。 |
| 配置 | 在原生产配置末尾追加 `carrier_profiles` 与 `carrier_profile: japan-02`，规则段逐字节不变。方案：`japan-01` = `NEW_EXIT_HOST`（Hysteria2，`-85` 材料），`japan-02` = `EXIT_HOST`（Hysteria2，即原 `carrier`/`vpn`，继续生效），`japan-03` = `OLD_EXIT_HOST`（Trojan TCP，沿用 206 时期的引用名）。三个方案都不带入口侧 `shaping`，与原配置一致。本地与入口 `validate` 均 valid，`carrier list` 显示三项且 japan-02 为 active。原配置另存为 `config-pre-profiles-20261211.yaml`。 |
| 事务 | `plan --role ingress --baseline auto` 生成 14 项动作的新 revision `887b118992c5…`；apply 06:22:09，confirm 06:22:35，ACTIVE。七项证据健康：认证入口业务路径、VPN 服务端身份、认证 VPN 会话、出口地址、DNS、IPv6 防护、物理回程。流量路径未变，仍经 166。 |

切换到 01（85）或 03（206）的方式：`wayvia-system carrier use japan-01` 重写配置后，再 `plan`、`apply`、`confirm`。切到 85 之前仍应先补测晚高峰 UDP 丢包；切到 206 受其 2 Mbit 额度限制。

## 2026-12-11 08:12 UTC 主线路切到 japan-01（85）

用户确认切换。切换前同一时刻从入口实测（100 包 ICMP）：到 `NEW_EXIT_HOST` 丢包 5%、平均 62 ms；到现役 `EXIT_HOST` 丢包 20%、平均 270 ms。测量时间为北京时间 16:11，不是晚高峰；入口没有 iperf3，未测 UDP 吞吐。

| 步骤 | 结果 |
| --- | --- |
| 准备 | `probes.json` 的 access 与 egress `expected` 改为 `NEW_EXIT_HOST`（原文件存为 `probes-pre-switch-20261211.json`，配置存为 `config-pre-switch-20261211.yaml`）。`NEW_EXIT_HOST` 的 root 密码已轮换，密码登录暂未关闭。 |
| 切换 | `carrier use japan-01` → `validate` valid → `plan --role ingress --baseline auto` → apply 08:12:56（七项证据在 apply 阶段即健康）→ confirm 08:13:17，ACTIVE，revision `d63d7b03e41c…`。入口中断约 20 秒。 |
| 核对 | 入口的认证业务路径与出口身份探针均匹配 `NEW_EXIT_HOST`；`NEW_EXIT_HOST` 上 OpenVPN 有 1 个已认证对端，exit 事务保持 ACTIVE。 |

回退：`carrier use japan-02`，恢复 `probes-pre-switch-20261211.json` 为 `probes.json`，再 plan、apply、confirm。166 与 206 的 exit 角色继续运行。

## 发现

- `wayvia secret import` 原样读取文件。承载凭据文件末尾带换行时，服务端密码变为 41 字节；客户端用同一文件会被 sing-box 拒绝（`http3: invalid http header field value for key "Hysteria-Auth"`），表现为握手超时或认证失败。已改为无换行的 40 字节并重做 import、render、plan、apply、confirm。密钥库只允许一次写入，替换需由 root 删除旧文件后重新导入。`docs/operations.md` 已补充说明。
- 安装器把 `/opt/wayvia/source/…` 和 wheel 视为自己的目标文件；预先把源码和组件放在 `/opt/wayvia` 下会触发 `resource_conflict`。暂存目录应放在 `/opt/wayvia` 之外。

## 范围与未覆盖

- 前两节是软件与隔离路径验收；08:12 UTC 的切换使 `ENTRY_HOST → NEW_EXIT_HOST` 成为生产路径，证据为入口七项探针，尚无真实设备与 24 小时观察。
- 206 方案只做了配置校验，没有实际切换过去。切到 85 的实测只有白天一次 ICMP 对比，晚高峰表现待观察。
- 主机仍允许 SSH 密码登录且正在被扫描，建议只保留公钥登录；本次未改。

[服务端验收快照（已脱敏）](acceptance.json)

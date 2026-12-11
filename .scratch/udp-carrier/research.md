# 承载改造调研：消除隧道内的 TCP 套 TCP

日期：2026-11-18（北京时间）。状态：调研，未改代码、未动生产。

## 1. 起因与证据

11-18 00:42–01:10 阿里云入口连续 9 次 DEGRADED（`carrier/vpn_server_identity` 失败），U1 电脑断连。同期只读核查：

| 项目 | 观测 |
|---|---|
| Wayvia 全部设备分钟流量 | 0.01–0.14 Mbit/s（整形上限 1.45） |
| 阿里云 eth0 / 日本 ens17 | 均近空闲（约 25–55 kbit/s） |
| 日本直连 1.1.1.1 | 0% 丢包；日本 monitor 3 小时无降级 |
| 阿里云 ↔ 日本公网 ICMP | 双向 4–15% 丢包，RTT 38–85 ms 抖动；两方向路由不对称（最小 RTT 38 vs 63 ms） |
| 隧道内 ping（10.77.0.1） | 故障期 50% 丢包、RTT 最高 8.8 s；重建后空闲 39 ms |
| 承载 TCP | cubic，`cwnd:5`，累计重传占比约 0.1–0.2% |

结论：本次不是带宽拥塞，而是**跨境路径的突发丢包**。承载 TCP 平时丢包率并不高（cubic 在 0.2% 丢包下理论吞吐约 4.6 Mbit/s，高于 1.6 Mbit/s 整形），所以“随机丢包把 cubic 拖慢”不是主因。主因是突发丢包期间：

1. **RTO 指数退避**：数秒高丢包后，承载 TCP 的重传定时器退到数秒级；线路恢复后仍要等定时器到期才继续发。
2. **队头阻塞**：所有设备、所有业务流、健康检查共用一条承载 TCP；一个段丢失，后面已到达的数据全部等它重传。隧道内 ping 在近零负载下出现秒级 RTT，符合这一特征。
3. **内外两层可靠传输叠加**：内层业务 TCP 看到秒级停顿后，也自行超时重传、退避，重复数据又挤进同一条承载流。

monitor 把秒级停顿判为失败 → 停入口 → 整链重建 → 所有人一起断线。

## 2. 当前协议栈（ADR 001）

```
终端 ─Trojan/TLS/TCP→ 阿里云 sing-box 入口（宿主）
  → SOCKS bridge 10.89.0.2:1081（wayvia-egress netns，绑定 tun0）
  → OpenVPN 2.6 客户端（TCP）
  → SOCKS5 10.89.0.1:1080 → v2rayA / v2raya_core（宿主）
  ─Trojan/TLS/TCP:443→ 日本 sing-box（只允许到 127.0.0.1:1194/TCP）
  → OpenVPN 服务端 → 日本公网
```

跨境路径上只有一条 TCP（承载），但它承载的是整条隧道的所有内层流量。

## 3. 硬约束（AGENTS.md / design.md）

- 保持 **VPN-over-proxy 顺序**：OpenVPN 的底层连接只能经代理核心发出，日本代理只转交到指定 VPN 端点。
- 国内直连、服务器侧承载秘密、fail-closed 不变。
- 不得改开发机路由/全局防火墙；网络实验只在一次性 Linux 容器/VM 中进行。

## 4. 候选方案

### A. 承载 TCP 改用 BBR（按目的地址），不改架构

- 做法：两端各加一条按目的地址生效的路由属性，`ip route replace <对端IP> via <网关> dev <网卡> congctl bbr`（man ip-route：“Sets a specific TCP congestion control algorithm only for a given destination”）。只影响到对端的连接，不改全局 sysctl，也不影响阿里云上的其他业务。
- 效果：BBR 不把丢包当作拥塞信号，丢包后不会像 cubic 那样砍半；对随机丢包更稳。
- 局限：**不解决队头阻塞和 RTO 退避**，也就是这次故障的主因；预计只能小幅改善。
- 待验证：被动接受的连接（日本侧 443 是服务端）是否也采用路由上的 `congctl`；BBR 与日本出口 HTB 1.6 Mbit 整形的配合。
- 改动量：网络事务模块新增一个固定动作（类似 `shaping`），可回退；需要 `tcp_bbr` 模块（两端内核可用，未加载）。

### B. OpenVPN 改 UDP，承载改为 QUIC 上的不可靠数据报（推荐）

```
… → OpenVPN 客户端（UDP，remote 10.89.0.1:11940）
  → 宿主 sing-box direct 入站（network=udp，override 到 127.0.0.1:1194）
  ─Hysteria2 或 TUIC（QUIC/UDP）→ 日本 sing-box（只允许到 127.0.0.1:1194/UDP）
  → OpenVPN 服务端（proto udp）
```

- 为什么能解决：VPN 包作为 QUIC 不可靠数据报传输，丢了就丢了，不重传也不阻塞后续包；可靠性只由内层业务 TCP 端到端负责，没有两层重传叠加。突发丢包结束后，下一个包立刻就能通过，不用等外层定时器。
- 仍符合 VPN-over-proxy：OpenVPN 只连本机 netns 网关上的 sing-box 端口，sing-box 再经代理协议到日本；日本只转交 `127.0.0.1:1194/UDP`。
- 避开 SOCKS UDP：用 sing-box `direct` 入站做本地 UDP 端口转发（官方文档：`network` 可为 `udp`，支持 `override_address`/`override_port`），OpenVPN 不需要支持 SOCKS5 UDP ASSOCIATE（官方手册未查到这项支持，不依赖它）。
- 协议选择：
  - **Hysteria2**：未设置 `up_mbps/down_mbps` 时使用 BBR（官方文档）；不要用 Brutal 定速，在日本 2 Mbps 额度下容易超发。服务端可用 `ignore_client_bandwidth` 强制客户端用 BBR。
  - **TUIC v5**：`udp_relay_mode: native` 用 QUIC 数据报（`quic` 模式走可靠流，会重新引入队头阻塞，不能用）；`congestion_control` 可选 `bbr`。
  - 两者生产 sing-box 1.14.3 都支持（日本端二进制含 `with_quic`）。倾向 Hysteria2，社区部署多；最终以实验结果定。
- 同时替换阿里云的 v2rayA 承载：v2rayA 目前只做 Trojan TCP 承载；改用宿主上已有的 sing-box 版本统一管理，组件更少。

需要修改的部分：

| 模块 | 改动 |
|---|---|
| 配置渲染 | carrier 从 v2rayA 逻辑清单改为 sing-box（direct UDP 入站 + hysteria2/tuic 出站）；日本端新增 QUIC 入站，路由只放行 `127.0.0.1:1194/udp` |
| OpenVPN 配置 | 两端 `proto udp`；`tun-mtu`/`mssfix` 按 QUIC 数据报上限重算（约 1200 字节级，需实测），`explicit-exit-notify` |
| 网络事务 / nftables | netns 内放行到 `10.89.0.1:11940/udp`；日本放行 QUIC 端口 UDP；整形 HTB 分类改为按 UDP 端口匹配承载 |
| 健康检查 | `vpn_server_identity` 现在通过代理对 TCP 1194 做 TLS 证书观察；UDP 模式要换探测方式（例如经承载发 OpenVPN 握手首包，或改读 management 状态 + 内层业务探测） |
| 供应商侧 | 日本实例安全组/防火墙放行 UDP 端口 |
| 文档 | ADR 001 修订（原文“当前组合不接受 OpenVPN UDP 配置”）、新 ADR、compatibility.yaml |
| 回退 | 保留 Trojan TCP 承载作为配置可选项；UDP 承载持续失败时可发布回 TCP 版本 |

主要风险：

1. **跨境 UDP 被限速或丢弃**：国内运营商对出境 UDP/QUIC 可能限速，阿里云到日本这条线的情况未知。这是最大的不确定性，需要先实测。
2. QUIC 数据报 MTU 偏小，OpenVPN 包需要缩小或分片，影响吞吐，需要调参。
3. 探针要重写，监控判定逻辑要重新做实验。
4. 阿里云宿主与 cohost-b 生产 Docker 共用，替换 v2rayA 时只动 Wayvia 自己的单元。

### C. 其他方案（不推荐）

- **OpenVPN UDP 经 Trojan UDP-over-TCP**：底层仍是一条 TCP，问题不变。
- **换 WireGuard**：WireGuard 本身只走 UDP，同样需要 B 的承载；还要重做证书身份、撤销与探针，违背当前 ADR，收益不比 B 多。
- **加 FEC（UDPspeeder/kcptun）**：能抵抗随机丢包，但引入新组件和额外带宽，在 2 Mbps 额度下不划算；可作为 B 之后的可选增强。

## 5. 建议路线

1. **先测 UDP 可行性（生产只读级，需授权）**：两端临时起 iperf3 或 sing-box 测试端口，在晚间和白天各跑 10 分钟、低于 1 Mbit/s 的 UDP 流，对比同时段 ICMP 与 TCP 承载丢包。UDP 丢包明显高于 TCP 或被限速，则 B 不成立，转向 A + 换出口线路。
2. **隔离实验（`make test-lab` 容器）**：用 `tc netem` 模拟 8% 随机丢包，以及 Gilbert-Elliott 突发丢包 + 5 秒断流，对比三组：现状 / A（BBR）/ B（Hysteria2、TUIC）。指标：探针 P95、恢复时间、吞吐、monitor 判定次数。
3. **A 可先上**：改动小、可回退，作为过渡。
4. **B 实验通过后**：先在出口配置中保留 TCP 回退，滚动部署，观察 3–7 天降级次数。

## 5.1 生产 UDP 实测结果（2026-11-18 北京时间 10:15–10:37，白天）

方法：两端临时 Python 脚本，1200 字节带序号 UDP 包，每方向 50 包/秒（约 0.48 Mbit/s），端口 24443；同时跑 ICMP ping，并记录承载 TCP 重传。测完已删除脚本、结束进程，未改任何配置或防火墙。

**可达性（关键阻碍）**

| 测试 | 结果 |
|---|---|
| 阿里云 → 日本 UDP 443 / 24443 / 51820（日本被动监听） | **全部不通**；日本内核 `Udp InDatagrams` 计数不变，说明包没进实例 |
| 本机 Mac → 日本 UDP | 同样不通 |
| 日本 → 阿里云 UDP（阿里云被动监听） | 不通（阿里云安全组未放行 UDP） |
| 阿里云 → 8.8.8.8 / 1.1.1.1 / 9.9.9.9 UDP DNS | 正常（42 / 67 / 239 ms） |
| 日本实例本机 UDP 回显 | 正常 |
| 两端同时互发（UDP 打洞） | 双向立即连通 |

结论：中间网络没有拦 UDP；**挡住的是两端供应商这一层**：日本实例是衡天云 NAT 后的内网地址（10.1.251.2），入站只转发了 TCP；阿里云安全组没放行入站 UDP。实例内 nftables/iptables 的 input 都是 accept。

**线路质量（打洞后）**

| 方向 | UDP 丢包 | 最长连续丢包 | ICMP 丢包 / RTT |
|---|---|---|---|
| 阿里云 → 日本（10 分钟 + 5 分钟） | 5 分钟：**0%**（10 分钟那次日本端输出丢失） | 0 | 0.45%，38–65 ms，均值 40.9 |
| 日本 → 阿里云（10 分钟） | **0.43%** | 3 包 | — |
| 日本 → 阿里云（5 分钟） | **0.40%** | 3 包 | 0.48%，38–62 ms，均值 41.3 |

同期承载 TCP 10 分钟发送 279 KB，重传 216 字节。

- UDP 丢包与 ICMP 同级，**没有看到针对 UDP 的限速或额外丢包**。
- 这是白天的数据；11-18 凌晨故障时 ICMP 丢包为 4–15%。还需要在晚间高峰（21–23 点）补测一次，确认差时段 UDP 不会被单独限速。

**对方案 B 的影响**

- 线路本身适合 UDP，方案 B 的前提成立（待晚间复测）。
- 上线前置条件：在**衡天云控制台为日本实例放行/转发一个 UDP 端口**（QUIC 服务端在日本）。阿里云作为 QUIC 客户端主动连出，不需要改安全组。
- 不建议用打洞方式做生产承载：依赖两端 NAT 映射保持，脆弱。

## 6. 待用户决定

**已失效（2026-12-07）。** 本节的决定已被 [ADR 016](../../docs/adr/016-hysteria2-carrier.md) 取代：生产已于 12-02 切到 Hysteria2 可靠流，阿里云的 v2rayA 不在数据面路径上。承载方式的选择方式见 [ADR 017](../../docs/adr/017-carrier-profiles-and-paced-carrier.md)。

- ~~是否授权第 1 步的生产 UDP 实测~~（11-18 白天已测，见 5.1）；晚间高峰复测。
- 在衡天云控制台为日本实例开放一个 UDP 端口（用户操作）。
- 是否先上 A 作过渡。
- 是否接受移除阿里云 v2rayA、统一到 sing-box。

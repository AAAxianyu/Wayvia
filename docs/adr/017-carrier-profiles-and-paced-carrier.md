# ADR 017：承载方案由配置选择，定速与按路由拥塞控制并入事务

日期：2026-12-07。状态：软件已实现并通过四个门禁；隔离环境对比与生产切换待做。延续 ADR 014（固定速率出口）、015（共享带宽出口 166）、016（Hysteria2 承载），不改 VPN-over-proxy 顺序，也不改国内直连与受保护流量失败即断的约定。

## 背景

两种承载方式都已在代码里，但选择方式散在服务器上：切换靠并排放的 `config-206.yaml`、`config-166.yaml`、`config-stream.yaml`、`config-udp.yaml` 互相覆盖，很难看出当前在用哪一个。入口侧 TCP 承载的 BBR 靠仓库里一个外挂单元 `wayvia-carrier-bbr-route.service` 改路由，`deploy/hysteria2/` 还留着集成之前的过渡转发方案。Hysteria2 只用 BBR，没有 ADR 015 实测过的定速（Brutal）模式。

## 决定

- **承载方案写进同一份配置。** 新增 `carrier_profiles`（具名方案，每个含 `carrier`、`vpn`、可选 `shaping`）和 `carrier_profile`（当前生效的名字）。校验要求当前生效的 `carrier`、`vpn`、`shaping` 与所指方案逐字段相同，配置不能声称在跑一个其实没在跑的方案。`wayvia carrier list` 列出方案，`wayvia carrier use NAME` 只重写配置文件（保留 0600），切换仍走 plan、apply、confirm。不做自动切换：UDP 被限速时自动退回 TCP 会让故障表现难以判断。

| 用途 | `carrier.protocol` | `vpn.transport` | 拥塞控制 | 现用于 |
| --- | --- | --- | --- | --- |
| 固定带宽额度的出口 | `trojan` | `tcp` | 入口按路由 BBR，固定速率整形 | 206 原方式 |
| 共享带宽、要争抢份额的出口 | `hysteria2` | `tcp` | QUIC BBR，不设速率 | 166 生产 |
| 共享带宽、更激进 | `hysteria2` | `tcp` | 定速（`up_mbps`、`down_mbps`） | 未采用，待隔离对比 |
| 丢包低的线路 | `hysteria2` | `udp` | 同上两行 | 未采用，代码保留 |

- **定速模式。** `carrier.up_mbps` 与 `carrier.down_mbps` 必须同时出现，且只允许配 `hysteria2`。两个值按入口方向声明，渲染时出口入站取其互换值。不设则两端都不声明速率，仍是 BBR。默认仍是 BBR：定速设高了会自己堵自己，而 166 的可用带宽波动很大。
- **入口侧按路由的拥塞控制并入事务。** `carrier.route_congestion_control: bbr`（只允许 TCP 承载）进入入口 manifest 的 `carrier_route`；agent 从密封 manifest 自己重新推导出这条动作，调用方不能注入任意路由。新增动作类型 `wayvia_carrier_route`：顺序排在承载服务重启之前，应用时按 `ip -j route get` 解析网关与出口设备、`modprobe tcp_bbr`，再 `ip route replace ... congctl bbr`，并把被替换的前一条路由记入状态目录，回滚时删除自己加的路由或还原前一条。端点只接受 IPv4，域名端点明确报错。
- **删除外挂方案。** `deploy/hysteria2/`（含 `wayvia-carrier-bbr-route.service`）从仓库删除，ADR 015 的引用改为指向本 ADR 与 ADR 016。

## 代价与边界

- 定速模式只有 ADR 015 的单流实测数据（比 BBR 快 10%–20%），没有在 166 当前线路上对比过，所以标记为待隔离验证，不建议直接上生产。
- 按路由 BBR 只作用于去往出口的那一条主机路由，不改开发机路由、全局防火墙或默认路由；没有 `tcp_bbr` 的内核会在应用时失败并回滚，不静默降级。
- 承载方案切换仍需双端重新发布与确认；多方案并列只是让当前状态可读，不减少发布步骤。
- 软件门禁已过（`make check` 756 项、`make demo`、`make test-configs`、`make test-lab` 均退出 0）；生产未改动。

# 中日传输逻辑与自然故障复核

检查日期：洛杉矶 2026-10-29；服务器 UTC 2026-10-30。范围为两台指定服务器的只读配置、进程、路由、队列和既有日志，以及对应版本源代码。没有修改生产配置、部署、主动测速、注入故障或执行重启。

**结论：受保护业务共用一条跨境 TCP 承载，存在跨请求相互等待的结构；实际慢请求更集中于这条长期业务隧道/转发路径。监控失败后重建整链，是已经证实的断线放大因素。本次又自然发生了一次同类事件。具体起始丢包点、积压队列或云侧限速器仍未查实，不能把机制分析当成每次故障的完整根因证明。**

## 线上实际传输路径

以下仅指经过 Wayvia 代理的受保护流量；客户端国内直连不经过这条路径。

```mermaid
flowchart LR
    A[客户端 Trojan/TLS] --> B[阿里云 sing-box 入口 8443]
    B --> C[namespace 内 SOCKS bridge 1081]
    C --> D[tun0 / OpenVPN TCP 客户端]
    D --> E[宿主 SOCKS 1080 / v2raya_core]
    E -->|一条长期 Trojan/TLS/TCP 业务承载| F[日本 sing-box 443]
    F --> G[本机 OpenVPN TCP 服务 1194]
    G --> H[tun0 / NAT / 外部目标]
```

两端配置、实际进程、路由及此前 socket 快照共同支持上述路径：

| 环节 | 实际行为 | 对定位的含义 |
| --- | --- | --- |
| 入口至 bridge | 每条业务通过 SOCKS 转交 namespace 中的 bridge | 入口可以接收多个业务连接，但并未为它们各建独立 VPN |
| bridge 至目标 | direct outbound 绑定 `tun0`；代理 DNS 同样走 `tun0` | HTTP、DNS 都经过业务 VPN；不会由阿里云直接访问外部目标 |
| VPN 承载 | OpenVPN `tcp-client`，通过宿主 SOCKS 1080；两端均为 TCP | 所有内部业务最终汇入同一条可靠、有序的跨境字节流 |
| 阿里云 carrier | 实际为 v2rayA 2.5.10 管理的 `v2raya_core` 2.5.10 | `/etc/wayvia/carrier.json` 是适配输入，不能当成直接运行的 sing-box 配置 |
| 核心有效配置 | `/var/lib/wayvia/v2raya/config.json`，Trojan/TLS 到日本 443；无显式 mux | 不是多个独立跨境业务连接；简单增加 mux 也不会拆开已经汇聚的 VPN 流 |
| 日本 carrier | 只准转发到 loopback TCP 1194，其余拒绝 | 外部业务实际由 OpenVPN 解封装后经 NAT 发出 |
| 路由与隔离 | 业务目标走 `tun0`，carrier 自身经宿主 WAN；namespace 默认丢弃 | 未发现这条路径发生路由递归；不能通过绕过 VPN 来消除等待 |

实际 carrier 启动参数已验证指向上述生成配置。v2rayA 上游启动流程也是先写配置，再以该文件启动核心。[版本固定的启动源码](https://github.com/v2rayA/v2rayA/blob/v2.5.10/service/kernel/v2ray/process.go#L233-L243)

## 会放大延迟的传输机制

TCP 按顺序交付数据。若跨境字节流前面一段等待重传，同方向后续字节即使到达，也不能先交给 OpenVPN。业务流已经混合在同一承载里，因此视频、网页、DNS 可能一起等待；内部 TCP 还可能在等待期间自行重传。这是由现有封装结构推导的机制，不是本次已抓到某个丢包的证明。[TCP 协议定义](https://www.rfc-editor.org/rfc/rfc9293.html#section-2.2)

代理会在各端终止并重新建立本地 TCP 连接，所以不能把路径图中的每段都算成独立的端到端跨境重传层。关键是“内部业务 TCP/UDP 被装入共享的可靠跨境 TCP 流”。OpenVPN 官方同样说明 TCP 承载在拥塞或不可靠网络中效率和稳健性较差。[OpenVPN 2.6 手册](https://openvpn.net/community-docs/community-articles/openvpn-2-6-manual/)

**两端的 WAN 与 `tun0` 已有 `fq_codel`，不能说完全没有公平排队。** `tun0` 在加密前可以区分内部流；WAN 侧面对加密承载则只能把它看成一个流。RFC 对加密隧道中的流汇聚有明确说明。[FQ-CoDel 的封装限制](https://www.rfc-editor.org/rfc/rfc8290.html#section-6.2)

本次未见这些接口上与套餐速率匹配的整形队列、额外 class/filter 或多业务隧道分配。已有 qdisc 不能保证代理 socket 缓冲以及云侧瓶颈都在其控制范围内。本次读取时 backlog 为零，没有故障发生时的队列序列；“缓冲/拥塞放大了等待”仍属优先假设。阿里云补查 `tun0` 计数是在自动恢复后取得，已重置，尤其不能用于否定恢复前的积压。

此前确认过日本套餐 2 Mbps，但本次没有重新核实额度和计费方向。双向业务字节之和不是单方向线路占用率。例如，假定某方向可用速率确为 2 Mbps，512 KiB 数据需要约 2.10 秒发送；这只说明小带宽下积压为何容易形成秒级等待，**不是测得本次有 512 KiB 队列**。

## 长期业务隧道慢，新连接却正常

现有 `carrier` 健康检查会另建 SOCKS/Trojan 连接，检查 VPN 服务证书，不作为已认证业务 VPN 客户端传输正常业务；它没有使用那条长期业务流。access、egress 和代理 DNS 则依赖既有业务 VPN。因此，carrier 约 0.5 秒成功，不能证明业务流没有积压。

| 同一轮的检查起点（UTC） | access 整项 | 新连接 carrier 整项 | egress 整项 | DNS 整项 |
| --- | ---: | ---: | ---: | ---: |
| 10-29 04:25:44 | 10,020 ms | 532 ms | 5,227 ms | 1,429 ms |
| 10-30 01:52:55 | 2,064 ms | 560 ms | 4,233 ms | 2,315 ms |
| 10-30 03:50:40 | 2,432 ms | 578 ms | 8,740 ms | 628 ms |

检查在一轮内依次执行，不能当作完全同时的多端测量。第一例期间，日本自身访问相同目标的实际 HTTP 尝试为 97 ms。其余历史对照及边界见 `japan-followup.md`。这些差异支持长期业务隧道/转发路径异常，仍无法在进程缓冲、内部 TCP、跨境网络及云侧队列之间唯一定位。

## 排查期间新增的一次自然事件

新窗口是 **UTC 2026-10-30 05:52–05:57**，与此前截止 04:00 的固定 72 小时窗口分开统计。阿里云读取 398 行、日本 641 行，均成功，未达到 8,000 行上限；各有 19 轮监控。日本全部 ACTIVE，阿里云出现一次 DEGRADED 后自行恢复。

下表 UTC 05:54–05:55 对应北京时间 **10 月 30 日 13:54–13:55**、洛杉矶 **10 月 29 日 22:54–22:55**。

| UTC 时间 | 观察到的事件 | 意义 |
| --- | --- | --- |
| 05:54:42.783 | access 开始，最终耗时 11,006 ms | 主目标尝试约 5.757 秒达到观察器期限；备用约 5.022 秒后 TLS 连接关闭 |
| 05:54:46.708 | 日本直接 HTTP 尝试 95.573 ms，成功 | 位于阿里云 access 慢检查期间，同目标在日本可正常访问 |
| 05:54:53.789 | 新 carrier 握手 459 ms，成功 | 新建承载连接没有一起等待 11 秒 |
| 05:54:54.473 | 隧道内 egress 耗时 4,910 ms，成功 | 同一轮业务路径仍可通，但明显变慢 |
| 05:54:59.382 | DNS 耗时 1,130 ms，成功 | 小请求也出现等待 |
| 05:55:00.542 | 自动保护开始停止 ingress | 已出现可见的服务中断放大 |
| 05:55:00.828 | agent 记录 recovery_started | 自动恢复，不是本次排查执行的操作 |
| 05:55:02.341 起 | carrier、VPN、bridge、ingress 依次重建 | 日本已认证业务 VPN 的 reset 也记录在这个恢复阶段 |
| 05:55:07.146 | ingress 启动 | 从停止开始到启动约 6.604 秒；不等于手机端精确断网时长 |
| 05:55:11.540 | recovery_completed | 恢复验证完成 |
| 05:55:33.987 | egress 整项 427 ms，HTTP 尝试 172.507 ms | 后续恢复正常，不能仅凭恢复后改善证明最初根因 |

慢 egress 尝试的 curl 累计阶段时间是：TCP 建连完成 1,987.851 ms，TLS 完成 3,237.165 ms，首字节 4,667.129 ms。三个数都从请求开始累计，不能相加；它们说明等待不仅出现在下载正文阶段。附近日本直接 HTTP 为 88.641–95.573 ms；除上表明确重叠的 access 外，其他对照只是相邻周期。

05:54 分钟已分配业务的双向平均合计约 1.745 Mbps，支持“当时有业务负载”，不证明线路已达到上限。05:55 恢复分钟出现未分配字节和计数中断，不能拿它做精确吞吐对比，也没有把恢复前后 TCP 累计数拼接起来。

这次确认了：**接入检查失败时，独立 carrier、新一轮 VPN 会话检查、egress 和 DNS 仍成功；自动恢复仍然拆除了全部业务服务。** 检查串行执行，不能断言接入失败那一刻所有层都健康，也不能直接把失败叫作误报；但恢复范围明显超出了失败的单项请求。

## 5 秒边界与日志缺口

线上 sing-box 是 1.14.3，ingress、bridge 和日本 direct outbound 没有显式设置 `connect_timeout`。这个版本默认 TCP 拨号期限为 5 秒，配置未覆盖时拨号器使用该默认值。[默认值](https://github.com/SagerNet/sing-box/blob/v1.14.3/constant/timeout.go#L7)、[拨号器实现](https://github.com/SagerNet/sing-box/blob/v1.14.3/common/dialer/default.go#L148-L152)

bridge 通过 `tun0` 连接目标，若建连因隧道等待超过这个期限，业务流可能被关闭，客户端表现为 TLS 握手中断。新增事件备用尝试约 5.022 秒关闭，与此边界吻合。但该窗口 ingress/bridge 没有逐连接错误记录，未取得与请求对应的 dial timeout，故这是**有配置和时间支持、尚未逐连接证实**的解释。不能把这个 5 秒默认值套到实际运行的 v2raya_core 上。

Wayvia HTTP 检查约 12 秒总预算，helper 预留后为约 11.5 秒，主目标和备用目标顺序分配预算；因而一轮可累计到 8–11 秒。它解释探针耗时，不表示所有手机应用都执行同样的重试。curl `--max-time` 与外层 subprocess deadline 使用同一剩余预算，还可能让进程先被终止，来不及写出阶段指标；本次主尝试正是 `process_deadline`、`metrics_source=unknown`。这是定位盲点，不是业务传输变慢的原因。

另一个新确认的盲点是实际 carrier 配置：

```json
{"access":"","error":"none","loglevel":"info"}
```

`error: none` 禁用了核心错误日志，`loglevel: info` 不会重新打开它。v2rayA 2.5.10 的模板在 info 档恰好生成这一组合；Wayvia 适配层设置端口、节点、DNS 与透明代理状态，却没有把逻辑 `carrier.json` 的 warn 设置传递成核心错误日志策略。[v2rayA 模板](https://github.com/v2rayA/v2rayA/blob/v2.5.10/service/kernel/v2ray/template_core.go#L66-L89)、[该核心依赖版本的日志解析](https://github.com/XTLS/Xray-core/blob/5ca6f4b7d4dc/infra/conf/log.go#L39-L50)

这解释了为什么管理服务仍有日志、核心的关键转发错误却缺失。它妨碍定因，但不是卡顿原因。本次没有修改日志设置。

## 没有证据支持的简单归因

- 两端 OpenVPN 已配置 `TCP_NODELAY`；不能再把“补开低延迟选项”当成发现的修复。
- 两端 `tun-mtu` 同为 1400；阿里云 WAN MTU 1500、日本 1450，既有跨境 TCP MSS 1398。TCP 会对字节流分段，不能用“内层包加密后大于 MSS”直接证明 MTU 黑洞。没有本次故障的 PMTU/分片证据；`mssfix` 也不是这条 TCP 承载的通用答案。[OpenVPN 选项定义](https://openvpn.net/community-docs/community-articles/openvpn-2-6-manual/)
- carrier 使用数字地址，本次没有 carrier 域名引导 DNS 的额外等待。业务 DNS 仍在共享隧道内，DNS 慢不等于解析服务本身坏了。
- carrier SOCKS 开了内容嗅探，但已建立的 VPN 不会为每条内部网页请求重新嗅探；没有把它归因为这次业务流卡顿。
- 现有资源和日志未支持持续 CPU/内存不足、反复证书失败或日本整个出口异常；粗粒度历史不能排除瞬时资源竞争。
- 订阅下载限流不在此业务数据路径中；没有证据表明它造成这些隧道内慢请求。

## 修复优先级与验证边界

1. **优先缩小自动恢复范围。** 将慢但仍可用、单目标失败与隔离/路由失效区分，按故障层恢复；继续保持国内直连、VPN-over-proxy、服务端承载秘密与受保护流量 fail-closed。不能只通过延长全部超时或放开直连隐藏故障。
2. **补齐能区分原因的有限记录。** 修正 carrier 有界错误日志；保留每次尝试的阶段时间、结束原因，以及自然事件前后的双端连接队列/重传。解决外层 deadline 抹掉 curl 阶段指标的问题。现有累计重传不能替代故障时序。
3. **验证带宽与队列预算。** 先确认实际双向额度与云侧计数，再在隔离环境比较封装前调度、合理整形和 socket/用户态缓冲预算。已有 fq_codel 必须纳入基线，不能把它重复添加后声称完成优化。
4. **若共享 TCP 确实成为主导瓶颈，再调整承载设计。** 比较多独立隧道分摊与真正保留数据报语义的 VPN-over-proxy 路径。当前 SOCKS/Trojan/日本 TCP 1194 组合不能只改一个 `proto udp` 就得到 UDP 全路径；任何替代都先做可抛弃 Linux 环境验证，保持用户订阅链接与导入方式。

本次没有实施上述修复，也没有开始持续后台观察或隔离网络实验。物理丢包点与具体排队位置仍需故障时双端记录或云侧证据。

## 证据与一致性验证

- `transmission-config-summary.json`：脱敏实际配置、进程、版本、路由、qdisc 与源文件一致性。
- `transmission-probe-contrast.json`：历史慢轮次中各层依次检查的结果。
- `natural-incident-ali.json`、`natural-incident-jp.json`：新增固定五分钟窗口的监控与筛选生命周期事件。
- `natural-incident-usage.json`：相邻分钟聚合业务字节及统计限制，无订阅身份或目标内容。

两端已安装的 `probe_runtime.py`、`http_probe.py`、`transactions.py` 与当前本地对应文件 SHA-256 完全一致。该验证仅覆盖这三个文件，没有冒充整包部署哈希验证。观察到 sing-box 1.14.3、OpenVPN 2.6.19；carrier 为 v2rayA/core 2.5.10，完整版本投影在 JSON 中。

材料纳入本目录 manifest。验证范围为 JSON 可解析、日志读取未截断、时间/阶段/服务间隔计算、哈希一致性和敏感字段排除。没有软件功能改动；未执行 `make check`、`make demo`、`make test-configs`、`make test-lab`，本报告不构成软件门禁、隔离路径或生产修复验收，也不提升兼容性声明。

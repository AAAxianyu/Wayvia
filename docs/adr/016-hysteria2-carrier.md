# ADR 016：Hysteria2 承载

日期：2026-12-02。状态：已采用并部署（可靠流模式）。修订 ADR 001 中"承载只能是 Trojan TCP"的约定；VPN-over-proxy 的顺序不变：OpenVPN 只经承载代理连接出口，出口只转交本机 OpenVPN 端口。

## 背景

日本出口迁到东京 166 后（ADR 015），阿里云到 166 的 TCP 路径绕美国，RTT 约 265 ms，突发丢包。TCP 承载的隧道下载 4 路并发约 300 KB/s，而 166 本机直连可达数 MB/s。UDP 实测：阿里云 → 166 的大包按字节限速（0.5 Mbit/s 不丢，2.9 Mbit/s 丢 78%），小包不受影响；166 → 阿里云 19 Mbit/s 下稳定丢约 13%，没有限速。

## 决定

- `carrier.protocol` 新增 `hysteria2`（默认仍为 `trojan`）。出口 sing-box 改为 Hysteria2 入站，使用承载证书（h3 ALPN），salamander 混淆密钥由承载口令经 HMAC 派生，两端不需要额外密钥；路由只允许到本机 OpenVPN 端口。入口的承载改由 sing-box 直接运行（v2rayA 不支持 Hysteria2），`wayvia-carrier.service` 根据 `carrier.json` 自动选择可执行文件。出口的 access 层改用 `udp_listener` 探针（确认 UDP 端口归 `wayvia-exit.service` 所有）。
- 两种 VPN 传输：
  - **可靠流（`vpn.transport: tcp`，生产采用）**：OpenVPN 仍是 TCP，经入口 `10.89.0.1:1080` 的 SOCKS 进入 Hysteria2 的 QUIC 流。链路丢包由 QUIC（BBR）在下层重传，内层 TCP 看不到。
  - **数据报（`vpn.transport: udp`）**：OpenVPN 改为 UDP，入口在 `10.89.0.1:11940` 接收，作为 QUIC 数据报传输；`mssfix 1100`，命名空间防护放行该端口，VPN 身份探针走同一条数据报路径。`udp` 必须配 `hysteria2`。
- 实测对比（同一线路、同一方法，隧道内下载 8 MB，4 路并发）：

| 承载 | 单路 | 4 路并发 |
| --- | --- | --- |
| Trojan TCP | 100–266 KB/s | 约 300 KB/s |
| Hysteria2 数据报 + OpenVPN UDP | 经常卡在个位数 KB/s，最高约 700 KB/s | 111–555 KB/s |
| **Hysteria2 可靠流 + OpenVPN TCP** | **178–1054 KB/s（中位约 700）** | **900–2022 KB/s（中位约 1.45 MB/s）** |

数据报模式把下行 6–13% 的丢包直接交给内层 TCP，内层反复超时，所以生产采用可靠流。数据报模式保留在代码里，供丢包低的线路使用。

## 代价与边界

- 依赖 UDP 443 在两端云防火墙放行（166 已放行，仅对阿里云）。若运营商对这条 UDP 加严，可以把 `carrier.protocol` 改回 `trojan` 并重新发布，回到 TCP 承载。
- 上传方向受阿里云 → 166 的 UDP 限速影响，实测约 316 KB/s，和 TCP 承载相当。
- 阿里云仍在 8047ffd 加 API 覆盖的运行时上，只替换了数据面相关的 7 个文件，见部署记录。

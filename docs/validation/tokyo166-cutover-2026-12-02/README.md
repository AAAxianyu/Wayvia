# 日本出口切换到东京 166

2026-12-02（UTC），生产阿里云入口的日本出口从 `206.119.182.131` 切到 `165.154.231.166`。设计见 [ADR 015](../../adr/015-shared-bandwidth-exit-166.md)。

## 166（出口）

- 安装分支 `166` 的 wheel（含出口软失败不停服、BBR/fq 整形）。
- 承载证书改为 Let's Encrypt 短期 IP 证书（`IP Address:165.154.231.166`，`shortlived` 配置）。ACME 账号沿用 206 上已有账号，未新注册。续期由 `wayvia-certificate-renew.timer`（每 4 小时）执行 certbot standalone http-01；ufw 永久放行 TCP 80，平时没有进程监听。部署钩子 `/usr/local/libexec/wayvia-renew-deploy` 与 206 相同，`/etc/wayvia-acme/deploy.json` 指向 166。
- 配置：`carrier.server_name: 165.154.231.166`；`shaping: {congestion_control: bbr, notsent_lowat: 131072}`；`vpn.tcp_queue_limit: 4096`、`vpn.socket_buffer: 4194304`。当前确认版本 `9d86e4927963…`，状态 ACTIVE。
- Codex 原先签的自签承载证书备份在 `/root/wayvia-exit-166-eUfIvNjV/carrier-tls.*.private-ca-20261202`。

## 阿里云（入口）

- 备份：`/root/wayvia-cutover-166-20261202/`（原 config、probes、ingress-plan、exit-status、`/etc/wayvia/secrets`、carrier-credential，以及热补丁前的 `server.py`、`transactions.py`、`probe_runtime.py`）。控制目录另留 `config-206.yaml`、`probes-206.json`、`ingress-plan-206.json`。
- 166 的材料以新引用名安装，没有覆盖 206 那套：`vpn-ca-166`、`vpn-client-166`、`vpn-tls-crypt-166`、`carrier-credential-166`。
- 已安装的 8047ffd 版本打了三处热补丁，与本分支同名改动一致：agent 回写忽略断管；验证窗口 60 秒；VPN 身份探针 8 秒、重试 1 次，并按 ADR 015 重新分类。
- 新单元 `wayvia-carrier-bbr-route.service`：`ip route replace 165.154.231.166/32 … congctl bbr`，只对去往 166 的 TCP 启用 BBR，全局拥塞控制仍为 cubic。
- 入口事务 `4ff48fb2…`（revision `cfcdac9e…`）已确认为 ACTIVE。前两次应用分别因旧版 agent 断管崩溃和 20 秒验证窗口不够而自动回滚，回滚后 206 线路一直正常。

## 实测

| 项目 | 结果 |
| --- | --- |
| 真实 JXY 订阅主线路（客户端在 206，经阿里云） | 出口 `165.154.231.166`，10 次中 8 次成功；新请求 1.5–7 秒 |
| Google（YouTube GL） | `SG` |
| AI Studio 首页 | 302 跳转登录，可访问 |
| 166 本机直连下载 | 同一小时内 38 KB/s 到 8 MB/s 波动 |
| 166 → 阿里云裸 TCP（BBR） | 约 1.3 MB/s |
| 隧道下载，单路（队列放大前 → 后） | 40–77 KB/s → 100–266 KB/s |
| 隧道下载，4 路并发 | 合计约 300 KB/s（206 原整形上限约 180 KB/s） |
| 隧道上传，单路 | 约 226 KB/s |
| 热补丁后阿里云自检 | 保持 ACTIVE；偶发出口超时只记为拥堵 |

## 回退

在阿里云执行：用 `config-206.yaml`、`probes-206.json` 重新 plan、apply、confirm（206 的密钥文件未改动）；如有必要，停止 `wayvia-carrier-bbr-route.service`。206 上的 Wayvia 仍在运行，可随时接回。

## 第二阶段：Hysteria2 承载

- 166：`wayvia-hy2.service`（UDP 443，只转发到 `127.0.0.1:443/tcp`，salamander 混淆，使用同一张 Let's Encrypt 证书），`wayvia-hy2-cert.path` 在续期后自动重启；ufw 只对 `8.136.0.78` 放行 UDP 443。
- 阿里云：`wayvia-hy2-shim.service`（127.0.0.1:4443 → Hysteria2）。Wayvia 的 `carrier.endpoint` 改为 `127.0.0.1:4443`（配置 `config-hy2.yaml`），两端 OpenVPN 都开 `tcp-queue-limit 4096`、`sndbuf/rcvbuf 4 MiB`。入口事务 `7422c292…`（revision `220ea19b…`）ACTIVE。
- 口令在管理员私有目录 `private/tokyo166-operator/hy2-*`。
- 一次应用曾在 60 秒验证窗口内超时，自动回滚到上一版，重试一次成功。
- 回退到 TCP 承载：在阿里云用 `config-166.yaml` 重新 plan、apply、confirm。
- 实测数据见 ADR 015 第二阶段一节。

## 第三阶段：Hysteria2 承载集成进 Wayvia（ADR 016）

- 先试了数据报模式（OpenVPN UDP，事务 `d9508dc6…`）。隧道能用，但下行丢包直接打到内层 TCP，单路经常卡住，随后改为可靠流模式。
- 现状（09:14 UTC 确认）：166 出口事务 `5e32c7d1…`（revision `ba8a8268…`），`exit.json` 为 Hysteria2 入站、TCP 转交 1194，OpenVPN `tcp-server`，`tcp-queue-limit 4096`；阿里云入口事务 `900cfd3e…`（revision `2300bbe2…`），承载为 sing-box（SOCKS `10.89.0.1:1080` → Hysteria2），OpenVPN `tcp-client`。切换中断约 2 分钟，验证 14 秒通过。
- 阿里云：`/opt/wayvia/.venv/.../wayvia/` 下替换了 `config/__init__.py`、`render/__init__.py`、`agent/{validation,models,probes,probe_runtime}.py`、`adapters/linux/__init__.py`，与分支 `166` 的对应改动一致；订阅客户端的覆盖部分没动。替换前的文件在 `/root/wayvia-cutover-166-20261202/pre-udp/files.tgz` 和 `pre-stream-files.tgz`。替换后重启了 agent、api、usage、legacy-selector；JXY 订阅与切换前逐项一致。
- 停用：阿里云的 `wayvia-hy2-shim.service`、`wayvia-carrier-bbr-route.service`，166 的 `wayvia-hy2.service`、`wayvia-hy2-cert.path`（承载证书续期后由原部署钩子重启 `wayvia-exit`，Hysteria2 一并重载）。
- 控制目录：阿里云 `config.yaml` 即 `config-stream.yaml`；`config-udp.yaml`（数据报模式）、`config-hy2.yaml`（外挂转发）、`config-166.yaml`（Trojan TCP）、`config-206.yaml` 都保留。
- 切换要点：先停 `wayvia-monitor.timer`，并等 `wayvia-monitor.service` 的 ActiveState 变为 inactive（`is-active` 会把运行中的 `activating` 当成未运行）；承载切换期间旧事务每轮都会触发重建，改动主机资源，导致 `BASELINE_CHANGED`。旧 VPN 客户端在重连时也要先停掉。

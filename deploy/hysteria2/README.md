# Hysteria2 承载转发（阿里云 ↔ 日本出口）

Wayvia 本身的承载不变（v2rayA Trojan → 日本 sing-box Trojan → OpenVPN TCP）。这里在两端各加一层 sing-box，把这条 TCP 承载放进 Hysteria2（QUIC/UDP）里传输。设计与实测见 [ADR 015](../../docs/adr/015-shared-bandwidth-exit-166.md)。

```
v2rayA ─TCP→ 127.0.0.1:4443（阿里云 wayvia-hy2-shim）
        ─Hysteria2/UDP 443→ 出口 wayvia-hy2 ─TCP→ 127.0.0.1:443（出口 Trojan）→ OpenVPN
```

- 出口：`server.json.example` 装到 `/etc/wayvia-hy2/server.json`（0600）；`wayvia-hy2.service` 运行它；`wayvia-hy2-cert.path` 在续期证书写入 `/etc/wayvia/secrets/carrier-tls.crt` 后重启服务。路由只允许转到 `127.0.0.1:443/tcp`，其他目的一律拒绝。主机防火墙和云防火墙只对入口 IP 放行 UDP 443。
- 入口：`client.json.example` 装到 `/etc/wayvia-hy2/client.json`（0600），由 `wayvia-hy2-shim.service`（DynamicUser，通过 LoadCredential 读取配置）运行。随后把 Wayvia 配置里的 `carrier.endpoint` 改成 `127.0.0.1:4443`，`carrier.server_name` 保持出口 IP；Trojan 的 TLS 仍然端到端校验出口证书。再按常规流程 plan、apply、confirm（阿里云要先停 `wayvia-monitor.timer`）。
- 口令 `HY2_PASSWORD`、混淆口令 `HY2_OBFS` 放在管理员私有目录，不进仓库。
- 拥塞控制默认 BBR（不设置 `up_mbps`/`down_mbps`）。设置后改为 Brutal 定速发送，实测快 10–20%，但不会因丢包退让，共享带宽被挤占时容易自己堵自己。
- 回退：把 `carrier.endpoint` 改回 `出口IP:443` 重新发布即可，TCP 承载始终保留。
- `wayvia-carrier-bbr-route.service` 只在走 TCP 承载时有用：让入口到出口的 TCP 使用 BBR。

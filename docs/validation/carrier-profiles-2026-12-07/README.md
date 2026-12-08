# 承载方案选择与告警邮件（软件实现）

2026-12-07（America/Los_Angeles）。分支 `main`。状态：**仓库已实现，四个门禁在开发机通过；隔离环境对比与生产部署都未进行。**

对应 [ADR 017](../../adr/017-carrier-profiles-and-paced-carrier.md)、[ADR 018](../../adr/018-alert-causes-and-email-delivery.md)，以及收束计划 `.scratch/ops-simplification/spec.md` 的 §2.3 与 S6。

## 实现

承载（ADR 017）：

- `carrier_profiles` + `carrier_profile`：一份配置里列出多个具名承载方案并指明生效的那个；校验要求生效的 `carrier`/`vpn`/`shaping` 与所指方案逐字段相同。`wayvia carrier list`、`wayvia carrier use NAME`（只重写配置，保留 0600，不碰其它键）。
- `carrier.up_mbps` / `carrier.down_mbps`：Hysteria2 定速（Brutal）。必须成对出现，只允许配 `hysteria2`；按入口方向声明，出口入站取互换值。不设则两端都不声明速率，仍是 BBR。
- `carrier.route_congestion_control: bbr`：只允许 TCP 承载。进入入口 manifest 的 `carrier_route`，由 agent 从密封 manifest 自行重新推导；新增事务动作 `wayvia_carrier_route`，排在承载服务重启之前，应用时解析网关/设备并 `ip route replace ... congctl bbr`，回滚时删除自己加的路由或还原前一条。端点必须是 IPv4。
- 删除 `deploy/hysteria2/`（8 个文件，含过渡用的 `wayvia-carrier-bbr-route.service`）；ADR 015 的引用改指 ADR 016/017。

告警（ADR 018）：

- 新增原因：`host_memory_pressure`；`official_signin_required` / `official_route_unavailable` / `official_status_stale` / `official_status_unreadable`；`subscription_expiring` / `subscription_expired` / `subscription_state_unreadable`。三组阈值默认关闭，不配即不判断。
- `wayvia provider fleet status --write-status PATH`：写 0600 JSON，只含线路名与状态。
- 新增 `smtp` 投递渠道：465 隐式 TLS 或 587 STARTTLS，校验服务器证书，明文 25 不使用；发信账号与授权码在 0600 私有文件里，配置里只有收件地址。沿用每次最多 8 条、按事件 id 去重、失败保留待重试、七天过期。

## 验证

| 门禁 | 结果 |
| --- | --- |
| `make check` | 退出 0；756 项测试通过（此前 694），3 条已有弃用警告；ruff 格式与静态检查、wheel/sdist 构建、CLI 帮助通过 |
| `make demo` | 退出 0；明确标记的模拟控制面演示 |
| `make test-configs` | 退出 0；11 项真实组件解析／加载 |
| `make test-lab` | 退出 0；aarch64 一次性 Linux 容器，含事务、恢复与单机网关路径 |

新增 62 项测试：

| 文件 | 项数 | 覆盖 |
| --- | --- | --- |
| `tests/unit/test_carrier_profiles.py` | 23 | 定速两端取值与互换、未定速时两端都不声明、成对与协议校验、入口 manifest 与计划中的路由动作、域名端点报错、方案列出与选择、配置不能声称未在运行的方案、`carrier use` 重写保留 0600 且不动其它键、适配器应用/回滚/恢复前一条路由 |
| `tests/contract/test_carrier_route_plan.py` | 3 | 已声明的路由动作通过 `validate_plan_topology`；未声明配置上的伪造路由被拒；目的地不符被拒 |
| `tests/integration/test_alert_host_and_email.py` | 33 | 三组新原因的阈值边界与证据过期、状态文件不可读的四种形态、已撤销订阅不计入；邮件投递的一次一封、去重、失败待重试、仍需显式授权、正文不含密码与连接目标、渠道与发信账号的拒绝条件 |
| `tests/unit/test_official_fleet.py`（新增 3 项） | 3 | `--write-status` 写出 0600 文件且只含线路名与状态；全部就绪时为 `ready`；不带该参数不写任何文件 |

命令退出码见 [commands.json](commands.json)。

环境：macOS arm64 开发机，Python 3.12.12，uv 0.9.7，pytest 8.4.2，Docker Engine 29.5.2 arm64。

## 未验证

- 定速（Brutal）模式没有在 166 当前线路上做过对比，只有 ADR 015 的单流旧数据；未上生产。
- 按路由 BBR 只在假执行器的单元测试里验证过应用与回滚，没有在真实内核上跑过 `ip route replace ... congctl bbr`。
- 承载方案切换没有在隔离环境或生产走过完整的 plan/apply/confirm。
- 邮件没有向任何真实地址发送过；测试用假 SMTP 客户端。生产启用还需要用户提供收件地址，并自己把发信账号与授权码写入服务器上的 0600 文件。
- 出口主机上每分钟探测入口的定时任务（S6 的另一半）尚未实现。
- 本轮没有修改开发机路由、全局防火墙、既有 VPN 或任何生产服务器。

# ADR 018：新增三类告警原因与邮件投递

日期：2026-12-07。状态：软件已实现并通过四个门禁；需要用户提供收件地址与发信账号后才能在生产启用。延续 ADR 010（设备历史与观测告警）与 `docs/usage-history-and-alerts.md` 的投递设计：只读已声明的私有证据，不新增常驻进程，投递仍需显式授权。

## 背景

现有告警只看双端滚动证据的采样、时钟与磁盘。运维实际被三件事绊住：主机内存吃紧（166 共享带宽机型内存小）、官方客户端重启后要重新登录、订阅即将到期。前两件都已经有私有证据可读，第三件在控制库里。同时投递渠道只有目录和 HTTPS，用户选定用邮件接收。

## 决定

- **新增原因，全部由阈值显式开启，不设默认值。**
  - `host_memory_pressure`：`min_memory_available_bytes` 或 `max_memory_pressure_avg60`（PSI `memory.some.avg60`）任一越界。只看新鲜样本；样本缺这个字段时记 `host_memory_unknown` 的不确定性，不当作健康。
  - `official_signin_required`、`official_route_unavailable`、`official_status_stale`、`official_status_unreadable`：读 `official_status_file`。该文件由 `wayvia provider fleet status --write-status` 单独写出（0600，只含线路名与状态，不含凭据、容器名或出口），默认超过 900 秒即视为陈旧。告警器自己不执行任何客户端操作。
  - `subscription_expiring`、`subscription_expired`、`subscription_state_unreadable`：`subscription_expiry_warning_days` 配合已声明的控制库，只读未撤销订阅的最早到期时间。已撤销的订阅不算到期。
- **新增 `smtp` 投递渠道。** 标准库经 465（隐式 TLS）或 587（STARTTLS）发信，校验服务器证书；明文 25 永不使用（云厂商常封，且没有传输保护）。发信服务器、账号与授权码放在渠道的 0600 私有文件里，配置里只有一个收件地址。沿用现有约定：每次最多 8 条、按事件 id 去重（`Message-ID` 与 `X-Wayvia-Event` 都用事件 id）、失败保留待下次重试、未投递满七天即过期。正文只含看守名、原因、时间窗、降级角色、证据年龄与采样覆盖率，不含订阅链接、密码、连接目标或远端响应。
- **从出口主机发信。** 阿里云默认封锁出站 25，且入口卡死时入口自己发不出去。

## 代价与边界

- 邮件依赖一个外部邮箱服务商；它不可用时告警只留在本地待投递队列里，`wayvia alerts list` 仍能看到。
- `--write-status` 要有一个定时任务去跑，否则文件会陈旧并报 `official_status_stale`；这是明确的"不知道"而不是"正常"。
- 到期判断取最早一条未撤销订阅，不区分是哪个用户；谁到期仍要查控制库。
- 测试只用合成私有库与假 SMTP 客户端，没有向任何地址发信。生产启用还需要用户提供收件地址，并自己把发信账号与授权码写入服务器上的 0600 文件。
- 软件门禁已过（`make check` 756 项、`make demo`、`make test-configs`、`make test-lab` 均退出 0）；生产未改动。

# 阿里云内存优化与部署验收

2026-11-24（美国太平洋时间）。用户要求优化入口服务器的内存占用。工作分支为 `codex/domestic-provider`，开发基线为 `b31dbed`。补丁于 08:05:03 UTC（00:05:03 PST）部署到 `8.136.0.78`，分别保留 `/opt/wayvia` 双机主版本和 `/opt/wayvia-provider` 多线路版本的代码差异。

## 实现

- 订阅使用 PyYAML 的事件接口逐项输出，仍由 SafeRepresenter/Resolver 处理标量标签和引号，避免将十几万条规则同时变成第二棵 YAML 节点树。HTTP 响应仍是完整字符串，未更改鉴权、缓存头和订阅限流。
- 域名规范化 LRU 从 131072 项限制到 4096 项。全部 117709 项规则仍加载和验证，未缩减国内规则。
- 只有数据库保存的发布正文与已加载模型序列化结果完全一致时才复用模型；继续比较 revision，历史发布仍独立解析。新增测试证明修改发布正文而保留旧 revision 会被拒绝。
- 流量统计先完成原有配置验证和数据库/agent 初始化，再释放完整 ControlService。五秒循环只保留数据库与 agent 客户端。新增实际 CLI 测试在第一次采样时检查配置对象已释放。

没有引入设备凭据或完整订阅缓存。未改动国内直连、VPN-over-proxy、保护流量断路策略及服务端承载秘密边界。

## 隔离内存测量

一次性 Linux aarch64 容器，Python 3.12.3、PyYAML 6.0.3（libyaml），限制 512 MiB、48 个进程、禁止网络和所有能力。相同脚本分别加载旧源码和新源码。完整配置 117709 项规则，合成 Mihomo 订阅 9207817 字节。

| 项目 | 优化前 | 优化后 |
| --- | ---: | ---: |
| 订阅路径峰值 RSS | 240.9 MiB | 104.3 MiB |
| 三次请求后常驻 PSS | 113.4 MiB | 68.1 MiB |
| 统计循环第一次采样 PSS | 78.3 MiB | 36.3 MiB |

订阅通过真实 ControlService 的 issue/fetch 路径生成。旧、新输出解析成对象并规范化合成设备密码后，SHA-256 均为 `3212266740d2fd64cbe3bc873b406a309953745e8cf2b7d546e6bf3d302cf431`。解析输出的语义校验另起进程，其内存不能计入订阅生成峰值。

实验镜像没有可选 Typer 包，统计测量抽取源码中未改写的 `usage_collect` 函数体执行；完整 Typer CLI 另由回归测试覆盖。测量期间开发机还运行其他隔离验收，时间样本不作为 CPU 性能结论。原始阶段样本见 [isolated-memory.json](isolated-memory.json)，可重跑脚本见 [benchmark.py](benchmark.py)。复测时分别设置 `PYTHONPATH` 指向 `git archive b31dbed src` 解出的旧源码和当前 `src`，使用 `wayvia-lab:locked` 镜像、`--network none --cap-drop ALL --memory 512m --memory-swap 512m --pids-limit 48`、`WAYVIA_DISPOSABLE=yes`，入口为 `/opt/wayvia-lab-python/bin/python`。

## 工程验证

`make check` 657 项测试、格式/lint、构建和 CLI 帮助通过，保留三条已有依赖弃用警告。`make demo`、`make test-configs` 11 项真实配置检查及完整 `make test-lab` 均退出 0。完整实验覆盖 Linux 网络命名空间、TUN、故障断路、systemd 恢复、23 项安装/升级/回滚事务和单机网关路径。见 [gates.json](gates.json) 及 [gates/transaction-result.json](gates/transaction-result.json)。

最初未提升权限的定向测试在创建本地回环 socket 时受沙箱限制；获得所需工具权限后的完整检查通过。实验环境存在且运行成功，无将环境缺失标记为通过的情况。

## 生产部署和内存

先校验十个目标文件摘要并创建 root-only 备份，再替换五个模块在两个安装目录的对应文件。只依次重启 `wayvia-provider`、`wayvia-provider-subscriptions`、`wayvia-api`、`wayvia-usage`；任何应用或启动失败会恢复原文件。未重启主机、官方客户端、原自有入口/承载/VPN，也未修改 kdump 的 256 MiB 保留、swap、路由、防火墙和日本服务器。

每侧都顺序下载同样五份已有订阅后采样：

| 线上项目 | 部署前 | 部署后 |
| --- | ---: | ---: |
| MemAvailable | 371.5 MiB | 550.2 MiB |
| 主版本 API PSS | 187.7 MiB | 98.0 MiB |
| 多线路订阅 API PSS | 134.3 MiB | 92.1 MiB |
| 流量统计 PSS | 82.4 MiB | 42.8 MiB |
| 网关及其 Mihomo PSS | 105.6 MiB | 133.9 MiB |
| 全部 Wayvia 服务 PSS | 673.7 MiB | 534.4 MiB |

三个主要 Python 服务合计减少约 171.5 MiB。网关内核重启后的堆占用较高，其增长也包含在上表与总计中。服务的运行历史和实时流量不同，线上采样不能替代受控基准，也不保证后续无内存压力。此次样本中相关服务 cgroup 的 `oom`/`oom_kill` 均为 0；不据此推翻之前故障的内存压力诊断。

详见 [production-memory.json](production-memory.json)、[deployment.json](deployment.json)、[manifest.json](manifest.json)。备份保存在服务器 `/root/wayvia-memory-20261124/backup`，按同目录 manifest 顺序保存为 `0`–`9`；回退时将其恢复到对应 destination 并重启上述四个服务。最终线上文件摘要与 manifest 一致，统计状态为 `ok`、最近观测距检查 2.92 秒，monitor timer 运行正常：[final-health.json](final-health.json)。

## 订阅与实际出口验收

两套数据库共 7+2 条订阅的设备归属、token 摘要、格式、有效期和撤销标记，以及设备状态/凭据版本、配置、发布记录和秘密文件整体摘要均未变化：[state-preserved.json](state-preserved.json)。五个已有 Mihomo HTTPS 链接仍为 HTTP 200；逐份解析对象的完整摘要在部署前后相等，每份均为 77 个独立节点和 117713 条规则，GLOBAL 继续只引用 Wayvia：[subscriptions.json](subscriptions.json)。用户无需重导或更换订阅链接。

云外一次性 Linux 客户端重新下载原 LTY 电脑订阅，Mihomo 1.19.32 实际开启 TUN 和 global，使用无显式代理的 HTTPS 新连接检查出口；每次确认选中名称、出口 IPv4 和 TUN 字节增量：

| 选择 | 实测出口 |
| --- | --- |
| Wayvia 主线路 | 206.119.182.131 |
| 一云梯日本 01 | 154.64.226.176 |
| 一云梯新加坡 01 | 103.54.154.11 |
| 一云梯香港 01 | 155.117.84.11 |
| 一云梯美国 03 | 209.137.178.243 |
| 一云梯土耳其 02 | 2.59.181.36 |

六次均与该节点的登记出口相等：[tun.json](tun.json)。此次不是 77 条全部重新测试，也没有改动或重新测试 LTY 实体电脑和手机。此前完整线路及 Windows 23 条验收记录仍在[上一轮记录](../official-catalog-2026-11-23/README.md)。两个固定官方客户端和两个按需槽位保持，74 个按需选项不等于同时容纳 74 个活动出口。长期稳定性、校园网络现场和网站账户地区判断未作新增验收。

# 阿里云入口失联与普通重启排查

2026-11-23，America/Los_Angeles。主机日志原为 UTC+8，下表统一换算为美国太平洋时间。排查范围为已授权杭州入口的现有日志、sysstat 历史和阿里云控制台。

现有证据表明故障期间存在内存压力及系统盘性能饱和，最符合内存回收伴随磁盘 I/O 拥堵、整机严重卡顿的情况。批量上线和验证时并发运行的官方客户端增加，是主要诱因假设。缺少故障峰值的进程级采样，无法锁定单一进程，也未取得 OOM 杀进程记录。

## 时间与证据

| 太平洋时间 | 观测 | 来源 |
| --- | --- | --- |
| 19:10 | MemAvailable 532440 KiB，约 520 MiB；任务数 344 | `/var/log/sysstat/sa24` |
| 19:20 | MemAvailable 272688 KiB，约 266 MiB；任务数 454；CPU 平均空闲 84.56% | 同上，10 分钟采样 |
| 19:26:52 | `Under memory pressure, flushing caches.` | `/var/log/syslog`，systemd-journald |
| 19:27:47 | Wayvia 主线路最后一轮完整健康检查仍为 ACTIVE | `/var/log/syslog` |
| 19:28:00 | 下一轮健康检查开始，持久日志中随后没有完整结果 | `/var/log/syslog` |
| 19:30:21 | 内存压力消息重复两次 | `/var/log/syslog` |
| 19:32:42 至 21:35:52 | `SysDiskBPS` 共 3 次，实例存储吞吐达到规格上限 | ECS 监控 → 状态与报警 |
| 20:11:14、20:15:01、20:41:58 | `blk_mq_run_work_fn hogged CPU for >10000us`，重复次数递增 | `/var/log/syslog`，内核块设备工作队列 |
| 20:16:39 至 22:08:08 | `SysDiskIOPS` 共 2 次，实例存储 IOPS 达到规格上限 | ECS 监控 → 状态与报警 |
| 22:02:35 | 用户的 `RebootInstances` 成功受理，`ForceReboot=false`，返回 `Running` → `Stopping`、Code 200 | ECS 操作记录 |
| 22:11:48 | 新启动的第一条 journal 记录 | `journalctl --list-boots` |
| 22:11:54 | sysstat 记录 LINUX RESTART | `/var/log/sysstat/sa24` |

重启请求至新启动首条记录相隔 9 分 13 秒。期间磁盘性能报警仍有发生，符合受影响操作系统迟迟未完成普通关机的现象。没有完整关机末尾日志，无法进一步确认等待的服务或云平台内部超时处理。

## 判断范围

实例配置为 2 vCPU、2 GiB，Linux MemTotal 约 1613 MiB，swap 为 0。19:20 后 sysstat 常规采样中断，故障窗口的瞬时 CPU、内存和各进程 I/O 峰值缺失。磁盘剩余约 23 GiB、已用 39%。控制台的计划内和非预期运维事件页均无数据，当前系统与实例可达性检查均通过。

故障前同时运行两个固定官方客户端和五个按需客户端。恢复时已将按需客户端降至两个，全部 74 个按需节点仍可选择。恢复后约 22:53 采样 MemAvailable 为 401 MiB。

本次点击控制台“排查建议”后，平台自动启动 `ACS-ECS-SysInfoGatherer` 临时采集。主机保存约 2016 MiB 的 journal，采集期间 `journalctl` 大量读取，同时出现其他进程重新读入文件页。现场两次 1 秒采样 I/O wait 为 88% 和 85%。准备终止这一附带任务时，它已自行完成。随后确认 collector 和 journalctl 均已退出，最后一次采样 I/O wait 回落到 1%，CPU idle 97%，无阻塞任务，MemAvailable 393 MiB，五项 Wayvia 核心服务均 active。这证明当前小规格实例的缓存和磁盘余量仍有限，但这次采样发生于恢复后的排查期间。

完整 journal 条件扫描在限定时间内未完成，因此上述具体故障消息采用保留下来的 syslog。没有按缺失日志推定某个进程遭到 OOM，也没有以无平台事件推定云基础设施绝对正常。现有证据支持资源压力这一主要判断，具体触发进程仍未确定。

本次完成故障排查和记录补充，控制台附带诊断任务已结束。软件、配置及隔离实验沿用恢复提交 `c160b7d` 的四项门禁结果，逐线 IPv4 验收见 [Linux 与 Windows 实测](reboot-tun.json)。

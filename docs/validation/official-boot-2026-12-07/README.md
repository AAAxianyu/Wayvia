# 官方客户端开机自愈

2026-12-07（America/Los_Angeles）。分支 `codex/domestic-provider`。状态：**仓库已实现，软件和隔离 systemd 已验证；生产未部署、未迁移。**

## 起因

2026-12-08 (CST)，阿里云入口因内存耗尽而卡死，在控制台重启。Wayvia 主链路开机后自检通过，但日本 01、新加坡 01 和两个按需槽位都没有恢复：

- 4 个官方客户端容器的重启策略是 `no`，开机不会自动启动。
- `/etc/systemd/system/wayvia-upstream-jp/sg.service` 把 `NetworkNamespacePath` 写死为旧容器路径（例如 `/run/docker/netns/f243296c0851`），容器重建后路径失效。
- 固定适配器监听容器在默认 bridge 上的地址，本地线路文件也写着这个地址。这个地址取决于容器的启动顺序，重启后可能变化。
- 恢复依赖服务器 `/root` 和 `/opt/wayvia-provider/releases` 下未入库的脚本（`signin-fixed.py`、`reattach.py`）以及仓库的 `official-slot.sh`、`login-official-slots.py`。凭据要输入两次。

只读核对 2026-12-08 生产单元和脚本后，形成上述结论，没有修改服务器。

## 实现

- `wayvia.provider.fleet`：
  - `boot`：不需要凭据，可重复运行。
  - `signin`：账号密码只问一次，用于全部客户端。登录后选中节点，并核对出口 IPv4。
  - `status`：只读，返回值 0 表示就绪，3 表示需要登录，1 表示有故障。
  - `migrate`：一次性迁移，带备份和回滚。
- 固定客户端改用专用 docker 网络和清单登记的固定地址，开机后不再改写任何密钥文件。适配器单元改为 `wayvia-official-upstream@.service` 模板，命名空间由 `/run` 下的 drop-in 提供。命名空间路径必须在 docker 的 netns 目录下。
- `wayvia-official.service`：在 docker 之后、route-pool 之前运行的开机一次性服务。
- 失败关闭：开机服务不登录，登录前官方线路的连接全部失败。缺少 drop-in 时单元不启动。出口与登记不符、节点选不中时，停止对应适配器。运行中且位置不符的固定客户端，只有加 `--recreate` 才会被替换。
- `official.py` 中的 operator 调用抽成 `operate()`，供固定客户端和按需槽位共用，行为不变。

## 验证

| 项目 | 结果 |
| --- | --- |
| `make check` | 670 通过，3 条已有弃用警告；ruff、build、CLI 帮助通过 |
| 新增单元测试 `tests/unit/test_official_fleet.py` | 11 项：开机不登录、只在命名空间变化时重启、拒绝替换运行中的客户端、单项失败不影响其余项、拒绝 docker 目录外的命名空间、只问一次凭据、出口不符时关闭线路、status 无副作用、migrate 回滚和幂等、需 root |
| `make demo` | 通过（模拟） |
| `make test-configs` | 11 项真实配置通过 |
| `make test-lab` | 通过（aarch64 隔离环境，含事务、恢复和单机网关路径） |
| 隔离 systemd 探针 | 见下 |

隔离 systemd 探针使用 `wayvia-lab-systemd:locked`（systemd 255.4-1ubuntu8.17）一次性容器，参数为 `--network none`、`--cgroupns private`，脚本 [systemd-probe.sh](systemd-probe.sh)。结果 [systemd-probe.json](systemd-probe.json)：模板实例在没有 drop-in 时，条件不满足、未执行；在 `/run` 写入 drop-in 后，进程运行在指定命名空间，与宿主命名空间不同。

环境：macOS arm64 开发机，Python 3.12.12，uv 0.9.7，pytest 8.4.2，Docker Engine 29.5.2 arm64。

## 未验证

- 未用真实官方镜像和 docker 执行 `boot`/`signin`，Docker 交互只有模拟测试覆盖。
- 未在生产部署、未迁移，也未做整机重启演练。迁移步骤见 [国内单机版文档](../../domestic-provider.md#从手工恢复迁移一次性)。迁移会断开固定线路，迁移后需要重新登录一次。
- 每次重启后仍需执行 `signin`，因为凭据设计上只保存在内存。

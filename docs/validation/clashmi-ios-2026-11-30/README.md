# Clash Mi 在 iPhone 上的轻量订阅

iPhone 的 Clash Mi 默认在 User-Agent 中发送 `ClashMi/… platform/ios`。在部署了此适配的服务上，用户刷新已有的有效 Mihomo 订阅即可下载轻量配置。如果客户端自定义了 User-Agent，保留原链接并添加查询参数 `client=clashmi` 也可以选择该格式。两种请求都经过相同的设备、令牌、有效期和撤销检查。[Clash Mi 的客户端实现](https://github.com/KaringX/clashmi/blob/main/lib/app/utils/http_utils.dart) · [Clash Mi 的 iOS 启动排查说明](https://clashmi.app/guide/faq)

## 部署到订阅服务

1. 在仓库的 Python 环境中，用锁定的 Linux Mihomo 1.19.32 执行 `python scripts/build_mobile_rules.py /path/to/staging --mihomo /path/to/mihomo`。输出为两个以输入内容摘要命名的 MRS 文件。程序只读取仓库固定的公开 APNIC 地址库和国内域名库。
2. 将生成的两个文件放在订阅站点的独立 HTTPS 静态目录，例如 `https://入口主机:9443/wayvia-rules/`。先从客户端网络验证两个文件均可下载、内容摘要与构建产物一致。使用同一个可直连的入口可避免首次启动依赖代理。静态目录仅包含公开规则，没有订阅令牌、设备凭据和私有校园规则。
3. 将新版本的渲染和订阅处理代码部署到提供该订阅的 API，在该服务设置 `WAYVIA_MRS_BASE_URL` 为上述 HTTPS 目录并重新加载服务。双机版和多线路版使用独立 API 时分别配置。资源地址来自管理员配置；客户端下载订阅时传入的 Host 不参与拼接。停用此变量后，下次刷新将恢复完整配置。更新规则版本时保留旧摘要文件，以便此前已导入的配置读取。
4. 在 iPhone 上更新原订阅，选择该配置并点连接。首次弹出添加 VPN 配置提示时点允许。验收包括在空缓存下连接、切换 Wi-Fi 与蜂窝、重开 Clash Mi，以及检查国内和受保护目标的实际出口。

例如，将两个 MRS 文件发布至仅存放公开产物的 `/srv/wayvia-public-rules/`，在原订阅 HTTPS 虚拟主机添加下列静态位置。此目录与私人订阅下载限流独立，两次并发的首次规则下载不消耗订阅刷新额度。

```nginx
location ^~ /wayvia-rules/ {
    alias /srv/wayvia-public-rules/;
    autoindex off;
    default_type application/octet-stream;
    add_header Cache-Control "public, max-age=31536000, immutable";
    limit_except GET { deny all; }
}
```

规则表按原位置替换为 RULE-SET。默认代理、已固定的代理域名、校园规则、DNS 例外、IPv6/UDP 保护以及设备的节点选择顺序沿用原配置。摘要不同的自定义库继续以内联形式输出。首次使用轻量配置时需能下载两个文件；将下载失败、缺少规则的状态判定为未通过验收。规则域名命中使用同一份 MRS 供路由和 DNS 查询。

## 仓库与隔离验证

通过订阅 API 的回归覆盖原令牌、名称、iOS 自动识别、显式选择、Android 获取完整配置、撤销后拒绝下载以及自定义和优先匹配规则。隔离冷启动使用 77 个合成节点，在无外网的 Linux 容器内从空缓存通过本地 HTTPS 下载 MRS，验证 TLS 和核心报告的载入数量。随后停止 HTTPS 服务，重启核心并检查磁盘缓存。在另一空目录重新启用 Linux TUN，确认内核创建了实际 TUN 设备并再次下载和加载两份规则。

| Mihomo 1.19.32 场景 | YAML 字节 | 启动峰值 RSS | 规则加载 |
|---|---:|---:|---|
| 原格式 | 9,226,968 | 254 MiB | 内联 |
| 轻量格式，空缓存 | 21,815 | 47 MiB | 110,185 个域名，7,511 条 IP 前缀 |
| 轻量格式，Linux TUN 空缓存 | 21,835 | 48 MiB | 观测到 TUN 设备及两个完整规则集 |
| 轻量格式，仅缓存 | 21,815 | 44 MiB | 数量与冷启动相同 |

原始数值见 [startup.json](startup.json)。复现时在 `wayvia-lab:locked` 的一次性 Linux 容器中禁外网，授予容器 `NET_ADMIN` 和 `/dev/net/tun`，在容器内建立 dummy 默认出口，将本仓库 `src` 加入 `PYTHONPATH`，先运行构建工具将规则输出到 `/out/rules`，再设置 `WAYVIA_DISPOSABLE=yes` 并用实验 Python 执行 [startup.py](startup.py)。iOS 网络扩展的内存由设备系统统计，实体 iPhone 的启动和持续连接另行验收。

部署时重新运行 `make check`，659 项测试全部通过，包含自定义规则优先级回归，构建和 CLI 检查也通过。`make demo`、`make test-configs` 和 `make test-lab` 均退出 0。结果见 [validation.json](validation.json)。

## 阿里云部署与原订阅验收

2026-11-30 在入口的双机订阅 API 和多线路订阅 API 分别应用补丁，保留两个线上版本各自的功能。先在订阅站点的独立 HTTPS 目录发布两份 MRS 并从公网校验 SHA-256，再依次重启两套订阅 API 并检查就绪状态。服务器上的原版本和 Nginx 配置保存在仅 root 可访问的 `/root/wayvia-ios-ios-release-lXIwIUHL/originals`。同级的 `deploy.py` 支持分别执行 `rollback-dual` 和 `rollback-multi`，将对应服务恢复到部署前的版本。回退后应保留已发布的静态规则，以供客户端缓存的轻量订阅读取。

使用全部 5 条原有效链接下载配置。两条手机链接各用华为 Android 和 iOS Clash Mi 的请求标识刷新，三条电脑链接用 Clash Verge 的标识刷新。对照对象为同一链接在部署前实际返回的配置。

| 客户端请求 | 线上返回 | 对照结果 |
|---|---|---|
| iPhone Clash Mi，两条手机链接 | 29,685 和 29,718 字节，各含 77 个节点 | 节点、凭据、分组、订阅名称和更新周期与原配置相同。空缓存启动后均下载并验证两份 MRS，载入 110,185 条域名规则和 7,511 条 IP 前缀 |
| 华为 Android，两条手机链接 | 9,234,812 和 9,234,845 字节 | 两份 YAML 与各自部署前的版本逐字节一致 |
| Clash Verge，三条电脑链接 | 每份 9,234,812 或 9,234,845 字节 | 三份 YAML 与各自部署前的版本逐字节一致 |

随后在云外为每份配置单独启动一个空缓存的 Linux 容器。Mihomo 1.19.32 直接读取下载的配置，开启真实 TUN。对 7 份配置各用规则和全局模式向公网发送 HTTPS 请求，共 14 次成功，每次均观察到 TUN 收发字节增加，外部看到的地址均为主线路登记出口 `206.119.182.131`。覆盖范围为主线路及客户端配置，实体手机和电脑的操作系统授权、应用界面与 Wi-Fi/蜂窝切换仍须在对应设备确认。

部署前后对比了两套库的设备状态、凭据版本、订阅令牌摘要和撤销状态，8 条设备记录、10 条订阅记录及两份服务端配置的摘要均一致。6 个数据面服务的 PID 均一致。逐项结果见 [deployment.json](deployment.json)。

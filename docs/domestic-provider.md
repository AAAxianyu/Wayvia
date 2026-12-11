# 国内单机版

运营者维护一台国内 Linux 服务器，手机、电脑使用 Wayvia 签发的设备订阅。终端负责校内及国内直连，受保护请求经过国内入口，再由终端选定的上游访问网站。服务器只导入管理员点名并已验证的节点。手机和电脑更新订阅时只访问国内入口。

`codex/domestic-provider` 从 `main@610b159` 分出。此分支的 `wayvia init` 默认创建单机配置。`main` 的设计与部署文档描述运营者自管阿里云、日本两端的版本。已有双机配置可以用原路径加载，双机安装器显式使用 `init --self-hosted`。

## 准备国内服务器

以下步骤用于一台新 Linux 主机。需要系统 Python 3.12、uv 0.9.7、curl、系统受信任 CA、可公网访问的入口 TLS 证书及 HTTPS 订阅域名。上游服务商需要允许服务器中转，提供 Clash/Mihomo YAML 订阅并支持从这台主机连接指定节点。选定节点的出口 IPv4 应已知且相对稳定。

如果在已有双机版的国内主机上并行试用，请给单机版选择空闲的接入端口和独立的订阅 HTTPS 虚拟主机。单机服务使用自己的账户和状态目录。

将本分支检出到 `/opt/wayvia-provider`。在该目录执行安装命令。示例使用 x86_64，Linux ARM64 使用 `--arch arm64`。仓库锁文件提供两种架构的官方核心归档及 SHA-256。

```sh
uv sync --locked --no-dev --python /usr/bin/python3.12
python3 scripts/fetch_components.py --arch amd64 --only mihomo --output .cache/provider-bin
sudo install -m 0755 .cache/provider-bin/mihomo /usr/local/bin/mihomo
sudo useradd --system --user-group --home-dir /var/lib/wayvia-provider --shell /usr/sbin/nologin wayvia-provider
sudo install -d -m 0700 -o wayvia-provider -g wayvia-provider /var/lib/wayvia-provider
```

下文的 `wv` 是在同一服务身份和数据目录调用 CLI 的 shell 函数。在仓库根目录初始化。

```sh
wv() { sudo -u wayvia-provider /opt/wayvia-provider/.venv/bin/wayvia --data-dir /var/lib/wayvia-provider "$@"; }
wv init
```

编辑 `/var/lib/wayvia-provider/config.yaml`，保留初始化生成的国内规则和 DNS 配置，按实际情况填写校内域名、网段及解析器。下面是需要替换的示例字段。

```yaml
entry:
  endpoint: entry.example.org:8443
  protocol: trojan
  tls_certificate_ref: entry-tls
  server_name: entry.example.org
  listen: 0.0.0.0
provider:
  subscription_ref: provider-url
  node: Japan 01
  probe_url: https://echo.example.org/ip
  expected_exit_ip: 203.0.113.10
  refresh_seconds: 3600
  client_mtu: 1400
```

`node` 按完整名称选择，重名或找不到会报错。`probe_url` 使用可信 HTTPS 回显服务，响应为 HTTP 200、纯文本客户端 IPv4。建议入口使用高于 1023 的 TCP 端口，随附 unit 以无特权账户运行。入口域名或 IP 应与证书匹配。将 TLS 全链与私钥复制到对应位置，订阅 URL 从权限受限的文件导入。

```sh
sudo install -m 0600 -o wayvia-provider -g wayvia-provider /secure/fullchain.pem /var/lib/wayvia-provider/secrets/entry-tls.crt
sudo install -m 0600 -o wayvia-provider -g wayvia-provider /secure/privkey.pem /var/lib/wayvia-provider/secrets/entry-tls.key
sudo install -m 0600 -o wayvia-provider -g wayvia-provider /secure/provider-url.txt /var/lib/wayvia-provider/secrets/provider-url
wv validate /var/lib/wayvia-provider/config.yaml
sudo install -m 0644 deploy/provider/wayvia-provider*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now wayvia-provider.service wayvia-provider-subscriptions.service
wv doctor
```

在已经终止 TLS 的 Nginx 虚拟主机中，把以下位置交给仅监听本机的订阅服务。公网接入端口和 HTTPS 端口应可从终端访问。

```nginx
location ^~ /subscriptions/ {
    access_log off;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_pass http://127.0.0.1:8788;
}
```

## 签发、选节点和恢复

### 在一份订阅中同时提供 Wayvia 和服务商节点

主线路可以使用现有 Wayvia 日本线。在双机版中注册一个专供新网关使用的设备，将其 Mihomo 导出配置中 `proxies` 的单个 Trojan 节点保存为紧凑 JSON，形如 `{"proxies":[…]}`。将该文件按上述密钥权限放入新网关的 `secrets/legacy-node`。该节点连接原有入口端口。新网关监听另一个端口，两端可以在同一台阿里云主机上。将商业服务商的 HTTPS Clash 订阅另存为 `secrets/provider-url`。

在新网关的配置中按下面的结构命名线路。应将示例中的订阅节点名称和出口 IP 换成真实值。

```yaml
provider:
  subscription_ref: legacy-node
  node: Wayvia · 主线路
  expected_exit_ip: 203.0.113.10
  probe_url: https://echo.example.org/ip
  routes:
    - id: jp-tokyo
      label: 上游商东京
      subscription_ref: provider-url
      node: Japan Tokyo 01
      expected_exit_ip: 203.0.113.20
    - id: sg
      label: 上游商新加坡
      subscription_ref: provider-url
      node: Singapore 01
      expected_exit_ip: 203.0.113.30
```

只使用商业订阅时，可以将其中一条设为主线路，其他线路省略 `subscription_ref` 即可共用主订阅。每次刷新只读取每个引用一次。同一入口支持主线路和最多 31 条附加线路。新配置或凭据切换时，网关对每条线路分别通过 Trojan 入口核对出口 IP。任何候选线路失败都会保留上次验证的整组配置。设备撤销或轮换会同时更新该设备的所有线路。

Mihomo 订阅默认启用 TUN 和规则模式。在手机或电脑的 `Wayvia` 策略组点选一条线路，国内、校内流量继续按规则直连。多线路订阅将 `GLOBAL` 固定指向 `Wayvia`。切换到全局模式后，国内外网站都使用当前节点；在 `Wayvia` 中换线，后续新连接随之切换。直连模式使用终端自身网络。TUN 接管需客户端获得系统 VPN 权限。一个设备的选择不会切换其他设备的出口。

### 复用现有 HTTPS 端口

已有 HTTPS 站点可以同时承载订阅和 Trojan WebSocket。将 `entry.endpoint` 指向公网证书覆盖的站点和端口，将 `entry.listen` 设为 `127.0.0.1`。在 `provider.websocket` 中填写 `path`、`listen_port`、`probe_port`。两个本机端口必须不同。前者用于反向代理转发，后者保留给内部 TLS 探测。内部证书的 SAN 需匹配 `entry.server_name`。手机与电脑验证 Nginx 提供的公网 TLS 证书。

```nginx
location = /wayvia-provider-connect {
    proxy_pass http://127.0.0.1:28845;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host $host;
    proxy_read_timeout 1h;
    proxy_buffering off;
}
```

对应示例为 `websocket: {path: /wayvia-provider-connect, listen_port: 28845, probe_port: 28844}`。两套订阅服务共用站点时，使用不同的 URL 前缀，将新前缀转发到单机服务的 `/subscriptions/` 路径。公网验收要通过实际下发的订阅访问回显站并观察每条线路的出口。

### 签发设备订阅

```sh
wv config publish
wv device add phone --platform android
wv device add laptop --platform desktop
wv subscription issue DEVICE_ID --format mihomo --base-url https://entry.example.org
```

将各设备自己的私有 URL 导入客户端并启用规则模式和系统 TUN 权限。也支持 `--format sing-box`，将返回的设备路径拼在国内 HTTPS 站点之后。客户端订阅包含入口、设备凭据、路由与 DNS。服务商 URL、节点地址与认证信息保存在服务器私有目录。

- 刷新当前配置可运行 `wv provider refresh`。服务每隔 `refresh_seconds` 自动刷新。订阅需要直接返回含 `proxies` 数组的 YAML，支持 identity/gzip，压缩前后均限制为 2 MiB。按 HTTPS 校验证书，遇重定向返回错误。可选节点为 AEAD Shadowsocks、Trojan TLS、TLS VLESS 或 TLS VMess，接受代码列出的 TCP、WS 和 gRPC 字段。URI/base64 列表、插件字段及跳过证书校验的节点会被拒绝。
- 新节点先在临时本地入口验证真实出口，再切换正式入口。下载或候选探测失败保留原节点。节点离线时，受保护流量会失败，国内直连继续。凭据或核心切换会关闭现有代理会话。模板默认阻断受保护 UDP；要启用，需将 `policy.udp` 改为 `allow` 且节点声明 `udp: true`。受保护 IPv6 按项目策略阻断。
- 要换地区，编辑 `provider.node`、`expected_exit_ip`，重启两个单机服务，执行 `wv doctor` 和 `wv config publish`。正式订阅链接和设备身份可以沿用。修改配置前保留旧文件；新配置不能确认时可恢复旧文件并重启。更新入口 TLS 证书后也需重启网关，使核心读取新证书。
- `wv device revoke DEVICE_ID` 撤销入口凭据，`wv subscription revoke SUBSCRIPTION_ID` 撤销下载链接。网关重启时从数据库读取最新设备状态，私有节点缓存只保存出站。凭据同步失败会停止入口，纠正原因后执行 `wv device reconcile`。运行状态用 `wv status`；`wv doctor` 和发布都通过真实入口发起校验。原 sing-box 设备用量采集器仅用于双机版。

## 验收范围

校园网络上，客户端被接管的代理连接以国内服务器为对端。连接地址、端口、流量大小和时序仍然可见，国内与校内直连按原路径可见。未接管的应用、系统退出客户端后的行为、校方流量分类与实际服务商可达性需要各自验证。

一次性 Linux 网络实验及实际部署状态见[验证记录](validation/domestic-provider/README.md)。

## 已有双机版 Mihomo 订阅接入同一网关

同一台国内主机同时运行双机版和多线路网关时，可以为指定旧设备追加线路。旧 API 继续验证原 token、订阅期限、撤销和设备状态。主线路继续通过原 Trojan 端口接入，保留 UDP 设置。新增节点连接同一主机的 WebSocket 端口，使用网关已注册的线路 ID。订阅配置会为这个入口地址和端口增加精确的直连规则，方便开着 TUN 刷新。

两个服务环境均需安装含此功能的版本。若旧 API 固定在历史版本，可在其 Mihomo 渲染完成、序列化前调用 `wayvia.legacy_selector.extend_profile(rendered, device["id"], password)`，并安装同版本的 `legacy_selector.py`。旧 API 的 systemd 环境变量 `WAYVIA_LEGACY_SELECTOR` 指向管理员维护的 JSON 文件。示例中的设备 ID 来自旧控制库，端口、路径、线路 ID 和显示名与多线路网关的已发布配置一致。

```json
{
  "devices": ["<旧设备 ID>"],
  "port": 9443,
  "path": "/wayvia-provider-connect",
  "routes": {"jp": "上游商日本 01", "sg": "上游商新加坡 01"}
}
```

将文件安装到 `/etc/wayvia-legacy-selector.json`，由 root 管理。安装 `deploy/provider/wayvia-legacy-selector.socket` 和同名 `.service`，在 `wayvia-provider.service` 的环境中设置 `WAYVIA_LEGACY_USERS_SOCKET=/run/wayvia-legacy-selector.sock`。重载 systemd、启用并启动 socket，重启多线路网关并确认线路可用后，再重启旧 API 发布。旧服务升级时保留渲染调用和服务环境变量。

凭据服务以原 API 的用户身份只读查询设备，向仅供本机网关使用的 Unix socket 返回已选线路的派生口令。设备轮换或撤销后，网关在下一轮凭据检查时替换或移除该设备的线路。凭据服务连接失败时，网关移除旧设备的附加线路授权。原订阅撤销仍由旧 API 在每次下载时判定。

### 通过上游商官方客户端选择全部线路

旧版固定客户端各自承载日本 01 和新加坡 01。新增线路共用一个仅监听回环的 SOCKS5 服务。网关用各线路独立的本机凭据连接服务，再由服务向官方客户端发起连接。每个活跃客户端在同一时间只承载一个选中的出口，同一出口可以复用。首次选线时核对官方 GLOBAL 选项，并在该客户端内发起受信任的 HTTPS 出口探测。选项不匹配、出口 IPv4 变化、登录失效均会阻断该连接。所有客户端均忙时，新的不同选线最多等候 12 秒。

服务配置位于网关服务用户私有的 `secrets/official-route-pool.json`。其中 `slots` 为当前分配的客户端编号，`socket_dir` 指向系统的 Unix socket 目录，`routes` 按线路 ID 保存官方节点名、预期出口 IPv4 和本机独立随机口令。`probe_url` 可以按线路指定。Wayvia 对应的 `provider.routes` 条目使用相同的 ID、固定的 `expected_exit_ip` 和 `on_demand: true`。仅本地私有的 proxies 配置可以引用带认证的回环 SOCKS5 适配器。面向终端的旧版订阅仍从原设备口令派生各线路凭据。

可在同一私有配置中设置 `alternate_probe_url`，指向第二个受信任的 HTTPS IPv4 回显服务。首选回显连接失败、超时或返回 HTTP 错误时，网关才尝试另一回显。如果线路的首选已经是备用地址，则改用全局 `probe_url`。无论使用哪一处回显，返回的 IPv4 都必须与该线路的登记出口一致。证书校验失败、响应格式错误或出口不符会立即阻断连接。

官方客户端的登录状态位于内存。服务器重启后，网络、容器和中转由开机服务恢复，登录仍需管理员执行一条命令。当前杭州实例分配两个按需槽位，可同时承载两个不同的新增出口，多台终端可以共用同一个出口。自有主线和两个固定商用出口独立运行。

#### 开机恢复与登录

`wayvia-official.service` 在 docker 之后、`wayvia-route-pool` 之前运行 `python -m wayvia.provider.fleet boot`，不需要凭据：

- 两个固定客户端运行在专用 docker 网络中，各自使用清单里登记的固定地址。因此重启后适配器配置和本地线路文件不用改写。
- 固定适配器以 `wayvia-official-upstream@<id>` 运行。开机服务把容器当前的网络命名空间写进 `/run` 下的 drop-in，命名空间不在 docker 目录下会被拒绝。缺少 drop-in 时，单元不会启动。
- 按需槽位依次执行 `official-slot.sh`，在 `/run` 重新生成中转。
- 某一项失败时，其余项继续，开机服务以非零退出，错误写入 journal。适配器监听地址与清单不符时不启动，提示执行 `migrate`。
- 开机服务不登录。客户端登录前，官方线路的连接全部失败，不会改走其他路径。

清单位于 `/etc/wayvia-official.json`，由 root 所有、权限 0600，格式见 `deploy/provider/official-inventory.example.json`。登记出口 IPv4、官方节点名、固定地址和按需槽位都写在这里，凭据不写入。镜像名（`image`）、客户端二进制名和容器内工作目录（`client.brand`、`client.work`）也是清单字段：源码和 `official-slot.sh` 不再内置任何上游商标识，`fleet boot` 通过环境变量把它们交给槽位脚本。升级到含此改动的版本前，先给生产清单补上 `client` 字段，否则 `fleet` 以 `invalid official inventory` 拒绝启动。

开机后以 root 执行：

```sh
fleet() { /opt/wayvia-provider/.venv/bin/python -m wayvia.provider.fleet "$@"; }
fleet status          # 只读：0 就绪，3 需要登录，1 有故障
fleet signin          # 只询问一次账号和密码，用于全部客户端
fleet status --probe  # 另外核对固定线路的出口 IPv4
```

`signin` 逐个登录客户端并切到全局模式。固定客户端还要选中登记节点，并在容器内经官方代理核对出口 IPv4；出口不符或选不中节点时，停止对应适配器，该线路保持关闭。出口探测本身超时或 curl 非零退出时，间隔 2 秒重试，默认每次 20 秒、最多 3 次，全部失败才判该线路失败并停止适配器；出口 IPv4 与登记值不符不重试，立即关闭。`status --probe` 用同一套核对。清单可选项 `probe_timeout`（1–300 秒）和 `probe_attempts`（1–10 次）调整这两个值，取值超出范围时清单拒绝加载。按需槽位全部就绪后重启 `wayvia-route-pool`。凭据只保留在这个进程的内存里，结束时清除。

#### 从手工恢复迁移（一次性）

旧部署的 `wayvia-upstream-jp/sg` 把命名空间路径写死在 `/etc` 单元中，固定客户端在默认 bridge 上，地址随启动顺序变化。迁移会断开固定线路，迁移后需要重新登录。请在维护窗口内以 root 执行：

```sh
install -m 0644 deploy/provider/wayvia-official.service deploy/provider/wayvia-official-upstream@.service /etc/systemd/system/
install -m 0600 /secure/wayvia-official.json /etc/wayvia-official.json
systemctl daemon-reload
systemctl disable --now wayvia-upstream-jp wayvia-upstream-sg
fleet boot --recreate                         # 在新网络上重建固定客户端；适配器尚未迁移时报错属正常
fleet migrate --backup-dir /root/<backup>$(date +%Y%m%d%H%M%S)
fleet boot
systemctl enable wayvia-official
systemctl restart wayvia-provider             # 网关重新读取本地线路文件
fleet signin && fleet status --probe
```

`migrate` 只改写适配器的监听地址，以及 `bindings` 所列文件中与固定 id 同名条目的 `server`。改写前把原文件备份到指定目录。`sing-box check` 失败时全部回滚。地址已经一致时不做任何改动。`login-official-slots.py` 仍可单独使用；`signin` 的槽位部分覆盖了它的功能。

固定适配器恢复脚本生成三条原线路配置时，需同时保留既有的所有 `on_demand` 条目与其原先的私有 `subscription_ref`。新目录发布前后比对现有订阅的设备归属、令牌摘要、有效期与撤销状态。生产实例和测试终端的实际验收范围见[目录上线记录](validation/official-catalog-2026-11-23/README.md)。

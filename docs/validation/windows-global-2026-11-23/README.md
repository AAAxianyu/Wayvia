# LTY 电脑的 TUN 与全局选线实测

2026-11-23（美国太平洋时间）。LTY 使用 Windows 11 build 26200、Clash Verge 1.7.2、Mihomo 1.19.31、Chrome 157.0.8103.80。Windows 系统代理已启用，Mihomo TUN 网卡在线。订阅身份与登记的 LTY 电脑原链接一致。

## 现场修正

修改前，Mihomo 控制器和 Verge 配置文件都报告规则模式。请求国内入口的公网回显返回本地运营商 IPv4，显式代理的 Cloudflare 测试返回一云梯日本节点。原内置 GLOBAL 可以独立固定节点，也包含 DIRECT。

多线路 Mihomo 订阅现在显式定义 GLOBAL，其唯一成员是 Wayvia。规则、全局和直连模式仍由客户端切换，规则模式保留国内直连。在公网逐一更新三个旧链接和两个原生多线路链接，五个均返回 HTTP 200，均有三个节点和同一全局组选线配置。同时更新了 LTY 电脑的订阅文件、Verge 模式和组选择记录，并重新加载运行配置。控制器确认 TUN 已启用、模式为 global、GLOBAL 的唯一成员及选中项都是 Wayvia，Wayvia 选中一云梯新加坡 01。

## 观测

| 线路 | IPinfo | Google 条款页的国家或地区版本 |
| --- | --- | --- |
| Wayvia 主线路 | 206.119.182.131，东京 | 香港（隔离客户端） |
| 一云梯日本 01 | 154.64.226.176，东京 | 中国（LTY Chrome 与隔离客户端） |
| 一云梯新加坡 01 | 103.54.154.11，新加坡 | LTY Chrome 显示新加坡；隔离客户端分次观察到新加坡和中国 |

三个独立网页在 LTY 电脑安装的 Chrome 中交叉校验了新加坡线路。国内 HTTPS 回显与 Cloudflare 返回相同 IPv4，Cloudflare 标记 SG，IPinfo 显示新加坡。直接使用阿里云上的一云梯官方客户端 SOCKS 入口，也得到相同的 IPv4 和 SG，Google 条款页两次显示新加坡。

Chrome 打开 AI Studio 欢迎页，访问应用入口进入 Google 登录页。测试使用独立临时浏览器配置，没有验证个人账户登录后的页面。Google 搜索对这条共享线路触发了流量验证，该页面另报一个被 IPinfo 标在上海的 IPv6。该地址未分配给 LTY 电脑的网卡，当时 IPv6 默认路由仅在 Mihomo 接口上，独立的仅 IPv6 查询没有成功。此次观测不能确定 Google 显示这个 IPv6 的具体环节，也不能保证每个 Google 页面都会显示新加坡。

## 项目检查

`make check` 通过 648 项测试及构建，`make demo` 通过，`make test-configs` 通过 11 项检查。`make test-lab` 首轮在正式事务实验报告 `PLAN_FUTURE`，完整重跑成功，包括多线路网关的 20 项检查。

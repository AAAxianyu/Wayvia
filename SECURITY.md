# 安全问题报告

Wayvia 是一个私人使用的分流代理网关控制面，仓库公开是为了可审计和可移交，不是为了被当作通用软件部署。

## 报告渠道

请通过 GitHub 的私密漏洞报告（仓库页面 Security 标签下的 Report a vulnerability）提交，不要开公开 issue。没有赏金计划。

收到后七天内回复是否确认；确认的问题按本仓库的事务流程修复，修复记录写入 `docs/implementation-status.md` 与 `docs/validation/`。

## 范围

- 控制面源码 `src/wayvia/`、安装与单元文件 `deploy/`、门禁脚本 `scripts/`。
- 四条硬约束的任何破坏都算高危：国内直连、VPN-over-proxy 顺序、承载密钥只在服务器、受保护流量 fail-closed。
- 不在范围内：上游商的闭源客户端、sing-box、mihomo、OpenVPN 本身的漏洞（请报给各自项目）；对本项目生产主机的任何主动测试，未经所有者书面同意即属未授权。

## 已知与在办

`docs/review-2026-12-10.md` 记录了一次独立评审及其跟踪状态。涉及未修复缺陷的细节在修复前不公开。

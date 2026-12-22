# 账号 HTTP 端口被回调覆盖事故

日期：2026-12-22

## 根因

`green-20261222-mentions-private-target` 的 `main.store_callback` 从企微回调 `data.http_port` 取值并传入账号注册/更新，导致账号已有的微灵命令端口被每条回调反复覆盖。回调字段属于企微内部服务信息，不代表微灵 HTTP 命令端口。账号 90（节点 `10.238.123.62`、Client 3）的正确微灵端口为 `18160`；曾被覆盖为 `19065`，该端口请求 HTTP 401。已确认 `18160` 的只读账号探测返回 HTTP 200，稳定账号身份匹配。

旧 blue `20261222-customer-service-ui-controls` 的 `server/wecom.py` 与本地同版本源码哈希一致：`1275073a0bf73c0426c8bddd3ffbe22abf697b68d86c5b189c8812f2cc74e754`。该版本不会从已知账号的每条回调中覆盖 HTTP 端口。

## 线上紧急恢复

- 使用发布切换器将正式 backend 从 green 切回 blue `blue-20261222-customer-service-ui-controls`；gateway、green 和旧服务进程保持运行，页面版本保持不变。
- 在 data `activity.lock` 和 SQLite `BEGIN IMMEDIATE` 事务内，对账号 90 以账号 ID、节点 IP、Client ID、稳定账号身份及旧端口 `19065` 做条件更新，只改 `http_port=18160` 和 `logged_in=1`。
- 更新后等待超过一轮后台登录检查（36 秒），端口仍为 `18160`，登录状态仍为真，工作台 API 显示在线。
- 最终 gateway `backendMatchesActive=true`、`businessEnabled=true`，回调队列 pending=0。未发送消息、未触碰微灵进程、未读密钥。

## 后续修复与发布

当前源码由项目所有者继续修改。**收到所有相关源文件 freeze 前不得构建**。修复须确保企微回调的 `http_port`/`httpPort` 不覆盖 `accounts.http_port`；正确微灵端口只应来自已验证的 Client/节点配置。freeze 后以 green 为目标完整暂存新版本并待机验收，保留当前 active blue 和旧版回退能力；发布需包含本轮既有功能，最终切换需等待明确部署指令。

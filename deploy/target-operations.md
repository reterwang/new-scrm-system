# xiake-agent 运行与红绿发布约定

## 安装位置与入口

安装根目录为 `C:\xiake-agent`。

- 管理中台 http://10.238.123.62:18300/manager.html
- 微灵事件通知 URL 为 `http://10.238.123.62:18300/wecom`
- 红版 `blue` 监听 `127.0.0.1:18301`
- 绿版 `green` 监听 `127.0.0.1:18302`
- 网关监听 `0.0.0.0:18300`

程序采用 Windows EXE 整目录交付。每个槽位包含自己的 `XiakeAgent.exe` 和 `_internal`，版本升级时必须完整复制程序目录。

## 常驻运行

以下三个独立 Windows 计划任务以 SYSTEM 运行，开机启动，失败后由计划任务自动重启。

- `xiake-agent-gateway`
- `xiake-agent-blue`
- `xiake-agent-green`

查看状态可执行 `Get-ScheduledTask -TaskName 'xiake-agent-*'`。程序日志位于 `logs\gateway.log`、`logs\blue.log`、`logs\green.log`。

## 首次上线的总开关

首次部署默认 `deploy\active.json` 的 `businessEnabled` 为 `false`，两个后端已启动并可查看账号、历史、分组、资产及设置。新程序的自动任务、写入与客户发送处于暂停状态。

上线前先完成原系统与新系统的自动任务交接，再启用新系统。需要核对旧客服及开发电脑上新系统的读表发送、提醒和进群指引，避免两套程序处理相同业务。

管理员 PowerShell 中启用业务。

```powershell
& 'C:\xiake-agent\scripts\set-business.ps1' -Action Enable
```

随后按实际切换安排，将各台微灵的事件通知 URL 手动改为 `http://10.238.123.62:18300/wecom`。

如需要暂停新系统业务。

```powershell
& 'C:\xiake-agent\scripts\set-business.ps1' -Action Pause
```

业务暂停期间网关仍会持久保存新收到的回调，待启用后按队列交付。修改业务开关会更新激活代次，便于恢复待办。

## 双版本切换

两个后端同时保持运行，`active.json` 的 `backend` 同时决定网关转发目标和自动任务处理权。生效版本处理任务，另一版待机。AI/SKU 模型请求等待在切换锁外，外发与本地确认进度在处理权内收尾。

切至绿版。

```powershell
& 'C:\xiake-agent\scripts\switch-backend.ps1' -Slot green
```

切至红版。

```powershell
& 'C:\xiake-agent\scripts\switch-backend.ps1' -Slot blue
```

回退到上次生效版。

```powershell
& 'C:\xiake-agent\scripts\switch-backend.ps1' -Rollback
```

切换命令会核对目标 EXE 的健康状态、实例版本、共享数据目录，等待在途外发操作结束，再原子更新配置。旧版保持运行供回退。业务暂停开关在版本切换时保留。

## 后续更新

1. 保留当前生效槽位运行。
2. 根据现有 PID、路径、创建时间核对备用槽位进程，仅退出准备替换的备用槽位。
3. 把新 EXE 发布包传到 `incoming\新版本`，完整保留 `XiakeAgent.exe`、`_internal`、`server`、`static`、`excel` 和 manifest。
4. 使用网关 EXE 的 `deploy stage-backend` 将整包准备到备用槽位。
5. 更新对应 `config\blue.json` 或 `green.json` 的 `instance_id` 为 `槽位-新版本`，启动该槽位计划任务。
6. 检查健康接口确认 `standby=true`，并验证只读工作台接口。获准上线时再切换后端，并激活与该功能配套的页面版本。原版继续运行。

示例为准备绿版。

```powershell
& 'C:\xiake-agent\gateway\XiakeAgent.exe' deploy --config 'C:\xiake-agent\config\shared.json' stage-backend green 新版本 'C:\xiake-agent\incoming\新版本'
Start-ScheduledTask -TaskName 'xiake-agent-green'
```

仅更新页面时，分别通过 `stage-ui`、`activate-ui` 切换 `manager` 或 `workbench`。页面更新可独立于后端运行。

发布前核对数据库结构兼容保留中的旧版。版本目录和归档不可覆盖。

## 数据与密钥

`data\app.db` 包含全部账号、聊天记录、分组、账号归属、资产、设置模板、通用设置、白名单、快捷输入和任务进度。`data\media` 保存聊天和回复图片。迁移时间及各表数量见 `docs\migration.json`。

`data\secrets.json` 按内网要求明文保存资产凭据。该文件独立于程序版本，升级时保留，不输出至日志。

`data\gateway.sqlite3` 是回调收件箱。消息入库与每项功能的持久登记任务在同一事务提交，当前生效版本补做未完成任务。进群指引外发结果不确定时进入 `needs_review`，保留给人工核对。

## 部署边界和后续同步

本次以部署时的一致性数据库快照和全量图片迁入。部署完成后，原电脑继续接收的数据需要在最终切流量时再同步，快照时间见 migration.json。

微灵回调由使用者手动切换。本次新程序位于独立目录，现有旧客服、Launcher、微灵和企微保留运行。

其他客户端微灵允许新服务端访问的来源 IP 为 `10.238.123.62`，微灵 HTTP 端口使用 `18160`。客户端防火墙放行可在新系统“常用命令”页取得。

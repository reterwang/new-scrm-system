# 红绿发布

两个功能后端同时运行，新版先以待机状态启动，检查通过后切换总开关。旧版保持运行，可通过回退命令切回。

目标电脑 `10.238.123.62` 的 EXE 已部署于 `C:\xiake-agent`，现场运行、暂停、启用和切换命令见该目录的 `README.md`。本文命令示例用于源码开发环境。

## 组成

| 组件 | 作用 |
|---|---|
| 常驻网关，端口 18300 | 接收微灵回调，先存入 `data/gateway.sqlite3`，再交给生效后端。代理接口、媒体和版本化页面。 |
| 红版槽位 `blue`，端口 18301 | 保留 `blue` 命令名兼容已有目录。可运行当前版本或待机版本。 |
| 绿版槽位 `green`，端口 18302 | 与另一个槽位同时运行，可先检查再切换。 |
| 总开关 `deploy/active.json` | 同时指定接口路由和拥有自动任务处理权的实例。待机版可读接口和健康检查，业务写入及外发会被拒绝。 |
| 页面版本 | 管理中台和工作台独立切换，旧资源保留，刷新旧页面会进入生效版本。 |
| 持久数据目录 | 共享 `app.db`、`media`、明文 `secrets.json` 和网关收件箱，版本包只包含代码和资源。 |

## 启动配置

两个槽位使用同一份 `QIMU_DATA_DIR` 和 `QIMU_DEPLOY_DIR`，各自使用对应的 `QIMU_INSTANCE_ID`。健康接口返回实例标识、待机状态和数据目录，发布命令会核对这些字段。

| 环境变量 | 用途 |
|---|---|
| `QIMU_DATA_DIR` | 持久数据目录，默认 `<项目>/data` |
| `QIMU_DEPLOY_DIR` | 发布目录，默认 `<项目>/deploy` |
| `QIMU_PUBLIC_URL` | 网关的对外地址，用于回调、工作台链接和图片地址 |
| `QIMU_INSTANCE_ID` | 如 `blue-20261221-1` 或 `green-20261221-2` |
| `QIMU_TRUST_GATEWAY` | 槽位后端设为 `1`，允许真实连接来源为回环地址的网关传递原客户端 IP |
| `QIMU_BACKEND_URL` | 演练用固定后端地址，正式热切换时留空 |

下列示例使用 Windows 命令提示符语法。Python 应使用已安装依赖的环境。

网关从稳定的工程目录启动。

```bat
set QIMU_DATA_DIR=C:\project1\新AI客服\data
set QIMU_DEPLOY_DIR=C:\project1\新AI客服\deploy
set QIMU_PUBLIC_URL=http://10.238.120.190:18300
python -m uvicorn server.gateway:app --host 0.0.0.0 --port 18300 --no-proxy-headers
```

槽位后端从对应代码目录启动。另一个槽位使用自己的版本标识和端口。

```bat
cd /d C:\project1\新AI客服\deploy\slots\green
set QIMU_DATA_DIR=C:\project1\新AI客服\data
set QIMU_DEPLOY_DIR=C:\project1\新AI客服\deploy
set QIMU_PUBLIC_URL=http://10.238.120.190:18300
set QIMU_INSTANCE_ID=green-20261221-2
set QIMU_TRUST_GATEWAY=1
python -m uvicorn server.main:app --host 127.0.0.1 --port 18302 --no-proxy-headers
```

## 后端发布和回退

1. 在工程根目录初始化配置，并将新版准备到未运行的备用槽位。
2. 启动新版，原版继续运行。新版的 `/health` 应返回对应实例、相同数据目录和 `standby=true`。
3. 执行激活命令。切换器核对新版健康状态，等待在途业务操作收尾，然后原子切换总开关。
4. 通过网关检查功能。旧版继续运行，遇到问题执行回退命令。

```bat
python -m server.deploy init
python -m server.deploy stage-backend green 20261221-2 .
python -m server.deploy activate-backend green
python -m server.deploy rollback backend
python -m server.deploy status
```

正在执行的业务落库或外发操作持有活动锁，切换时网关继续接收回调。AI 和 SKU 的模型等待在锁外进行，旧版本迟到结果会在落库时校验处理权及领取标识。交接完成后，旧版后续轮询自动进入待机，新版接管。外部发送请求已发出时需要等待其返回，单条读表发送若含多个附件也需要收尾，切换耗时取决于这些在途操作。两个版本的健康检查持续可用。

运行中的槽位和已发布版本禁止覆盖。下一次发布前，选用备用槽位并确认该槽位的旧进程已经退出。两个槽位的代码和版本归档均保留。回退会验证目标目录、版本标识、健康状态及数据目录。

共享数据库的结构变更需兼容保留中的旧版本。发布命令切换代码和处理权，数据库结构的降级兼容性需要随具体功能更新核对。

## 页面发布

```bat
python -m server.deploy stage-ui manager 20261221-2 static
python -m server.deploy stage-ui workbench 20261221-2 static
python -m server.deploy activate-ui manager 20261221-2
python -m server.deploy activate-ui workbench 20261221-2
python -m server.deploy rollback workbench
```

管理中台与工作台各自保存页面、脚本、样式和图标。版本目录不可覆盖，切换后刷新页面即可进入新版本。页面发布期间两个后端继续运行。

## 检查入口

- `/_gateway/health` 检查网关进程。
- `/_gateway/status` 显示后端版本、健康状态、实例匹配结果和回调积压。
- `/health` 检查当前路由的功能后端。

## 当前应用范围

目标电脑采用独立目录中的 EXE 与 Windows 计划任务常驻，已验证网关、双后端启动和切换回退。业务启用状态以 `active.json` 的 `businessEnabled` 为准，微灵回调由使用者手动切换。

消息与四项功能登记任务在同一事务提交，`message_dispatch` 按消息和功能分别保存 pending/done、错误及重试时间。功能登记与任务 done 也在同一事务提交，失败时整次登记回滚，由当前生效版本继续补做。重复回调沿用已有消息和任务，历史导入保持原有行为。

AI 建议和进群指引在登记提交后启动工作，并定期恢复已提交的待办。进群指引绑定本次图片计划，按已确认进度续发。外发前记录 sending，重启或切换时仍处于 sending 的记录进入 needs_review，保留待人工核对。外部平台收到请求到本地确认结果之间的窗口仍需结合发送进度判断。

首次启用可靠任务登记时，两份用于切换的版本都应具备任务分发、恢复与总开关逻辑。迁移只新增任务表和字段，历史聊天记录保留。

内网资产凭据使用 `data\secrets.json` 明文保存，独立于程序版本。首次迁移已在原用户上下文读取历史文件并生成目标 JSON，后续跨电脑复制独立配置即可。

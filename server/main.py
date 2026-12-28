"""新AI客服 · 管理器核心入口。

启动：uvicorn server.main:app --host 0.0.0.0 --port 18300
"""
from __future__ import annotations

import ipaddress
import inspect
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from functools import wraps
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles

from . import ai_runtime as ai
from . import account_status_notifications, ai_usage_report, api, assets_api, chat_api, join_guide, message_dispatch, new_friend_api, new_friend_flow, new_friend_notify, new_friend_sync, notify_flow, quick_input_api, sku_flow, table_send, wecom, whitelist, whitelist_api
from .ai_runtime import ai_reply_usage
from .secrets import SecretStore
from .db import Database
from .runtime_paths import (
    CODE_DIR, DATA_DIR, DB_PATH, MEDIA_DIR, SECRETS_PATH, STATIC_DIR as RUNTIME_STATIC_DIR,
    BackendLock, active_config, active_work, backend_is_active, public_base_url, set_active_initializer,
)
from .sendqueue import SendQueue

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("qimu")

BASE_DIR = CODE_DIR
STATIC_DIR = RUNTIME_STATIC_DIR
PORT = int(os.environ.get("PORT", "18300"))
# 本机的局域网 IP。工作台链接和微灵回调地址都用它
DEFAULT_LAN_HOST = "10.238.120.190"
# 服务本次启动的时刻。页面脚本的地址带上它；服务重启后标记改变，已经打开的页面据此自动重新加载
STARTED_AT = int(time.time())


_instance_lock = None


def initialize_active_backend():
    app.state.db.initialize(CODE_DIR / "server" / "schema.sql")
    account_status_notifications.recover(app.state.db)
    ai_usage_report.recover(app.state.db)
    quick_input_api.migrate_from_settings(app.state.db)
    assets_api.import_table_assets(app.state.db)
    sku_flow.recover(app.state.db)
    table_send.recover(app.state.db)
    notify_flow.recover(app.state.db)
    join_guide.recover(app.state.db)
    new_friend_flow.recover(app.state.db)
    new_friend_sync.recover(app.state.db)
    new_friend_notify.recover(app.state.db)
    ai.recover(app.state.db)
    wecom.convert_saved_silk_audio(app.state.db)
    logger.info("当前生效后端已就绪：%s", app.state.db.path)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _instance_lock
    instance_id = os.environ.get("QIMU_INSTANCE_ID", "").strip()
    slot = instance_id.split("-", 1)[0] if instance_id else "standalone"
    if slot not in {"blue", "green", "standalone"}:
        raise RuntimeError("QIMU_INSTANCE_ID 应使用 blue-版本 或 green-版本")
    # 每个槽位各自互斥，两槽可以并存。后台线程仍在退出时运行，所以进程锁保留到进程结束。
    _instance_lock = BackendLock(DATA_DIR, f"instance-{slot}.lock")
    _instance_lock.acquire()
    set_active_initializer(initialize_active_backend)
    def prepare():
        with active_work():
            pass
    await run_in_threadpool(prepare)
    whitelist.start(app.state.db, app.state.secrets)
    sku_flow.on_start(app.state.db, app.state.secrets)
    table_send.on_start(app.state.db, app.state.secrets)
    notify_flow.on_start(app.state.db, app.state.secrets)
    account_status_notifications.on_start(app.state.db, app.state.secrets)
    ai_usage_report.on_start(app.state.db, app.state.secrets)
    join_guide.on_start(app.state.db)
    new_friend_flow.on_start(app.state.db, app.state.secrets)
    new_friend_sync.on_start(app.state.db, app.state.secrets)
    new_friend_notify.on_start(app.state.db, app.state.secrets)
    ai.on_start(app.state.db)
    if ai_reply_usage is not None:
        ai_reply_usage.on_start(app.state.db)
    message_dispatch.start(app.state.db)
    threading.Thread(target=wecom.backfill_group_names, args=(app.state.db,), daemon=True,
                     name="group-names").start()
    wecom.start_login_checks(app.state.db)
    logger.info("后端已启动 instance=%s active=%s", instance_id, backend_is_active())
    yield


app = FastAPI(title="新AI客服", lifespan=lifespan)
app.state.db = Database(DB_PATH)
# 客服的回复按会话排队发送：同一会话有序，不同会话并行
app.state.send_queue = SendQueue()
# 资产的密钥用 Windows 加密后存在这个文件里
app.state.secrets = SecretStore(SECRETS_PATH)


@app.get("/health")
def health():
    app.state.db.query_one("SELECT 1")
    return {"ok": True, "startedAt": STARTED_AT,
            "instanceId": os.environ.get("QIMU_INSTANCE_ID", ""),
            "standby": not backend_is_active(), "dataDir": str(DATA_DIR)}


@app.get("/api/callback-address")
def callback_address():
    """给出应该填进微灵的回调地址。

    由 CALLBACK_HOST 环境变量指定本机的局域网 IP，默认 10.238.120.190。
    这台电脑有多个网卡，自动探测会选错，所以不自动判断。
    """
    return {"url": local_base_url() + "/wecom"}


@app.get("/api/site-address")
def site_address():
    """本系统在局域网里的地址。管理中台用它拼出工作台链接，无论页面是从哪个地址打开的。"""
    return {"baseUrl": local_base_url()}


@app.get("/api/commands")
def common_commands():
    """常用命令。每条带标题、说明和要复制的内容，页面提供复制按钮。"""
    server_ip = local_base_url().split("//", 1)[1].rsplit(":", 1)[0]
    return {"items": [{
        "title": "微灵里要填的事件通知地址",
        # 微灵收到企微消息后，主动把这个地址发给本系统。回调是微灵访问服务端，不需要在客户端做防火墙放行
        "description": "在其他电脑上安装或接入微灵时，把下面这个地址填进微灵的「事件通知 URL」。"
                       "微灵收到企微消息后，通过这个地址把消息交给本系统。每台电脑上的微灵都填同一个地址。",
        "command": callback_address()["url"],
        "copyLabel": "复制地址",
        "toast": "地址已复制，请填进微灵的事件通知 URL",
        "note": "这个地址取自本系统的当前配置，和管理中台顶栏显示的微灵回调地址是同一个。",
    }, {
        "title": "让这台电脑上的微灵接受服务端的访问",
        # 回调是微灵主动访问服务端，不受客户端防火墙影响；服务端调用微灵端口（发消息、查群成员、下载图片）时
        # 会被客户端的防火墙拦住，所以在每台运行微灵的电脑上放行服务端这一个地址
        "description": "在运行微灵的那台电脑上，用管理员身份打开 PowerShell 或命令提示符，运行下面的命令。"
                       "它只允许本系统的服务端访问这台电脑的微灵端口，其他电脑仍然访问不到。每台电脑只需要运行一次。",
        "command": f'netsh advfirewall firewall add rule name="微灵 - 允许AI客服服务端访问" dir=in action=allow '
                   f'protocol=TCP localport={wecom.DEFAULT_WELING_PORT} remoteip={server_ip}',
        "note": f"服务端地址 {server_ip}，微灵端口 {wecom.DEFAULT_WELING_PORT}，都取自本系统的当前配置。",
    }]}


def local_base_url() -> str:
    """本系统在局域网里的地址，用于拼出工作台链接和回调地址。

    这台电脑有多个网卡，自动探测会选错，所以用 CALLBACK_HOST 环境变量指定，
    没有指定时用默认的局域网 IP。不要改成 127.0.0.1，别的电脑打不开。
    """
    # 有发布配置或显式公开地址时用它（网关地址）；本地直接启动时仍按 CALLBACK_HOST / PORT 拼
    if os.environ.get("QIMU_PUBLIC_URL") or os.environ.get("QIMU_PUBLIC_PORT") or active_config():
        return public_base_url(DEFAULT_LAN_HOST, PORT)
    host = os.environ.get("CALLBACK_HOST", "").strip() or DEFAULT_LAN_HOST
    return f"http://{host}:{PORT}"


@app.post("/wecom")
async def wecom_callback(request: Request):
    """微灵回调入口。成功返回纯文本 ok，与旧系统的响应一致。"""
    raw = await request.body()
    event = wecom.parse_event(raw)
    if event is None:
        return PlainTextResponse("bad json", status_code=400)

    peer_ip = request.client.host if request.client else ""
    client_ip = peer_ip
    forwarded = request.headers.get("x-qimu-client-ip", "").strip()
    if os.environ.get("QIMU_TRUST_GATEWAY") == "1" and forwarded:
        try:
            if ipaddress.ip_address(peer_ip).is_loopback:
                client_ip = str(ipaddress.ip_address(forwarded))
        except ValueError:
            return PlainTextResponse("invalid client ip", status_code=400)
    return await run_in_threadpool(process_callback, event, client_ip)


def process_callback(event, client_ip):
    with active_work() as admitted:
        if not admitted:
            return PlainTextResponse("backend standby", status_code=503)
        return store_callback(event, client_ip)


def store_callback(event, client_ip):
    client_id = wecom.client_id_of(event)

    # 任何回调都会登记电脑和账号，包括已读上报这类系统消息。
    # 企微登录后不必等到第一条客户消息，账号就会出现在管理中台里。
    db = app.state.db
    if client_id is None:
        return PlainTextResponse("ok")
    # 回调中的 http_port/httpPort 属于企微内部服务，不能覆盖微灵命令接口配置。
    data = event.get("data")
    reported_user_id = str(data.get("account_wxid") or "").strip() if isinstance(data, dict) else ""
    # 这里只解析字段，不查询微灵或保存消息；稳定身份的真实聊天无需再次同步探测。
    message = wecom.extract_message(event, client_ip)
    wecom.ensure_node(db, client_ip)
    account_id = wecom.ensure_account(db, client_ip, client_id, reported_user_id=reported_user_id,
                                      real_chat=message is not None)

    # 完整添加通知既登记独立流程，也作为系统提示展示；两者在同一可重入事务中提交。
    # 不走 store_message 的 BEGIN IMMEDIATE，也不登记普通聊天的自动功能。
    notice = wecom.extract_new_friend_notice(event, client_ip)
    if notice is not None:
        with db.transaction():
            new_friend_flow.on_system_event(db, event, account_id)
            wecom.store_new_friend_notice(db, notice, account_id)
        return PlainTextResponse("ok")
    if new_friend_flow.on_system_event(db, event, account_id):
        return PlainTextResponse("ok")
    if message is None:
        # 系统消息：只用于登记账号，不进入聊天记录
        return PlainTextResponse("ok")

    wecom.record_message_received(db, account_id)
    stored = wecom.store_message(db, message, account_id, client_ip)
    logger.info("收到消息 account=%s conversation=%s stored=%s type=%s",
                account_id, message["conversation_id"], stored, message["message_type"])
    # 每项功能的登记由持久任务分发，消息去重后仍可补做未完成登记。
    # 后台轮询独立恢复，提交回调只用于尽快处理本条消息。
    if ai_reply_usage is not None and message["direction"] == "out" and (stored or message.get("outbound_echo")):
        ai_reply_usage.observe_outbound(db, message)
    if stored:
        message_dispatch.process_message(db, message["message_row_id"])
    return PlainTextResponse("ok")


@app.exception_handler(Exception)
async def unhandled_error(request: Request, exc: Exception):
    logger.exception("处理请求出错：%s %s", request.method, request.url.path)
    return JSONResponse({"detail": str(exc)}, status_code=500)


def protect_writes(router):
    for route in router.routes:
        if not hasattr(route, "endpoint"):
            continue
        readonly = route.methods <= {"GET", "HEAD"} and "/members" not in route.path and "/feishu/" not in route.path
        if readonly or inspect.iscoroutinefunction(route.endpoint):
            continue
        endpoint = route.endpoint
        @wraps(endpoint)
        def guarded(*args, __endpoint=endpoint, **kwargs):
            with active_work() as admitted:
                if not admitted:
                    raise HTTPException(503, "当前版本待机，请通过网关使用生效版本")
                return __endpoint(*args, **kwargs)
        guarded.__signature__ = inspect.signature(endpoint, eval_str=True)
        route.endpoint = guarded


for router in (api.router, account_status_notifications.router, ai_usage_report.router, assets_api.router, chat_api.router, new_friend_api.router, whitelist_api.router, quick_input_api.router):
    protect_writes(router)
    app.include_router(router)
# 客户发来的图片和 AI 回复的图片都放在 data/media，通过 /media 访问
MEDIA_DIR.mkdir(parents=True, exist_ok=True)
class NoCacheStaticFiles(StaticFiles):
    """静态文件不使用浏览器缓存。

    内网系统，页面和脚本更新频繁。禁用缓存后，刷新页面就能拿到最新版本，
    不会出现改了图标或脚本、页面却还在用旧文件的情况。
    """

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-store"
        return response

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-store"
        # 页面里引用的图标、样式、脚本地址都加上时间标记。
        # 浏览器在页面内切换时可能不重新获取这些文件，加上时间标记后每次打开页面都会取到最新版本
        if response.headers.get("content-type", "").startswith("text/html"):
            # 访问的是目录时（例如首页），对应的文件是目录里的 index.html
            full_path = Path(self.directory) / path.lstrip("/")
            if full_path.is_dir():
                full_path = full_path / "index.html"
            html = full_path.read_text(encoding="utf-8")
            stamp = STARTED_AT
            html = html.replace('"./icons.svg#', f'"./icons.svg?v={stamp}#')
            html = html.replace('"./icons.svg"', f'"./icons.svg?v={stamp}"')
            html = html.replace('"./styles.css"', f'"./styles.css?v={stamp}"')
            html = html.replace('"./manager.js"', f'"./manager.js?v={stamp}"')
            html = html.replace('"./account-status-notifications.js"', f'"./account-status-notifications.js?v={stamp}"')
            html = html.replace('"./settings.js"', f'"./settings.js?v={stamp}"')
            html = html.replace('"./app.js"', f'"./app.js?v={stamp}"')
            return HTMLResponse(html, status_code=response.status_code, headers={"Cache-Control": "no-store"})
        return response


class MediaStaticFiles(StaticFiles):
    """媒体文件禁用缓存，并给浏览器提供正确的音频类型。"""

    MEDIA_TYPES = {".silk": "audio/silk", ".amr": "audio/amr"}

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-store"
        suffix = Path(args[0]).suffix.lower()
        if suffix in self.MEDIA_TYPES:
            response.media_type = self.MEDIA_TYPES[suffix]
            response.headers["content-type"] = self.MEDIA_TYPES[suffix]
        return response


app.mount("/media", MediaStaticFiles(directory=MEDIA_DIR), name="media")
app.mount("/", NoCacheStaticFiles(directory=STATIC_DIR, html=True), name="static")

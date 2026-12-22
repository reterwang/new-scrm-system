"""常驻网关（转发器）：固定对外端口，回调先落本地收件箱，再交给当前功能后端处理。

职责：
- `POST /wecom`：微灵回调只写入 SQLite 收件箱并立即返回 ok，后端重启或升级时消息不会丢；
- 后台按顺序把收件箱里的回调转发给当前后端，保留原始来源 IP（X-Qimu-Client-IP）；
- `/api`、`/media` 等请求反向代理到当前后端；
- `/index.html`、`/manager.html` 按当前页面版本重定向，页面资源从对应版本目录提供，换样式不重启网关。

红绿版本记录在 deploy/active.json；页面切换只需改这个文件，网关实时读取配置。
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response

from .runtime_paths import CODE_DIR, DATA_DIR, DEPLOY_DIR, BackendLock, active_config

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("qimu.gateway")

INBOX_PATH = DATA_DIR / "gateway.sqlite3"
BACKEND_TIMEOUT = float(os.environ.get("QIMU_BACKEND_TIMEOUT", "120"))
VERSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
COMPONENT_FILES = {
    "manager": {"manager.html": "manager.html", "": "manager.html"},
    "workbench": {"index.html": "index.html", "": "index.html"},
}

_inbox_lock = threading.Lock()


def _config_path() -> Path:
    return DEPLOY_DIR / "active.json"


def _read_active_config() -> dict[str, Any]:
    return active_config()


def _backend_base_url() -> str:
    """当前有效后端的内部地址。

    QIMU_BACKEND_URL 用于演练时固定指向一个测试后端；正式部署不设置它，
    网关按 active.json 里记录的端口切换。
    """
    configured = os.environ.get("QIMU_BACKEND_URL", "").strip()
    if configured:
        return configured.rstrip("/")
    backend = _read_active_config().get("backend") or {}
    port = int(backend.get("port") or os.environ.get("QIMU_BACKEND_PORT") or 18301)
    return f"http://127.0.0.1:{port}"


def _ui_dir(component: str, version: str) -> Path | None:
    if component not in ("manager", "workbench") or not VERSION_RE.match(version or ""):
        return None
    candidate = (DEPLOY_DIR / "frontend" / component / version).resolve()
    base = (DEPLOY_DIR / "frontend" / component).resolve()
    if candidate.parent != base or not candidate.is_dir():
        return None
    return candidate


def _active_ui_version(component: str) -> str:
    config = _read_active_config()
    return str(config.get(component) or "")


def _active_static_dir(component: str) -> Path | None:
    version = _active_ui_version(component)
    if version:
        found = _ui_dir(component, version)
        if found:
            return found
    # 还没有发布页面版本时，开发环境直接使用工程里的 static 目录
    fallback = CODE_DIR / "static"
    return fallback if fallback.is_dir() else None


def _save_ui_response(directory: Path, path: str) -> Response:
    target = (directory / path.lstrip("/")).resolve()
    try:
        target.relative_to(directory)
    except ValueError:
        return PlainTextResponse("forbidden", status_code=403)
    if target.is_dir():
        target = target / ("manager.html" if "manager" in directory.name else "index.html")
    if not target.is_file():
        return PlainTextResponse("not found", status_code=404)
    return FileResponse(target, headers={"Cache-Control": "no-store"})


# ---------- 收件箱 ----------

@contextmanager
def _inbox_connect():
    INBOX_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(INBOX_PATH, timeout=30)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("PRAGMA busy_timeout = 10000")
        with connection:
            yield connection
    finally:
        connection.close()


def init_inbox() -> None:
    with _inbox_connect() as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS webhook_inbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                received_at INTEGER NOT NULL,
                client_ip TEXT NOT NULL DEFAULT '',
                client_id INTEGER,
                raw_body BLOB NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                delivered_at INTEGER
            )"""
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_webhook_inbox_pending "
            "ON webhook_inbox (status, next_attempt_at, id)"
        )


def parse_event_like(raw: bytes) -> dict[str, Any] | None:
    """按微灵报文的编码和双层 JSON 规则解析，返回事件字典；解析失败返回 None。"""
    text = None
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        return None
    try:
        event = json.loads(text)
    except json.JSONDecodeError:
        return None
    if isinstance(event, str):
        try:
            event = json.loads(event)
        except json.JSONDecodeError:
            return None
    return event if isinstance(event, dict) else None


def client_id_of(event: dict[str, Any]) -> int | None:
    value = event.get("client")
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.isdigit() and int(value) > 0:
        return int(value)
    return None


def enqueue_webhook(raw: bytes, client_ip: str, event: dict[str, Any]) -> int:
    now = int(time.time())
    with _inbox_lock:
        with _inbox_connect() as connection:
            cursor = connection.execute(
                "INSERT INTO webhook_inbox (received_at, client_ip, client_id, raw_body, status, next_attempt_at) "
                "VALUES (?, ?, ?, ?, 'pending', ?)",
                (now, client_ip, client_id_of(event), sqlite3.Binary(raw), now),
            )
            return int(cursor.lastrowid)


def _next_pending() -> sqlite3.Row | None:
    """始终取队首，重试等待期间保持消息的接收顺序。"""
    with _inbox_connect() as connection:
        return connection.execute(
            "SELECT * FROM webhook_inbox WHERE status = 'pending' ORDER BY id LIMIT 1"
        ).fetchone()


def _mark_delivered(row_id: int) -> None:
    with _inbox_connect() as connection:
        connection.execute(
            "UPDATE webhook_inbox SET status = 'delivered', attempts = attempts + 1, delivered_at = ?, last_error = '' WHERE id = ?",
            (int(time.time()), row_id),
        )


def _mark_retry(row_id: int, attempts: int, error: str) -> None:
    delay = min(30, max(2, 2 ** min(attempts, 5)))
    with _inbox_connect() as connection:
        connection.execute(
            "UPDATE webhook_inbox SET attempts = ?, next_attempt_at = ?, last_error = ? WHERE id = ?",
            (attempts, int(time.time()) + delay, str(error)[:500], row_id),
        )


def _deliver_loop(stop_event: threading.Event) -> None:
    """按接收顺序交付，发送和状态落库失败都保留回调以供重试。"""
    with httpx.Client(timeout=httpx.Timeout(BACKEND_TIMEOUT, connect=5.0), trust_env=False) as client:
        while not stop_event.is_set():
            try:
                row = _next_pending()
                if row is None:
                    stop_event.wait(0.6)
                    continue
                delay = int(row["next_attempt_at"]) - time.time()
                if delay > 0:
                    stop_event.wait(min(delay, 1))
                    continue
                try:
                    response = client.post(
                        f"{_backend_base_url()}/wecom",
                        content=bytes(row["raw_body"]),
                        headers={"Content-Type": "application/json", "X-Qimu-Client-IP": row["client_ip"] or ""},
                    )
                    response.raise_for_status()
                    if not 200 <= response.status_code < 300:
                        raise RuntimeError(f"回调交付返回非成功状态 {response.status_code}")
                except Exception as exc:
                    attempts = int(row["attempts"]) + 1
                    _mark_retry(int(row["id"]), attempts, str(exc))
                    logger.warning("回调转发失败 id=%s 第 %s 次：%s", row["id"], attempts, exc)
                else:
                    _mark_delivered(int(row["id"]))
            except Exception:
                # SQLite 暂时不可写时仍保留 pending，防止唯一消费线程因记录错误失败而退出。
                logger.exception("回调收件箱处理失败，稍后继续")
                stop_event.wait(1)
            stop_event.wait(0.05)


def inbox_stats() -> dict[str, Any]:
    try:
        with _inbox_connect() as connection:
            rows = connection.execute(
                "SELECT status, COUNT(*) AS n FROM webhook_inbox GROUP BY status"
            ).fetchall()
            oldest = connection.execute(
                "SELECT id, received_at, attempts, last_error FROM webhook_inbox "
                "WHERE status = 'pending' ORDER BY id LIMIT 1"
            ).fetchone()
        counts = {row["status"]: int(row["n"]) for row in rows}
        return {
            "pending": counts.get("pending", 0),
            "delivered": counts.get("delivered", 0),
            "oldestPending": dict(oldest) if oldest else None,
        }
    except Exception as exc:
        return {"error": str(exc)}


# ---------- 网关应用 ----------

_gateway_lock = BackendLock(DATA_DIR, "gateway.lock")


@asynccontextmanager
async def lifespan(app: FastAPI):
    _gateway_lock.acquire()
    init_inbox()
    stop_event = threading.Event()
    worker = threading.Thread(target=_deliver_loop, args=(stop_event,), daemon=True, name="gateway-inbox")
    worker.start()
    app.state.stop_event = stop_event
    app.state.http_client = httpx.AsyncClient(timeout=httpx.Timeout(BACKEND_TIMEOUT, connect=5.0), trust_env=False)
    try:
        yield
    finally:
        stop_event.set()
        worker.join(timeout=3)
        await app.state.http_client.aclose()


class HeadResponses:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        async def send_headers_only(message):
            if message["type"] == "http.response.body":
                message = {**message, "body": b""}
            await send(message)
        await self.app(scope, receive, send_headers_only if scope.get("method") == "HEAD" else send)


app = FastAPI(title="新AI客服网关", lifespan=lifespan)
app.add_middleware(HeadResponses)


@app.api_route("/_gateway/status", methods=["GET", "HEAD"])
async def gateway_status():
    request_health = None
    try:
        response = await app.state.http_client.get(f"{_backend_base_url()}/health", timeout=2.0)
        if response.status_code == 200:
            request_health = response.json()
    except Exception:
        pass
    config = _read_active_config()
    return {
        "ok": True,
        "gateway": {"port": int(os.environ.get("GATEWAY_PORT") or os.environ.get("PORT") or 18300)},
        "active": config,
        "backendUrl": _backend_base_url(),
        "backendHealth": request_health,
        "backendMatchesActive": bool(request_health) and str(request_health.get("instanceId") or "") == str((config.get("backend") or {}).get("instanceId") or ""),
        "inbox": inbox_stats(),
    }


@app.api_route("/_gateway/health", methods=["GET", "HEAD"])
async def gateway_health():
    """只看网关本身是否还活着（不检查后端），供 watchdog 使用。"""
    return {"ok": True, "port": int(os.environ.get("GATEWAY_PORT") or os.environ.get("PORT") or 18300)}


@app.api_route("/health", methods=["GET", "HEAD"])
async def health(request: Request):
    """页面用它检测后端重启；同时带上网关自己的存活信息。"""
    try:
        response = await app.state.http_client.get(f"{_backend_base_url()}/health", timeout=3.0)
        if response.status_code == 200:
            data = response.json()
            data["gateway"] = True
            data["backendVersion"] = (_read_active_config().get("backend") or {}).get("version", "")
            return data
    except Exception:
        pass
    return JSONResponse({"ok": False, "gateway": True, "backendUnavailable": True}, status_code=503)


@app.post("/wecom")
async def wecom_inbox(request: Request):
    """微灵回调入口：先持久化，再返回 ok。真正的入库和自动任务由当前后端处理。"""
    raw = await request.body()
    event = parse_event_like(raw)
    if event is None:
        return PlainTextResponse("bad json", status_code=400)
    client_ip = request.client.host if request.client else ""
    try:
        row_id = enqueue_webhook(raw, client_ip, event)
    except Exception as exc:
        logger.exception("写入回调收件箱失败：%s", exc)
        return PlainTextResponse("inbox unavailable", status_code=503)
    logger.info("回调已写入收件箱 id=%s ip=%s client=%s", row_id, client_ip, client_id_of(event))
    return PlainTextResponse("ok")


def _page_response(component: str, filename: str, request: Request) -> Response:
    version = _active_ui_version(component)
    if version and _ui_dir(component, version):
        target = f"/ui/{component}/{version}/{filename}"
        if request.url.query:
            target += f"?{request.url.query}"
        return RedirectResponse(target, status_code=302)
    return _serve_ui(component, filename)


@app.api_route("/", methods=["GET", "HEAD"])
async def root_page(request: Request):
    return _page_response("workbench", "index.html", request)


@app.api_route("/index.html", methods=["GET", "HEAD"])
async def workbench_page(request: Request):
    return _page_response("workbench", "index.html", request)


@app.api_route("/manager.html", methods=["GET", "HEAD"])
async def manager_page(request: Request):
    return _page_response("manager", "manager.html", request)


def _html_with_version(directory: Path, filename: str, version: str = "") -> Response:
    """页面里的本地静态资源带上版本号，切换版本后不会被浏览器缓存或相邻请求错配。"""
    target = (directory / filename).resolve()
    try:
        target.relative_to(directory)
    except ValueError:
        return PlainTextResponse("forbidden", status_code=403)
    if not target.is_file():
        return PlainTextResponse("not found", status_code=404)
    html = target.read_text(encoding="utf-8")
    stamp = version or directory.name
    for asset in ("styles.css", "icons.svg", "app.js", "manager.js", "settings.js"):
        html = html.replace(f'"./{asset}"', f'"./{asset}?v={stamp}"')
        html = html.replace(f'"./{asset}#', f'"./{asset}?v={stamp}#')
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


def _serve_ui(component: str, path: str) -> Response:
    directory = _active_static_dir(component)
    if not directory:
        return PlainTextResponse("页面不存在", status_code=404)
    if path.lower().endswith(".html"):
        return _html_with_version(directory, path)
    return _save_ui_response(directory, path)


@app.api_route("/ui/{component}/{version}/{path:path}", methods=["GET", "HEAD"])
async def versioned_ui(component: str, version: str, path: str, request: Request):
    directory = _ui_dir(component, version)
    if not directory:
        return PlainTextResponse("页面版本不存在", status_code=404)
    filename = path or COMPONENT_FILES[component][""]
    # 页面地址里带着发布时的版本号。浏览器刷新旧页面时，如果当前已经切换到新版本，
    # 老版本的 HTML 自动跳到当前生效版本；样式、脚本等资源仍可从原版本目录取
    active = _active_ui_version(component)
    if filename.lower().endswith(".html") and active and active != version and _ui_dir(component, active):
        target = f"/ui/{component}/{active}/{filename}"
        if request.url.query:
            target += f"?{request.url.query}"
        return RedirectResponse(target, status_code=302)
    if filename.lower().endswith(".html"):
        return _html_with_version(directory, filename, version)
    return _save_ui_response(directory, filename)


@app.api_route("/styles.css", methods=["GET", "HEAD"])
async def legacy_styles():
    return _serve_ui("workbench", "styles.css")


@app.api_route("/icons.svg", methods=["GET", "HEAD"])
async def legacy_icons():
    return _serve_ui("workbench", "icons.svg")


@app.api_route("/app.js", methods=["GET", "HEAD"])
async def legacy_app_js():
    return _serve_ui("workbench", "app.js")


@app.api_route("/manager.js", methods=["GET", "HEAD"])
async def legacy_manager_js():
    return _serve_ui("manager", "manager.js")


@app.api_route("/settings.js", methods=["GET", "HEAD"])
async def legacy_settings_js():
    return _serve_ui("manager", "settings.js")


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
async def proxy_to_backend(path: str, request: Request):
    """其他请求（/api、/media 等）转发到当前功能后端。"""
    base_url = _backend_base_url()
    url = f"{base_url}/{path}"
    if request.url.query:
        url += f"?{request.url.query}"
    headers = {}
    for name, value in request.headers.items():
        lowered = name.lower()
        if lowered in {"host", "content-length", "connection", "transfer-encoding", "accept-encoding"}:
            continue
        headers[name] = value
    body = await request.body()
    try:
        response = await app.state.http_client.request(request.method, url, content=body, headers=headers)
    except Exception as exc:
        logger.warning("转发到后端失败 %s %s: %s", request.method, path, exc)
        return JSONResponse({"detail": "功能后端暂时不可用，请稍后重试"}, status_code=502)
    excluded = {"content-length", "transfer-encoding", "connection", "content-encoding", "set-cookie"}
    response_headers = {name: value for name, value in response.headers.items() if name.lower() not in excluded}
    return Response(content=response.content, status_code=response.status_code, headers=response_headers)

"""运行目录和发布状态。

代码、持久数据和页面静态文件可以分开部署：

- QIMU_DATA_DIR：持久数据目录（数据库、图片、加密密钥），默认是工程根目录下的 data；
- QIMU_STATIC_DIR：后端自带页面目录，默认是代码目录下的 static；
- QIMU_DEPLOY_DIR：红绿发布目录，默认是代码目录下的 deploy；
- QIMU_INSTANCE_ID：后端实例标识，总开关由 active.json 的 backend.instanceId 指定。
  两个版本可以同时运行，只有生效版本领取任务和发送消息。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from functools import wraps
from pathlib import Path

# 当前代码所在的工程或发布目录，用来找 server/、excel/、static/ 等代码资源
CODE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))

# 持久数据目录：正式数据不放在某个后端版本目录里，替换版本时只重启服务，不改路径
DATA_DIR = Path(os.environ.get("QIMU_DATA_DIR") or (CODE_DIR / "data")).resolve()
DB_PATH = DATA_DIR / "app.db"
MEDIA_DIR = DATA_DIR / "media"
SECRETS_PATH = DATA_DIR / "secrets.json"

# 后端直接运行时供应的页面目录。中间有转发器时，页面由转发器按版本目录供应
STATIC_DIR = Path(os.environ.get("QIMU_STATIC_DIR") or (CODE_DIR / "static")).resolve()
# 后端自带的默认图片（进群指引用），始终属于代码资源，不从持久数据目录取
DEFAULT_IMAGE_DIR = (CODE_DIR / "static" / "default-images").resolve()

DEPLOY_DIR = Path(os.environ.get("QIMU_DEPLOY_DIR") or (CODE_DIR / "deploy")).resolve()

def active_config() -> dict:
    """读取 deploy/active.json。每次读取文件；文件很小，切换后立刻生效。损坏或不存在时返回空字典。"""
    try:
        value = json.loads((DEPLOY_DIR / "active.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


class BackendLock:
    """同一数据目录的后端互斥锁，由操作系统在进程退出时释放。"""

    def __init__(self, data_dir: Path, name: str = "backend.lock"):
        self.path = Path(data_dir) / name
        self.file = None

    def acquire(self, wait: bool = False):
        if self.file is not None:
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        try:
            handle.seek(0, 2)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            while True:
                handle.seek(0)
                try:
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if not wait:
                        raise
                    time.sleep(0.05)
        except OSError as exc:
            handle.close()
            raise RuntimeError(f"目录中仍有操作正在执行：{self.path.parent}") from exc
        except BaseException:
            handle.close()
            raise
        self.file = handle
        return self

    def release(self):
        if self.file is None:
            return
        try:
            self.file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
        finally:
            self.file.close()
            self.file = None

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *args):
        self.release()


def backend_is_active() -> bool:
    """发布模式必须明确指定生效实例，缺失或损坏配置时禁止启动后台任务。"""
    current = os.environ.get("QIMU_INSTANCE_ID", "").strip()
    path = DEPLOY_DIR / "active.json"
    if not current:
        return not path.exists()
    config = active_config()
    if config.get("businessEnabled") is False:
        return False
    backend = config.get("backend")
    return isinstance(backend, dict) and backend.get("instanceId") == current


_activity_state = threading.RLock()
_activity_local = threading.local()
_activity_users = 0
_activity_lock = None
_active_initializer = None
_initialized_generation = None


def set_active_initializer(initialize):
    """初始化只在本进程首次获得处理权时执行，待机启动保持业务数据原样。"""
    global _active_initializer
    _active_initializer = initialize


@contextmanager
def active_work():
    """活动版本内允许任务并行，切换器等待在途任务结束后原子交接处理权。"""
    global _activity_users, _activity_lock, _initialized_generation
    if getattr(_activity_local, "depth", 0):
        _activity_local.depth += 1
        try:
            yield True
        finally:
            _activity_local.depth -= 1
        return
    admitted = False
    with _activity_state:
        if backend_is_active():
            if _activity_users == 0:
                lock = BackendLock(DATA_DIR, "activity.lock")
                lock.acquire(wait=True)
                if backend_is_active():
                    _activity_lock = lock
                else:
                    lock.release()
            if _activity_lock is not None:
                _activity_users += 1
                _activity_local.depth = 1
                admitted = True
                try:
                    generation = (active_config().get("backend") or {}).get("activationId", "standalone")
                    if _initialized_generation != generation and _active_initializer is not None:
                        _active_initializer()
                        _initialized_generation = generation
                except BaseException:
                    _activity_users -= 1
                    _activity_local.depth = 0
                    if _activity_users == 0:
                        _activity_lock.release()
                        _activity_lock = None
                    raise
    try:
        yield admitted
    finally:
        if admitted:
            with _activity_state:
                _activity_local.depth = 0
                _activity_users -= 1
                if _activity_users == 0:
                    _activity_lock.release()
                    _activity_lock = None


def active_task(function):
    @wraps(function)
    def run(*args, **kwargs):
        with active_work() as admitted:
            if admitted:
                return function(*args, **kwargs)
        return None
    return run


def public_base_url(default_host: str, default_port: int) -> str:
    """对外访问地址（网关地址），用于工作台链接、回调地址和常用命令。"""
    configured = os.environ.get("QIMU_PUBLIC_URL", "").strip()
    if configured:
        return configured.rstrip("/")
    config = active_config()
    public = config.get("public") if isinstance(config.get("public"), dict) else {}
    host = os.environ.get("CALLBACK_HOST", "").strip() or str(public.get("host") or default_host)
    port = os.environ.get("QIMU_PUBLIC_PORT", "").strip() or public.get("port") or default_port
    return f"http://{host}:{port}"

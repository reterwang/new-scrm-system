"""红绿发布的本机管理命令。

用法（在项目根目录执行）：
    python -m server.deploy status
    python -m server.deploy init
    python -m server.deploy stage-backend <blue|green> <version> <release-dir>
    python -m server.deploy activate-backend <blue|green|version>
    python -m server.deploy stage-ui <manager|workbench> <version> <static-dir>
    python -m server.deploy activate-ui <manager|workbench> <version>
    python -m server.deploy rollback <backend|manager|workbench>

目录约定（可用 QIMU_DEPLOY_DIR 覆盖，默认 <项目>/deploy）：
    deploy/active.json                    当前生效的后端槽位、内部端口和页面版本（网关自动读取）
    deploy/slots/blue|green/server/...     两个后端版本目录（代码，不包含数据）
    deploy/backend/<version>/...           后端版本的归档副本
    deploy/frontend/manager/<ver>/...      管理中台页面版本目录
    deploy/frontend/workbench/<ver>/...    客服工作台页面版本目录
    deploy/state.json                      上一版记录，用于 rollback
    data/                                  持久数据目录，不属于任何版本，不随更新替换

后端准备到未运行的非当前槽位，版本归档和页面版本不可覆盖。
新后端先启动为待机并通过 /health 校验，再等待 activity.lock 中的在途操作结束后切换。
两个槽位可保持运行，回退同样核对 marker 和健康状态。代码回退不保证数据库降级兼容。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from functools import wraps
from http.client import HTTPConnection, HTTPException
from pathlib import Path

from .runtime_paths import CODE_DIR, DATA_DIR

DEPLOY_DIR = Path(os.environ.get("QIMU_DEPLOY_DIR") or (CODE_DIR / "deploy")).resolve()
SLOTS = ("blue", "green")
SLOT_LABELS = {"blue": "red", "green": "green"}  # 兼容现有 CLI 和目录名 blue。
VERSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
DEFAULT_BACKEND_PORTS = {"blue": 18301, "green": 18302}
UI_REQUIRED = {
    "manager": ("manager.html", "manager.js", "settings.js", "styles.css", "icons.svg"),
    "workbench": ("index.html", "app.js", "styles.css", "icons.svg"),
}
BACKEND_REQUIRED = ("server/__init__.py", "server/main.py", "server/runtime_paths.py", "server/schema.sql")
BACKEND_ROOT_RESOURCES = ("silk_v3_decoder.exe",)
_CONFIG_LOCK = threading.RLock()


@contextmanager
def directory_lock(directory: Path, *, name: str = "backend.lock", wait: bool = False):
    # 仅依赖 acquire/release，兼容 BackendLock 不实现 __enter__/__exit__ 的版本。
    try:
        from .runtime_paths import BackendLock
    except ImportError as exc:
        raise RuntimeError("缺少 runtime_paths.BackendLock，请先提供发布文件锁") from exc
    lock = BackendLock(directory, name=name)
    try:
        if wait:
            lock.acquire(wait=True)
        else:
            lock.acquire()
    except RuntimeError as exc:
        action = "目标槽位正在运行，请选择未运行的非当前槽位" if name.startswith("instance-") else "请等待其他操作结束后重试"
        raise RuntimeError(f"无法取得 {directory / name}；{action}。{exc}") from exc
    try:
        yield
    finally:
        lock.release()


def configuration_mutation(func):
    @wraps(func)
    def locked(args):
        with _CONFIG_LOCK, directory_lock(DEPLOY_DIR):
            return func(args)
    return locked


def validate_version(version: str) -> str:
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version) or version.endswith("."):
        raise ValueError("版本号只能包含 1–80 个字母数字和 . _ -，且不能以点结尾（包括 . 和 ..）")
    return version


def version_path(root: Path, version: str) -> Path:
    validate_version(version)
    target = root / version
    if target.is_symlink() or target.resolve().parent != root.resolve():
        raise ValueError(f"版本目录必须是直接子目录：{target}")
    return target


def check_copy_paths(source: Path, *targets: Path) -> None:
    source = source.resolve()
    for target in targets:
        resolved = target.resolve()
        if source == resolved or source in resolved.parents or resolved in source.parents:
            raise ValueError(f"源目录和目标目录不能相同或互相嵌套：{source} -> {target}")


def require_files(directory: Path, names) -> None:
    missing = [name for name in names if not (directory / name).is_file()]
    if missing:
        raise ValueError(f"目录 {directory} 缺少必需文件：{', '.join(missing)}")


def validate_backend(directory: Path, *, require_root_resources: bool = True) -> None:
    require_files(directory, BACKEND_REQUIRED)
    if require_root_resources:
        require_files(directory, BACKEND_ROOT_RESOURCES)
    for component in UI_REQUIRED:
        require_files(directory / "static", UI_REQUIRED[component])
    if not (directory / "excel").is_dir():
        raise ValueError(f"发布目录缺少 excel 目录：{directory}")


def validate_slot(slot: str, version: str | None = None) -> dict:
    marker = slot_marker(slot)
    found_version = validate_version(marker.get("version"))
    if marker.get("slot") != slot or (version is not None and found_version != validate_version(version)):
        raise ValueError(f"槽位 {SLOT_LABELS[slot]} 的 slot.json 与预期版本 {version or found_version} 不一致")
    # 历史槽位可能早于音视频功能，回退时不要求后来新增的资源。
    validate_backend(slot_path(slot), require_root_resources=False)
    return marker


def active_path() -> Path:
    return DEPLOY_DIR / "active.json"


def state_path() -> Path:
    return DEPLOY_DIR / "state.json"


def slot_path(slot: str) -> Path:
    if slot not in SLOTS:
        raise ValueError("后端槽位只能是 red（CLI 参数 blue）或 green")
    target = DEPLOY_DIR / "slots" / slot
    if target.is_symlink() or target.resolve().parent != (DEPLOY_DIR / "slots").resolve():
        raise ValueError(f"槽位目录必须是 slots 的直接子目录：{target}")
    return target


def slot_marker(slot: str) -> dict:
    return load_json(slot_path(slot) / "slot.json")


def load_json(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"JSON 文件损坏：{path}；请修复或从备份恢复后重试") from exc
    if not isinstance(value, dict):
        raise ValueError(f"JSON 文件必须包含对象：{path}；请修复后重试")
    return value


def read_active() -> dict:
    if not active_path().exists():
        return initial_active()
    active = load_json(active_path())
    backend = active.get("backend")
    if not isinstance(backend, dict) or backend.get("slot") not in SLOTS:
        raise ValueError(f"后端生效配置无效：{active_path()}；请修复后重试")
    validate_version(backend.get("version"))
    if backend.get("port") != DEFAULT_BACKEND_PORTS[backend["slot"]]:
        raise ValueError(f"后端槽位与端口不匹配：{active_path()}")
    for component in UI_REQUIRED:
        version = active.get(component, "")
        if version != "":
            validate_version(version)
    return active


def read_state() -> dict:
    state = load_json(state_path())
    backend = state.get("backend")
    if backend is not None and not isinstance(backend, dict):
        raise ValueError(f"上一版后端记录无效：{state_path()}")
    for component in UI_REQUIRED:
        version = state.get(component, "")
        if version != "":
            validate_version(version)
    return state


def write_json_atomic(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}-", suffix=".tmp", delete=False) as handle:
            temp = Path(handle.name)
            handle.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def save_activation(active: dict, state: dict) -> None:
    existed = state_path().exists()
    old_state = read_state()
    write_json_atomic(state_path(), state)
    try:
        write_json_atomic(active_path(), active)
    except OSError:
        if existed:
            write_json_atomic(state_path(), old_state)
        else:
            state_path().unlink(missing_ok=True)
        raise


def initial_active() -> dict:
    return {
        "public": {"host": os.environ.get("CALLBACK_HOST", "").strip() or "10.238.120.190", "port": 18300},
        "backend": {"slot": "blue", "version": "current", "port": DEFAULT_BACKEND_PORTS["blue"],
                    "instanceId": "blue-current", "activationId": uuid.uuid4().hex},
        "manager": "",
        "workbench": "",
    }


@configuration_mutation
def cmd_init(args) -> int:
    read_active()
    read_state()
    if active_path().exists() and not args.force:
        print("active.json 已存在，未覆盖：", active_path())
        return 0
    with directory_lock(DATA_DIR, name="activity.lock", wait=True):
        write_json_atomic(active_path(), initial_active())
    print("已写入发布配置：", active_path())
    return 0


def cmd_status(args) -> int:
    active = read_active() if active_path().exists() else {}
    state = read_state()
    print("发布目录:", DEPLOY_DIR)
    print("数据目录:", DATA_DIR)
    print("生效配置:", json.dumps(active, ensure_ascii=False))
    print("上一版记录:", json.dumps(state, ensure_ascii=False))
    for component in ("manager", "workbench"):
        root = DEPLOY_DIR / "frontend" / component
        versions = sorted(p.name for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
        print(f"{component} 页面版本:", ", ".join(versions) or "（无）")
    for slot in SLOTS:
        marker = slot_marker(slot)
        print(f"后端槽位 {SLOT_LABELS[slot]}:", marker or "（未暂存）")
    return 0


@configuration_mutation
def cmd_stage_backend(args) -> int:
    slot_path(args.slot)
    with directory_lock(DATA_DIR, name=f"instance-{args.slot}.lock"):
        return stage_backend(args)


def stage_backend(args) -> int:
    slot, version = args.slot, validate_version(args.version)
    source = Path(args.release_dir).resolve()
    target = slot_path(slot)
    archive = version_path(DEPLOY_DIR / "backend", version)
    entries = ["server", "static", "excel", *BACKEND_ROOT_RESOURCES]
    if (source / "XiakeAgent.exe").is_file():
        if not (source / "_internal").is_dir():
            raise ValueError("EXE 发布包缺少 _internal 运行库")
        entries.extend(["XiakeAgent.exe", "_internal"])
        if (source / "release-manifest.json").is_file():
            entries.append("release-manifest.json")
    # release-dir 可以是项目根目录，仅实际复制的入口不能与目标重叠。
    for name in entries:
        check_copy_paths(source / name, target, archive)
    active = read_active()
    read_state()
    if active["backend"]["slot"] == slot:
        raise ValueError(f"槽位 {SLOT_LABELS[slot]} 当前生效，禁止覆盖；请 stage-backend 到另一个槽位")
    if archive.exists():
        raise ValueError(f"后端版本已归档，禁止覆盖：{archive}；请使用新版本号")
    for candidate in SLOTS:
        if slot_marker(candidate).get("version") == version:
            raise ValueError(f"后端版本 {version} 已存在于槽位 {SLOT_LABELS[candidate]}；请使用新版本号")
    validate_backend(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    archive.parent.mkdir(parents=True, exist_ok=True)
    # 临时目录位于槽位同级，全部复制和校验完成后才发布到最终路径。
    with tempfile.TemporaryDirectory(prefix=".stage-backend-", dir=target.parent) as temp:
        temp_root = Path(temp)
        prepared = temp_root / "slot"
        prepared.mkdir()
        for name in entries:
            if (source / name).is_dir():
                shutil.copytree(source / name, prepared / name,
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            else:
                shutil.copy2(source / name, prepared / name)
        marker = {"version": version, "slot": slot, "stagedAt": int(time.time())}
        write_json_atomic(prepared / "slot.json", marker)
        validate_backend(prepared)
        with tempfile.TemporaryDirectory(prefix=".stage-archive-", dir=archive.parent) as archive_temp:
            prepared_archive = Path(archive_temp) / "release"
            shutil.copytree(prepared, prepared_archive)
            validate_backend(prepared_archive)
            # 旧槽位留在托管临时目录外，恢复失败时也可由操作者找回。
            backup = target.parent / f".{slot}-previous-{temp_root.name}"
            had_target = target.exists()
            if had_target:
                target.rename(backup)
            try:
                prepared.rename(target)
                prepared_archive.rename(archive)
            except OSError:
                if target.exists():
                    shutil.rmtree(target)
                if had_target:
                    backup.rename(target)
                raise
            if had_target:
                shutil.rmtree(backup)
    print("已暂存后端到槽位", SLOT_LABELS[slot], "版本", version, "目录:", target)
    return 0


def check_backend_health(slot: str, version: str, instance_id: str | None = None) -> None:
    expected = instance_id or f"{slot}-{version}"
    connection = HTTPConnection("127.0.0.1", DEFAULT_BACKEND_PORTS[slot], timeout=5)
    try:
        connection.request("GET", "/health")
        response = connection.getresponse()
        health = json.loads(response.read())
        if response.status != 200 or not isinstance(health, dict) or health.get("ok") is not True:
            raise ValueError("健康接口未返回成功状态")
        if health.get("instanceId") != expected:
            raise ValueError(f"健康接口的 instanceId 与预期 {expected} 不一致")
        data_dir = health.get("dataDir")
        if not isinstance(data_dir, str) or not data_dir or Path(data_dir).resolve() != DATA_DIR.resolve():
            raise ValueError(f"目标后端的数据目录与 {DATA_DIR} 不一致")
    except (OSError, ValueError, HTTPException) as exc:
        raise RuntimeError(
            f"目标槽位 {SLOT_LABELS[slot]}（{version}）健康检查失败：{exc}。"
            f"请先以 QIMU_INSTANCE_ID={expected} 和相同 QIMU_DATA_DIR 启动该槽位，再重试切换。"
        ) from exc
    finally:
        connection.close()


@configuration_mutation
def cmd_activate_backend(args) -> int:
    target = validate_version(args.slot_or_version)
    with directory_lock(DATA_DIR, name="activity.lock", wait=True):
        active = read_active()
        state = read_state()
        previous = active["backend"]
        slot = target
        if target in SLOTS:
            marker = validate_slot(target)
            version = marker["version"]
        else:
            slot = next((candidate for candidate in SLOTS
                         if slot_marker(candidate).get("version") == target), None)
            if slot is None:
                raise ValueError(f"找不到暂存的后端版本 {target}；请先 stage-backend 到非当前槽位")
            validate_slot(slot, target)
            version = target
        check_backend_health(slot, version)
        if previous.get("slot") == slot and previous.get("version") == version:
            previous["activationId"] = uuid.uuid4().hex
            write_json_atomic(active_path(), active)
            print("已重新激活当前后端：", json.dumps(previous, ensure_ascii=False))
            return 0
        port = DEFAULT_BACKEND_PORTS[slot]
        new_backend = {"slot": slot, "version": version, "port": port,
                       "instanceId": f"{slot}-{version}", "activationId": uuid.uuid4().hex}
        state["backend"] = previous
        state["updatedAt"] = int(time.time())
        active["backend"] = new_backend
        save_activation(active, state)
    print("已把 active.json 切到后端：", json.dumps(new_backend, ensure_ascii=False))
    print("槽位目录:", slot_path(slot), "端口:", port)
    print("目标后端健康检查已通过，已等待在途操作完成并切换；旧槽位保留运行，可随时回退。")
    return 0


@configuration_mutation
def cmd_stage_ui(args) -> int:
    component, version = args.component, validate_version(args.version)
    if component not in UI_REQUIRED:
        raise ValueError("页面组件只能是 manager/workbench")
    source = Path(args.static_dir).resolve()
    target = version_path(DEPLOY_DIR / "frontend" / component, version)
    check_copy_paths(source, target)
    read_active()
    read_state()
    if target.exists():
        raise ValueError(f"页面版本已存在，禁止覆盖：{target}；请使用新版本号")
    require_files(source, UI_REQUIRED[component])
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".stage-ui-", dir=target.parent) as temp:
        prepared = Path(temp) / "static"
        shutil.copytree(source, prepared, ignore=shutil.ignore_patterns("*.pyc", "__pycache__"))
        require_files(prepared, UI_REQUIRED[component])
        prepared.rename(target)
    print("已暂存页面", component, version, "目录:", target)
    return 0


@configuration_mutation
def cmd_activate_ui(args) -> int:
    component, version = args.component, validate_version(args.version)
    if component not in UI_REQUIRED:
        raise ValueError("页面组件只能是 manager/workbench")
    target = version_path(DEPLOY_DIR / "frontend" / component, version)
    require_files(target, UI_REQUIRED[component])
    active = read_active()
    state = read_state()
    if active.get(component) == version:
        print("页面已经是这个版本，无需切换：", component, version)
        return 0
    if active.get(component):
        state[component] = active[component]
        state["updatedAt"] = int(time.time())
    active[component] = version
    save_activation(active, state)
    print("已切换", component, "页面版本 ->", version, "（网关自动读取，无需重启）")
    return 0


@configuration_mutation
def cmd_rollback(args) -> int:
    component = args.component
    if component not in ("backend", *UI_REQUIRED):
        raise ValueError("回退组件只能是 backend/manager/workbench")
    # UI 可以在线切换，后端回退等在途操作完成后在 activity.lock 内切换。
    if component == "backend":
        with directory_lock(DATA_DIR, name="activity.lock", wait=True):
            active = read_active()
            previous = read_state().get("backend")
            if not isinstance(previous, dict) or not previous:
                raise ValueError("没有可回退的后端版本")
            slot, version = previous.get("slot"), previous.get("version")
            try:
                validate_version(version)
                validate_slot(slot, version)
                if previous.get("port") != DEFAULT_BACKEND_PORTS[slot]:
                    raise ValueError("上一版记录的槽位与端口不匹配")
                if not isinstance(previous.get("instanceId"), str) or not previous["instanceId"]:
                    raise ValueError("上一版记录缺少 instanceId")
            except (ValueError, OSError) as exc:
                raise ValueError(
                    f"拒绝回退后端：{exc}。上一槽位可能已覆盖或不完整，active.json 未更改。"
                    f"请从 {DEPLOY_DIR / 'backend'} 的原版归档取出发布包，使用新版本号 stage-backend 到非当前槽位，"
                    "再 activate-backend；或先核对备份与槽位记录并修复后重试。"
                ) from exc
            check_backend_health(slot, version, previous["instanceId"])
            previous = {**previous, "activationId": uuid.uuid4().hex}
            active["backend"] = previous
            write_json_atomic(active_path(), active)
        print("已回退后端 ->", json.dumps(previous, ensure_ascii=False))
        print("目标后端健康检查已通过，已等待在途操作完成并回退；另一槽位保留运行。代码回退不保证数据库降级兼容。")
    else:
        active = read_active()
        previous = read_state().get(component)
        if not isinstance(previous, str) or not previous:
            raise ValueError("没有可回退的页面版本")
        target = version_path(DEPLOY_DIR / "frontend" / component, previous)
        require_files(target, UI_REQUIRED[component])
        active[component] = previous
        write_json_atomic(active_path(), active)
        print("已回退", component, "->", previous, "（网关自动读取，无需重启）")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="新AI客服红绿发布管理")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="写入初始 active.json")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("status", help="查看已发布版本和当前生效配置")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("stage-backend", help="把后端代码复制到 red（CLI blue）或 green 槽位并归档版本")
    p.add_argument("slot", choices=SLOTS)
    p.add_argument("version")
    p.add_argument("release_dir")
    p.set_defaults(func=cmd_stage_backend)

    p = sub.add_parser("activate-backend", help="把网关切换到指定槽位或版本")
    p.add_argument("slot_or_version")
    p.set_defaults(func=cmd_activate_backend)

    p = sub.add_parser("stage-ui", help="把页面静态目录复制为指定版本")
    p.add_argument("component", choices=("manager", "workbench"))
    p.add_argument("version")
    p.add_argument("static_dir")
    p.set_defaults(func=cmd_stage_ui)

    p = sub.add_parser("activate-ui", help="切换管理中台或工作台页面版本（热生效）")
    p.add_argument("component", choices=("manager", "workbench"))
    p.add_argument("version")
    p.set_defaults(func=cmd_activate_ui)

    p = sub.add_parser("rollback", help="回退到上一版")
    p.add_argument("component", choices=("backend", "manager", "workbench"))
    p.set_defaults(func=cmd_rollback)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"发布操作失败：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

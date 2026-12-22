"""Console entry point for source runs and the XiakeAgent onedir release."""
from __future__ import annotations

import argparse
import json
import multiprocessing
import os
from pathlib import Path
import sys


USER_CONFIG = {
    "config_name": "XiakeAgent.json",
    "host": "127.0.0.1",
    "gateway_port": 18300,
    "backend_port": 18301,
}


def application_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def common_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    parser.add_argument("--config", help="JSON config, defaults to adjacent XiakeAgent.json")
    parser.add_argument("--data-dir", help="Persistent data directory")
    parser.add_argument("--deploy-dir", help="Publication directory containing active.json")
    parser.add_argument("--public-url", help="Public gateway URL")
    parser.add_argument("--log-file", help="Append UTF-8 stdout/stderr to this file")
    return parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="XiakeAgent console gateway, backend and release management",
        parents=[common_parser()],
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for role in ("gateway", "backend"):
        service = sub.add_parser(role, parents=[common_parser()], argument_default=argparse.SUPPRESS)
        service.add_argument("--host", help="Listen address, default 127.0.0.1")
        service.add_argument("--port", type=int, help="Listen port")
        if role == "backend":
            service.add_argument("--instance-id", help="blue-VERSION or green-VERSION")
            service.add_argument("--trust-gateway", action=argparse.BooleanOptionalAction,
                                 help="Accept loopback gateway client-IP forwarding")
    sub.add_parser("initialize-data", parents=[common_parser()],
                   help="Initialize schema and static migrations without starting services")
    deploy = sub.add_parser("deploy", add_help=False, parents=[common_parser()],
                            help="Forward remaining arguments to server.deploy")
    deploy.add_argument("deploy_args", nargs=argparse.REMAINDER)
    return parser


def read_config(args: argparse.Namespace) -> tuple[dict, Path]:
    explicit = getattr(args, "config", None)
    path = Path(explicit).resolve() if explicit else application_dir() / USER_CONFIG["config_name"]
    if not explicit and not path.exists():
        return {}, application_dir()
    try:
        config = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise ValueError("Unable to read JSON configuration") from None
    if not isinstance(config, dict):
        raise ValueError("Configuration must be a JSON object")
    section = config.get(args.command, {})
    if not isinstance(section, dict):
        raise ValueError("Command configuration must be a JSON object")
    return {**config, **section}, path.parent


def configured_value(args: argparse.Namespace, config: dict, name: str):
    value = getattr(args, name, config.get(name))
    if value is not None and not isinstance(value, (str, int, bool)):
        raise ValueError("Configuration options must contain scalar values")
    return value


def configure_environment(args: argparse.Namespace, config: dict, base: Path) -> None:
    for name, variable in (("data_dir", "QIMU_DATA_DIR"), ("deploy_dir", "QIMU_DEPLOY_DIR")):
        value = configured_value(args, config, name)
        if value is not None:
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Directory configuration must contain a nonempty path")
            path = Path(value)
            path_base = Path.cwd() if hasattr(args, name) else base
            os.environ[variable] = str((path_base / path).resolve())
        elif not os.environ.get(variable):
            folder = "data" if name == "data_dir" else "deploy"
            os.environ[variable] = str(application_dir() / folder)
    public_url = configured_value(args, config, "public_url")
    if public_url is not None:
        if not isinstance(public_url, str):
            raise ValueError("Public URL configuration must be text")
        os.environ["QIMU_PUBLIC_URL"] = public_url.rstrip("/")
    if args.command == "backend":
        instance_id = configured_value(args, config, "instance_id")
        if instance_id is not None:
            if not isinstance(instance_id, str):
                raise ValueError("Instance ID configuration must be text")
            os.environ["QIMU_INSTANCE_ID"] = instance_id
        trust = configured_value(args, config, "trust_gateway")
        if trust is not None:
            if not isinstance(trust, bool):
                raise ValueError("trust_gateway configuration must be a JSON boolean")
            os.environ["QIMU_TRUST_GATEWAY"] = "1" if trust else "0"


def configure_log(args: argparse.Namespace, config: dict, base: Path) -> None:
    value = configured_value(args, config, "log_file")
    if value is None:
        return
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Log file configuration must contain a nonempty path")
    path_base = Path.cwd() if hasattr(args, "log_file") else base
    path = (path_base / value).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = path.open("a", encoding="utf-8", buffering=1)
    sys.stdout = stream
    sys.stderr = stream


def initialize_data() -> int:
    # Import only the database and static migrations. Importing main would create
    # application state and expose its lifespan/recovery entry points here.
    from server.assets_api import import_table_assets
    from server.db import Database
    from server.quick_input_api import migrate_from_settings
    from server.runtime_paths import CODE_DIR, DB_PATH, BackendLock, DATA_DIR

    with BackendLock(DATA_DIR, "activity.lock"):
        db = Database(DB_PATH)
        db.initialize(CODE_DIR / "server" / "schema.sql")
        migrate_from_settings(db)
        import_table_assets(db)
    print("Data schema and static migrations initialized.")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Extract shared flags first so deploy can pass through its own --help and
    # positional arguments, and shared flags work on either side of the command.
    common, remaining = common_parser().parse_known_args(argv)
    if remaining and remaining[0] == "deploy":
        args = argparse.Namespace(command="deploy", deploy_args=remaining[1:])
    else:
        args = build_parser().parse_args(remaining)
    vars(args).update(vars(common))
    config, base = read_config(args)
    configure_log(args, config, base)
    configure_environment(args, config, base)
    if args.command == "deploy":
        from server.deploy import main as deploy_main
        return deploy_main(args.deploy_args)
    if args.command == "initialize-data":
        return initialize_data()

    host = configured_value(args, config, "host") or os.environ.get("HOST") or USER_CONFIG["host"]
    default_port = USER_CONFIG[f"{args.command}_port"]
    port = configured_value(args, config, "port")
    port = int(port if port is not None else os.environ.get("PORT") or default_port)
    if not isinstance(host, str) or not 1 <= port <= 65535:
        raise ValueError("Invalid listen address or port")
    os.environ["PORT"] = str(port)
    if args.command == "gateway":
        os.environ["GATEWAY_PORT"] = str(port)
    # All environment settings must be in place before loading either app.
    import uvicorn
    module = "server.gateway:app" if args.command == "gateway" else "server.main:app"
    uvicorn.run(module, host=host, port=port, log_level="info", reload=False,
                workers=1, proxy_headers=False)
    return 0


if __name__ == "__main__":
    multiprocessing.freeze_support()
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError) as exc:
        # Configuration can contain credentials. Never include its contents or
        # exception values in launcher diagnostics.
        print(f"XiakeAgent startup failed ({type(exc).__name__}). Check configuration and console logs.",
              file=sys.stderr)
        raise SystemExit(2)

"""Build a clean Windows console onedir release without reading live data/config."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


USER_CONFIG = {
    "name": "XiakeAgent",
    "release_name": "release-20261221",
}
SOURCE_ROOT = Path(__file__).resolve().parent
RESOURCE_SUFFIXES = {
    "server": {".py", ".sql"},
    "static": {".html", ".js", ".css", ".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".woff", ".woff2", ".ttf"},
    "excel": {".xlsx"},
}
REQUIRED_ROOT_FILES = ("silk_v3_decoder.exe",)
HIDDEN_IMPORTS = (
    "uvicorn.logging", "uvicorn.loops.auto", "uvicorn.loops.asyncio",
    "uvicorn.protocols.http.auto", "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.http.httptools_impl", "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl", "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
)


def copy_resources(source: Path, target: Path) -> None:
    for name in REQUIRED_ROOT_FILES:
        path = source / name
        if not path.is_file():
            raise RuntimeError(f"Missing required root resource: {name}")
        shutil.copy2(path, target / name)
    for folder, suffixes in RESOURCE_SUFFIXES.items():
        root = source / folder
        if not root.is_dir():
            raise RuntimeError(f"Missing required resource directory: {folder}")
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root)
            if any(part.startswith(".") or part == "__pycache__" for part in relative.parts):
                continue
            if path.is_file() and path.suffix.lower() in suffixes:
                destination = target / folder / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, destination)


def file_inventory(root: Path) -> list[dict]:
    files = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            with path.open("rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
            files.append({
                "path": path.relative_to(root).as_posix(),
                "size": path.stat().st_size,
                "sha256": digest,
            })
    return files


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Build the XiakeAgent Windows console onedir release")
    parser.add_argument("--output", type=Path, help="New output directory, defaults to build/release-20261221")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if sys.platform != "win32":
        raise RuntimeError("Build this Windows executable with a Windows Python interpreter")
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    output = args.output or SOURCE_ROOT / "build" / USER_CONFIG["release_name"]
    if not args.output and output.exists():
        output = output.with_name(f"{USER_CONFIG['release_name']}-{timestamp}")
    output = output.resolve()
    if output.exists():
        raise FileExistsError("Output already exists. Choose a new release directory.")
    try:
        output.relative_to(SOURCE_ROOT)
    except ValueError:
        raise ValueError("Release output must be inside this project") from None
    workspace = SOURCE_ROOT / "build" / f"pyinstaller-{timestamp}"
    snapshot = workspace / "input"
    snapshot.mkdir(parents=True)
    copy_resources(SOURCE_ROOT, snapshot)
    shutil.copy2(SOURCE_ROOT / "launcher.py", snapshot / "launcher.py")
    source_files = file_inventory(snapshot)
    command = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir",
        "--console", "--noupx", "--name", USER_CONFIG["name"],
        "--contents-directory", "_internal", "--paths", str(snapshot),
        "--distpath", str(workspace / "dist"), "--workpath", str(workspace / "work"),
        "--specpath", str(workspace), "--collect-submodules", "server",
        "--add-data", f"{snapshot / 'server' / 'schema.sql'};server",
        "--add-data", f"{snapshot / 'static'};static",
        "--add-data", f"{snapshot / 'excel'};excel",
        "--add-binary", f"{snapshot / 'silk_v3_decoder.exe'};.",
    ]
    for module in HIDDEN_IMPORTS:
        command.extend(["--hidden-import", module])
    # Conda's Python extensions load libraries from Library/bin. A direct call
    # to python.exe does not activate that directory in the build shell.
    build_env = os.environ.copy()
    library_dir = Path(sys.prefix) / "Library" / "bin"
    if library_dir.is_dir():
        build_env["PATH"] = str(library_dir) + os.pathsep + build_env.get("PATH", "")
        for name in ("sqlite3.dll", "ffi-8.dll", "libexpat.dll", "liblzma.dll", "libbz2.dll"):
            library = library_dir / name
            if library.is_file():
                command.extend(["--add-binary", f"{library};."])
    command.append(str(snapshot / "launcher.py"))
    print("Building isolated source snapshot:", snapshot, flush=True)
    subprocess.run(command, cwd=snapshot, env=build_env, check=True)
    shutil.move(str(workspace / "dist" / USER_CONFIG["name"]), output)
    # Deploy stage-backend validates and copies these source directories. The
    # frozen application imports its bundled PYZ modules from _internal.
    copy_resources(snapshot, output)
    shutil.copy2(snapshot / "launcher.py", output / "launcher.py")
    files = file_inventory(output)
    manifest = {
        "name": USER_CONFIG["name"],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "python": sys.version,
        "dependencies": {name: version(name) for name in (
            "pyinstaller", "fastapi", "starlette", "uvicorn", "httpx", "openpyxl", "pydantic",
        )},
        "layout": "onedir-console",
        "release_rule": "Each release owns its XiakeAgent.exe and complete _internal directory. Start the executable from the matching release when changing backend versions. Staged server source alone does not replace bundled PYZ modules.",
        "config": {
            "default_file": "XiakeAgent.json next to XiakeAgent.exe (optional)",
            "keys": ["data_dir", "deploy_dir", "public_url", "host", "port", "instance_id", "trust_gateway", "log_file"],
            "sections": ["gateway", "backend", "initialize-data", "deploy"],
            "precedence": "CLI > command section > root config > environment > executable-adjacent defaults",
            "relative_paths": "Config paths are relative to its JSON file. CLI paths are relative to the current working directory.",
        },
        "source_files": source_files,
        "total_file_bytes": sum(item["size"] for item in files),
        "files": files,
    }
    (output / "release-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    print("Release:", output)
    print("Executable SHA256:", next(item["sha256"] for item in files if item["path"] == "XiakeAgent.exe"))
    print("File bytes (excluding manifest):", manifest["total_file_bytes"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

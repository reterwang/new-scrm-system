"""内网资产凭据以明文 JSON 保存，兼容读取历史用户加密文件。"""
from __future__ import annotations

import ctypes
import json
import os
import sys
import tempfile
import threading
from pathlib import Path


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _to_blob(data: bytes) -> tuple[_Blob, ctypes.Array]:
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    return _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))), buffer


def _from_blob(blob: _Blob) -> bytes:
    try:
        return ctypes.string_at(blob.pbData, blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob.pbData)


def protect(data: bytes) -> bytes:
    """加密。非 Windows 系统不加密。"""
    if os.name != "nt":
        return b"plain-v1:" + data
    source, buffer = _to_blob(data)
    target = _Blob()
    if not ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(source), "新AI客服 密钥", None, None, None, 0, ctypes.byref(target)
    ):
        raise OSError("CryptProtectData failed")
    del buffer
    return _from_blob(target)


def unprotect(data: bytes) -> bytes:
    """解密。非 Windows 系统上保存的明文也能读取。"""
    if data.startswith(b"plain-v1:"):
        return data[len(b"plain-v1:"):]
    if os.name != "nt":
        raise OSError("加密的密钥只能在 Windows 上读取")
    source, buffer = _to_blob(data)
    target = _Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(source), None, None, None, None, 0, ctypes.byref(target)
    ):
        raise OSError("CryptUnprotectData failed")
    del buffer
    return _from_blob(target)


_store_lock = threading.RLock()


class SecretStore:
    """一个独立 JSON 文件保存资产凭据，历史格式由原运行用户兼容读取。"""

    def __init__(self, path: Path):
        self.path = Path(path)

    def _load(self) -> dict[str, str]:
        source = self.path
        if not source.exists():
            source = source.with_name("secrets.bin")
            if not source.exists():
                return {}
        data = source.read_bytes()
        if not data.lstrip().startswith(b"{"):
            data = unprotect(data)
        values = json.loads(data.decode("utf-8-sig"))
        if not isinstance(values, dict):
            raise ValueError("资产凭据文件格式无效")
        return {str(k): str(v) for k, v in values.items() if v}

    def _save(self, values: dict[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                             prefix=".secrets-", suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(values, handle, ensure_ascii=False, sort_keys=True, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def get(self, name: str) -> str:
        with _store_lock:
            return self._load().get(name, "")

    def has(self, name: str) -> bool:
        return bool(self.get(name))

    def set(self, name: str, value: str) -> None:
        with _store_lock:
            values = self._load()
            if value:
                values[name] = value
            else:
                values.pop(name, None)
            self._save(values)

    def export_plaintext(self, destination: Path) -> int:
        """由当前运行用户迁移到独立数据目录，只返回迁移条数。"""
        with _store_lock:
            target = SecretStore(destination)
            if target.path.exists():
                raise FileExistsError("目标凭据文件已经存在")
            values = self._load()
            target._save(values)
            return len(values)

    def remove(self, name: str) -> None:
        self.set(name, "")

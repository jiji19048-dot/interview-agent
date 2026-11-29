"""Local model configuration with Windows user-scoped secret protection."""

import base64
from contextlib import contextmanager
from contextvars import ContextVar
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import tempfile
from threading import RLock
from urllib.parse import urlsplit


_LOCK = RLock()
_data_root = ContextVar('model_data_root', default=None)
_snapshot = ContextVar('model_configuration_snapshot', default=None)


def scoped_configuration(data_root):
    root = Path(data_root) if data_root is not None else _data_root.get()
    frozen = _snapshot.get()
    if frozen is not None and root is not None and frozen[0] == str(root.resolve()):
        return frozen[1]
    return ModelSettingsStore(root).effective() if root is not None else None


@contextmanager
def model_data_scope(data_root):
    token = _data_root.set(Path(data_root))
    try:
        yield
    finally:
        _data_root.reset(token)


@contextmanager
def model_configuration_snapshot(data_root):
    root = str(Path(data_root).resolve())
    prior = _snapshot.get()
    if prior is not None and prior[0] == root:
        yield
        return
    token = _snapshot.set((root, ModelSettingsStore(Path(root)).effective()))
    try:
        yield
    finally:
        _snapshot.reset(token)


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _blob(data: bytes):
    buffer = ctypes.create_string_buffer(data)
    return _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte))), buffer


def _protect(data: bytes) -> bytes:
    if os.name != "nt":
        raise RuntimeError("本机模型密钥保护当前仅支持 Windows")
    source, keepalive = _blob(data)
    target = _DataBlob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    if not crypt32.CryptProtectData(ctypes.byref(source), None, None, None, None, 0x1,
                                    ctypes.byref(target)):
        raise OSError(ctypes.get_last_error(), "CryptProtectData failed")
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        ctypes.WinDLL("kernel32", use_last_error=True).LocalFree(target.pbData)


def _unprotect(data: bytes) -> bytes:
    if os.name != "nt":
        raise RuntimeError("本机模型密钥保护当前仅支持 Windows")
    source, keepalive = _blob(data)
    target = _DataBlob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    if not crypt32.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 0x1,
                                      ctypes.byref(target)):
        raise OSError(ctypes.get_last_error(), "CryptUnprotectData failed")
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        ctypes.WinDLL("kernel32", use_last_error=True).LocalFree(target.pbData)


class ModelSettingsStore:
    def __init__(self, data_root: Path):
        self.path = Path(data_root) / "model-settings.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _validate(provider: str, base_url: str, model: str) -> tuple[str, str, str]:
        provider, base_url, model = provider.strip(), base_url.strip().rstrip("/"), model.strip()
        parsed = urlsplit(base_url)
        if not provider or len(provider) > 40:
            raise ValueError("模型提供商不能为空且不超过 40 个字符")
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password:
            raise ValueError("Base URL 必须是有效的 HTTP 或 HTTPS 地址")
        if not model or len(model) > 120:
            raise ValueError("模型名称不能为空且不超过 120 个字符")
        return provider, base_url, model

    def _read(self) -> dict:
        if not self.path.exists():
            return {"provider": "deepseek", "base_url": "https://api.deepseek.com",
                    "model": "deepseek-chat", "revision": 0, "secret": None}
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            return {"provider": value["provider"], "base_url": value["base_url"],
                    "model": value["model"], "revision": int(value["revision"]),
                    "secret": value.get("secret")}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError("本机模型配置文件无法读取") from exc

    def get(self) -> dict:
        with _LOCK:
            value = self._read()
            secret = _unprotect(base64.b64decode(value["secret"], validate=True)).decode("utf-8") if value["secret"] else ""
            return {"provider": value["provider"], "base_url": value["base_url"],
                    "model": value["model"], "revision": value["revision"],
                    "configured": bool(secret), "api_key": secret}

    def effective(self, *, config_path=None) -> dict:
        from app.config import setting
        local = self.get()
        env_key = os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("INTERVIEW_BANK_API_KEY")
        fallback_url = setting('INTERVIEW_BANK_API_BASE', 'https://api.deepseek.com', config_path=config_path).rstrip('/')
        base_url = os.environ.get('INTERVIEW_BANK_API_BASE') or (local['base_url'] if local['revision'] else fallback_url)
        fallback_key = (setting('DEEPSEEK_API_KEY', config_path=config_path) or setting('INTERVIEW_BANK_API_KEY', config_path=config_path)
                        if base_url.rstrip('/') == fallback_url else '')
        api_key = env_key or local["api_key"] or fallback_key
        source = "environment" if env_key else "local" if local["api_key"] else "env_file" if api_key else "default"
        return {**local, "api_key": api_key, "configured": bool(api_key), "source": source,
                "base_url": base_url,
                "model": os.environ.get("INTERVIEW_BANK_CHAT_MODEL") or (local["model"] if local["revision"] else setting("INTERVIEW_BANK_CHAT_MODEL", local["model"], config_path=config_path))}

    def public(self, *, environment_locked: bool = False) -> dict:
        value = self.effective()
        return {key: value[key] for key in ("provider", "base_url", "model", "revision", "configured")} | {
            "source": value["source"], "locked": self.locked(),
        }

    @staticmethod
    def locked() -> bool:
        return any(os.environ.get(name) for name in ("DEEPSEEK_API_KEY", "INTERVIEW_BANK_API_KEY", "INTERVIEW_BANK_API_BASE", "INTERVIEW_BANK_CHAT_MODEL"))

    def save(self, provider: str, base_url: str, model: str, api_key: str | None = None) -> dict:
        provider, base_url, model = self._validate(provider, base_url, model)
        with _LOCK:
            effective = self.effective()
            if not api_key and effective.get('api_key') and base_url != effective['base_url'].rstrip('/'):
                raise ValueError('修改接口地址时需要填写新的 API Key，旧密钥不会发送到新地址')
            current = self._read()
            secret = current["secret"]
            if api_key:
                secret = base64.b64encode(_protect(api_key.encode("utf-8"))).decode("ascii")
            value = {"provider": provider, "base_url": base_url, "model": model,
                     "revision": current["revision"] + 1, "secret": secret}
            self._write(value)
        return self.public()

    def clear_secret(self) -> dict:
        with _LOCK:
            value = self._read()
            value["revision"] += 1
            value["secret"] = None
            self._write(value)
        return self.public()

    def _write(self, value: dict) -> None:
        encoded = json.dumps(value, ensure_ascii=True, separators=(",", ":"))
        fd, temporary = tempfile.mkstemp(prefix="model-settings-", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

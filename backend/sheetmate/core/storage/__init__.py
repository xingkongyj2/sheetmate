"""全局对象存储入口与可插拔后端工厂。

通过环境变量 `STORAGE_BACKEND` 切换：
- `local`：本地磁盘（默认，供单机运行与单元测试隔离）
- `s3` / `oss`：标准 S3 兼容协议（缤纷云 S4、顺丰云 OSS、阿里云 OSS、腾讯云 COS、华为云 OBS、MinIO）

若后续需要接入非 S3 私有协议（例如顺丰云内部定制 HTTP 接口），
调用 `register_storage_backend("sf_oss", factory)` 即可无侵入扩展。
"""

from __future__ import annotations

import os
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sheetmate.core.config.settings import settings
from sheetmate.core.storage.base import (
    OSS_SCHEME,
    REMOTE_SCHEMES,
    StorageBackend,
    StorageError,
    StorageObjectMeta,
    guess_content_type,
    is_remote_ref,
    normalize_key,
    ref_filename,
    ref_suffix,
)
from sheetmate.core.storage.local import LocalStorage
from sheetmate.core.storage.s3 import S3Config, S3Storage

BackendFactory = Callable[[], StorageBackend]

_LOCK = threading.RLock()
_INSTANCE: StorageBackend | None = None
_CUSTOM_BACKENDS: dict[str, BackendFactory] = {}


def register_storage_backend(name: str, factory: BackendFactory) -> None:
    """注册自定义存储后端（如非 S3 的私有 OSS 协议），并通过 STORAGE_BACKEND=<name> 启用。"""
    key = name.strip().lower()
    if not key:
        raise ValueError("存储后端名称不能为空")
    with _LOCK:
        _CUSTOM_BACKENDS[key] = factory


def _parse_verify_ssl(raw: str) -> bool | str:
    value = raw.strip()
    low = value.lower()
    if low in {"", "1", "true", "yes", "on"}:
        return True
    if low in {"0", "false", "no", "off"}:
        return False
    return value  # 自定义 CA 证书路径


def _parse_optional_bool(raw: str) -> bool | None:
    low = raw.strip().lower()
    if not low or low == "auto":
        return None
    if low in {"1", "true", "yes", "on"}:
        return True
    if low in {"0", "false", "no", "off"}:
        return False
    return None


def _build_s3_storage() -> S3Storage:
    addressing = settings.oss_addressing_style
    if settings.oss_force_path_style:
        addressing = "path"
    cache_dir = Path(settings.oss_local_cache_dir).expanduser() if settings.oss_local_cache_dir else None
    config = S3Config(
        endpoint_url=settings.oss_endpoint,
        bucket=settings.oss_bucket,
        access_key_id=settings.oss_access_key_id,
        secret_access_key=settings.oss_secret_access_key,
        region=settings.oss_region,
        prefix=settings.oss_prefix,
        session_token=settings.oss_session_token,
        addressing_style=addressing,
        signature_version=settings.oss_signature_version,
        verify_ssl=_parse_verify_ssl(settings.oss_verify_ssl),
        payload_signing_enabled=_parse_optional_bool(settings.oss_payload_signing),
        request_checksum_calculation=settings.oss_request_checksum,
        response_checksum_validation=settings.oss_response_checksum,
        connect_timeout=settings.oss_connect_timeout,
        read_timeout=settings.oss_read_timeout,
        max_retries=settings.oss_max_retries,
        multipart_threshold_mb=settings.oss_multipart_threshold_mb,
        multipart_chunk_mb=settings.oss_multipart_chunk_mb,
        cache_dir=cache_dir,
        cache_max_mb=settings.oss_cache_max_mb,
        meta_cache_ttl=settings.oss_meta_cache_ttl,
    )
    return S3Storage(config)


def get_storage() -> StorageBackend:
    """获取当前进程生效的对象存储实例（延迟初始化，import 时不触发网络请求）。"""
    global _INSTANCE
    if _INSTANCE is not None:
        return _INSTANCE
    with _LOCK:
        if _INSTANCE is not None:
            return _INSTANCE
        backend = (settings.storage_backend or "local").strip().lower()
        if backend in _CUSTOM_BACKENDS:
            _INSTANCE = _CUSTOM_BACKENDS[backend]()
        elif backend in {"s3", "oss"}:
            _INSTANCE = _build_s3_storage()
        elif backend == "local":
            _INSTANCE = LocalStorage(settings.data_dir)
        else:
            raise StorageError(f"不支持的 STORAGE_BACKEND={backend!r}，可选值：local / s3 / oss")
        return _INSTANCE


def set_storage(backend: StorageBackend | None) -> None:
    """替换全局存储实例（测试或显式重载配置时使用）。"""
    global _INSTANCE
    with _LOCK:
        _INSTANCE = backend


def staging_root() -> Path:
    """远端 OSS 模式下用于暂存待上传输出文件的系统临时目录（绝不写入项目 data/outputs）。"""
    base = Path(tempfile.gettempdir()) / f"sheetmate_staging_{os.getpid()}"
    base.mkdir(parents=True, exist_ok=True)
    return base


def make_upload_key(owner: str, file_id: str, filename: str) -> str:
    return normalize_key(f"uploads/{owner}/{file_id}_{filename}")


def make_output_key(owner: str, filename: str) -> str:
    return normalize_key(f"outputs/{owner}/{filename}")


def make_script_key(script_id: str, ext: str) -> str:
    clean_ext = ext.lstrip(".")
    return normalize_key(f"scripts/{script_id}.{clean_ext}")


def is_using_remote_storage() -> bool:
    return get_storage().is_remote


def materialize_ref(ref: str | Path) -> Path:
    """将 stored_path（oss://... 或本地路径）解析为可读本地文件路径。"""
    return get_storage().materialize(ref)


def ref_exists(ref: str | Path | None) -> bool:
    if not ref:
        return False
    return get_storage().exists(ref)


def ref_stat(ref: str | Path | None) -> StorageObjectMeta | None:
    if not ref:
        return None
    return get_storage().stat(ref)


def ref_bytes(ref: str | Path) -> bytes:
    return get_storage().get_bytes(ref)


def delete_ref(ref: str | Path | None) -> bool:
    if not ref:
        return False
    return get_storage().delete(ref)


def storage_health() -> dict[str, Any]:
    return get_storage().healthcheck()


__all__ = [
    "OSS_SCHEME",
    "REMOTE_SCHEMES",
    "LocalStorage",
    "S3Config",
    "S3Storage",
    "StorageBackend",
    "StorageError",
    "StorageObjectMeta",
    "delete_ref",
    "get_storage",
    "guess_content_type",
    "is_remote_ref",
    "is_using_remote_storage",
    "make_output_key",
    "make_script_key",
    "make_upload_key",
    "materialize_ref",
    "normalize_key",
    "ref_bytes",
    "ref_exists",
    "ref_filename",
    "ref_stat",
    "ref_suffix",
    "register_storage_backend",
    "set_storage",
    "staging_root",
    "storage_health",
]

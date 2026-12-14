"""S3 兼容对象存储实现。

高兼容性设计，覆盖缤纷云 S4、顺丰云 OSS（S3 兼容网关 / Ceph RGW / MinIO）、
阿里云 OSS、腾讯云 COS、华为云 OBS、火山引擎 TOS 等：
- 支持 Path-style / Virtual-hosted / Auto 寻址切换（默认 path，兼容大多数私有云与缤纷云 S4）
- 支持 Signature V4 / V2 切换（默认 s3v4）
- 支持关闭 SSL 校验或指定企业内网私有 CA 证书路径（OSS_VERIFY_SSL）
- 兼容 boto3 >= 1.36：默认将 request/response checksum 设为 when_required，防止非 AWS 网关报校验头错误
- 支持 STS 临时凭证（OSS_SESSION_TOKEN）
- 支持目录前缀隔离（OSS_PREFIX），数据库内仅保存逻辑 URI（oss://<logical_key>），切换桶或迁移云厂商无需改库
- 批量列举自动降级（ListObjectsV2 -> ListObjectsV1）、批量删除自动降级（DeleteObjects -> 逐个 DeleteObject）
- 按需落盘到 OS 临时目录的受控 LRU 缓存（自动按 ETag/大小校验与淘汰），不在业务 data 目录留存任何原件
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import secrets
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from sheetmate.core.storage.base import (
    OSS_SCHEME,
    StorageBackend,
    StorageError,
    StorageObjectMeta,
    guess_content_type,
    is_remote_ref,
    normalize_key,
    ref_filename,
)

logger = logging.getLogger(__name__)

_NOT_FOUND_CODES = frozenset({"404", "NoSuchKey", "NotFound", "NoSuchBucket"})


@dataclass(frozen=True)
class S3Config:
    endpoint_url: str
    bucket: str
    access_key_id: str
    secret_access_key: str
    region: str = "cn-east-1"
    prefix: str = ""
    session_token: str = ""
    addressing_style: str = "path"              # path | virtual | auto
    signature_version: str = "s3v4"             # s3v4 | s3
    verify_ssl: bool | str = True               # True | False | /path/to/ca.pem
    payload_signing_enabled: bool | None = None
    request_checksum_calculation: str = "when_required"
    response_checksum_validation: str = "when_required"
    connect_timeout: int = 10
    read_timeout: int = 120
    max_retries: int = 4
    multipart_threshold_mb: int = 16
    multipart_chunk_mb: int = 8
    cache_dir: Path | None = None
    cache_max_mb: int = 512
    meta_cache_ttl: float = 30.0


def _clean_endpoint(value: str) -> str:
    endpoint = str(value or "").strip().rstrip("/")
    if endpoint and "://" not in endpoint:
        endpoint = f"https://{endpoint}"
    return endpoint


def _clean_prefix(value: str) -> str:
    raw = str(value or "").strip().replace("\\", "/").strip("/")
    if not raw:
        return ""
    return normalize_key(raw)


def _error_code(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = (response.get("Error") or {}).get("Code")
        if code is not None:
            return str(code)
        status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        if status is not None:
            return str(status)
    return ""


def _http_status(exc: Exception) -> int:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        try:
            return int(status)
        except (TypeError, ValueError):
            return 0
    return 0


def _is_not_found(exc: Exception) -> bool:
    return _http_status(exc) == 404 or _error_code(exc) in _NOT_FOUND_CODES


class S3Storage(StorageBackend):
    name = "s3"
    is_remote = True

    def __init__(self, config: S3Config, *, client: Any = None) -> None:
        self.config = config
        self.endpoint_url = _clean_endpoint(config.endpoint_url)
        self.bucket = str(config.bucket or "").strip()
        self.prefix = _clean_prefix(config.prefix)
        self.region = str(config.region or "cn-east-1").strip() or "cn-east-1"
        if client is None:
            if not self.endpoint_url:
                raise StorageError("未配置 OSS_ENDPOINT，无法连接对象存储。")
            if not self.bucket:
                raise StorageError("未配置 OSS_BUCKET，无法连接对象存储。")
            if not config.access_key_id or not config.secret_access_key:
                raise StorageError("未配置 OSS_ACCESS_KEY_ID / OSS_SECRET_ACCESS_KEY，无法连接对象存储。")

        self._client = client
        self._client_lock = threading.Lock()
        self._meta_lock = threading.Lock()
        self._meta_cache: dict[str, tuple[float, StorageObjectMeta | None]] = {}
        self._file_locks_guard = threading.Lock()
        self._file_locks: dict[str, threading.Lock] = {}

        if config.cache_dir is not None:
            self._cache_dir = Path(config.cache_dir).expanduser().resolve()
        else:
            tag = hashlib.sha1(f"{self.endpoint_url}|{self.bucket}|{self.prefix}".encode("utf-8")).hexdigest()[:12]
            self._cache_dir = Path(tempfile.gettempdir()) / "sheetmate_oss_cache" / tag
        self._cache_max_bytes = max(32, int(config.cache_max_mb)) * 1024 * 1024

    def _get_client(self):
        if self._client is not None:
            return self._client
        with self._client_lock:
            if self._client is not None:
                return self._client
            import boto3
            from botocore.config import Config

            if self.config.verify_ssl is False:
                try:
                    import urllib3

                    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
                except Exception:
                    pass

            s3_opts: dict[str, Any] = {}
            style = (self.config.addressing_style or "path").strip().lower()
            if style in {"path", "virtual", "auto"}:
                s3_opts["addressing_style"] = style
            if self.config.payload_signing_enabled is not None:
                s3_opts["payload_signing_enabled"] = bool(self.config.payload_signing_enabled)

            cfg_kwargs: dict[str, Any] = {
                "signature_version": (self.config.signature_version or "s3v4").strip() or "s3v4",
                "connect_timeout": max(1, int(self.config.connect_timeout)),
                "read_timeout": max(5, int(self.config.read_timeout)),
                "retries": {"max_attempts": max(1, int(self.config.max_retries)), "mode": "standard"},
                "s3": s3_opts,
            }
            # 仅当当前 botocore 版本支持该参数时才传入，兼顾 boto3 1.35 与 1.36+。
            try:
                supported = set(inspect.signature(Config.__init__).parameters)
            except (TypeError, ValueError):
                supported = set()
            if self.config.request_checksum_calculation and "request_checksum_calculation" in supported:
                cfg_kwargs["request_checksum_calculation"] = self.config.request_checksum_calculation
            if self.config.response_checksum_validation and "response_checksum_validation" in supported:
                cfg_kwargs["response_checksum_validation"] = self.config.response_checksum_validation

            client_kwargs: dict[str, Any] = {
                "endpoint_url": self.endpoint_url,
                "region_name": self.region,
                "aws_access_key_id": self.config.access_key_id,
                "aws_secret_access_key": self.config.secret_access_key,
                "verify": self.config.verify_ssl,
                "config": Config(**cfg_kwargs),
            }
            if self.config.session_token:
                client_kwargs["aws_session_token"] = self.config.session_token
            self._client = boto3.client("s3", **client_kwargs)
            return self._client

    def _full_key(self, logical_key: str) -> str:
        clean = normalize_key(logical_key)
        return f"{self.prefix}/{clean}" if self.prefix else clean

    def _logical_from_full(self, full_key: str) -> str | None:
        clean = str(full_key or "").lstrip("/")
        if self.prefix:
            prefix_slash = f"{self.prefix}/"
            if not clean.startswith(prefix_slash):
                return None
            clean = clean[len(prefix_slash):]
        return clean or None

    def make_ref(self, key: str) -> str:
        return f"{OSS_SCHEME}{normalize_key(key)}"

    def key_from_ref(self, ref: str | Path) -> str | None:
        if is_remote_ref(ref):
            return normalize_key(str(ref))
        return None

    def _local_fallback(self, ref: str | Path) -> Path | None:
        """若传入历史本地路径而非 oss:// URI，允许只读回退以兼容迁移过渡期。"""
        if is_remote_ref(ref):
            return None
        return Path(ref)

    def _file_lock(self, key: str) -> threading.Lock:
        with self._file_locks_guard:
            return self._file_locks.setdefault(key, threading.Lock())

    def _cache_entry_dir(self, logical_key: str) -> Path:
        digest = hashlib.sha1(logical_key.encode("utf-8")).hexdigest()[:24]
        return self._cache_dir / digest

    def _cache_paths(self, logical_key: str) -> tuple[Path, Path]:
        entry_dir = self._cache_entry_dir(logical_key)
        name = Path(ref_filename(f"{OSS_SCHEME}{logical_key}")).name or "object"
        return entry_dir / name, entry_dir / ".meta.json"

    def _set_meta_cache(self, full_key: str, meta: StorageObjectMeta | None) -> None:
        if self.config.meta_cache_ttl <= 0:
            return
        with self._meta_lock:
            self._meta_cache[full_key] = (time.monotonic() + self.config.meta_cache_ttl, meta)

    def _get_meta_cache(self, full_key: str) -> tuple[bool, StorageObjectMeta | None]:
        if self.config.meta_cache_ttl <= 0:
            return False, None
        with self._meta_lock:
            hit = self._meta_cache.get(full_key)
            if hit is None:
                return False, None
            expires_at, meta = hit
            if time.monotonic() <= expires_at:
                return True, meta
            self._meta_cache.pop(full_key, None)
            return False, None

    def _remove_cached_file(self, logical_key: str) -> None:
        entry_dir = self._cache_entry_dir(logical_key)
        if entry_dir.exists():
            shutil.rmtree(entry_dir, ignore_errors=True)

    def _evict_cache_if_needed(self) -> None:
        if not self._cache_dir.exists():
            return
        entries: list[tuple[float, int, Path]] = []
        total = 0
        try:
            for sub in self._cache_dir.iterdir():
                if not sub.is_dir():
                    continue
                size = 0
                latest_atime = 0.0
                for child in sub.iterdir():
                    try:
                        st = child.stat()
                    except OSError:
                        continue
                    size += st.st_size
                    latest_atime = max(latest_atime, st.st_mtime, st.st_atime)
                total += size
                entries.append((latest_atime, size, sub))
        except OSError:
            return
        if total <= self._cache_max_bytes:
            return
        entries.sort(key=lambda item: item[0])
        target = int(self._cache_max_bytes * 0.75)
        for _, size, sub in entries:
            if total <= target:
                break
            shutil.rmtree(sub, ignore_errors=True)
            total -= size

    def invalidate_cache(self, ref: str | Path | None = None) -> None:
        if ref is None:
            with self._meta_lock:
                self._meta_cache.clear()
            if self._cache_dir.exists():
                shutil.rmtree(self._cache_dir, ignore_errors=True)
            return
        logical = self.key_from_ref(ref)
        if logical is None:
            return
        full_key = self._full_key(logical)
        with self._meta_lock:
            self._meta_cache.pop(full_key, None)
        with self._file_lock(logical):
            self._remove_cached_file(logical)

    def put_bytes(self, key: str, data: bytes, *, content_type: str | None = None) -> str:
        logical = normalize_key(key)
        full_key = self._full_key(logical)
        ctype = content_type or guess_content_type(logical)
        client = self._get_client()
        try:
            resp = client.put_object(Bucket=self.bucket, Key=full_key, Body=data, ContentType=ctype)
        except Exception as exc:
            raise StorageError(f"上传对象到 OSS 失败（{logical}）：{exc}") from exc
        etag = str((resp or {}).get("ETag") or "").strip('"')
        meta = StorageObjectMeta(size=len(data), mtime_ns=time.time_ns(), etag=etag, content_type=ctype)
        self._set_meta_cache(full_key, meta)
        with self._file_lock(logical):
            self._remove_cached_file(logical)
        return self.make_ref(logical)

    def put_file(self, key: str, source_path: Path, *, content_type: str | None = None) -> str:
        source = Path(source_path)
        if not source.is_file():
            raise StorageError(f"待上传本地文件不存在：{source}")
        size = source.stat().st_size
        logical = normalize_key(key)
        full_key = self._full_key(logical)
        ctype = content_type or guess_content_type(logical)
        threshold = max(1, int(self.config.multipart_threshold_mb)) * 1024 * 1024
        client = self._get_client()
        etag = ""
        try:
            if size <= threshold:
                with source.open("rb") as stream:
                    resp = client.put_object(Bucket=self.bucket, Key=full_key, Body=stream, ContentType=ctype)
                etag = str((resp or {}).get("ETag") or "").strip('"')
            else:
                from boto3.s3.transfer import TransferConfig

                transfer = TransferConfig(
                    multipart_threshold=threshold,
                    multipart_chunksize=max(5, int(self.config.multipart_chunk_mb)) * 1024 * 1024,
                    max_concurrency=4,
                )
                client.upload_file(
                    str(source),
                    self.bucket,
                    full_key,
                    ExtraArgs={"ContentType": ctype},
                    Config=transfer,
                )
                head = self._head_object_uncached(full_key)
                if head is not None:
                    etag = head.etag
        except Exception as exc:
            raise StorageError(f"上传文件到 OSS 失败（{logical}）：{exc}") from exc
        meta = StorageObjectMeta(size=size, mtime_ns=time.time_ns(), etag=etag, content_type=ctype)
        self._set_meta_cache(full_key, meta)
        with self._file_lock(logical):
            self._remove_cached_file(logical)
        return self.make_ref(logical)

    def _head_object_uncached(self, full_key: str) -> StorageObjectMeta | None:
        client = self._get_client()
        try:
            resp = client.head_object(Bucket=self.bucket, Key=full_key)
        except Exception as exc:
            if _is_not_found(exc):
                return None
            raise StorageError(f"查询 OSS 对象元数据失败（{full_key}）：{exc}") from exc
        size = int(resp.get("ContentLength") or 0)
        last_modified = resp.get("LastModified")
        mtime_ns = int(last_modified.timestamp() * 1_000_000_000) if last_modified is not None else 0
        etag = str(resp.get("ETag") or "").strip('"')
        ctype = str(resp.get("ContentType") or "")
        return StorageObjectMeta(size=size, mtime_ns=mtime_ns, etag=etag, content_type=ctype)

    def stat(self, ref: str | Path) -> StorageObjectMeta | None:
        local = self._local_fallback(ref)
        if local is not None:
            try:
                st = local.stat()
                return StorageObjectMeta(size=st.st_size, mtime_ns=st.st_mtime_ns)
            except OSError:
                return None
        logical = normalize_key(str(ref))
        full_key = self._full_key(logical)
        hit, cached = self._get_meta_cache(full_key)
        if hit:
            return cached
        meta = self._head_object_uncached(full_key)
        self._set_meta_cache(full_key, meta)
        return meta

    def exists(self, ref: str | Path) -> bool:
        local = self._local_fallback(ref)
        if local is not None:
            return local.is_file()
        try:
            return self.stat(ref) is not None
        except StorageError:
            return False

    def get_bytes(self, ref: str | Path) -> bytes:
        local = self._local_fallback(ref)
        if local is not None:
            return local.read_bytes()
        logical = normalize_key(str(ref))
        full_key = self._full_key(logical)
        client = self._get_client()
        try:
            resp = client.get_object(Bucket=self.bucket, Key=full_key)
            body = resp["Body"]
            try:
                return body.read()
            finally:
                body.close()
        except Exception as exc:
            if _is_not_found(exc):
                self._set_meta_cache(full_key, None)
                raise FileNotFoundError(f"OSS 对象不存在：{ref}") from exc
            raise StorageError(f"读取 OSS 对象失败（{logical}）：{exc}") from exc

    def download_to(self, ref: str | Path, target_path: Path) -> Path:
        local = self._local_fallback(ref)
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if local is not None:
            if local.resolve() != target.resolve():
                shutil.copyfile(local, target)
            return target
        logical = normalize_key(str(ref))
        full_key = self._full_key(logical)
        client = self._get_client()
        tmp = target.with_name(f".{target.name}.{secrets.token_hex(6)}.tmp")
        try:
            resp = client.get_object(Bucket=self.bucket, Key=full_key)
            body = resp["Body"]
            try:
                with tmp.open("wb") as stream:
                    shutil.copyfileobj(body, stream, length=1024 * 1024)
            finally:
                body.close()
            os.replace(tmp, target)
            etag = str(resp.get("ETag") or "").strip('"')
            last_modified = resp.get("LastModified")
            mtime_ns = int(last_modified.timestamp() * 1_000_000_000) if last_modified is not None else time.time_ns()
            self._set_meta_cache(
                full_key,
                StorageObjectMeta(
                    size=target.stat().st_size,
                    mtime_ns=mtime_ns,
                    etag=etag,
                    content_type=str(resp.get("ContentType") or ""),
                ),
            )
            return target
        except Exception as exc:
            tmp.unlink(missing_ok=True)
            if _is_not_found(exc):
                self._set_meta_cache(full_key, None)
                raise FileNotFoundError(f"OSS 对象不存在：{ref}") from exc
            raise StorageError(f"下载 OSS 对象失败（{logical}）：{exc}") from exc

    def materialize(self, ref: str | Path) -> Path:
        local = self._local_fallback(ref)
        if local is not None:
            if not local.is_file():
                raise FileNotFoundError(f"文件不存在：{local}")
            return local
        logical = normalize_key(str(ref))
        full_key = self._full_key(logical)
        meta = self.stat(ref)
        if meta is None:
            raise FileNotFoundError(f"OSS 对象不存在：{ref}")
        data_path, meta_path = self._cache_paths(logical)
        if self._cache_matches(data_path, meta_path, meta):
            try:
                os.utime(data_path, None)
            except OSError:
                pass
            return data_path
        with self._file_lock(logical):
            if self._cache_matches(data_path, meta_path, meta):
                return data_path
            data_path.parent.mkdir(parents=True, exist_ok=True)
            self.download_to(ref, data_path)
            latest = self.stat(ref) or meta
            meta_payload = {"etag": latest.etag, "size": latest.size, "mtime_ns": latest.mtime_ns}
            tmp_meta = meta_path.with_name(f".meta.{secrets.token_hex(6)}.tmp")
            try:
                tmp_meta.write_text(json.dumps(meta_payload), encoding="utf-8")
                os.replace(tmp_meta, meta_path)
            finally:
                tmp_meta.unlink(missing_ok=True)
            self._evict_cache_if_needed()
            return data_path

    @staticmethod
    def _cache_matches(data_path: Path, meta_path: Path, remote: StorageObjectMeta) -> bool:
        if not data_path.is_file() or not meta_path.is_file():
            return False
        try:
            saved = json.loads(meta_path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict):
                return False
            if data_path.stat().st_size != remote.size:
                return False
            if remote.etag and saved.get("etag") != remote.etag:
                return False
            if not remote.etag and remote.mtime_ns and saved.get("mtime_ns") != remote.mtime_ns:
                return False
            return saved.get("size") == remote.size
        except (OSError, json.JSONDecodeError):
            return False

    def delete(self, ref: str | Path) -> bool:
        local = self._local_fallback(ref)
        if local is not None:
            try:
                existed = local.exists()
                local.unlink(missing_ok=True)
                return existed
            except OSError:
                return False
        logical = normalize_key(str(ref))
        full_key = self._full_key(logical)
        client = self._get_client()
        try:
            client.delete_object(Bucket=self.bucket, Key=full_key)
        except Exception as exc:
            if not _is_not_found(exc):
                raise StorageError(f"删除 OSS 对象失败（{logical}）：{exc}") from exc
        self._set_meta_cache(full_key, None)
        with self._file_lock(logical):
            self._remove_cached_file(logical)
        return True

    def list_keys(self, prefix: str = "") -> list[str]:
        clean = _clean_prefix(prefix)
        full_prefix = f"{self.prefix}/{clean}" if (self.prefix and clean) else (self.prefix or clean)
        if full_prefix and not full_prefix.endswith("/"):
            full_prefix += "/"
        client = self._get_client()
        keys: list[str] = []
        try:
            token: str | None = None
            while True:
                kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": full_prefix, "MaxKeys": 1000}
                if token:
                    kwargs["ContinuationToken"] = token
                resp = client.list_objects_v2(**kwargs)
                for item in resp.get("Contents") or []:
                    logical = self._logical_from_full(item.get("Key", ""))
                    if logical:
                        keys.append(logical)
                if not resp.get("IsTruncated"):
                    break
                token = resp.get("NextContinuationToken")
                if not token:
                    break
        except Exception as exc:
            # 部分老旧私有化 S3 网关仅实现 ListObjects V1，自动降级兼容。
            if _error_code(exc) not in {"NotImplemented", "InvalidArgument"} and _http_status(exc) != 501:
                raise StorageError(f"列举 OSS 对象失败（{prefix}）：{exc}") from exc
            keys.clear()
            marker: str | None = None
            while True:
                kwargs = {"Bucket": self.bucket, "Prefix": full_prefix, "MaxKeys": 1000}
                if marker:
                    kwargs["Marker"] = marker
                resp = client.list_objects(**kwargs)
                contents = resp.get("Contents") or []
                for item in contents:
                    logical = self._logical_from_full(item.get("Key", ""))
                    if logical:
                        keys.append(logical)
                if not resp.get("IsTruncated") or not contents:
                    break
                marker = resp.get("NextMarker") or contents[-1].get("Key")
                if not marker:
                    break
        keys.sort()
        return keys

    def delete_prefix(self, prefix: str) -> int:
        keys = self.list_keys(prefix)
        if not keys:
            return 0
        client = self._get_client()
        removed = 0
        for start in range(0, len(keys), 500):
            batch = keys[start : start + 500]
            full_keys = [self._full_key(k) for k in batch]
            try:
                client.delete_objects(
                    Bucket=self.bucket,
                    Delete={"Objects": [{"Key": k} for k in full_keys], "Quiet": True},
                )
                removed += len(batch)
            except Exception:
                # 某些 S3 网关不支持批量 DeleteObjects 或要求额外 MD5 头，自动降级逐个删除。
                for logical in batch:
                    try:
                        self.delete(self.make_ref(logical))
                        removed += 1
                    except StorageError:
                        logger.warning("批量清理降级删除 OSS 对象失败：%s", logical, exc_info=True)
                continue
            for logical, fk in zip(batch, full_keys):
                self._set_meta_cache(fk, None)
                with self._file_lock(logical):
                    self._remove_cached_file(logical)
        return removed

    def presigned_url(self, ref: str | Path, *, expires_in: int = 3600, filename: str | None = None) -> str | None:
        if not is_remote_ref(ref):
            return None
        logical = normalize_key(str(ref))
        full_key = self._full_key(logical)
        params: dict[str, Any] = {"Bucket": self.bucket, "Key": full_key}
        if filename:
            params["ResponseContentDisposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
        return self._get_client().generate_presigned_url("get_object", Params=params, ExpiresIn=expires_in)

    def healthcheck(self) -> dict[str, Any]:
        ok = True
        error = ""
        try:
            self._get_client().head_bucket(Bucket=self.bucket)
        except Exception as exc:
            # 某些子账户仅授予前缀读写权限而无 HeadBucket 权限，此时尝试列举前缀 1 条验证连通性。
            try:
                self._get_client().list_objects_v2(
                    Bucket=self.bucket,
                    Prefix=f"{self.prefix}/" if self.prefix else "",
                    MaxKeys=1,
                )
            except Exception as list_exc:
                ok = False
                error = str(list_exc or exc)
        return {
            "backend": self.name,
            "remote": True,
            "endpoint": self.endpoint_url,
            "bucket": self.bucket,
            "prefix": self.prefix,
            "ok": ok,
            **({"error": error} if error else {}),
        }

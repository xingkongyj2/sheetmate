"""对象存储抽象接口与引用工具。

业务层统一依赖本模块的抽象接口，不直接耦合具体云厂商 SDK：
- 当前内置 `local`（本地磁盘）与 `s3`（标准 S3 兼容协议，支持缤纷云 S4、顺丰云 OSS、阿里云 OSS、腾讯云 COS、华为云 OBS、MinIO 等）；
- 若后续对接非 S3 私有协议（例如顺丰云内部定制 HTTP 接口），只需新增一个 `StorageBackend` 实现类并注册到工厂即可，无需修改上层业务逻辑。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REMOTE_SCHEMES = ("oss://", "s3://")
OSS_SCHEME = "oss://"


def is_remote_ref(ref: str | Path | None) -> bool:
    """判断引用是否为对象存储 URI（oss://... 或 s3://...）。"""
    return isinstance(ref, str) and ref.startswith(REMOTE_SCHEMES)


def normalize_key(key: str) -> str:
    """规范化逻辑对象键（POSIX 相对路径，去掉首尾斜杠，拒绝 .. 越权）。"""
    raw = str(key or "").strip().replace("\\", "/")
    for scheme in REMOTE_SCHEMES:
        if raw.startswith(scheme):
            raw = raw[len(scheme):]
            break
    parts = [part for part in raw.split("/") if part and part != "."]
    if not parts or any(part == ".." for part in parts):
        raise ValueError(f"非法对象存储路径：{key!r}")
    return "/".join(parts)


def ref_filename(ref: str | Path) -> str:
    """从对象存储 URI 或本地路径中提取文件名。"""
    text = str(ref or "")
    for scheme in REMOTE_SCHEMES:
        if text.startswith(scheme):
            return text[len(scheme):].rsplit("/", 1)[-1]
    return Path(text).name


def ref_suffix(ref: str | Path) -> str:
    """从对象存储 URI 或本地路径中提取小写扩展名（如 .xlsx）。"""
    return Path(ref_filename(ref)).suffix.lower()


def guess_content_type(name: str | Path) -> str:
    """按常见表格/图片/脚本后缀推断 MIME 类型。"""
    suffix = ref_suffix(name)
    return {
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
        ".xls": "application/vnd.ms-excel",
        ".csv": "text/csv; charset=utf-8",
        ".zip": "application/zip",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".py": "text/x-python; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".txt": "text/plain; charset=utf-8",
        ".md": "text/markdown; charset=utf-8",
    }.get(suffix, "application/octet-stream")


class StorageError(RuntimeError):
    """对象存储读写、删除或连接异常。"""


@dataclass(frozen=True)
class StorageObjectMeta:
    """对象元数据（无需下载正文即可校验大小、更新时间与 ETag）。"""

    size: int
    mtime_ns: int = 0
    etag: str = ""
    content_type: str = ""


class StorageBackend(ABC):
    """统一文件/对象存储后端接口。"""

    name: str = "base"
    is_remote: bool = False

    @abstractmethod
    def make_ref(self, key: str) -> str:
        """根据逻辑键生成持久化引用（本地路径或 oss://<key>）。"""

    @abstractmethod
    def key_from_ref(self, ref: str | Path) -> str | None:
        """如果 ref 属于当前存储后端，返回规范化逻辑键；否则返回 None。"""

    @abstractmethod
    def put_bytes(self, key: str, data: bytes, *, content_type: str | None = None) -> str:
        """写入字节内容到逻辑键，返回持久化引用。"""

    @abstractmethod
    def put_file(self, key: str, source_path: Path, *, content_type: str | None = None) -> str:
        """上传/写入本地文件到逻辑键，返回持久化引用。"""

    @abstractmethod
    def get_bytes(self, ref: str | Path) -> bytes:
        """读取对象全部字节。"""

    @abstractmethod
    def download_to(self, ref: str | Path, target_path: Path) -> Path:
        """将对象原子写入本地 target_path 并返回 target_path。"""

    @abstractmethod
    def exists(self, ref: str | Path) -> bool:
        """判断对象是否存在。"""

    @abstractmethod
    def stat(self, ref: str | Path) -> StorageObjectMeta | None:
        """获取对象大小/时间戳/ETag 元数据；不存在返回 None。"""

    @abstractmethod
    def delete(self, ref: str | Path) -> bool:
        """删除单个对象（幂等）。"""

    @abstractmethod
    def delete_prefix(self, prefix: str) -> int:
        """删除逻辑前缀下的全部对象（尽力清理），返回删除数量。"""

    @abstractmethod
    def list_keys(self, prefix: str = "") -> list[str]:
        """列出逻辑前缀下的全部逻辑键。"""

    @abstractmethod
    def materialize(self, ref: str | Path) -> Path:
        """返回可供 openpyxl/pandas/FileResponse 等读取的本地文件路径。

        本地存储直接返回原路径；远端 OSS 自动落盘到受控临时缓存目录并按 ETag/大小校验复用。
        """

    def invalidate_cache(self, ref: str | Path | None = None) -> None:
        """清理指定引用（或全部）的本地元数据与文件缓存。"""

    def presigned_url(self, ref: str | Path, *, expires_in: int = 3600, filename: str | None = None) -> str | None:
        """可选：生成带签名的临时访问链接。"""
        return None

    def healthcheck(self) -> dict[str, Any]:
        return {"backend": self.name, "remote": self.is_remote, "ok": True}

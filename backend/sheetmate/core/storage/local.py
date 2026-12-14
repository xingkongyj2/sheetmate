"""本地磁盘存储实现（用于单机开发模式与单元测试隔离）。"""

from __future__ import annotations

import os
import secrets
import shutil
from pathlib import Path
from typing import Any

from sheetmate.core.storage.base import (
    StorageBackend,
    StorageError,
    StorageObjectMeta,
    is_remote_ref,
    normalize_key,
)


class LocalStorage(StorageBackend):
    name = "local"
    is_remote = False

    def __init__(self, root: Path) -> None:
        self.root = Path(root).expanduser().resolve()

    def _path_for_key(self, key: str) -> Path:
        logical = normalize_key(key)
        target = (self.root / logical).resolve()
        if not target.is_relative_to(self.root):
            raise ValueError(f"路径越界：{key!r}")
        return target

    def _resolve_ref(self, ref: str | Path) -> Path:
        if is_remote_ref(ref):
            return self._path_for_key(str(ref))
        return Path(ref)

    def make_ref(self, key: str) -> str:
        return str(self._path_for_key(key))

    def key_from_ref(self, ref: str | Path) -> str | None:
        if is_remote_ref(ref):
            return normalize_key(str(ref))
        try:
            resolved = Path(ref).resolve()
            if resolved.is_relative_to(self.root):
                return resolved.relative_to(self.root).as_posix()
        except OSError:
            pass
        return None

    def put_bytes(self, key: str, data: bytes, *, content_type: str | None = None) -> str:
        target = self._path_for_key(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{secrets.token_hex(6)}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, target)
        except OSError as exc:
            tmp.unlink(missing_ok=True)
            raise StorageError(f"写入本地文件失败：{target}") from exc
        return str(target)

    def put_file(self, key: str, source_path: Path, *, content_type: str | None = None) -> str:
        source = Path(source_path)
        target = self._path_for_key(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            if source.resolve() == target.resolve():
                return str(target)
        except OSError:
            pass
        tmp = target.with_name(f".{target.name}.{secrets.token_hex(6)}.tmp")
        try:
            shutil.copyfile(source, tmp)
            os.replace(tmp, target)
        except OSError as exc:
            tmp.unlink(missing_ok=True)
            raise StorageError(f"复制本地文件失败：{source} -> {target}") from exc
        return str(target)

    def get_bytes(self, ref: str | Path) -> bytes:
        path = self._resolve_ref(ref)
        try:
            return path.read_bytes()
        except OSError as exc:
            raise StorageError(f"读取本地文件失败：{path}") from exc

    def download_to(self, ref: str | Path, target_path: Path) -> Path:
        source = self._resolve_ref(ref)
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            if source.resolve() != target.resolve():
                shutil.copyfile(source, target)
            return target
        except OSError as exc:
            raise StorageError(f"复制文件失败：{source} -> {target}") from exc

    def exists(self, ref: str | Path) -> bool:
        try:
            return self._resolve_ref(ref).is_file()
        except (OSError, ValueError):
            return False

    def stat(self, ref: str | Path) -> StorageObjectMeta | None:
        try:
            st = self._resolve_ref(ref).stat()
        except (OSError, ValueError):
            return None
        return StorageObjectMeta(size=st.st_size, mtime_ns=st.st_mtime_ns)

    def _prune_empty_parents(self, path: Path) -> None:
        try:
            parent = path.parent.resolve()
        except OSError:
            return
        roots = (self.root / "uploads", self.root / "outputs", self.root / "scripts")
        for storage_root in roots:
            try:
                resolved_root = storage_root.resolve()
            except OSError:
                continue
            if not parent.is_relative_to(resolved_root):
                continue
            while parent != resolved_root:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
            break

    def delete(self, ref: str | Path) -> bool:
        path = self._resolve_ref(ref)
        try:
            existed = path.exists()
            path.unlink(missing_ok=True)
            self._prune_empty_parents(path)
            return existed
        except OSError:
            return False

    def delete_prefix(self, prefix: str) -> int:
        folder = self._path_for_key(prefix)
        if not folder.exists():
            return 0
        removed = 0
        for item in sorted(folder.rglob("*"), reverse=True):
            try:
                if item.is_file():
                    item.unlink(missing_ok=True)
                    removed += 1
                elif item.is_dir():
                    item.rmdir()
            except OSError:
                continue
        try:
            folder.rmdir()
        except OSError:
            pass
        return removed

    def list_keys(self, prefix: str = "") -> list[str]:
        base = self._path_for_key(prefix) if prefix.strip("/") else self.root
        if not base.exists():
            return []
        keys: list[str] = []
        for item in base.rglob("*"):
            if item.is_file():
                try:
                    keys.append(item.resolve().relative_to(self.root).as_posix())
                except ValueError:
                    continue
        keys.sort()
        return keys

    def materialize(self, ref: str | Path) -> Path:
        path = self._resolve_ref(ref)
        if not path.is_file():
            raise FileNotFoundError(f"文件不存在：{path}")
        return path

    def healthcheck(self) -> dict[str, Any]:
        return {"backend": self.name, "remote": False, "root": str(self.root), "ok": True}

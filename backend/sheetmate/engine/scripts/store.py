"""Immutable Python source files referenced by execution records and recipe nodes.

支持本地磁盘与远端 OSS 透明切换：
- 本地模式（STORAGE_BACKEND=local）：存放在 data/scripts/<script_id>.py|.json；
- 远端模式（STORAGE_BACKEND=s3/oss）：直接存入对象存储 scripts/<script_id>.py|.json，不在本地目录持久化。
"""

from __future__ import annotations

import json
import re
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any
from uuid import uuid4

from sheetmate.core.config.settings import settings
from sheetmate.core.storage import (
    StorageError,
    get_storage,
    make_script_key,
)

_SCRIPT_ID = re.compile(r"scr_[0-9a-f]{32}\Z")
MAX_SCRIPT_BYTES = 100_000
MAX_TITLE_LENGTH = 15      # 脚本标题（以及 Python 步骤的名字）最多 15 个字
_TITLE_BREAKS = "，,、；;。：:（("
_BRACKETS = {"（": "）", "(": ")", "「": "」", "《": "》", "【": "】", "[": "]"}
_BIND_LOCK = threading.RLock()
_CACHE_LOCK = threading.Lock()
_SCRIPT_CACHE: OrderedDict[tuple[Any, str], dict[str, str]] = OrderedDict()
_BOUND_ORIGIN_CACHE: OrderedDict[tuple[Any, str], dict[str, Any]] = OrderedDict()
_SCRIPT_CACHE_LIMIT = 512
_ORIGIN_CACHE_LIMIT = 2048


def _cache_namespace(storage: Any) -> tuple[Any, ...]:
    return (id(storage), getattr(storage, "bucket", ""), getattr(storage, "prefix", ""))


def _lru_get(cache: OrderedDict[tuple[Any, str], dict[str, Any]], key: tuple[Any, str]) -> dict[str, Any] | None:
    with _CACHE_LOCK:
        hit = cache.get(key)
        if hit is not None:
            cache.move_to_end(key)
            return dict(hit)
    return None


def _lru_set(cache: OrderedDict[tuple[Any, str], dict[str, Any]], key: tuple[Any, str],
             value: dict[str, Any], limit: int) -> None:
    with _CACHE_LOCK:
        cache[key] = dict(value)
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)


def invalidate_script_cache(script_id: str | None = None) -> None:
    """清理远端不可变脚本与写一次来源的内存缓存（脚本被删或测试切换时调用）。"""
    with _CACHE_LOCK:
        if script_id is None:
            _SCRIPT_CACHE.clear()
            _BOUND_ORIGIN_CACHE.clear()
            return
        for cache in (_SCRIPT_CACHE, _BOUND_ORIGIN_CACHE):
            for key in [k for k in cache if k[1] == script_id]:
                cache.pop(key, None)


def _folder() -> Path:
    folder = settings.data_dir / "scripts"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def close_brackets(text: str) -> str:
    """截断后括号 / 引号没写完时，退回到第一个没配对的开括号前面，不留下半个括号。"""
    stack: list[tuple[int, str]] = []
    for index, char in enumerate(text):
        if char in _BRACKETS:
            stack.append((index, _BRACKETS[char]))
        elif stack and char == stack[-1][1]:
            stack.pop()
    return text[:stack[0][0]] if stack else text


def normalize_script_title(value: str) -> str:
    """Use the same concise title for explicit names and generated fallbacks.

    最多 MAX_TITLE_LENGTH 个字：过长时优先在最后一个标点处断开（不留半句话），断点太靠前或没有标点再按字数截断。"""
    if not isinstance(value, str):
        raise ValueError("脚本标题必须是文字")
    text = " ".join(value.split()) or "Python 脚本"
    if len(text) <= MAX_TITLE_LENGTH:
        return text
    window = text[:MAX_TITLE_LENGTH + 1]
    cut = max(window.rfind(mark) for mark in _TITLE_BREAKS)
    kept = window[:cut] if cut >= MAX_TITLE_LENGTH // 2 else text[:MAX_TITLE_LENGTH]
    kept = close_brackets(kept).rstrip(" " + _TITLE_BREAKS + "-—_")
    return kept or text[:MAX_TITLE_LENGTH]


def _source(code: str) -> str:
    if not isinstance(code, str) or not code.strip() or len(code.encode("utf-8")) > MAX_SCRIPT_BYTES:
        raise ValueError("Python 脚本不能为空，且不能超过 100 KB")
    return code


def save_script(code: str, title: str = "") -> dict[str, str]:
    """Create a new source version. Existing files are never overwritten."""
    code, title = _source(code), normalize_script_title(title)
    script_id = f"scr_{uuid4().hex}"
    filename = f"{script_id}.py"
    metadata = {"script_id": script_id, "script_title": title, "script_filename": filename}
    storage = get_storage()
    if storage.is_remote:
        py_key = make_script_key(script_id, "py")
        meta_key = make_script_key(script_id, "json")
        py_ref = storage.put_bytes(py_key, code.encode("utf-8"), content_type="text/x-python; charset=utf-8")
        try:
            storage.put_bytes(
                meta_key,
                json.dumps(metadata, ensure_ascii=False).encode("utf-8"),
                content_type="application/json; charset=utf-8",
            )
        except BaseException:
            storage.delete(py_ref)
            raise
        _lru_set(_SCRIPT_CACHE, (_cache_namespace(storage), script_id), {**metadata, "code": code}, _SCRIPT_CACHE_LIMIT)
        return metadata

    folder = _folder()
    source_path, metadata_path = folder / filename, folder / f"{script_id}.json"
    try:
        with source_path.open("x", encoding="utf-8") as source:
            source.write(code)
        with metadata_path.open("x", encoding="utf-8") as target:
            json.dump(metadata, target, ensure_ascii=False)
    except BaseException:
        source_path.unlink(missing_ok=True)
        metadata_path.unlink(missing_ok=True)
        raise
    return metadata


def _read_metadata(script_id: str) -> dict[str, Any]:
    if not isinstance(script_id, str) or not _SCRIPT_ID.fullmatch(script_id):
        raise ValueError("脚本 ID 不正确")
    storage = get_storage()
    if storage.is_remote:
        meta_ref = storage.make_ref(make_script_key(script_id, "json"))
        raw = storage.get_bytes(meta_ref)
        if len(raw) > 16_000:
            raise ValueError("脚本元数据超过大小限制")
        metadata = json.loads(raw.decode("utf-8"))
        if not isinstance(metadata, dict) or not isinstance(metadata.get("script_title"), str):
            raise ValueError("脚本元数据已损坏")
        return metadata

    metadata_path = _folder() / f"{script_id}.json"
    if metadata_path.is_symlink():
        raise ValueError("脚本文件不能是符号链接")
    if metadata_path.stat().st_size > 16_000:
        raise ValueError("脚本元数据超过大小限制")
    with metadata_path.open(encoding="utf-8") as source:
        metadata = json.load(source)
    if not isinstance(metadata, dict) or not isinstance(metadata.get("script_title"), str):
        raise ValueError("脚本元数据已损坏")
    return metadata


def read_script(script_id: str) -> dict[str, str]:
    storage = get_storage()
    if storage.is_remote:
        if not isinstance(script_id, str) or not _SCRIPT_ID.fullmatch(script_id):
            raise ValueError("脚本 ID 不正确")
        cache_key = (_cache_namespace(storage), script_id)
        cached = _lru_get(_SCRIPT_CACHE, cache_key)
        if cached is not None:
            return cached
    try:
        metadata = _read_metadata(script_id)
        if storage.is_remote:
            py_ref = storage.make_ref(make_script_key(script_id, "py"))
            raw = storage.get_bytes(py_ref)
            if len(raw) > MAX_SCRIPT_BYTES:
                raise ValueError("脚本文件超过大小限制")
            result = {
                "script_id": script_id,
                "script_title": normalize_script_title(metadata["script_title"]),
                "script_filename": f"{script_id}.py",
                "code": _source(raw.decode("utf-8")),
            }
            ns = _cache_namespace(storage)
            _lru_set(_SCRIPT_CACHE, (ns, script_id), result, _SCRIPT_CACHE_LIMIT)
            if isinstance(metadata.get("origin"), dict):
                _lru_set(_BOUND_ORIGIN_CACHE, (ns, script_id), metadata["origin"], _ORIGIN_CACHE_LIMIT)
            return dict(result)

        source_path = _folder() / f"{script_id}.py"
        if source_path.is_symlink():
            raise ValueError("脚本文件不能是符号链接")
        if source_path.stat().st_size > MAX_SCRIPT_BYTES:
            raise ValueError("脚本文件超过大小限制")
        return {
            "script_id": script_id,
            "script_title": normalize_script_title(metadata["script_title"]),
            "script_filename": f"{script_id}.py",
            "code": _source(source_path.read_text(encoding="utf-8")),
        }
    except (OSError, StorageError, UnicodeDecodeError) as exc:
        raise ValueError("脚本文件不存在或无法读取，请重新生成脚本") from exc


def script_params(params: dict[str, Any], title: str = "") -> dict[str, Any]:
    """Replace inline source with a stable file reference; retain unchanged versions."""
    result = dict(params)
    code = result.pop("code", None)
    script_id = result.get("script_id")
    saved = read_script(script_id) if script_id else None
    explicit_title = result.get("script_title") or result.get("title")
    desired_title = normalize_script_title(explicit_title) if explicit_title else (
        saved["script_title"] if saved else normalize_script_title(str(title))
    )
    if code is not None:
        _source(code)
        if saved is None or saved["code"] != code or saved["script_title"] != desired_title:
            saved = save_script(code, desired_title)
    if saved is None:
        raise ValueError("Python 步骤缺少脚本文件或完整代码")
    result.update({key: saved[key] for key in ("script_id", "script_title", "script_filename")})
    result.pop("title", None)
    return result


def resolve_script_code(params: dict[str, Any]) -> str:
    """Read referenced source; old records containing inline code remain readable."""
    if params.get("script_id"):
        return read_script(params["script_id"])["code"]
    return _source(params.get("code"))


def script_origin(script_id: str) -> dict[str, Any] | None:
    """Internal provenance; never included in the public script payload."""
    storage = get_storage()
    if storage.is_remote:
        if not isinstance(script_id, str) or not _SCRIPT_ID.fullmatch(script_id):
            raise ValueError("脚本 ID 不正确")
        cache_key = (_cache_namespace(storage), script_id)
        cached = _lru_get(_BOUND_ORIGIN_CACHE, cache_key)
        if cached is not None:
            return cached
        origin = _read_metadata(script_id).get("origin")
        if isinstance(origin, dict):
            _lru_set(_BOUND_ORIGIN_CACHE, cache_key, origin, _ORIGIN_CACHE_LIMIT)
            return dict(origin)
        return None
    origin = _read_metadata(script_id).get("origin")
    return origin if isinstance(origin, dict) else None


def bind_script(script_id: str, *, user_id: int | None = None, customer_id: str | None = None,
                conversation_id: str | None = None, global_access: bool = False) -> None:
    """Remember the initial owner; copying an ID elsewhere cannot change ownership."""
    if not (user_id is not None or customer_id or conversation_id or global_access):
        return
    storage = get_storage()
    if storage.is_remote:
        if not isinstance(script_id, str) or not _SCRIPT_ID.fullmatch(script_id):
            raise ValueError("脚本 ID 不正确")
        cache_key = (_cache_namespace(storage), script_id)
        if _lru_get(_BOUND_ORIGIN_CACHE, cache_key) is not None:
            return
        with _BIND_LOCK:
            if _lru_get(_BOUND_ORIGIN_CACHE, cache_key) is not None:
                return
            try:
                metadata = _read_metadata(script_id)
            except (OSError, StorageError, UnicodeDecodeError) as exc:
                raise ValueError("脚本文件不存在或无法读取，请重新生成脚本") from exc
            if isinstance(metadata.get("origin"), dict):
                _lru_set(_BOUND_ORIGIN_CACHE, cache_key, metadata["origin"], _ORIGIN_CACHE_LIMIT)
                return
            # 首次绑定前确认脚本正文完整可读（刚 save_script 过的会直接命中 _SCRIPT_CACHE，零额外请求）。
            read_script(script_id)
            origin = {
                "user_id": user_id,
                "customer_id": customer_id,
                "conversation_id": conversation_id,
                "global_access": bool(global_access),
            }
            metadata["origin"] = origin
            meta_key = make_script_key(script_id, "json")
            storage.put_bytes(
                meta_key,
                json.dumps(metadata, ensure_ascii=False).encode("utf-8"),
                content_type="application/json; charset=utf-8",
            )
            _lru_set(_BOUND_ORIGIN_CACHE, cache_key, origin, _ORIGIN_CACHE_LIMIT)
            return

    with _BIND_LOCK:
        read_script(script_id)
        metadata_path = _folder() / f"{script_id}.json"
        with metadata_path.open(encoding="utf-8") as source:
            metadata = json.load(source)
        if isinstance(metadata.get("origin"), dict):
            return
        metadata["origin"] = {
            "user_id": user_id,
            "customer_id": customer_id,
            "conversation_id": conversation_id,
            "global_access": bool(global_access),
        }
        temporary = metadata_path.with_suffix(f".{uuid4().hex}.tmp")
        try:
            with temporary.open("x", encoding="utf-8") as target:
                json.dump(metadata, target, ensure_ascii=False)
            temporary.replace(metadata_path)
        finally:
            temporary.unlink(missing_ok=True)


def iter_script_records() -> list[tuple[str, dict[str, Any], tuple[str, str]]]:
    """列举所有已保存脚本的 (script_id, metadata, (meta_ref, py_ref))，供延迟清理使用。"""
    storage = get_storage()
    items: list[tuple[str, dict[str, Any], tuple[str, str]]] = []
    if storage.is_remote:
        try:
            keys = storage.list_keys("scripts")
        except StorageError:
            return []
        for key in keys:
            name = key.rsplit("/", 1)[-1]
            if not (name.startswith("scr_") and name.endswith(".json")):
                continue
            sid = name[:-5]
            if not _SCRIPT_ID.fullmatch(sid):
                continue
            meta_ref = storage.make_ref(key)
            py_ref = storage.make_ref(make_script_key(sid, "py"))
            try:
                metadata = json.loads(storage.get_bytes(meta_ref).decode("utf-8"))
                if isinstance(metadata, dict):
                    items.append((sid, metadata, (meta_ref, py_ref)))
            except (OSError, StorageError, ValueError, TypeError):
                continue
        return items

    folder = settings.data_dir / "scripts"
    if not folder.is_dir():
        return []
    for metadata_path in folder.glob("scr_*.json"):
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            sid = metadata.get("script_id")
            if isinstance(sid, str) and _SCRIPT_ID.fullmatch(sid) and isinstance(metadata, dict):
                items.append((sid, metadata, (str(metadata_path), str(folder / f"{sid}.py"))))
        except (OSError, ValueError, TypeError):
            continue
    return items

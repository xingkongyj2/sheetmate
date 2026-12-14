"""文件：上传、画像、预览、加载、导出，以及独立的客户/会话引用。

路径仅代表最初存放位置，不决定归属。客户和会话共享原件，最后一个引用解除后才回收。
"""

from __future__ import annotations

import fnmatch
import json
import logging
import re
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
from tempfile import TemporaryDirectory
from typing import Any

import openpyxl
from sqlalchemy import and_, delete, event, func, or_, select
from sqlalchemy.orm import Session

from sheetmate.core.config.settings import settings
from sheetmate.core.storage import (
    delete_ref,
    get_storage,
    guess_content_type,
    is_remote_ref,
    is_using_remote_storage,
    make_output_key,
    make_upload_key,
    materialize_ref,
    ref_exists,
    ref_stat,
    staging_root,
)
from sheetmate.db.models import (
    Conversation,
    Customer,
    FileConversation,
    FileCustomer,
    FileRecipe,
    FileRecord,
    PrivacyColumnChoice,
    PrivacyFile,
    RecipeRecord,
    Run,
    User,
)
from sheetmate.engine.workbooks.copies import temporary_file_copies
from sheetmate.engine.workbooks.images import IMAGE_SUFFIXES, image_profile
from sheetmate.engine.workbooks.profile import profile_workbook
from sheetmate.engine.workbooks.cache import read_cached
from sheetmate.engine.workbooks.reader import SUPPORTED_SUFFIXES, ReadError, SheetData, read_workbook
from sheetmate.engine.tables.sql import frame_rows, sanitize_table_name
from sheetmate.engine.tables.memory import restore_memory, seed_profile
from sheetmate.engine.tables.workspace import TableInfo, Workspace
from sheetmate.engine.workbooks.writer import SheetSpec, write_excel
from sheetmate.recipe.definition.schema import file_pattern_from_name
from sheetmate.services.identity.auth import can_access_customer, require_customer
from sheetmate.core.errors import Forbidden, NotFound, ServiceError
from sheetmate.services.memory.table_profiles import (
    FILE_MEMORY_KEY,
    FILE_VERSION_KEY,
    content_digest,
    file_version,
    stored_file_version,
)

logger = logging.getLogger(__name__)


def _prune_empty_storage_parents(path: Path) -> None:
    """Remove empty upload/output directories, keeping the storage roots themselves."""
    parent = path.parent.resolve()
    for storage_root in (settings.uploads_dir.resolve(), settings.outputs_dir.resolve()):
        if not parent.is_relative_to(storage_root):
            continue
        while parent != storage_root:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
        break


@event.listens_for(Session, "after_commit")
def _remove_deleted_files(db: Session) -> None:
    paths = set(db.info.pop("deleted_file_paths", set())) | set(db.info.pop("deleted_aux_paths", set()))
    db.info.pop("rollback_delete_refs", None)
    db.info.pop("rollback_unlink_paths", None)
    for path in paths:
        try:
            if is_remote_ref(path):
                delete_ref(path)
            else:
                file_path = Path(path)
                file_path.unlink(missing_ok=True)
                _prune_empty_storage_parents(file_path)
        except Exception:
            logger.warning("无法清理已解除所有关联的文件 %s", path, exc_info=True)
    for callback in db.info.pop("after_commit_cleanup", []):
        try:
            callback()
        except Exception:
            logger.warning("提交后清理数据失败", exc_info=True)


@event.listens_for(Session, "after_rollback")
def _cancel_deleted_files(db: Session) -> None:
    db.info.pop("deleted_file_paths", None)
    db.info.pop("deleted_aux_paths", None)
    db.info.pop("after_commit_cleanup", None)
    for ref in set(db.info.pop("rollback_delete_refs", set())):
        try:
            delete_ref(ref)
        except Exception:
            logger.warning("事务回滚后清理远端对象失败 %s", ref, exc_info=True)
    for path in set(db.info.pop("rollback_unlink_paths", set())):
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            pass


def defer_after_commit(db: Session, callback) -> None:
    """Run non-transactional storage cleanup only after the owning DB transaction commits."""
    db.info.setdefault("after_commit_cleanup", []).append(callback)

KIND_LABELS = {"input": "输入文件", "expected": "期望结果", "output": "生成结果"}
_UNSAFE = re.compile(r"[^\w一-鿿.\-()（） ]+")
_COPY_SUFFIX = re.compile(r"^(.*?)[（(]([1-9]\d*)[）)]$")


def safe_filename(name: str) -> str:
    """去掉路径和危险字符，只保留文件名本身。"""
    base = Path(str(name or "file")).name
    base = _UNSAFE.sub("_", base).strip(" .") or "file"
    return base[-120:]


def current_file_condition():
    """已被修订结果替代的旧输出只供历史追溯，不占用当前文件列表和名称。"""
    return func.coalesce(FileRecord.profile["delivery_status"].as_string(), "") != "superseded"


def _visible_condition(db: Session, *, customer_id: str | None, conversation_id: str | None, user_id: int | None,
                       exclude_file_id: str | None = None):
    """当前可见范围内文件的查询条件（命名查重用）。"""
    customer_ids = {customer_id} - {None}
    conversation_ids = {conversation_id} - {None}
    if exclude_file_id:
        existing = db.get(FileRecord, exclude_file_id)
        if existing is not None:
            customer_ids.update(db.scalars(select(FileCustomer.customer_id).where(FileCustomer.file_id == existing.id)))
            conversation_ids.update(db.scalars(select(FileConversation.conversation_id).where(FileConversation.file_id == existing.id)))
            if existing.customer_id:
                customer_ids.add(existing.customer_id)
            if existing.conversation_id:
                conversation_ids.add(existing.conversation_id)
    if conversation_ids:
        customer_ids.update(owner for owner in db.scalars(select(Conversation.customer_id).where(
            Conversation.id.in_(conversation_ids))) if owner)
    if customer_ids:
        # 客户移除过的文件可能仍在旧会话中；新客户文件也会进入这些会话的可见范围。
        conversation_ids.update(db.scalars(select(Conversation.id).where(Conversation.customer_id.in_(customer_ids))))
    conditions = [customer_file_condition(owner) for owner in customer_ids]
    if conversation_ids:
        linked = select(FileConversation.file_id).where(FileConversation.conversation_id.in_(conversation_ids))
        conditions.extend([FileRecord.conversation_id.in_(conversation_ids), FileRecord.id.in_(linked)])
    if not conditions:
        conditions.append(FileRecord.created_by == user_id)
    scoped_runs = select(Run.id).where(run_scoped_condition())
    not_run_scoped = and_(
        or_(FileRecord.run_id.is_(None), FileRecord.run_id.not_in(scoped_runs)),
        func.coalesce(FileRecord.profile["run_input"].as_boolean(), False).is_(False),
    )
    condition = and_(or_(*conditions), current_file_condition(), not_run_scoped)
    return and_(condition, FileRecord.id != exclude_file_id) if exclude_file_id else condition


def _is_run_scoped(db: Session, run_id: str | None) -> bool:
    """判断该运行是否属于独立空间（重复执行 / scope=run），其输入输出不进客户或聊天文件页。"""
    if not run_id:
        return False
    run = db.get(Run, run_id)
    if run is None:
        return False
    return run.kind == "replay" or (run.validation or {}).get("scope") == RUN_SCOPE


def occupied_filenames(db: Session, *, customer_id: str | None = None,
                       conversation_id: str | None = None, user_id: int | None = None,
                       exclude_file_id: str | None = None, exclude_file_ids: set[str] | None = None,
                       only_kind: str | None = None,
                       run_id: str | None = None, intermediate: bool = False) -> set[str]:
    """查询当前查重范围内已被占用的文件名集合（小写），供批量登记复用避免 O(N^2) 查询。"""
    db.flush()
    excluded = set(exclude_file_ids or ())
    if exclude_file_id:
        excluded.add(exclude_file_id)
    if run_id and _is_run_scoped(db, run_id):
        parts = [FileRecord.run_id == run_id, current_file_condition()]
        if not intermediate:
            parts.append(func.coalesce(FileRecord.profile["intermediate"].as_boolean(), False).is_(False))
            parts.append(func.coalesce(FileRecord.profile["delivery_status"].as_string(), "") != "intermediate")
        if excluded:
            parts.append(FileRecord.id.not_in(excluded))
        condition = and_(*parts)
    else:
        condition = _visible_condition(db, customer_id=customer_id, conversation_id=conversation_id, user_id=user_id,
                                       exclude_file_id=exclude_file_id)
        if excluded:
            condition = and_(condition, FileRecord.id.not_in(excluded))
        if not intermediate and only_kind == "output":
            condition = and_(
                condition,
                func.coalesce(FileRecord.profile["intermediate"].as_boolean(), False).is_(False),
                func.coalesce(FileRecord.profile["delivery_status"].as_string(), "") != "intermediate",
            )
    if only_kind:
        condition = and_(condition, FileRecord.kind == only_kind)
    return {item.casefold() for item in db.scalars(select(FileRecord.filename).where(condition))}


def unique_filename(db: Session, filename: str, *, customer_id: str | None = None,
                    conversation_id: str | None = None, user_id: int | None = None,
                    exclude_file_id: str | None = None, only_kind: str | None = None,
                    run_id: str | None = None, intermediate: bool = False,
                    occupied: set[str] | None = None) -> str:
    """当前可见范围内重名时，在扩展名前依次追加（1）、（2），不覆盖原文件。

    only_kind 给出时只和这一类文件比较：交付文件只看有没有重名的交付文件，和输入文件同名不算重名。
    run_id 指向独立空间的单次流程执行时，仅在该次执行内部查重，不与客户/聊天的文件区互相加后缀。"""
    name = safe_filename(filename)
    taken = occupied if occupied is not None else occupied_filenames(
        db, customer_id=customer_id, conversation_id=conversation_id, user_id=user_id,
        exclude_file_id=exclude_file_id, only_kind=only_kind, run_id=run_id, intermediate=intermediate,
    )
    if name.casefold() not in taken:
        taken.add(name.casefold())
        return name
    suffix = Path(name).suffix
    stem = name[:-len(suffix)] if suffix else name
    numbered = _COPY_SUFFIX.fullmatch(stem)
    number = int(numbered[2]) + 1 if numbered else 1
    stem = numbered[1] if numbered else stem
    while True:
        addition = f"（{number}）"
        candidate = f"{stem[:120 - len(addition) - len(suffix)]}{addition}{suffix}"
        if candidate.casefold() not in taken:
            taken.add(candidate.casefold())
            return candidate
        number += 1


def owner_dir(customer_id: str | None, conversation_id: str | None) -> str:
    if customer_id:
        return customer_id
    if conversation_id:
        return f"conv_{conversation_id}"
    return "shared"


def save_upload(
    db: Session,
    *,
    data: bytes,
    filename: str,
    user: User,
    customer_id: str | None = None,
    conversation_id: str | None = None,
    kind: str = "input",
    for_run: bool = False,
) -> FileRecord:
    original_name = safe_filename(filename)
    suffix = Path(original_name).suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES | IMAGE_SUFFIXES:
        raise ServiceError(f"不支持的文件类型 {suffix or '(无扩展名)'}，请上传 xlsx / xlsm / xls / csv 或 PNG / JPG / JPEG / WebP / GIF 图片")
    if len(data) > settings.max_upload_mb * 1024 * 1024:
        raise ServiceError(f"文件超过 {settings.max_upload_mb} MB")
    if not data:
        raise ServiceError("文件是空的")
    # 独立流程执行时临时上传的输入文件不进入客户/聊天文件页，直接保留原文件名，不与工作区文件抢名加后缀。
    name = original_name if for_run else unique_filename(
        db, original_name, customer_id=customer_id, conversation_id=conversation_id, user_id=user.id
    )
    file_id = f"f_{uuid.uuid4().hex[:10]}"
    owner = owner_dir(customer_id, conversation_id)
    storage = get_storage()
    if storage.is_remote:
        with TemporaryDirectory(prefix="sheetmate_upload_") as tmp_dir:
            tmp_path = Path(tmp_dir) / f"{file_id}_{name}"
            tmp_path.write_bytes(data)
            try:
                profile = profile_file(tmp_path)
            except ReadError as exc:
                raise ServiceError(str(exc)) from exc
        object_key = make_upload_key(owner, file_id, name)
        stored_ref = storage.put_bytes(object_key, data, content_type=guess_content_type(name))
        meta = storage.stat(stored_ref)
        if meta is not None:
            ver = dict(profile.get(FILE_VERSION_KEY) or {})
            ver.update({"size": meta.size, "mtime_ns": meta.mtime_ns, "etag": meta.etag})
            profile[FILE_VERSION_KEY] = ver
            profile["oss_mtime_ns"] = meta.mtime_ns
        db.info.setdefault("rollback_delete_refs", set()).add(stored_ref)
    else:
        folder = settings.uploads_dir / owner
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{file_id}_{name}"
        path.write_bytes(data)
        try:
            profile = profile_file(path)
        except ReadError as exc:
            path.unlink(missing_ok=True)
            raise ServiceError(str(exc)) from exc
        stored_ref = str(path)
    profile["original_filename"] = filename
    if for_run:
        profile["run_input"] = True
    record = FileRecord(
        id=file_id, customer_id=customer_id, conversation_id=conversation_id, filename=name, stored_path=stored_ref,
        size=len(data), kind=kind if kind in KIND_LABELS else "input", profile=profile, created_by=user.id,
    )
    db.add(record)
    db.flush()
    if customer_id:
        retain_for_customer(db, record, customer_id)
    if conversation_id:
        retain_for_conversation(db, record, conversation_id)
    return record


def register_output(db: Session, *, path: Path, filename: str, customer_id: str | None, conversation_id: str | None,
                    run_id: str | None, user_id: int | None, delivery_status: str = "final",
                    sheets: list[SheetData] | None = None, occupied: set[str] | None = None,
                    profile: dict[str, Any] | None = None, batch_label: str | None = None) -> FileRecord:
    """登记系统生成的结果文件。sheets 或 profile 为调用方在事务外预解析的结果时可避免重复解析与长时间占用数据库写锁。

    结果文件和上传的文件一样，存下来的一直是令牌版（AI 和工具处理的就是令牌版数据）：这里不还原，
    查看（聊天页、文件页）看到的都是令牌，只有下载时才自动换回真实值（见 api/files 的 download）。"""
    if profile is not None:
        profile = dict(profile)
    else:
        try:
            profile = profile_file(path, sheets=sheets)
        except ReadError:
            profile = {}
    profile["original_filename"] = filename
    profile["delivery_status"] = delivery_status
    profile["intermediate"] = delivery_status == "intermediate"
    if batch_label and batch_label.strip():
        profile["batch_label"] = batch_label.strip()[:80]
    # 交付文件只在交付文件之间查重：和输入同名（比如在空白模板副本上填好的结果）不加序号；
    # 独立空间的单次流程执行仅在本次执行内查重，不与客户/聊天的文件区互相加（1）。
    name = unique_filename(db, filename, customer_id=customer_id, conversation_id=conversation_id, user_id=user_id,
                           only_kind="output", run_id=run_id, intermediate=delivery_status == "intermediate",
                           occupied=occupied)
    size = path.stat().st_size
    storage = get_storage()
    if storage.is_remote:
        owner = owner_dir(customer_id, conversation_id)
        object_key = make_output_key(owner, path.name)
        stored_ref = storage.put_file(object_key, path, content_type=guess_content_type(name))
        meta = storage.stat(stored_ref)
        if meta is not None:
            if isinstance(profile.get(FILE_VERSION_KEY), dict):
                ver = dict(profile[FILE_VERSION_KEY])
                ver.update({"size": meta.size, "mtime_ns": meta.mtime_ns, "etag": meta.etag})
                profile[FILE_VERSION_KEY] = ver
            profile["oss_mtime_ns"] = meta.mtime_ns
        db.info.setdefault("rollback_delete_refs", set()).add(stored_ref)
        try:
            resolved_path = path.resolve()
            if resolved_path.is_relative_to(staging_root().resolve()):
                defer_after_commit(db, lambda target=resolved_path: target.unlink(missing_ok=True))
                db.info.setdefault("rollback_unlink_paths", set()).add(str(resolved_path))
        except OSError:
            pass
    else:
        stored_ref = str(path)
    record = FileRecord(
        id=f"f_{uuid.uuid4().hex[:10]}", customer_id=customer_id, conversation_id=conversation_id, run_id=run_id,
        filename=name, stored_path=stored_ref, size=size, kind="output",
        profile=profile, created_by=user_id,
    )
    db.add(record)
    db.flush()
    if customer_id:
        retain_for_customer(db, record, customer_id)
    if conversation_id:
        retain_for_conversation(db, record, conversation_id)
    return record


def profile_file(path: Path, *, sheets: list[SheetData] | None = None) -> dict[str, Any]:
    """文件画像（不含数据预览，预览按需读取）。sheets 为已读取的同一文件内容时不再重复解析。"""
    if path.suffix.lower() in IMAGE_SUFFIXES:
        return {**image_profile(path), FILE_VERSION_KEY: file_version(path)}
    if path.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(path) as archive:
                names = [entry.filename for entry in archive.infolist() if not entry.is_dir()]
        except (zipfile.BadZipFile, OSError) as exc:
            raise ReadError(f"压缩包「{path.name}」无法读取") from exc
        return {
            "archive": True,
            "file_only": True,
            "sheets": [],
            "entry_count": len(names),
            "entries": names[:100],
            FILE_VERSION_KEY: file_version(path),
        }
    try:
        sheets = sheets if sheets is not None else _read_file_copy(path)
    except ReadError as exc:
        # 空白或只含样式的合法工作簿仍能交给脚本处理，损坏文件不能借此绕过校验。
        if path.suffix.lower() not in {".xlsx", ".xlsm", ".xls"} or "没有可读取的数据" not in str(exc):
            raise
        try:
            with temporary_file_copies() as copies:
                original = copies.file_copy(path)
                with TemporaryDirectory(prefix="sheetmate_xls_profile_") as directory:
                    if original.suffix.lower() == ".xls":
                        from sheetmate.engine.workbooks.xls_worker import convert_xls_in_worker

                        converted = Path(directory) / "input.xlsx"
                        convert_xls_in_worker(original, converted)
                        original = converted
                    workbook = openpyxl.load_workbook(original, read_only=True, data_only=False)
                    workbook.close()
        except Exception as invalid:
            raise exc from invalid
        return {"sheets": [], "file_only": True, FILE_VERSION_KEY: file_version(path)}
    profile = profile_workbook(sheets, preview_rows=0)
    for sheet in profile["sheets"]:
        sheet.pop("preview", None)
    profile[FILE_VERSION_KEY] = file_version(path)
    return profile


def _read_file_copy(path: Path) -> list[SheetData]:
    """读文件（先复制一份再读，不占着原文件）。同一个文件内容没变时直接用最近一次读的结果：
    上传之后画像、识别、脱敏、载入工作区会接连读同一个文件，大文件每读一遍都要好几秒。"""
    def load(source: Path) -> list[SheetData]:
        with temporary_file_copies() as files:
            return read_workbook(files.file_copy(source))

    return read_cached(path, load)


def read_file_sheets(path: Path) -> list[SheetData]:
    """读取文件所有工作表（基于独立副本）。同一文件的登记与载入应共用这一次读取。"""
    return _read_file_copy(path)


def file_dict(record: FileRecord) -> dict[str, Any]:
    profile = record.profile or {}
    sheets = profile.get("sheets", [])
    image_type = profile.get("media_type")
    is_archive = bool(profile.get("archive")) or Path(record.filename).suffix.lower() == ".zip"
    return {
        "file_id": record.id,
        "filename": record.filename,
        "kind": record.kind,
        "kind_label": KIND_LABELS.get(record.kind, record.kind),
        "size": record.size,
        "customer_id": record.customer_id,
        "conversation_id": record.conversation_id,
        "run_id": record.run_id,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "sheets": [
            {"sheet": s["sheet"], "rows": s["rows"], "cols": s["cols"], "header": s.get("header"),
             "columns": [{"name": c["name"], "dtype": c["dtype"]} for c in s.get("columns", [])]}
            for s in sheets
        ],
        "download_url": f"/api/files/{record.id}/download?v={_stamp(record)}",    # 文件内容随脱敏设置变化：地址跟着变，浏览器不会用旧缓存
        "media_type": file_media_type(record),
        "preview_url": f"/api/files/{record.id}/image" if image_type in {
            "image/png", "image/jpeg", "image/webp", "image/gif",
        } else None,
        "archive": is_archive,
        **({"entry_count": profile.get("entry_count")} if profile.get("entry_count") is not None else {}),
        **({"batch_label": profile.get("batch_label")} if profile.get("batch_label") else {}),
        "intermediate": bool(profile.get("intermediate")),
        "delivery_status": profile.get("delivery_status"),
        "superseded_by_file_ids": profile.get("superseded_by_file_ids", []),
        "step_id": profile.get("step_id"),
        "step_name": profile.get("step_name"),
    }


def _recipe_referenced_file_ids(db: Session, file_ids: set[str]) -> set[str]:
    """检查哪些文件 ID 仍被已保存流程（FileRecipe 或 recipe.body）引用，清理中间文件时绝不误删。"""
    if not file_ids:
        return set()
    referenced = set(db.scalars(select(FileRecipe.file_id).where(
        FileRecipe.file_id.in_(file_ids), FileRecipe.excluded.is_(False),
    )))
    remaining = file_ids - referenced
    if not remaining:
        return referenced
    for body in db.scalars(select(RecipeRecord.body)):
        if not body:
            continue
        text = json.dumps(body, ensure_ascii=False)
        for fid in list(remaining):
            if fid in text:
                referenced.add(fid)
                remaining.discard(fid)
        if not remaining:
            break
    return referenced


def purge_output_files(db: Session, records: list[FileRecord], *,
                       keep_records_superseded: bool = False,
                       superseded_by: list[str] | None = None,
                       summary: str = "") -> list[str]:
    """物理清理未被正式交付或已被替代的中间/旧版输出文件，释放磁盘空间与名称占用。

    - 仅作用于 kind='output' 且未被已保存流程引用的文件，绝不触碰 input / expected；
    - keep_records_superseded=False（本轮未入选的中间候选 / 失败尝试 / 孤儿候选）：直接删除文件记录与磁盘文件；
    - keep_records_superseded=True（已被新结果替代的旧交付）：保留轻量 superseded 标记记录供历史消息隐藏旧卡片，
      同时解除客户/会话列表引用并删除磁盘文件与脱敏缓存。
    """
    unique = {record.id: record for record in records if record is not None and record.kind == "output"}
    if not unique:
        return []
    referenced = _recipe_referenced_file_ids(db, set(unique))
    purgeable = [record for fid, record in unique.items() if fid not in referenced]
    kept = [record for fid, record in unique.items() if fid in referenced]
    for record in kept:
        if keep_records_superseded:
            record.profile = {**(record.profile or {}), "delivery_status": "superseded", "intermediate": True,
                              **({"superseded_by_file_ids": list(superseded_by)} if superseded_by is not None else {})}
        else:
            record.profile = {**(record.profile or {}), "delivery_status": "intermediate", "intermediate": True,
                              **({"delivery_summary": summary[:1000]} if summary else {})}
    if not purgeable:
        return []
    purgeable_ids = {record.id for record in purgeable}
    affected_run_ids = {record.run_id for record in purgeable if record.run_id}
    run_conditions = [Run.output_file_id.in_(purgeable_ids)]
    if affected_run_ids:
        run_conditions.append(Run.id.in_(affected_run_ids))
    status_tag = "superseded" if keep_records_superseded else "intermediate"
    for run in db.scalars(select(Run).where(or_(*run_conditions))):
        if run.output_file_id in purgeable_ids:
            run.output_file_id = None
        validation = dict(run.validation or {})
        changed_validation = False
        for key in ("outputs", "files"):
            items = validation.get(key)
            if not isinstance(items, list):
                continue
            updated_items = []
            list_changed = False
            for item in items:
                if isinstance(item, dict) and item.get("file_id") in purgeable_ids:
                    cleaned = {k: v for k, v in item.items() if k != "download_url"}
                    cleaned.update({"intermediate": True, "delivery_status": status_tag, "purged": True})
                    updated_items.append(cleaned)
                    list_changed = True
                else:
                    updated_items.append(item)
            if list_changed:
                validation[key] = updated_items
                changed_validation = True
        if changed_validation:
            run.validation = validation

    db.execute(delete(FileCustomer).where(FileCustomer.file_id.in_(purgeable_ids)))
    db.execute(delete(FileConversation).where(FileConversation.file_id.in_(purgeable_ids)))
    db.execute(delete(FileRecipe).where(FileRecipe.file_id.in_(purgeable_ids)))
    db.execute(delete(PrivacyFile).where(PrivacyFile.file_id.in_(purgeable_ids)))
    db.execute(delete(PrivacyColumnChoice).where(PrivacyColumnChoice.file_id.in_(purgeable_ids)))

    paths_to_check = {record.stored_path for record in purgeable if record.stored_path}
    if keep_records_superseded:
        for record in purgeable:
            record.customer_id = None
            record.profile = {**(record.profile or {}), "delivery_status": "superseded", "intermediate": True,
                              "purged": True,
                              **({"superseded_by_file_ids": list(superseded_by)} if superseded_by is not None else {})}
        db.flush()
        for path in paths_to_check:
            still_used = db.scalar(select(FileRecord.id).where(
                FileRecord.stored_path == path, FileRecord.id.not_in(purgeable_ids),
            ).limit(1))
            if still_used is None:
                db.info.setdefault("deleted_file_paths", set()).add(path)
    else:
        for record in purgeable:
            db.delete(record)
        db.flush()
        for path in paths_to_check:
            if db.scalar(select(FileRecord.id).where(FileRecord.stored_path == path).limit(1)) is None:
                db.info.setdefault("deleted_file_paths", set()).add(path)
    return list(purgeable_ids)


def purge_superseded_turn_candidates(db: Session, *, conversation_id: str, candidate_ids: set[str],
                                     incoming_names: list[str]) -> list[str]:
    """同一轮对话重试重新生成同名输出时，立即清理被覆盖的旧候选，避免重试过程堆积上百个中间文件与（1）（2）重名后缀。"""
    incoming = {safe_filename(name).casefold() for name in incoming_names if isinstance(name, str) and name.strip()}
    if not candidate_ids or not incoming:
        return []
    records = [
        record for record in db.scalars(select(FileRecord).where(
            FileRecord.id.in_(candidate_ids),
            FileRecord.conversation_id == conversation_id,
            FileRecord.kind == "output",
        ))
        if (record.profile or {}).get("delivery_status") == "candidate"
    ]
    if not records:
        return []
    groups: dict[str, list[FileRecord]] = {}
    for record in records:
        groups.setdefault(record.run_id or record.id, []).append(record)
    to_purge: list[FileRecord] = []
    for group in groups.values():
        matched = [
            record for record in group
            if safe_filename((record.profile or {}).get("original_filename") or record.filename).casefold() in incoming
        ]
        if not matched:
            continue
        # 同一批次超过一半文件被重新生成时，视为整批重试，整体清理该旧尝试（含上次多余的错误文件名）。
        if len(matched) * 2 >= len(group):
            to_purge.extend(group)
        else:
            to_purge.extend(matched)
    return purge_output_files(db, to_purge, keep_records_superseded=False)


def cleanup_orphan_candidates(db: Session, *, protected_file_ids: set[str] | None = None) -> list[str]:
    """清理异常中断或历史残留的未核验候选输出（delivery_status=candidate），跳过仍在恢复检查点中的文件。"""
    stmt = select(FileRecord).where(
        FileRecord.kind == "output",
        func.coalesce(FileRecord.profile["delivery_status"].as_string(), "") == "candidate",
    )
    if protected_file_ids:
        stmt = stmt.where(FileRecord.id.not_in(protected_file_ids))
    orphans = list(db.scalars(stmt))
    return purge_output_files(db, orphans, keep_records_superseded=False)


def finalize_delivery(db: Session, *, conversation_id: str, candidate_file_ids: list[str],
                      final_file_ids: list[str], summary: str,
                      replace_file_ids: list[str] | None = None) -> list[str]:
    """确认交付后清理未入选的中间候选并替换指定旧结果；正式交付自动恢复标准文件名。"""
    candidates: dict[str, FileRecord] = {}
    finals = list(dict.fromkeys(final_file_ids))
    final_set = set(finals)
    replacements = list(dict.fromkeys(replace_file_ids or []))
    if not final_set <= set(candidate_file_ids) or (replacements and not finals):
        raise ServiceError("尚未确认新的正式结果，不能替换已有文件。")
    for file_id in dict.fromkeys(candidate_file_ids):
        record = db.get(FileRecord, file_id)
        if record is None:
            if file_id in final_set:
                raise ServiceError("无法确认本轮生成文件的归属，尚未交付结果。")
            continue  # 本轮重试阶段已自动清理的旧候选
        if record.kind != "output" or record.conversation_id != conversation_id:
            raise ServiceError("无法确认本轮生成文件的归属，尚未交付结果。")
        if file_id in final_set and not _record_available(record):
            raise ServiceError("新的正式结果文件不存在，不能替换已有文件。")
        candidates[file_id] = record
    conversation = db.get(Conversation, conversation_id) if replacements else None
    replacements_to_check: list[FileRecord] = []
    for file_id in replacements:
        record = db.get(FileRecord, file_id)
        profile = (record.profile or {}) if record else {}
        if (record is None or conversation is None or record.kind != "output" or file_id in candidates
                or profile.get("intermediate") or profile.get("delivery_status") not in {None, "final"}
                or not can_access_in_conversation(db, record, conversation_id=conversation_id,
                                                  customer_id=conversation.customer_id)
                or not _record_available(record)):
            raise ServiceError("只能替换当前会话或客户可访问的已交付结果文件。")
        replacements_to_check.append(record)
    retired = [record for record in replacements_to_check
               if _replacement_visible_to_all_references(db, record, [candidates[file_id] for file_id in finals])]
    # 所有归属与文件状态检查通过后再修改，避免某一目标无效时部分退休。
    rejected = [record for file_id, record in candidates.items() if file_id not in final_set]
    purged_rejected = purge_output_files(db, rejected, keep_records_superseded=False, summary=summary)
    for file_id in finals:
        record = candidates[file_id]
        record.profile = {**(record.profile or {}), "delivery_status": "final",
                          "intermediate": False, "delivery_summary": summary[:1000]}
    if retired:
        purge_output_files(db, retired, keep_records_superseded=True, superseded_by=finals)
    if finals and (purged_rejected or retired):
        # 中间候选或旧结果退出名称占用后恢复工具声明的标准文件名；使用共享 occupied 集合避免 O(N^2) 查询。
        db.flush()
        first = candidates[finals[0]]
        occupied = occupied_filenames(
            db, customer_id=first.customer_id, conversation_id=conversation_id, user_id=first.created_by,
            exclude_file_ids=final_set, only_kind="output", intermediate=False,
        )
        for file_id in finals:
            record = candidates[file_id]
            record.filename = unique_filename(
                db, (record.profile or {}).get("original_filename") or record.filename,
                customer_id=record.customer_id, conversation_id=conversation_id, user_id=record.created_by,
                exclude_file_id=record.id, only_kind="output", intermediate=False, occupied=occupied,
            )
    return [record.id for record in retired]


def _replacement_visible_to_all_references(db: Session, record: FileRecord, finals: list[FileRecord]) -> bool:
    """不向其他范围传播本轮数据；无法访问新结果的引用方继续保留其当前结果。"""
    customer_ids = {record.customer_id} - {None}
    customer_ids.update(db.scalars(select(FileCustomer.customer_id).where(FileCustomer.file_id == record.id)))
    customer_ids.update(db.scalars(select(FileRecipe.customer_id).where(
        FileRecipe.file_id == record.id, FileRecipe.excluded.is_(False))))
    if any(not can_access_in_customer(db, final, customer_id)
           for customer_id in customer_ids if db.get(Customer, customer_id) is not None for final in finals):
        return False
    conversation_ids = {record.conversation_id} - {None}
    conversation_ids.update(db.scalars(select(FileConversation.conversation_id).where(
        FileConversation.file_id == record.id)))
    for conversation_id in conversation_ids:
        conversation = db.get(Conversation, conversation_id)
        if conversation is not None and any(not can_access_in_conversation(db, final,
                conversation_id=conversation_id, customer_id=conversation.customer_id) for final in finals):
            return False
    return True


def _stamp(record: FileRecord) -> int:
    if is_remote_ref(record.stored_path):
        profile = record.profile or {}
        ver = profile.get(FILE_VERSION_KEY)
        if isinstance(ver, dict) and isinstance(ver.get("mtime_ns"), int) and ver["mtime_ns"] > 0:
            return ver["mtime_ns"] // 1_000_000
        oss_mtime = profile.get("oss_mtime_ns")
        if isinstance(oss_mtime, int) and oss_mtime > 0:
            return oss_mtime // 1_000_000
        if record.created_at is not None:
            return int(record.created_at.timestamp() * 1000)
        return int(record.size or 0)
    try:
        return Path(record.stored_path).stat().st_mtime_ns // 1_000_000
    except OSError:
        return 0


def file_media_type(record: FileRecord) -> str:
    media_type = (record.profile or {}).get("media_type")
    if media_type in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
        return media_type
    return {
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
        ".xls": "application/vnd.ms-excel",
        ".csv": "text/csv",
        ".zip": "application/zip",
    }.get(Path(record.filename).suffix.lower(), "application/octet-stream")


def _record_available(record: FileRecord | None) -> bool:
    """判断文件记录是否有效：
    - 远程对象存储（oss://...）以数据库记录为真相源（写库前已确认上传成功、删除时同步删库删对象），
      列表/元数据读取不再对每个文件发远程 HEAD，避免跨区网络抖动拖垮接口与连接池；
    - 本地磁盘路径保留即时 is_file 检查。"""
    if record is None or not record.stored_path:
        return False
    if is_remote_ref(record.stored_path):
        return True
    return ref_exists(record.stored_path)


def get_file(db: Session, file_id: str) -> FileRecord:
    record = db.get(FileRecord, file_id)
    if not _record_available(record):
        raise NotFound("文件不存在或已被删除")
    assert record is not None
    return record


def retain_for_conversation(db: Session, record: FileRecord, conversation_id: str) -> None:
    """在已完成范围检查后保存引用，不复制文件，也不更换文件 ID。"""
    key = (record.id, conversation_id)
    if db.get(FileConversation, key) is None:
        db.add(FileConversation(file_id=record.id, conversation_id=conversation_id))
        db.flush()


def retain_for_customer(db: Session, record: FileRecord, customer_id: str) -> None:
    if not can_access_in_customer(db, record, customer_id):
        name = unique_filename(db, record.filename, customer_id=customer_id, exclude_file_id=record.id)
        if name != record.filename:
            record.profile = {"original_filename": record.filename, **(record.profile or {})}
            record.filename = name
    # 升级前的首选客户也必须先保存引用，后续单侧删除才能独立。
    for owner_id in {record.customer_id, customer_id} - {None}:
        if db.get(FileCustomer, (record.id, owner_id)) is None:
            db.add(FileCustomer(file_id=record.id, customer_id=owner_id))
            db.flush()
    if record.customer_id is None:
        record.customer_id = customer_id
        db.flush()


def retain_for_recipe(db: Session, record: FileRecord, customer_id: str, recipe_id: str) -> None:
    """在完成归属校验后添加流程引用，不复制文件。"""
    retain_for_customer(db, record, customer_id)
    link = db.get(FileRecipe, (record.id, recipe_id))
    if link is None:
        db.add(FileRecipe(file_id=record.id, recipe_id=recipe_id, customer_id=customer_id, excluded=False))
    else:
        link.excluded = False
    db.flush()


RUN_SCOPE = "run"   # Run.validation["scope"]：重复跑流程（无论从客户页、流程详情、全屏还是聊天发起）的输入输出只留在流程运行记录里，不进客户/聊天文件页


def run_scoped_condition():
    return or_(Run.kind == "replay", func.coalesce(Run.validation["scope"].as_string(), "") == RUN_SCOPE)


def not_run_scoped_condition():
    return and_(Run.kind != "replay", func.coalesce(Run.validation["scope"].as_string(), "") != RUN_SCOPE)


def exclude_run_scoped(db: Session, records: list[FileRecord]) -> list[FileRecord]:
    """去掉只属于某次流程重跑的文件：重跑时上传的输入，以及重跑产生的全部输出（含中间文件）。

    重复跑流程不管在哪里跑，输入和输出都留在流程运行记录里查看，不展示到客户和聊天的文件 Tab。"""
    run_ids = {record.run_id for record in records if record.run_id}
    scoped = set(db.scalars(select(Run.id).where(Run.id.in_(run_ids), run_scoped_condition()))) if run_ids else set()
    return [record for record in records
            if not (record.run_id in scoped or (record.profile or {}).get("run_input"))]


def _declared_recipe_outputs(body: dict[str, Any]) -> tuple[set[str], list[tuple[str, set[str]]]]:
    """从流程定义中提取声明的固定输出文件名与动态输出规则，用于归属来源会话已交付的结果文件。"""
    fixed_names: set[str] = set()
    dynamic_rules: list[tuple[str, set[str]]] = []
    removed_refs = set((body.get("metadata") or {}).get("removed_output_refs") or [])
    for step in body.get("steps") or []:
        if not isinstance(step, dict) or step.get("enabled") is False:
            continue
        params = step.get("params") if isinstance(step.get("params"), dict) else {}
        for item in params.get("output_files") or []:
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                ref = str(item.get("ref") or "")
                if name and ref not in removed_refs:
                    fixed_names.add(name)
            elif isinstance(item, str) and item.strip():
                fixed_names.add(item.strip())
        for rule in params.get("output_file_rules") or []:
            if not isinstance(rule, dict):
                continue
            mode = str(rule.get("mode") or "fixed").strip().lower()
            if mode == "fixed":
                name = str(rule.get("name") or "").strip()
                ref = str(rule.get("ref") or "")
                if name and ref not in removed_refs:
                    fixed_names.add(name)
            else:
                pattern = str(rule.get("pattern") or "*").strip() or "*"
                exts = {
                    ("." + str(ext).strip().lower().lstrip("."))
                    for ext in (rule.get("extensions") or [])
                    if isinstance(ext, str) and ext.strip()
                }
                dynamic_rules.append((pattern, exts))
        export = params.get("workbook_export")
        if isinstance(export, dict) and isinstance(export.get("filename"), str) and export["filename"].strip():
            fixed_names.add(export["filename"].strip())
    output_spec = body.get("output_spec") or []
    recipe_name = str(body.get("name") or "").strip()
    if output_spec and recipe_name:
        safe = re.sub(r"[^\w\u4e00-\u9fff.\-()（） ]+", "_", Path(f"{recipe_name}_结果.xlsx").name).strip(" .")[-120:]
        if safe:
            fixed_names.add(safe)
    return fixed_names, dynamic_rules


def _matches_dynamic_output(filename: str, pattern: str, extensions: set[str]) -> bool:
    if extensions and Path(filename).suffix.lower() not in extensions:
        return False
    return fnmatch.fnmatch(filename.lower(), pattern.lower())


def _is_delivered_output_record(record: FileRecord) -> bool:
    if record.kind != "output":
        return False
    profile = record.profile or {}
    if profile.get("intermediate"):
        return False
    return profile.get("delivery_status") not in {"intermediate", "candidate", "superseded"}


def _recipe_file_ids(db: Session, customer_id: str, recipe_id: str) -> set[str]:
    ids: set[str] = set()
    exact_inputs: set[str] = set(db.scalars(select(FileRecipe.file_id).where(
        FileRecipe.customer_id == customer_id, FileRecipe.recipe_id == recipe_id)))
    resolved_aliases: set[str] = set()
    records = list(db.scalars(select(RecipeRecord).where(
        RecipeRecord.recipe_id == recipe_id,
        RecipeRecord.customer_id == customer_id,
    ).order_by(RecipeRecord.version.desc())))
    for record in records:
        bindings = (record.body or {}).get("learned_from", {}).get("input_bindings", {})
        for alias, value in bindings.items() if isinstance(bindings, dict) else []:
            file_id = value if isinstance(value, str) else value.get("file_id") if isinstance(value, dict) else None
            if file_id:
                exact_inputs.add(str(file_id))
                resolved_aliases.add(alias)
    runs = list(db.scalars(select(Run).where(Run.recipe_id == recipe_id, Run.customer_id == customer_id,
                                             not_run_scoped_condition())))
    for run in runs:
        exact_inputs.update(run.input_file_ids or [])
        for item in (run.validation or {}).get("inputs", []):
            file_id = item.get("file_id") or (item.get("source") or {}).get("file_id") if isinstance(item, dict) else None
            if file_id:
                exact_inputs.add(str(file_id))
                resolved_aliases.add(item.get("alias"))
        if run.output_file_id:
            ids.add(run.output_file_id)
    ids.update(exact_inputs)
    exact_names = set(db.scalars(select(FileRecord.filename).where(
        FileRecord.id.in_(exact_inputs), FileRecord.kind != "output"))) if exact_inputs else set()
    # 旧流程缺少原件 ID 时才回退到名称；同名文件只选一个，优先流程来源会话。
    for record in records:
        inputs = (record.body or {}).get("inputs", [])
        origin = record.conversation_id or (record.body or {}).get("learned_from", {}).get("conversation_id")
        for item in inputs:
            if not isinstance(item, dict) or not item.get("source_file"):
                continue
            if item.get("alias") in resolved_aliases or item["source_file"] in exact_names:
                continue
            if len(inputs) == 1 and any(run.input_file_ids for run in runs):
                continue
            candidates = list(db.scalars(select(FileRecord).where(customer_file_condition(customer_id),
                                                                 FileRecord.filename == item["source_file"],
                                                                 FileRecord.kind != "output")))
            candidates = [candidate for candidate in candidates if _record_available(candidate)]
            linked = set(db.scalars(select(FileConversation.file_id).where(
                FileConversation.conversation_id == origin))) if origin else set()
            candidates.sort(key=lambda candidate: (0 if origin and candidate.conversation_id == origin
                                                    else 1 if candidate.id in linked else 2,
                                                    candidate.created_at, candidate.id))
            if candidates:
                ids.add(candidates[0].id)
                resolved_aliases.add(item.get("alias"))
                exact_names.add(item["source_file"])
    if runs:
        ids.update(db.scalars(select(FileRecord.id).where(FileRecord.run_id.in_([run.id for run in runs]))))
    # 聊天里先生成交付结果文件、后续再「保存成流程」时，原生成 Run 的 recipe_id 为空；
    # 按最新版流程声明的输出名/规则，补齐来源会话里已交付的同名结果文件，避免流程卡片/详情误显示「还没有生成文件」。
    if records:
        latest = records[0]
        origin = latest.conversation_id or (latest.body or {}).get("learned_from", {}).get("conversation_id")
        fixed_names, dynamic_rules = _declared_recipe_outputs(latest.body or {})
        if origin and (fixed_names or dynamic_rules):
            linked_conv = select(FileConversation.file_id).where(FileConversation.conversation_id == origin)
            out_candidates = list(db.scalars(select(FileRecord).where(
                customer_file_condition(customer_id),
                FileRecord.kind == "output",
                current_file_condition(),
                or_(FileRecord.conversation_id == origin, FileRecord.id.in_(linked_conv)),
            ).order_by(FileRecord.created_at.desc(), FileRecord.id.desc())))
            out_candidates = exclude_run_scoped(
                db, [c for c in out_candidates if _record_available(c) and _is_delivered_output_record(c)]
            )
            for name in fixed_names:
                match = next((
                    c for c in out_candidates
                    if c.filename == name or (c.profile or {}).get("original_filename") == name
                ), None)
                if match is not None:
                    ids.add(match.id)
            for pattern, exts in dynamic_rules:
                for candidate in out_candidates:
                    if _matches_dynamic_output(candidate.filename, pattern, exts):
                        ids.add(candidate.id)
    return ids


def recipe_files(db: Session, customer_id: str, recipe_id: str, *, primary_recipe_id: str | None = None) -> list[FileRecord]:
    """用流程引用、执行记录和原始输入绑定还原完整资料；旧公共资料只归主流程。"""
    available = exclude_run_scoped(db, list_files(db, customer_id=customer_id))
    links = list(db.scalars(select(FileRecipe).where(FileRecipe.customer_id == customer_id)))
    own = {link.file_id: link for link in links if link.recipe_id == recipe_id}
    ids = _recipe_file_ids(db, customer_id, recipe_id) | {file_id for file_id, link in own.items() if not link.excluded}
    if recipe_id == primary_recipe_id:
        recipe_ids = set(db.scalars(select(RecipeRecord.recipe_id).where(RecipeRecord.customer_id == customer_id)))
        attributed = {link.file_id for link in links if link.recipe_id in recipe_ids}
        for other in recipe_ids:
            attributed.update(_recipe_file_ids(db, customer_id, other))
        ids.update(record.id for record in available if record.id not in attributed)
    # 固定旧资料的归属，之后更换主流程也不会把这些文件搬到另一个流程。
    for record in available:
        if record.id in ids and record.id not in own:
            db.add(FileRecipe(file_id=record.id, recipe_id=recipe_id, customer_id=customer_id, excluded=False))
    db.flush()
    return [record for record in available if record.id in ids and not (own.get(record.id) and own[record.id].excluded)]


def remove_from_recipe(db: Session, record: FileRecord, user: User, customer_id: str, recipe_id: str) -> bool:
    from sheetmate.services.workflows import service as recipe_service
    require_customer(db, user, customer_id)
    recipe_service.resolve_customer_recipe(db, customer_id, recipe_id)
    if not can_access_in_customer(db, record, customer_id):
        raise ServiceError("这个文件不属于指定客户")
    link = db.get(FileRecipe, (record.id, recipe_id))
    if link is None:
        db.add(FileRecipe(file_id=record.id, recipe_id=recipe_id, customer_id=customer_id, excluded=True))
    else:
        link.excluded = True
    db.flush()
    return False


def customer_file_condition(customer_id: str):
    linked = select(FileCustomer.file_id).where(FileCustomer.customer_id == customer_id)
    return or_(FileRecord.customer_id == customer_id, FileRecord.id.in_(linked))


def can_access_in_customer(db: Session, record: FileRecord, customer_id: str) -> bool:
    return record.customer_id == customer_id or db.get(FileCustomer, (record.id, customer_id)) is not None


def can_access_in_conversation(db: Session, record: FileRecord, *, conversation_id: str,
                               customer_id: str | None = None) -> bool:
    return (record.conversation_id == conversation_id
            or db.get(FileConversation, (record.id, conversation_id)) is not None
            or bool(customer_id and can_access_in_customer(db, record, customer_id)))


def can_access_file(db: Session, user: User, record: FileRecord) -> bool:
    if user.role == "admin" or record.created_by == user.id:
        return True
    if record.customer_id and can_access_customer(db, user, record.customer_id):
        return True
    if any(can_access_customer(db, user, customer_id) for customer_id in db.scalars(
        select(FileCustomer.customer_id).where(FileCustomer.file_id == record.id)
    )):
        return True
    linked = select(FileConversation.conversation_id).where(FileConversation.file_id == record.id)
    return db.scalar(select(Conversation.id).where(
        Conversation.user_id == user.id,
        or_(Conversation.id == record.conversation_id, Conversation.id.in_(linked)),
    ).limit(1)) is not None


def retain_customer_files(db: Session, customer_id: str, *, conversation_id: str | None = None) -> None:
    """在解绑/删除客户前，把客户当前可见文件快照保留给对应会话，解绑后两边各自独立管理。"""
    conversation_ids = ([conversation_id] if conversation_id else list(db.scalars(
        select(Conversation.id).where(Conversation.customer_id == customer_id))))
    if not conversation_ids:
        return
    records = exclude_run_scoped(db, list(db.scalars(select(FileRecord).where(customer_file_condition(customer_id)))))
    file_ids = [record.id for record in records]
    if not file_ids:
        return
    existing = set(db.execute(select(FileConversation.file_id, FileConversation.conversation_id).where(
        FileConversation.file_id.in_(file_ids), FileConversation.conversation_id.in_(conversation_ids),
    )))
    db.add_all([FileConversation(file_id=file_id, conversation_id=conv_id)
                for file_id in file_ids for conv_id in conversation_ids if (file_id, conv_id) not in existing])
    db.flush()


def delete_if_unowned(db: Session, record: FileRecord) -> bool:
    """最后一个客户/会话引用释放后才回收原件；回滚事务时原件仍在。"""
    if record.customer_id or record.conversation_id:
        return False
    if db.scalar(select(FileCustomer.file_id).where(FileCustomer.file_id == record.id).limit(1)):
        return False
    if db.scalar(select(FileConversation.file_id).where(FileConversation.file_id == record.id).limit(1)):
        return False
    # 流程输入是独立引用；流程仍存在时，不能回收它使用的原件。
    if db.scalar(select(FileRecipe.file_id).where(FileRecipe.file_id == record.id).limit(1)):
        return False
    if record.run_id and db.scalar(select(Run.id).where(Run.id == record.run_id)) is not None:
        return False

    def contains_file_id(value: Any) -> bool:
        if isinstance(value, dict):
            return value.get("file_id") == record.id or any(contains_file_id(item) for item in value.values())
        if isinstance(value, (list, tuple)):
            return any(contains_file_id(item) for item in value)
        return value == record.id

    # Legacy runs/recipes may hold file IDs in JSON without a normalized link row.
    if any(record.id in (run.input_file_ids or []) or run.output_file_id == record.id
           or contains_file_id(run.steps or []) or contains_file_id(run.validation or {})
           for run in db.scalars(select(Run))):
        return False
    if any(contains_file_id(recipe.body or {}) for recipe in db.scalars(select(RecipeRecord))):
        return False
    path = record.stored_path
    db.delete(record)
    db.flush()
    # 老版本可能登记过指向同一路径的多个结果，其他记录仍持有时不能删原件。
    if db.scalar(select(FileRecord.id).where(FileRecord.stored_path == path).limit(1)) is None:
        db.info.setdefault("deleted_file_paths", set()).add(path)
    return True


def remove_from_customer(db: Session, record: FileRecord, user: User, customer_id: str) -> bool:
    """从客户文件移除，并同步解除当前绑定在该客户下的所有会话引用，保证客户与绑定会话两边一致。"""
    require_customer(db, user, customer_id)
    if not can_access_in_customer(db, record, customer_id):
        raise ServiceError("这个文件不属于指定客户")
    bound_conv_ids = set(db.scalars(select(Conversation.id).where(Conversation.customer_id == customer_id)))
    for conv_id in bound_conv_ids:
        link = db.get(FileConversation, (record.id, conv_id))
        if link is not None:
            db.delete(link)
    if record.conversation_id in bound_conv_ids:
        record.conversation_id = None
    release_customer_reference(db, record, customer_id)
    db.flush()
    return delete_if_unowned(db, record)


def release_customer_reference(db: Session, record: FileRecord, customer_id: str) -> None:
    link = db.get(FileCustomer, (record.id, customer_id))
    if link is not None:
        db.delete(link)
    db.flush()
    if record.customer_id == customer_id:
        record.customer_id = db.scalar(select(FileCustomer.customer_id).where(
            FileCustomer.file_id == record.id, FileCustomer.customer_id != customer_id,
        ).order_by(FileCustomer.customer_id).limit(1))
        db.flush()


def remove_from_conversation(db: Session, record: FileRecord, user: User, conversation_id: str) -> bool:
    conv = db.get(Conversation, conversation_id)
    if conv is None or conv.user_id != user.id:
        raise Forbidden("你没有权限修改这个会话的文件")
    if record.conversation_id != conversation_id and db.get(FileConversation, (record.id, conversation_id)) is None:
        raise ServiceError("这个文件不属于指定会话")
    link = db.get(FileConversation, (record.id, conversation_id))
    if link is not None:
        db.delete(link)
    if record.conversation_id == conversation_id:
        record.conversation_id = None
    db.flush()
    return delete_if_unowned(db, record)


def remove_from_workspace(db: Session, record: FileRecord, user: User, conversation_id: str) -> bool:
    """聊天工作区里删除一个文件：
    - 已绑定客户时：直接从客户移除并同步解除该客户所有绑定会话的引用，保证客户与聊天文件完全一致；
    - 未绑定客户时：仅从当前独立会话移除。"""
    conv = db.get(Conversation, conversation_id)
    if conv is None or conv.user_id != user.id:
        raise Forbidden("你没有权限修改这个会话的文件")
    if conv.customer_id and can_access_in_customer(db, record, conv.customer_id):
        return remove_from_customer(db, record, user, conv.customer_id)
    return remove_from_conversation(db, record, user, conversation_id)


def batch_remove_files(db: Session, user: User, file_ids: list[str], *,
                       customer_id: str | None = None, conversation_id: str | None = None,
                       recipe_id: str | None = None) -> dict[str, int]:
    """批量移除多个文件（如整文件夹删除）：先统一校验权限，再逐个解除归属并回收无引用原件。"""
    ids = list(dict.fromkeys(fid.strip() for fid in file_ids if isinstance(fid, str) and fid.strip()))
    if not ids:
        raise ServiceError("请至少选择一个文件")
    if len(ids) > 1000:
        raise ServiceError("单次批量删除最多支持 1000 个文件")
    if customer_id and conversation_id:
        raise ServiceError("请指定客户或会话中的一个删除范围")
    records: list[FileRecord] = []
    for fid in ids:
        record = db.get(FileRecord, fid)
        if record is None:
            continue
        if not can_access_file(db, user, record):
            raise Forbidden("你没有权限访问这个文件")
        records.append(record)
    removed = 0
    deleted = 0
    for record in records:
        scope = customer_id or record.customer_id
        if recipe_id:
            if not scope or conversation_id:
                raise ServiceError("流程文件需要指定客户")
            was_deleted = remove_from_recipe(db, record, user, scope, recipe_id)
        elif conversation_id:
            was_deleted = remove_from_workspace(db, record, user, conversation_id)
        elif scope:
            was_deleted = remove_from_customer(db, record, user, scope)
        elif record.conversation_id:
            was_deleted = remove_from_conversation(db, record, user, record.conversation_id)
        else:
            was_deleted = delete_if_unowned(db, record)
            if not was_deleted:
                raise ServiceError("文件仍被会话使用，请在所属会话中管理")
        removed += 1
        if was_deleted:
            deleted += 1
    return {"removed": removed, "deleted": deleted}


def preview(record: FileRecord, sheet: str | None = None, offset: int = 0, limit: int = 50, *, path: Path | None = None) -> dict[str, Any]:
    source = path or materialize_ref(record.stored_path)
    if source.suffix.lower() in IMAGE_SUFFIXES:
        raise ServiceError("图片不支持表格预览，请使用图片预览")
    if source.suffix.lower() == ".zip":
        raise ServiceError("压缩包不支持表格预览，请直接下载查看")
    sheets = _read_file_copy(source)
    chosen = next((s for s in sheets if s.name == sheet), sheets[0]) if sheet else sheets[0]
    part = chosen.df.iloc[offset : offset + limit]
    return {
        "file_id": record.id, "filename": record.filename, "sheet": chosen.name, "sheets": [s.name for s in sheets],
        "total": int(len(chosen.df)), "offset": offset, "limit": limit,
        "columns": [str(c) for c in chosen.df.columns], "rows": frame_rows(part), "header": chosen.header.to_dict(),
    }


def list_files(db: Session, *, customer_id: str | None = None, conversation_id: str | None = None,
               kinds: tuple[str, ...] | None = None, available_only: bool = True,
               include_superseded: bool = False, include_run_scoped: bool = False) -> list[FileRecord]:
    """统一的文件查询口径：
    - 传了 customer_id（客户页或已绑定客户的聊天）：以客户文件为唯一真相源，两边展示完全一致；
    - 仅传 conversation_id（未绑定客户的独立聊天）：仅查询该会话自己的文件；
    - 默认排除重复跑流程产生的临时输入（run_input）和重跑输出（replay / scope=run）。"""
    if customer_id:
        scope = customer_file_condition(customer_id)
    elif conversation_id:
        linked = select(FileConversation.file_id).where(FileConversation.conversation_id == conversation_id)
        scope = or_(FileRecord.conversation_id == conversation_id, FileRecord.id.in_(linked))
    else:
        return []
    stmt = select(FileRecord).where(scope).order_by(FileRecord.created_at.desc())
    if not include_superseded:
        stmt = stmt.where(current_file_condition())
    if kinds:
        stmt = stmt.where(FileRecord.kind.in_(kinds))
    raw_records = list(db.scalars(stmt))
    if not available_only:
        records = raw_records
    else:
        records = [record for record in raw_records if _record_available(record)]
    if not include_run_scoped:
        records = exclude_run_scoped(db, records)
    return records


# ---------------------------------------------------------------------------
# 工作区
# ---------------------------------------------------------------------------


def table_base_name(filename: str) -> str:
    """表名去掉日期月份，让每个月的同类文件得到同一个表名（Recipe 的输入名因此稳定）：运费明细_2026-09.xlsx → 运费明细"""
    stem = file_pattern_from_name(filename).replace("*", "").strip(" _-")
    return stem or Path(filename).stem


def load_into_workspace(ws: Workspace, record: FileRecord, *, path: Path | None = None,
                        sheets: list[SheetData] | None = None, protect: bool = False) -> list[TableInfo]:
    """把文件的每个 sheet 存成工作区里的一张表。期望结果文件的表名用「期望_sheet名」。

    protect：对话工作区用——联系方式和地址换成令牌后再存（见 sheetmate.services.privacy.workspace）。"""
    profile = dict(getattr(record, "profile", None) or {})
    version = stored_file_version(record.stored_path, profile.get(FILE_VERSION_KEY))
    same_version = (profile.get(FILE_VERSION_KEY) or {}).get("sha256") == version["sha256"]
    original_bytes = path is None or content_digest(path) == version["sha256"]
    if profile.get("file_only") and same_version and original_bytes:
        return []
    if sheets is None:  # 调用方刚读取过同一份内容（例如新建文件登记后立即载入）时直接复用
        sheets = read_workbook(path) if path is not None else _read_file_copy(materialize_ref(record.stored_path))
    if original_bytes:
        if not same_version:
            # 旧画像没有可验证的版本，或原件已更新：仅对本次实际读取的数据重新画像。
            refreshed = profile_workbook(sheets, preview_rows=0)
            for sheet_profile in refreshed["sheets"]:
                sheet_profile.pop("preview", None)
            profile = {key: value for key, value in profile.items()
                       if key not in {"sheets", "file_only", FILE_MEMORY_KEY}}
            profile.update(refreshed)
        else:
            quality_by_sheet = {sheet.name: dict(sheet.quality or {}) for sheet in sheets}
            profile["sheets"] = [{**saved, "quality": quality_by_sheet.get(saved.get("sheet"), saved.get("quality", {}))}
                                 for saved in profile.get("sheets", [])]
        profile[FILE_VERSION_KEY] = version
        record.profile = profile
    for info in ws.list_tables():  # 同一个文件重复加载时先清掉旧表
        if info.file_id == record.id:
            ws.drop(info.name)
    base = table_base_name(record.filename)
    if ws.exists(sanitize_table_name(base)):
        # 工作区里已经有别的文件占了这个名字（例如同时上传了 9 月和 10 月）：用带日期的完整文件名，方便区分
        base = Path(record.filename).stem
    tables = []
    masking = False
    if protect:
        from sheetmate.services.privacy import choices as privacy_choices
        from sheetmate.services.privacy import workspace as privacy_workspace

        masking = privacy_workspace.protecting()
    for sheet in sheets:
        frame = privacy_workspace.mask_frame(record.id, sheet.name, sheet.df)[0] if masking else sheet.df
        if record.kind == "expected":
            name = f"期望_{sheet.name}"
        else:
            name = base if len(sheets) == 1 else f"{base}_{sheet.name}"
        name = ws.unique_name(name)
        info = ws.put_dataframe(
            name, frame, label=f"{record.filename} · {sheet.name}", source="uploaded", privacy_masked=masking,
            privacy_sig=privacy_choices.signature(record.id) if masking else "",
            role="expected" if record.kind == "expected" else "input", file_id=record.id, filename=record.filename,
            sheet=sheet.name, header=sheet.header.to_dict(), file_version=version["sha256"] if original_bytes else "",
            read_quality=dict(sheet.quality or {}),
            description=("人工做好的期望结果" if record.kind == "expected" else
                         "系统生成的工作簿，可继续作为输入处理" if record.kind == "output" else "上传的原始数据")
                        + (f"，标题：{sheet.header.title}" if sheet.header.title else ""),
        )
        if original_bytes:
            saved = profile.get(FILE_MEMORY_KEY) or {}
            # 令牌版的表不沿用旧的探测记忆（它可能是在真实数据上做的，里面有真实样例）：用换成令牌的画像重新开始
            restored = not masking and saved.get("sha256") == version["sha256"] and restore_memory(
                ws, name, (saved.get("sheets") or {}).get(sheet.name, {}),
            )
            if not restored:
                sheet_profile = next((item for item in profile.get("sheets", []) if item.get("sheet") == sheet.name), None)
                if sheet_profile:
                    if masking:
                        sheet_profile = privacy_workspace.mask_profile(sheet_profile, frame)
                    seed_profile(ws, name, {**sheet_profile, "preview": {
                        "columns": info.column_names, "rows": frame_rows(frame, 5),
                    }})
        tables.append(ws.require(name))
    return tables


def export_tables(ws: Workspace, sheets: list[tuple[str, str]], path: Path) -> list[dict[str, Any]]:
    specs = [SheetSpec(name=sheet_name or table, df=ws.df(table)) for table, sheet_name in sheets]
    return write_excel(path, specs)


_PRECOMPRESSED_SUFFIXES = {".xlsx", ".xlsm", ".zip", ".png", ".jpg", ".jpeg", ".webp", ".gif"}


def build_download_zip(entries: list[tuple[str, str, str | Path]]) -> Path:
    """将多个结果文件打包为临时 zip（逐个先按脱敏规则还原真实内容与文件名），供批量下载。"""
    import secrets
    from sheetmate.services.privacy.workspace import restored_download, restored_filename

    folder = (
        Path(tempfile.gettempdir()) / "sheetmate_downloads"
        if is_using_remote_storage()
        else settings.data_dir / "privacy" / "downloads"
    )
    folder.mkdir(parents=True, exist_ok=True)
    archive_path = folder / f"batch_{secrets.token_hex(8)}.zip"
    used: set[str] = set()
    try:
        with zipfile.ZipFile(archive_path, "w") as archive:
            for file_id, filename, stored_path in entries:
                safe_name = safe_filename(restored_filename(filename))
                arcname = safe_name
                if arcname.casefold() in used:
                    suffix = Path(safe_name).suffix
                    stem = safe_name[:-len(suffix)] if suffix else safe_name
                    number = 1
                    while True:
                        addition = f"（{number}）"
                        candidate = f"{stem[:120 - len(addition) - len(suffix)]}{addition}{suffix}"
                        if candidate.casefold() not in used:
                            arcname = candidate
                            break
                        number += 1
                used.add(arcname.casefold())
                local_source = materialize_ref(stored_path)
                source_path, temporary = restored_download(local_source, file_id)
                try:
                    compression = (zipfile.ZIP_STORED
                                   if Path(arcname).suffix.lower() in _PRECOMPRESSED_SUFFIXES
                                   else zipfile.ZIP_DEFLATED)
                    archive.write(source_path, arcname=arcname, compress_type=compression)
                finally:
                    if temporary:
                        source_path.unlink(missing_ok=True)
    except BaseException:
        archive_path.unlink(missing_ok=True)
        raise
    return archive_path

"""客户流程包批量导出 / 导入迁移工具。

基于现有标准「完整流程包（mode=exact）」接口实现跨环境无损迁移（本地 SQLite+磁盘 -> MySQL+OSS，
或本地 MySQL+缤纷云 -> 公司 MySQL+顺丰云 OSS）：

1. 迁移前导出：
   PYTHONPATH=backend backend/.venv/bin/python backend/scripts/migrate_packages.py export --out backend/data/migration_exports

2. 切换 .env 到目标 MySQL + OSS 后导入：
   PYTHONPATH=backend backend/.venv/bin/python backend/scripts/migrate_packages.py import --dir backend/data/migration_exports
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from sqlalchemy import select

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sheetmate.core.config.settings import settings
from sheetmate.core.storage import get_storage, ref_bytes, ref_exists
from sheetmate.db.models import Customer, User
from sheetmate.db.session import engine, init_db, session_scope
from sheetmate.services.customers import service as customer_service
from sheetmate.services.files import service as file_service
from sheetmate.services.identity import auth as auth_service
from sheetmate.services.workflows import package as package_service
from sheetmate.services.workflows import service as recipe_service


def cmd_export(out_dir: Path, *, include_demo: bool = False) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "format": "sheetmate.migration-bundle",
        "version": 1,
        "source_db_dialect": engine.dialect.name,
        "source_storage_backend": get_storage().name,
        "customers": [],
    }
    total_packages = 0
    total_standalone = 0

    with session_scope() as db:
        customers = list(db.scalars(select(Customer).order_by(Customer.created_at, Customer.id)))
        for customer in customers:
            if not include_demo and customer.name == "顺达物流（示例）":
                continue
            entry: dict[str, Any] = {
                "id": customer.id,
                "name": customer.name,
                "code": customer.code or "",
                "description": customer.description or "",
                "mascot": customer.mascot or "",
                "primary_recipe_id": customer.primary_recipe_id,
                "packages": [],
                "standalone_files": [],
            }
            recs = recipe_service.latest_records(db, customer_id=customer.id)
            for rec in recs:
                recipe = recipe_service.record_to_recipe(rec)
                filename, data = package_service.export_package(db, recipe, mode=package_service.MODE_EXACT)
                saved_name = f"{customer.id}_{rec.recipe_id}_{filename}"
                (out_dir / saved_name).write_bytes(data)
                entry["packages"].append({
                    "recipe_id": rec.recipe_id,
                    "recipe_name": rec.name,
                    "version": rec.version,
                    "is_primary": customer.primary_recipe_id == rec.recipe_id,
                    "filename": filename,
                    "path": saved_name,
                    "size": len(data),
                })
                total_packages += 1
                print(f"[export] {customer.name} / {rec.name} (v{rec.version}) -> {saved_name} ({len(data)} bytes)")

            if not recs:
                files = file_service.list_files(db, customer_id=customer.id, kinds=("input", "expected"))
                for rec in files:
                    if not ref_exists(rec.stored_path):
                        continue
                    raw = ref_bytes(rec.stored_path)
                    sub = out_dir / "standalone" / customer.id
                    sub.mkdir(parents=True, exist_ok=True)
                    dest = sub / f"{rec.id}_{file_service.safe_filename(rec.filename)}"
                    dest.write_bytes(raw)
                    entry["standalone_files"].append({
                        "file_id": rec.id,
                        "filename": rec.filename,
                        "kind": rec.kind,
                        "path": str(dest.relative_to(out_dir)),
                        "size": len(raw),
                    })
                    total_standalone += 1
                    print(f"[export] {customer.name} standalone file -> {rec.filename} ({len(raw)} bytes)")
            manifest["customers"].append(entry)

    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[export] 完成：{len(manifest['customers'])} 个客户，{total_packages} 个完整流程包，{total_standalone} 个独立文件 -> {manifest_path}")
    return manifest


def cmd_import(src_dir: Path, *, account: str | None = None, skip_existing_recipes: bool = True) -> dict[str, Any]:
    manifest_path = src_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"未找到迁移清单：{manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    customers_spec = manifest.get("customers") or []

    settings.ensure_dirs()
    init_db()
    storage = get_storage()
    print(f"[import] 目标数据库={engine.dialect.name}，存储后端={storage.name}（remote={storage.is_remote}）")

    imported_customers = 0
    imported_recipes = 0
    imported_files = 0

    with session_scope() as db:
        admin = auth_service.ensure_admin(db)
        user = db.scalar(select(User).where(User.account == account)) if account else admin
        if user is None:
            raise ValueError(f"未找到导入账号：{account}")

        for item in customers_spec:
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            customer = db.scalar(select(Customer).where(Customer.name == name))
            if customer is None:
                customer = customer_service.create_customer(
                    db,
                    user,
                    name,
                    str(item.get("code") or ""),
                    str(item.get("description") or ""),
                )
                if item.get("mascot"):
                    customer.mascot = str(item["mascot"])
                imported_customers += 1
                print(f"[import] 新建客户：{customer.name} ({customer.id})")
            else:
                print(f"[import] 复用已有客户：{customer.name} ({customer.id})")

            existing_recipe_names = {
                rec.name for rec in recipe_service.latest_records(db, customer_id=customer.id)
            }
            primary_imported_id: str | None = None
            for pkg in item.get("packages") or []:
                pkg_path = src_dir / str(pkg["path"])
                if not pkg_path.is_file():
                    print(f"[import] 跳过缺失包：{pkg_path}")
                    continue
                if skip_existing_recipes and pkg.get("recipe_name") in existing_recipe_names:
                    print(f"[import] 跳过已存在流程：{customer.name} / {pkg.get('recipe_name')}")
                    continue
                result = package_service.import_package(
                    db,
                    data=pkg_path.read_bytes(),
                    filename=str(pkg.get("filename") or pkg_path.name),
                    customer_id=customer.id,
                    user=user,
                )
                saved = result["record"]
                imported_recipes += 1
                imported_files += int(result.get("imported_files") or 0)
                if pkg.get("is_primary"):
                    primary_imported_id = saved.recipe_id
                print(
                    f"[import] 已导入流程：{customer.name} / {saved.name} "
                    f"(recipe_id={saved.recipe_id}, files={result.get('imported_files')})"
                )

            if primary_imported_id:
                customer.primary_recipe_id = primary_imported_id

            existing_file_names = {
                rec.filename for rec in file_service.list_files(db, customer_id=customer.id, kinds=("input", "expected"))
            }
            for fitem in item.get("standalone_files") or []:
                fpath = src_dir / str(fitem["path"])
                if not fpath.is_file():
                    continue
                fname = str(fitem.get("filename") or fpath.name)
                if fname in existing_file_names:
                    print(f"[import] 跳过已存在独立文件：{customer.name} / {fname}")
                    continue
                rec = file_service.save_upload(
                    db,
                    data=fpath.read_bytes(),
                    filename=fname,
                    user=user,
                    customer_id=customer.id,
                    kind=str(fitem.get("kind") or "input"),
                )
                imported_files += 1
                print(f"[import] 已导入独立文件：{customer.name} / {rec.filename} -> {rec.stored_path}")

    summary = {
        "customers_created": imported_customers,
        "recipes_imported": imported_recipes,
        "files_imported": imported_files,
    }
    print(f"[import] 完成：{summary}")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="SheetMate 客户流程包导出/导入迁移工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_exp = sub.add_parser("export", help="使用现有完整流程包接口导出全部客户流程")
    p_exp.add_argument("--out", default=str(BACKEND_DIR / "data" / "migration_exports"), help="导出目录")
    p_exp.add_argument("--include-demo", action="store_true", help="是否包含内置示例客户")

    p_imp = sub.add_parser("import", help="将导出的完整流程包导入当前配置的数据库与 OSS")
    p_imp.add_argument("--dir", default=str(BACKEND_DIR / "data" / "migration_exports"), help="导入目录")
    p_imp.add_argument("--account", default=None, help="归属账号（默认管理员账号）")
    p_imp.add_argument("--force", action="store_true", help="即使客户下已有同名流程也继续导入")

    args = parser.parse_args()
    if args.command == "export":
        cmd_export(Path(args.out), include_demo=args.include_demo)
    else:
        cmd_import(Path(args.dir), account=args.account, skip_existing_recipes=not args.force)


if __name__ == "__main__":
    main()

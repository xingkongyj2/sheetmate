"""对象存储（OSS / S3 兼容层）与 MySQL 8.0+ 适配回归测试。"""

from __future__ import annotations

import hashlib
import io
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import openpyxl
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from sheetmate.core.config.settings import settings
from sheetmate.core.storage import (
    S3Config,
    S3Storage,
    get_storage,
    is_remote_ref,
    normalize_key,
    register_storage_backend,
    set_storage,
)


class _ClientError(Exception):
    def __init__(self, code: str, status: int = 400, message: str = "error") -> None:
        super().__init__(f"{code}: {message}")
        self.response = {"Error": {"Code": code, "Message": message}, "ResponseMetadata": {"HTTPStatusCode": status}}


class _FakeS3Client:
    """内存版 S3 客户端，可模拟 ListObjectsV2 不支持、DeleteObjects 失败等企业内网网关特性。"""

    def __init__(self, *, fail_v2_list: bool = False, fail_batch_delete: bool = False) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, str, str, datetime]] = {}
        self.fail_v2_list = fail_v2_list
        self.fail_batch_delete = fail_batch_delete
        self.counts = {"put": 0, "head": 0, "get": 0}

    def put_object(self, *, Bucket: str, Key: str, Body: Any, ContentType: str = "application/octet-stream"):
        self.counts["put"] += 1
        data = Body.read() if hasattr(Body, "read") else bytes(Body)
        etag = hashlib.md5(data).hexdigest()
        self.objects[(Bucket, Key)] = (data, etag, ContentType, datetime.now(timezone.utc))
        return {"ETag": f'"{etag}"'}

    def upload_file(self, Filename: str, Bucket: str, Key: str, ExtraArgs: dict | None = None, Config: Any = None):
        data = Path(Filename).read_bytes()
        ctype = (ExtraArgs or {}).get("ContentType", "application/octet-stream")
        self.put_object(Bucket=Bucket, Key=Key, Body=data, ContentType=ctype)

    def head_object(self, *, Bucket: str, Key: str):
        self.counts["head"] += 1
        item = self.objects.get((Bucket, Key))
        if item is None:
            raise _ClientError("404", 404, "Not Found")
        data, etag, ctype, mtime = item
        return {"ContentLength": len(data), "ETag": f'"{etag}"', "ContentType": ctype, "LastModified": mtime}

    def get_object(self, *, Bucket: str, Key: str):
        self.counts["get"] += 1
        item = self.objects.get((Bucket, Key))
        if item is None:
            raise _ClientError("NoSuchKey", 404, "Not Found")
        data, etag, ctype, mtime = item
        return {
            "Body": io.BytesIO(data),
            "ContentLength": len(data),
            "ETag": f'"{etag}"',
            "ContentType": ctype,
            "LastModified": mtime,
        }

    def delete_object(self, *, Bucket: str, Key: str):
        self.objects.pop((Bucket, Key), None)
        return {}

    def delete_objects(self, *, Bucket: str, Delete: dict):
        if self.fail_batch_delete:
            raise _ClientError("NotImplemented", 501, "Batch delete unsupported")
        for obj in Delete.get("Objects") or []:
            self.objects.pop((Bucket, obj["Key"]), None)
        return {}

    def list_objects_v2(self, *, Bucket: str, Prefix: str = "", MaxKeys: int = 1000, ContinuationToken: str | None = None):
        if self.fail_v2_list:
            raise _ClientError("NotImplemented", 501, "ListObjectsV2 unsupported")
        keys = sorted(k for (b, k) in self.objects if b == Bucket and k.startswith(Prefix))
        return {"Contents": [{"Key": k} for k in keys[:MaxKeys]], "IsTruncated": False}

    def list_objects(self, *, Bucket: str, Prefix: str = "", MaxKeys: int = 1000, Marker: str | None = None):
        keys = sorted(k for (b, k) in self.objects if b == Bucket and k.startswith(Prefix))
        if Marker:
            keys = [k for k in keys if k > Marker]
        return {"Contents": [{"Key": k} for k in keys[:MaxKeys]], "IsTruncated": False}

    def head_bucket(self, *, Bucket: str):
        return {}


def _xlsx_bytes(rows: list[list[Any]]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "账单"
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_normalize_key_safety():
    assert normalize_key("oss://uploads/c_1/测试.xlsx") == "uploads/c_1/测试.xlsx"
    assert normalize_key("/outputs\\conv_1//结果.xlsx") == "outputs/conv_1/结果.xlsx"
    with pytest.raises(ValueError):
        normalize_key("../secret.key")
    with pytest.raises(ValueError):
        normalize_key("uploads/../etc/passwd")


def test_s3_storage_prefix_isolation_cache_and_fallbacks(tmp_path):
    fake = _FakeS3Client(fail_v2_list=True, fail_batch_delete=True)
    # 同桶里另一个应用的文件（模拟 Lantera）绝不能被 SheetMate 看到或删掉
    fake.put_object(Bucket="shared-bucket", Key="lantera/releases/latest.json", Body=b'{"v":"1"}')

    storage = S3Storage(
        S3Config(
            endpoint_url="https://s3.bitiful.net",
            bucket="shared-bucket",
            access_key_id="ak",
            secret_access_key="sk",
            prefix="sheetmate",
            cache_dir=tmp_path / "cache",
        ),
        client=fake,
    )
    ref = storage.put_bytes("uploads/c_1/中文账单.xlsx", b"v1-bytes")
    assert ref == "oss://uploads/c_1/中文账单.xlsx"
    assert is_remote_ref(ref)
    assert ("shared-bucket", "sheetmate/uploads/c_1/中文账单.xlsx") in fake.objects
    assert storage.exists(ref)
    assert storage.list_keys() == ["uploads/c_1/中文账单.xlsx"]

    # 物化保留文件名和扩展名，且覆写后缓存自动按 ETag 刷新
    local1 = storage.materialize(ref)
    assert local1.name == "中文账单.xlsx"
    assert local1.read_bytes() == b"v1-bytes"

    storage.put_bytes("uploads/c_1/中文账单.xlsx", b"v2-updated-bytes")
    local2 = storage.materialize(ref)
    assert local2.read_bytes() == b"v2-updated-bytes"

    # 前缀清理降级单删，且不影响同桶其它前缀
    removed = storage.delete_prefix("uploads")
    assert removed == 1
    assert not storage.exists(ref)
    assert ("shared-bucket", "lantera/releases/latest.json") in fake.objects


def test_oss_end_to_end_files_scripts_package_and_rollback(client, tmp_path):
    from sheetmate.db.models import Customer, FileRecord, User
    from sheetmate.db.session import session_scope
    from sheetmate.engine.scripts import store as script_store
    from sheetmate.recipe.definition.schema import Recipe
    from sheetmate.services.customers import service as customer_service
    from sheetmate.services.files import service as file_service
    from sheetmate.services.workflows import package as package_service
    from sheetmate.services.workflows import runs as run_service
    from sheetmate.services.workflows import service as recipe_service

    fake = _FakeS3Client()
    previous_storage = get_storage()
    oss = S3Storage(
        S3Config(
            endpoint_url="https://oss.sf-internal.local",
            bucket="sf-sheetmate",
            access_key_id="ak",
            secret_access_key="sk",
            prefix="sheetmate-test",
            addressing_style="path",
            verify_ssl=False,
            cache_dir=tmp_path / "oss_cache",
        ),
        client=fake,
    )
    set_storage(oss)
    try:
        # 记录原有本地目录文件数，验证后续所有操作绝不往本地 uploads/outputs/scripts 写入新文件
        before_uploads = set(settings.uploads_dir.rglob("*")) if settings.uploads_dir.exists() else set()
        before_outputs = set(settings.outputs_dir.rglob("*")) if settings.outputs_dir.exists() else set()
        scripts_dir = settings.data_dir / "scripts"
        before_scripts = set(scripts_dir.rglob("*")) if scripts_dir.exists() else set()

        sample_xlsx = _xlsx_bytes([["运单号", "金额"], ["SF001", 12.5], ["SF002", 28.0]])

        # 1. 创建客户并上传文件 -> 进 OSS，不落本地 uploads/
        cust = client.post("/api/customers", json={"name": "顺丰OSS测试客户"}).json()["customer"]
        up = client.post(
            f"/api/customers/{cust['id']}/files",
            files={"file": ("运费明细.xlsx", sample_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        assert up.status_code == 200, up.text
        file_id = up.json()["file"]["file_id"]

        with session_scope() as db:
            rec = db.get(FileRecord, file_id)
            assert rec is not None
            assert rec.stored_path.startswith("oss://uploads/")
            assert oss.exists(rec.stored_path)

        # 2. 预览与下载均从 OSS 读取
        prev = client.get(f"/api/files/{file_id}/preview")
        assert prev.status_code == 200, prev.text
        assert prev.json()["preview"]["total"] == 2

        dl = client.get(f"/api/files/{file_id}/download")
        assert dl.status_code == 200
        assert len(dl.content) > 0

        # 3. 输出文件登记 -> 进 OSS 且清理 staging 临时文件
        with session_scope() as db:
            admin = db.scalar(select(User).where(User.account == settings.admin_account))
            assert admin is not None
            out_staging = run_service.output_path_for("run_test", "结果.xlsx", customer_id=cust["id"])
            out_staging.write_bytes(sample_xlsx)
            out_rec = file_service.register_output(
                db, path=out_staging, filename="结果.xlsx", customer_id=cust["id"],
                conversation_id=None, run_id=None, user_id=admin.id,
            )
            out_ref = out_rec.stored_path
            assert out_ref.startswith("oss://outputs/")
        assert not out_staging.exists()
        assert oss.exists(out_ref)

        # 4. Python 脚本存取 -> 进 OSS，不落本地 scripts/
        saved_script = script_store.save_script("print('hello oss')\n", "测试脚本")
        script_store.bind_script(saved_script["script_id"], customer_id=cust["id"])
        loaded_script = script_store.read_script(saved_script["script_id"])
        assert loaded_script["code"] == "print('hello oss')\n"
        assert any(k.endswith(f"{saved_script['script_id']}.py") for _, k in fake.objects)

        # 5. 保存含 Python 步骤的流程 -> 导出完整流程包 -> 导入到空客户（全程 OSS）
        with session_scope() as db:
            admin = db.scalar(select(User).where(User.account == settings.admin_account))
            assert admin is not None
            recipe = Recipe(
                name="OSS迁移测试流程",
                customer_id=cust["id"],
                inputs=[{"alias": "运费明细", "source_file": "运费明细.xlsx", "required_columns": ["运单号", "金额"]}],
                steps=[{"id": 1, "name": "脚本处理", "kind": "python", "formula": "python_script", "output": "script_out",
                        "params": {"script_id": saved_script["script_id"], "input_tables": ["运费明细"]}}],
            )
            recipe_service.save_recipe(db, recipe)
            rec_in = db.get(FileRecord, file_id)
            assert rec_in is not None
            file_service.retain_for_recipe(db, rec_in, cust["id"], recipe.id)
            pkg_name, pkg_bytes = package_service.export_package(db, recipe, mode="exact")
            assert pkg_name.endswith("_完整流程包.zip")

            cust2 = customer_service.create_customer(db, admin, "顺丰OSS导入目标客户", "", "")
            imp = package_service.import_package(db, data=pkg_bytes, filename=pkg_name, customer_id=cust2.id, user=admin)
            assert imp["imported_files"] >= 1
            imported_recipe = recipe_service.get_recipe(db, imp["record"].recipe_id)
            assert imported_recipe.name == "OSS迁移测试流程"

        # 6. 事务回滚时自动清理新上传的 OSS 孤儿对象
        orphan_refs: list[str] = []
        with pytest.raises(RuntimeError, match="force rollback"):
            with session_scope() as db:
                admin = db.scalar(select(User).where(User.account == settings.admin_account))
                assert admin is not None
                rec_rb = file_service.save_upload(
                    db, data=sample_xlsx, filename="回滚测试.xlsx", user=admin, customer_id=cust["id"],
                )
                orphan_refs.append(rec_rb.stored_path)
                assert oss.exists(rec_rb.stored_path)
                raise RuntimeError("force rollback")
        assert orphan_refs and not oss.exists(orphan_refs[0])

        # 7. 验证本地 uploads / outputs / scripts 目录零新增持久化文件
        after_uploads = set(settings.uploads_dir.rglob("*")) if settings.uploads_dir.exists() else set()
        after_outputs = set(settings.outputs_dir.rglob("*")) if settings.outputs_dir.exists() else set()
        after_scripts = set(scripts_dir.rglob("*")) if scripts_dir.exists() else set()
        assert after_uploads == before_uploads
        assert after_outputs == before_outputs
        assert after_scripts == before_scripts

        # 8. 验证自定义存储后端扩展注册点（供未来非 S3 私有协议接入）
        register_storage_backend("sf_custom_test", lambda: oss)
    finally:
        set_storage(previous_storage)


def test_mysql_dialect_full_compatibility():
    """连接真实 MySQL 8.0/8.4 实例验证全部 DDL、JSON 查询、幂等插入、LONGTEXT 与记忆序列。"""
    mysql_url = os.environ.get("SHEETMATE_TEST_MYSQL_URL", "").strip()
    if not mysql_url:
        pytest.skip("未设置 SHEETMATE_TEST_MYSQL_URL，跳过真实 MySQL 集成测试")

    from sheetmate.db import models  # noqa: F401
    from sheetmate.db.models import (
        AgentExecution,
        AgentToolOutput,
        AgentToolReceipt,
        Conversation,
        Customer,
        FileRecord,
        Memory,
        Message,
        Run,
        User,
        now,
    )
    from sheetmate.db.session import Base, _add_missing_columns, _ensure_indexes, insert_ignore
    from sheetmate.services.files import service as file_service

    eng = create_engine(mysql_url, pool_pre_ping=True, connect_args={"charset": "utf8mb4"})
    Session = sessionmaker(bind=eng, expire_on_commit=False, autoflush=False)
    try:
        Base.metadata.drop_all(eng)
        Base.metadata.create_all(eng)
        with eng.begin() as conn:
            _add_missing_columns(conn)
            _ensure_indexes(conn)

        with Session() as db:
            user = User(account="mysql_tester", password_hash="hash", display_name="测试员", role="admin")
            db.add(user)
            db.flush()
            cust = Customer(name="MySQL验证客户", created_by=user.id)
            db.add(cust)
            db.flush()

            # 1. LONGTEXT (>100KB) 写入与读取
            conv = Conversation(user_id=user.id, customer_id=cust.id, title="大文本测试")
            db.add(conv)
            db.flush()
            big_text = "账单明细行内容_" * 15_000  # > 300 KB UTF-8
            msg_user = Message(conversation_id=conv.id, role="user", content=big_text)
            msg_asst = Message(
                conversation_id=conv.id,
                role="assistant",
                content="ok",
                meta={"execution_id": "exec_test_1", "execution": {"status": "running", "llm_usage_pending": True, "duration_ms": 123.5}},
            )
            db.add_all([msg_user, msg_asst])
            db.flush()
            assert len(db.get(Message, msg_user.id).content) == len(big_text)

            # 2. JSON 表达式查询（.as_string / .as_boolean / .as_float）
            f_normal = FileRecord(customer_id=cust.id, filename="a.xlsx", stored_path="oss://uploads/a.xlsx", kind="input", profile={"delivery_status": "final"})
            f_sup = FileRecord(customer_id=cust.id, filename="b.xlsx", stored_path="oss://uploads/b.xlsx", kind="output", profile={"delivery_status": "superseded"})
            f_run_in = FileRecord(customer_id=cust.id, filename="c.xlsx", stored_path="oss://uploads/c.xlsx", kind="input", profile={"run_input": True})
            f_inter = FileRecord(customer_id=cust.id, filename="d.xlsx", stored_path="oss://uploads/d.xlsx", kind="output", profile={"intermediate": True, "delivery_status": "intermediate"})
            db.add_all([f_normal, f_sup, f_run_in, f_inter])
            r_replay = Run(kind="replay", customer_id=cust.id, validation={"scope": "run"})
            r_analysis = Run(kind="analysis", customer_id=cust.id, validation={})
            db.add_all([r_replay, r_analysis])
            db.flush()

            cur_ids = set(db.scalars(select(FileRecord.id).where(file_service.current_file_condition())))
            assert f_normal.id in cur_ids and f_sup.id not in cur_ids

            pending_msgs = list(db.scalars(select(Message.id).where(
                Message.role == "assistant",
                Message.meta["execution"]["llm_usage_pending"].as_boolean() == True,  # noqa: E712
            )))
            assert msg_asst.id in pending_msgs

            running_msgs = list(db.scalars(select(Message.id).where(
                Message.role == "assistant",
                Message.meta["execution"]["status"].as_string() == "running",
            )))
            assert msg_asst.id in running_msgs

            exec_msgs = list(db.scalars(select(Message.id).where(
                Message.meta["execution_id"].as_string() == "exec_test_1",
            )))
            assert msg_asst.id in exec_msgs

            occupied = file_service.occupied_filenames(db, customer_id=cust.id)
            assert "a.xlsx" in occupied
            assert "b.xlsx" not in occupied
            assert "c.xlsx" not in occupied

            scoped_runs = set(db.scalars(select(Run.id).where(file_service.run_scoped_condition())))
            assert r_replay.id in scoped_runs and r_analysis.id not in scoped_runs

            # 3. insert_ignore 幂等插入（rowcount==1 / rowcount==0）
            r1 = insert_ignore(db, AgentExecution, dict(
                id="exec_test_1", conversation_id=conv.id, user_id=user.id,
                request_message_id=msg_user.id, assistant_message_id=msg_asst.id,
                request={}, checkpoint={}, input_fingerprint={}, expires_at=now(),
            ), index_elements=["request_message_id"])
            r2 = insert_ignore(db, AgentExecution, dict(
                id="exec_test_2", conversation_id=conv.id, user_id=user.id,
                request_message_id=msg_user.id, assistant_message_id=msg_asst.id,
                request={}, checkpoint={}, input_fingerprint={}, expires_at=now(),
            ), index_elements=["request_message_id"])
            assert r1.rowcount == 1
            assert r2.rowcount == 0

            rc1 = insert_ignore(db, AgentToolReceipt, dict(
                execution_id="exec_test_1", call_id="call_1", tool_name="sql",
                arguments_digest="a" * 64, input_digest="b" * 64, side_effect=True,
            ), index_elements=["execution_id", "call_id"])
            rc2 = insert_ignore(db, AgentToolReceipt, dict(
                execution_id="exec_test_1", call_id="call_1", tool_name="sql",
                arguments_digest="a" * 64, input_digest="b" * 64, side_effect=True,
            ), index_elements=["execution_id", "call_id"])
            assert rc1.rowcount == 1
            assert rc2.rowcount == 0

            out_ins = insert_ignore(db, AgentToolOutput, dict(
                id="tr_" + "a" * 64, conversation_id=conv.id, user_id=user.id,
                customer_id=cust.id, execution_id="exec_test_1", call_id="call_1",
                tool_name="sql", payload=big_text, digest="c" * 64, characters=len(big_text),
            ), index_elements=["id"])
            assert out_ins.rowcount == 1

            # 4. 记忆单调递增序列（删除后不复用旧 ID，显式大 ID 后继续递增）
            m1 = Memory(customer_id=cust.id, category="domain_knowledge", key="k1", value="v1")
            db.add(m1)
            db.flush()
            first_id = m1.id
            db.delete(m1)
            db.flush()
            m2 = Memory(customer_id=cust.id, category="domain_knowledge", key="k2", value="v2")
            db.add(m2)
            db.flush()
            assert m2.id > first_id

            m_high = Memory(id=first_id + 50, customer_id=cust.id, category="domain_knowledge", key="k3", value="v3")
            db.add(m_high)
            db.flush()
            m_next = Memory(customer_id=cust.id, category="domain_knowledge", key="k4", value="v4")
            db.add(m_next)
            db.flush()
            assert m_next.id == first_id + 51

            db.commit()
    finally:
        Base.metadata.drop_all(eng)
        eng.dispose()


def test_oss_hot_paths_avoid_redundant_remote_roundtrips(client, tmp_path):
    """回归：OSS 模式下查会话、列文件、启动对话快照不得触发 N× 远端 HEAD/GET 风暴。"""
    from sheetmate.db.models import Conversation, User
    from sheetmate.db.session import session_scope
    from sheetmate.engine.scripts import references as script_refs
    from sheetmate.engine.scripts import store as script_store
    from sheetmate.services.conversations import service as conv_service
    from sheetmate.services.execution import control as execution_control

    fake = _FakeS3Client()
    previous_storage = get_storage()
    oss = S3Storage(
        S3Config(
            endpoint_url="https://oss.sf-internal.local",
            bucket="sf-sheetmate",
            access_key_id="ak",
            secret_access_key="sk",
            prefix="hotpath-test",
            cache_dir=tmp_path / "oss_cache",
        ),
        client=fake,
    )
    set_storage(oss)
    script_store.invalidate_script_cache()
    try:
        cust = client.post("/api/customers", json={"name": "热路径测试客户"}).json()["customer"]
        conv_res = client.post("/api/conversations", json={"customer_id": cust["id"], "title": "测试会话"})
        assert conv_res.status_code == 200
        conv_id = conv_res.json()["conversation"]["id"]

        sample_xlsx = _xlsx_bytes([["运单号", "金额"], ["SF001", 12.5]])
        for idx in range(5):
            up = client.post(
                f"/api/conversations/{conv_id}/files",
                files={"file": (f"账单_{idx}.xlsx", sample_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            )
            assert up.status_code == 200, up.text

        saved = script_store.save_script("print('fast')\n", "热路径脚本")
        sid = saved["script_id"]
        # 模拟一条包含 30 次同一 script_id 引用的助手消息事件
        events = [{"type": "tool_call", "tool": "run_python_script", "params": {"script_id": sid}} for _ in range(30)]
        with session_scope() as db:
            conv = db.get(Conversation, conv_id)
            assert conv is not None
            conv_service.add_message(db, conv, "assistant", "完成", events=events)

        # 1. 热缓存状态：查会话详情 + 查文件列表 + 启动对话 input_snapshot 全程 0 次 OSS 网络请求
        fake.counts = {"put": 0, "head": 0, "get": 0}
        detail = client.get(f"/api/conversations/{conv_id}")
        assert detail.status_code == 200, detail.text
        assert len(detail.json()["conversation"]["files"]) == 5

        with session_scope() as db:
            conv = db.get(Conversation, conv_id)
            assert conv is not None
            snap = execution_control.input_snapshot(db, conv)
            assert len(snap["files"]) == 5

        assert fake.counts == {"put": 0, "head": 0, "get": 0}, f"unexpected OSS traffic on hot read: {fake.counts}"

        # 2. 冷启动状态（清空脚本缓存）：30 次重复 script_id 引用也仅需 1 次 GET(.json)，之后归零
        script_store.invalidate_script_cache()
        fake.counts = {"put": 0, "head": 0, "get": 0}
        script_refs.bind_script_references(events, conversation_id=conv_id)
        assert fake.counts == {"put": 0, "head": 0, "get": 1}, f"expected single metadata GET on cold bind: {fake.counts}"

        fake.counts = {"put": 0, "head": 0, "get": 0}
        script_refs.bind_script_references(events, conversation_id=conv_id)
        assert fake.counts == {"put": 0, "head": 0, "get": 0}
    finally:
        script_store.invalidate_script_cache()
        set_storage(previous_storage)

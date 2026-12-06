"""Milvus 真组件集成测试：collection 建表 / 版本守卫 / 检索 / 软删。

默认跳过，设置 ``P1_MILVUS_URI`` 且实例可达时才跑：

    P1_MILVUS_URI="http://127.0.0.1:19530" pytest tests/test_milvus_backend.py -q
"""
from __future__ import annotations

import os
import uuid

import pytest
from app.adapters.knowledge import MilvusKnowledge, sync_knowledge
from app.domain.db import Database


@pytest.fixture()
def milvus() -> MilvusKnowledge:
    uri = os.getenv("P1_MILVUS_URI", "http://127.0.0.1:19530")
    collection = f"visittong_knowledge_test_{uuid.uuid4().hex[:8]}"
    try:
        adapter = MilvusKnowledge(uri, 256, collection=collection)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Milvus 不可用：{exc}")
    if adapter.client is None:
        pytest.skip(f"Milvus 不可用：{adapter.backend_reason}")
    adapter.client.drop_collection(collection)  # 清理可能残留的同名 collection
    adapter._ensure_collection()  # noqa: SLF001 - 测试直接建
    yield adapter
    adapter.client.drop_collection(collection)


def test_milvus_upsert_search_and_version_guard(milvus: MilvusKnowledge) -> None:
    assert milvus.upsert(
        doc_id="customer:c_byte", kind="customer", ref_id="c_byte",
        title="字节跳动", text="字节跳动 互联网 北京", version=1, force=True,
    )
    assert milvus.upsert(
        doc_id="store:st_byte_zgc", kind="store", ref_id="st_byte_zgc",
        title="中关村店", text="北京市海淀区中关村大街 1 号", version=1, force=True,
    )
    assert milvus.count() == 2

    hits = milvus.search("字节跳动", top_k=3)
    assert hits and hits[0]["doc_id"] == "customer:c_byte"
    assert hits[0]["retriever"] == "milvus"
    assert 0.0 <= hits[0]["score"] <= 1.0001

    # 版本守卫：旧版本不能覆盖新版本
    assert not milvus.upsert(
        doc_id="customer:c_byte", kind="customer", title="旧版本", text="x", version=1,
    )
    assert milvus.version_of("customer:c_byte") == 1
    assert milvus.upsert(
        doc_id="customer:c_byte", kind="customer", title="字节跳动 v2", text="y", version=2,
    )
    assert milvus.version_of("customer:c_byte") == 2

    # 软删：不物理删，count 排除、检索也排除
    assert milvus.soft_delete(doc_id="store:st_byte_zgc", version=2)
    assert milvus.count() == 1
    assert milvus.count(include_deleted=True) == 2
    assert all(h["doc_id"] != "store:st_byte_zgc" for h in milvus.search("中关村", top_k=5))


def test_milvus_sync_knowledge_from_db(milvus: MilvusKnowledge, tmp_path) -> None:
    db = Database(str(tmp_path / "sync.db"))
    db.init()
    db.seed_demo()

    result = sync_knowledge(db, milvus)
    assert result["customers"] == 4 and result["stores"] == 5
    assert milvus.count() == 9

    hits = milvus.search("字节跳动", kind="customer", top_k=3)
    assert hits and hits[0]["ref_id"] == "c_byte"

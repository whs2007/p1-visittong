"""embedding 后端选择与语义融合的单元测试（不依赖真模型，CI 无模型也能跑）。

覆盖的是这次改动最容易被悄悄破坏的四件事：
1. `demo` 零依赖路径不能被模型拖下水；
2. 维度变了不能静默算错的余弦；
3. hash 后端不许冒充语义；
4. 语义兜底只救「字面完全对不上」的那一条。

真模型的数值证据在 scripts/semantic_probe.py / semantic_sweep.py 的结果文件里，
不放测试——模型输出的数值不应成为 CI 的硬断言。
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest
from app.adapters import embedding as emb_mod
from app.adapters.embedding import HashEmbedder, get_embedder, hash_embed, pick_backend, reset_embedder
from app.adapters.knowledge import LocalKnowledge, cosine_safe
from app.domain.db import Database


class FakeSemantic:
    """可控的语义后端：文本里带关键词就给高分，专门用来验证融合逻辑。"""

    name = "fake-semantic"
    semantic = True
    dim = 4

    # 关键词 → 向量。dim=4 便于手算，值本身不重要，重要的是「同族近、异族远」。
    _VECTORS = {
        "people": [1.0, 0.0, 0.0, 0.0],
        "person": [0.98, 0.2, 0.0, 0.0],
        "car": [0.0, 1.0, 0.0, 0.0],
        "auto": [0.2, 0.98, 0.0, 0.0],
        "noise": [0.5, 0.5, 0.5, 0.5],
    }

    def _vec(self, text: str) -> list[float]:
        low = text.lower()
        for key, vec in self._VECTORS.items():
            if key in low:
                return vec
        return [0.0, 0.0, 0.0, 1.0]

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vec(text)

    def info(self) -> dict:
        return {"backend": "fake", "semantic": True, "dim": self.dim}


@pytest.fixture()
def db() -> Database:
    workdir = Path(tempfile.mkdtemp(prefix="emb_test_"))
    database = Database(str(workdir / "knowledge.db"))
    database.init()
    yield database


# --------------------------------------------------------------------------- #
# 后端选择
# --------------------------------------------------------------------------- #
def test_hash_backend_is_zero_dependency() -> None:
    """显式 hash 永远不碰 onnxruntime，这是 demo 档的底线。"""
    assert pick_backend("hash")[0] == "hash"
    embedder = get_embedder("hash")
    assert embedder.dim == 256
    assert embedder.info()["semantic"] is False
    vec = embedder.embed(["拜访华润万家"])[0]
    assert len(vec) == 256
    # 同一文本必须完全可复现（哈希后端的核心承诺，A/B 基线靠它）
    assert vec == hash_embed("拜访华润万家")


def test_local_backend_fails_loud_when_model_missing(tmp_path: Path) -> None:
    """配 local 却没有模型，必须报错而不是悄悄退回 hash。"""
    with pytest.raises(RuntimeError, match="模型未就绪"):
        pick_backend("local", tmp_path / "no-such-model")


def test_auto_falls_back_to_hash_without_model(tmp_path: Path) -> None:
    kind, reason = pick_backend("auto", tmp_path / "no-such-model")
    assert kind == "hash"
    assert "未就绪" in reason


def test_unknown_backend_is_rejected() -> None:
    with pytest.raises(ValueError, match="未知 embedding_backend"):
        pick_backend("openai")


# --------------------------------------------------------------------------- #
# 维度守卫
# --------------------------------------------------------------------------- #
def test_cosine_rejects_dimension_mismatch() -> None:
    assert cosine_safe([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_safe([1.0, 0.0], [1.0, 0.0, 0.0]) is None


def test_stale_vectors_are_skipped_not_scored(db: Database) -> None:
    """切换模型后，旧档留下的 256 维行不能被 zip 截断后算出「看起来正常」的分数。"""
    adapter = LocalKnowledge(db, embedder=FakeSemantic(), mode="vector")
    adapter.upsert(doc_id="customer:c1", kind="customer", ref_id="c1",
                   title="people 公司", text="people 公司", force=True)
    # 手工塞一条维度不符的旧行（模拟 hash 档遗留在同一张表）
    db._exec(  # noqa: SLF001
        "UPDATE knowledge_docs SET vector=? WHERE doc_id=?",
        (json.dumps([0.1] * 256), "customer:c1"),
    )

    assert adapter.search("people", kind="customer", top_k=3, min_score=0.0) == []
    assert adapter.last_skipped_dim == 1


# --------------------------------------------------------------------------- #
# 语义融合
# --------------------------------------------------------------------------- #
def test_hash_backend_cannot_pose_as_semantic(db: Database) -> None:
    """hash 后端的余弦是字面近似，不许被当成语义后端启用 hybrid_semantic。"""
    adapter = LocalKnowledge(db, embedder=HashEmbedder(), mode="hybrid_semantic")
    assert adapter.mode == "hybrid"
    assert "需要语义后端" in adapter.mode_reason


def test_semantic_rescue_only_saves_a_clear_winner(db: Database) -> None:
    fake = FakeSemantic()
    adapter = LocalKnowledge(db, embedder=fake, mode="hybrid_semantic",
                             semantic_min_cos=0.5, semantic_margin=0.1)
    adapter.upsert(doc_id="customer:people", kind="customer", ref_id="people",
                   title="people 科技", text="people 科技", force=True)
    adapter.upsert(doc_id="customer:car", kind="customer", ref_id="car",
                   title="car 汽车", text="car 汽车", force=True)

    # 「person」与「people」字面不同族，字面分为 0，靠语义救回
    hits = adapter.search("person", kind="customer", top_k=3, min_score=0.38)
    assert hits and hits[0]["ref_id"] == "people"
    assert hits[0]["rescued"] is True
    assert hits[0]["retriever"] == "semantic_rescue"


def test_rescue_is_off_when_no_clear_margin(db: Database) -> None:
    """底噪整体偏高但没有明确赢家时，不许硬塞一条进结果。

    构造：两条文档语义完全并列（都是 noise 向量），查询与两者距离相同，
    margin=0 < 阈值 → 谁都不该被「语义兜底」抬进结果。
    """
    fake = FakeSemantic()
    adapter = LocalKnowledge(db, embedder=fake, mode="hybrid_semantic",
                             semantic_min_cos=0.5, semantic_margin=0.1)
    adapter.upsert(doc_id="customer:n1", kind="customer", ref_id="n1",
                   title="noise 甲", text="noise 甲", force=True)
    adapter.upsert(doc_id="customer:n2", kind="customer", ref_id="n2",
                   title="noise 乙", text="noise 乙", force=True)

    # 「zzz」在假后端里落到第四个基向量，与 noise 族余弦相同且并列，无赢家
    assert adapter.search("zzz", kind="customer", top_k=3, min_score=0.38) == []
    assert adapter.last_rescued is None


def test_semantic_fusion_none_keeps_base_order(db: Database) -> None:
    """默认 none：语义分不参与排序，只做兜底。删掉这条断言就等于把负收益改回默认。"""
    adapter = LocalKnowledge(db, embedder=FakeSemantic(), mode="hybrid_semantic")
    assert adapter.semantic_fusion == "none"
    adapter.upsert(doc_id="customer:a", kind="customer", ref_id="a",
                   title="people 公司", text="people 公司", force=True)
    adapter.upsert(doc_id="customer:b", kind="customer", ref_id="b",
                   title="people 集团", text="people 集团", force=True)
    hits = adapter.search("people 公司", kind="customer", top_k=2, min_score=0.0)
    assert [h["score"] for h in hits] == sorted((h["score"] for h in hits), reverse=True)


def test_reset_embedder_clears_cache(monkeypatch, tmp_path: Path) -> None:
    reset_embedder()
    before = get_embedder("hash")
    assert get_embedder("hash") is before
    reset_embedder()
    assert get_embedder("hash") is not before
    assert emb_mod.DEFAULT_LOCAL_DIR.name.startswith("bge-")

"""语义能力边界实测：同一批查询，hash 档 vs 本地 bge 档，逐条看 top3。

要回答的问题不是「换模型有没有提升」，而是**提升在哪类查询上、哪类救不了**。
这决定了这项能力能怎么表述：
    - 同义改写（「航拍飞行器」→ 大疆）     → embedding 的主场，能写「语义召回」
    - 实体别名 / 错别字（「伟来汽车」→ 蔚来）→ 靠编辑距离/拼音，不是 embedding
    - 世界知识（「抖音的母公司」→ 字节跳动）→ 靠 LLM 或知识图谱，小模型必然做不到

把三类分开量，才不会拿「semantic 4 条里对 1 条」这种数字去论证模型好坏。

用法：
    python backend/scripts/semantic_probe.py
"""
from __future__ import annotations

import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.adapters.embedding import get_embedder  # noqa: E402
from app.adapters.knowledge import LocalKnowledge  # noqa: E402
from app.domain.db import Database  # noqa: E402

CORPUS = ROOT / "backend/evals/retrieval_corpus.jsonl"
OUT_DIR = ROOT / "backend/.probe-evidence"
TOP_K = 3

# 三组用例，各自证明一件事。expect 是语料里真实存在的 ref_id。
CASES = [
    # A. 同义改写：查询里不出现公司名/别名，行业词也被换掉 → 只有语义能连上
    {"q": "航拍飞行器制造商", "kind": "customer", "expect": "c_017", "cls": "同义改写"},
    {"q": "视频监控设备供应商", "kind": "customer", "expect": "c_021", "cls": "同义改写"},
    {"q": "云计算服务提供商", "kind": "customer", "expect": "c_003", "cls": "同义改写"},
    {"q": "网约车出行平台", "kind": "customer", "expect": "c_016", "cls": "同义改写"},
    {"q": "人脸识别技术公司", "kind": "customer", "expect": "c_018", "cls": "同义改写"},
    {"q": "在线旅游预订平台", "kind": "customer", "expect": "c_015", "cls": "同义改写"},
    {"q": "企业管理软件厂商", "kind": "customer", "expect": "c_023", "cls": "同义改写"},
    # B. 别名/错别字：字面差一个字，语义向量也未必稳
    {"q": "伟来汽车", "kind": "customer", "expect": "c_010", "cls": "别名错字"},
    {"q": "海康威视科技", "kind": "customer", "expect": "c_021", "cls": "别名错字"},
    {"q": "大彊创新", "kind": "customer", "expect": "c_017", "cls": "别名错字"},
    # C. 世界知识：需要「极米做投影仪」这类外部事实，小模型结构上做不到
    {"q": "成都那家做投影仪的", "kind": "customer", "expect": "c_029", "cls": "世界知识"},
    {"q": "做扫地机器人的公司", "kind": "customer", "expect": "c_030", "cls": "世界知识"},
    {"q": "抖音的母公司", "kind": "customer", "expect": "c_001", "cls": "世界知识"},
]


def build(embedder, mode: str) -> LocalKnowledge:
    workdir = Path(tempfile.mkdtemp(prefix="semantic_probe_"))
    db = Database(str(workdir / "knowledge.db"))
    db.init()
    adapter = LocalKnowledge(db, mode=mode, embedder=embedder)
    for line in CORPUS.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        doc = json.loads(line)
        adapter.upsert(
            doc_id=doc["doc_id"], kind=doc["kind"], ref_id=doc["ref_id"],
            title=doc["title"], text=doc["text"], force=True,
        )
    return adapter


def probe(adapter: LocalKnowledge, label: str) -> list[dict]:
    rows = []
    for case in CASES:
        t0 = time.perf_counter()
        hits = adapter.search(case["q"], kind=case["kind"], top_k=TOP_K, min_score=0.30)
        ms = (time.perf_counter() - t0) * 1000
        ids = [h["ref_id"] for h in hits]
        rows.append({
            "q": case["q"], "cls": case["cls"], "expect": case["expect"],
            "top1": ids[0] if ids else None,
            "top3": ids,
            "hit1": bool(ids and ids[0] == case["expect"]),
            "hit3": case["expect"] in ids,
            "top_semantic": hits[0].get("semantic") if hits else None,
            "latency_ms": round(ms, 2),
            "engine": label,
        })
    return rows


def summarize(rows: list[dict]) -> dict:
    out = {}
    for cls in ("同义改写", "别名错字", "世界知识"):
        subset = [r for r in rows if r["cls"] == cls]
        out[cls] = {
            "n": len(subset),
            "hit1": f"{sum(1 for r in subset if r['hit1'])}/{len(subset)}",
            "hit3": f"{sum(1 for r in subset if r['hit3'])}/{len(subset)}",
            "hit1_rate": round(sum(1 for r in subset if r["hit1"]) / len(subset), 4),
        }
    out["latency_p50_ms"] = round(statistics.median(r["latency_ms"] for r in rows), 2)
    return out


def main() -> int:
    hash_emb = get_embedder("hash")
    local_emb = get_embedder("local")

    hash_rows = probe(build(hash_emb, "hybrid"), "hash")
    local_rows = probe(build(local_emb, "hybrid_semantic"), "bge")

    print(f"\n{'类别':<10}{'查询':<22}{'hash top1':<10}{'bge top1':<10}{'期望'}")
    print("-" * 66)
    for h, b in zip(hash_rows, local_rows, strict=True):
        mark = "✓" if b["hit1"] else ("~" if b["hit3"] else "✗")
        print(f"{h['cls']:<10}{h['q']:<22}{str(h['top1']):<10}{str(b['top1']):<10}{b['expect']} {mark}")

    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "corpus_docs": 60,
        "embedding": {"hash_dim": hash_emb.dim, "local_dim": local_emb.dim,
                      "local_model": getattr(local_emb, "name", "")},
        "hash": {"summary": summarize(hash_rows), "rows": hash_rows},
        "bge": {"summary": summarize(local_rows), "rows": local_rows},
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / f"embedding-boundary-{time.strftime('%Y%m%d_%H%M%S')}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n汇总（hit@1）：")
    for cls in ("同义改写", "别名错字", "世界知识"):
        h, b = report["hash"]["summary"][cls], report["bge"]["summary"][cls]
        print(f"  {cls:<8} hash {h['hit1']:<6} -> bge {b['hit1']:<6}  (hit@3: {h['hit3']} -> {b['hit3']})")
    print(f"\nP50 延迟：hash {report['hash']['summary']['latency_p50_ms']}ms / "
          f"bge {report['bge']['summary']['latency_p50_ms']}ms")
    print(f"-> {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

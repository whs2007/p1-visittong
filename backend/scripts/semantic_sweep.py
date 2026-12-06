"""语义融合参数扫描：在标注集上给 `semantic_weight` / `semantic_rescue` 选值。

为什么非要扫，而不是给个「经验值 0.3」：
    `docs/10` 里已经吃过一次亏——写「换个更好的模型就行」，结果没有数字支撑，
    面试追问「提升多少、代价多少」就哑了。这里把每个组合的 Recall@1 / 负例误召回
    / 延迟都打出来，选哪一组是**看表决定的**，写进简历也带得出证据。

口径：
    - 正例看 Recall@1（用户只看到第一条），辅助看 Recall@3 / MRR；
    - 负例看「auto_bind_rate」，即恰好命中一条（调用方会直接绑定），这才是真风险；
    - 延迟取 P50，含 embedding 推理。

用法：
    python backend/scripts/semantic_sweep.py                 # 默认两档规模
    python backend/scripts/semantic_sweep.py --scales 0 1140
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "backend" / "scripts"))

from app.adapters.embedding import get_embedder, pick_backend  # noqa: E402
from app.adapters.knowledge import LocalKnowledge  # noqa: E402
from app.domain.db import Database  # noqa: E402
from retrieval_eval import (  # noqa: E402
    AUTOBIND_COVERAGE,
    MIN_SCORE,
    TOP_K,
    distractors,
    load_cases,
    load_corpus,
)

OUT_DIR = ROOT / "backend" / "docs" / "evidence"

WEIGHTS = (0.20, 0.30, 0.35, 0.45, 0.60)
FUSIONS = ("none", "rrf", "weighted")
MIN_COS = (0.28, 0.35, 0.45)
MARGINS = (0.01, 0.02, 0.04)
SEMANTIC_FLOOR = 0.30


def build(extra: int, embedder) -> LocalKnowledge:
    workdir = Path(tempfile.mkdtemp(prefix="semantic_sweep_"))
    db = Database(str(workdir / "knowledge.db"))
    db.init()
    adapter = LocalKnowledge(db, mode="hybrid_semantic", embedder=embedder)
    started = time.perf_counter()
    docs = load_corpus() + distractors(extra)
    for doc in docs:
        adapter.upsert(
            doc_id=doc["doc_id"], kind=doc["kind"], ref_id=doc["ref_id"],
            title=doc["title"], text=doc["text"], force=True,
        )
    adapter.build_seconds = round(time.perf_counter() - started, 2)
    adapter.doc_count = len(docs)
    return adapter


def evaluate(adapter: LocalKnowledge, cases: list[dict]) -> dict:
    rows = []
    for case in cases:
        t0 = time.perf_counter()
        hits = adapter.search(case["query"], kind=case["kind"], top_k=TOP_K, min_score=MIN_SCORE)
        latency = (time.perf_counter() - t0) * 1000
        top1 = hits[0]["ref_id"] if hits else None
        ids = [h["ref_id"] for h in hits]
        cov = hits[0].get("coverage", 0.0) if hits else 0.0
        if case["expect"] is None:
            ok = not hits
            in3 = ok
        else:
            ok = top1 == case["expect"]
            in3 = case["expect"] in ids
        rows.append({
            "category": case["category"], "expect": case["expect"], "top1": top1,
            "hits": ids, "pass": ok, "hit_at_3": in3, "latency": latency,
            "auto_bind": bool(case["expect"] is None and len(ids) == 1 and cov >= AUTOBIND_COVERAGE),
        })

    pos = [r for r in rows if r["expect"] is not None]
    neg = [r for r in rows if r["expect"] is None]
    mrr = sum(1.0 / (r["hits"].index(r["expect"]) + 1) for r in pos if r["expect"] in r["hits"]) / len(pos)
    by_cat: dict[str, list[int]] = {}
    for r in rows:
        bucket = by_cat.setdefault(r["category"], [0, 0])
        bucket[0] += 1
        bucket[1] += 1 if r["pass"] else 0
    return {
        "recall_at_1": round(sum(1 for r in pos if r["pass"]) / len(pos), 4),
        "recall_at_3": round(sum(1 for r in pos if r["hit_at_3"]) / len(pos), 4),
        "mrr": round(mrr, 4),
        "neg_fp_rate": round(sum(1 for r in neg if r["hits"]) / len(neg), 4),
        "neg_autobind_rate": round(sum(1 for r in neg if r["auto_bind"]) / len(neg), 4),
        "latency_p50_ms": round(statistics.median(r["latency"] for r in rows), 2),
        "semantic_pass": f"{by_cat.get('semantic', [0, 0])[1]}/{by_cat.get('semantic', [0, 0])[0]}",
        "by_category": {k: f"{v[1]}/{v[0]}" for k, v in sorted(by_cat.items())},
        "_rows": rows,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scales", nargs="+", type=int, default=[0, 1080],
                    help="0 = 标注语料；N = 再叠 N 家干扰客户（每客户 2 篇）")
    ap.add_argument("--weights", nargs="*", type=float, default=list(WEIGHTS))
    ap.add_argument("--min-cos", nargs="*", type=float, default=list(MIN_COS))
    ap.add_argument("--margins", nargs="*", type=float, default=list(MARGINS))
    ap.add_argument("--fusions", nargs="*", default=list(FUSIONS))
    args = ap.parse_args(argv)

    kind, reason = pick_backend("auto")
    if kind != "local":
        print(f"本地模型未就绪：{reason}", file=sys.stderr)
        return 2
    embedder = get_embedder(kind)
    print(f"embedding={kind} dim={embedder.dim} ({reason})\n", file=sys.stderr)

    cases = load_cases()
    report: dict = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "embedding": {"backend": kind, "dim": embedder.dim, "reason": reason,
                      "model": getattr(embedder, "name", "")},
        "thresholds": {"min_score": MIN_SCORE, "top_k": TOP_K, "floor": SEMANTIC_FLOOR},
        "n_cases": len(cases),
        "scales": {},
    }

    for scale in args.scales:
        label = f"{60 + scale * 2} 篇"
        adapter = build(scale, embedder)
        print(f"== 语料 {label}（{adapter.doc_count} 篇，灌库 {adapter.build_seconds}s）", file=sys.stderr)

        # 对照组：同一份向量、关掉语义融合，等价于「只换 embedding 不换打分」。
        adapter.semantic_weight, adapter.semantic_min_cos = 0.0, 2.0
        baseline = evaluate(adapter, cases)
        print(f"   hybrid(hash 打分, 真向量) R@1={baseline['recall_at_1']:.4f} "
              f"人负例误召回={baseline['neg_fp_rate']:.3f}", file=sys.stderr)

        grid = []
        for fusion in args.fusions:
            if fusion in ("none", "rrf"):
                # RRF 不看权重，weight 维度对它是冗余的，只跑一次
                combos = [(0.0, mc, mg) for mc in args.min_cos for mg in args.margins]
            else:
                # 加权模式关掉语义兜底（min_cos=2.0），只对比「融合方式」本身的差别
                combos = [(w, 2.0, mg) for w in args.weights for mg in (0.02,)]
            for weight, min_cos, margin in combos:
                adapter.semantic_fusion = fusion
                adapter.semantic_weight, adapter.semantic_min_cos, adapter.semantic_margin = weight, min_cos, margin
                m = evaluate(adapter, cases)
                grid.append({"fusion": fusion, "weight": weight, "min_cos": min_cos,
                             "margin": margin, **{k: v for k, v in m.items() if k != "_rows"}})
                print(f"   {fusion:<9} w={weight:<5} min_cos={min_cos:<5} margin={margin:<5} "
                      f"R@1={m['recall_at_1']:.4f} R@3={m['recall_at_3']:.4f} "
                      f"负例FP={m['neg_fp_rate']:.3f} 自动绑定={m['neg_autobind_rate']:.3f} "
                      f"semantic={m['semantic_pass']} P50={m['latency_p50_ms']}ms", file=sys.stderr)

        best = max(grid, key=lambda r: (r["recall_at_1"], -r["neg_autobind_rate"], -r["neg_fp_rate"], -r["latency_p50_ms"]))
        report["scales"][label] = {
            "docs": adapter.doc_count, "build_seconds": adapter.build_seconds,
            "baseline_no_semantic": {k: v for k, v in baseline.items() if k != "_rows"},
            "grid": grid, "best": best,
        }
        print(f"   -> 最优 {best['fusion']} w={best['weight']} min_cos={best['min_cos']} "
              f"margin={best['margin']} R@1={best['recall_at_1']:.4f} "
              f"负例FP={best['neg_fp_rate']:.3f} 自动绑定={best['neg_autobind_rate']:.3f}\n", file=sys.stderr)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / f"semantic-sweep-{time.strftime('%Y%m%d_%H%M%S')}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"-> {path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

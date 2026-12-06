"""知识检索适配器：本地索引（零依赖友好）+ Milvus 向量库。

对齐模板链路：Hive 全量/增量 → Kafka → consumer 异步 embedding → 向量库；
个人项目用「可插拔 Embedder + SQLite 混合打分 / Milvus ANN」实现本地等价物。

embedding 走 `app.adapters.embedding` 的工厂：
- `hash` 档：确定性 n-gram 哈希，零依赖，语义能力仅字面级；
- `local` 档：bge-small-zh-v1.5（ONNX），真语义召回，CPU 单条 3ms。
两档共用本文件的读写逻辑，只换 `Embedder`——所以 A/B 只差模型这一项。
"""
from __future__ import annotations

import json
import math
import re
from collections import Counter
from typing import Any

from app.adapters.embedding import Embedder, cosine, get_embedder, hash_embed, pick_backend
from app.domain.db import Database

# 兼容旧调用点与测试：`embed()` 语义没变（哈希向量），只是实现搬去了 embedding 模块。
embed = hash_embed


# 检索用的切词：CJK 走二元组（不依赖分词器），ASCII/数字走词。
_ASCII_WORD = re.compile(r"[a-z0-9]+")
_PUNCT = re.compile(r'[\s。，、；：？！…—～·“”‘’（）()\[\]{}<>《》"\'!@#$%^&*_+=|\\/,.;:?~`-]+')

BM25_K1 = 1.2
BM25_B = 0.75
# 融合权重：IDF 覆盖度为主（可解释、可阈值化），BM25 相对分做细分排序。
# 试过乘性融合（score = coverage × (0.85 + 0.15·rel)），负例确实被挡住，
# 但长句自然语言查询（虚词二元组把 coverage 摊薄）也被一起挡住，
# 净效果是拿 3 条真召回换 1 条误召回——不划算，退回加性并把这个实验留在注释里。
HYBRID_COVERAGE_WEIGHT = 0.75
HYBRID_BM25_WEIGHT = 0.25
# 覆盖率下限只在脚本里做敏感性分析用（见 scripts/retrieval_eval.py 的注释），
# 线上不以它做硬门槛：理由见 _search_hybrid 里的取舍说明。
MIN_COVERAGE_SHORT = 0.30


def _tokens(text: str) -> list[str]:
    """二元组（跨 ASCII/中文边界也算）+ ASCII 词 + 短串整体。

    两个刻意的选择：

    1. **二元组在整串上切，而不是只切汉字部分**。`B站` 的边界二元组 `b站` 只有
       这样才切得出来；只在汉字上切，查询里的 `b站` 永远对不上文档里的 `b站`，
       覆盖率被腰斩（实测 0.36 vs 1.0），这就是 v0.8 哈希向量召不回 `B站` 的根因。
    2. **≤8 字的整串额外当一个 token**。实体名普遍很短，给精确命中一条直达通道，
       同时也让「杭州做安防的公司」这类整串查询有机会整体命中。
    """
    norm = _PUNCT.sub("", (text or "").lower())
    if not norm:
        return [""]
    tokens: list[str] = list(_ASCII_WORD.findall(norm))
    if len(norm) == 1:
        tokens.append(norm)
    tokens.extend(norm[i : i + 2] for i in range(len(norm) - 1))
    if len(norm) <= 8:
        tokens.append(norm)
    return tokens or [""]


def cosine_safe(a: list[float], b: list[float]) -> float | None:
    """维度一致才算余弦；不一致返回 None（而不是 zip 截断后静默给个错分数）。

    场景：hash 档灌了 256 维历史数据，切到 local 档（512 维）后旧行还在库里。
    直接 `cosine` 只会比较前 256 项，分数看着正常、其实是错的。
    """
    if len(a) != len(b):
        return None
    return cosine(a, b)



def hybrid_scores(
    query: str, docs: list[dict[str, Any]], tokenizer=None,
) -> dict[str, tuple[float, float]]:
    """混合打分：IDF 加权覆盖度 + BM25 相对分。返回 {doc_id: (score, coverage)}。

    为什么不用纯向量余弦（v0.8 的做法）：n-gram 哈希向量有两处结构性缺陷——
    ① 长度稀释：短查询对长文档（带地址的门店）的余弦被文档长度摊薄，
       明明命中「望京店」却低于阈值召不回；
    ② 哈希碰撞：256 维里放几千个二元组，`北京`/`朝阳` 这类高频片段互相撞，
       会把不相干的门店顶上来（假召回）。
    IDF 让高频片段降权（`便利` 在 80 家店里出现就没有区分度），
    BM25 的 tf 饱和 + 文档长度归一化，正好对症这两条。

    `coverage` 是「查询信息量被覆盖的比例」（把每个查询词的 IDF 当权重），
    取值 [0,1]，可以直接当阈值用——这是它相对余弦最实用的地方。
    """
    q_tokens = list(dict.fromkeys(_tokens(query)))
    if not q_tokens or not docs:
        return {}

    per_doc = []
    for doc in docs:
        tokens = tokenizer(doc) if tokenizer else _tokens(f"{doc.get('title') or ''} {doc.get('text') or ''}")
        per_doc.append((doc.get("doc_id"), tokens, Counter(tokens)))
    lengths = [len(tokens) for _, tokens, _ in per_doc] or [1]
    avgdl = sum(lengths) / len(lengths) or 1.0

    df = Counter()
    for _, tokens, _ in per_doc:
        df.update(set(tokens))
    total = len(per_doc)
    # 未在语料出现过的查询词 IDF 取最大档：它对所有文档一样，
    # 只起到「拉低覆盖率」的作用——这正是负例查询该有的行为。
    idf = {
        token: math.log(1 + (total - df.get(token, 0) + 0.5) / (df.get(token, 0) + 0.5))
        for token in q_tokens
    }
    total_idf = sum(idf.values()) or 1.0

    raw: list[tuple[str, float, float]] = []
    for doc_id, tokens, tf in per_doc:
        coverage = 0.0
        bm25 = 0.0
        for token in q_tokens:
            freq = tf.get(token, 0)
            if not freq:
                continue
            coverage += idf[token]
            norm = BM25_B * (len(tokens) / avgdl) if tokens else 0.0
            bm25 += idf[token] * freq * (BM25_K1 + 1) / (freq + BM25_K1 * (1 - BM25_B + norm))
        if not coverage:
            continue
        raw.append((doc_id, coverage / total_idf, bm25))

    best = max((item[2] for item in raw), default=0.0) or 1.0
    return {
        doc_id: (
            round(HYBRID_COVERAGE_WEIGHT * coverage + HYBRID_BM25_WEIGHT * (bm25 / best), 4),
            round(coverage, 4),
        )
        for doc_id, coverage, bm25 in raw
    }


class LocalKnowledge:
    backend = "local"
    backend_reason = ""

    def __init__(
        self, db: Database, dim: int | None = None, mode: str = "hybrid",
        embedder: Embedder | None = None, *,
        semantic_weight: float = 0.35, semantic_floor: float = 0.30,
        semantic_min_cos: float = 0.45, semantic_margin: float = 0.04,
        semantic_fusion: str = "none",
    ) -> None:
        self.db = db
        # embedding 后端可注入：默认零依赖哈希，local 档由 build_knowledge 换成真模型。
        # 维度以 embedder 为准——传进来的 dim 只是旧调用点的兼容参数，两者冲突时模型赢，
        # 否则「模型出 512 维、索引用 256」会写进一堆长度不对的向量。
        self.embedder: Embedder = embedder or get_embedder("hash")
        self.dim = int(self.embedder.dim or dim or 256)
        # vector = v0.8 行为（n-gram 余弦），hybrid = IDF 覆盖度 + BM25 融合。
        # hybrid_semantic = hybrid 打底 + 真模型余弦补强，只在语义后端下有意义。
        wanted = (mode or "hybrid").strip().lower()
        if wanted == "hybrid_semantic" and not getattr(self.embedder, "semantic", False):
            # 不许静默用哈希冒充语义：那样数字看着没变，却会被写成「换模型没收益」。
            self.mode_reason = "hybrid_semantic 需要语义后端，当前是 hash，已回落 hybrid"
            wanted = "hybrid"
        else:
            self.mode_reason = ""
        # 两种都保留，是为了能拿标注集做 A/B（scripts/retrieval_eval.py），
        # 而不是「换了算法，然后声称更好」。
        self.mode = wanted if wanted in ("vector", "hybrid", "hybrid_semantic") else "hybrid"
        self.semantic_weight = max(0.0, min(1.0, float(semantic_weight)))
        self.semantic_floor = max(0.0, min(0.95, float(semantic_floor)))
        # 语义兜底的两个条件（只有字面完全对不上时才用得上）：
        # - 绝对下限：低于它连「勉强相关」都算不上；
        # - margin：必须明显领先第二名，避免整批底噪里随便挑一个。
        self.semantic_min_cos = max(0.0, min(1.0, float(semantic_min_cos)))
        self.semantic_margin = max(0.0, min(0.5, float(semantic_margin)))
        # none = 只做语义兜底、不重排（默认，实测最优）；
        # rrf = 按名次重排；weighted = 线性加权。后两者在标注集上是负收益或零收益，
        # 保留是为了能复现这个结论（scripts/semantic_sweep.py 出表）。
        self.semantic_fusion = semantic_fusion if semantic_fusion in ("none", "rrf", "weighted") else "none"
        self.last_rescued: str | None = None
        self.last_skipped_dim = 0
        # 语义档的候选向量矩阵缓存：(doc_id 列表, 归一化矩阵) + 失效签名
        self._vec_cache: tuple[list[str], Any] = ([], None)
        self._vec_cache_signature: tuple | None = None
        self._vec_cache_skipped = False
        # 同一份语料会被多条查询反复扫，切词结果缓存起来：600 篇语料 × 100 条查询，
        # 不缓存等于把同一个 Counter 算 6 万次（实测这层缓存把 A/B 脚本从 40s 压到 3s）。
        self._token_cache: dict[str, tuple[str, list[str]]] = {}

    def upsert(
        self, *, doc_id: str, kind: str, ref_id: str, title: str, text: str,
        version: int = 0, force: bool = False,
    ) -> bool:
        """幂等写入。返回是否真的改了行。

        **版本守卫写在 SQL 里**，而不是「先查版本再决定写不写」：
        两个 consumer 并发时，先查后写都通过 → 旧事件覆盖新事件（乱序写入）。
        `ON CONFLICT ... DO UPDATE ... WHERE excluded.source_version > 当前版本`
        把「比较」和「写入」压进同一条语句，SQLite 的写锁保证它原子。
        """
        vector = json.dumps(self.embedder.embed([title + " " + text])[0])
        from app.utils import now_iso

        if self.db.dialect == "mysql":
            # MySQL 的 ON DUPLICATE KEY UPDATE 不支持 WHERE 版本守卫，改成「先读版本、再写」。
            # 竞态窗口很小但存在（并发两个 worker 写同一 doc 的相邻版本）；本机档可接受，
            # 生产档应把这条写包进 `SELECT ... FOR UPDATE` 事务，这一点在文档里写明。
            if not force:
                current = self.db._fetchone(
                    "SELECT source_version FROM knowledge_docs WHERE doc_id=?", (doc_id,)
                )
                if current is not None and int(current["source_version"] or 0) >= int(version or 0):
                    return False
            guard = ""
        else:
            guard = "" if force else (
                " WHERE excluded.source_version > knowledge_docs.source_version"
            )
        # `deleted_at=NULL`：一条「删除」之后又来了新版本，等于数据复活。
        # 不同步清空它，后续 search 会永远看不到这条正确的数据。
        affected = self.db._exec(  # noqa: SLF001
            "INSERT INTO knowledge_docs (doc_id,kind,ref_id,title,text,vector,source_version,deleted_at,updated_at)"
            " VALUES (?,?,?,?,?,?,?,NULL,?)"
            " ON CONFLICT(doc_id) DO UPDATE SET kind=excluded.kind, ref_id=excluded.ref_id,"
            " title=excluded.title, text=excluded.text, vector=excluded.vector,"
            " source_version=excluded.source_version, deleted_at=NULL, updated_at=excluded.updated_at"
            + guard,
            (doc_id, kind, ref_id, title, text, vector, int(version or 0), now_iso()),
        )
        if affected > 0:
            self._vec_cache_signature = None  # 向量变了，缓存矩阵作废
        return affected > 0

    def soft_delete(self, *, doc_id: str, version: int = 0) -> bool:
        """软删：行不消失，只打 `deleted_at`。

        物理删会把「版本号」一起删掉——之后一个迟到的 v2 事件会以「库里没有」
        为由把已删除的 v3 数据重新写回来。墓碑行是幂等删除的最小代价。
        """
        from app.utils import now_iso

        now = now_iso()
        affected = self.db._exec(  # noqa: SLF001
            "UPDATE knowledge_docs SET deleted_at=?, source_version=?, updated_at=?"
            " WHERE doc_id=? AND source_version < ?",
            (now, int(version or 0), now, doc_id, int(version or 0)),
        )
        if affected > 0:
            self._vec_cache_signature = None
        return affected > 0

    def count(self, *, include_deleted: bool = False) -> int:
        sql = "SELECT COUNT(*) AS n FROM knowledge_docs"
        if not include_deleted:
            sql += " WHERE deleted_at IS NULL"
        row = self.db._fetchone(sql)
        return int(row["n"]) if row else 0

    def version_of(self, doc_id: str) -> int:
        row = self.db._fetchone(
            "SELECT source_version FROM knowledge_docs WHERE doc_id=?", (doc_id,)
        )
        return int(row["source_version"] or 0) if row else -1     # -1 = 不存在

    def search(
        self, query: str, *, kind: str | None = None, top_k: int = 5,
        min_score: float | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM knowledge_docs WHERE deleted_at IS NULL"
        params: tuple = ()
        if kind:
            sql += " AND kind=?"
            params = (kind,)
        rows = self.db._rows(sql, params)  # noqa: SLF001
        if min_score is None:
            min_score = 0.0 if self.mode == "vector" else 0.35
        if self.mode in ("hybrid", "hybrid_semantic"):
            return self._search_hybrid(query, rows, top_k=top_k, min_score=min_score)
        return self._search_vector(query, rows, top_k=top_k, min_score=min_score)

    def _search_vector(
        self, query: str, rows: list[dict[str, Any]], *, top_k: int, min_score: float,
    ) -> list[dict[str, Any]]:
        query_vector = self.embedder.embed_query(query)
        scored = []
        skipped_dim = 0
        for row in rows:
            try:
                vector = json.loads(row.get("vector") or "[]")
            except json.JSONDecodeError:
                continue
            if not vector:
                continue
            score_raw = cosine_safe(query_vector, vector)
            if score_raw is None:
                # 旧档（哈希 256 维）留下的行在真模型档下不参与比较；
                # 它们需要重灌，但不应污染分数，也不该让整个检索报错。
                skipped_dim += 1
                continue
            score = round(score_raw, 4)
            if score < min_score:
                continue
            scored.append(
                {
                    "doc_id": row["doc_id"], "kind": row["kind"], "ref_id": row.get("ref_id"),
                    "title": row["title"], "text": row["text"], "score": score,
                    "coverage": score, "retriever": "vector",
                }
            )
        scored.sort(key=lambda item: item["score"], reverse=True)
        self.last_skipped_dim = skipped_dim
        return scored[:top_k]

    def _semantic_scores(self, query: str, rows: list[dict[str, Any]]) -> dict[str, float]:
        """批量算查询向量与全部候选的余弦。

        为什么不在循环里逐条 `cosine()`：1140 篇 × 512 维是 58 万次乘加，
        纯 Python 要 200ms+，而一次矩阵乘法是 1ms 级。这里把候选向量缓存成矩阵，
        只在行数/维度变化时重建（语料在一次检索里是稳定的），避免每条查询重新解析 JSON。

        numpy 只在语义档用得到；hash 档根本不会走到这里，所以 demo 的零依赖不受影响。
        """
        try:
            import numpy as np
        except ImportError:  # pragma: no cover - 兜底路径
            out: dict[str, float] = {}
            qv = self.embedder.embed_query(query)
            for row in rows:
                try:
                    vec = json.loads(row.get("vector") or "[]")
                except json.JSONDecodeError:
                    continue
                score = cosine_safe(qv, vec) if vec else None
                if score is None:
                    self.last_skipped_dim += 1
                    continue
                out[row["doc_id"]] = float(score)
            return out

        signature = (len(rows), self.dim, rows[0]["doc_id"] if rows else "", rows[-1]["doc_id"] if rows else "")
        if self._vec_cache_signature != signature:
            ids: list[str] = []
            flat: list[list[float]] = []
            for row in rows:
                try:
                    vec = json.loads(row.get("vector") or "[]")
                except json.JSONDecodeError:
                    vec = []
                if vec and len(vec) == self.dim:
                    ids.append(row["doc_id"])
                    flat.append(vec)
                elif vec:
                    self._vec_cache_skipped = True
            matrix = np.asarray(flat, dtype=np.float32) if flat else np.zeros((0, self.dim), dtype=np.float32)
            # 行已归一化（写入时归一），所以点积即余弦；再兜一次，防手改数据。
            norms = np.linalg.norm(matrix, axis=1, keepdims=True) if len(flat) else None
            if norms is not None:
                matrix = matrix / np.clip(norms, 1e-12, None)
            self._vec_cache = (ids, matrix)
            self._vec_cache_signature = signature

        ids, matrix = self._vec_cache
        if not ids:
            return {}
        q = np.asarray(self.embedder.embed_query(query), dtype=np.float32)
        sims = matrix @ q
        return dict(zip(ids, sims.tolist(), strict=False))

    def _doc_tokens(self, row: dict[str, Any]) -> list[str]:
        text = f"{row.get('title') or ''} {row.get('text') or ''}"
        cached = self._token_cache.get(row["doc_id"])
        if cached and cached[0] == text:
            return cached[1]
        tokens = _tokens(text)
        self._token_cache[row["doc_id"]] = (text, tokens)
        return tokens

    def _search_hybrid(
        self, query: str, rows: list[dict[str, Any]], *, top_k: int, min_score: float,
    ) -> list[dict[str, Any]]:
        scores = hybrid_scores(query, rows, tokenizer=self._doc_tokens)
        # 阈值打在融合分上，覆盖率原样返回，便于解释「为什么这条排第一」。
        #
        # 试过再加一层「短查询覆盖率 ≥ 0.30」的严格门（把「广州天河城百货」这类
        # 城市+商圈查询挡在门外），结果负例误召回 25% → 0，但自然语言长句
        # 4 条真命中一起被挡，总体 Recall@1 从 96.7% 掉到 91.1%——净亏。
        # 更重要的是：**误召回不等于错绑定**，`_resolve_customer` 只在唯一命中时
        # 才自动绑定，多条命中走候选卡让人确认。所以门槛该由调用方按后果定义，
        # 检索层只负责排序与可解释性。这个取舍用 `negative_auto_bind_rate` 度量。
        hits = []
        # 语义后端才做余弦：hash 后端的余弦是假语义，混进来只会污染排序。
        sem_map = self._semantic_scores(query, rows) if self.mode == "hybrid_semantic" else {}

        # 第一段：准入。以可解释的 base 分为主；语义分只救「字面完全对不上」的同义改写。
        #
        # 为什么不用绝对余弦阈值：实测（102 条标注 + 60 篇语料）bge-base 的余弦
        # 正例 p10=0.467 / 负例 max=0.637，分布大面积重叠，任何单一阈值都会
        # 要么救不回同义改写、要么把无对象查询（「附近有停车场吗」）放进来。
        # 可分的信号是**相对名次**：真正的同义改写会在语义路上明显领先第二名，
        # 而负例只是整体底噪高。所以用「绝对下限 + margin」双条件，且只认一个赢家。
        rescue_id: str | None = None
        if sem_map:
            ranked = sorted(sem_map.items(), key=lambda kv: -kv[1])
            top_id, top_val = ranked[0]
            runner = ranked[1][1] if len(ranked) > 1 else 0.0
            if top_val >= self.semantic_min_cos and (top_val - runner) >= self.semantic_margin:
                rescue_id = top_id
        self.last_rescued = rescue_id

        admitted: list[tuple[str, float, float]] = []
        texts: dict[str, dict[str, Any]] = {}
        for row in rows:
            entry = scores.get(row["doc_id"])
            if not entry:
                continue
            score, coverage = entry
            if score < min_score and row["doc_id"] != rescue_id:
                continue
            admitted.append((row["doc_id"], score, coverage))
            texts[row["doc_id"]] = row

        # 第二段：融合排序。
        fused = self._fuse(admitted, sem_map)
        for doc_id, base, coverage in admitted:
            row = texts[doc_id]
            # 靠语义兜底进来的项：字面分没过阈值，排序分也就没有可比性，
            # 直接置顶并标出来源，让调用方知道「这条是语义找回来的」。
            rescued = doc_id == rescue_id and base < min_score
            hits.append(
                {
                    "doc_id": doc_id, "kind": row["kind"], "ref_id": row.get("ref_id"),
                    "title": row["title"], "text": row["text"], "score": round(fused[doc_id], 4),
                    "base_score": round(base, 4), "coverage": coverage,
                    "semantic": None if sem_map.get(doc_id) is None else round(sem_map[doc_id], 4),
                    "rescued": rescued,
                    "retriever": "semantic_rescue" if rescued else self.mode,
                }
            )
        hits.sort(key=lambda item: (0 if item["rescued"] else 1, -item["score"], item["doc_id"]))
        return hits[:top_k]

    def _fuse(
        self, items: list[tuple[str, float, float]], sem_map: dict[str, float],
    ) -> dict[str, float]:
        """把字面分与语义分合成最终排序分。

        两种融合方式，区别是**相不相信分数的绝对值**：

        - `weighted`：线性加权。缺点是压不过字面分——实测「航拍飞行器制造商」里
          干扰项的 base 比目标高 0.20，而语义只高 0.07，乘 0.35 权重后差 0.024，
          排序纹丝不动。分数不可比时加权没有意义。
        - `rrf`：只用名次不用分数（Reciprocal Rank Fusion）。字面第 1 + 语义第 3
          与字面第 3 + 语义第 1 是可比的，正好治「两路分数不在同一量纲」。
          k=60 是原论文的经验值，压制头部名次的绝对优势。
        - `none`：不重排，只由 `_semantic_rescue` 做准入兜底。

        **默认 none，不是懒，是实测结论**：102 条标注上，rrf 把负例误召回从 8.3%
        推到 25.0%，正例 Recall@1 一点没涨；weighted 各权重下与基线完全一致。
        根因是这套语料的正例字面分中位数已经 0.769——字面信号饱和了，
        语义没有发挥空间，重排只是在噪声上做文章。保留两条实现是为了
        复现这个负结论，而不是留着当默认值。
        """
        if not items:
            return {}
        if self.semantic_fusion == "none":
            return {d: base for d, base, _ in items}
        missing = [d for d, _, _ in items if sem_map.get(d) is None]
        if not sem_map or len(missing) == len(items):
            return {d: base for d, base, _ in items}

        if self.semantic_fusion == "weighted":
            out: dict[str, float] = {}
            span = max(1e-6, 1.0 - self.semantic_floor)
            for doc_id, base, _ in items:
                semantic = sem_map.get(doc_id)
                if semantic is None:
                    out[doc_id] = base
                    continue
                vnorm = min(1.0, max(0.0, (semantic - self.semantic_floor) / span))
                out[doc_id] = (1 - self.semantic_weight) * base + self.semantic_weight * vnorm
            return out

        k = 60
        base_order = sorted(items, key=lambda x: (-x[1], x[0]))
        base_rank = {d: i + 1 for i, (d, _, _) in enumerate(base_order)}
        # 语义缺失项的排名给到队尾（并列），避免「没有向量」这件事变成一种优势。
        tail = len(items) + 1
        sem_order = sorted(items, key=lambda x: (-(sem_map.get(x[0]) if sem_map.get(x[0]) is not None else -1.0), x[0]))
        sem_rank = {
            d: (i + 1 if sem_map.get(d) is not None else tail)
            for i, (d, _, _) in enumerate(sem_order)
        }
        # 只有语义分、字面分为 0 的救回项，不能因为 base_rank 靠后就永远排不上来：
        # 它们的 base 分本来就低，RRF 里两路各占一半，语义第一仍然能进前列。
        return {d: 1.0 / (k + base_rank[d]) + 1.0 / (k + sem_rank[d]) for d, _, _ in items}


class MilvusKnowledge:
    """真 Milvus 适配器（v2.5 / pymilvus 3.x）。

    与 LocalKnowledge 的语义对齐，但有三个必须交代的实现差异：

    - **版本守卫**：Milvus 没有 `ON CONFLICT ... WHERE`，改成「先查 source_version，
      再 upsert」。并发写同一 doc 的相邻版本存在极小竞态，本地档可接受；
    - **可见性**：写入后默认一致性是 Bounded，立刻 count 可能读到旧值。查询统一用
      `Strong` 一致性，代价是延迟略高，换取「写完就能查到」这种可测试性；
    - **删除**：Milvus 不做物理删，`deleted_at` 空串表示存活，软删写时间戳。
    """

    backend = "milvus"

    def __init__(
        self,
        uri: str,
        dim: int | None = None,
        *,
        collection: str = "visittong_knowledge",
        client: Any | None = None,
        embedder: Embedder | None = None,
    ) -> None:
        self.uri = uri
        self.embedder: Embedder = embedder or get_embedder("hash")
        self.dim = int(self.embedder.dim or dim or 256)
        self.collection = collection
        self.collection_note = ""
        self.backend_reason = ""
        try:
            from pymilvus import MilvusClient  # type: ignore
        except Exception as exc:  # noqa: BLE001
            self.backend_reason = f"未安装 pymilvus：{exc}"
            self.client = None
            return
        try:
            self.client = client or MilvusClient(uri=uri)
            self._ensure_collection()
        except Exception as exc:  # noqa: BLE001
            self.backend_reason = f"Milvus 连接失败：{exc}"
            self.client = None

    # ------------------------------------------------------------------ #
    # collection
    # ------------------------------------------------------------------ #
    def _existing_dim(self, name: str) -> int | None:
        """读出已存在 collection 的向量维度；读不到返回 None（视为兼容）。"""
        try:
            desc = self.client.describe_collection(name)
        except Exception:  # noqa: BLE001
            return None
        for field in desc.get("fields") or []:
            if field.get("name") == "vector":
                params = field.get("params") or {}
                dim = params.get("dim")
                return int(dim) if dim is not None else None
        return None

    def _resolve_collection(self) -> str:
        """维度变了要换库，不能硬改旧库。

        Milvus 的向量维度是建表时写死的，改不了。从 hash(256) 切到 bge(512) 时，
        如果直接复用同名 collection，所有 upsert 会因为维度不符整批失败。
        这里按「同名且维度一致就用；维度不符就退到 `<name>_<dim>`」处理：
        旧数据不被破坏（还可回滚）、新档自动隔离，两个档位能同时存在做 A/B。
        """
        base = self.collection
        if not self.client.has_collection(base):
            return base
        current = self._existing_dim(base)
        if current is None or current == self.dim:
            return base
        alt = f"{base}_{self.dim}"
        self.collection_note = f"collection {base} 维度 {current}≠{self.dim}，改用 {alt}"
        return alt
    def _ensure_collection(self) -> None:
        from pymilvus import DataType  # type: ignore

        self.collection = self._resolve_collection()
        if self.client.has_collection(self.collection):
            return
        schema = self.client.create_schema(auto_id=False, enable_dynamic_field=False)
        schema.add_field("doc_id", DataType.VARCHAR, is_primary=True, max_length=256)
        schema.add_field("kind", DataType.VARCHAR, max_length=64)
        schema.add_field("ref_id", DataType.VARCHAR, max_length=128)
        schema.add_field("title", DataType.VARCHAR, max_length=512)
        schema.add_field("text", DataType.VARCHAR, max_length=8192)
        schema.add_field("vector", DataType.FLOAT_VECTOR, dim=self.dim)
        schema.add_field("source_version", DataType.INT64)
        schema.add_field("deleted_at", DataType.VARCHAR, max_length=32)
        schema.add_field("updated_at", DataType.VARCHAR, max_length=32)
        index = self.client.prepare_index_params()
        index.add_index(
            field_name="vector", index_type="HNSW", metric_type="COSINE",
            params={"M": 16, "efConstruction": 200},
        )
        self.client.create_collection(self.collection, schema=schema, index_params=index)

    def _require(self) -> Any:
        if self.client is None:
            raise RuntimeError(self.backend_reason or "Milvus 未就绪")
        return self.client

    # ------------------------------------------------------------------ #
    # 写入
    # ------------------------------------------------------------------ #
    def version_of(self, doc_id: str) -> int:
        client = self._require()
        rows = client.query(
            self.collection, filter=f'doc_id == "{doc_id}"',
            output_fields=["source_version"], consistency_level="Strong",
        )
        if not rows:
            return -1
        return int(rows[0].get("source_version") or 0)

    def upsert(
        self, *, doc_id: str, kind: str, title: str, text: str,
        ref_id: str | None = None, version: int = 0, force: bool = False,
    ) -> bool:
        from app.utils import now_iso

        client = self._require()
        if not force:
            current = self.version_of(doc_id)
            if current >= int(version or 0):
                return False
        client.upsert(
            self.collection,
            data=[{
                "doc_id": doc_id, "kind": kind, "ref_id": ref_id or "",
                "title": title[:500], "text": text[:8000],
                "vector": self.embedder.embed([title + " " + text])[0],
                "source_version": int(version or 0), "deleted_at": "",
                "updated_at": now_iso(),
            }],
        )
        return True

    def soft_delete(self, *, doc_id: str, version: int = 0) -> bool:
        from app.utils import now_iso

        client = self._require()
        current = self.version_of(doc_id)
        if current < 0 or current >= int(version or 0):
            return False
        rows = client.query(
            self.collection, filter=f'doc_id == "{doc_id}"',
            output_fields=["kind", "ref_id", "title", "text", "vector"],
            consistency_level="Strong",
        )
        if not rows:
            return False
        row = rows[0]
        client.upsert(
            self.collection,
            data=[{
                "doc_id": doc_id, "kind": row["kind"], "ref_id": row.get("ref_id") or "",
                "title": row["title"], "text": row["text"], "vector": row["vector"],
                "source_version": int(version or 0), "deleted_at": now_iso(),
                "updated_at": now_iso(),
            }],
        )
        return True

    def count(self, *, include_deleted: bool = False) -> int:
        client = self._require()
        result = client.query(
            self.collection,
            filter="" if include_deleted else 'deleted_at == ""',
            output_fields=["count(*)"],
            consistency_level="Strong",
        )
        if not result:
            return 0
        return int(result[0].get("count(*)") or 0)

    # ------------------------------------------------------------------ #
    # 检索
    # ------------------------------------------------------------------ #
    def search(
        self, query: str, *, kind: str | None = None, top_k: int = 5,
        min_score: float | None = None,
    ) -> list[dict[str, Any]]:
        client = self._require()
        expr = 'deleted_at == ""'
        if kind:
            expr += f' and kind == "{kind}"'
        result = client.search(
            self.collection, data=[self.embedder.embed_query(query)], limit=max(1, top_k),
            filter=expr,
            output_fields=["doc_id", "kind", "ref_id", "title", "text", "source_version"],
            search_params={"metric_type": "COSINE"},
            consistency_level="Strong",
        )
        hits: list[dict[str, Any]] = []
        for row in result[0] if result else []:
            entity = row.get("entity") or {}
            score = float(row.get("distance") or 0.0)
            if min_score is not None and score < min_score:
                continue
            hits.append({
                "doc_id": entity.get("doc_id"), "kind": entity.get("kind"),
                "ref_id": entity.get("ref_id") or None,
                "title": entity.get("title"), "text": entity.get("text"),
                "score": score, "coverage": None, "retriever": "milvus",
            })
        return hits


def _embedder_for(settings: Any) -> tuple[Embedder, str]:
    """按配置选 embedding 后端。降级要留痕，不能让 auto 悄悄退回哈希却没人知道。"""
    want = getattr(settings, "embedding_backend", "auto") or "auto"
    model_dir = getattr(settings, "embedding_model_dir", "") or None
    kind, reason = pick_backend(want, model_dir)
    return get_embedder(kind, model_dir), reason


def build_knowledge(settings: Any, db: Database):
    """按配置返回可用适配器；Milvus 不可用时自动降级本地并记录原因。"""
    mode = getattr(settings, "knowledge_mode", "hybrid")
    embedder, embed_reason = _embedder_for(settings)
    kwargs = {
        "embedder": embedder,
        "semantic_weight": getattr(settings, "semantic_weight", 0.35),
        "semantic_floor": getattr(settings, "semantic_floor", 0.30),
        "semantic_min_cos": getattr(settings, "semantic_min_cos", 0.45),
        "semantic_margin": getattr(settings, "semantic_margin", 0.02),
        "semantic_fusion": getattr(settings, "semantic_fusion", "none"),
    }
    if settings.knowledge_backend == "milvus":
        try:
            adapter = MilvusKnowledge(
                settings.milvus_uri, None,
                collection=getattr(settings, "milvus_collection", "visittong_knowledge"),
                embedder=embedder,
            )
            adapter.embedding_reason = embed_reason
            if not adapter.backend_reason:
                return adapter
            local = LocalKnowledge(db, None, mode, **kwargs)
            local.backend_reason = adapter.backend_reason
            local.embedding_reason = embed_reason
            return local
        except Exception as exc:  # noqa: BLE001
            local = LocalKnowledge(db, None, mode, **kwargs)
            local.backend_reason = f"Milvus 初始化失败：{exc}"
            local.embedding_reason = embed_reason
            return local
    local = LocalKnowledge(db, None, mode, **kwargs)
    local.embedding_reason = embed_reason
    return local


def sync_knowledge(db: Database, adapter: Any) -> dict[str, Any]:
    """把客户/门店同步成知识文档（模拟 Hive 全量刷新后的 consumer 写入）。"""
    customers = db._rows("SELECT * FROM customers")  # noqa: SLF001
    stores = db._rows("SELECT * FROM stores")  # noqa: SLF001
    for customer in customers:
        title = customer.get("name") or customer["customer_id"]
        text = " ".join(
            str(customer.get(key) or "") for key in ("name", "alias", "brand", "industry", "level")
        ).strip()
        adapter.upsert(
            doc_id=f"customer:{customer['customer_id']}", kind="customer",
            ref_id=customer["customer_id"], title=title, text=text, force=True,
        )
    for store in stores:
        title = store.get("name") or store["store_id"]
        text = " ".join(str(store.get(key) or "") for key in ("name", "address", "city")).strip()
        adapter.upsert(
            doc_id=f"store:{store['store_id']}", kind="store",
            ref_id=store["store_id"], title=title, text=text, force=True,
        )
    return {"customers": len(customers), "stores": len(stores), "docs": adapter.count()}
"""可插拔 embedding 后端：零依赖哈希向量 / 本地 ONNX 语义模型。

为什么要分两层而不是直接换掉：

- `demo` 档的卖点是「clone 下来不装任何模型就能跑」，检索靠 IDF+BM25 混合打分，
  哈希向量只做辅助。把 `onnxruntime` 变成硬依赖，等于把演示门槛从 0 抬到 300MB。
- `local` 档要证明的是「语义召回真的能工作」，那就必须换成真模型。
- 两档共用同一份 `KnowledgeStore` 代码，只换 `Embedder`——换模型不动业务逻辑，
  这才是「可插拔」。A/B 也才有意义（同一套语料、同一套标注，只差 embedding）。

后端选择（`app.config.embedding_backend`）：
    ""/"auto"  有模型且依赖在 → 本地模型；否则哈希（demo 默认）
    "hash"     强制哈希（零依赖，永不 import onnxruntime）
    "local"    强制本地模型，缺依赖/缺模型直接报错（不允许静默降级）
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Protocol

# bge 系列中文检索的官方建议：query 侧加指令前缀，doc 侧不加。
# 不加也能用，但短查询（「望京店」这种）与长文档的相似度会被拉平，实测差 3~6 个点。
QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："

DEFAULT_LOCAL_DIR = Path(__file__).resolve().parents[2] / "models" / "bge-base-zh-v1.5"


class Embedder(Protocol):
    name: str
    dim: int

    def embed(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...

    def info(self) -> dict[str, Any]: ...


def _normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


# --------------------------------------------------------------------------- #
# 零依赖：确定性字符 n-gram 哈希
# --------------------------------------------------------------------------- #
_HASH_WS = re.compile(r"\s+")


def hash_embed(text: str, dim: int = 256) -> list[float]:
    """确定性字符 n-gram 哈希向量（无需模型/网络，语义近似靠字面片段）。

    注意：这段实现必须与 v0.8 逐字一致。demo 档的既有行为、以及
    `scripts/retrieval_eval.py` 的历史基线都建立在它上面，改了就不是 A/B 了。
    """
    normalized = _HASH_WS.sub("", (text or "").lower())
    grams = list(normalized) or [""]
    if len(normalized) > 1:
        grams += [normalized[i : i + 2] for i in range(len(normalized) - 1)]
    vector = [0.0] * dim
    for gram in grams:
        digest = hashlib.md5(gram.encode("utf-8")).hexdigest()
        index = int(digest[:8], 16) % dim
        vector[index] += 1.0 if int(digest[8:10], 16) % 2 == 0 else -1.0
    return _normalize(vector)


def cosine(a: list[float], b: list[float]) -> float:
    return float(sum(x * y for x, y in zip(a, b)))


class HashEmbedder:
    """零依赖后端。`info()` 里显式标 `semantic=False`，防止文档把它写成「语义召回」。"""

    name = "hash-ngram"
    semantic = False

    def __init__(self, dim: int = 256) -> None:
        self.dim = int(dim)
        self._loaded_at = time.time()

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [hash_embed(t, self.dim) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return hash_embed(text, self.dim)

    def info(self) -> dict[str, Any]:
        return {
            "backend": "hash",
            "model": self.name,
            "dim": self.dim,
            "semantic": False,
            "note": "字符 n-gram 哈希，只做字面近似；语义召回需切 embedding_backend=local",
        }


# --------------------------------------------------------------------------- #
# 本地真模型：bge-small-zh-v1.5 (ONNX)
# --------------------------------------------------------------------------- #
class BgeOnnxEmbedder:
    """bge-small-zh-v1.5 的 ONNX 推理。

    为什么不用 sentence-transformers：torch 的 Windows 轮子默认捆 CUDA（2.5GB+），
    为一条 512 维小模型付出 20 倍磁盘不划算。ONNX Runtime + tokenizers 约 80MB，
    CPU 单条 3ms 内，够用且不碰 GPU 驱动。

    pooling 用 CLS（bge 官方口径），不是 mean——用错会让相似度整体偏低且区分度变差。
    """

    name = "bge-small-zh-v1.5"
    semantic = True

    def __init__(
        self,
        model_dir: str | Path | None = None,
        *,
        max_length: int = 512,
        threads: int | None = None,
        quantized: bool = False,
        use_prefix: bool = False,
    ) -> None:
        self.model_dir = Path(model_dir or os.getenv("EMBEDDING_MODEL_DIR") or DEFAULT_LOCAL_DIR)
        self.max_length = int(max_length)
        self.threads = threads
        self.quantized = quantized
        # 官方建议 query 侧加指令前缀，但实测在本项目的短查询上是负收益：
        # 「航拍飞行器制造商」对目标文档的余弦从 0.497 掉到 0.329，与干扰项的
        # 相对顺序虽不变，但整体被压到语义兜底线下限附近，反而不容易救回。
        # 前缀是为长查询/段落检索设计的，短实体查询不需要。默认关，可开。
        self.use_prefix = bool(use_prefix)
        # 维度必须在构造时就确定，不能等第一次推理。
        # 踩过：懒加载时 dim 还是 0，上层索引按「0 or 默认 256」退化，于是所有
        # 512 维向量都被判成「维度不符」跳过，语义分恒为空——检索照常返回结果，
        # 看起来一切正常，实际模型一次都没参与。这类静默失效只能靠构造即定维度避免。
        self.dim = self._read_dim()
        self._tok = None
        self._sess = None
        self._lock = threading.Lock()
        self._input_names: set[str] = set()
        self.load_ms = 0.0

    # -- 懒加载：import onnxruntime 本身就要 200ms，别拖慢进程启动 ---------- #
    def _read_dim(self) -> int:
        """从 config.json 读 hidden_size；文件缺失时退回 bge-small-zh 的固定 512。"""
        cfg_file = self.model_dir / "config.json"
        if cfg_file.is_file():
            try:
                dim = int(json.loads(cfg_file.read_text(encoding="utf-8")).get("hidden_size") or 0)
                if dim > 0:
                    return dim
            except (json.JSONDecodeError, OSError, ValueError):
                pass
        return 512

    def _ensure(self) -> None:
        if self._sess is not None:
            return
        with self._lock:
            if self._sess is not None:
                return
            t0 = time.perf_counter()
            try:
                import onnxruntime as ort
                from tokenizers import Tokenizer
            except ImportError as exc:  # pragma: no cover - 环境缺失路径
                raise RuntimeError(
                    "embedding_backend=local 需要 onnxruntime 与 tokenizers："
                    "uv pip install onnxruntime tokenizers"
                ) from exc

            onnx_file = self.model_dir / "onnx" / ("model_quantized.onnx" if self.quantized else "model.onnx")
            if not onnx_file.is_file():
                raise RuntimeError(
                    f"找不到模型文件 {onnx_file}，先跑 `python scripts/fetch_embedding_model.py`"
                )

            tok = Tokenizer.from_file(str(self.model_dir / "tokenizer.json"))
            tok.enable_truncation(max_length=self.max_length)
            tok.enable_padding(pad_id=0, pad_token="[PAD]")

            opts = ort.SessionOptions()
            # 8 核机器上开满 16 线程反而更慢（线程调度开销 > 并行收益），默认留一半。
            opts.intra_op_num_threads = int(self.threads or max(1, (os.cpu_count() or 4) // 2))
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            sess = ort.InferenceSession(str(onnx_file), sess_options=opts, providers=["CPUExecutionProvider"])

            self._tok, self._sess = tok, sess
            self._input_names = {i.name for i in sess.get_inputs()}
            self.load_ms = round((time.perf_counter() - t0) * 1000, 1)

            cfg_file = self.model_dir / "config.json"
            if cfg_file.is_file():
                try:
                    declared = int(json.loads(cfg_file.read_text(encoding="utf-8")).get("hidden_size") or 0)
                except (json.JSONDecodeError, OSError, ValueError):
                    declared = 0
                if declared and declared != self.dim:
                    self.dim = declared
            # 用一次真推理校准：config 写的维度和导出图不一致时，以图为准。
            actual = len(self._run(["校准"])[0])
            if actual != self.dim:
                self.dim_mismatch = f"config={self.dim} 实际输出={actual}，以实际为准"
                self.dim = actual

    def _run(self, texts: list[str]) -> list[list[float]]:
        import numpy as np

        enc = self._tok.encode_batch(texts)  # type: ignore[union-attr]
        ids = np.array([e.ids for e in enc], dtype=np.int64)
        mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
        table = {
            "input_ids": ids,
            "attention_mask": mask,
            "token_type_ids": np.zeros_like(ids),
            "position_ids": np.clip(mask.cumsum(-1) - 1, 0, None),
        }
        feeds = {n: table[n] for n in self._input_names if n in table}
        hidden = self._sess.run(None, feeds)[0]  # type: ignore[union-attr]
        vec = hidden[:, 0, :]  # CLS pooling
        vec = vec / (np.linalg.norm(vec, axis=1, keepdims=True) + 1e-12)
        return vec.astype("float32").tolist()

    def embed(self, texts: list[str], batch_size: int = 32) -> list[list[float]]:
        self._ensure()
        out: list[list[float]] = []
        for i in range(0, len(texts), batch_size):
            out.extend(self._run(texts[i : i + batch_size]))
        return out

    def embed_query(self, text: str) -> list[float]:
        prefix = QUERY_PREFIX if self.use_prefix else ""
        return self.embed([prefix + (text or "")])[0]

    def info(self) -> dict[str, Any]:
        ready = (self.model_dir / "onnx" / "model.onnx").is_file() or (
            self.model_dir / "onnx" / "model_quantized.onnx"
        ).is_file()
        return {
            "backend": "local",
            "model": self.name,
            "dim": self.dim or None,
            "semantic": True,
            "model_dir": str(self.model_dir),
            "ready": ready,
            "max_length": self.max_length,
            "pooling": "cls+l2norm",
            "query_prefix": self.use_prefix,
            "load_ms": self.load_ms,
        }


# --------------------------------------------------------------------------- #
# 工厂
# --------------------------------------------------------------------------- #
_lock = threading.Lock()
_cache: dict[str, Embedder] = {}


def _local_ready(model_dir: Path) -> bool:
    if not (model_dir / "tokenizer.json").is_file():
        return False
    if not ((model_dir / "onnx" / "model.onnx").is_file() or (model_dir / "onnx" / "model_quantized.onnx").is_file()):
        return False
    try:
        import onnxruntime  # noqa: F401
        import tokenizers  # noqa: F401
    except ImportError:
        return False
    return True


def pick_backend(backend: str = "", model_dir: str | Path | None = None) -> tuple[str, str]:
    """决定用哪个后端，并返回 (backend, reason)。reason 会进 health 与证据文件。"""
    want = (backend or "").strip().lower()
    target = Path(model_dir or os.getenv("EMBEDDING_MODEL_DIR") or DEFAULT_LOCAL_DIR)
    if want == "hash":
        return "hash", "显式配置 hash"
    if want == "local":
        if not _local_ready(target):
            raise RuntimeError(
                f"embedding_backend=local 但模型未就绪：{target}。"
                "跑 `python scripts/fetch_embedding_model.py`，或改成 auto/hash"
            )
        return "local", "显式配置 local"
    if want not in ("", "auto"):
        raise ValueError(f"未知 embedding_backend={backend!r}，只支持 auto/hash/local")
    if _local_ready(target):
        return "local", "auto：模型与依赖就绪"
    return "hash", f"auto：{target} 未就绪，回落零依赖哈希"


def get_embedder(backend: str = "", model_dir: str | Path | None = None) -> Embedder:
    """进程内单例。一次 load 常驻，别在每次检索里重新拉模型。"""
    kind, _ = pick_backend(backend, model_dir)
    key = f"{kind}:{model_dir or ''}"
    if key in _cache:
        return _cache[key]
    with _lock:
        if key not in _cache:
            _cache[key] = BgeOnnxEmbedder(model_dir) if kind == "local" else HashEmbedder()
        return _cache[key]


def reset_embedder() -> None:
    """测试用：换配置后强制重新选后端。"""
    with _lock:
        _cache.clear()

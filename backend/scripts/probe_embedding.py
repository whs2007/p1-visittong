"""验证本地 ONNX embedding 可用性并测速（不依赖项目代码，纯环境体检）。

产出：docs/evidence/embedding-probe-*.json
"""

from __future__ import annotations

import json
import os
import platform
import statistics
import sys
import time
from pathlib import Path

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

ROOT = Path(__file__).resolve().parents[1]
# 与 app.adapters.embedding.DEFAULT_LOCAL_DIR 保持一致；可被环境变量覆盖。
MODEL_DIR = Path(os.getenv("EMBEDDING_MODEL_DIR") or ROOT / "models" / "bge-base-zh-v1.5")
OUT = ROOT / "docs" / "evidence"


def load():
    tok = Tokenizer.from_file(str(MODEL_DIR / "tokenizer.json"))
    tok.enable_truncation(max_length=512)
    tok.enable_padding(pad_id=0, pad_token="[PAD]")  # 按 batch 内最长补齐
    sess = ort.InferenceSession(str(MODEL_DIR / "onnx" / "model.onnx"), providers=["CPUExecutionProvider"])
    return tok, sess


def encode(tok, sess, texts: list[str]) -> np.ndarray:
    enc = tok.encode_batch(texts)
    ids = np.array([e.ids for e in enc], dtype=np.int64)
    mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
    # 不同导出保留的输入不一样（有的带 token_type_ids，有的带 position_ids），按实际签名喂
    table = {
        "input_ids": ids,
        "attention_mask": mask,
        "token_type_ids": np.zeros_like(ids),
        "position_ids": np.clip(mask.cumsum(-1) - 1, 0, None),
    }
    feeds = {i.name: table[i.name] for i in sess.get_inputs() if i.name in table}
    hidden = sess.run(None, feeds)[0]
    # CLS pooling（bge 系列约定）+ L2 归一化
    vec = hidden[:, 0, :]
    vec = vec / np.linalg.norm(vec, axis=1, keepdims=True)
    return vec.astype(np.float32)


def main() -> int:
    texts = [
        "明天上午十点去华润万家的门店拜访，先签到再拍照",
        "我要取消后天在沃尔玛的计划",
        "客户简称宝洁，门店地址在朝阳区建国路 88 号",
        "帮我查一下下周还有哪些没签退的拜访",
        "这条录音整理成拜访日志",
        "天气不错",
    ]
    t0 = time.perf_counter()
    tok, sess = load()
    load_ms = round((time.perf_counter() - t0) * 1000, 1)

    bench = {}
    for n in (1, 8, 32):
        batch = (texts * ((n // len(texts)) + 1))[:n]
        t = time.perf_counter()
        encode(tok, sess, batch)  # 只为测耗时，返回值不用
        ms = (time.perf_counter() - t) * 1000
        bench[f"batch_{n}"] = {"ms": round(ms, 1), "per_item_ms": round(ms / n, 2)}

    single = []
    for _ in range(5):
        t = time.perf_counter()
        encode(tok, sess, [texts[0]])
        single.append((time.perf_counter() - t) * 1000)

    v = encode(tok, sess, texts)
    sim = (v @ v.T).round(3)
    related = float(sim[0, 3])   # 两个同域句子
    unrelated = float(sim[0, 5])  # 拜访 vs 天气

    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "host": {"os": platform.platform(), "cpu": platform.processor(),
                 "python": sys.version.split()[0], "ort": ort.__version__},
        "model": {"dir": str(MODEL_DIR), "file": "onnx/model.onnx",
                  "dim": int(v.shape[1]), "max_tokens": 512,
                  "pooling": "cls+l2norm",
                  "bytes": sum(p.stat().st_size for p in MODEL_DIR.rglob("*") if p.is_file())},
        "load_ms": load_ms,
        "bench": bench,
        "single_ms_p50": round(statistics.median(single), 1),
        "similarity": {"同域句对": related, "跨域句对": unrelated,
                       "margin": round(related - unrelated, 3)},
        "demo_vectors_top3": [
            {"i": int(i), "text": texts[int(i)], "score": float(sim[0, int(i)])}
            for i in np.argsort(-sim[0])[:3]
        ],
    }
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"embedding-probe-{time.strftime('%Y%m%d_%H%M%S')}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"\n-> {path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

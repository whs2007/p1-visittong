"""下载本地 embedding 模型（ONNX 版），供 `embedding_backend=local` 使用。

为什么用 ONNX 而不是 sentence-transformers：
- torch 的 Windows wheel 默认捆 CUDA，磁盘 2.5GB+；CPU-only 轮子也得另找索引源。
- bge-small-zh-v1.5 ONNX 只有 ~96MB，onnxruntime 12MB，CPU 单条推理毫秒级。
- demo 档不加载任何模型，仍是零依赖。

用法：
    python scripts/fetch_embedding_model.py            # 默认下到 backend/models/
    python scripts/fetch_embedding_model.py --check    # 只检查本地是否就绪
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

REPO_ID = "Xenova/bge-small-zh-v1.5"
MODEL_DIRNAME = "bge-small-zh-v1.5"
ALLOW = [    "onnx/model.onnx",
    "onnx/model_quantized.onnx",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "config.json",
]
REQUIRED = ["onnx/model.onnx", "tokenizer.json"]

ROOT = Path(__file__).resolve().parents[1]          # backend/
DEFAULT_DIR = ROOT / "models" / MODEL_DIRNAME


def resolve_dir() -> Path:
    env = os.getenv("EMBEDDING_MODEL_DIR")
    return Path(env) if env else DEFAULT_DIR


def check(target: Path) -> tuple[bool, list[str]]:
    missing = [f for f in REQUIRED if not (target / f).is_file()]
    return (not missing), missing


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=REPO_ID, help="HF 仓库，例如 Xenova/bge-base-zh-v1.5")
    ap.add_argument("--name", default="", help="落盘子目录名，默认取仓库名")
    ap.add_argument("--dir", default="", help="直接指定模型目录（优先于 --name）")
    ap.add_argument("--endpoint", default=os.getenv("HF_ENDPOINT", "https://hf-mirror.com"))
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)

    if args.dir:
        target = Path(args.dir)
    elif args.name:
        target = ROOT / "models" / args.name
    elif args.repo != REPO_ID:
        target = ROOT / "models" / args.repo.split("/")[-1]
    else:
        target = resolve_dir()
    ok, missing = check(target)
    if args.check:
        print(json.dumps({"dir": str(target), "ready": ok, "missing": missing}, ensure_ascii=False))
        return 0 if ok else 1
    if ok:
        size = sum(p.stat().st_size for p in target.rglob("*") if p.is_file())
        print(json.dumps({"dir": str(target), "ready": True, "skipped": True,
                          "bytes": size}, ensure_ascii=False))
        return 0

    # HF 镜像不实现 xet 协议，必须关掉，否则会卡在 xet 握手。
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    os.environ.setdefault("HF_ENDPOINT", args.endpoint)
    from huggingface_hub import snapshot_download

    target.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    snapshot_download(
        repo_id=args.repo,
        local_dir=str(target),
        allow_patterns=ALLOW,
        endpoint=args.endpoint,
        max_workers=4,
    )
    elapsed = round(time.time() - t0, 1)
    ok, missing = check(target)
    size = sum(p.stat().st_size for p in target.rglob("*") if p.is_file())
    print(json.dumps({"dir": str(target), "ready": ok, "missing": missing,
                      "bytes": size, "seconds": elapsed}, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

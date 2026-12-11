"""清理仓库根目录的评测残留目录（默认只预览，不删除）。

为什么需要这个脚本：
每次跑检索评测 / 同步压测 / 语义探针，脚本都会在仓库根目录建一个随机后缀
目录（`retrieval_hybrid_xxxx`、`sync_stress_xxxx` 等），跑完不清理。累计到
几百个之后，`git status` 和 `ls` 都没法看，真正的改动被淹没。

为什么默认 dry-run：
这是删除操作，而且是在项目根目录。默认只打印"会删什么、占多少空间"，
必须显式 `--yes` 才执行。宁可多一步，不可误删。

用法：
    python backend/scripts/clean_temp_dirs.py            # 预览
    python backend/scripts/clean_temp_dirs.py --yes      # 执行
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

#: 与 .gitignore 里的规则保持一致。只匹配"脚本产物"，不碰源码目录。
PREFIXES = (
    "emb_test_",
    "retrieval_hybrid_",
    "retrieval_vector_",
    "semantic_probe_",
    "semantic_sweep_",
    "sync_stress_",
    "token_gov_",
    "p1_eval_",
    "p1_evidence_",
    "baseline-",
)

#: 这些名字即使匹配前缀也不删：它们可能是人工建的基线目录。
PROTECTED = {"baseline-ml9ziwuw"}


def _dir_size(path: Path) -> int:
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total


def find_candidates(root: Path) -> list[Path]:
    found: list[Path] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name in PROTECTED:
            continue
        if entry.name.startswith(PREFIXES):
            found.append(entry)
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="清理仓库根目录的评测残留目录")
    parser.add_argument("--yes", action="store_true", help="真正执行删除（默认只预览）")
    parser.add_argument("--root", default=str(ROOT), help="仓库根目录")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    if not (root / "backend").is_dir():
        print(f"看起来不是项目根目录：{root}")
        return 2

    candidates = find_candidates(root)
    if not candidates:
        print("没有需要清理的目录。")
        return 0

    total_bytes = sum(_dir_size(p) for p in candidates)
    print(f"匹配到 {len(candidates)} 个目录，合计 {total_bytes / 1024 / 1024:.1f} MB")
    for path in candidates[:20]:
        print(f"  - {path.name}")
    if len(candidates) > 20:
        print(f"  ... 其余 {len(candidates) - 20} 个")

    if not args.yes:
        print("\n这是预览模式，未删除任何文件。确认后加 --yes 执行。")
        return 0

    removed = 0
    for path in candidates:
        try:
            shutil.rmtree(path)
            removed += 1
        except OSError as exc:
            print(f"删除失败 {path.name}: {exc}", file=sys.stderr)
    print(f"\n已删除 {removed}/{len(candidates)} 个目录，释放约 {total_bytes / 1024 / 1024:.1f} MB")
    return 0 if removed == len(candidates) else 1


if __name__ == "__main__":
    raise SystemExit(main())

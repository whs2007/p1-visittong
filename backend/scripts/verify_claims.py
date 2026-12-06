"""Claim registry 校验：文档里每个数字都必须能在结果文件里读出来。

## 为什么需要它

个人项目的文档最容易漂的地方不是「写错」，而是「写的时候对，代码改了之后没人重出」。
`docs/08` 里「审批等待态重启接不回」这句话过期了两版才被发现，就是这类漂移的样本。

这里把每条声明绑定成一条记录：

    claim（一句话） + script（怎么复跑） + result_file（结果文件） + metric（读哪个字段） + expect（期望）

校验时只做两件事：读结果文件的 metric、跟 expect 比。**不重新跑脚本**（那是
`--rerun` 的事），因为重跑一个 5 分钟的压测不该发生在「核对文案」的场景里。
文件过期怎么办？`--stale-days` 报出来，让人去重跑，而不是拿旧数据当证据。

用法：
    python backend/scripts/verify_claims.py            # 校验 + 生成 docs/claim-registry.md
    python backend/scripts/verify_claims.py --rerun    # 先按 script 重跑，再校验
    python backend/scripts/verify_claims.py --strict   # 有 stale / unverified 也算失败
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
CLAIMS = BACKEND / "evals" / "claims.json"
RUNTIME_PY = BACKEND.parent / ".venv-ci" / "Scripts" / "python.exe"
PYTHON = str(RUNTIME_PY if RUNTIME_PY.is_file() else sys.executable)


def load_claims() -> dict[str, Any]:
    return json.loads(CLAIMS.read_text(encoding="utf-8"))


def dig(payload: Any, path: str) -> Any:
    cursor = payload
    for part in path.split("."):
        if isinstance(cursor, dict) and part in cursor:
            cursor = cursor[part]
        elif isinstance(cursor, list) and part.isdigit() and int(part) < len(cursor):
            cursor = cursor[int(part)]
        else:
            return _MISSING
    return cursor


class _Missing:
    def __repr__(self) -> str:
        return "<missing>"


_MISSING = _Missing()


def check(value: Any, expect: dict[str, Any]) -> tuple[bool, str]:
    if value is _MISSING:
        return False, "结果文件里没有这个字段"
    if "eq" in expect:
        ok = value == expect["eq"]
        return ok, f"期望 ={expect['eq']}，实际 ={value!r}"
    if "gte" in expect:
        ok = isinstance(value, (int, float)) and value >= expect["gte"]
        return ok, f"期望 >={expect['gte']}，实际 ={value!r}"
    if "lte" in expect:
        ok = isinstance(value, (int, float)) and value <= expect["lte"]
        return ok, f"期望 <={expect['lte']}，实际 ={value!r}"
    if "approx" in expect:
        tol = float(expect.get("tol", 1e-6))
        ok = isinstance(value, (int, float)) and abs(float(value) - float(expect["approx"])) <= tol
        return ok, f"期望 ≈{expect['approx']}（±{tol}），实际 ={value!r}"
    if "true" in expect:
        return bool(value) is bool(expect["true"]), f"期望 {expect['true']}，实际 ={value!r}"
    if "false" in expect:
        return bool(value) is bool(expect["false"]), f"期望 {expect['false']}，实际 ={value!r}"
    return False, "expect 写法不认识（eq/gte/lte/approx/true/false）"


# --------------------------------------------------------------------------- #
# pytest 用例总数：用插件在 collect 阶段计数（解析 -q 的输出不可靠，
# 它会按文件聚合成 "test_x.py: 4" 这种行，换版本就变）
# --------------------------------------------------------------------------- #
def count_pytest_cases() -> int:
    import pytest  # noqa: PLC0415  只在需要时导入

    class _Counter:
        total = 0

        def pytest_collection_finish(self, session):  # noqa: ANN001
            self.total = len(session.items)

    counter = _Counter()
    code = pytest.main(
        ["--collect-only", "-q", str(BACKEND / "tests")],
        plugins=[counter],
    )
    if code not in (0, 5):  # 5 = no tests collected
        raise RuntimeError(f"pytest collect 失败，退出码 {code}")
    return counter.total


def resolve_metric(claim: dict[str, Any], *, cached_counts: dict[str, int]) -> tuple[Any, str]:
    metric = claim["metric"]
    if metric == "pytest.collected":
        if "pytest" not in cached_counts:
            cached_counts["pytest"] = count_pytest_cases()
        return cached_counts["pytest"], "pytest --collect-only（插件计数）"

    result_file = claim.get("result_file")
    if not result_file:
        return _MISSING, "未声明结果文件"
    path = ROOT / result_file
    if not path.is_file():
        return _MISSING, f"结果文件不存在：{result_file}"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return _MISSING, f"结果文件不是合法 JSON：{exc}"
    return dig(payload, metric), result_file


def age_days(claim: dict[str, Any]) -> float | None:
    result_file = claim.get("result_file")
    if not result_file:
        return None
    path = ROOT / result_file
    if not path.is_file():
        return None
    return (time.time() - path.stat().st_mtime) / 86400


def rerun(claim: dict[str, Any]) -> tuple[bool, str]:
    script = claim.get("script") or ""
    if not script:
        return False, "未声明复跑命令"
    # claims 里的 script 用 `python` 占位；换成当前解释器，避免 PATH 里是另一个环境。
    # 用 lambda 而不是字符串替换：Windows 路径里的反斜杠会被 re 当转义（bad escape \U）。
    command = re.sub(r"^python ", lambda _m: f'"{PYTHON}" ', script)
    if command.startswith("cd "):
        # `cd runtime-ts && ...` 这种要在对应目录跑
        parts = command.split(" && ", 1)
        cwd = ROOT / parts[0][3:].strip()
        command = parts[1]
    else:
        cwd = ROOT
    proc = subprocess.run(command, cwd=str(cwd), shell=True, capture_output=True, text=True, timeout=900)
    ok = proc.returncode == 0
    tail = (proc.stdout or proc.stderr or "").strip().splitlines()[-3:]
    return ok, "\n".join(tail)


def write_markdown(rows: list[dict[str, Any]], out_path: Path) -> bool:
    # 公开仓库有意不收录 docs/（与 twin_parity 同款教训）：CI 的 checkout 没有
    # docs/，无条件 write_text 会在校验本身已经全部通过之后崩在落盘这一步，
    # 把「账本核对通过」误报成「门禁失败」（CI 真红过一轮）。副本只在
    # docs/ 本来就存在的地方（开发机）写，CI 以 stdout 的核对结果为准。
    if not out_path.parent.is_dir():
        print(f"（{out_path.parent} 不存在，跳过 markdown 副本）")
        return False
    lines = [
        "# Claim Registry（文档数字 → 脚本 → 结果文件）",
        "",
        "> 本文件由 `backend/scripts/verify_claims.py` 自动生成，**不要手改**。",
        "> 每条声明都有一条可复跑命令与一个结果文件；数字读不出来就算不合格。",
        "",
        f"生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "| 状态 | 声明 | 出处 | 指标 | 期望 / 实测 | 结果文件 |",
        "|---|---|---|---|---|---|",
    ]
    mark = {"pass": "✅", "fail": "❌", "stale": "⏳", "unverified": "❔"}
    for row in rows:
        claim = row["claim"]
        metric = claim["metric"]
        actual = row["value"] if row["value"] is not _MISSING else "—"
        expect = json.dumps(claim["expect"], ensure_ascii=False)
        result = claim.get("result_file") or "（命令内联）"
        lines.append(
            f"| {mark.get(row['status'], '?')} | {claim['claim']} | {claim.get('surface', '')} "
            f"| `{metric}` | {expect} / <b>{actual}</b> | `{result}` |"
        )

    lines += [
        "",
        "## 复跑命令",
        "",
        "```bash",
    ]
    for row in rows:
        script = row["claim"].get("script")
        if script:
            lines.append(f"# {row['claim']['id']}")
            lines.append(script)
    lines += ["```", ""]

    failed = [row for row in rows if row["status"] == "fail"]
    if failed:
        lines += ["## 未通过", ""]
        for row in failed:
            lines.append(f"- **{row['claim']['id']}**：{row['detail']}")
        lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rerun", action="store_true", help="先按 script 重跑，再校验")
    ap.add_argument("--strict", action="store_true", help="stale / unverified 也算失败")
    ap.add_argument("--stale-days", type=float, default=7.0)
    ap.add_argument("--out", default=str(ROOT / "docs" / "claim-registry.md"))
    args = ap.parse_args(argv)

    registry = load_claims()
    claims = registry["claims"]
    print(f"共 {len(claims)} 条声明，结果文件过期阈值 {args.stale_days:g} 天\n")

    counts: dict[str, int] = {}
    rows: list[dict[str, Any]] = []
    rerun_cache: dict[str, tuple[bool, str]] = {}
    for claim in claims:
        script = claim.get("script") or ""
        if args.rerun and script:
            # 多条 claim 常常共享同一个脚本（一次产出多个指标）。
            # 按 script 去重，否则同一份 12 分钟的压测会被跑 3 遍。
            if script not in rerun_cache:
                rerun_cache[script] = rerun(claim)
            run_ok, tail = rerun_cache[script]
            if not run_ok:
                rows.append({
                    "claim": claim, "status": "fail", "value": _MISSING,
                    "detail": f"复跑失败：{tail}",
                })
                continue
        value, source = resolve_metric(claim, cached_counts=counts)
        ok, detail = check(value, claim["expect"])
        days = age_days(claim)
        status = "pass" if ok else "fail"
        if ok and days is not None and days > args.stale_days:
            status = "stale"
            detail = f"{detail}；结果文件已 {days:.1f} 天未更新"
        rows.append({
            "claim": claim, "status": status, "value": value,
            "detail": f"{detail}（来源：{source}）",
        })

    width = max(len(row["claim"]["id"]) for row in rows) + 2
    for row in rows:
        mark = {"pass": "OK  ", "fail": "FAIL", "stale": "STALE", "unverified": "?"}[row["status"]]
        value = row["value"] if row["value"] is not _MISSING else "—"
        print(f"{mark}  {row['claim']['id']:<{width}} {value!r:<28} {row['detail']}")

    failed = [row for row in rows if row["status"] == "fail"]
    stale = [row for row in rows if row["status"] == "stale"]
    ledger_written = write_markdown(rows, Path(args.out))
    print(f"\n通过 {len(rows) - len(failed) - len(stale)} / 失败 {len(failed)} / 过期 {len(stale)}")
    print(f"账本：{args.out}" if ledger_written else "账本：未写（docs/ 不存在，校验结果以 stdout 为准）")
    print("（可用 --rerun 按 script 全部重跑；--strict 把过期也算失败）")

    if failed:
        return 1
    if args.strict and stale:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""容量探针：对真实 HTTP 服务做并发采样，报告 P50/P95/P99 与拐点。

为什么单独做它（与 sync_stress 的区别）：
- sync_stress 证明的是「并发下正确性」（版本守卫 0 陈旧覆盖），不是容量；
- 之前 README 里每个性能数字都带着「不作门禁」的免责声明，等于「能扛多少并发」这个问题没有答案。
  这里给一组可复现的真实数字：固定并发档位、固定请求数、记录分位数与错误率，
  并把拐点（P95 增幅突变）算出来。

口径（必须讲清，不能吹）：
- 单机 SQLite + mock LLM + 真 HTTP（uvicorn），不是生产容量；
- 只读端点（/api/health、/api/business/stats）与一次登录，不造写竞态；
- 延迟数字**只报告不卡门禁**（同机抖动 ±40% 是实测事实，卡了必然随机红）；
  门禁只卡「错误率 = 0」与「样本数足够」——这两条不会随机漂。

用法：
    python backend/scripts/capacity_probe.py
    python backend/scripts/capacity_probe.py --json backend/evals/capacity.json
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "backend" / "evals" / "capacity.json"
LEVELS = (1, 4, 8)
REQUESTS = 60  # 每档请求数：足够出分位数，又不会把门禁拖长


def _start(port: int) -> tuple[subprocess.Popen, str]:
    d = ROOT / "data" / "_capacity"
    d.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update({
        "HOST": "127.0.0.1", "PORT": str(port),
        "AUTH_MODE": "demo", "AUTH_ALLOW_INSECURE_SECRET": "1",
        "SQLITE_PATH": str(d / f"capacity-{port}.db"),
        "LLM_MODE": "mock", "LLM_API_KEY": "", "ROUTER_MODE": "rules",
        "REDIS_URL": "",
    })
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "backend" / "run.py")],
        cwd=str(ROOT), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 60
    with httpx.Client(timeout=2.0) as probe:
        while time.time() < deadline:
            try:
                if probe.get(f"{base}/api/health").status_code == 200:
                    return proc, base
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
    proc.terminate()
    raise RuntimeError("容量探针服务 60s 内未就绪")


def _quantile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    idx = min(len(ordered) - 1, int(q * (len(ordered) - 1) + 0.999999))
    return round(ordered[idx] * 1000, 2)


def _sample(base: str, concurrency: int, path: str) -> dict[str, Any]:
    latencies: list[float] = []
    errors: list[str] = []

    def one() -> float | None:
        started = time.perf_counter()
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.get(f"{base}{path}")
            if resp.status_code != 200:
                errors.append(f"{resp.status_code}")
                return None
        except httpx.HTTPError as exc:
            errors.append(type(exc).__name__)
            return None
        return time.perf_counter() - started

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for value in pool.map(lambda _: one(), range(REQUESTS)):
            if value is not None:
                latencies.append(value)

    return {
        "concurrency": concurrency,
        "path": path,
        "requests": REQUESTS,
        "ok": len(latencies),
        "error_rate": round(len(errors) / REQUESTS, 4),
        "errors": errors[:5],
        "p50_ms": _quantile(latencies, 0.50),
        "p95_ms": _quantile(latencies, 0.95),
        "p99_ms": _quantile(latencies, 0.99),
        "mean_ms": round(statistics.fmean(latencies) * 1000, 2) if latencies else 0,
        "rps": round(len(latencies) / max(0.001, sum(latencies)), 1),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default=str(OUT))
    ap.add_argument("--port", type=int, default=8033)
    args = ap.parse_args(argv)

    proc, base = _start(args.port)
    try:
        rows = []
        for path in ("/api/health", "/api/business/stats?days=1"):
            for level in LEVELS:
                rows.append(_sample(base, level, path))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    health_rows = [r for r in rows if r["path"] == "/api/health"]
    p95_by_level = [r["p95_ms"] for r in health_rows]
    inflection = None
    if len(p95_by_level) >= 2:
        baseline = max(1.0, p95_by_level[0])
        for idx in range(1, len(p95_by_level)):
            if p95_by_level[idx] / baseline >= 1.5:
                inflection = health_rows[idx]["concurrency"]
                break

    payload = {
        "levels": list(LEVELS),
        "requests_per_level": REQUESTS,
        "rows": rows,
        "p95_inflection_concurrency": inflection,
        # 命名汇总：账本断言读它，不读 rows[5] 这种靠顺序的下标
        "stats_p95_ms_at_8": next(
            (r["p95_ms"] for r in rows
             if r["path"] == "/api/business/stats?days=1" and r["concurrency"] == 8),
            0,
        ),
        "all_ok": all(r["error_rate"] == 0 and r["ok"] == REQUESTS for r in rows),
        "note": (
            "单机 SQLite + mock LLM + uvicorn 的容量基线，不是生产容量承诺。"
            "延迟只报告不设阈值（同机抖动会影响 P95）；门禁只卡错误率与样本数。"
        ),
    }
    target = Path(args.json)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    for row in rows:
        print(f"{row['path']:<30} c={row['concurrency']}  "
              f"p50={row['p50_ms']:>7}ms  p95={row['p95_ms']:>7}ms  "
              f"p99={row['p99_ms']:>7}ms  err={row['error_rate']}")
    print(f"P95 拐点并发数：{inflection or '未出现（<=1.5x）'}")
    print(f"结果：{target}")
    return 0 if payload["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

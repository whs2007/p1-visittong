"""依赖故障演练：断 Redis / 断 DB / 开 STRICT_DEGRADE，看系统怎么反应。

为什么需要它（和 chaos_resume 的区别）：
- chaos_resume 杀的是自己的进程，证明「副作用恰好一次」；
- 这个脚本杀的是**依赖**：Redis 连不上时会话锁要降级到内存锁，核心链路仍可用；
  STRICT_DEGRADE=1 时关键降级必须 fail-closed 拒绝启动；DB 不可用时
  /api/health 必须说 degraded 而不是谎报 ok。
这三条是「生产出事时能不能说得清」的证据，之前只有代码没有实测。

用法：
    python backend/scripts/chaos_dependencies.py
    python backend/scripts/chaos_dependencies.py --json backend/evals/chaos_dependencies.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


def _settings(tmp: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "sqlite_path": str(tmp / "chaos.db"),
        # 指向一个绝不存在的 Redis：连接会立即失败，触发内存锁降级
        "redis_url": "redis://127.0.0.1:63999/0",
        "llm_mode": "mock",
        "seed_demo": True,
        "auth_mode": "strict",
        "auth_secret": "local-chaos-only-not-for-deployment-32chars",
    }
    values.update(overrides)
    return Settings(**values)


def _health(client: TestClient) -> dict[str, Any]:
    resp = client.get("/api/health")
    return resp.json() if resp.status_code == 200 else {"status_code": resp.status_code}


def _login(client: TestClient, settings: Settings) -> dict[str, str]:
    token = client.post(
        "/api/auth/login",
        json={"user_id": "sales-001", "password": settings.demo_password},
    ).json().get("token")
    return {"Authorization": f"Bearer {token}"} if token else {}


def run(tmp: Path) -> dict[str, Any]:
    results: dict[str, Any] = {}

    # 1) Redis 断连：必须降级到 memory 后端，且核心链路仍可用
    s1 = _settings(tmp / "redis-down")
    (tmp / "redis-down").mkdir(parents=True, exist_ok=True)
    with TestClient(create_app(s1)) as client:
        h = _health(client)
        headers = _login(client, s1)
        plans = client.get("/api/plans", headers=headers)
        session = client.post("/api/sessions", json={"title": "chaos"}, headers=headers)
        results["redis_down"] = {
            "health_status": h.get("status"),
            "redis_backend": h.get("redis"),
            "redis_reason_present": bool(h.get("redis_reason")),
            "login_ok": bool(headers),
            "plans_readable": plans.status_code == 200,
            "session_creatable": session.status_code in (200, 201),
            "note": "redis 断连 → 内存锁降级，功能可用但多实例语义不成立",
        }

    # 2) STRICT_DEGRADE=1：有 critical 降级（配了 Redis 但连不上）必须拒绝启动
    s2 = _settings(tmp / "strict", strict_degrade=True)
    (tmp / "strict").mkdir(parents=True, exist_ok=True)
    try:
        with TestClient(create_app(s2)):
            strict_refused = False
            strict_error = ""
    except Exception as exc:  # noqa: BLE001 - 这里期望它抛
        strict_refused = "STRICT_DEGRADE" in str(exc)
        strict_error = str(exc)[:200]
    results["strict_degrade"] = {
        "refused_start": strict_refused,
        "error": strict_error,
        "note": "fail-closed：关键降级不允许在严苛模式下静默启动",
    }

    # 3) DB 不可读：health 必须说 degraded，不能谎报 ok
    s3 = _settings(tmp / "db-down")
    (tmp / "db-down").mkdir(parents=True, exist_ok=True)
    with TestClient(create_app(s3)) as client:
        broken = str(tmp / "db-down" / "chaos.db")
        db = client.app.state.ctx.db  # noqa: SLF001 - 演练脚本显式构造故障
        original = getattr(db, "path", None)
        try:
            # 把库路径换成一个父目录不存在的地址：connect 会抛错而不是建空库
            db.path = str(tmp / "db-down" / "missing-dir" / "nope.db")
            h3 = _health(client)
        finally:
            if original is not None:
                db.path = original
        results["db_down"] = {
            "health_status": h3.get("status"),
            "health_db": h3.get("db"),
            "note": f"原始库文件 {broken} 存在；这里注入的是不可达路径， health 必须降级",
        }

    ok = (
        results["redis_down"]["redis_backend"] == "memory"
        and results["redis_down"]["login_ok"]
        and results["redis_down"]["plans_readable"]
        and results["redis_down"]["session_creatable"]
        and results["strict_degrade"]["refused_start"]
        and results["db_down"]["health_status"] == "degraded"
    )
    return {"scenarios": results, "all_ok": ok,
            "note": "依赖故障注入实测；Redis 用不可达端口，DB 用不可达路径，不碰真实实例"}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default=str(ROOT / "backend" / "evals" / "chaos_dependencies.json"))
    args = ap.parse_args(argv)
    os.environ.setdefault("AUTH_ALLOW_INSECURE_SECRET", "1")
    tmp = ROOT / "backend" / "data" / "_chaos_deps" / uuid.uuid4().hex
    tmp.mkdir(parents=True, exist_ok=True)

    payload = run(tmp)
    target = Path(args.json)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload["scenarios"], ensure_ascii=False, indent=2))
    print(f"全部符合预期：{payload['all_ok']}；结果：{target}")
    return 0 if payload["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""业务结果基线：跑 20 次完整业务链，输出真实成功率（docs/16 N10/N11）。

为什么需要它：
- 既有的 25 用例 × 5 轮通过率 1.0 证明的是「行为没被改坏」，不是「业务变好」；
- 行业数据称纯自主 Agent 多轮任务成功率约 35%，单轮单 Skill 设计虽然回避了
  长链路误差，但"整条链能跑通吗"必须有数字；
- 20 次采样给不出统计显著性，只建立基线。不宣称提升 X%。

链路（与 claims.json 的声明逐字对齐，docs/18 审计后补齐）：
  建计划 → 签到 → 同意 → 上传分片 → 转写 → 纪要核准 → 生成待办
  → 写日志 → 签退（算有效性）→ 提醒扫描 → 待办核销。

上一版脚本只跑「同意→上传→转写→核准→提醒」5 步，账本却宣称 8 步——
审计把这条列为"声明与实现不符"。现在链路走到签退与核销，数字才对得上名字。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
sys.path.insert(0, str(BACKEND))

from app.config import Settings  # noqa: E402
from app.domain.db import Database  # noqa: E402
from app.main import create_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

RUNS = 20
OUT = BACKEND / "evals" / "business_baseline.json"
CUSTOMER = "c_byte"
STORE = "st_byte_zgc"


def _settings(tmp: Path) -> Settings:
    return Settings(
        sqlite_path=str(tmp / "baseline.db"),
        redis_url="redis://127.0.0.1:1/0",
        llm_mode="mock",
        seed_demo=True,
        auth_mode="strict",
        audio_dir=str(tmp / "audio"),
        audio_cleanup_on_complete=True,
        min_visit_minutes=0,
    )


def _login(client: TestClient, settings: Settings, user: str = "sales-001") -> dict[str, str]:
    token = client.post(
        "/api/auth/login",
        json={"user_id": user, "password": settings.demo_password},
    ).json().get("token")
    return {"Authorization": f"Bearer {token}"} if token else {}


def _store_coords(settings: Settings) -> tuple[float, float]:
    """门店坐标从库里读：基线要跑服务端距离，不能靠自报值绕过。"""
    db = Database(settings.sqlite_path, settings.demo_password)
    store = db.get_store(STORE) or {}
    return float(store.get("lng") or 0), float(store.get("lat") or 0)


def _tool(client: TestClient, headers: dict, session_id: str, name: str,
          args: dict) -> dict:
    resp = client.post(
        "/api/runtime/tool",
        json={"session_id": session_id, "tool": name, "args": args},
        headers=headers,
    )
    return {"status": resp.status_code, "body": resp.json() if resp.content else {}}


def run_chain(client: TestClient, settings: Settings, headers: dict, idx: int) -> dict:
    """跑一次全链，返回每一步的 ok/fail 与失败原因。"""
    upload_id = f"base-{idx}"
    steps: dict[str, bool] = {}
    failures: list[str] = []

    def step(name: str, ok: bool, detail: str = "") -> bool:
        steps[name] = ok
        if not ok:
            failures.append(f"{name}:{detail or 'failed'}")
        return ok

    # 1) 计划：每次跑一条新计划，避免 FSM 状态复用
    planned_at = (datetime.now() + timedelta(minutes=idx + 1)).replace(
        second=0, microsecond=0
    ).isoformat(timespec="seconds")
    created = client.post(
        "/api/plans",
        json={"customer_id": CUSTOMER, "planned_at": planned_at,
              "store_id": STORE, "topic": f"基线拜访 {idx}"},
        headers=headers,
    )
    if not step("plan", created.status_code in (200, 201), str(created.status_code)):
        return _pack(steps, failures)
    plan_id = created.json()["plan"]["plan_id"]

    session = client.post("/api/sessions", json={"title": f"baseline-{idx}"}, headers=headers)
    if not step("session", session.status_code in (200, 201), str(session.status_code)):
        return _pack(steps, failures)
    session_id = session.json()["session_id"]

    # 2) 签到：用门店坐标作为设备坐标，走服务端距离（0 米）
    lng, lat = _store_coords(settings)
    signed = _tool(client, headers, session_id, "checkin",
                   {"plan_id": plan_id, "lng": lng, "lat": lat})
    # /api/runtime/tool 的终态是扁平结构：{"status": "ok", ...}
    checkin_ok = signed["status"] == 200 and signed["body"].get("status") == "ok"
    if not step("checkin", checkin_ok, str(signed["status"])):
        return _pack(steps, failures)

    # 3) 录音合规链路
    if not step("consent", client.post(
        f"/api/audio/{upload_id}/consent", json={"granted": True}, headers=headers
    ).status_code == 200):
        return _pack(steps, failures)
    if not step("upload", client.post(
        f"/api/audio/{upload_id}/chunk?seq=0",
        files={"file": ("a.bin", "客户说下周提供报价".encode(), "application/octet-stream")},
        headers=headers,
    ).status_code == 200):
        return _pack(steps, failures)
    if not step("transcribe", client.post(
        f"/api/audio/{upload_id}/complete", json={}, headers=headers
    ).status_code == 200):
        return _pack(steps, failures)

    confirmed = client.post(
        f"/api/audio/{upload_id}/confirm", json={"plan_id": plan_id}, headers=headers
    )
    if not step("confirm", confirmed.status_code == 200, str(confirmed.status_code)):
        return _pack(steps, failures)
    todos = confirmed.json().get("todos") or []
    step("todo_generated", bool(todos), "empty")
    step("todo_title_nonempty", bool(todos and todos[0].get("title")), "empty")

    # 4) 日志 → 签退（签退时按事件派生 SOP，判定有效性）
    logged = _tool(client, headers, session_id, "save_visit_log",
                   {"plan_id": plan_id, "summary": "客户认可方案，下周提供试用账号"})
    step("log", logged["status"] == 200 and logged["body"].get("status") == "ok")

    out = _tool(client, headers, session_id, "checkout", {"plan_id": plan_id})
    step("checkout", out["status"] == 200 and out["body"].get("status") == "ok")

    eff = client.get(f"/api/plans/{plan_id}/effectiveness", headers=headers)
    snapshot = (eff.json().get("effectiveness") or {}) if eff.status_code == 200 else {}
    step("effective", bool(snapshot.get("effective")))

    # 5) 提醒扫描 + 待办核销（闭环最后一环）
    dispatched = client.post("/api/todos/dispatch", headers=headers)
    step("dispatch_endpoint", dispatched.status_code == 200, str(dispatched.status_code))
    if todos:
        done = client.patch(
            f"/api/todos/{todos[0]['todo_id']}", json={"status": "done"}, headers=headers
        )
        step("todo_completed", done.status_code == 200, str(done.status_code))
    else:
        step("todo_completed", False, "no_todo")
    return _pack(steps, failures)


def _pack(steps: dict, failures: list[str]) -> dict:
    return {"steps": steps, "ok": all(steps.values()), "failures": failures}


def main() -> int:
    # 独立脚本不加载 pytest conftest，需自行满足启动安全检查。
    # 这是本地基线的临时密钥，不是生产凭证。
    import os

    os.environ.setdefault("AUTH_SECRET", "local-baseline-only-not-for-deployment-32chars")
    # 不用 TemporaryDirectory：宿主对批量删除有保护（WinError 5），
    # 且项目约定测试/基线目录落在 data/ 下不清理（.gitignore 已覆盖）。
    import uuid

    d = BACKEND / "data" / "_baseline" / uuid.uuid4().hex
    d.mkdir(parents=True, exist_ok=True)
    runs: list[dict] = []
    settings = _settings(d)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        if not headers:
            print("登录失败，无法跑基线")
            return 1
        for i in range(RUNS):
            runs.append(run_chain(client, settings, headers, i))

        # 读模型校验：看板与导出必须能读到刚才写的 20 次拜访。
        # 这两个数不是"功能存在"的证据，是"写进去的数据能被业务视图读到"的证据——
        # 之前的教训是接口 200 但口径算错（docs/20 §4 卡点 21）。
        stats = client.get("/api/business/stats?days=1", headers=headers)
        stats_body = stats.json() if stats.status_code == 200 else {}
        export = client.get("/api/export/visits.csv", headers=headers)
        export_rows = int(export.headers.get("x-export-rows", 0)) if export.status_code == 200 else 0

        # 主数据停用闸门：停用后建计划必须被拒（409），而不是"看起来停用了、
        # 实际还能挂计划"。这条规则靠单测也能证明，但放进基线是为了让它和
        # 业务链路一起跑——只测单点的规则，容易被后续改动悄悄绕开。
        guard_ok = False
        guard = client.post(
            "/api/customers", json={"name": "基线停用客户"}, headers=headers
        )
        if guard.status_code == 200:
            guard_id = guard.json()["customer"]["customer_id"]
            client.post(f"/api/customers/{guard_id}/disable", headers=headers)
            blocked = client.post(
                "/api/plans",
                json={"customer_id": guard_id, "planned_at": "2026-12-25T10:00:00"},
                headers=headers,
            )
            guard_ok = blocked.status_code == 409
        # 团队下钻：主管视角必须有排行行，且行内之和等于总量（口径一致性）
        manager_headers = _login(client, settings, "manager-001")
        team = client.get("/api/business/stats?days=1", headers=manager_headers)
        team_body = team.json() if team.status_code == 200 else {}
        by_owner = team_body.get("by_owner") or []
        breakdown_ok = bool(by_owner) and sum(r["plans"] for r in by_owner) == int(
            (team_body.get("plans") or {}).get("total") or -1
        )

        # 区域下钻：与 team_breakdown 同一条原则——行之和必须等于总量。
        # 空 region 归「未分组」也是为了让这条等式成立，否则一有门店没填区域就少一块。
        by_region = team_body.get("by_region") or []
        region_ok = bool(by_region) and sum(r["plans"] for r in by_region) == int(
            (team_body.get("plans") or {}).get("total") or -1
        )

        # 归属转移：建客户 → 建两条未完成计划 → 转给另一个销售。
        # 校验的不是"接口 200"，而是"计划真的换了负责人、客户归属真的变了"。
        transfer_ok = 0
        db = Database(settings.sqlite_path, settings.demo_password)
        db._exec(  # noqa: SLF001 - 基线自己造一个可转移的目标销售
            "INSERT OR REPLACE INTO users (user_id,name,role,region,created_at)"
            " VALUES (?,?,?,?,?)",
            ("sales-002", "王强", "sales", "北京", "2026-01-01T00:00:00"),
        )
        transfer_customer = client.post(
            "/api/customers", json={"name": "基线转移客户"}, headers=headers
        )
        if transfer_customer.status_code == 200:
            transfer_id = transfer_customer.json()["customer"]["customer_id"]
            for hour in (10, 14):
                client.post(
                    "/api/plans",
                    json={"customer_id": transfer_id,
                          "planned_at": f"2026-12-25T{hour:02d}:00:00"},
                    headers=headers,
                )
            moved = client.post(
                f"/api/customers/{transfer_id}/transfer",
                json={"to_owner_id": "sales-002", "reason": "baseline"},
                headers=manager_headers,
            )
            moved_body = moved.json() if moved.status_code == 200 else {}
            if (
                moved_body.get("moved_count") == 2
                and (moved_body.get("customer") or {}).get("owner_id") == "sales-002"
            ):
                transfer_ok = 1

        # 批量导入：一行新增、一行同名跳过。部分成功是设计意图，不是容错兜底。
        imported = client.post(
            "/api/import/customers.csv",
            files={"file": (
                "customers.csv",
                "name,alias,brand\n基线导入客户,基线,CSV\n字节跳动,字节,互联网\n".encode(),
                "text/csv",
            )},
            headers=headers,
        )
        import_body = imported.json() if imported.status_code == 200 else {}
        import_ok = (
            import_body.get("created") == 1 and import_body.get("skipped") == 1
        )

        # 纪要字段级 diff：最后一次录音的草稿(v1) 对核准版(v2)，必须能报出改动。
        # 只验"能报出改动"，不验具体字段——字段随人工修正而变，写死会变成假绿。
        last_upload = f"base-{RUNS - 1}"
        diff = client.get(
            f"/api/audio/{last_upload}/minutes/diff?from_version=1",
            headers=headers,
        )
        diff_body = diff.json() if diff.status_code == 200 else {}
        diff_ok = bool(diff_body.get("changed")) and int(
            diff_body.get("change_count") or 0
        ) >= 1

        # 通知队列：20 轮里每轮都 dispatch 过，队列里必须有 pending。
        # 这条是 v0.15 的回归锁——until 用空格格式时，扫描永远扫不到待办，
        # 但端点一直返回 200，只有"队列里到底有没有东西"能揭穿它。
        notices = client.get("/api/notifications?status=pending", headers=manager_headers)
        notices_body = notices.json() if notices.status_code == 200 else {}
        pending_notifications = notices_body.get("notifications") or []
        notification_ok = bool(pending_notifications)

    total = len(runs)
    full = sum(1 for r in runs if r["ok"])
    step_names = runs[0]["steps"].keys() if runs else []
    per_step = {
        name: sum(1 for r in runs if r["steps"].get(name)) for name in step_names
    }
    failure_reasons: dict[str, int] = {}
    for r in runs:
        for f in r["failures"]:
            failure_reasons[f] = failure_reasons.get(f, 0) + 1

    def rate(name: str) -> float:
        return round(per_step.get(name, 0) / total, 4) if total else 0

    payload = {
        "runs": total,
        "full_chain_success": full,
        "full_chain_success_rate": round(full / total, 4) if total else 0,
        "per_step_success": per_step,
        "todo_generation_accuracy_proxy": rate("todo_generated"),
        "dispatch_endpoint_ok_rate": rate("dispatch_endpoint"),
        # 核销率：待办从"生成"到"被关掉"的比例。只证明闭环能走通，
        # 不是真实业务里的核销率（没有真实销售执行）。
        "todo_completion_rate": rate("todo_completed"),
        # 有效性判定一致率：完整走完 SOP 的拜访应当判为有效。
        "visit_effective_rate": rate("effective"),
        # 看板读到的计划数（含 3 条种子计划，所以是 >= RUNS）
        "stats_plans_total": int((stats_body.get("plans") or {}).get("total") or 0),
        "stats_effective_total": int((stats_body.get("effectiveness") or {}).get("total") or 0),
        # 导出行数（含种子计划）
        "export_rows": export_rows,
        # 停用闸门：停用客户后建计划被拒 = 1（不是 0/1 的猜测，是真实请求结果）
        "disabled_guard_ok": 1 if guard_ok else 0,
        # 团队下钻口径一致性：排行行之和 == 总量
        "team_breakdown_ok": 1 if breakdown_ok else 0,
        "team_breakdown_rows": len(by_owner),
        # 区域下钻口径一致性：区域行之和 == 总量
        "region_breakdown_ok": 1 if region_ok else 0,
        "region_breakdown_rows": len(by_region),
        # 归属转移：客户真换了人、未完成计划真跟着走
        "transfer_ok": transfer_ok,
        # 批量导入：部分成功（新增 1 / 跳过 1）
        "import_ok": 1 if import_ok else 0,
        # 纪要字段级 diff：能报出 v1→v2 的具体改动
        "minutes_diff_ok": 1 if diff_ok else 0,
        "minutes_diff_change_count": int(diff_body.get("change_count") or 0),
        # 通知队列：written ≠ delivered——扫描后队列里必须真有 pending 记录
        "notification_pending_ok": 1 if notification_ok else 0,
        "notification_pending_count": len(pending_notifications),
        "failure_reasons": failure_reasons,
        "note": "本地 mock 后端 20 次采样；无对照组、无统计显著性，不是生产指标。",
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"全链成功 {full}/{total}，结果：{OUT}")
    if failure_reasons:
        print("失败形态：", failure_reasons)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

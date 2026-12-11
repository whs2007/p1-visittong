"""业务完整性：看板聚合、主数据、待办视图与批量核销、导出（v0.12）。

这一轮补的都是"业务方每天会用、但之前没有入口"的东西：
- 主管看不到业务指标（只有技术指标）；
- 客户/门店只有种子，新客户录不进来，门店可以挂到别人客户下；
- 待办只有"今天"一个视图，核销只能一条条点；
- 没有任何导出，主管要报表只能截图。

测试重点不在"接口返回 200"，而在口径与权限：
逾期是派生还是存储、核销率的分母是谁、越权是整批失败还是逐条失败。
"""
from __future__ import annotations

import app.skills.tools  # noqa: F401
from app.config import Settings
from app.domain.db import Database
from app.main import create_app
from fastapi.testclient import TestClient


def _settings(tmp_path, **overrides) -> Settings:
    base = dict(
        sqlite_path=str(tmp_path / "biz.db"),
        redis_url="redis://127.0.0.1:1/0",
        llm_mode="mock",
        seed_demo=True,
        auth_mode="strict",
        audio_dir=str(tmp_path / "audio"),
        min_visit_minutes=0,
    )
    base.update(overrides)
    return Settings(**base)


def _today_at(hour: int) -> str:
    from datetime import date, datetime
    return datetime.combine(date.today(), datetime.min.time()).replace(hour=hour).isoformat()


def _login(client: TestClient, settings: Settings, user: str = "sales-001") -> dict[str, str]:
    token = client.post(
        "/api/auth/login",
        json={"user_id": user, "password": settings.demo_password},
    ).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def _run_tool(client, headers, session_id: str, name: str, args: dict) -> dict:
    resp = client.post(
        "/api/runtime/tool",
        json={"session_id": session_id, "tool": name, "args": args},
        headers=headers,
    )
    return {"code": resp.status_code, "body": resp.json() if resp.content else {}}


def _visit(client, headers, plan_id: str, db_path: str, store_id: str = "st_byte_zgc") -> None:
    """走一次真实签到→日志→签退，让有效性快照落库。"""
    session_id = client.post("/api/sessions", json={"title": "t"}, headers=headers).json()["session_id"]
    store = Database(db_path).get_store(store_id)
    assert _run_tool(client, headers, session_id, "checkin", {
        "plan_id": plan_id, "lng": float(store["lng"]), "lat": float(store["lat"]),
    })["body"].get("status") == "ok"
    assert _run_tool(client, headers, session_id, "save_visit_log", {
        "plan_id": plan_id, "summary": "聊了方案",
    })["body"].get("status") == "ok"
    assert _run_tool(client, headers, session_id, "checkout", {
        "plan_id": plan_id,
    })["body"].get("status") == "ok"


def test_business_stats_shape_from_seed(tmp_path):
    """种子数据下：3 条今日计划、4 条待办、没有签到 → 有效率必须是 0 而不是 None。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        data = client.get("/api/business/stats", headers=headers).json()
        assert data["scope"] == "self"
        assert data["plans"]["total"] == 3
        assert data["plans"]["planned"] == 3
        assert data["visits"]["checkins"] == 0
        assert data["todos"]["open"] == 4
        assert data["todos"]["completion_rate"] == 0.0
        # 没有判定过任何拜访时，分母为 0，比率给 0 而不是抛异常
        assert data["effectiveness"]["total"] == 0
        assert data["effectiveness"]["rate"] == 0.0


def test_business_stats_reflects_visit_and_scope(tmp_path):
    """签退后有效率变 1.0；主管视角能看到别人新建的计划。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        sales = _login(client, settings)
        manager = _login(client, settings, "manager-001")
        # SOP 默认含 minutes，补一条已核准纪要，否则这次拜访会被判"缺纪要"——
        # 那属于有效性判定的正常结果，不是看板算错。
        Database(settings.sqlite_path).save_minutes(
            upload_id="u-biz", status="confirmed",
            payload={"title": "方案沟通", "summary": "客户认可"}, plan_id="p_demo_1",
        )
        _visit(client, sales, "p_demo_1", settings.sqlite_path)

        data = client.get("/api/business/stats", headers=sales).json()
        assert data["visits"]["checkins"] == 1
        assert data["visits"]["checked_in_plans"] == 1
        assert data["visits"]["with_log"] == 1
        assert data["effectiveness"]["total"] == 1
        assert data["effectiveness"]["effective"] == 1
        assert data["effectiveness"]["rate"] == 1.0

        # 主管自己建一条计划：主管视角 +1，销售视角不变
        created = client.post("/api/plans", json={
            "customer_id": "c_byte", "store_id": "st_byte_zgc",
            "planned_at": _today_at(10), "topic": "主管代访",
        }, headers=manager)
        assert created.status_code == 200
        assert client.get("/api/business/stats?days=30", headers=manager).json()["plans"]["total"] == 4
        assert client.get("/api/business/stats?days=30", headers=sales).json()["plans"]["total"] == 3


def test_customer_create_dedup_and_validation(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        created = client.post("/api/customers", json={"name": "新客户甲", "alias": "甲"}, headers=headers)
        assert created.status_code == 200
        assert created.json()["customer"]["owner_id"] == "sales-001"

        dup = client.post("/api/customers", json={"name": "新客户甲"}, headers=headers)
        assert dup.status_code == 409
        assert dup.json()["code"] == "CUSTOMER_DUPLICATED"

        empty = client.post("/api/customers", json={"name": "   "}, headers=headers)
        assert empty.status_code == 400

        listed = client.get("/api/customers", headers=headers).json()["customers"]
        assert any(c["name"] == "新客户甲" for c in listed)
        # 列表带门店数，前端不用再逐客户请求
        assert all("store_count" in c for c in listed)


def test_customer_list_scope_manager_sees_all(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        manager = _login(client, settings, "manager-001")
        sales = _login(client, settings)
        client.post("/api/customers", json={"name": "主管客户"}, headers=manager)
        assert len(client.get("/api/customers", headers=sales).json()["customers"]) == 4
        assert len(client.get("/api/customers", headers=manager).json()["customers"]) == 5


def test_store_create_validation_and_duplicate(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        ok = client.post("/api/stores", json={
            "customer_id": "c_byte", "name": "测试新店", "address": "望京 SOHO",
            "lng": 116.48, "lat": 39.99,
        }, headers=headers)
        assert ok.status_code == 200
        assert ok.json()["store"]["customer_id"] == "c_byte"

        dup = client.post("/api/stores", json={"customer_id": "c_byte", "name": "测试新店"}, headers=headers)
        assert dup.status_code == 409
        assert dup.json()["code"] == "STORE_DUPLICATED"

        bad_lng = client.post("/api/stores", json={
            "customer_id": "c_byte", "name": "越界店", "lng": 999,
        }, headers=headers)
        assert bad_lng.status_code == 400
        assert bad_lng.json()["code"] == "INVALID_STORE"

        missing = client.post("/api/stores", json={"customer_id": "c_none", "name": "x"}, headers=headers)
        assert missing.status_code == 404


def test_plan_rejects_store_of_other_customer(tmp_path):
    """门店必须属于该客户：否则会在 A 客户门店签到、记到 B 客户名下。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        resp = client.post("/api/plans", json={
            "customer_id": "c_byte", "store_id": "st_ali_xixi",
            "planned_at": "2026-12-12T10:00:00",
        }, headers=headers)
        assert resp.status_code == 400
        assert resp.json()["code"] == "STORE_CUSTOMER_MISMATCH"

        unknown = client.post("/api/plans", json={
            "customer_id": "c_byte", "store_id": "st_none",
            "planned_at": "2026-12-12T10:00:00",
        }, headers=headers)
        assert unknown.json()["code"] == "STORE_NOT_FOUND"


def test_plan_update_rejects_foreign_store(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        resp = client.patch("/api/plans/p_demo_1", json={"store_id": "st_ali_xixi"}, headers=headers)
        assert resp.status_code == 400
        assert resp.json()["code"] == "STORE_CUSTOMER_MISMATCH"


def test_plan_create_forbidden_for_other_owner(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        manager = _login(client, settings, "manager-001")
        sales = _login(client, settings)
        customer_id = client.post(
            "/api/customers", json={"name": "主管专属客户"}, headers=manager
        ).json()["customer"]["customer_id"]
        resp = client.post("/api/plans", json={
            "customer_id": customer_id, "planned_at": _today_at(10),
        }, headers=sales)
        assert resp.status_code == 403


def test_todos_status_views_and_overdue_derivation(tmp_path):
    """逾期是派生视图：open + due_at < 今天，不落成 status。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        db = Database(settings.sqlite_path, settings.demo_password)
        db.create_todo(todo_id="t_overdue", owner_id="sales-001", title="昨天的承诺",
                       due_at="2020-01-01T10:00:00", plan_id=None)

        overdue = client.get("/api/todos?date=all&status=overdue", headers=headers).json()
        ids = [t["todo_id"] for t in overdue["todos"]]
        assert "t_overdue" in ids
        assert all(t["status"] == "open" for t in overdue["todos"])

        open_all = client.get("/api/todos?date=all&status=open", headers=headers).json()
        assert len(open_all["todos"]) == 5

        done = client.get("/api/todos?date=all&status=done", headers=headers).json()
        assert done["todos"] == []

        bad = client.get("/api/todos?status=whatever", headers=headers)
        assert bad.status_code == 400


def test_batch_complete_reports_per_item(tmp_path):
    """批量核销逐条返回：一条越权不能让整批回滚。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        db = Database(settings.sqlite_path, settings.demo_password)
        db.create_todo(todo_id="t_mgr", owner_id="manager-001", title="主管的待办",
                       due_at="2026-12-12T10:00:00", plan_id=None)

        resp = client.post("/api/todos/batch-complete", json={
            "todo_ids": ["todo_1", "t_missing", "t_mgr", "todo_1"],
        }, headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["succeeded"] == ["todo_1"]
        assert body["count"] == 1
        reasons = {f["todo_id"]: f["reason"] for f in body["failed"]}
        assert reasons == {"t_missing": "not_found", "t_mgr": "forbidden"}

        # 幂等：重复核销不报错
        again = client.post("/api/todos/batch-complete", json={"todo_ids": ["todo_1"]}, headers=headers)
        assert again.json()["succeeded"] == ["todo_1"]
        assert db.get_todo("todo_1")["status"] == "done"
        assert db.get_todo("todo_1")["completed_at"]


def test_batch_complete_limits(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        assert client.post("/api/todos/batch-complete", json={"todo_ids": []},
                           headers=headers).status_code == 400
        too_many = [f"t{i}" for i in range(101)]
        assert client.post("/api/todos/batch-complete", json={"todo_ids": too_many},
                           headers=headers).status_code == 400


def test_export_csv_has_bom_and_rows(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        resp = client.get("/api/export/visits.csv", headers=headers)
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/csv")
        assert resp.headers["x-export-rows"] == "3"
        text = resp.content.decode("utf-8")
        assert text.startswith("\ufeff")  # Excel 打开中文不乱码
        lines = [line for line in text.strip().splitlines() if line]
        assert lines[0].lstrip("\ufeff").startswith("计划ID")
        assert any("字节跳动" in line for line in lines[1:])
        assert len(lines) == 4  # 表头 + 3 条种子计划


def test_export_scope_and_invalid_range(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        sales = _login(client, settings)
        manager = _login(client, settings, "manager-001")
        client.post("/api/plans", json={
            "customer_id": "c_byte", "store_id": "st_byte_zgc",
            "planned_at": _today_at(10), "topic": "主管代访",
        }, headers=manager)
        assert client.get("/api/export/visits.csv", headers=sales).headers["x-export-rows"] == "3"
        assert client.get("/api/export/visits.csv", headers=manager).headers["x-export-rows"] == "4"

        assert client.get("/api/export/visits.csv?from_date=bad", headers=sales).status_code == 400
        assert client.get(
            "/api/export/visits.csv?from_date=2026-12-12&to_date=2026-12-01", headers=sales
        ).status_code == 400

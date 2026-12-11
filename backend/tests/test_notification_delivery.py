"""通知投递状态机、计划分页、归档候选（v0.15）。

这三项是 v0.14 收口后暴露出来的"新边界"：
- 主管能看全量计划了，那"一次返回几千行"就必须有分页；
- outbox 一直写 `status='sent'`，等于系统替短信/企微签收——必须改成
  pending → (ack) → sent/failed 的状态机；
- 软删做了，但"停用很久的数据要不要归档"没有任何可见性。

测试重点：written ≠ delivered（默认 pending）、ack 幂等、失败可重试、
归档报告只读、分页 has_more 在"刚好整页"时不误判。
"""
from __future__ import annotations

import app.skills.tools  # noqa: F401
from app.config import Settings
from app.main import create_app
from fastapi.testclient import TestClient


def _settings(tmp_path, **overrides) -> Settings:
    base = dict(
        sqlite_path=str(tmp_path / "notify.db"),
        redis_url="redis://127.0.0.1:1/0",
        llm_mode="mock",
        seed_demo=True,
        auth_mode="strict",
        audio_dir=str(tmp_path / "audio"),
        min_visit_minutes=0,
    )
    base.update(overrides)
    return Settings(**base)


def _login(client: TestClient, settings: Settings, user: str = "sales-001") -> dict[str, str]:
    token = client.post(
        "/api/auth/login",
        json={"user_id": user, "password": settings.demo_password},
    ).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_dispatch_creates_pending_then_ack(tmp_path):
    """提醒扫描只产生"待投递"，送达与否必须由回调决定。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        sales = _login(client, settings)
        manager = _login(client, settings, "manager-001")
        dispatched = client.post("/api/todos/dispatch", headers=sales)
        assert dispatched.status_code == 200

        pending = client.get("/api/notifications?status=pending", headers=manager).json()
        assert pending["notifications"], "种子有待办，扫描后必须有待投递通知"
        first = pending["notifications"][0]
        assert first["status"] == "pending"
        assert int(first["attempts"]) == 0
        assert first["delivered_at"] is None

        ack = client.post(
            f"/api/notifications/{first['id']}/ack",
            json={"delivered": True},
            headers=manager,
        )
        assert ack.status_code == 200
        body = ack.json()
        assert body["changed"] is True
        assert body["notification"]["status"] == "sent"
        assert body["notification"]["delivered_at"]
        assert int(body["notification"]["attempts"]) == 1

        # 重复回调：不重复累加、不把成功改成失败
        again = client.post(
            f"/api/notifications/{first['id']}/ack",
            json={"delivered": False, "error": "late callback"},
            headers=manager,
        )
        assert again.json()["changed"] is False
        assert again.json()["notification"]["status"] == "sent"
        assert int(again.json()["notification"]["attempts"]) == 1


def test_failed_delivery_can_retry(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        sales = _login(client, settings)
        manager = _login(client, settings, "manager-001")
        client.post("/api/todos/dispatch", headers=sales)
        item = client.get("/api/notifications", headers=manager).json()["notifications"][0]

        failed = client.post(
            f"/api/notifications/{item['id']}/ack",
            json={"delivered": False, "error": "smtp 550"},
            headers=manager,
        ).json()
        assert failed["notification"]["status"] == "failed"
        assert "smtp 550" in (failed["notification"]["last_error"] or "")
        assert int(failed["notification"]["attempts"]) == 1

        retried = client.post(
            f"/api/notifications/{item['id']}/ack",
            json={"delivered": True},
            headers=manager,
        ).json()
        assert retried["notification"]["status"] == "sent"
        assert int(retried["notification"]["attempts"]) == 2


def test_notifications_are_manager_only_and_404_on_unknown(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        sales = _login(client, settings)
        manager = _login(client, settings, "manager-001")
        denied = client.get("/api/notifications", headers=sales)
        assert denied.status_code == 403
        assert denied.json()["code"] == "MANAGER_ONLY"
        missing = client.post(
            "/api/notifications/999999/ack", json={"delivered": True}, headers=manager
        )
        assert missing.status_code == 404
        assert missing.json()["code"] == "NOTIFICATION_NOT_FOUND"


def test_archive_candidates_is_read_only_report(tmp_path):
    """归档候选：停用很久的客户会出现，刚停用的不会；接口不改任何数据。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        sales = _login(client, settings)
        manager = _login(client, settings, "manager-001")
        created = client.post("/api/customers", json={"name": "归档候选客户"}, headers=sales)
        customer_id = created.json()["customer"]["customer_id"]
        client.post(f"/api/customers/{customer_id}/disable", headers=sales)

        # 刚停用：days=30 的窗口里不算候选（还没到"冷数据"的年限）
        fresh = client.get(
            "/api/maintenance/archive-candidates?days=30", headers=manager
        ).json()
        assert not any(c["customer_id"] == customer_id for c in fresh["customers"])

        # 把停用时间改到 60 天前：days=30 应命中，days=90 不应命中
        from datetime import datetime, timedelta

        from app.domain.db import Database

        old_ts = (datetime.now().astimezone() - timedelta(days=60)).isoformat()
        db = Database(settings.sqlite_path)
        db._exec(  # noqa: SLF001 - 测试夹具造历史数据
            "UPDATE customers SET disabled_at=? WHERE customer_id=?", (old_ts, customer_id)
        )
        hit = client.get(
            "/api/maintenance/archive-candidates?days=30", headers=manager
        ).json()
        assert any(c["customer_id"] == customer_id for c in hit["customers"])
        assert hit["note"].startswith("只读报告")

        miss = client.get(
            "/api/maintenance/archive-candidates?days=90", headers=manager
        ).json()
        assert not any(c["customer_id"] == customer_id for c in miss["customers"])

        # 只读：客户仍然在停用列表里，没有被搬走或删掉
        still = client.get("/api/customers?include_disabled=1", headers=manager).json()
        assert any(c["customer_id"] == customer_id for c in still["customers"])
        assert client.get(
            "/api/maintenance/archive-candidates", headers=sales
        ).status_code == 403


def test_customers_pagination(tmp_path):
    """客户列表默认 500（行为兼容），但真分页要能用：主管视角客户上千是常态。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        sales = _login(client, settings)
        page = client.get("/api/customers?limit=2&offset=0", headers=sales).json()
        assert len(page["customers"]) == 2
        assert page["has_more"] is True

        # 默认参数：4 条种子全部返回，不含多余字段歧义
        full = client.get("/api/customers", headers=sales).json()
        assert full["limit"] == 500
        assert full["has_more"] is False
        assert len(full["customers"]) == 4

        # 搜索是分页的配套：客户上千时，翻页不如直接搜
        searched = client.get("/api/customers?q=云启", headers=sales).json()
        assert {c["name"] for c in searched["customers"]} == {"云启科技"}
        assert len(searched["customers"]) == 2  # 两条同名不同品牌


def test_plans_pagination_has_more(tmp_path):
    """分页的 has_more 不能靠 len(rows)==limit 判断：刚好整页时会误报。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        sales = _login(client, settings)
        for idx in range(2):
            resp = client.post(
                "/api/plans",
                json={"customer_id": "c_byte", "planned_at": f"2026-12-26T{10 + idx}:00:00"},
                headers=sales,
            )
            assert resp.status_code == 200

        page1 = client.get("/api/plans?limit=2&offset=0", headers=sales).json()
        assert len(page1["plans"]) == 2
        assert page1["has_more"] is True

        page2 = client.get("/api/plans?limit=2&offset=2", headers=sales).json()
        assert page2["has_more"] is True

        tail = client.get("/api/plans?limit=500&offset=0", headers=sales).json()
        assert tail["has_more"] is False
        assert len(tail["plans"]) == 5  # 3 条种子 + 2 条新建

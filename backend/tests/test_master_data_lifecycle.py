"""主数据生命周期与团队下钻（v0.13）。

这一轮解决的是"主数据只能新建、不能改也不能停"：
- 客户改名/改品牌、门店改地址坐标，都没有入口；
- 客户终止合作后无法停用，只能继续出现在建计划的候选里；
- 门店关店后坐标失效，但计划还能挂上去，签到按旧坐标算距离；
- 主管看板只有团队总量，看不出"谁在跑、谁没跑"。

测试重点：停用是软删（历史仍在）、停用项不能再接新计划、
编辑主数据必须留审计、团队下钻只对主管开放。
"""
from __future__ import annotations

import app.skills.tools  # noqa: F401
from app.auth import hash_password
from app.config import Settings
from app.domain.db import Database
from app.main import create_app
from fastapi.testclient import TestClient


def _settings(tmp_path, **overrides) -> Settings:
    base = dict(
        sqlite_path=str(tmp_path / "master.db"),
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


def _add_second_sales(settings: Settings, user_id: str = "sales-002") -> None:
    """插一个同角色、不同归属的销售：权限测试需要一个"不是本人"的对象。"""
    db = Database(settings.sqlite_path)
    db._exec(  # noqa: SLF001 - 测试夹具直接造数据
        "INSERT OR REPLACE INTO users (user_id,name,role,region,created_at,password_hash)"
        " VALUES (?,?,?,?,?,?)",
        (user_id, "王强", "sales", "北京", "2026-01-01T00:00:00",
         hash_password(settings.demo_password)),
    )


def test_update_customer_and_dedup(tmp_path):
    """改客户名要能改，但不能改成同负责人下已有的名字。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        created = client.post(
            "/api/customers", json={"name": "测试客户A", "brand": "SaaS"}, headers=headers
        ).json()["customer"]
        cid = created["customer_id"]

        resp = client.patch(
            f"/api/customers/{cid}", json={"name": "测试客户A改", "alias": "A改"}, headers=headers
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["customer"]["name"] == "测试客户A改"

        # 改成种子客户已有的名字 → 409（重名会让"按名称唯一匹配"失效）
        dup = client.patch(f"/api/customers/{cid}", json={"name": "字节跳动"}, headers=headers)
        assert dup.status_code == 409
        assert dup.json()["code"] == "CUSTOMER_DUPLICATED"

        # 空名 → 400
        empty = client.patch(f"/api/customers/{cid}", json={"name": "   "}, headers=headers)
        assert empty.status_code == 400


def test_update_customer_keeps_owner_and_writes_audit(tmp_path):
    """编辑不能顺手改归属；变更必须进审计（before/after 都要有）。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        client.patch("/api/customers/c_byte", json={"brand": "互联网2"}, headers=headers)

        db = Database(settings.sqlite_path)
        customer = db.get_customer("c_byte")
        assert customer["owner_id"] == "sales-001"   # 归属没被改
        assert customer["brand"] == "互联网2"

        rows = db._rows(  # noqa: SLF001
            "SELECT * FROM audit_log WHERE action='customer.update' ORDER BY id DESC LIMIT 1"
        )
        assert rows, "编辑客户必须留审计"
        assert rows[0]["target_id"] == "c_byte"


def test_disable_customer_hides_from_list_and_blocks_new_plan(tmp_path):
    """停用客户：默认列表不含、仍可 include_disabled 查到、不能再建计划、可恢复。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        created = client.post(
            "/api/customers", json={"name": "待停用客户"}, headers=headers
        ).json()["customer"]
        cid = created["customer_id"]
        store = client.post(
            "/api/stores",
            json={"customer_id": cid, "name": "待停用门店", "lng": 116.3, "lat": 39.9},
            headers=headers,
        ).json()["store"]

        disabled = client.post(f"/api/customers/{cid}/disable", headers=headers)
        assert disabled.status_code == 200
        assert disabled.json()["changed"] is True
        assert disabled.json()["customer"]["status"] == "disabled"

        # 幂等：再停一次不报错，changed=False
        again = client.post(f"/api/customers/{cid}/disable", headers=headers)
        assert again.status_code == 200 and again.json()["changed"] is False

        default_list = client.get("/api/customers", headers=headers).json()["customers"]
        assert all(c["customer_id"] != cid for c in default_list)
        full_list = client.get(
            "/api/customers?include_disabled=1", headers=headers
        ).json()["customers"]
        assert any(c["customer_id"] == cid for c in full_list), "停用客户必须仍可查（历史要能看）"

        # 停用客户不能接新计划
        plan = client.post(
            "/api/plans",
            json={"customer_id": cid, "planned_at": "2026-12-20T10:00:00",
                  "store_id": store["store_id"]},
            headers=headers,
        )
        assert plan.status_code == 409
        assert plan.json()["code"] == "CUSTOMER_DISABLED"

        # 停用客户下也不能加新门店
        new_store = client.post(
            "/api/stores", json={"customer_id": cid, "name": "另一个门店"}, headers=headers
        )
        assert new_store.status_code == 409
        assert new_store.json()["code"] == "CUSTOMER_DISABLED"

        # 恢复后又能建
        enabled = client.post(f"/api/customers/{cid}/enable", headers=headers)
        assert enabled.json()["customer"]["status"] == "active"
        ok_plan = client.post(
            "/api/plans",
            json={"customer_id": cid, "planned_at": "2026-12-20T10:00:00",
                  "store_id": store["store_id"]},
            headers=headers,
        )
        assert ok_plan.status_code == 200, ok_plan.text


def test_update_store_coordinates_and_bounds(tmp_path):
    """改坐标要能改、越界要拒、重名要拒；坐标变更必须留审计。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        resp = client.patch(
            "/api/stores/st_byte_zgc",
            json={"lng": 116.32, "lat": 39.985, "address": "新地址"},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert abs(resp.json()["store"]["lng"] - 116.32) < 1e-6

        bad = client.patch("/api/stores/st_byte_zgc", json={"lng": 200}, headers=headers)
        assert bad.status_code == 400
        assert bad.json()["code"] == "INVALID_STORE"

        dup = client.patch("/api/stores/st_byte_zgc", json={"name": "望京店"}, headers=headers)
        assert dup.status_code == 409

        db = Database(settings.sqlite_path)
        rows = db._rows(  # noqa: SLF001
            "SELECT * FROM audit_log WHERE action='store.update' ORDER BY id DESC LIMIT 1"
        )
        assert rows and rows[0]["target_id"] == "st_byte_zgc"


def test_disable_store_blocks_plan(tmp_path):
    """停用门店后不能再挂新计划（旧坐标已失效，签到会给出错误判定）。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        client.post("/api/stores/st_byte_wj/disable", headers=headers)

        stores = client.get("/api/stores?customer_id=c_byte", headers=headers).json()["stores"]
        assert all(s["store_id"] != "st_byte_wj" for s in stores)
        full = client.get(
            "/api/stores?customer_id=c_byte&include_disabled=1", headers=headers
        ).json()["stores"]
        assert any(s["store_id"] == "st_byte_wj" for s in full)

        plan = client.post(
            "/api/plans",
            json={"customer_id": "c_byte", "planned_at": "2026-12-20T10:00:00",
                  "store_id": "st_byte_wj"},
            headers=headers,
        )
        assert plan.status_code == 400
        assert plan.json()["code"] == "STORE_DISABLED"


def test_cross_owner_edit_forbidden(tmp_path):
    """不是本人也不是主管 → 403。权限校验不能只看"客户存在"。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        _add_second_sales(settings)
        other = _login(client, settings, "sales-002")
        resp = client.patch("/api/customers/c_byte", json={"brand": "越权"}, headers=other)
        assert resp.status_code == 403
        assert resp.json()["code"] == "FORBIDDEN"

        manager = _login(client, settings, "manager-001")
        ok = client.patch("/api/customers/c_byte", json={"brand": "主管改"}, headers=manager)
        assert ok.status_code == 200


def test_team_breakdown_only_for_manager(tmp_path):
    """团队下钻只对主管开放：销售拿到的是自己的 scope，且不返回他人排行。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        sales = _login(client, settings)
        own = client.get("/api/business/stats", headers=sales).json()
        assert own["scope"] == "self"
        assert own["by_owner"] == [] and own["by_customer"] == []

        manager = _login(client, settings, "manager-001")
        team = client.get("/api/business/stats", headers=manager).json()
        assert team["scope"] == "team"
        # 种子有 3 条计划都在 sales-001 名下，主管视角必须能看到这个人的一行
        assert any(row["owner_id"] == "sales-001" for row in team["by_owner"])
        assert team["by_owner"][0]["name"] == "张伟"
        assert any(row["customer_id"] == "c_byte" for row in team["by_customer"])


def test_team_breakdown_sums_match_totals(tmp_path):
    """分行之和必须等于总量：口径不一致会让看板自己打自己。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        manager = _login(client, settings, "manager-001")
        data = client.get("/api/business/stats", headers=manager).json()
        assert sum(row["plans"] for row in data["by_owner"]) == data["plans"]["total"]
        assert sum(row["checkins"] for row in data["by_owner"]) == data["visits"]["checkins"]


def test_migration_0006_idempotent(tmp_path):
    """迁移可重复执行：第二次不应报错，且列已存在。"""
    from app.domain.migrations import apply, current_version

    settings = _settings(tmp_path)
    Database(settings.sqlite_path).init()
    apply(settings.sqlite_path)
    apply(settings.sqlite_path)
    assert current_version(settings.sqlite_path) >= 6
    db = Database(settings.sqlite_path)
    cols = {r["name"] for r in db._rows("PRAGMA table_info(customers)")}  # noqa: SLF001
    assert {"status", "disabled_at"} <= cols
    store_cols = {r["name"] for r in db._rows("PRAGMA table_info(stores)")}  # noqa: SLF001
    assert {"status", "disabled_at"} <= store_cols

"""归属转移、批量导入、区域下钻（v0.14）。

这一轮解决的四个"做了一半"：
- 主数据能编辑了，但换负责人没有入口（客户跟着人走，人走了客户就悬空）；
- 客户只能一条条新建，200 个客户的名单没法一次录进来；
- 看板能按人/按客户下钻，却不能按区域看（region 字段存在但从未被聚合）；
- 导出里没有区域列，导进 Excel 也没法做区域分析。

测试重点：转移只动未完成计划（历史业绩不能变）、只有主管能转移、
导入部分成功且明细可查、区域之和等于总量（口径闭合）。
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
        sqlite_path=str(tmp_path / "transfer.db"),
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


def _add_sales(settings: Settings, user_id: str = "sales-002") -> None:
    db = Database(settings.sqlite_path)
    db.init()  # 夹具可能先于 create_app 调用，表还没建
    db._exec(  # noqa: SLF001 - 测试夹具直接造数据
        "INSERT OR REPLACE INTO users (user_id,name,role,region,created_at,password_hash)"
        " VALUES (?,?,?,?,?,?)",
        (user_id, "王强", "sales", "北京", "2026-01-01T00:00:00",
         hash_password(settings.demo_password)),
    )


def _create_plan(client, headers, customer_id: str, planned_at: str = "2026-12-12T10:00:00") -> dict:
    resp = client.post(
        "/api/plans",
        json={"customer_id": customer_id, "planned_at": planned_at, "topic": "转移测试"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["plan"]


def _add_customer(settings: Settings, customer_id: str, owner_id: str, name: str) -> None:
    db = Database(settings.sqlite_path)
    db._exec(  # noqa: SLF001
        "INSERT OR REPLACE INTO customers"
        " (customer_id,name,alias,brand,owner_id,created_at,status)"
        " VALUES (?,?,?,?,?,?,'active')",
        (customer_id, name, "", "", owner_id, "2026-01-01T00:00:00"),
    )


def test_transfer_is_manager_only(tmp_path):
    """销售不能把自己的客户转走，也不能转别人的客户。

    这不是"保护数据"这么笼统：转移会同时改写多个人的业绩口径和待办归属，
    属于治理动作，必须由"能看全量"的人来做。
    """
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        _add_sales(settings)
        sales = _login(client, settings)
        resp = client.post(
            "/api/customers/c_byte/transfer",
            json={"to_owner_id": "sales-002"},
            headers=sales,
        )
        assert resp.status_code == 403
        assert resp.json()["code"] == "MANAGER_ONLY"
        preview = client.get(
            "/api/customers/c_yunqi_b/transfer/preview?to_owner_id=sales-002",
            headers=sales,
        )
        assert preview.status_code == 403


def test_transfer_moves_open_plans_only(tmp_path):
    """未完成计划随客户走；已完成计划保留原负责人（历史业绩不动）。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        _add_sales(settings)
        sales = _login(client, settings)
        manager = _login(client, settings, "manager-001")
        plan_open = _create_plan(client, sales, "c_yunqi_b", "2026-12-12T10:00:00")
        plan_done = _create_plan(client, sales, "c_yunqi_b", "2026-12-13T10:00:00")
        # 直接把第二条置成 done：转移的关注点是状态过滤，不必跑完整 FSM
        db = Database(settings.sqlite_path)
        db._exec(  # noqa: SLF001
            "UPDATE visit_plans SET status='done' WHERE plan_id=?", (plan_done["plan_id"],)
        )

        preview = client.get(
            "/api/customers/c_yunqi_b/transfer/preview?to_owner_id=sales-002",
            headers=manager,
        )
        assert preview.status_code == 200
        body = preview.json()
        assert body["impact"]["plans"]["open"] == 1
        assert body["impact"]["plans"]["done"] == 1
        assert body["policy"]["history_kept"] is True
        assert body["target"]["workload"]["customers"] == 0

        resp = client.post(
            "/api/customers/c_yunqi_b/transfer",
            json={"to_owner_id": "sales-002", "reason": "区域调整"},
            headers=manager,
        )
        assert resp.status_code == 200
        result = resp.json()
        assert result["changed"] is True
        assert result["previous_owner_id"] == "sales-001"
        assert result["moved_count"] == 1
        assert result["moved_plans"] == [plan_open["plan_id"]]
        assert result["customer"]["owner_id"] == "sales-002"

        # /api/plans 只列自己的计划，逐条查详情才能看到别人的
        open_detail = client.get(f"/api/plans/{plan_open['plan_id']}", headers=manager).json()
        done_detail = client.get(f"/api/plans/{plan_done['plan_id']}", headers=manager).json()
        assert open_detail["plan"]["owner_id"] == "sales-002"
        assert done_detail["plan"]["owner_id"] == "sales-001"

        # 变更留痕：plan_change_log 逐条可查，审计有一行 customer.transfer
        log = db._rows(  # noqa: SLF001
            "SELECT * FROM plan_change_log WHERE plan_id=?", (plan_open["plan_id"],)
        )
        assert log and log[0]["field"] == "owner_id"
        assert log[0]["new_value"] == "sales-002"
        audit = db._rows(  # noqa: SLF001
            "SELECT action FROM audit_log WHERE action='customer.transfer' ORDER BY id DESC"
        )
        assert audit


def test_transfer_rejects_invalid_target_and_disabled_customer(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        _add_sales(settings)
        manager = _login(client, settings, "manager-001")
        to_manager = client.post(
            "/api/customers/c_byte/transfer",
            json={"to_owner_id": "manager-001"},
            headers=manager,
        )
        assert to_manager.status_code == 400
        assert to_manager.json()["code"] == "INVALID_TRANSFER_TARGET"

        missing = client.post(
            "/api/customers/c_byte/transfer",
            json={"to_owner_id": "ghost"},
            headers=manager,
        )
        assert missing.status_code == 404
        assert missing.json()["code"] == "USER_NOT_FOUND"

        client.post("/api/customers/c_byte/disable", headers=manager)
        disabled = client.post(
            "/api/customers/c_byte/transfer",
            json={"to_owner_id": "sales-002"},
            headers=manager,
        )
        assert disabled.status_code == 409
        assert disabled.json()["code"] == "CUSTOMER_DISABLED"


def test_transfer_same_owner_is_noop(tmp_path):
    """重复转移（目标已是当前负责人）必须幂等：changed=false，不写审计。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        _add_sales(settings)
        manager = _login(client, settings, "manager-001")
        first = client.post(
            "/api/customers/c_byte/transfer",
            json={"to_owner_id": "sales-002"},
            headers=manager,
        )
        assert first.status_code == 200
        second = client.post(
            "/api/customers/c_byte/transfer",
            json={"to_owner_id": "sales-002"},
            headers=manager,
        )
        assert second.status_code == 200
        assert second.json()["changed"] is False
        assert second.json()["moved_plans"] == []


def test_list_users_never_leaks_credentials(tmp_path):
    """用户列表只回 id/name/role/region：接口字段白名单必须比表结构窄。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        sales = _login(client, settings)
        body = client.get("/api/users?role=sales", headers=sales).json()
        assert body["users"]
        for item in body["users"]:
            assert set(item) == {"user_id", "name", "role", "region"}
            assert item["role"] == "sales"


def test_import_customers_partial_success(tmp_path):
    """一行错不拖垮整批：created/skipped/failed 分开计数，明细带行号。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        sales = _login(client, settings)
        csv_body = (
            "\ufeffname,alias,brand\n"  # Excel 导出的 BOM 必须能吃掉
            "新客户甲,甲,品牌A\n"
            "字节跳动,字节,互联网\n"     # 与种子同名 → skipped
            ",无名字,\n"                 # 缺名称 → failed
            "新客户乙,乙,品牌B\n"
        )
        resp = client.post(
            "/api/import/customers.csv",
            files={"file": ("customers.csv", csv_body.encode("utf-8"), "text/csv")},
            headers=sales,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 4
        assert body["created"] == 2
        assert body["skipped"] == 1
        assert body["failed"] == 1
        assert body["errors"][0]["line"] == 4
        assert body["skipped_items"][0]["name"] == "字节跳动"

        listed = client.get("/api/customers", headers=sales).json()["customers"]
        names = {c["name"] for c in listed}
        assert {"新客户甲", "新客户乙"} <= names


def test_import_customers_rejects_oversize(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        sales = _login(client, settings)
        lines = ["name"] + [f"客户{i}" for i in range(501)]
        resp = client.post(
            "/api/import/customers.csv",
            files={"file": ("big.csv", "\n".join(lines).encode("utf-8"), "text/csv")},
            headers=sales,
        )
        assert resp.status_code == 400
        assert resp.json()["code"] == "TOO_MANY_ROWS"


def test_import_stores_validates_references_and_coords(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        _add_sales(settings)
        _add_customer(settings, "c_second", "sales-002", "第二客户")
        sales2 = _login(client, settings, "sales-002")
        csv_body = (
            "customer_id,name,address,lng,lat,region\n"
            "c_second,主门店,北京市朝阳区,116.5,39.9,北京\n"          # 正常
            "c_second,主门店,重复门店,116.481,39.996,北京\n"          # 同名 → skipped
            "c_byte,跨客户门店,杭州市西湖区,120.0,30.2,杭州\n"        # 别人的客户 → failed
            "c_nope,幽灵门店,某地,116.0,39.0,北京\n"                  # 客户不存在 → failed
            "c_second,坏坐标,某地,abc,39.0,北京\n"                    # 坐标非数字 → failed
            "c_second,越界坐标,某地,999,39.0,北京\n"                  # 经度越界 → failed
            "c_second,缺纬度,某地,116.0,,北京\n"                      # 只给一半 → failed
        )
        resp = client.post(
            "/api/import/stores.csv",
            files={"file": ("stores.csv", csv_body.encode("utf-8"), "text/csv")},
            headers=sales2,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["created"] == 1
        assert body["skipped"] == 1
        assert body["failed"] == 5
        reasons = " ".join(item["reason"] for item in body["errors"])
        assert "无权" in reasons
        assert "经度" in reasons and "纬度" in reasons

        stores = client.get(
            "/api/stores?customer_id=c_second", headers=sales2
        ).json()["stores"]
        assert any(s["name"] == "主门店" for s in stores)
        assert not any(s["name"] == "跨客户门店" for s in stores)


def test_plans_team_scope_is_manager_only(tmp_path):
    """计划列表的团队视角：主管可看全量，销售请求即 403。

    这条补的是一个"两个页面对不上"的洞：业务看板一直说主管看全量，
    但计划列表只按登录人过滤。主管看到团队总量 23、点进列表只有 3 条，
    会先怀疑数字，再怀疑系统。
    """
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        _add_sales(settings)
        _add_customer(settings, "c_second", "sales-002", "第二客户")
        db = Database(settings.sqlite_path)
        db._exec(  # noqa: SLF001
            "INSERT INTO visit_plans (plan_id,customer_id,owner_id,planned_at,status,"
            " created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
            ("p_other", "c_second", "sales-002", "2026-12-12T09:00:00", "planned",
             "2026-12-11T09:00:00", "2026-12-11T09:00:00"),
        )
        sales = _login(client, settings)
        manager = _login(client, settings, "manager-001")

        own = client.get("/api/plans", headers=sales).json()
        assert own["scope"] == "self"
        assert {p["owner_id"] for p in own["plans"]} == {"sales-001"}

        denied = client.get("/api/plans?scope=team", headers=sales)
        assert denied.status_code == 403
        assert denied.json()["code"] == "MANAGER_ONLY"

        team = client.get("/api/plans?scope=team", headers=manager).json()
        assert team["scope"] == "team"
        assert "p_other" in {p["plan_id"] for p in team["plans"]}


def test_region_breakdown_sums_to_total(tmp_path):
    """区域下钻的口径必须闭合：行之和 == 总量。

    这是 v0.13 `team_breakdown_ok` 的同一条原则推广到区域维度——
    只要有一处各写一套 SQL，"行加起来不等于总数"就会让看板自己打自己。
    """
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        manager = _login(client, settings, "manager-001")
        stats = client.get("/api/business/stats?days=1", headers=manager).json()
        regions = stats["by_region"]
        assert regions, "种子数据里今天有 3 条计划，区域下钻不应为空"
        assert sum(r["plans"] for r in regions) == stats["plans"]["total"]
        assert sum(r["checkins"] for r in regions) == stats["visits"]["checkins"]
        assert sum(r["effective_total"] for r in regions) == stats["effectiveness"]["total"]
        # 种子：中关村店/上地店在北京，西溪园区在杭州
        by_name = {r["region"]: r for r in regions}
        assert by_name["北京"]["plans"] == 2
        assert by_name["杭州"]["plans"] == 1


def test_export_includes_region_column(tmp_path):
    """导出多一列区域：Excel 里能直接做区域透视，不用回头再关联门店表。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        manager = _login(client, settings, "manager-001")
        resp = client.get("/api/export/visits.csv", headers=manager)
        assert resp.status_code == 200
        header = resp.text.splitlines()[0].lstrip("\ufeff")
        assert "区域" in header.split(",")
        assert "北京" in resp.text

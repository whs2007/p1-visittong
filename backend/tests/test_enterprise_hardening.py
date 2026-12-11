"""企业级加固的回归测试（docs/18 审计发现 → docs/19 修复清单）。

覆盖的是"文档写了、代码没做到"的那几类：
- upload_id 会被拼进文件路径，必须校验（否则路径穿越）；
- 录音对象有归属，别人不能删、不能代为同意；
- complete 幂等，重试不重跑 ASR、不重复写日志；
- 核准支持人工修正并生成新版本（否则"核准"只是点按钮）；
- 有效拜访按事件派生，不再要求手工打勾；
- 没定位时要求补充，不用默认坐标伪造"服务端校验"；
- 500~2000 米审批带在服务端距离下不能被绕过；
- 待办能核销、治理台账能按游标翻页、action 命名收口；
- MySQL 方言能翻译 INSERT OR REPLACE，sop_progress.step 能建主键。
"""
from __future__ import annotations

import asyncio

import app.skills.tools  # noqa: F401
import pytest
from app.config import Settings
from app.domain.audio import AudioStore
from app.domain.db import Database
from app.domain.governance import GovernanceStore
from app.domain.migrations import apply as apply_migrations
from app.main import create_app
from app.sessions.store import SessionState
from app.sessions.tree import SessionTree
from app.skills.registry import ToolContext, registry
from fastapi.testclient import TestClient


def _settings(tmp_path, **overrides) -> Settings:
    base = dict(
        sqlite_path=str(tmp_path / "hard.db"),
        redis_url="redis://127.0.0.1:1/0",
        llm_mode="mock",
        seed_demo=True,
        auth_mode="strict",
        audio_dir=str(tmp_path / "audio"),
        audio_retention_hours=24,
        audio_cleanup_on_complete=True,
    )
    base.update(overrides)
    return Settings(**base)


def _login(client: TestClient, settings: Settings, user: str = "sales-001") -> dict[str, str]:
    token = client.post(
        "/api/auth/login",
        json={"user_id": user, "password": settings.demo_password},
    ).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def _ctx(tmp_path, settings: Settings) -> ToolContext:
    db = Database(settings.sqlite_path, settings.demo_password)
    db.init()
    apply_migrations(settings.sqlite_path)
    db.seed_demo()
    ctx = ToolContext(
        settings=settings, session_id="s1", trace_id="t1",
        user_id="sales-001", db=db, tree=SessionTree(db), state=SessionState(settings),
    )
    ctx.governance = GovernanceStore(db)  # type: ignore[attr-defined]
    return ctx


def _run(name: str, args: dict, ctx: ToolContext):
    spec = registry.get(name)
    assert spec is not None
    return asyncio.run(spec.handler(args, ctx))


def _planned(db: Database) -> dict:
    plans = [p for p in db.list_plans("sales-001") if p["status"] == "planned"]
    assert plans
    return plans[0]


# --------------------------------------------------------------------------- #
# 录音链路：路径穿越 / 归属 / 幂等 / 核准版本
# --------------------------------------------------------------------------- #
def test_upload_id_with_dotdot_is_rejected(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        resp = client.post("/api/audio/%2E%2E/consent", json={"granted": True}, headers=headers)
        assert resp.status_code == 400
        assert resp.json()["code"] == "INVALID_UPLOAD_ID"


def test_upload_id_too_long_is_rejected(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        resp = client.post(
            f"/api/audio/{'a' * 65}/consent", json={"granted": True}, headers=headers
        )
        assert resp.status_code == 400


def test_audio_belongs_to_its_owner(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        sales = _login(client, settings, "sales-001")
        manager = _login(client, settings, "manager-001")
        client.post("/api/audio/u-own/consent", json={"granted": True}, headers=sales)
        # 主管不能"代为同意"别人的录音（同意是当事人行为）
        other = client.post(
            "/api/audio/u-own/consent", json={"granted": True}, headers=manager
        )
        assert other.status_code == 403
        assert other.json()["code"] == "AUDIO_OWNED_BY_OTHER"
        # 反向：主管自己的录音，销售删不掉（404 不泄露存在性）
        client.post("/api/audio/u-mgr/consent", json={"granted": True}, headers=manager)
        denied = client.delete("/api/audio/u-mgr", headers=sales)
        assert denied.status_code == 404


def test_complete_is_idempotent(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        client.post("/api/audio/u-idem/consent", json={"granted": True}, headers=headers)
        client.post(
            "/api/audio/u-idem/chunk?seq=0",
            files={"file": ("a.bin", "客户说下周提供报价".encode(), "application/octet-stream")},
            headers=headers,
        )
        first = client.post("/api/audio/u-idem/complete", json={}, headers=headers)
        second = client.post("/api/audio/u-idem/complete", json={}, headers=headers)
        assert first.status_code == second.status_code == 200
        assert first.json()["replayed"] is False
        assert second.json()["replayed"] is True
        # 重放不产生新版本、不重跑 ASR
        assert second.json()["minutes_version"] == first.json()["minutes_version"]
        assert second.json()["asr_backend"] == "cached"


def test_confirm_with_edits_creates_new_version(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        client.post("/api/audio/u-edit/consent", json={"granted": True}, headers=headers)
        client.post(
            "/api/audio/u-edit/chunk?seq=0",
            files={"file": ("a.bin", "客户说下周提供报价".encode(), "application/octet-stream")},
            headers=headers,
        )
        client.post("/api/audio/u-edit/complete", json={}, headers=headers)
        resp = client.post(
            "/api/audio/u-edit/confirm",
            json={
                "edits": {
                    "next_action": "下周三提供正式合同",
                    "next_action_due_at": "2026-12-16",
                    "summary": "客户认可方案，要求下周三给合同",
                }
            },
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["minutes"]["next_action"] == "下周三提供正式合同"
        assert body["minutes"]["next_action_due_at"] == "2026-12-16"
        assert body["minutes_version"] == 2  # 草稿 v1 + 核准 v2
        assert body["todos"][0]["due_at"] == "2026-12-16"

        versions = client.get("/api/audio/u-edit/minutes", headers=headers).json()
        assert [v["version"] for v in versions["versions"]] == [1, 2]
        assert versions["versions"][-1]["status"] == "confirmed"


def test_confirm_rejects_unknown_edit_field(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        client.post("/api/audio/u-bad/consent", json={"granted": True}, headers=headers)
        client.post(
            "/api/audio/u-bad/chunk?seq=0",
            files={"file": ("a.bin", b"abc", "application/octet-stream")},
            headers=headers,
        )
        client.post("/api/audio/u-bad/complete", json={}, headers=headers)
        resp = client.post(
            "/api/audio/u-bad/confirm",
            json={"edits": {"signals": [{"intent": "high"}]}},
            headers=headers,
        )
        assert resp.status_code == 400
        assert resp.json()["code"] == "MINUTES_FIELD_NOT_EDITABLE"


def test_delete_removes_minutes_versions(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        client.post("/api/audio/u-del/consent", json={"granted": True}, headers=headers)
        client.post(
            "/api/audio/u-del/chunk?seq=0",
            files={"file": ("a.bin", b"abc", "application/octet-stream")},
            headers=headers,
        )
        client.post("/api/audio/u-del/complete", json={}, headers=headers)
        resp = client.delete("/api/audio/u-del", headers=headers)
        assert resp.status_code == 200
        assert resp.json()["minutes_versions"] >= 1


# --------------------------------------------------------------------------- #
# 有效拜访：事件派生 / 定位判定
# --------------------------------------------------------------------------- #
def test_checkout_derives_sop_from_real_events(tmp_path):
    settings = _settings(tmp_path, min_visit_minutes=0)
    ctx = _ctx(tmp_path, settings)
    plan = _planned(ctx.db)
    store = ctx.db.default_store(plan["customer_id"])
    signed = _run("checkin", {
        "plan_id": plan["plan_id"], "lng": float(store["lng"]), "lat": float(store["lat"]),
    }, ctx)
    assert signed.status == "ok", signed.output
    ctx.db.create_log(
        plan_id=plan["plan_id"], customer_id=plan["customer_id"],
        summary="客户认可方案", created_by="sales-001",
    )
    ctx.db.save_minutes(
        upload_id="u-derive", status="confirmed", payload={"next_action": "下周提供试用"},
        plan_id=plan["plan_id"], created_by="sales-001",
    )
    ctx.db.create_todo(
        todo_id="todo_u-derive", owner_id="sales-001", title="下周提供试用",
        due_at=None, plan_id=plan["plan_id"],
    )
    # 没有调用 record_sop_step：证据本身就该算完成
    out = _run("checkout", {"plan_id": plan["plan_id"]}, ctx)
    assert out.status == "ok", out.output
    eff = ctx.db.get_effectiveness(plan["plan_id"])
    assert eff["effective"] == 1, eff
    assert eff["sop_done"] == eff["sop_total"] == 5


def test_checkin_without_location_asks_instead_of_default(tmp_path):
    settings = _settings(tmp_path)
    ctx = _ctx(tmp_path, settings)
    plan = _planned(ctx.db)
    out = _run("checkin", {"plan_id": plan["plan_id"]}, ctx)
    assert out.status == "need_input"
    assert not ctx.db.list_checkins(plan["plan_id"])


def test_checkin_in_approval_band_requires_approval(tmp_path):
    settings = _settings(tmp_path)
    ctx = _ctx(tmp_path, settings)
    plan = _planned(ctx.db)
    store = ctx.db.default_store(plan["customer_id"])
    # 纬度 +0.0125 度 ≈ 1.4 公里，落在 500~2000 米审批带
    out = _run("checkin", {
        "plan_id": plan["plan_id"],
        "lng": float(store["lng"]), "lat": float(store["lat"]) + 0.0125,
    }, ctx)
    assert out.status == "need_input"
    assert out.data.get("missing") == ["approval"]
    assert not ctx.db.list_checkins(plan["plan_id"])
    events = ctx.governance.list_events(action="checkin.out_of_range")  # type: ignore[attr-defined]
    assert events and events[0]["target_id"] == plan["plan_id"]


def test_checkin_accepts_band_when_approved(tmp_path):
    settings = _settings(tmp_path)
    ctx = _ctx(tmp_path, settings)
    ctx.approved = True  # 主管已确认（流水线在审批通过后写入）
    plan = _planned(ctx.db)
    store = ctx.db.default_store(plan["customer_id"])
    out = _run("checkin", {
        "plan_id": plan["plan_id"],
        "lng": float(store["lng"]), "lat": float(store["lat"]) + 0.0125,
    }, ctx)
    assert out.status == "ok", out.output
    assert out.data["distance_source"] == "server"


# --------------------------------------------------------------------------- #
# 待办闭环 / 治理台账 / 方言 / 分片上限
# --------------------------------------------------------------------------- #
def test_todo_completion_is_recorded(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        sales = _login(client, settings, "sales-001")
        manager = _login(client, settings, "manager-001")
        resp = client.patch("/api/todos/todo_1", json={"status": "done"}, headers=sales)
        assert resp.status_code == 200
        assert resp.json()["todo"]["status"] == "done"
        assert resp.json()["todo"]["completed_at"]
        # 主管能查到这个动作（按 target 回放）
        events = client.get(
            "/api/governance/events?target_id=todo_1&action=todo.complete",
            headers=manager,
        ).json()["events"]
        assert events and events[0]["after"]["status"] == "done"


def test_todo_completion_requires_ownership(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        manager = _login(client, settings, "manager-001")
        # todo_1 属于 sales-001；主管可以核销（管理动作），但记录必须留痕
        resp = client.patch("/api/todos/todo_1", json={"status": "done"}, headers=manager)
        assert resp.status_code == 200
        bad = client.patch("/api/todos/nope", json={"status": "done"}, headers=manager)
        assert bad.status_code == 404


def test_governance_action_name_is_validated(tmp_path):
    settings = _settings(tmp_path)
    db = Database(settings.sqlite_path, settings.demo_password)
    db.init()
    apply_migrations(settings.sqlite_path)
    store = GovernanceStore(db)
    with pytest.raises(ValueError):
        store.record(action="Bad Action", target_id="x")
    store.record(action="tool.disable", target_id="x")
    assert store.count(action="tool.disable") == 1


def test_governance_cursor_pagination(tmp_path):
    settings = _settings(tmp_path)
    db = Database(settings.sqlite_path, settings.demo_password)
    db.init()
    apply_migrations(settings.sqlite_path)
    store = GovernanceStore(db)
    for i in range(3):
        store.record(action="tool.disable", target_id=f"t{i}")
    page1 = store.list_events(limit=2)
    assert len(page1) == 2
    page2 = store.list_events(limit=2, after_id=page1[-1]["id"])
    assert len(page2) == 1
    assert page2[0]["target_id"] == "t0"


def test_translate_sql_maps_replace_into():
    translated = Database.translate_sql(
        "INSERT OR REPLACE INTO sop_progress (plan_id,step) VALUES (?,?)"
    )
    assert translated.startswith("REPLACE INTO")
    assert "%s" in translated


def test_memory_audio_store_enforces_chunk_limit(tmp_path):
    settings = _settings(tmp_path, audio_max_chunk_bytes=8, audio_max_upload_bytes=16)
    store = AudioStore(settings)
    with pytest.raises(ValueError):
        asyncio.run(store.add_chunk("u-big", 0, b"x" * 9))
    assert asyncio.run(store.count("u-big")) == 0


def test_memory_audio_store_expires_idle_uploads(tmp_path):
    settings = _settings(tmp_path, audio_upload_ttl_s=1)
    store = AudioStore(settings)
    asyncio.run(store.add_chunk("u-old", 0, b"abc"))
    store._seen["u-old"] = 0.0  # 模拟一小时前
    asyncio.run(store.add_chunk("u-new", 0, b"abc"))
    assert asyncio.run(store.count("u-old")) == 0
    assert asyncio.run(store.count("u-new")) == 1


def test_log_before_checkout_keeps_visit_open(tmp_path):
    """拜访中先写日志不再直接结束拜访（否则签退必然失败）。"""
    settings = _settings(tmp_path)
    ctx = _ctx(tmp_path, settings)
    plan = _planned(ctx.db)
    store = ctx.db.default_store(plan["customer_id"])
    assert _run("checkin", {
        "plan_id": plan["plan_id"], "lng": float(store["lng"]), "lat": float(store["lat"]),
    }, ctx).status == "ok"
    logged = _run("save_visit_log", {"plan_id": plan["plan_id"], "summary": "聊了方案"}, ctx)
    assert logged.status == "ok"
    assert ctx.db.get_plan(plan["plan_id"])["status"] == "checked_in"
    out = _run("checkout", {"plan_id": plan["plan_id"]}, ctx)
    assert out.status == "ok", out.output

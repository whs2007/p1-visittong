"""签到距离来源：服务端按门店坐标算，缺坐标显式降级标注（docs/16 N15）。

原实现把 distance_m 当模型参数（默认 320），前端改个数就"到店"。
stores 表有坐标、poi.py 有 Haversine——能力早就在，缺的是主链接上。
"""
from __future__ import annotations

import asyncio

import app.skills.tools  # noqa: F401
from app.config import Settings
from app.domain.db import Database
from app.domain.fsm import FSM
from app.sessions.store import SessionState
from app.sessions.tree import SessionTree
from app.skills.registry import ToolContext, registry


def _settings(tmp_path, **overrides) -> Settings:
    base = dict(
        sqlite_path=str(tmp_path / "dist.db"),
        redis_url="redis://127.0.0.1:1/0",
        llm_mode="mock",
        seed_demo=True,
        auth_mode="strict",
    )
    base.update(overrides)
    return Settings(**base)


def _ctx(tmp_path, settings: Settings) -> ToolContext:
    db = Database(settings.sqlite_path, settings.demo_password)
    db.init()
    db.seed_demo()
    tree = SessionTree(db)
    state = SessionState(settings)
    return ToolContext(
        settings=settings, session_id="s1", trace_id="t1",
        user_id="sales-001", db=db, tree=tree, state=state,
    )


def _planned_plan(db: Database) -> dict:
    plans = [p for p in db.list_plans("sales-001") if p["status"] == "planned"]
    assert plans, "种子数据应有待拜访计划"
    return plans[0]


def _run_checkin(args: dict, ctx: ToolContext):
    spec = registry.get("checkin")
    assert spec is not None
    return asyncio.run(spec.handler(args, ctx))


def test_server_distance_when_store_has_coordinates(tmp_path):
    from app.adapters.poi import haversine_m

    settings = _settings(tmp_path)
    ctx = _ctx(tmp_path, settings)
    plan = _planned_plan(ctx.db)
    store = ctx.db.default_store(plan["customer_id"])
    assert store and store.get("lng") is not None

    # 用一个明显偏离的坐标：服务端应算出大距离并拒绝，不再信"320 米"
    far_lng = float(store["lng"]) + 1.0
    result = _run_checkin(
        {"plan_id": plan["plan_id"], "lng": far_lng, "lat": float(store["lat"]),
         "distance_m": 100},
        ctx,
    )
    assert result.status == "error"
    assert result.data.get("distance_source") == "server"
    assert result.data.get("distance_m") > 2000
    assert haversine_m(float(store["lng"]), float(store["lat"]), far_lng,
                       float(store["lat"])) == result.data["distance_m"]


def test_near_coordinates_sign_in_success_with_server_source(tmp_path):
    settings = _settings(tmp_path)
    ctx = _ctx(tmp_path, settings)
    plan = _planned_plan(ctx.db)
    store = ctx.db.default_store(plan["customer_id"])
    # 门店坐标原样上报：距离 0，应成功
    result = _run_checkin(
        {"plan_id": plan["plan_id"], "lng": float(store["lng"]),
         "lat": float(store["lat"]), "distance_m": 99999},
        ctx,
    )
    assert result.status == "ok", result.output
    assert result.data.get("distance_source") == "server"
    assert result.data.get("distance_m") == 0
    assert "server" in result.output
    checkins = ctx.db.list_checkins(plan["plan_id"])
    assert checkins and checkins[-1]["distance_m"] == 0


def test_no_coordinates_falls_back_with_explicit_source(tmp_path):
    settings = _settings(tmp_path)
    ctx = _ctx(tmp_path, settings)
    plan = _planned_plan(ctx.db)
    ctx.db._exec(
        "UPDATE stores SET lng=NULL, lat=NULL WHERE customer_id=?",
        (plan["customer_id"],),
    )
    result = _run_checkin(
        {"plan_id": plan["plan_id"], "distance_m": 100}, ctx
    )
    assert result.status == "ok"
    assert result.data.get("distance_source") == "client"
    assert "client" in result.output

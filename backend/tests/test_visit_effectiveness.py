"""拜访有效性 + 轻量 SOP：签退产出有效性快照，缺步骤给提示但不硬拦。

"拜访量上去了转化率没动"是外勤系统的经典追问（docs/16 N2）。
系统在签退时按三个维度算一次快照：停留时长 / SOP 步骤 / 是否有日志。
阈值可配置、不冒充业务权威；缺步骤只提示不硬拦，保留人工豁免。
"""
from __future__ import annotations

import asyncio

import app.skills.tools  # noqa: F401
from app.config import Settings
from app.domain.db import Database
from app.sessions.store import SessionState
from app.sessions.tree import SessionTree
from app.skills.registry import ToolContext, registry


def _settings(tmp_path, **overrides) -> Settings:
    base = dict(
        sqlite_path=str(tmp_path / "eff.db"),
        redis_url="redis://127.0.0.1:1/0",
        llm_mode="mock",
        seed_demo=True,
        auth_mode="strict",
        visit_sop_steps="checkin,minutes,log,todo_confirm,checkout",
        min_visit_minutes=5,
    )
    base.update(overrides)
    return Settings(**base)


def _ctx(tmp_path, settings: Settings) -> ToolContext:
    from app.domain.migrations import apply as apply_migrations

    db = Database(settings.sqlite_path, settings.demo_password)
    db.init()
    apply_migrations(settings.sqlite_path)
    db.seed_demo()
    tree = SessionTree(db)
    return ToolContext(
        settings=settings, session_id="s1", trace_id="t1",
        user_id="sales-001", db=db, tree=tree, state=SessionState(settings),
    )


def _run(name: str, args: dict, ctx: ToolContext):
    spec = registry.get(name)
    assert spec is not None
    return asyncio.run(spec.handler(args, ctx))


def _checkin_plan(plan_id: str, ctx: ToolContext):
    """把计划推到 checked_in（直接用 FSM，绕过 LLM 解析）。"""
    from app.domain.fsm import FSM

    fsm = FSM(ctx.db)
    assert fsm.can(plan_id, "checkin").ok
    fsm.plan(plan_id, "checkin", actor=ctx.user_id, trace_id=ctx.trace_id)


def test_checkout_without_steps_is_ineffective(tmp_path):
    settings = _settings(tmp_path)
    ctx = _ctx(tmp_path, settings)
    plans = [p for p in ctx.db.list_plans("sales-001") if p["status"] == "planned"]
    plan = plans[0]
    _checkin_plan(plan["plan_id"], ctx)

    result = _run("checkout", {"plan_id": plan["plan_id"]}, ctx)
    assert result.status == "ok"
    eff = ctx.db.get_effectiveness(plan["plan_id"])
    assert eff is not None
    assert eff["effective"] == 0
    assert eff["duration_min"] == 0
    missing = eff["missing_json"]
    assert "分钟" in missing and "log" in missing


def test_full_sop_is_effective(tmp_path):
    settings = _settings(tmp_path, min_visit_minutes=0)
    ctx = _ctx(tmp_path, settings)
    plans = [p for p in ctx.db.list_plans("sales-001") if p["status"] == "planned"]
    plan = plans[0]
    _checkin_plan(plan["plan_id"], ctx)
    # 记录 SOP 步骤（除 checkout 本身）
    for step in ("checkin", "minutes", "todo_confirm"):
        r = _run("record_sop_step",
                 {"plan_id": plan["plan_id"], "step": step}, ctx)
        assert r.status == "ok"
    ctx.db.create_log(
        plan_id=plan["plan_id"], customer_id=plan["customer_id"],
        summary="演示拜访", created_by="sales-001",
    )

    result = _run("checkout", {"plan_id": plan["plan_id"]}, ctx)
    assert result.status == "ok"
    eff = ctx.db.get_effectiveness(plan["plan_id"])
    assert eff["effective"] == 1
    assert eff["has_log"] == 1
    # v0.11：SOP 完成度改为「事件派生 + 手工记录」并集，默认 5 步全完成
    # （签到/日志/纪要/待办都有证据，签退是当前步）。
    assert eff["sop_done"] == eff["sop_total"] == 5


def test_sop_step_is_idempotent(tmp_path):
    settings = _settings(tmp_path)
    ctx = _ctx(tmp_path, settings)
    plans = [p for p in ctx.db.list_plans("sales-001") if p["status"] == "planned"]
    plan = plans[0]
    for _ in range(2):
        _run("record_sop_step",
             {"plan_id": plan["plan_id"], "step": "checkin"}, ctx)
    rows = ctx.db.list_sop_progress(plan["plan_id"])
    assert len([r for r in rows if r["step"] == "checkin"]) == 1

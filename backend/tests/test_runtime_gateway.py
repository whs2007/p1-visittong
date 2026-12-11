"""Runtime 工具执行网关：TS 双轨的执行入口，必须与 chat 链路同语义。

这一层的价值不在「多一个 REST 接口」，而在于双轨一致性有了**同一个执行体**：
TS 侧 Pi 的 `defineTool` 校验完参数后落到这里，拿到的是与 chat 链路完全相同的
策略判定、审批挂起、幂等账本、FSM 校验、审计留痕与输出治理结果。

因此这里刻意覆盖的是「网关没有偷偷绕过安全层」：
- 跨技能调用被 guard 挡住（不是「网关是个后门」）；
- 高危工具不在这里静默执行，而是返回 approval_required；
- 执行结果照常写会话树，entry 与 chat 链路同构。
"""
from __future__ import annotations

import asyncio

import app.skills.tools  # noqa: F401  确保内置工具已注册
import pytest
from app.agent.pipeline import ToolPipeline
from app.api import routes_runtime
from app.approvals import ApprovalManager
from app.config import Settings
from app.domain import migrations
from app.domain.db import Database
from app.domain.tasks import TaskStore
from app.policy.engine import PolicyEngine
from app.runtime import ResourceLoader
from app.sessions.store import SessionState
from app.sessions.tree import SessionTree, ensure_columns
from app.skills.registry import registry
from app.trace.store import TraceStore


class _State:
    """只实现网关用到的 `meta`：真实 SessionState 需要 Redis/内存两档，
    单测不该为一次 meta 查询把整条存储链路拉起来。"""

    def __init__(self, owner: str = "sales-001") -> None:
        self.owner = owner
        self.backend = "memory"

    async def meta(self, session_id: str):
        if session_id == "missing":
            return None
        return {"session_id": session_id, "user_id": self.owner}


class _Orch:
    def __init__(self, pipeline, session) -> None:
        self.pipeline = pipeline
        self.session = session

    def _session(self):
        return self.session


def _ctx(tmp_path, *, agent: str = "visit", guard=None):
    settings = Settings(
        sqlite_path=str(tmp_path / "gw.db"),
        redis_url="redis://127.0.0.1:1/0",
        llm_mode="mock", seed_demo=True, approval_timeout_s=2,
    )
    db = Database(settings.sqlite_path)
    db.init()
    # 照 main 的真实启动顺序装配：策略判定读 DB 里的角色，审批挂起要写
    # `task_runs.pending_approval_*`，这些列都在版本化迁移里。只调 init() 的
    # 装配会在第一次高危调用时炸，而不是在启动时 —— 那种「跑起来才发现」的
    # 缺失正是迁移要消除的。
    db.seed_demo()
    db.ensure_auth_columns()
    migrations.apply(settings.sqlite_path)
    tree = SessionTree(db)
    ensure_columns(db)
    traces = TraceStore(db)
    traces.init()
    traces.ensure_schema_columns()
    loader = ResourceLoader(registry, load_files=False)
    session = loader.create_session(agent)

    def _guard(name: str, skill: str) -> str | None:
        ok, rule, reason = session.guard_tool(name, skill)
        return None if ok else f"CAPABILITY_DENIED[{rule}]: {reason}"

    pipeline = ToolPipeline(
        settings=settings, registry=registry, policy=PolicyEngine(registry, settings),
        approvals=ApprovalManager(traces, timeout_s=2), traces=traces,
        db=db, tree=tree, state=SessionState(settings), tool_guard=guard or _guard,
        tasks=TaskStore(db), idem=None,
    )

    class _Ctx:
        pass

    ctx = _Ctx()
    ctx.settings = settings
    ctx.db = db
    ctx.tree = tree
    ctx.registry = registry
    ctx.state = _State()
    ctx.orchestrator = _Orch(pipeline, session)
    ctx.resource_loader = loader
    ctx.knowledge = None
    ctx.events = type("E", (), {"backend": "db"})()
    ctx.llm = type("L", (), {"name": "mock"})()
    return ctx, db, traces


USER = {"user_id": "sales-001", "role": "sales"}


def test_gateway_executes_tool_and_writes_contract_shaped_entry(tmp_path):
    ctx, db, _ = _ctx(tmp_path)
    body = routes_runtime.ToolExecBody(
        session_id="s-gw", tool="query_plans", args={"day": "today"},
    )
    res = asyncio.run(routes_runtime.execute_tool(body, ctx, USER))

    assert res["status"] == "ok"
    assert res["tool"] == "query_plans"
    assert res["skill"] == "todo_query"
    # 事件序列与 chat 链路同构：card 夹在调用与结果之间（前端据此先出卡片）
    assert [e["event"] for e in res["events"]] == ["tool_call", "card", "tool_result"]
    # 事件的包络字段与 SSE 同源（seq/ts/elapsed_ms），TS 侧可直接复用同一投影
    assert set(res["events"][0]["data"]) >= {"seq", "ts", "elapsed_ms"}

    entries = ctx.tree.messages("s-gw", with_meta=True)
    assert [e["role"] for e in entries] == ["tool"]
    entry = entries[0]
    assert entry["name"] == "query_plans"
    assert entry["tool_call_id"] == res["call_id"]
    assert entry["_entry_id"]
    # 契约要求的两个 P1-1 字段必须落盘，否则双轨投影无法对齐血缘
    raw = next(
        item for item in ctx.tree.path("s-gw") if item["entry_id"] == entry["_entry_id"]
    )
    assert len(raw.get("content_hash") or "") == 64
    assert raw.get("causality_id")


def test_gateway_rejects_cross_skill_call(tmp_path):
    """网关不是后门：在 visit_log 技能下调取消计划，必须被 guard 拒绝。"""
    ctx, db, _ = _ctx(tmp_path)
    body = routes_runtime.ToolExecBody(
        session_id="s-gw2", tool="cancel_visit_plan", args={"plan_id": "P-1"},
        skill="visit_log",
    )
    res = asyncio.run(routes_runtime.execute_tool(body, ctx, USER))

    assert res["status"] == "denied"
    assert "CAPABILITY_DENIED" in res["output"]
    assert any(a["action"] == "tool.cancel_visit_plan.denied" for a in db.list_audit())


def test_gateway_returns_approval_required_without_blocking(tmp_path):
    """高危工具不能在 HTTP 请求里挂 2 分钟等人点同意；要返回单号让调用方决策。"""
    ctx, db, _ = _ctx(tmp_path)
    plan = ctx.db.create_plan(
        customer_id="c_001", store_id=None, owner_id="sales-001",
        planned_at="2026-12-07T10:00:00+08:00", topic="客户拜访",
    )
    body = routes_runtime.ToolExecBody(
        session_id="s-gw3", tool="cancel_visit_plan", args={"plan_id": plan["plan_id"]},
    )
    res = asyncio.run(routes_runtime.execute_tool(body, ctx, USER))

    assert res["status"] == "approval_required"
    assert res["data"]["approval_id"]
    events = [e["event"] for e in res["events"]]
    assert "approval_required" in events
    assert "tool_result" not in events  # 没有执行，就没有结果
    # 计划状态没被改动 —— 「返回单号」不等于「偷偷执行」
    assert ctx.db.get_plan(plan["plan_id"])["status"] == "planned"


def test_gateway_404s_on_unknown_tool_and_session(tmp_path):
    ctx, _, _ = _ctx(tmp_path)
    with pytest.raises(Exception) as exc:
        asyncio.run(routes_runtime.execute_tool(
            routes_runtime.ToolExecBody(session_id="s", tool="no_such_tool"), ctx, USER,
        ))
    assert "TOOL_NOT_FOUND" in str(exc.value) or "工具不存在" in str(exc.value)

    with pytest.raises(Exception) as exc2:
        asyncio.run(routes_runtime.execute_tool(
            routes_runtime.ToolExecBody(session_id="missing", tool="query_plans"), ctx, USER,
        ))
    assert "SESSION_NOT_FOUND" in str(exc2.value) or "会话不存在" in str(exc2.value)


def test_manifest_reports_same_counts_as_exported_contract(tmp_path):
    """清单里的工具/技能数量必须等于导出物，否则 TS 侧版本校验形同虚设。"""
    import json
    from pathlib import Path

    ctx, _, _ = _ctx(tmp_path)
    data = asyncio.run(routes_runtime.manifest(ctx))
    assert data["contract_version"] == routes_runtime.CONTRACT_VERSION
    assert data["counts"] == {"tools": 11, "skills": 8}  # v0.10 新增 record_sop_step

    root = Path(__file__).resolve().parents[2]
    exported = json.loads((root / "contracts" / "tools.json").read_text(encoding="utf-8"))
    assert data["counts"]["tools"] == len(exported["tools"])

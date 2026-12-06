"""Runtime 接口：跨栈契约清单 + 工具执行网关。

## 这个网关为什么存在

P1-3 的双轨是「同一机制两种技术栈实现」：TS 侧用 Pi Agent SDK 装配 Agent
（`createAgentSession` + `defineTool` + `ResourceLoader` + `SessionManager`），
Python 侧是自研 runtime。两条轨都要**真实执行工具**，否则「一致性」只能靠
比对两份手写文档。

工具的真实业务语义（策略、审批、幂等账本、FSM、审计、输出治理）全在 Python
侧 —— 让 TS 重写一遍业务逻辑，等于制造两个真相。所以 TS 的 `defineTool`
执行体是**这一层**：参数经 Pi 校验后落到 `POST /api/runtime/tool`，走同一条
`ToolPipeline`，拿回同一个 `ToolResult`。

这不是为测试造的旁路：卡片按钮（「签到」「改约」）本来就是「不经 LLM 直接
执行工具」的入口，本网关是它的一般化形态 —— 任何已注册工具都能按名执行，
且**同样过策略与审批**（高危工具会在这里挂起等人工审批，绕不过去）。

## 边界

- 不做 ReAct 循环、不调模型：这里只执行一次已确定的工具调用；
- 不伪造会话：调用结果照常写进 `session_entries`，与 chat 链路的 entry 同构，
  所以双轨对拍比的是同一个契约投影，不是两套日志格式。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.agent.events import EventFactory
from app.agent.hooks import ToolCall
from app.api.deps import get_ctx, get_current_user
from app.auth import ensure_owner_or_manager
from app.config import PROJECT_DIR
from app.context import AppContext
from app.errors import ApiError, not_found
from app.runtime import issue_contract
from app.skills.visit_skills import skill_catalog
from app.utils import new_id

router = APIRouter(prefix="/api/runtime", tags=["runtime"])

CONTRACT_VERSION = "0.2.0"


class ToolExecBody(BaseModel):
    session_id: str
    tool: str = Field(min_length=1)
    args: dict[str, Any] = Field(default_factory=dict)
    #: 主动技能；缺省用工具的注册归属（`ToolSpec.skill`）。传别的技能正是要
    #: 验证「跨技能调用被 guard 挡住」，所以不做静默纠正。
    skill: str | None = None
    #: 是否在网关里等人工审批。默认 False：高危工具只返回 `approval_required`
    #: 与审批单号，由调用方（或测试）另行决策，避免 HTTP 请求挂住几分钟。
    wait_approval: bool = False


async def _require_session(ctx: AppContext, session_id: str, user: dict[str, Any]) -> dict[str, Any]:
    meta = await ctx.state.meta(session_id)
    if not meta:
        raise not_found("SESSION_NOT_FOUND", "会话不存在或已过期")
    ensure_owner_or_manager(user, meta.get("user_id", ""))
    return meta


@router.get("/manifest")
async def manifest(ctx: AppContext = Depends(get_ctx)):
    """TS runtime 启动时拉一次：确认两边消费的是同一版契约。

    版本不一致直接拒绝启动（TS 侧做检查），而不是「跑起来看着差不多」——
    工具 schema 漂移会让模型调用参数悄悄变味，这种问题在演示时看不出来。
    """
    tools = ctx.registry.catalog()
    skills = skill_catalog()
    return {
        "contract_version": CONTRACT_VERSION,
        "backend": {
            "db": ctx.db.dialect,
            "redis": ctx.state.backend,
            "kafka": ctx.events.backend,
            "knowledge": getattr(ctx.knowledge, "backend", "local"),
            "llm": ctx.llm.name,
        },
        "counts": {"tools": len(tools), "skills": len(skills)},
        "tools": tools,
        "skills": skills,
        "agents": ctx.resource_loader.agent_names() if ctx.resource_loader else [],
        "project_dir": str(PROJECT_DIR),
    }


@router.post("/tool")
async def execute_tool(
    body: ToolExecBody,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """执行一次工具调用，返回终态 + 完整事件序列（SSE 同构的事件包络）。"""
    await _require_session(ctx, body.session_id, user)

    spec = ctx.registry.get(body.tool)
    if spec is None:
        raise ApiError(404, "TOOL_NOT_FOUND", f"工具不存在：{body.tool}")

    user_id = user["user_id"]
    role = user.get("role") or "sales"
    skill = body.skill if body.skill is not None else (spec.skill or "")
    trace_id = new_id("tr")
    turn_id = new_id("turn")
    call_id = new_id("c")

    session = ctx.orchestrator._session()  # noqa: SLF001  Turn 快照优先，与 chat 链路同一口径
    contract = issue_contract(
        turn_id=turn_id, step=0, call_id=call_id,
        agent_name=session.name,
        capability_fingerprint=session.capability_fingerprint(),
        active_skill=skill, tool_name=spec.name, user_id=user_id, role=role,
    )
    call = ToolCall(
        call_id=call_id, name=spec.name, args=dict(body.args), spec=spec,
        label=spec.label, risk=spec.risk,
    )
    emit = EventFactory()
    events: list[dict[str, Any]] = []
    pending_approval: str | None = None

    agen = ctx.orchestrator.pipeline.run(
        call, user_id=user_id, session_id=body.session_id,
        trace_id=trace_id, skill=skill, emit=emit, contract=contract,
    )
    try:
        async for event in agen:
            events.append(event)
            if event.get("event") == "approval_required" and not body.wait_approval:
                # 生成器下一次推进会阻塞在 approvals.wait() 上；此时关闭即可，
                # 审批单已落库，决策走 /api/approvals 那条既有路径。
                pending_approval = (event.get("data") or {}).get("approval_id")
                break
    finally:
        await agen.aclose()

    outcome = call.result
    if outcome is None:
        # 审批挂起：没有终态，返回可继续的语义而不是假装成功。
        # output 写成可读句子而不是常量：这个字段是给模型/调用方读的，
        # 两条轨（这里与 TS 侧 defineTool）都不该各自改写它 —— 一旦各自改写，
        # 「同一输入同一输出」就不再成立。
        return {
            "status": "approval_required",
            "output": (
                f"需要人工审批：{spec.label}（审批单 {pending_approval}），"
                "已提交等待处理；本次未执行。"
            ),
            "data": {"approval_id": pending_approval},
            "tool": spec.name,
            "skill": skill,
            "turn_id": turn_id,
            "call_id": call_id,
            "trace_id": trace_id,
            "events": events,
        }

    # 与会话树写入保持同构：chat 链路的 tool entry 也是这样落盘的，
    # 双轨对拍的会话投影因此可比。
    ctx.tree.append(
        session_id=body.session_id, parent_id=None, role="tool",
        content=(outcome.output or ""), tool_call_id=call_id, name=spec.name,
        card=(outcome.data or {}).get("card"),
    )

    return {
        "status": outcome.status,
        "output": outcome.output,
        "data": outcome.data,
        "tool": spec.name,
        "skill": skill,
        "decision": outcome.decision,
        "risk": outcome.risk,
        "latency_ms": outcome.latency_ms,
        "turn_id": turn_id,
        "call_id": call_id,
        "trace_id": trace_id,
        "events": events,
    }

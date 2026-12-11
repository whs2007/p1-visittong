"""拜访业务 REST：待办/计划/客户/门店/导出/健康检查/Skill 目录/工具启停（鉴权版）。"""
from __future__ import annotations

import csv
import io
import json
from datetime import date as date_cls
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, File, Response, UploadFile
from pydantic import BaseModel

from app.api.deps import get_ctx, get_current_user
from app.auth import (
    can_access_owner,
    ensure_manager,
    ensure_owner_or_manager,
    is_manager,
)
from app.context import AppContext
from app.domain.fsm import FSM
from app.errors import ApiError, not_found
from app.skills.visit_skills import skill_catalog

router = APIRouter(prefix="/api", tags=["visit"])


@router.get("/health")
async def health(ctx: AppContext = Depends(get_ctx)):
    """探活：进程 + 存储可用性（不暴露敏感信息）。"""
    checks = {"db": "ok", "redis": ctx.state.backend}
    try:
        ctx.db.get_user("sales-001")
    except Exception:  # noqa: BLE001
        checks["db"] = "error"
    return {
        "status": "ok" if checks["db"] == "ok" else "degraded",
        "llm_mode": ctx.llm.name,
        "redis": ctx.state.backend,
        "redis_reason": getattr(ctx.state, "backend_reason", ""),
        "db": ctx.db.dialect,
        "kafka": ctx.events.backend,
        "kafka_reason": getattr(ctx.events, "backend_reason", ""),
        "auth_mode": ctx.settings.auth_mode,
        "checks": checks,
        "version": ctx.settings.version,
    }


@router.get("/config")
async def config(ctx: AppContext = Depends(get_ctx)):
    return {
        "app": ctx.settings.app_name,
        "llm_mode": ctx.llm.name,
        "model": ctx.settings.llm_model,
        "redis": ctx.state.backend,
        "auth_mode": ctx.settings.auth_mode,
        "version": ctx.settings.version,
    }


@router.get("/me")
async def me(user: dict[str, Any] = Depends(get_current_user)):
    return user


@router.get("/todos")
async def todos(
    date: str = "today",
    status: str | None = None,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """待办列表。

    - `date=today` 默认按到期日过滤；`date=all` 表示不限日期；
    - `status=open|done|cancelled|overdue|all`，`overdue` 是派生视图（open 且已过期）。
    默认行为保持不变，避免前端旧调用拿到不同结果。
    """
    day = None if date in ("all", "", "none") else (
        date_cls.today().isoformat() if date in ("today", None) else date
    )
    if status and status not in ("open", "done", "cancelled", "overdue", "all"):
        raise ApiError(400, "INVALID_TODO_STATUS", "status 只能是 open/done/cancelled/overdue/all")
    items = ctx.db.list_todos(user["user_id"], day, status)
    return {"day": day, "status": status or "all", "todos": items}


class TodoBatchBody(BaseModel):
    todo_ids: list[str]


@router.post("/todos/batch-complete")
async def batch_complete_todos(
    body: TodoBatchBody,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """批量核销。

    单条 PATCH 一次只能关一个，真实场景是"开完会一次勾掉 5 条"。
    逐条校验归属并逐条返回结果：批量接口最忌讳"整批成功或整批失败"——
    一条不属于你的待办会让整批回滚，用户只能一条条试。
    """
    ids = list(dict.fromkeys(body.todo_ids))  # 去重且保序
    if not ids:
        raise ApiError(400, "EMPTY_TODO_IDS", "todo_ids 不能为空")
    if len(ids) > 100:
        raise ApiError(400, "TOO_MANY_TODOS", "单次最多核销 100 条")
    succeeded: list[str] = []
    failed: list[dict[str, str]] = []
    for todo_id in ids:
        todo = ctx.db.get_todo(todo_id)
        if todo is None:
            failed.append({"todo_id": todo_id, "reason": "not_found"})
            continue
        if not can_access_owner(user, todo.get("owner_id", "")):
            failed.append({"todo_id": todo_id, "reason": "forbidden"})
            continue
        if todo.get("status") == "done":
            succeeded.append(todo_id)  # 幂等：已核销不报错
            continue
        if todo.get("status") == "cancelled":
            failed.append({"todo_id": todo_id, "reason": "cancelled"})
            continue
        ctx.db.set_todo_status(todo_id, "done")
        if ctx.governance is not None:
            ctx.governance.record(
                action="todo.complete",
                actor=user["user_id"], actor_role=user.get("role", ""),
                target_type="todo", target_id=todo_id,
                before={"status": todo.get("status")}, after={"status": "done", "batch": True},
            )
        succeeded.append(todo_id)
    return {"succeeded": succeeded, "failed": failed, "count": len(succeeded)}


class TodoStatusBody(BaseModel):
    status: str


@router.patch("/todos/{todo_id}")
async def update_todo(
    todo_id: str,
    body: TodoStatusBody,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """待办核销 / 取消。原实现只有"建"和"提醒"，没有"关闭"——

    待办闭环缺了最后一环，核销率这个业务指标也就无从谈起（docs/18 审计）。
    """
    todo = ctx.db.get_todo(todo_id)
    if todo is None:
        raise not_found("TODO_NOT_FOUND", "待办不存在")
    ensure_owner_or_manager(user, todo.get("owner_id", ""))
    if body.status not in ("open", "done", "cancelled"):
        raise ApiError(400, "INVALID_TODO_STATUS", "status 只能是 open / done / cancelled")
    before = {"status": todo.get("status")}
    updated = ctx.db.set_todo_status(todo_id, body.status)
    if ctx.governance is not None:
        ctx.governance.record(
            action="todo.complete" if body.status == "done" else "todo.update",
            actor=user["user_id"], actor_role=user.get("role", ""),
            target_type="todo", target_id=todo_id,
            before=before, after={"status": body.status},
        )
    return {"todo": updated}


@router.get("/plans")
async def plans(
    status: str | None = None,
    date: str | None = None,
    scope: str = "self",
    limit: int = 200,
    offset: int = 0,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """计划列表。`scope=team` 让主管看到全量（与业务看板同一套可见性）。

    默认仍是 self：销售的工作台是"我今天跑哪几家"，不是"全公司在跑什么"。
    团队视角必须显式请求，且只对主管开放——不把"看别人"做成默认行为。

    分页是刚需而不是优化：团队视角一开，不带上限就是"一次返回全公司三个月的计划"。
    """
    day = None if date in (None, "", "all") else ("today" if date == "today" else date)
    if day == "today":
        from datetime import date as date_cls

        day = date_cls.today().isoformat()
    owner_id: str | None = user["user_id"]
    if scope == "team":
        ensure_manager(user, action="查看团队计划")
        owner_id = None
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    # 多取一条判断 has_more，省一次 COUNT；也避免"刚好整页"时误判为还有下一页
    rows = ctx.db.list_plans(
        owner_id, status=status, day=day, limit=limit + 1, offset=offset
    )
    return {
        "plans": rows[:limit],
        "scope": scope,
        "limit": limit,
        "offset": offset,
        "has_more": len(rows) > limit,
    }


@router.get("/plans/{plan_id}")
async def plan_detail(
    plan_id: str,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    plan = ctx.db.get_plan(plan_id)
    if not plan:
        raise not_found("PLAN_NOT_FOUND", "计划不存在")
    ensure_owner_or_manager(user, plan.get("owner_id", ""))
    checkins = ctx.db.list_checkins(plan_id)
    changes = ctx.db._rows(  # noqa: SLF001
        "SELECT * FROM plan_change_log WHERE plan_id=? ORDER BY changed_at DESC", (plan_id,)
    )
    transitions = ctx.db.list_state_transitions("plan", plan_id)
    return {"plan": plan, "checkins": checkins, "changes": changes, "transitions": transitions}


@router.get("/plans/{plan_id}/effectiveness")
async def plan_effectiveness(
    plan_id: str,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """拜访有效性快照（签退时算一次，之后不随日志修改而变）。"""
    plan = ctx.db.get_plan(plan_id)
    if not plan:
        raise not_found("PLAN_NOT_FOUND", "计划不存在")
    ensure_owner_or_manager(user, plan.get("owner_id", ""))
    snapshot = ctx.db.get_effectiveness(plan_id)
    return {
        "plan_id": plan_id,
        "status": plan.get("status"),
        "effectiveness": snapshot,
        "sop_progress": ctx.db.list_sop_progress(plan_id),
    }


@router.get("/export/visits.csv")
async def export_visits(
    from_date: str | None = None,
    to_date: str | None = None,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """拜访记录导出（CSV）。

    为什么用 CSV 而不是直接返回 JSON：
    - 主管的真实动作是"导进 Excel 再看"，CSV + BOM 是最短路径；
    - 导出是读模型，不写库、不发通知，属于低风险操作，不需要审批。

    日期口径：按 `planned_at` 过滤（业务上"这段时间的拜访"），
    区间为左闭右闭的日历日，内部转成左闭右开，避免 23:59:59 的边界漏数。
    """
    today = date_cls.today()
    try:
        start_day = date_cls.fromisoformat(from_date) if from_date else today - timedelta(days=6)
        end_day = date_cls.fromisoformat(to_date) if to_date else today
    except ValueError as exc:
        raise ApiError(400, "INVALID_DATE", "日期格式应为 YYYY-MM-DD") from exc
    if end_day < start_day:
        raise ApiError(400, "INVALID_DATE", "结束日期不能早于开始日期")
    if (end_day - start_day).days > 366:
        raise ApiError(400, "RANGE_TOO_LARGE", "单次最多导出 366 天")

    start_iso = f"{start_day.isoformat()}T00:00:00"
    end_iso = f"{(end_day + timedelta(days=1)).isoformat()}T00:00:00"
    owner_id = None if is_manager(user) else user["user_id"]
    rows = ctx.db.export_visit_rows(start=start_iso, end=end_iso, owner_id=owner_id)

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([
        "计划ID", "计划时间", "状态", "客户", "门店", "门店地址", "区域", "负责人",
        "签到时间", "签到距离(米)", "停留(分钟)", "是否有效", "无效原因", "日志摘要",
    ])
    for row in rows:
        effective = row.get("effective")
        missing = row.get("missing_json") or "[]"
        try:
            reasons = "；".join(json.loads(missing))
        except (TypeError, ValueError):
            reasons = ""
        writer.writerow([
            row.get("plan_id", ""),
            row.get("planned_at", ""),
            row.get("status", ""),
            row.get("customer_name", "") or "",
            row.get("store_name", "") or "",
            row.get("store_address", "") or "",
            row.get("store_region", "") or "",
            row.get("owner_id", ""),
            row.get("checked_at", "") or "",
            row.get("distance_m", "") if row.get("distance_m") is not None else "",
            row.get("duration_min", "") if row.get("duration_min") is not None else "",
            "" if effective is None else ("是" if int(effective) else "否"),
            reasons,
            (row.get("log_summary") or "").replace("\n", " "),
        ])

    filename = f"visits_{start_day.isoformat()}_{end_day.isoformat()}.csv"
    # BOM 不是可选项：没有它 Excel 打开中文列名是乱码，业务方会直接认为"导出坏了"。
    content = "\ufeff" + buffer.getvalue()
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Export-Rows": str(len(rows)),
        },
    )


class PlanCreateBody(BaseModel):
    customer_id: str | None = None
    customer: str | None = None
    planned_at: str
    topic: str = "客户拜访"
    store_id: str | None = None


class PlanUpdateBody(BaseModel):
    planned_at: str | None = None
    topic: str | None = None
    store_id: str | None = None


def _resolve_manual_customer(ctx: AppContext, body: PlanCreateBody) -> dict[str, Any]:
    customer = None
    if body.customer_id:
        customer = ctx.db.get_customer(body.customer_id)
    elif body.customer:
        hits = ctx.db.search_customers(body.customer)
        customer = hits[0] if len(hits) == 1 else None
    if customer is None:
        raise ApiError(400, "CUSTOMER_NOT_FOUND", "请提供唯一的 customer_id 或客户全称")
    return customer


def _ensure_store_belongs(ctx: AppContext, store_id: str | None, customer_id: str) -> None:
    """门店必须属于该客户。

    没有这一步时，计划可以挂一个别的客户的门店：签到按门店坐标算距离，
    结果就是"在 A 客户门店签到、记到 B 客户名下"，数据一旦写进去无法自动纠正。
    """
    if not store_id:
        return
    store = ctx.db.get_store(store_id)
    if store is None:
        raise ApiError(400, "STORE_NOT_FOUND", "门店不存在")
    if store["customer_id"] != customer_id:
        raise ApiError(
            400, "STORE_CUSTOMER_MISMATCH",
            "门店不属于该客户，请重新选择门店",
        )
    if (store.get("status") or "active") != "active":
        # 停用门店不能再接新计划：它可能已经关店/迁址，坐标失效，
        # 按旧坐标算距离会给出错误的"到店"判定。
        raise ApiError(400, "STORE_DISABLED", "该门店已停用，请重新选择门店")


# --------------------------------------------------------------------------- #
# 主数据：客户 / 门店
# --------------------------------------------------------------------------- #
class CustomerCreateBody(BaseModel):
    name: str
    alias: str = ""
    brand: str = ""


class StoreCreateBody(BaseModel):
    customer_id: str
    name: str
    address: str = ""
    lng: float | None = None
    lat: float | None = None
    region: str = ""


class CustomerUpdateBody(BaseModel):
    name: str | None = None
    alias: str | None = None
    brand: str | None = None


class StoreUpdateBody(BaseModel):
    name: str | None = None
    address: str | None = None
    lng: float | None = None
    lat: float | None = None
    region: str | None = None


@router.get("/users")
async def list_users(
    role: str | None = None,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """用户列表（仅 id/name/role/region）。

    用途是"把客户转给谁"、按人筛选。销售也能读——他们没有转移权限，
    但需要知道同事是谁（否则看板/筛选的人名只能靠猜）。不返回任何凭证字段。
    """
    return {"users": ctx.db.list_users(role)}


@router.get("/customers")
async def customers(
    include_disabled: int = 0,
    q: str | None = None,
    limit: int = 500,
    offset: int = 0,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """客户列表。销售只看自己的，主管看全量（与计划/待办同一套可见性）。

    默认不含停用客户：建计划时不该从"已终止合作"的客户里挑。
    `include_disabled=1` 供历史报表与主数据维护页使用。

    默认 500 是兼容值（前端不传参时行为不变）；主管视角客户上千时用
    limit/offset 翻页，has_more 仍然用 limit+1 判断。
    """
    owner_id = None if is_manager(user) else user["user_id"]
    limit = max(1, min(int(limit), 1000))
    offset = max(0, int(offset))
    rows = ctx.db.list_customers(
        owner_id,
        include_disabled=bool(include_disabled),
        keyword=q,
        limit=limit + 1,
        offset=offset,
    )
    return {
        "customers": rows[:limit],
        "limit": limit,
        "offset": offset,
        "has_more": len(rows) > limit,
    }


@router.post("/customers")
async def create_customer(
    body: CustomerCreateBody,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    name = (body.name or "").strip()
    if not name:
        raise ApiError(400, "INVALID_CUSTOMER", "客户名称不能为空")
    if len(name) > 64:
        raise ApiError(400, "INVALID_CUSTOMER", "客户名称不能超过 64 字")
    existing = ctx.db.find_customer_by_name(name, user["user_id"])
    if existing is not None:
        # 同负责人下重名会让"按名称唯一匹配"直接失效，宁可拒绝也不静默复用。
        raise ApiError(409, "CUSTOMER_DUPLICATED", f"客户「{name}」已存在")
    customer = ctx.db.create_customer(
        name=name, owner_id=user["user_id"], alias=body.alias, brand=body.brand
    )
    ctx.db.add_audit(
        actor=user["user_id"], action="customer.create",
        target_type="customer", target_id=customer["customer_id"],
        after={"name": name},
    )
    return {"customer": customer}


@router.patch("/customers/{customer_id}")
async def update_customer(
    customer_id: str,
    body: CustomerUpdateBody,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """编辑客户。只允许改名称/别名/品牌；归属与状态有独立入口。"""
    customer = ctx.db.get_customer(customer_id)
    if customer is None:
        raise not_found("CUSTOMER_NOT_FOUND", "客户不存在")
    ensure_owner_or_manager(user, customer.get("owner_id", ""))
    changes = {k: v for k, v in body.model_dump().items() if v is not None}
    if not changes:
        raise ApiError(400, "INVALID_CUSTOMER", "没有可修改字段")
    if "name" in changes:
        new_name = str(changes["name"]).strip()
        if not new_name:
            raise ApiError(400, "INVALID_CUSTOMER", "客户名称不能为空")
        if len(new_name) > 64:
            raise ApiError(400, "INVALID_CUSTOMER", "客户名称不能超过 64 字")
        # 改名同样要去重：重名会让"按名称唯一匹配"（建计划时的降级通道）失效
        dup = ctx.db.find_customer_by_name(new_name, customer["owner_id"])
        if dup is not None and dup["customer_id"] != customer_id:
            raise ApiError(409, "CUSTOMER_DUPLICATED", f"客户「{new_name}」已存在")
        changes["name"] = new_name
    updated = ctx.db.update_customer(customer_id, changes)
    ctx.db.add_audit(
        actor=user["user_id"], action="customer.update",
        target_type="customer", target_id=customer_id,
        before={k: customer.get(k) for k in changes}, after=changes,
    )
    return {"customer": updated}


@router.post("/customers/{customer_id}/disable")
async def disable_customer(
    customer_id: str,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """停用客户（软删）。

    不做物理删除：历史计划、签到、纪要都指向它，删掉等于删掉历史。
    停用后不能再建新计划，但历史数据仍可查询与导出。
    """
    customer = ctx.db.get_customer(customer_id)
    if customer is None:
        raise not_found("CUSTOMER_NOT_FOUND", "客户不存在")
    ensure_owner_or_manager(user, customer.get("owner_id", ""))
    if (customer.get("status") or "active") == "disabled":
        return {"customer": customer, "changed": False}
    updated = ctx.db.set_customer_status(customer_id, "disabled")
    ctx.db.add_audit(
        actor=user["user_id"], action="customer.disable",
        target_type="customer", target_id=customer_id,
        before={"status": "active"}, after={"status": "disabled"},
    )
    return {"customer": updated, "changed": True}


@router.post("/customers/{customer_id}/enable")
async def enable_customer(
    customer_id: str,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    customer = ctx.db.get_customer(customer_id)
    if customer is None:
        raise not_found("CUSTOMER_NOT_FOUND", "客户不存在")
    ensure_owner_or_manager(user, customer.get("owner_id", ""))
    if (customer.get("status") or "active") == "active":
        return {"customer": customer, "changed": False}
    updated = ctx.db.set_customer_status(customer_id, "active")
    ctx.db.add_audit(
        actor=user["user_id"], action="customer.enable",
        target_type="customer", target_id=customer_id,
        before={"status": "disabled"}, after={"status": "active"},
    )
    return {"customer": updated, "changed": True}


class CustomerTransferBody(BaseModel):
    to_owner_id: str
    migrate_open_plans: bool = True
    reason: str = ""


def _transfer_target(ctx: AppContext, to_owner_id: str) -> dict[str, Any]:
    """转移目标必须是已存在的销售。

    不允许转给主管：主管是"看全量"的角色，把客户挂到主管名下会让
    「销售只看自己」这条可见性规则出现一个永久豁免，之后谁也说不清
    这些客户到底归谁跟。
    """
    target = ctx.db.get_user(to_owner_id)
    if target is None:
        raise not_found("USER_NOT_FOUND", "目标用户不存在")
    if target.get("role") != "sales":
        raise ApiError(
            400, "INVALID_TRANSFER_TARGET",
            f"只能转给销售角色，目标「{target.get('name') or to_owner_id}」是 {target.get('role')}",
        )
    return target


@router.get("/customers/{customer_id}/transfer/preview")
async def preview_customer_transfer(
    customer_id: str,
    to_owner_id: str,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """转移预检：转之前先看清"带走什么、留下什么"。

    没有预检的转移是盲转：主管点完才发现这个客户还有 12 条未完成计划、
    8 条待办，而新负责人今天已经排满了。影响面必须能先看到再决定。
    """
    ensure_manager(user, action="查看客户归属转移预检")
    customer = ctx.db.get_customer(customer_id)
    if customer is None:
        raise not_found("CUSTOMER_NOT_FOUND", "客户不存在")
    target = _transfer_target(ctx, to_owner_id)
    return {
        "customer": {
            "customer_id": customer["customer_id"],
            "name": customer.get("name"),
            "status": customer.get("status") or "active",
            "owner_id": customer.get("owner_id"),
        },
        "target": {
            "user_id": target["user_id"],
            "name": target.get("name"),
            "region": target.get("region"),
            "workload": ctx.db.owner_workload(target["user_id"]),
        },
        "impact": ctx.db.customer_transfer_impact(customer_id),
        "policy": {
            "migrate_open_plans": True,
            "history_kept": True,
            "note": "未完成计划随客户转移；已完成/已取消计划保留原负责人，历史业绩不变",
        },
    }


@router.post("/customers/{customer_id}/transfer")
async def transfer_customer(
    customer_id: str,
    body: CustomerTransferBody,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """转移客户归属（换负责人）。

    三条口径：
    1. 只有主管能发起——转移会同时改动多个人的业绩口径，属于治理动作；
    2. 停用客户不能转移——已经终止合作的客户换个人挂没有业务意义，
       只会让"停用闸门"多一条绕过路径（先转移再启用）；
    3. 未完成计划随客户走，历史计划不动（理由见 `transfer_customer` 注释）。
    """
    ensure_manager(user, action="转移客户归属")
    customer = ctx.db.get_customer(customer_id)
    if customer is None:
        raise not_found("CUSTOMER_NOT_FOUND", "客户不存在")
    if (customer.get("status") or "active") == "disabled":
        raise ApiError(409, "CUSTOMER_DISABLED", "客户已停用，不能转移归属；请先启用")
    target = _transfer_target(ctx, body.to_owner_id)
    if (customer.get("owner_id") or "") == body.to_owner_id:
        return {
            "changed": False,
            "customer": customer,
            "previous_owner_id": customer.get("owner_id"),
            "moved_plans": [],
            "note": "目标负责人与当前一致，未做任何修改",
        }
    result = ctx.db.transfer_customer(
        customer_id,
        body.to_owner_id,
        migrate_open_plans=body.migrate_open_plans,
        actor=user["user_id"],
    )
    ctx.db.add_audit(
        actor=user["user_id"], action="customer.transfer",
        target_type="customer", target_id=customer_id,
        before={"owner_id": result["previous_owner_id"]},
        after={
            "owner_id": body.to_owner_id,
            "moved_plans": len(result["moved_plans"]),
            "migrate_open_plans": body.migrate_open_plans,
            "reason": body.reason,
        },
    )
    if getattr(ctx, "governance", None) is not None:
        ctx.governance.record(
            action="customer.transfer",
            actor=user["user_id"], actor_role=str(user.get("role") or ""),
            target_type="customer", target_id=customer_id,
            before={"owner_id": result["previous_owner_id"]},
            after={
                "owner_id": body.to_owner_id,
                "moved_plans": len(result["moved_plans"]),
            },
            reason=body.reason or "owner transfer by manager",
        )
    return {
        "changed": True,
        "customer": ctx.db.get_customer(customer_id),
        "previous_owner_id": result["previous_owner_id"],
        "moved_plans": result["moved_plans"],
        "moved_count": len(result["moved_plans"]),
        "migrate_open_plans": body.migrate_open_plans,
        "target": {"user_id": target["user_id"], "name": target.get("name")},
    }


@router.get("/stores")
async def stores(
    customer_id: str,
    include_disabled: int = 0,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    customer = ctx.db.get_customer(customer_id)
    if customer is None:
        raise not_found("CUSTOMER_NOT_FOUND", "客户不存在")
    ensure_owner_or_manager(user, customer.get("owner_id", ""))
    return {
        "stores": ctx.db.list_stores(customer_id, include_disabled=bool(include_disabled)),
    }


@router.post("/stores")
async def create_store(
    body: StoreCreateBody,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    customer = ctx.db.get_customer(body.customer_id)
    if customer is None:
        raise not_found("CUSTOMER_NOT_FOUND", "客户不存在")
    ensure_owner_or_manager(user, customer.get("owner_id", ""))
    if (customer.get("status") or "active") != "active":
        raise ApiError(409, "CUSTOMER_DISABLED", "客户已停用，请先启用再新增门店")
    name = (body.name or "").strip()
    if not name:
        raise ApiError(400, "INVALID_STORE", "门店名称不能为空")
    if body.lng is not None and not (-180 <= body.lng <= 180):
        raise ApiError(400, "INVALID_STORE", "经度超出范围")
    if body.lat is not None and not (-90 <= body.lat <= 90):
        raise ApiError(400, "INVALID_STORE", "纬度超出范围")
    if ctx.db.find_store_by_name(body.customer_id, name) is not None:
        raise ApiError(409, "STORE_DUPLICATED", f"该客户下已有门店「{name}」")
    store = ctx.db.create_store(
        customer_id=body.customer_id, name=name, address=body.address,
        lng=body.lng, lat=body.lat, region=body.region,
    )
    ctx.db.add_audit(
        actor=user["user_id"], action="store.create",
        target_type="store", target_id=store["store_id"],
        after={"name": name, "customer_id": body.customer_id},
    )
    return {"store": store}


@router.patch("/stores/{store_id}")
async def update_store(
    store_id: str,
    body: StoreUpdateBody,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """编辑门店。改坐标会直接影响签到判定，所以每次都写审计（before/after 含坐标）。"""
    store = ctx.db.get_store(store_id)
    if store is None:
        raise not_found("STORE_NOT_FOUND", "门店不存在")
    customer = ctx.db.get_customer(store["customer_id"])
    ensure_owner_or_manager(user, (customer or {}).get("owner_id", ""))
    # exclude_unset 区分「没传这个字段」与「显式传 null」：
    # 前者不改，后者用于清空坐标（门店搬迁后旧坐标留着比空着更危险）。
    # 用 model_dump() 全量取值的写法做不到这一点，会把「清空坐标」静默忽略。
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise ApiError(400, "INVALID_STORE", "没有可修改字段")
    if "name" in changes:
        new_name = str(changes["name"]).strip()
        if not new_name:
            raise ApiError(400, "INVALID_STORE", "门店名称不能为空")
        dup = ctx.db.find_store_by_name(store["customer_id"], new_name)
        if dup is not None and dup["store_id"] != store_id:
            raise ApiError(409, "STORE_DUPLICATED", f"该客户下已有门店「{new_name}」")
        changes["name"] = new_name
    if "lng" in changes and changes["lng"] is not None and not (-180 <= changes["lng"] <= 180):
        raise ApiError(400, "INVALID_STORE", "经度超出范围")
    if "lat" in changes and changes["lat"] is not None and not (-90 <= changes["lat"] <= 90):
        raise ApiError(400, "INVALID_STORE", "纬度超出范围")
    updated = ctx.db.update_store(store_id, changes)
    ctx.db.add_audit(
        actor=user["user_id"], action="store.update",
        target_type="store", target_id=store_id,
        before={k: store.get(k) for k in changes}, after=changes,
    )
    return {"store": updated}


@router.post("/stores/{store_id}/disable")
async def disable_store(
    store_id: str,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """停用门店：关店/迁址后不能再用旧坐标接新计划。"""
    store = ctx.db.get_store(store_id)
    if store is None:
        raise not_found("STORE_NOT_FOUND", "门店不存在")
    customer = ctx.db.get_customer(store["customer_id"])
    ensure_owner_or_manager(user, (customer or {}).get("owner_id", ""))
    if (store.get("status") or "active") == "disabled":
        return {"store": store, "changed": False}
    updated = ctx.db.set_store_status(store_id, "disabled")
    ctx.db.add_audit(
        actor=user["user_id"], action="store.disable",
        target_type="store", target_id=store_id,
        before={"status": "active"}, after={"status": "disabled"},
    )
    return {"store": updated, "changed": True}


@router.post("/stores/{store_id}/enable")
async def enable_store(
    store_id: str,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    store = ctx.db.get_store(store_id)
    if store is None:
        raise not_found("STORE_NOT_FOUND", "门店不存在")
    customer = ctx.db.get_customer(store["customer_id"])
    ensure_owner_or_manager(user, (customer or {}).get("owner_id", ""))
    if (store.get("status") or "active") == "active":
        return {"store": store, "changed": False}
    updated = ctx.db.set_store_status(store_id, "active")
    ctx.db.add_audit(
        actor=user["user_id"], action="store.enable",
        target_type="store", target_id=store_id,
        before={"status": "disabled"}, after={"status": "active"},
    )
    return {"store": updated, "changed": True}


# ---------------------------------------------------------------------- #
# 主数据批量导入（v0.14）
# 真实动作是"销售把 Excel 名单发过来"，逐条手敲 200 个客户不现实。
# 设计取舍：**部分成功**，不整体回滚。批量导入的价值是"尽力导入 + 明细可查"，
# 一行格式错就整批失败，用户还得自己找是哪一行，反而更难用。
# ---------------------------------------------------------------------- #
_IMPORT_MAX_BYTES = 1_000_000
_IMPORT_MAX_ROWS = 500


def _decode_csv(raw: bytes) -> str:
    """Excel 导出默认带 BOM（utf-8-sig），国内用户也可能存成 GBK。

    先试 utf-8-sig 再试 gb18030：顺序反了会把 UTF-8 中文解成乱码却不报错，
    比直接抛异常更糟——导入"成功"了，客户名全是问号。
    """
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ApiError(400, "INVALID_CSV_ENCODING", "CSV 编码不支持，请另存为 UTF-8")


def _pick(row: dict[str, Any], *names: str) -> str:
    """按列名取值，中英文表头都认。Excel 模板是业务方自己起的名字。"""
    for name in names:
        if name in row:
            value = row[name]
            if value is None:
                continue
            text = str(value).strip()
            if text:
                return text
    return ""


def _parse_coord(value: str, *, field: str) -> float | None:
    if not value:
        return None
    try:
        return float(value)
    except ValueError as exc:
        raise ApiError(400, "INVALID_COORD", f"{field} 不是数字：{value}") from exc


async def _read_csv_rows(file: UploadFile) -> list[dict[str, Any]]:
    raw = await file.read()
    if len(raw) > _IMPORT_MAX_BYTES:
        raise ApiError(
            413, "IMPORT_TOO_LARGE",
            f"文件超过 {_IMPORT_MAX_BYTES // 1000}KB，请拆分后导入",
        )
    if not raw.strip():
        raise ApiError(400, "EMPTY_CSV", "文件为空")
    reader = csv.DictReader(io.StringIO(_decode_csv(raw)))
    if not reader.fieldnames:
        raise ApiError(400, "INVALID_CSV", "缺少表头行")
    rows = [row for row in reader if any((v or "").strip() for v in row.values() if v is not None)]
    if not rows:
        raise ApiError(400, "EMPTY_CSV", "没有数据行")
    if len(rows) > _IMPORT_MAX_ROWS:
        raise ApiError(
            400, "TOO_MANY_ROWS",
            f"单次最多导入 {_IMPORT_MAX_ROWS} 行，当前 {len(rows)} 行",
        )
    return rows


@router.post("/import/customers.csv")
async def import_customers_csv(
    file: UploadFile = File(...),
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """批量导入客户：列 `name`（必填）、`alias`、`brand`。

    幂等口径是"同名跳过"而不是"更新"：导入是补录，不是批量改主数据。
    真要改名走 PATCH 单条，那里有重名校验和 before/after 审计。
    """
    rows = await _read_csv_rows(file)
    created: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for line, row in enumerate(rows, start=2):  # 第 1 行是表头
        name = _pick(row, "name", "名称", "客户名称", "客户")
        if not name:
            errors.append({"line": line, "reason": "缺少客户名称"})
            continue
        if len(name) > 64:
            errors.append({"line": line, "name": name, "reason": "客户名称超过 64 字"})
            continue
        if ctx.db.find_customer_by_name(name, user["user_id"]) is not None:
            skipped.append({"line": line, "name": name, "reason": "同名客户已存在"})
            continue
        customer = ctx.db.create_customer(
            name=name,
            owner_id=user["user_id"],
            alias=_pick(row, "alias", "别名"),
            brand=_pick(row, "brand", "品牌"),
        )
        created.append(
            {"line": line, "customer_id": customer["customer_id"], "name": name}
        )
    ctx.db.add_audit(
        actor=user["user_id"], action="customer.import",
        target_type="customer", target_id="",
        after={
            "total": len(rows), "created": len(created),
            "skipped": len(skipped), "errors": len(errors),
        },
    )
    return {
        "total": len(rows),
        "created": len(created),
        "skipped": len(skipped),
        "failed": len(errors),
        "items": created[:50],
        "skipped_items": skipped[:50],
        "errors": errors[:50],
        "truncated": len(created) > 50 or len(skipped) > 50 or len(errors) > 50,
    }


@router.post("/import/stores.csv")
async def import_stores_csv(
    file: UploadFile = File(...),
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """批量导入门店：`customer_id`（或 `customer_name`）、`name`、`address`、`lng`、`lat`、`region`。

    客户定位优先用 id：同名客户是允许存在的（不同销售各自维护），
    只用名字匹配会往错误的客户下挂门店——这类错误在导入汇总里看不出来，
    只有当事人发现"我的门店多了几个陌生的"才会暴露。
    """
    rows = await _read_csv_rows(file)
    created: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for line, row in enumerate(rows, start=2):
        name = _pick(row, "name", "门店名称", "门店")
        if not name:
            errors.append({"line": line, "reason": "缺少门店名称"})
            continue
        if len(name) > 64:
            errors.append({"line": line, "name": name, "reason": "门店名称超过 64 字"})
            continue
        customer_id = _pick(row, "customer_id", "客户ID", "客户id")
        if customer_id:
            customer = ctx.db.get_customer(customer_id)
        else:
            customer_name = _pick(row, "customer_name", "客户名称", "客户")
            if not customer_name:
                errors.append({"line": line, "name": name, "reason": "缺少客户ID或客户名称"})
                continue
            customer = ctx.db.find_customer_by_name(customer_name, user["user_id"])
            if customer is None:
                errors.append(
                    {"line": line, "name": name, "reason": f"找不到客户「{customer_name}」"}
                )
                continue
        if customer is None:
            errors.append({"line": line, "name": name, "reason": f"客户不存在：{customer_id}"})
            continue
        if not can_access_owner(user, customer.get("owner_id")):
            errors.append({"line": line, "name": name, "reason": "无权在该客户下建门店"})
            continue
        if (customer.get("status") or "active") == "disabled":
            errors.append({"line": line, "name": name, "reason": "客户已停用，不能新增门店"})
            continue
        if ctx.db.find_store_by_name(customer["customer_id"], name) is not None:
            skipped.append({"line": line, "name": name, "reason": "该客户下已有同名门店"})
            continue
        try:
            lng = _parse_coord(_pick(row, "lng", "经度"), field="经度")
            lat = _parse_coord(_pick(row, "lat", "纬度"), field="纬度")
        except ApiError as exc:
            errors.append({"line": line, "name": name, "reason": exc.detail})
            continue
        if (lng is None) != (lat is None):
            errors.append({"line": line, "name": name, "reason": "经度与纬度必须同时提供"})
            continue
        if lng is not None and not -180 <= lng <= 180:
            errors.append({"line": line, "name": name, "reason": "经度超出 [-180,180]"})
            continue
        if lat is not None and not -90 <= lat <= 90:
            errors.append({"line": line, "name": name, "reason": "纬度超出 [-90,90]"})
            continue
        store = ctx.db.create_store(
            customer_id=customer["customer_id"],
            name=name,
            address=_pick(row, "address", "地址", "门店地址"),
            lng=lng,
            lat=lat,
            region=_pick(row, "region", "区域", "城市"),
        )
        created.append(
            {"line": line, "store_id": store["store_id"], "name": name,
             "customer_id": customer["customer_id"]}
        )
    ctx.db.add_audit(
        actor=user["user_id"], action="store.import",
        target_type="store", target_id="",
        after={
            "total": len(rows), "created": len(created),
            "skipped": len(skipped), "errors": len(errors),
        },
    )
    return {
        "total": len(rows),
        "created": len(created),
        "skipped": len(skipped),
        "failed": len(errors),
        "items": created[:50],
        "skipped_items": skipped[:50],
        "errors": errors[:50],
        "truncated": len(created) > 50 or len(skipped) > 50 or len(errors) > 50,
    }


@router.post("/plans")
async def create_plan_manual(
    body: PlanCreateBody,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """手工创建计划（模型不可用时的原生表单降级通道，同样走 FSM + 审计）。"""
    customer = _resolve_manual_customer(ctx, body)
    if not body.planned_at:
        raise ApiError(400, "INVALID_PLAN", "planned_at 必填")
    if not can_access_owner(user, customer.get("owner_id")):
        # 归属校验：不能给别人的客户建计划（主管可以代建）
        raise ApiError(403, "FORBIDDEN", "无权为该客户创建计划")
    if (customer.get("status") or "active") != "active":
        raise ApiError(409, "CUSTOMER_DISABLED", "客户已停用，不能新建拜访计划")
    _ensure_store_belongs(ctx, body.store_id, customer["customer_id"])
    plan = ctx.db.create_plan(
        customer_id=customer["customer_id"], store_id=body.store_id,
        owner_id=user["user_id"], planned_at=body.planned_at,
        topic=body.topic or "客户拜访",
    )
    FSM(ctx.db).create(plan["plan_id"], actor=user["user_id"])
    ctx.db.add_audit(
        actor=user["user_id"], action="plan.create.manual",
        target_type="plan", target_id=plan["plan_id"],
        after={"planned_at": plan["planned_at"], "topic": plan["topic"]},
    )
    return {"plan": plan}


@router.patch("/plans/{plan_id}")
async def update_plan_manual(
    plan_id: str,
    body: PlanUpdateBody,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    plan = ctx.db.get_plan(plan_id)
    if not plan:
        raise not_found("PLAN_NOT_FOUND", "计划不存在")
    ensure_owner_or_manager(user, plan.get("owner_id", ""))
    allowed = FSM(ctx.db).can(plan_id, "update")
    if not allowed.ok:
        raise ApiError(409, "PLAN_STATE_INVALID", allowed.reason)
    changes = {k: v for k, v in body.model_dump().items() if v not in (None, "")}
    if not changes:
        raise ApiError(400, "INVALID_PLAN", "没有可修改字段")
    if "store_id" in changes:
        # 改门店同样要校验归属，否则"改到别人客户的门店"绕过创建时的校验
        _ensure_store_belongs(ctx, changes["store_id"], plan["customer_id"])
    updated = ctx.db.update_plan(plan_id, changes, user["user_id"])
    FSM(ctx.db).plan(plan_id, "update", actor=user["user_id"])
    ctx.db.add_audit(
        actor=user["user_id"], action="plan.update.manual",
        target_type="plan", target_id=plan_id,
        before={k: plan.get(k) for k in changes}, after=changes,
    )
    return {"plan": updated}


@router.post("/plans/{plan_id}/cancel")
async def cancel_plan_manual(
    plan_id: str,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """人工降级通道：模型不可用时由主管直接取消计划，**显式豁免 Agent 审批**。

    这是一条有意保留的受控旁路，不是漏洞：

    - 审批约束的是「模型自主发起的动作」（可能幻觉、被注入、误判意图），
      不是「有身份、有明确意图的人」；主管点按钮不需要第二个人再确认一次；
    - 但降级不等于降权：仅限 manager/admin，且销售本人也不能自助取消
      （避免绕过业绩监督）；销售想取消仍走对话通道，由主管审批；
    - 仍走显式 FSM 迁移表（终态不可取消）、仍写审计；
    - 豁免本身被写进审计 `after.channel=manual_override` 与 `waiver_reason`，
      主管可在 `GET /api/governance/manual-overrides` 拉出全部豁免台账。

    所以「审批覆盖率」的正确口径是：**Agent 自主通道的高危动作 100% 进入审批**；
    人工通道是登记在册的例外，不是未声明的绕过路径。
    """
    plan = ctx.db.get_plan(plan_id)
    if not plan:
        raise not_found("PLAN_NOT_FOUND", "计划不存在")
    ensure_manager(user, action="使用人工降级通道取消计划")
    result = FSM(ctx.db).plan(plan_id, "cancel", actor=user["user_id"])
    if not result.ok:
        raise ApiError(409, "PLAN_STATE_INVALID", result.reason)
    ctx.db.add_audit(
        actor=user["user_id"], action="plan.cancel.manual",
        target_type="plan", target_id=plan_id,
        before={"status": plan["status"]},
        after={
            "status": "cancelled",
            "channel": "manual_override",
            "approval": "waived",
            "waiver_reason": "explicit_human_action_by_manager",
            "owner_id": plan.get("owner_id"),
        },
    )
    if getattr(ctx, "governance", None) is not None:
        ctx.governance.record(
            action="plan.cancel.manual",
            actor=user["user_id"], actor_role=str(user.get("role") or ""),
            target_type="plan", target_id=plan_id,
            before={"status": plan["status"]},
            after={
                "status": "cancelled", "approval": "waived",
                "owner_id": plan.get("owner_id"),
            },
            reason="explicit_human_action_by_manager",
        )
    return {
        "plan": ctx.db.get_plan(plan_id),
        "governance": {
            "channel": "manual_override",
            "approval": "waived",
            "waiver_reason": "explicit_human_action_by_manager",
            "audited": True,
        },
    }


@router.get("/skills")
async def skills(ctx: AppContext = Depends(get_ctx), user: dict[str, Any] = Depends(get_current_user)):
    return {"skills": skill_catalog(), "tools": ctx.registry.catalog()}


class ToolToggle(BaseModel):
    enabled: bool


@router.patch("/tools/{name}")
async def toggle_tool(
    name: str,
    body: ToolToggle,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """启停工具。

    这是**改系统行为边界**的动作，不是业务动作：停掉 `cancel_visit_plan`，
    整条高危审批链路就静默失效。因此必须留痕（audit_log 给业务侧检索，
    governance_events 给治理侧检索），并且只允许主管操作。
    """
    ensure_manager(user, action="启停工具", hint="")
    spec = ctx.registry.get(name)
    if not spec:
        raise not_found("TOOL_NOT_FOUND", f"工具不存在：{name}")
    before = {"enabled": spec.enabled}
    spec = ctx.registry.set_enabled(name, body.enabled)
    assert spec is not None
    ctx.db.add_audit(
        actor=user["user_id"], action=f"tool.{name}.toggle",
        target_type="tool", target_id=name,
        before=before, after={"enabled": spec.enabled},
    )
    if getattr(ctx, "governance", None) is not None:
        ctx.governance.record(
            action="tool.enable" if body.enabled else "tool.disable",
            actor=user["user_id"], actor_role=str(user.get("role") or ""),
            target_type="tool", target_id=name,
            before=before, after={"enabled": spec.enabled},
            reason="manager tool toggle",
        )
    return {"name": name, "enabled": spec.enabled}
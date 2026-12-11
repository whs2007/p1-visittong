"""录音链路：同意闸门 → 分片上传 → 聚合 → ASR → 纪要（原生表单/实时录音都可复用）。

合规口径（docs/16 N6/N7/N8，docs/18 审计后加固）：
- 上传分片前必须先记录告知与同意；未同意 / 已撤回直接 403。
- 同意记录冗余存当时的告知话术与版本，事后能举证"当时告知了什么"。
- 录音对象有归属：别人的 upload_id 不能同意、不能核准、不能删除（主管除外）。
- upload_id 做格式校验：它会被拼进文件路径，不校验等于把写文件位置交给调用方。
- 完成转写后按配置删原始音频；删除端点同时清音频、分片、逐字稿与纪要版本。
- 纪要草稿与核准版都落库（audio_minutes），核准支持人工修正并留 before/after。
- 每次同意 / 撤回 / 转写 / 核准 / 删除都写治理台账，可按 upload_id 回放。
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, UploadFile
from pydantic import BaseModel

from app.adapters import asr
from app.agent.minutes import confirm_minutes, generate_minutes, parse_due_at, render_markdown
from app.api.deps import get_ctx, get_current_user
from app.auth import is_manager
from app.context import AppContext
from app.domain.minutes_diff import diff_payload
from app.errors import ApiError, not_found

router = APIRouter(prefix="/api", tags=["audio"])

#: upload_id 由客户端生成，会被拼进 `{upload_id}.bin` / `.txt`。
#: 只允许字母数字下划线短横：堵住 `../` 之类的路径穿越，也避免超长文件名。
_UPLOAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

#: 人工修正只允许改这几个高风险字段；其它字段（如 signals）不接受外部写入，
#: 避免调用方往纪要里塞系统不认识的键。
_EDITABLE_FIELDS = ("title", "summary", "points", "next_action", "next_action_due_at")


class ConsentBody(BaseModel):
    granted: bool = True
    script_version: str | None = None


class CompleteBody(BaseModel):
    save_log: bool = False
    plan_id: str | None = None
    # 默认 false：只有人工核准纪要后才允许生成待办
    create_todos: bool = False


class ConfirmBody(BaseModel):
    plan_id: str | None = None
    # 核准后可顺手生成待办；解析不出的期限留空、不猜
    create_todos: bool = True
    #: 人工修正：姓名、数字、期限、决议这些高风险字段校对后才写回。
    #: 传了就生成新版本，不传且已核准过则幂等返回。
    edits: dict[str, Any] | None = None


def _check_upload_id(upload_id: str) -> str:
    if not _UPLOAD_ID_RE.match(upload_id or ""):
        raise ApiError(
            400, "INVALID_UPLOAD_ID",
            "upload_id 只允许 1~64 位字母、数字、下划线或短横",
        )
    return upload_id


def _require_consent(ctx: AppContext, upload_id: str, user: dict[str, Any]) -> dict[str, Any]:
    _check_upload_id(upload_id)
    consent = ctx.db.audio_consent(upload_id)
    if not consent or not consent.get("granted"):
        raise ApiError(403, "AUDIO_CONSENT_REQUIRED", "录音前需先告知并取得同意")
    # 对象级归属：录音里是客户对话，不能靠"知道 upload_id"就操作别人的记录。
    # 用 404 而不是 403，避免泄露"这个 upload_id 存在"。
    if consent.get("user_id") != user["user_id"] and not is_manager(user):
        raise not_found("AUDIO_NOT_FOUND", "录音不存在")
    return consent


def _govern(
    ctx: AppContext, *, action: str, upload_id: str, user: dict[str, Any],
    after: dict[str, Any], before: dict[str, Any] | None = None,
    target_type: str = "audio",
) -> None:
    if ctx.governance is None:
        return
    ctx.governance.record(
        action=action, actor=user["user_id"],
        actor_role=user.get("role", ""), target_type=target_type,
        target_id=upload_id, before=before, after=after,
    )


def _audio_path(ctx: AppContext, upload_id: str) -> Path:
    return Path(ctx.settings.audio_dir) / f"{upload_id}.bin"


def _transcript_path(ctx: AppContext, upload_id: str) -> Path:
    return Path(ctx.settings.audio_dir) / f"{upload_id}.txt"


def _unlink(path: Path) -> bool:
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _apply_edits(minutes: dict[str, Any], edits: dict[str, Any] | None) -> dict[str, Any]:
    """把人工修正合进纪要，并做类型/长度校验。

    核准的价值在于"人确认过"，如果确认时不能改，那只是点了个按钮——
    AI 把"下周三"听成"下周一"，人也只能照单全收。
    """
    if not edits:
        return dict(minutes)
    unknown = [k for k in edits if k not in _EDITABLE_FIELDS]
    if unknown:
        raise ApiError(
            400, "MINUTES_FIELD_NOT_EDITABLE",
            f"这些字段不允许人工修改：{'、'.join(unknown)}",
        )
    merged = dict(minutes)
    if "title" in edits:
        title = str(edits["title"]).strip()
        if not title or len(title) > 60:
            raise ApiError(400, "INVALID_TITLE", "标题需为 1~60 字")
        merged["title"] = title
    if "summary" in edits:
        summary = str(edits["summary"]).strip()
        if len(summary) > 500:
            raise ApiError(400, "INVALID_SUMMARY", "摘要不超过 500 字")
        merged["summary"] = summary
    if "points" in edits:
        points = edits["points"]
        if not isinstance(points, list) or len(points) > 10:
            raise ApiError(400, "INVALID_POINTS", "要点需为数组且不超过 10 条")
        merged["points"] = [str(p).strip()[:200] for p in points if str(p).strip()]
    if "next_action" in edits:
        action = str(edits["next_action"]).strip()
        if len(action) > 200:
            raise ApiError(400, "INVALID_NEXT_ACTION", "下一步不超过 200 字")
        merged["next_action"] = action
        # 改了下一步但没给期限：按新文本重新解析，解析不出就留空（不猜）。
        if "next_action_due_at" not in edits:
            merged["next_action_due_at"] = parse_due_at(action)
    if "next_action_due_at" in edits:
        due = edits["next_action_due_at"]
        if due in (None, ""):
            merged["next_action_due_at"] = None
        else:
            try:
                merged["next_action_due_at"] = date.fromisoformat(str(due)[:10]).isoformat()
            except ValueError as exc:
                raise ApiError(400, "INVALID_DUE_DATE", "期限需为 YYYY-MM-DD") from exc
    return merged


@router.post("/audio/{upload_id}/consent")
async def grant_consent(
    upload_id: str,
    body: ConsentBody,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """记录告知与同意。拒绝时不落 granted，后续上传会被闸门挡住。"""
    _check_upload_id(upload_id)
    existing = ctx.db.audio_consent(upload_id)
    # 同意是当事人行为，主管也不能"代为同意"别人的录音——这里不用 is_manager 放行。
    if existing and existing.get("user_id") != user["user_id"]:
        raise ApiError(403, "AUDIO_OWNED_BY_OTHER", "该录音属于其他用户，不能代为同意")
    version = body.script_version or ctx.settings.audio_consent_version
    script = ctx.settings.audio_consent_script
    if not body.granted:
        ctx.db.grant_audio_consent(
            upload_id=upload_id, user_id=user["user_id"],
            script_version=version, script_text=script,
        )
        ctx.db.revoke_audio_consent(upload_id)
        _govern(ctx, action="audio.consent.reject", upload_id=upload_id,
                user=user, after={"granted": False, "script_version": version})
        return {"upload_id": upload_id, "granted": False}
    record = ctx.db.grant_audio_consent(
        upload_id=upload_id, user_id=user["user_id"],
        script_version=version, script_text=script,
    )
    _govern(ctx, action="audio.consent.grant", upload_id=upload_id,
            user=user, after={"granted": True, "script_version": version})
    return {
        "upload_id": upload_id, "granted": True,
        "script_version": version, "script": script,
        "granted_at": record.get("granted_at"),
    }


@router.post("/audio/{upload_id}/revoke")
async def revoke_consent(
    upload_id: str,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    _require_consent(ctx, upload_id, user)
    ctx.db.revoke_audio_consent(upload_id)
    _govern(ctx, action="audio.consent.revoke", upload_id=upload_id,
            user=user, after={"granted": False})
    return {"upload_id": upload_id, "granted": False}


@router.delete("/audio/{upload_id}")
async def delete_audio(
    upload_id: str,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """撤回并删除音频、逐字稿、分片与纪要版本。用户随时可要求删除。"""
    _check_upload_id(upload_id)
    consent = ctx.db.audio_consent(upload_id)
    if consent and consent.get("user_id") != user["user_id"] and not is_manager(user):
        raise not_found("AUDIO_NOT_FOUND", "录音不存在")
    ctx.db.revoke_audio_consent(upload_id)
    removed = {
        "audio": _unlink(_audio_path(ctx, upload_id)),
        "transcript": _unlink(_transcript_path(ctx, upload_id)),
    }
    await ctx.audio.clear(upload_id)
    minutes_removed = ctx.db.delete_minutes(upload_id)
    _govern(ctx, action="audio.delete", upload_id=upload_id,
            user=user, after={"removed": removed, "minutes_versions": minutes_removed})
    return {
        "upload_id": upload_id, "deleted": True, "removed": removed,
        "minutes_versions": minutes_removed,
    }


@router.post("/audio/{upload_id}/chunk")
async def upload_chunk(
    upload_id: str,
    seq: int = Form(0),
    file: UploadFile = File(...),
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    _require_consent(ctx, upload_id, user)
    if seq < 0 or seq > 10000:
        raise ApiError(400, "INVALID_SEQ", "分片序号需在 0~10000 之间")
    data = await file.read()
    if not data:
        raise ApiError(400, "EMPTY_CHUNK", "空音频分片")
    try:
        chunks = await ctx.audio.add_chunk(upload_id, seq, data)
    except ValueError as exc:
        raise ApiError(413, "AUDIO_TOO_LARGE", str(exc)) from exc
    return {"upload_id": upload_id, "chunks": chunks, "backend": ctx.audio.backend}


@router.post("/audio/{upload_id}/complete")
async def complete_audio(
    upload_id: str,
    body: CompleteBody | None = None,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """合并分片 -> ASR -> 纪要草稿；可选落一条拜访日志（降级路径）。

    幂等：同一 upload_id 已有逐字稿与草稿时直接返回上次结果，不重跑 ASR、
    不重复写日志——重试一次上传不该让客户多一条记录。
    """
    consent = _require_consent(ctx, upload_id, user)
    if body and body.create_todos:
        # 草稿不得直接生成待办：AI 误提取会变成错误任务，必须先人工核准。
        # 放在幂等返回之前：重放也不能绕过闸门。
        raise ApiError(
            409, "MINUTES_NOT_CONFIRMED",
            "纪要为草稿，需先调用 /api/audio/{id}/confirm 核准后再生成待办",
        )
    transcript_path = _transcript_path(ctx, upload_id)
    latest = ctx.db.latest_minutes(upload_id)
    if transcript_path.exists() and latest is not None:
        return {
            "upload_id": upload_id,
            "replayed": True,
            "asr_backend": "cached",
            "transcript": transcript_path.read_text(encoding="utf-8"),
            "minutes": latest["payload"],
            "minutes_markdown": render_markdown(latest["payload"]),
            "minutes_version": latest["version"],
            "log": None,
            "consent_version": consent.get("script_version"),
            "raw_deleted": not _audio_path(ctx, upload_id).exists(),
        }

    count = await ctx.audio.count(upload_id)
    if count == 0:
        raise not_found("AUDIO_NOT_FOUND", "没有已上传的音频分片")
    chunks = await ctx.audio.chunks(upload_id)
    audio_dir = Path(ctx.settings.audio_dir)
    audio_dir.mkdir(parents=True, exist_ok=True)
    path = _audio_path(ctx, upload_id)
    path.write_bytes(b"".join(chunks))

    result = asr.transcribe(
        str(path),
        backend=ctx.settings.asr_backend,
        model=ctx.settings.asr_model,
        language=ctx.settings.asr_language,
        command=ctx.settings.asr_command,
    )
    minutes = generate_minutes(result["text"])
    # 逐字稿留档受 retention 约束；raw 音频默认转写完即删。
    transcript_path.write_text(result["text"], encoding="utf-8")
    raw_deleted = False
    if ctx.settings.audio_cleanup_on_complete:
        raw_deleted = _unlink(path)
    await ctx.audio.clear(upload_id)
    saved = ctx.db.save_minutes(
        upload_id=upload_id, status="draft", payload=minutes,
        plan_id=(body.plan_id if body else None), created_by=user["user_id"],
    )
    ctx.db.add_audit(
        actor=user["user_id"], action="audio.transcribe",
        target_type="audio", target_id=upload_id,
        after={"backend": result["backend"], "chars": len(result["text"]), "chunks": count,
               "consent_version": consent.get("script_version"), "raw_deleted": raw_deleted},
    )
    _govern(ctx, action="audio.transcribe", upload_id=upload_id,
            user=user, after={"backend": result["backend"], "chars": len(result["text"]),
                              "consent_version": consent.get("script_version"),
                              "raw_deleted": raw_deleted})

    log = None
    if body and body.save_log:
        plan_id = body.plan_id
        customer_id = None
        if plan_id:
            plan = ctx.db.get_plan(plan_id)
            if plan is None:
                raise not_found("PLAN_NOT_FOUND", "计划不存在")
            if plan.get("owner_id") and plan["owner_id"] != user["user_id"] and not is_manager(user):
                raise ApiError(403, "FORBIDDEN", "无权在该计划下写日志")
            customer_id = plan.get("customer_id")
        log = ctx.db.create_log(
            plan_id=plan_id, customer_id=customer_id,
            summary=minutes["summary"], feedback="", next_action=minutes["next_action"],
            follow_up_at=None, created_by=user["user_id"],
        )
    return {
        "upload_id": upload_id,
        "replayed": False,
        "chunks": count,
        "asr_backend": result["backend"],
        "fallback_reason": result["fallback_reason"],
        "transcript": result["text"],
        "minutes": minutes,
        "minutes_version": saved["version"],
        "minutes_markdown": render_markdown(minutes),
        "log": log,
        "consent_version": consent.get("script_version"),
        "raw_deleted": raw_deleted,
    }


@router.get("/audio/{upload_id}/minutes")
async def minutes_versions(
    upload_id: str,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """纪要版本列表：哪一版是草稿、哪一版核准、谁改的。"""
    _require_consent(ctx, upload_id, user)
    return {
        "upload_id": upload_id,
        "versions": ctx.db.list_minutes_versions(upload_id),
        "latest": ctx.db.latest_minutes(upload_id),
    }


@router.get("/audio/{upload_id}/minutes/diff")
async def minutes_diff(
    upload_id: str,
    from_version: int,
    to_version: int | None = None,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """两个纪要版本的字段级差异。

    "版本可回放"只回答了"当时存了什么"，回答不了"这次核准改了什么"。
    核准带人工修正时，主管要看的正是后者：摘要被改了哪句、下一步期限从哪天
    改到了哪天、要点是加了两条还是删了一条。

    默认与最新版比（`to_version` 不传）：最常见的动作是"拿草稿和核准版对一下"。
    """
    _require_consent(ctx, upload_id, user)
    after_row = (
        ctx.db.minutes_at(upload_id, to_version)
        if to_version is not None
        else ctx.db.latest_minutes(upload_id)
    )
    if after_row is None:
        if to_version is not None:
            raise not_found("MINUTES_VERSION_NOT_FOUND", f"纪要版本不存在：v{to_version}")
        raise not_found("MINUTES_NOT_FOUND", "该录音还没有纪要")
    before_row = ctx.db.minutes_at(upload_id, from_version)
    if before_row is None:
        raise not_found("MINUTES_VERSION_NOT_FOUND", f"纪要版本不存在：v{from_version}")
    if int(before_row["version"]) == int(after_row["version"]):
        raise ApiError(400, "SAME_VERSION", "起止版本相同，没有可比内容")
    diff = diff_payload(before_row["payload"], after_row["payload"])
    # 状态变化本身也是"改了什么"的一部分（草稿 → 核准），单独给出，
    # 不混进 changes：它是流程节点，不是内容修正。
    return {
        "upload_id": upload_id,
        "from": {
            "version": int(before_row["version"]),
            "status": before_row.get("status"),
            "created_at": before_row.get("created_at"),
        },
        "to": {
            "version": int(after_row["version"]),
            "status": after_row.get("status"),
            "created_at": after_row.get("created_at"),
        },
        "status_changed": before_row.get("status") != after_row.get("status"),
        **diff,
    }


@router.post("/audio/{upload_id}/confirm")
async def confirm_audio_minutes(
    upload_id: str,
    body: ConfirmBody | None = None,
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """人工核准纪要：草稿 -> 核准版，之后才允许生成待办。

    - 支持 `edits` 修正高风险字段（姓名/数字/期限/决议），修正后生成新版本；
    - 幂等：已核准且无修正时直接返回原版本，不重复写台账、不重复建待办；
    - 治理事件带 before/after，能回放"人改了什么"。
    """
    _require_consent(ctx, upload_id, user)
    latest = ctx.db.latest_minutes(upload_id)
    transcript_path = _transcript_path(ctx, upload_id)
    edits = body.edits if body else None
    if latest and latest["status"] == "confirmed" and not edits:
        payload = latest["payload"]
        existing = ctx.db.get_todo(f"todo_{upload_id}")
        return {
            "upload_id": upload_id,
            "replayed": True,
            "minutes": payload,
            "minutes_markdown": render_markdown(payload),
            "minutes_version": latest["version"],
            "todos": [existing] if existing else [],
        }
    if latest is not None:
        before = latest["payload"]
    elif transcript_path.exists():
        before = generate_minutes(transcript_path.read_text(encoding="utf-8"))
    else:
        raise not_found("TRANSCRIPT_NOT_FOUND", "逐字稿不存在，无法核准")

    after = confirm_minutes(_apply_edits(before, edits))
    plan_id = (body.plan_id if body else None) or (latest.get("plan_id") if latest else None)
    if plan_id:
        plan = ctx.db.get_plan(plan_id)
        if plan is None:
            raise not_found("PLAN_NOT_FOUND", "计划不存在")
        if plan.get("owner_id") and plan["owner_id"] != user["user_id"] and not is_manager(user):
            raise ApiError(403, "FORBIDDEN", "无权核准到该计划")
    saved = ctx.db.save_minutes(
        upload_id=upload_id, status="confirmed", payload=after,
        plan_id=plan_id, created_by=user["user_id"],
    )
    _govern(ctx, action="minutes.confirm", upload_id=upload_id,
            user=user, before=before, after=after)

    todos: list[dict[str, Any]] = []
    if body is None or body.create_todos:
        action = after.get("next_action") or ""
        if action:
            # 确定性 ID：同 upload_id 只生成一条，重复核准不会产生重复待办
            todo_id = f"todo_{upload_id}"
            existed = ctx.db.get_todo(todo_id) is not None
            todo = ctx.db.create_todo(
                todo_id=todo_id, owner_id=user["user_id"],
                title=action, due_at=after.get("next_action_due_at"),
                plan_id=plan_id, source="minutes",
            )
            todos.append(todo)
            if not existed:
                _govern(ctx, action="todo.create", upload_id=upload_id,
                        user=user, after={"todo_id": todo_id, "title": action,
                                          "due_at": after.get("next_action_due_at")})
    return {
        "upload_id": upload_id,
        "replayed": False,
        "minutes": after,
        "minutes_markdown": render_markdown(after),
        "minutes_version": saved["version"],
        "todos": todos,
    }


@router.post("/audio/todos/dispatch")
@router.post("/todos/dispatch", include_in_schema=False)
async def dispatch_due_todos(
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """扫描到期未提醒的待办写 outbox；通知幂等，重复扫描不重复发。

    归属：销售只扫自己的待办，主管可扫全员。原实现不限归属，等于任何人都能
    让全公司的到期待办往 outbox 里灌通知。
    """
    today = date.today().isoformat()
    owner_id = None if is_manager(user) else user["user_id"]
    # until 必须用 ISO 的 'T' 分隔符：due_at 落库是 `2026-12-11T16:30:00`，
    # 原来写 `2026-12-11 23:59:59`（空格），字符串比较里 'T'(0x54) > ' '(0x20)，
    # 结果**任何待办都 <= until 不成立**，提醒扫描永远扫不到东西。
    # 这个 bug 被"端点 200"掩盖了很久（基线只验 status_code），
    # 现在由 test_notification_delivery 断言"扫描后确实有待投递通知"锁住。
    rows = ctx.db.list_due_todos(owner_id=owner_id, until=f"{today}T23:59:59")
    ids = [row["todo_id"] for row in rows]
    notified = (
        ctx.governance.targets_with_action("todo.notify", ids)
        if ctx.governance is not None else set()
    )
    sent = 0
    for row in rows:
        if row["todo_id"] in notified:
            continue
        ctx.db.add_outbox(
            "notification", row["owner_id"],
            f"待办到期提醒：{row['title']}（截止 {row['due_at']}）",
        )
        if ctx.governance is not None:
            ctx.governance.record(
                action="todo.notify", actor="system",
                target_type="todo", target_id=row["todo_id"],
                after={"title": row["title"], "due_at": row["due_at"]},
            )
        sent += 1
    return {"sent": sent, "due_count": len(rows), "scope": owner_id or "all"}


@router.post("/audio/retention/cleanup")
async def cleanup_expired_audio(
    ctx: AppContext = Depends(get_ctx),
    user: dict[str, Any] = Depends(get_current_user),
):
    """清理超过留存期的逐字稿。返回实际删除数量，供门禁/定时调用。"""
    cutoff = datetime.now() - timedelta(hours=ctx.settings.audio_retention_hours)
    removed = 0
    audio_dir = Path(ctx.settings.audio_dir)
    if audio_dir.exists():
        for path in audio_dir.glob("*.txt"):
            try:
                mtime = datetime.fromtimestamp(path.stat().st_mtime)
            except OSError:
                continue
            if mtime < cutoff and _unlink(path):
                removed += 1
    _govern(ctx, action="audio.retention.cleanup", upload_id="*",
            user=user, after={"removed": removed,
                              "retention_hours": ctx.settings.audio_retention_hours})
    return {"removed": removed, "retention_hours": ctx.settings.audio_retention_hours}

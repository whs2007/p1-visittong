"""结构化上下文预算：压不动的东西不动，能再生的才裁。

与 ``compaction`` 的分工：

- compaction 管**长期历史**：把早期对话折叠成摘要，原始条目仍留在会话文件；
- budget 管**单次请求**：压缩之后仍超预算时按优先级裁，且把「裁了什么、为什么裁、
  去哪回查」写成可审计的 diff。

优先级（从高到低）：

1. **硬事实**（永不裁）：系统提示词、历史摘要、审批/拒绝/超时类工具结果。
   这类内容一旦丢失，模型会重复提问或绕过已经做出的决定。
2. **近窗对话**（可截断不可丢）：保证指代链不断。
3. **可再生内容**（可裁可丢）：工具原始输出。裁掉的部分留 ``entry://<id>`` 引用，
   需要时回查原始会话条目。

裁剪只发生在**消息层**，会话文件不动——和 compaction 一样，「不进上下文」不等于「删掉」。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from app.agent.compaction import estimate_tokens

KEEP = "keep"
TRIM = "trim"
DROP = "drop"

# 审批 / 失败类工具结果的硬事实标记：这些 status 代表「系统已经做了决定」
HARD_FACT_STATUS = {"need_input", "denied", "rejected", "timeout", "error"}
HARD_FACT_ENTRY_TYPES = {"compaction", "context_edit"}


def _msg_tokens(msg: dict[str, Any]) -> int:
    """单条消息的近似 token：正文 + 工具调用参数 + 固定开销。"""
    total = estimate_tokens(str(msg.get("content") or "")) + 8
    calls = msg.get("tool_calls")
    if calls:
        try:
            total += estimate_tokens(json.dumps(calls, ensure_ascii=False))
        except (TypeError, ValueError):
            pass
    return total


def _tool_status(msg: dict[str, Any]) -> str:
    if msg.get("role") != "tool":
        return ""
    try:
        payload = json.loads(str(msg.get("content") or "{}"))
    except (json.JSONDecodeError, TypeError):
        return ""
    if isinstance(payload, dict):
        return str(payload.get("status") or "")
    return ""


def _entry_ref(msg: dict[str, Any]) -> str | None:
    entry_id = msg.get("_entry_id")
    return f"entry://{entry_id}" if entry_id else None


def _pin_level(msg: dict[str, Any], index: int, total: int, keep_recent: int) -> tuple[int, str]:
    """0=硬事实，1=近窗，2=可裁。返回值同时给出原因，写进 diff。"""
    if msg.get("role") == "system":
        return 0, "system_prompt"
    if msg.get("_entry_type") in HARD_FACT_ENTRY_TYPES:
        return 0, "history_summary"
    if _tool_status(msg) in HARD_FACT_STATUS:
        return 0, "governance_fact"
    if index >= total - max(0, keep_recent):
        return 1, "recent_window"
    return 2, "reclaimable"


def _clip(text: str, limit_chars: int, head_ratio: float, ref: str | None) -> str:
    """按字符上限裁剪，保留首尾现场；中间用引用标记代替。"""
    if len(text) <= limit_chars:
        return text
    marker = f"\n…[已裁剪 {len(text) - limit_chars} 字，原文 {ref or '未索引'}]…\n"
    room = max(0, limit_chars - len(marker))
    head = int(room * head_ratio)
    tail = room - head
    return text[:head] + marker + (text[-tail:] if tail else "")


@dataclass
class Decision:
    entry_id: str
    action: str
    reason: str
    orig_tokens: int
    new_tokens: int
    ref: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "action": self.action,
            "reason": self.reason,
            "orig_tokens": self.orig_tokens,
            "new_tokens": self.new_tokens,
            "ref": self.ref,
        }


@dataclass
class BudgetReport:
    budget_tokens: int
    tokens_before: int
    tokens_after: int = 0
    decisions: list[Decision] = field(default_factory=list)
    # 硬事实 + 近窗本身就超预算时，这里记录压不动的溢出量（不静默）
    overflow_tokens: int = 0

    @property
    def changed(self) -> bool:
        return any(d.action != KEEP for d in self.decisions)

    def summary(self) -> dict[str, Any]:
        trimmed = [d for d in self.decisions if d.action == TRIM]
        dropped = [d for d in self.decisions if d.action == DROP]
        return {
            "budget_tokens": self.budget_tokens,
            "tokens_before": self.tokens_before,
            "tokens_after": self.tokens_after,
            "overflow_tokens": self.overflow_tokens,
            "kept": sum(1 for d in self.decisions if d.action == KEEP),
            "trimmed": len(trimmed),
            "dropped": len(dropped),
            "decisions": [d.as_dict() for d in self.decisions if d.action != KEEP],
        }


def strip_meta(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """清掉预算层内部字段，避免把 ``_entry_id`` 之类的元信息发给模型。"""
    out: list[dict[str, Any]] = []
    for msg in messages:
        clean = {k: v for k, v in msg.items() if not k.startswith("_")}
        out.append(clean)
    return out


def apply_budget(
    messages: list[dict[str, Any]],
    *,
    budget_tokens: int,
    keep_recent: int = 8,
    tool_trim_tokens: int = 240,
    head_ratio: float = 0.7,
) -> tuple[list[dict[str, Any]], BudgetReport]:
    """在给定 token 预算内装配上下文，返回（消息列表, 审计报告）。

    输入消息可带 ``_entry_id`` 等元信息（来自 ``SessionTree.messages(with_meta=True)``）；
    输出仍带元信息，调用方在发送前用 :func:`strip_meta` 清理。
    """
    total = len(messages)
    tokens_before = sum(_msg_tokens(m) for m in messages)
    report = BudgetReport(budget_tokens=budget_tokens, tokens_before=tokens_before)

    if budget_tokens <= 0 or not messages:
        report.tokens_after = tokens_before
        return list(messages), report

    levels = [_pin_level(m, i, total, keep_recent) for i, m in enumerate(messages)]
    kept = [False] * total
    out = list(messages)
    dropped_indices: set[int] = set()

    # 1) 硬事实先占预算
    remaining = budget_tokens
    for i, (level, _) in enumerate(levels):
        if level != 0:
            continue
        cost = _msg_tokens(messages[i])
        remaining -= cost
        kept[i] = True
        report.decisions.append(Decision(
            entry_id=str(messages[i].get("_entry_id") or f"#{i}"),
            action=KEEP, reason=levels[i][1],
            orig_tokens=cost, new_tokens=cost, ref=_entry_ref(messages[i]),
        ))

    # 2) 近窗：可截断不可丢（丢近窗会直接破坏指代）
    for i in range(total - 1, -1, -1):
        if levels[i][0] != 1:
            continue
        msg = messages[i]
        cost = _msg_tokens(msg)
        if cost <= max(0, remaining):
            remaining -= cost
            kept[i] = True
            report.decisions.append(Decision(
                entry_id=str(msg.get("_entry_id") or f"#{i}"), action=KEEP,
                reason=levels[i][1], orig_tokens=cost, new_tokens=cost, ref=_entry_ref(msg),
            ))
            continue
        if msg.get("role") == "tool":
            trimmed = _trimmed(msg, remaining, tool_trim_tokens, head_ratio)
            new_cost = _msg_tokens(trimmed)
            out[i] = trimmed
            remaining -= new_cost
            kept[i] = True
            report.decisions.append(Decision(
                entry_id=str(msg.get("_entry_id") or f"#{i}"), action=TRIM,
                reason="recent_tool_output_trimmed", orig_tokens=cost, new_tokens=new_cost,
                ref=_entry_ref(msg),
            ))
        else:
            # 近窗里的非工具消息不裁，只记账：宁可溢出也要保住指代
            kept[i] = True
            report.decisions.append(Decision(
                entry_id=str(msg.get("_entry_id") or f"#{i}"), action=KEEP,
                reason="recent_dialogue_pinned", orig_tokens=cost, new_tokens=cost,
                ref=_entry_ref(msg),
            ))
            remaining -= cost

    # 3) 可裁内容：从新到旧尽力塞，塞不下就丢并留引用
    for i in range(total - 1, -1, -1):
        if levels[i][0] != 2:
            continue
        msg = messages[i]
        cost = _msg_tokens(msg)
        if cost <= max(0, remaining):
            remaining -= cost
            kept[i] = True
            report.decisions.append(Decision(
                entry_id=str(msg.get("_entry_id") or f"#{i}"), action=KEEP,
                reason="fits_budget", orig_tokens=cost, new_tokens=cost, ref=_entry_ref(msg),
            ))
            continue
        if msg.get("role") == "tool" and remaining > 0:
            trimmed = _trimmed(msg, remaining, tool_trim_tokens, head_ratio)
            new_cost = _msg_tokens(trimmed)
            if new_cost < cost and new_cost <= remaining:
                out[i] = trimmed
                remaining -= new_cost
                kept[i] = True
                report.decisions.append(Decision(
                    entry_id=str(msg.get("_entry_id") or f"#{i}"), action=TRIM,
                    reason="tool_output_trimmed", orig_tokens=cost, new_tokens=new_cost,
                    ref=_entry_ref(msg),
                ))
                continue
        dropped_indices.add(i)
        report.decisions.append(Decision(
            entry_id=str(msg.get("_entry_id") or f"#{i}"), action=DROP,
            reason="over_budget", orig_tokens=cost, new_tokens=0, ref=_entry_ref(msg),
        ))

    # 4) tool 配对修正：assistant 的 tool_calls 被丢时，关联 tool 结果必须一起丢
    dropped_call_ids: set[str] = set()
    for i in dropped_indices:
        for call in messages[i].get("tool_calls") or []:
            call_id = str(call.get("id") or "")
            if call_id:
                dropped_call_ids.add(call_id)
    if dropped_call_ids:
        for i, msg in enumerate(messages):
            if msg.get("role") == "tool" and str(msg.get("tool_call_id") or "") in dropped_call_ids:
                if kept[i]:
                    kept[i] = False
                    report.decisions.append(Decision(
                        entry_id=str(msg.get("_entry_id") or f"#{i}"), action=DROP,
                        reason="orphan_tool_result", orig_tokens=_msg_tokens(msg),
                        new_tokens=0, ref=_entry_ref(msg),
                    ))

    final = [msg for i, msg in enumerate(out) if kept[i]]
    report.tokens_after = sum(_msg_tokens(m) for m in final)
    report.overflow_tokens = max(0, report.tokens_after - budget_tokens)
    return final, report


def _trimmed(msg: dict[str, Any], remaining: int, tool_trim_tokens: int, head_ratio: float) -> dict[str, Any]:
    """把工具输出裁到「剩余预算」与「单条上限」的较小值。"""
    target = max(1, min(int(tool_trim_tokens), int(remaining)))
    limit_chars = max(40, target)  # CJK 下 1 字≈1 token，直接按字符近似
    trimmed = dict(msg)
    trimmed["content"] = _clip(str(msg.get("content") or ""), limit_chars, head_ratio, _entry_ref(msg))
    return trimmed

"""拜访纪要生成：确定性结构化摘要（离线可用），live 模式可再交给 LLM 精炼。

合规口径（docs/16 N8）：纪要默认 draft，高风险字段（姓名/数字/期限/决议）
需人工核准后才落库、才生成待办。核准动作写治理台账，可回放。
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

from app.utils import now_iso

# 期限解析：只认明确的相对时间词，解析不出就留空——不猜。
# 猜测期限的代价是"周一生成的待办周五才提醒"，比没有期限更糟。
#
# 顺序有讲究（P1 实测抓到的 bug）：一句话里可能同时出现多个时间词，
# "今天和客户沟通了，希望下周提供试用" —— 若"今天"排第一，就会把
# 下周的承诺算成今天到期。规则：先匹配指向未来的承诺词，背景词"今天"垫底。
_DUE_RULES: list[tuple[tuple[str, ...], int]] = [
    (("下周三",), 10),
    (("下周二",), 9),
    (("下周一",), 8),
    (("下周",), 7),
    (("后天",), 2),
    (("明天", "明日"), 1),
    (("今天", "今日"), 0),
]


def parse_due_at(text: str, today: date | None = None) -> str | None:
    if not text:
        return None
    base = today or date.today()
    for keywords, days in _DUE_RULES:
        if any(k in text for k in keywords):
            return (base + timedelta(days=days)).isoformat()
    return None


def generate_minutes(transcript: str) -> dict[str, Any]:
    text = (transcript or "").strip()
    sentences = [s.strip() for s in re.split(r"[。；;！？!?\n]", text) if s.strip()]
    points = sentences[:6]
    next_action = next(
        (s for s in sentences if any(k in s for k in ("下周", "下次", "后续", "跟进", "提供", "试用", "约定"))),
        "",
    )
    return {
        "title": "拜访纪要",
        "status": "draft",
        "summary": text[:120],
        "points": points,
        "next_action": next_action,
        "next_action_due_at": parse_due_at(next_action),
        # 意向信号钩子：字段留空，等真实标注数据到位后再填（docs/16 N5）
        "signals": [],
        "transcript_chars": len(text),
    }


def confirm_minutes(minutes: dict[str, Any]) -> dict[str, Any]:
    """核准：返回带状态与时间戳的新对象，不改入参（before/after 可举证）。"""
    confirmed = dict(minutes)
    confirmed["status"] = "confirmed"
    confirmed["confirmed_at"] = now_iso()
    return confirmed


def render_markdown(minutes: dict[str, Any]) -> str:
    status = minutes.get("status") or "draft"
    lines = [
        f"## {minutes.get('title', '拜访纪要')}",
        "",
        f"**状态**：{status}",
        "",
        f"**摘要**：{minutes.get('summary', '')}",
        "",
        "**要点**",
    ]
    for point in minutes.get("points") or []:
        lines.append(f"- {point}")
    if minutes.get("next_action"):
        lines += ["", f"**下一步**：{minutes['next_action']}"]
        if minutes.get("next_action_due_at"):
            lines.append(f"**期限**：{minutes['next_action_due_at']}")
    if status == "draft":
        lines += ["", "> 草稿：需人工核准后才生成待办。"]
    return "\n".join(lines)

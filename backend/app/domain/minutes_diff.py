"""纪要版本字段级 diff（v0.14）。

为什么单独成模块：diff 的语义是「**改了什么**」，与「存了什么」是两件事。
存版本是 `audio_minutes` 的职责，怎么比较是纯函数——放进存储层会让
"比较"跟着 SQL 走，放进路由会让两种版本格式（草稿/核准）的比较规则散开。

三条口径：
1. **按字段比，不按整段文本比**：整段 diff 只能产出"哪几个字变了"，
   主管真正问的是"摘要改了没有、下一步期限改了没有、待办是加还是删"。
2. **列表字段比增删，不比位置**：要点顺序变化不是内容变化，
   逐项按集合比较，避免"调了个顺序"被报成 3 条修改。
3. **输出顺序固定**：字段顺序写死，未知字段按字母补在后面。
   diff 结果要能被测试断言、被学习文档当证据，顺序随机等于不可复现。
"""
from __future__ import annotations

from typing import Any

#: 展示顺序。放前面的都是业务方最关心的：结论、要点、下一步、期限。
_FIELD_ORDER = (
    "title",
    "status",
    "summary",
    "points",
    "next_action",
    "next_action_due_at",
    "signals",
    "transcript_chars",
    "confirmed_at",
)


def _ordered_fields(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    seen = {k for k in (*before.keys(), *after.keys())}
    ordered = [name for name in _FIELD_ORDER if name in seen]
    ordered += sorted(seen - set(_FIELD_ORDER))
    return ordered


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value]
    return [str(value)]


def diff_payload(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """逐字段比较两个版本的纪要 payload。

    返回 `changes` 列表，每条带 `field` 与 `kind`：
    - `added` / `removed`：某字段只在一侧存在；
    - `changed`：标量字段值不同；
    - `list`：列表字段有增删（同时给出 added / removed）。
    """
    changes: list[dict[str, Any]] = []
    for field in _ordered_fields(before, after):
        in_before = field in before
        in_after = field in after
        left = before.get(field)
        right = after.get(field)

        if isinstance(left, list) or isinstance(right, list):
            # 一侧是列表、另一侧是标量（或缺失）也按列表比：
            # 纪要里 points 可能从 [] 变成单个字符串，这属于结构变化，
            # 直接落成 changed 会丢掉"具体加了哪条"，对复盘没有价值。
            left_items = _as_list(left)
            right_items = _as_list(right)
            added = [item for item in right_items if item not in left_items]
            removed = [item for item in left_items if item not in right_items]
            if added or removed:
                entry: dict[str, Any] = {
                    "field": field,
                    "kind": "list",
                    "before_count": len(left_items),
                    "after_count": len(right_items),
                }
                if added:
                    entry["added"] = added
                if removed:
                    entry["removed"] = removed
                changes.append(entry)
            continue

        if not in_before:
            changes.append({"field": field, "kind": "added", "after": right})
            continue
        if not in_after:
            changes.append({"field": field, "kind": "removed", "before": left})
            continue
        if left != right:
            changes.append(
                {"field": field, "kind": "changed", "before": left, "after": right}
            )
    return {
        "changed": bool(changes),
        "change_count": len(changes),
        "fields": [item["field"] for item in changes],
        "changes": changes,
    }

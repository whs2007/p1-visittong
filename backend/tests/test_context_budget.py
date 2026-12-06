"""结构化上下文预算测试：硬事实不可裁 / 近窗只裁不丢 / tool 配对不孤儿。"""
from __future__ import annotations

import json

from app.agent.budget import apply_budget, strip_meta


def _msg(role: str, content: str, entry_id: str, **extra) -> dict:
    base = {"role": role, "content": content, "_entry_id": entry_id, "_entry_type": "message"}
    base.update(extra)
    return base


def _tool(entry_id: str, payload: dict, name: str = "query_todos") -> dict:
    return _msg(
        "tool", json.dumps(payload, ensure_ascii=False), entry_id,
        tool_call_id=f"call_{entry_id}", name=name,
    )


def test_hard_facts_survive_trimming():
    """审批 / 拒绝类工具结果是硬事实：预算再紧也不能裁掉。"""
    messages = [
        _msg("system", "系统提示词" * 10, "e_sys"),
        _tool("e_approval", {"status": "need_input", "approval_id": "ap_1"}, "cancel_visit_plan"),
        _tool("e_big", {"status": "ok", "rows": ["很长的结果" * 80]}),
        _msg("assistant", "好的，我来处理", "e_a"),
    ]

    final, report = apply_budget(
        messages, budget_tokens=120, keep_recent=1, tool_trim_tokens=60,
    )

    ids = [m.get("_entry_id") for m in final]
    assert "e_approval" in ids, "审批事实被裁掉了"
    assert "e_sys" in ids
    # 普通工具输出要么被裁要么被丢，不能原样占满预算
    big = [m for m in final if m.get("_entry_id") == "e_big"]
    if big:
        assert len(big[0]["content"]) < len(messages[2]["content"])
    dropped = [d for d in report.decisions if d.action == "drop"]
    trimmed = [d for d in report.decisions if d.action == "trim"]
    assert dropped or trimmed
    assert report.tokens_before > report.tokens_after


def test_recent_window_never_dropped():
    """近窗消息可以截断，但不能整条丢——否则指代链断掉。"""
    messages = [
        _msg("user", "帮我看下今天的待办", "e_u1"),
        _tool("e_t1", {"status": "ok", "rows": ["待办" * 300]}),
        _msg("assistant", "今天有 3 条待办", "e_a1"),
    ]

    final, report = apply_budget(
        messages, budget_tokens=80, keep_recent=3, tool_trim_tokens=40,
    )

    ids = [m.get("_entry_id") for m in final]
    for expected in ("e_u1", "e_t1", "e_a1"):
        assert expected in ids, f"近窗条目 {expected} 被整条丢了"
    decisions = {d.entry_id: d for d in report.decisions}
    assert decisions["e_t1"].action == "trim"
    assert decisions["e_t1"].ref == "entry://e_t1"


def test_tool_pair_never_orphaned():
    """assistant 的 tool_calls 被丢时，对应 tool 结果必须一起丢。"""
    messages = [
        _msg("system", "系统", "e_sys"),
        _msg(
            "assistant", "", "e_call",
            # 参数很长 → 这条 assistant 自身超预算被丢；但它的 tool 结果很短、本来是塞得下的
            tool_calls=[{
                "id": "call_x", "type": "function",
                "function": {"name": "query_todos", "arguments": json.dumps({"q": "很长" * 300}, ensure_ascii=False)},
            }],
        ),
        _msg("tool", json.dumps({"status": "ok"}), "e_res",
             tool_call_id="call_x", name="query_todos"),
        _msg("user", "继续", "e_u"),
    ]

    final, report = apply_budget(
        messages, budget_tokens=60, keep_recent=0, tool_trim_tokens=10,
    )

    ids = {m.get("_entry_id") for m in final}
    assert "e_call" not in ids, "构造前提没成立：assistant 应该在预算外"
    assert "e_res" not in ids, "出现了孤儿 tool 结果"
    orphans = [d for d in report.decisions if d.reason == "orphan_tool_result"]
    assert orphans, "丢弃 tool_call 时应记录孤儿清理"


def test_metadata_stripped_before_sending():
    messages = [_msg("user", "你好", "e1"), _msg("assistant", "在", "e2")]
    final, _ = apply_budget(messages, budget_tokens=1000)
    clean = strip_meta(final)
    assert all(not any(k.startswith("_") for k in m) for m in clean)
    assert clean[0]["role"] == "user"


def test_report_is_auditable():
    """报告要能逐条回答：裁了谁、为什么、去哪回查。"""
    messages = [_tool(f"e{i}", {"status": "ok", "rows": ["数据" * 200]}) for i in range(6)]
    final, report = apply_budget(
        messages, budget_tokens=100, keep_recent=1, tool_trim_tokens=30,
    )
    summary = report.summary()
    assert summary["budget_tokens"] == 100
    assert summary["tokens_before"] >= summary["tokens_after"]
    for item in summary["decisions"]:
        assert item["action"] in {"trim", "drop"}
        assert item["reason"]
        if item["action"] in {"trim", "drop"}:
            assert item["ref"] and item["ref"].startswith("entry://")

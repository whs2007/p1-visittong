"""治理台账：配置与权限类动作的 append-only 记录。

与 `audit_log` 的分工（刻意的，不是重复造表）：

| 表 | 回答的问题 | 典型内容 |
|---|---|---|
| `audit_log` | 业务发生了什么 | 建计划、签到、取消、审批决定、工具调用结果 |
| `governance_events` | **谁改了系统的行为边界** | 工具启停、Agent 热更新、人工豁免、审批决策、权限拒绝 |

为什么要分开：审计报告里「工具启停无留痕」是硬伤 —— 一个主管把
`cancel_visit_plan` 停掉，整个高危审批链路就静默失效了，而 `audit_log` 里
什么都没有。配置动作和业务动作的**检索维度不同**（前者按 action+actor，
后者按 target），混在一张表里只能靠 JSON 字符串 grep。

只做追加：没有 update / delete 方法。要「撤销」就再写一条相反动作，
历史不可篡改 —— 这是台账能作为证据的前提。
"""
from __future__ import annotations

import json
import re
from typing import Any

from app.domain.db import Database
from app.utils import now_iso

#: action 命名空间：`域.动作[.子动作]`，全小写。收口的原因不是洁癖——按 action
#: 前缀做权限与看板分组时，一个随手写的 "Deny" 或 "手动豁免" 会让分组静默漏掉。
_ACTION_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+){1,3}$")


class GovernanceStore:
    def __init__(self, db: Database | str) -> None:
        # 允许直接传 Database（MySQL/SQLite 由它决定方言），也兼容旧的路径字符串
        self.db = db if isinstance(db, Database) else Database(str(db))
        self.db_path = self.db.path or ""

    def _conn(self) -> Any:
        return self.db.raw_conn()

    def record(
        self,
        *,
        action: str,
        actor: str = "system",
        actor_role: str = "",
        target_type: str = "",
        target_id: str = "",
        before: dict[str, Any] | None = None,
        after: dict[str, Any] | None = None,
        reason: str = "",
        trace_id: str = "",
    ) -> None:
        if not _ACTION_RE.match(action or ""):
            raise ValueError(f"治理动作命名不合法：{action!r}（应形如 domain.action）")
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO governance_events"
                " (actor, actor_role, action, target_type, target_id, before_json, after_json,"
                "  reason, trace_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    actor, actor_role, action, target_type, target_id,
                    json.dumps(before or {}, ensure_ascii=False),
                    json.dumps(after or {}, ensure_ascii=False),
                    reason, trace_id, now_iso(),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def list_events(
        self, *, action: str | None = None, actor: str | None = None,
        target_id: str | None = None, target_type: str | None = None,
        actions: list[str] | None = None, limit: int = 100,
        after_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """按条件倒序查询。`after_id` 是游标分页：取比它更早（id 更小）的记录。

        为什么不用 offset：台账是 append-only 的，翻页期间新增记录会让 offset
        分页重复/漏行；按自增 id 游标翻页是稳定的。
        """
        sql = "SELECT * FROM governance_events WHERE 1=1"
        params: list[Any] = []
        if action:
            sql += " AND action=?"
            params.append(action)
        if actions:
            placeholders = ",".join("?" for _ in actions)
            sql += f" AND action IN ({placeholders})"
            params.extend(actions)
        if actor:
            sql += " AND actor=?"
            params.append(actor)
        if target_id:
            sql += " AND target_id=?"
            params.append(target_id)
        if target_type:
            sql += " AND target_type=?"
            params.append(target_type)
        if after_id is not None:
            sql += " AND id < ?"
            params.append(int(after_id))
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(limit, 500)))
        conn = self._conn()
        try:
            rows = conn.execute(sql, tuple(params)).fetchall()
        finally:
            conn.close()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = {k: row[k] for k in row.keys()}
            for key in ("before_json", "after_json"):
                try:
                    item[key.replace("_json", "")] = json.loads(item.get(key) or "{}")
                except ValueError:
                    item[key.replace("_json", "")] = {}
                item.pop(key, None)
            out.append(item)
        return out

    def targets_with_action(self, action: str, target_ids: list[str]) -> set[str]:
        """一次查出哪些目标已经有该动作记录。

        到期提醒去重原来对每条待办各查一次台账（N+1），且 list_events 的 500 条
        上限会让老待办"重新变成未提醒"。这里按目标集合批量查，两个问题一起消掉。
        """
        ids = [t for t in dict.fromkeys(target_ids) if t]
        if not ids:
            return set()
        placeholders = ",".join("?" for _ in ids)
        sql = (
            "SELECT DISTINCT target_id FROM governance_events"
            f" WHERE action=? AND target_id IN ({placeholders})"
        )
        conn = self._conn()
        try:
            rows = conn.execute(sql, (action, *ids)).fetchall()
        finally:
            conn.close()
        return {row[0] for row in rows if row[0]}

    def count(self, *, action: str | None = None) -> int:
        sql = "SELECT COUNT(*) FROM governance_events"
        params: tuple[Any, ...] = ()
        if action:
            sql += " WHERE action=?"
            params = (action,)
        conn = self._conn()
        try:
            return int(conn.execute(sql, params).fetchone()[0])
        finally:
            conn.close()

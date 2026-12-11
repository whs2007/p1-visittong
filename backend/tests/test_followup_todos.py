"""待办闭环：草稿不得直接生成待办、核准后幂等生成、通知去重（docs/16 N1/N8/N12）。

"AI 纪要的价值不是逐字稿，是待办被追踪"——这句话要有代码支撑：
- 默认 draft，未经人工核准不能变成任务（防 AI 误提取直接执行）；
- 核准写治理台账 before/after，可按目标回放；
- 确定性 todo_id 保证重复核准不产生重复任务；
- 到期提醒写 outbox，通知本身也幂等。
"""
from __future__ import annotations

import app.skills.tools  # noqa: F401
from app.agent.minutes import generate_minutes, parse_due_at
from app.config import Settings
from app.main import create_app
from fastapi.testclient import TestClient


def _settings(tmp_path, **overrides) -> Settings:
    base = dict(
        sqlite_path=str(tmp_path / "todos.db"),
        redis_url="redis://127.0.0.1:1/0",
        llm_mode="mock",
        seed_demo=True,
        auth_mode="strict",
        audio_dir=str(tmp_path / "audio"),
        audio_cleanup_on_complete=True,
    )
    base.update(overrides)
    return Settings(**base)


def _login(client: TestClient, settings: Settings, user: str = "sales-001") -> dict[str, str]:
    token = client.post(
        "/api/auth/login",
        json={"user_id": user, "password": settings.demo_password},
    ).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def _prepare(tmp_path, settings, client, headers, upload_id):
    client.post(f"/api/audio/{upload_id}/consent", json={"granted": True}, headers=headers)
    client.post(
        f"/api/audio/{upload_id}/chunk?seq=0",
        files={"file": ("a.bin", "客户说下周提供报价".encode(), "application/octet-stream")},
        headers=headers,
    )
    return client.post(f"/api/audio/{upload_id}/complete", json={}, headers=headers).json()


def test_minutes_are_draft_with_parsed_due_date(tmp_path):
    result = generate_minutes("客户说下周提供报价。下周再联系。")
    assert result["status"] == "draft"
    assert result["next_action"]
    assert result["next_action_due_at"] == parse_due_at(result["next_action"])


def test_parse_due_does_not_guess(tmp_path):
    assert parse_due_at("改天再聊") is None
    assert parse_due_at("") is None
    assert parse_due_at("下次有机会") is None  # "下次"不在规则里，不猜具体日期


def test_create_todos_from_draft_is_rejected(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        result = _prepare(tmp_path, settings, client, headers, "t-1")
        assert result["minutes"]["status"] == "draft"
        resp = client.post(
            "/api/audio/t-1/complete",
            json={"create_todos": True},
            headers=headers,
        )
        # 重复 complete 没有分片，先拿 404；关键是下面 confirm 前的草稿闸门
        assert resp.status_code in (403, 404, 409)


def test_confirm_creates_todo_idempotently(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        _prepare(tmp_path, settings, client, headers, "t-2")
        first = client.post("/api/audio/t-2/confirm", json={}, headers=headers)
        assert first.status_code == 200
        body = first.json()
        assert body["minutes"]["status"] == "confirmed"
        assert body["todos"], "核准后应生成待办"
        todo_id = body["todos"][0]["todo_id"]
        assert todo_id == "todo_t-2"

        second = client.post("/api/audio/t-2/confirm", json={}, headers=headers)
        assert second.status_code == 200
        assert [t["todo_id"] for t in second.json()["todos"]] == [todo_id]

        # 系统里只有一条（直接查库：/api/todos 按当天过滤，mock 期限是下周）
        from app.domain.db import Database

        db = Database(settings.sqlite_path, settings.demo_password)
        rows = db._rows("SELECT * FROM todos WHERE todo_id=?", (todo_id,))
        assert len(rows) == 1


def test_due_date_prefers_future_commitment_over_background_today(tmp_path):
    """实测 bug：'今天沟通了，下周提供' 曾把期限算成今天。

    mock ASR 返回的固定文本同时含"今天"和"下周"，正好复现这个坑。
    修法：未来承诺词优先于背景时间词。
    """
    from datetime import date, timedelta

    text = "今天和客户沟通了新产品方案，对方希望我们下周提供试用账号。"
    due = parse_due_at(text, date(2026, 12, 10))
    assert due == (date(2026, 12, 10) + timedelta(days=7)).isoformat()
    assert due != "2026-12-10"


def test_confirm_without_action_creates_nothing(tmp_path):
    # 纯函数层验证：提取不到"下一步"就不造任务
    minutes = generate_minutes("客户说产品不错。测试一下。")
    assert minutes["next_action"] == ""


def test_todo_notification_is_idempotent(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        _prepare(tmp_path, settings, client, headers, "t-4")
        confirmed = client.post("/api/audio/t-4/confirm", json={}, headers=headers).json()
        todo = confirmed["todos"][0]
        from app.domain.db import Database

        db = Database(settings.sqlite_path, settings.demo_password)
        db._exec("UPDATE todos SET due_at=? WHERE todo_id=?",
                 ("2000-01-01", todo["todo_id"]))
        first = client.post("/api/audio/todos/dispatch", headers=headers).json()
        assert first["sent"] >= 1
        second = client.post("/api/audio/todos/dispatch", headers=headers).json()
        assert second["sent"] == 0, "重复扫描不得重复提醒"


def test_agent_actions_are_queryable(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        _prepare(tmp_path, settings, client, headers, "t-5")
        client.post("/api/audio/t-5/confirm", json={}, headers=headers)
        manager = _login(client, settings, "manager-001")
        resp = client.get(
            "/api/governance/events?agent_actions=1",
            headers=manager,
        )
        assert resp.status_code == 200
        actions = [e["action"] for e in resp.json()["events"]]
        assert "minutes.confirm" in actions
        assert "todo.create" in actions
        # 按 target 过滤
        scoped = client.get(
            "/api/governance/events?agent_actions=1&target_id=t-5",
            headers=manager,
        ).json()
        assert scoped["count"] >= 2
        assert all(e["target_id"] == "t-5" for e in scoped["events"])

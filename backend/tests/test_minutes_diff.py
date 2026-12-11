"""纪要字段级 diff（v0.14）。

v0.11 把纪要做了版本化，回答的是"存了什么"；但核准带人工修正时，
主管真正问的是"这一版比上一版改了哪几处"。本文件锁定这个语义：
- 标量字段改动 → `changed` + before/after；
- 列表字段 → 按增删比，不比位置；
- 起止版本相同 / 版本不存在 → 明确的 4xx，而不是返回"无差异"；
- 归属校验：别人的录音看不到 diff（404，不泄露存在性）。
"""
from __future__ import annotations

import app.skills.tools  # noqa: F401
from app.config import Settings
from app.main import create_app
from fastapi.testclient import TestClient


def _settings(tmp_path, **overrides) -> Settings:
    base = dict(
        sqlite_path=str(tmp_path / "diff.db"),
        redis_url="redis://127.0.0.1:1/0",
        llm_mode="mock",
        seed_demo=True,
        auth_mode="strict",
        audio_dir=str(tmp_path / "audio"),
        audio_cleanup_on_complete=False,
    )
    base.update(overrides)
    return Settings(**base)


def _login(client: TestClient, settings: Settings, user: str = "sales-001") -> dict[str, str]:
    token = client.post(
        "/api/auth/login",
        json={"user_id": user, "password": settings.demo_password},
    ).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def _draft(client, headers, upload_id: str) -> dict:
    """走完整链路产出一版草稿（含同意闸门，不能绕过）。"""
    client.post(f"/api/audio/{upload_id}/consent", json={"granted": True}, headers=headers)
    client.post(
        f"/api/audio/{upload_id}/chunk?seq=0",
        files={"file": ("a.bin", b"abc", "application/octet-stream")},
        headers=headers,
    )
    resp = client.post(f"/api/audio/{upload_id}/complete", json={}, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_minutes_diff_reports_scalar_and_list_changes(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        draft = _draft(client, headers, "u-diff-1")
        assert draft["minutes_version"] == 1

        confirm = client.post(
            "/api/audio/u-diff-1/confirm",
            json={
                "edits": {
                    "summary": "人工修正后的摘要",
                    "points": ["预算已确认", "下周提供试用账号"],
                    "next_action": "下周三前提供试用账号",
                    "next_action_due_at": "2026-12-18",
                }
            },
            headers=headers,
        )
        assert confirm.status_code == 200, confirm.text
        assert confirm.json()["minutes_version"] == 2

        resp = client.get(
            "/api/audio/u-diff-1/minutes/diff?from_version=1", headers=headers
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["from"]["version"] == 1
        assert body["to"]["version"] == 2
        assert body["status_changed"] is True
        assert body["changed"] is True

        by_field = {item["field"]: item for item in body["changes"]}
        assert by_field["summary"]["kind"] == "changed"
        assert by_field["summary"]["after"] == "人工修正后的摘要"
        assert by_field["points"]["kind"] == "list"
        assert "预算已确认" in by_field["points"]["added"]
        assert by_field["next_action_due_at"]["after"] == "2026-12-18"
        # 状态变化单独给出，不混进内容 changes
        assert "status" in body["fields"]


def test_minutes_diff_list_removal(tmp_path):
    """删要点要能被看见：只报 added 的 diff 等于"只报加法不报减法"。"""
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        _draft(client, headers, "u-diff-2")
        first = client.post(
            "/api/audio/u-diff-2/confirm",
            json={"edits": {"points": ["甲", "乙", "丙"]}},
            headers=headers,
        )
        assert first.status_code == 200
        second = client.post(
            "/api/audio/u-diff-2/confirm",
            json={"edits": {"points": ["甲", "丙", "丁"]}},
            headers=headers,
        )
        assert second.status_code == 200
        assert second.json()["minutes_version"] == 3

        body = client.get(
            "/api/audio/u-diff-2/minutes/diff?from_version=2&to_version=3",
            headers=headers,
        ).json()
        points = next(item for item in body["changes"] if item["field"] == "points")
        assert points["added"] == ["丁"]
        assert points["removed"] == ["乙"]
        assert points["before_count"] == 3
        assert points["after_count"] == 3


def test_minutes_diff_rejects_same_and_missing_versions(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        _draft(client, headers, "u-diff-3")

        same = client.get(
            "/api/audio/u-diff-3/minutes/diff?from_version=1&to_version=1",
            headers=headers,
        )
        assert same.status_code == 400
        assert same.json()["code"] == "SAME_VERSION"

        missing = client.get(
            "/api/audio/u-diff-3/minutes/diff?from_version=99", headers=headers
        )
        assert missing.status_code == 404
        assert missing.json()["code"] == "MINUTES_VERSION_NOT_FOUND"


def test_minutes_diff_respects_upload_ownership(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        _draft(client, headers, "u-diff-4")
        other = client.post(
            "/api/auth/login",
            json={"user_id": "manager-001", "password": settings.demo_password},
        ).json()
        # 主管可以看（治理视角）
        manager_headers = {"Authorization": f"Bearer {other['token']}"}
        client.post("/api/audio/u-diff-4/confirm", json={}, headers=headers)
        assert client.get(
            "/api/audio/u-diff-4/minutes/diff?from_version=1", headers=manager_headers
        ).status_code == 200

        # 非本人的销售看不到：404 而不是 403，避免泄露 upload_id 是否存在
        from app.auth import hash_password
        from app.domain.db import Database

        db = Database(settings.sqlite_path)
        db._exec(  # noqa: SLF001 - 测试夹具
            "INSERT OR REPLACE INTO users (user_id,name,role,region,created_at,password_hash)"
            " VALUES (?,?,?,?,?,?)",
            ("sales-009", "李四", "sales", "北京", "2026-01-01T00:00:00",
             hash_password(settings.demo_password)),
        )
        stranger = client.post(
            "/api/auth/login",
            json={"user_id": "sales-009", "password": settings.demo_password},
        ).json()
        stranger_headers = {"Authorization": f"Bearer {stranger['token']}"}
        resp = client.get(
            "/api/audio/u-diff-4/minutes/diff?from_version=1", headers=stranger_headers
        )
        assert resp.status_code == 404
        assert resp.json()["code"] == "AUDIO_NOT_FOUND"

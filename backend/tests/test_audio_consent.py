"""录音合规闸门：先告知同意、可撤回、可删除、留存清理（docs/16 N6/N7）。

旧版 test_audio.py 断言「无同意也能上传」，新契约下必然失败——这是行为变更，
不是回归。本文件覆盖新契约；旧文件的迁移说明写在 docs/18 施工留痕里。
"""
from __future__ import annotations

import app.skills.tools  # noqa: F401
from app.config import Settings
from app.main import create_app
from fastapi.testclient import TestClient


def _settings(tmp_path, **overrides) -> Settings:
    base = dict(
        sqlite_path=str(tmp_path / "consent.db"),
        redis_url="redis://127.0.0.1:1/0",
        llm_mode="mock",
        seed_demo=True,
        auth_mode="strict",
        audio_dir=str(tmp_path / "audio"),
        audio_retention_hours=24,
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


def _consent(client, headers, upload_id="u-1", granted=True) -> dict:
    return client.post(
        f"/api/audio/{upload_id}/consent",
        json={"granted": granted},
        headers=headers,
    ).json()


def test_upload_requires_consent(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        resp = client.post(
            "/api/audio/u-1/chunk?seq=0",
            files={"file": ("a.bin", b"abc", "application/octet-stream")},
            headers=headers,
        )
        assert resp.status_code == 403
        assert resp.json()["code"] == "AUDIO_CONSENT_REQUIRED"
        assert not (tmp_path / "audio" / "u-1.bin").exists()


def test_consent_grant_upload_complete_and_raw_cleanup(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        granted = _consent(client, headers, "u-2")
        assert granted["granted"] is True
        assert granted["script_version"] == "v1"
        assert "录音" in granted["script"]

        up = client.post(
            "/api/audio/u-2/chunk?seq=0",
            files={"file": ("a.bin", b"abc", "application/octet-stream")},
            headers=headers,
        )
        assert up.status_code == 200
        assert up.json()["chunks"] == 1

        done = client.post("/api/audio/u-2/complete", json={}, headers=headers)
        assert done.status_code == 200
        body = done.json()
        assert body["consent_version"] == "v1"
        assert body["raw_deleted"] is True
        assert not (tmp_path / "audio" / "u-2.bin").exists()
        # 逐字稿留档（受 retention 约束）
        assert (tmp_path / "audio" / "u-2.txt").exists()


def test_revoke_blocks_further_upload_and_delete_clears(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        _consent(client, headers, "u-3")
        client.post(
            "/api/audio/u-3/chunk?seq=0",
            files={"file": ("a.bin", b"abc", "application/octet-stream")},
            headers=headers,
        )
        revoke = client.post("/api/audio/u-3/revoke", headers=headers)
        assert revoke.status_code == 200
        blocked = client.post(
            "/api/audio/u-3/chunk?seq=1",
            files={"file": ("a.bin", b"def", "application/octet-stream")},
            headers=headers,
        )
        assert blocked.status_code == 403

        # 重新同意后可删；删除清音频与逐字稿
        _consent(client, headers, "u-3")
        done = client.post("/api/audio/u-3/complete", json={}, headers=headers)
        assert done.status_code == 200
        deleted = client.delete("/api/audio/u-3", headers=headers)
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] is True
        assert not (tmp_path / "audio" / "u-3.bin").exists()
        assert not (tmp_path / "audio" / "u-3.txt").exists()
        assert client.post(
            "/api/audio/u-3/chunk?seq=2",
            files={"file": ("a.bin", b"ghi", "application/octet-stream")},
            headers=headers,
        ).status_code == 403


def test_refusal_is_recorded_and_blocks(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        refused = _consent(client, headers, "u-4", granted=False)
        assert refused["granted"] is False
        assert client.post(
            "/api/audio/u-4/chunk?seq=0",
            files={"file": ("a.bin", b"abc", "application/octet-stream")},
            headers=headers,
        ).status_code == 403


def test_consent_events_are_auditable(tmp_path):
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        _consent(client, headers, "u-5")
        manager = _login(client, settings, "manager-001")
        events = client.get("/api/governance/events", headers=manager)
        assert events.status_code == 200
        rows = events.json()["events"]
        actions = [e.get("action") for e in rows]
        assert "audio.consent.grant" in actions


def test_retention_cleanup_removes_old_transcript(tmp_path):
    import os
    import time

    settings = _settings(tmp_path, audio_retention_hours=1)
    with TestClient(create_app(settings)) as client:
        headers = _login(client, settings)
        _consent(client, headers, "u-6")
        client.post(
            "/api/audio/u-6/chunk?seq=0",
            files={"file": ("a.bin", b"abc", "application/octet-stream")},
            headers=headers,
        )
        client.post("/api/audio/u-6/complete", json={}, headers=headers)
        transcript = tmp_path / "audio" / "u-6.txt"
        assert transcript.exists()
        old = time.time() - 7200
        os.utime(transcript, (old, old))
        res = client.post("/api/audio/retention/cleanup", headers=headers)
        assert res.status_code == 200
        assert res.json()["removed"] >= 1
        assert not transcript.exists()

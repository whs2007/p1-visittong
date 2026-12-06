"""临时脚本：用 MySQL 后端跑一遍真实应用链路（登录 + 一轮聊天 + 落库校验）。"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

os.environ.setdefault("AUTH_ALLOW_INSECURE_SECRET", "1")
os.environ.setdefault("AUTH_MODE", "strict")
os.environ.setdefault("LLM_MODE", "mock")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

DSN = "mysql://visittong:visittong_pwd@127.0.0.1:3316/visittong"

settings = Settings(
    db_backend="mysql",
    mysql_dsn=DSN,
    sqlite_path=str(Path(__file__).parent / "_mysql_side.db"),
    llm_mode="mock",
    seed_demo=True,
    redis_url="redis://127.0.0.1:1/0",
    approval_timeout_s=5,
)

app = create_app(settings)
with TestClient(app) as client:
    print("health:", client.get("/api/health").json())
    login = client.post("/api/auth/login", json={"user_id": "sales-001", "password": "123456"})
    assert login.status_code == 200, login.text
    client.headers.update({"Authorization": f"Bearer {login.json()['token']}"})

    session = client.post("/api/sessions", json={}).json()
    sid = session["session_id"]
    with client.stream(
        "POST", "/api/chat/stream", json={"session_id": sid, "message": "查一下我今天的拜访待办"}
    ) as response:
        events = []
        name = None
        for line in response.iter_lines():
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                events.append((name, json.loads(line[5:].strip())))

    names = [n for n, _ in events]
    cards = [d.get("card_name") for n, d in events if n == "card"]
    print("sse names:", names)
    print("cards:", cards)
    print("done ok:", "done" in names, "| error:", "error" in names)

    export = client.get(f"/api/sessions/{sid}/export")
    print("export entries:", export.json().get("count") if export.status_code == 200 else export.text[:200])

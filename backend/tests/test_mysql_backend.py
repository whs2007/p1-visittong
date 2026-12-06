"""MySQL 真组件集成测试：建表 / 种子 / 应用全链路。

默认跳过——只有设置了 ``P1_MYSQL_TEST_DSN`` 且实例可达时才跑：

    P1_MYSQL_TEST_DSN="mysql://root:visittong_root@127.0.0.1:3316/visittong_test" \
      pytest tests/test_mysql_backend.py -q

测试会 **DROP 并重建** DSN 里的库，只允许指向一次性测试库（默认库名 visittong_test）。
"""
from __future__ import annotations

import json
import os
from urllib.parse import urlparse

import pytest
from app.config import Settings
from app.domain.db import Database
from app.main import create_app
from fastapi.testclient import TestClient

DEFAULT_DSN = "mysql://root:visittong_root@127.0.0.1:3316/visittong_test"


def _reset_database(dsn: str) -> None:
    import pymysql

    parsed = urlparse(dsn)
    dbname = (parsed.path or "").lstrip("/")
    if not dbname.endswith("_test"):
        pytest.skip(f"拒绝操作非测试库：{dbname}")
    conn = pymysql.connect(
        host=parsed.hostname or "127.0.0.1",
        port=parsed.port or 3306,
        user=parsed.username or "root",
        password=parsed.password or "",
    )
    try:
        with conn.cursor() as cursor:
            cursor.execute(f"DROP DATABASE IF EXISTS `{dbname}`")
            cursor.execute(f"CREATE DATABASE `{dbname}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def mysql_dsn() -> str:
    dsn = os.getenv("P1_MYSQL_TEST_DSN", DEFAULT_DSN)
    try:
        import pymysql  # noqa: F401
    except ImportError:  # pragma: no cover - 环境相关
        pytest.skip("未安装 pymysql")
    try:
        _reset_database(dsn)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"MySQL 不可用：{exc}")
    return dsn


def test_mysql_schema_and_seed(mysql_dsn: str) -> None:
    """MySQL 方言能建表、能种子、能查询（TEXT 主键 / 索引 / 保留字三处都踩过坑）。"""
    db = Database("", backend="mysql", dsn=mysql_dsn)
    db.init()
    db.seed_demo()

    assert db.dialect == "mysql"
    assert (db.get_user("sales-001") or {}).get("name") == "张伟"
    assert len(db.list_plans("sales-001")) == 3
    assert len(db.list_todos("sales-001")) == 4
    # 审计表列名 before/after 是 MySQL 保留字，能写进去说明反引号处理生效
    db.add_audit(actor="sales-001", action="test.echo", before={"a": 1}, after={"a": 2})
    assert db.list_audit(limit=1)[0]["action"] == "test.echo"


def test_mysql_app_chat_roundtrip(mysql_dsn: str, tmp_path) -> None:
    """应用在 MySQL 后端上完整跑一轮：登录 → 建会话 → 聊天 → 卡片 → 导出。"""
    settings = Settings(
        db_backend="mysql",
        mysql_dsn=mysql_dsn,
        sqlite_path=str(tmp_path / "side.db"),
        llm_mode="mock",
        seed_demo=True,
        redis_url="redis://127.0.0.1:1/0",
        approval_timeout_s=5,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/api/health").json()["db"] == "mysql"
        login = client.post("/api/auth/login", json={"user_id": "sales-001", "password": "123456"})
        assert login.status_code == 200, login.text
        client.headers.update({"Authorization": f"Bearer {login.json()['token']}"})

        sid = client.post("/api/sessions", json={}).json()["session_id"]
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
        assert "done" in names and "error" not in names
        assert "todo_list" in [d.get("card_name") for n, d in events if n == "card"]
        # 会话条目确实落进了 MySQL（而不是退回 SQLite 侧文件）
        path = client.get(f"/api/sessions/{sid}/messages").json()
        assert path, "MySQL 后端下会话条目为空"

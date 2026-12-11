"""local 档全链路验收：MySQL + Redis + Kafka + Milvus 四个真组件串起来跑。

和 demo 档（零依赖）是两份独立证据，互不污染。运行前先起容器：

    docker compose -f infra/docker-compose.yml -p p1-local --profile local up -d
    ../.venv-ci/Scripts/python.exe scripts/local_stack_smoke.py

输出 JSON 报告到 .probe-evidence/local-stack-<时间戳>.json，并把关键结论打到 stdout。
任何一项没真的走真组件，脚本就以非零退出码结束——不允许「看起来通过了」。
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path

os.environ.setdefault("AUTH_ALLOW_INSECURE_SECRET", "1")
os.environ.setdefault("AUTH_MODE", "strict")
os.environ.setdefault("LLM_MODE", "mock")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import PROJECT_DIR, Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

MYSQL_DSN = os.getenv(
    "SMOKE_MYSQL_DSN", "mysql://visittong:visittong_pwd@127.0.0.1:3316/visittong"
)
REDIS_URL = os.getenv("SMOKE_REDIS_URL", "redis://127.0.0.1:6380/0")
KAFKA = os.getenv("SMOKE_KAFKA", "127.0.0.1:9092")
MILVUS = os.getenv("SMOKE_MILVUS", "http://127.0.0.1:19530")

failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}{(' — ' + detail) if detail else ''}")
    if not ok:
        failures.append(f"{name}: {detail}")


settings = Settings(
    db_backend="mysql",
    mysql_dsn=MYSQL_DSN,
    redis_url=REDIS_URL,
    kafka_bootstrap_servers=KAFKA,
    knowledge_backend="milvus",
    milvus_uri=MILVUS,
    llm_mode="mock",
    seed_demo=True,
    approval_timeout_s=5,
    # 每次跑独立 collection，避免上一次的残留文档影响计数断言
    milvus_collection=f"visittong_smoke_{datetime.now():%Y%m%d_%H%M%S}",
)

report: dict[str, object] = {
    "generated_at": datetime.now().isoformat(timespec="seconds"),
    "tier": "local",
    "targets": {
        "mysql": MYSQL_DSN.split("@")[-1],
        "redis": REDIS_URL,
        "kafka": KAFKA,
        "milvus": MILVUS,
    },
}

app = create_app(settings)
with TestClient(app) as client:
    health = client.get("/api/health").json()
    print("health:", json.dumps(health, ensure_ascii=False))
    report["health"] = health

    check("MySQL 真后端", health.get("db") == "mysql", f"db={health.get('db')}")
    check("Redis 真后端", health.get("redis") == "redis",
          f"redis={health.get('redis')} reason={health.get('redis_reason')}")
    check("Kafka 真传输", health.get("kafka") == "kafka",
          f"kafka={health.get('kafka')} reason={health.get('kafka_reason')}")

    login = client.post("/api/auth/login", json={"user_id": "manager-001", "password": "123456"})
    check("主管登录（MySQL 账号）", login.status_code == 200, login.text[:200])
    if login.status_code != 200:
        raise SystemExit(1)
    client.headers.update({"Authorization": f"Bearer {login.json()['token']}"})

    # 触发 Hive->Kafka->consumer 链路：事件真的过 broker，consumer 写进 Milvus
    sync = client.post("/api/knowledge/sync")
    sync_body = sync.json()
    print("knowledge sync:", json.dumps(sync_body, ensure_ascii=False))
    report["knowledge_sync"] = sync_body
    check("/knowledge/sync 走通", sync.status_code == 200, sync.text[:200])
    check("同步消费到事件", int(sync_body.get("processed") or 0) >= 1,
          f"processed={sync_body.get('processed')}")
    check("Milvus 是检索后端", sync_body.get("backend") == "milvus",
          f"backend={sync_body.get('backend')}")
    docs = int(sync_body.get("docs") or 0)
    check("Milvus 文档数 > 0", docs > 0, f"docs={docs}")

    status = client.get("/api/knowledge/status").json()
    report["knowledge_status"] = status
    check("状态接口口径一致", status.get("backend") == "milvus" and status.get("docs") == docs,
          json.dumps(status, ensure_ascii=False)[:200])

    # 检索真的走 Milvus 向量链路
    search = client.get("/api/knowledge/search", params={"q": "字节跳动", "top_k": 3}).json()
    report["knowledge_search"] = search
    hits = search.get("results") or []
    check("检索有命中", bool(hits), f"hits={len(hits)}")
    if hits:
        check("检索 retriever=milvus", hits[0].get("retriever") == "milvus",
              f"retriever={hits[0].get('retriever')}")

    # 一轮真实聊天：MySQL 落会话 + Redis 存热状态 + Kafka/DB 事件箱都在链路里
    session = client.post("/api/sessions", json={}).json()
    sid = session["session_id"]
    names: list[str] = []
    cards: list[str] = []
    with client.stream(
        "POST", "/api/chat/stream", json={"session_id": sid, "message": "查一下我今天的拜访待办"}
    ) as response:
        name = None
        for line in response.iter_lines():
            if line.startswith("event:"):
                name = line[6:].strip()
                names.append(name)
            elif line.startswith("data:") and name == "card":
                cards.append(json.loads(line[5:].strip()).get("card_name"))
    report["chat"] = {"sse_names": names, "cards": cards}
    check("SSE 完整结束", "done" in names, f"names={names[:12]}")
    check("无 error 事件", "error" not in names, f"names={names[:12]}")
    check("业务卡片产出", bool(cards), f"cards={cards}")

    # 会话确实落在 MySQL：换个连接直接查表
    from app.domain.db import Database

    verifier = Database("", backend="mysql", dsn=MYSQL_DSN)
    rows = verifier._rows(  # noqa: SLF001
        "SELECT COUNT(*) AS n FROM session_entries WHERE session_id=?", (sid,)
    )
    entries = int(rows[0]["n"]) if rows else 0
    report["mysql_entries"] = entries
    check("会话已落 MySQL", entries > 0, f"entries={entries}")

report["failures"] = failures
report["ok"] = not failures

out_dir = PROJECT_DIR / ".probe-evidence"
out_dir.mkdir(parents=True, exist_ok=True)
out_path = out_dir / f"local-stack-{datetime.now():%Y%m%d_%H%M%S}.json"
out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
print(f"\n报告：{out_path}")
print("结论：" + ("全部通过" if not failures else f"{len(failures)} 项未通过"))
if failures:
    for item in failures:
        print(" -", item)
    raise SystemExit(1)

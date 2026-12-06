"""Kafka 真组件集成测试：produce 到 broker / consumer 消费 / DB 账本状态流转。

默认跳过，设置 ``P1_KAFKA_BOOTSTRAP`` 且 broker 可达时才跑：

    P1_KAFKA_BOOTSTRAP="127.0.0.1:9092" pytest tests/test_kafka_pipeline.py -q
"""
from __future__ import annotations

import os
import uuid

import pytest
from app.domain.db import Database
from app.domain.pipeline import EventPipeline

RUN_ID = uuid.uuid4().hex[:8]


@pytest.fixture()
def pipeline(tmp_path) -> EventPipeline:
    bootstrap = os.getenv("P1_KAFKA_BOOTSTRAP", "").strip()
    if not bootstrap:
        pytest.skip("未设置 P1_KAFKA_BOOTSTRAP")
    db = Database(str(tmp_path / "kafka.db"))
    db.init()
    # topic 前缀与 consumer group 都要带本次运行的随机后缀：
    # 否则上一轮测试 commit 的 offset 会让这一轮 poll 到旧消息。
    pipe = EventPipeline(
        db,
        kafka_bootstrap=bootstrap,
        topic_prefix=f"visittong.test.{RUN_ID}.",
        group_id=f"visittong-test-{RUN_ID}",
    )
    if pipe.backend != "kafka":
        pytest.skip(f"Kafka 不可用：{pipe.backend_reason}")
    yield pipe
    if pipe._consumer is not None:  # noqa: SLF001 - 测试收尾
        pipe._consumer.close()  # noqa: SLF001
    if pipe._producer is not None:  # noqa: SLF001
        pipe._producer.close()  # noqa: SLF001


def test_kafka_emit_drain_and_ledger(pipeline: EventPipeline) -> None:
    seen: list[dict] = []

    def handler(event: dict) -> None:
        seen.append(event)

    event_id = pipeline.emit("hive2kafka.knowledge_sync", {"mode": "full", "n": 3})
    assert event_id.startswith("evt_")

    # 消息真的过了 broker：consumer 能从 Kafka 拿到，且 handler 收到原始 topic
    processed = pipeline.drain(handler, limit=10, timeout_ms=8000)
    assert processed == 1, f"未从 Kafka 消费到消息（drain={processed}）"
    assert seen[0]["topic"] == "hive2kafka.knowledge_sync"
    assert seen[0]["payload"] == {"mode": "full", "n": 3}
    assert seen[0]["event_id"] == event_id

    # DB 账本是权威：消息处理后状态同步为 processed
    row = pipeline.recent(1)[0]
    assert row["event_id"] == event_id
    assert row["status"] == "processed"
    assert row["processed_at"]


def test_kafka_topic_is_prefixed(pipeline: EventPipeline) -> None:
    """topic 前缀要真的生效——避免本地测试污染业务 topic。"""
    pipeline.emit("hive2kafka.knowledge_sync", {"mode": "incr"})
    full = pipeline._topic("hive2kafka.knowledge_sync")  # noqa: SLF001
    assert full == f"visittong.test.{RUN_ID}.hive2kafka.knowledge_sync"
    assert pipeline._strip(full) == "hive2kafka.knowledge_sync"  # noqa: SLF001


def test_db_fallback_when_kafka_absent(tmp_path) -> None:
    """没配 bootstrap 时走 DB 档，行为与老实现完全一致（默认零依赖路径不回归）。"""
    db = Database(str(tmp_path / "plain.db"))
    db.init()
    pipe = EventPipeline(db)
    assert pipe.backend == "db"
    seen: list[dict] = []
    event_id = pipe.emit("hive2kafka.knowledge_sync", {"mode": "full"})
    assert pipe.drain(lambda e: seen.append(e)) == 1
    assert seen[0]["event_id"] == event_id
    assert pipe.recent(1)[0]["status"] == "processed"
    # 已处理的事件不会再被消费
    assert pipe.drain(lambda e: seen.append(e)) == 0

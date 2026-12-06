"""数据管道：Hive -> Kafka -> consumer 的事件箱。

两种档位，语义一致、证据分开：

- **db 档（默认）**：事件落 `ingest_events` 表，`drain()` 等价 consumer：
  取 pending -> 处理 -> 标记 processed。重复事件幂等（doc_id upsert）。
- **kafka 档（配了 `kafka_bootstrap_servers`）**：`emit()` 除了写 DB 账本，
  还会把消息 produce 到真实 broker；`drain()` 从 broker 消费、处理、再提交 offset。

DB 在两种档位下都保留，作为可审计账本——Kafka 是传输通道，不是唯一事实源，
这样「消息真的过了 broker」和「事后还能查谁处理了什么」两件事都不丢。
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable

from app.domain.db import Database
from app.utils import new_id, now_iso

log = logging.getLogger("visittong.pipeline")


class EventPipeline:
    def __init__(
        self,
        db: Database,
        *,
        kafka_bootstrap: str = "",
        topic_prefix: str = "visittong.",
        group_id: str = "visittong-consumer",
    ) -> None:
        self.db = db
        self.kafka_bootstrap = kafka_bootstrap.strip()
        self.topic_prefix = topic_prefix
        self.group_id = group_id
        self.backend = "db"
        self.backend_reason = ""
        self._producer: Any = None
        self._consumer: Any = None
        if self.kafka_bootstrap:
            self._connect_kafka()

    # ------------------------------------------------------------------ #
    # Kafka 连接
    # ------------------------------------------------------------------ #
    def _connect_kafka(self) -> None:
        try:
            from kafka import KafkaConsumer, KafkaProducer  # type: ignore
        except Exception as exc:  # noqa: BLE001
            self.backend_reason = f"未安装 kafka-python：{exc}"
            return
        try:
            # kafka-python 3.x 移除了 value_serializer/deserializer 的宽松兼容，
            # 也不再接受 api_version_auto_timeout_ms：这里统一手写 bytes 编解码。
            self._producer = KafkaProducer(
                bootstrap_servers=self.kafka_bootstrap,
                acks=1,
                request_timeout_ms=5000,
            )
            self._consumer = KafkaConsumer(
                bootstrap_servers=self.kafka_bootstrap,
                group_id=self.group_id,
                auto_offset_reset="earliest",
                enable_auto_commit=False,
                consumer_timeout_ms=1000,
            )
            self.backend = "kafka"
        except Exception as exc:  # noqa: BLE001
            self.backend_reason = f"Kafka 连接失败：{exc}"
            self._producer = None
            self._consumer = None

    def _topic(self, topic: str) -> str:
        return f"{self.topic_prefix}{topic}" if self.topic_prefix else topic

    def _strip(self, topic: str) -> str:
        if self.topic_prefix and topic.startswith(self.topic_prefix):
            return topic[len(self.topic_prefix):]
        return topic

    def _subscribe(self, topic: str) -> None:
        full = self._topic(topic)
        if self._consumer is None:
            return
        assigned = {str(tp.topic) for tp in self._consumer.assignment()}
        if full not in assigned and full not in self._subscribed_topics():
            self._consumer.subscribe([full])

    def _subscribed_topics(self) -> set[str]:
        """kafka-python 的 subscription() 返回 topic 名集合（未订阅时为空）。"""
        if self._consumer is None:
            return set()
        try:
            return {str(t) for t in (self._consumer.subscription() or [])}
        except Exception:  # noqa: BLE001
            return set()

    # ------------------------------------------------------------------ #
    # 写入
    # ------------------------------------------------------------------ #
    def emit(self, topic: str, payload: dict[str, Any]) -> str:
        event_id = new_id("evt")
        self.db._exec(  # noqa: SLF001
            "INSERT INTO ingest_events (event_id,topic,payload,status,created_at)"
            " VALUES (?,?,?,?,?)",
            (event_id, topic, json.dumps(payload, ensure_ascii=False), "pending", now_iso()),
        )
        if self._producer is not None:
            try:
                body = json.dumps(
                    {"event_id": event_id, "topic": topic, "payload": payload},
                    ensure_ascii=False,
                ).encode("utf-8")
                self._producer.send(self._topic(topic), body).get(timeout=5)
            except Exception as exc:  # noqa: BLE001
                # 传输失败不能让业务写失败：DB 账本已落，drain 仍可从 DB 兜底
                self.backend_reason = f"produce 失败：{exc}"
                log.warning("kafka produce 失败，回退 DB 事件箱：%s", exc)
        return event_id

    # ------------------------------------------------------------------ #
    # 消费
    # ------------------------------------------------------------------ #
    def pending(self, limit: int = 100) -> list[dict[str, Any]]:
        return self.db._rows(  # noqa: SLF001
            "SELECT * FROM ingest_events WHERE status='pending' ORDER BY created_at LIMIT ?", (limit,)
        )

    def mark_processed(self, event_id: str) -> None:
        self.db._exec(  # noqa: SLF001
            "UPDATE ingest_events SET status='processed', processed_at=? WHERE event_id=?",
            (now_iso(), event_id),
        )

    def _status_of(self, event_id: str) -> str:
        row = self.db._fetchone(  # noqa: SLF001
            "SELECT status FROM ingest_events WHERE event_id=?", (event_id,)
        )
        return str((row or {}).get("status") or "")

    def mark_status(self, event_id: str, status: str) -> None:
        """非 processed 的终态（如 dead）：`processed_at` 语义为「最后一次处理时间」。"""
        self.db._exec(  # noqa: SLF001
            "UPDATE ingest_events SET status=?, processed_at=? WHERE event_id=?",
            (status, now_iso(), event_id),
        )

    def drain(
        self,
        handler: Callable[[dict[str, Any]], Any],
        limit: int = 100,
        *,
        timeout_ms: int = 3000,
    ) -> int:
        if self._producer is None or self._consumer is None:
            return self._drain_db(handler, limit)
        return self._drain_kafka(handler, limit, timeout_ms)

    def _drain_db(self, handler: Callable[[dict[str, Any]], Any], limit: int) -> int:
        processed = 0
        for event in self.pending(limit):
            payload = json.loads(event.get("payload") or "{}")
            handler({"topic": event["topic"], "payload": payload, "event_id": event["event_id"]})
            self.mark_processed(event["event_id"])
            processed += 1
        return processed

    def _drain_kafka(
        self, handler: Callable[[dict[str, Any]], Any], limit: int, timeout_ms: int,
    ) -> int:
        """从 broker 消费。先按 DB 里 pending 事件的 topic 订阅，避免订阅全量 pattern。

        `poll()` 在 kafka-python 里是阻塞的（最长 timeout_ms），首次 poll 还要等
        group 分配，所以这里给一个略宽的整体截止时间，拿到至少一条后再放宽退出条件。
        """
        topics = {str(row["topic"]) for row in self.pending(limit)}
        if not topics:
            return 0
        for topic in topics:
            self._subscribe(topic)

        processed = 0
        deadline = time.monotonic() + max(timeout_ms, 1000) / 1000.0
        while processed < limit and time.monotonic() < deadline:
            batches = self._consumer.poll(timeout_ms=300)
            if not batches:
                if processed:
                    break
                continue
            for _tp, records in batches.items():
                for record in records:
                    if processed >= limit:
                        break
                    raw = record.value or b"{}"
                    try:
                        message = json.loads(raw.decode("utf-8")) if isinstance(raw, bytes) else raw
                    except (ValueError, UnicodeDecodeError):
                        message = {}
                    topic = self._strip(str(_tp.topic))
                    event_id = str(message.get("event_id") or "")
                    # Kafka 至少一次语义：offset 回退或换 consumer 时会重复投递。
                    # 账本里已是 processed 的直接跳过，保证 handler 不会跑第二遍。
                    if event_id and self._status_of(event_id) == "processed":
                        continue
                    handler({
                        "topic": topic,
                        "payload": message.get("payload") or {},
                        "event_id": event_id,
                    })
                    if event_id:
                        self.mark_processed(event_id)
                    processed += 1
            self._consumer.commit()
        return processed

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        return self.db._rows(  # noqa: SLF001
            "SELECT * FROM ingest_events ORDER BY created_at DESC LIMIT ?", (limit,)
        )

    def health(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "reason": self.backend_reason,
            "kafka": self.kafka_bootstrap,
        }

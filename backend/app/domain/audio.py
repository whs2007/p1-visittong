"""音频分片聚合：优先 Redis（生产可横向扩展），不可用时降级进程内。

对齐模板链路：录音分片上传 → Redis 聚合 → 完成后 ASR → 异步纪要。
`AudioStore` 只负责"按 upload_id 聚合有序分片"，转写/纪要由上层完成。

资源边界（docs/18 审计后补）：
- Redis 侧 key 有 TTL，memory 侧原先**没有**任何回收——放弃的上传会永久占着
  进程内存。这里给 memory 补同样的 TTL，并在写入时顺手清扫。
- 单分片与单次录音都有大小上限、分片数有上限：没有上限时一个循环上传就能
  把进程打爆，而且这种失败发生在 ASR 之前，日志里只会看到 OOM。
"""
from __future__ import annotations

import time
from typing import Any

from app.config import Settings


class AudioStore:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.backend = "memory"
        self.backend_reason = ""
        self._redis: Any = None
        self._chunks: dict[str, dict[int, bytes]] = {}
        self._seen: dict[str, float] = {}

    async def init(self) -> None:
        try:
            import redis.asyncio as redis

            client = redis.from_url(
                self.settings.redis_url,
                socket_connect_timeout=1, socket_timeout=1, protocol=2,
                decode_responses=False,
            )
            await client.ping()
            self._redis = client
            self.backend = "redis"
        except Exception as exc:  # noqa: BLE001
            self.backend = "memory"
            self.backend_reason = f"{type(exc).__name__}: {exc}"

    def _sweep(self) -> None:
        """回收超时未完成的上传（只在 memory 后端需要）。"""
        ttl = max(1, int(self.settings.audio_upload_ttl_s))
        now = time.time()
        expired = [key for key, seen in self._seen.items() if now - seen > ttl]
        for key in expired:
            self._chunks.pop(key, None)
            self._seen.pop(key, None)

    def _check_limits(self, upload_id: str, data: bytes) -> None:
        if len(data) > self.settings.audio_max_chunk_bytes:
            raise ValueError(
                f"单个分片 {len(data)} 字节，超过上限 "
                f"{self.settings.audio_max_chunk_bytes} 字节"
            )
        bucket = self._chunks.get(upload_id) or {}
        if len(bucket) >= self.settings.audio_max_chunks:
            raise ValueError(f"分片数量超过上限 {self.settings.audio_max_chunks}")
        total = sum(len(chunk) for chunk in bucket.values()) + len(data)
        if total > self.settings.audio_max_upload_bytes:
            raise ValueError(
                f"单次录音累计 {total} 字节，超过上限 "
                f"{self.settings.audio_max_upload_bytes} 字节"
            )

    async def add_chunk(self, upload_id: str, seq: int, data: bytes) -> int:
        if self._redis:
            key = f"audio:{upload_id}"
            await self._redis.hset(key, str(seq), data)
            await self._redis.expire(key, max(1, int(self.settings.audio_upload_ttl_s)))
            return int(await self._redis.hlen(key))
        self._sweep()
        self._check_limits(upload_id, data)
        bucket = self._chunks.setdefault(upload_id, {})
        bucket[int(seq)] = data
        self._seen[upload_id] = time.time()
        return len(bucket)

    async def chunks(self, upload_id: str) -> list[bytes]:
        if self._redis:
            raw = await self._redis.hgetall(f"audio:{upload_id}")
            return [raw[key] for key in sorted(raw, key=lambda k: int(k))]
        bucket = self._chunks.get(upload_id) or {}
        return [bucket[seq] for seq in sorted(bucket)]

    async def count(self, upload_id: str) -> int:
        if self._redis:
            return int(await self._redis.hlen(f"audio:{upload_id}"))
        return len(self._chunks.get(upload_id) or {})

    async def clear(self, upload_id: str) -> None:
        if self._redis:
            await self._redis.delete(f"audio:{upload_id}")
            return
        self._chunks.pop(upload_id, None)
        self._seen.pop(upload_id, None)

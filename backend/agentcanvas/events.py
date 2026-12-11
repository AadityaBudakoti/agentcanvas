"""Replayable run event log + live fan-out.

Fixes vs v0:
* Sequence numbers are seeded from MAX(seq) in Postgres, so a run resumed after a restart
  no longer collides with its own primary key.
* A slow subscriber is marked `lagged` and re-reads from Postgres instead of being silently
  dropped (v0 tried to push a sentinel into an already-full queue, so the client hung).
* Every payload is redacted here, at the single choke point.
* Persist failures are logged and retried, never lost silently with a dead flusher task.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict

from psycopg.types.json import Jsonb

from .redact import redactor
from .store import Store

log = logging.getLogger("agentcanvas.events")


class Subscriber:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[list[dict]] = asyncio.Queue(maxsize=500)
        self.lagged = False


class EventHub:
    def __init__(self, store: Store):
        self.store = store
        self._subs: dict[str, set[Subscriber]] = defaultdict(set)
        self._seq: dict[str, int] = {}
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def subscribe(self, run_id: str) -> Subscriber:
        s = Subscriber()
        self._subs[run_id].add(s)
        return s

    def unsubscribe(self, run_id: str, s: Subscriber) -> None:
        self._subs[run_id].discard(s)
        if not self._subs[run_id]:
            self._subs.pop(run_id, None)

    async def _next_seq(self, run_id: str) -> int:
        if run_id not in self._seq:
            row = await self.store._one("SELECT coalesce(max(seq), 0) AS s FROM run_events WHERE run_id = %s", run_id)
            self._seq[run_id] = int(row["s"])
        self._seq[run_id] += 1
        return self._seq[run_id]

    async def publish(self, run_id: str, events: list[dict]) -> None:
        if not events:
            return
        async with self._locks[run_id]:
            stamped, rows = [], []
            for ev in events:
                seq = await self._next_seq(run_id)
                full = json.loads(redactor.redact(json.dumps({"seq": seq, **ev}, default=str)))
                stamped.append(full)
                rows.append((run_id, seq, Jsonb(full)))
            for attempt in range(3):
                try:
                    async with self.store.pool.connection() as c:
                        async with c.cursor() as cur:
                            await cur.executemany(
                                "INSERT INTO run_events (run_id, seq, payload) VALUES (%s, %s, %s) "
                                "ON CONFLICT DO NOTHING", rows)
                    break
                except Exception as exc:
                    log.warning("event persist failed (attempt %d): %s", attempt + 1, exc)
                    await asyncio.sleep(0.5 * (attempt + 1))
        for s in list(self._subs.get(run_id, ())):
            try:
                s.queue.put_nowait(stamped)
            except asyncio.QueueFull:
                s.lagged = True
                while not s.queue.empty():
                    s.queue.get_nowait()

    async def replay_after(self, run_id: str, after_seq: int, limit: int = 5000) -> list[dict]:
        rows = await self.store._all(
            "SELECT payload FROM run_events WHERE run_id = %s AND seq > %s ORDER BY seq LIMIT %s",
            run_id, after_seq, limit)
        return [r["payload"] for r in rows]

    def forget(self, run_id: str) -> None:
        self._seq.pop(run_id, None)
        self._locks.pop(run_id, None)


class RunEmitter:
    """Per-run batching writer used by node code (100 ms window)."""

    def __init__(self, hub: EventHub, run_id: str):
        self.hub, self.run_id = hub, run_id
        self._q: asyncio.Queue[dict | None] = asyncio.Queue()
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    def emit(self, ev: dict) -> None:
        self._q.put_nowait(ev)

    async def _loop(self) -> None:
        stop = False
        while not stop:
            first = await self._q.get()
            batch = [] if first is None else [first]
            stop = first is None
            if not stop:
                await asyncio.sleep(0.1)  # batching window
            while not self._q.empty():
                ev = self._q.get_nowait()
                if ev is None:
                    stop = True
                else:
                    batch.append(ev)
            if batch:
                try:
                    await self.hub.publish(self.run_id, batch)
                except Exception as exc:  # keep the loop alive
                    log.error("publish failed for %s: %s", self.run_id, exc)

    async def close(self) -> None:
        """Flush everything (including in-flight batch) then stop."""
        if self._task:
            self._q.put_nowait(None)
            await self._task

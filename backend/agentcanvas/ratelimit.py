"""Per-provider AIMD concurrency + circuit breaker.

Fixes vs v0: outcomes come from typed errors (not substring matches on messages), the
breaker is re-checked every time a waiter wakes up, and it reopens in half-open mode
(concurrency 1) instead of jumping straight back to the old limit.
"""
from __future__ import annotations

import asyncio
import time


class CircuitOpenError(RuntimeError):
    pass


class AIMDController:
    def __init__(self, initial: int = 2, maximum: int = 6, trip_after: int = 5, cooldown: float = 60.0):
        self.limit, self.maximum = initial, maximum
        self.in_flight = 0
        self.trip_after, self.cooldown = trip_after, cooldown
        self.consecutive_congestion = 0
        self.open_until = 0.0
        self._cond = asyncio.Condition()

    def stats(self) -> dict:
        return {"in_flight": self.in_flight, "limit": self.limit, "max": self.maximum,
                "circuit_open_for_sec": max(0, round(self.open_until - time.time()))}

    async def acquire(self) -> None:
        async with self._cond:
            while True:
                now = time.time()
                if now < self.open_until:
                    raise CircuitOpenError(f"Provider circuit open for {int(self.open_until - now)}s more.")
                if self.in_flight < self.limit:
                    self.in_flight += 1
                    return
                await self._cond.wait()

    async def release(self, outcome: str) -> None:
        """outcome: 'success' | 'congestion' | 'neutral'."""
        async with self._cond:
            self.in_flight = max(0, self.in_flight - 1)
            if outcome == "success":
                self.consecutive_congestion = 0
                self.limit = min(self.limit + 1, self.maximum)
            elif outcome == "congestion":
                self.consecutive_congestion += 1
                self.limit = max(1, self.limit // 2)
                if self.consecutive_congestion >= self.trip_after:
                    self.open_until = time.time() + self.cooldown
                    self.limit = 1  # half-open probe when the breaker closes
                    self.consecutive_congestion = 0
            self._cond.notify_all()


class RatePool:
    DEFAULTS = {"ollama": (1, 2), "anthropic": (2, 6), "gemini": (2, 6)}

    def __init__(self) -> None:
        self._c: dict[str, AIMDController] = {}

    def get(self, provider_id: str, kind: str) -> AIMDController:
        if provider_id not in self._c:
            init, mx = self.DEFAULTS.get(kind, (1, 4))
            self._c[provider_id] = AIMDController(init, mx)
        return self._c[provider_id]

    def stats(self) -> dict:
        return {k: v.stats() for k, v in self._c.items()}

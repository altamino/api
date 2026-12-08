"""Bounded per-worker performance aggregates. No paths, identities or payloads."""

import asyncio, collections, json, os, time, uuid
from helpers.database.redis import get


class Probe:
    def __init__(self, service):
        self.service = service
        self.key = f"perf:runtime:{service}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self.requests = collections.deque(maxlen=2048)
        self.lag = collections.deque(maxlen=240)
        self.count = 0
        self.task = None

    def observe(self, milliseconds):
        self.count += 1
        self.requests.append((time.monotonic(), milliseconds))

    @staticmethod
    def quantiles(values):
        values = sorted(values)
        if not values:
            return {"n": 0}

        def q(p):
            return round(values[min(len(values) - 1, int((len(values) - 1) * p))], 3)

        return {"n": len(values), "p50": q(0.5), "p95": q(0.95), "p99": q(0.99)}

    def snapshot(self):
        cutoff = time.monotonic() - 60
        while self.requests and self.requests[0][0] < cutoff:
            self.requests.popleft()
        return {
            "service": self.service,
            "pid": os.getpid(),
            "at": time.time(),
            "total_operations": self.count,
            "request_ms_60s": self.quantiles([v for _, v in self.requests]),
            "loop_lag_ms_60s": self.quantiles(list(self.lag)),
        }

    async def run(self):
        next_flush = time.monotonic()
        while True:
            start = time.monotonic()
            await asyncio.sleep(0.25)
            now = time.monotonic()
            self.lag.append(max(0, (now - start - 0.25) * 1000))
            if now < next_flush:
                continue
            next_flush = now + 5
            try:
                async with get().pipeline(transaction=False) as pipe:
                    pipe.set(self.key, json.dumps(self.snapshot()), ex=30)
                    pipe.sadd("perf:runtime:workers", self.key)
                    await pipe.execute()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Observability must never interfere with delivery or user requests.
                pass

    def start(self):
        self.task = asyncio.create_task(self.run())

    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


class RequestTimingMiddleware:
    def __init__(self, app, probe):
        self.app, self.probe = app, probe

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        start = time.monotonic()
        try:
            return await self.app(scope, receive, send)
        finally:
            self.probe.observe((time.monotonic() - start) * 1000)

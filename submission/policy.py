"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. The starter version runs, but it is naive on purpose:
no retry, no circuit breaker, no per-tenant limit, no load shedding. Measure
it first (`make baseline`, `make chaos`), then improve one hook at a time and
measure again. Keep every change you can justify with a number.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; justify each value in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",  # fallback model when primary fails/opens
    "max_attempts": 3,               # total tries per model (1 = no retry)
    "request_timeout_s": 10.0,       # per provider call
    "max_inflight": 10,              # gateway concurrency cap (C)
    "tenant_rate_per_s": 10.0,       # token-bucket refill per tenant, requests/s (C)
    "tenant_burst": 15,              # token-bucket capacity per tenant (C)
    "breaker_failure_threshold": 4,  # consecutive failures that open the breaker (B)
    "breaker_reset_s": 3.0,          # how long the breaker stays open (B)
}


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    Exponential backoff with full jitter, honouring retry-after up to a cap
    so retries do not blow the 800 ms TTFT SLO on their own.
    """
    base_s = 0.05
    cap_s = 0.25
    exp_s = min(cap_s, base_s * (2 ** max(0, attempt - 1)))
    jittered = rng.uniform(0.0, exp_s)
    if retry_after_s is not None and retry_after_s > 0:
        return min(retry_after_s, cap_s)
    return jittered


def is_retryable(status: int) -> bool:
    """Retry only transient server/rate-limit/timeout errors."""
    return status in (408, 429, 500, 502, 503, 504)


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """Thread-safe circuit breaker: closed -> open -> half-open -> closed/open."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self._failures = 0
        self._opened_at = 0.0
        self._probe_in_flight = False
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if now() - self._opened_at >= self.reset_s:
                    self.state = "half-open"
                    self._probe_in_flight = True
                    return True
                return False
            # half-open: allow only one probe at a time
            if not self._probe_in_flight:
                self._probe_in_flight = True
                return True
            return False

    def record(self, success: bool) -> None:
        with self._lock:
            if success:
                self._failures = 0
                self.state = "closed"
                self._probe_in_flight = False
            else:
                if self.state == "half-open":
                    self.state = "open"
                    self._opened_at = now()
                    self._probe_in_flight = False
                else:
                    self._failures += 1
                    if self._failures >= self.failure_threshold:
                        self.state = "open"
                        self._opened_at = now()


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Thread-safe requests-per-second limit for one tenant."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = float(rate_per_s)
        self.burst = int(burst)
        self.lock = threading.Lock()
        self._tokens = float(burst)
        self._last = now()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            elapsed = max(0.0, t - self._last)
            self._tokens = min(float(self.burst), self._tokens + elapsed * self.rate_per_s)
            self._last = t
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return True
            return False


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Fail fast (503) when concurrency or recent p95 TTFT threatens the SLO."""
    if inflight >= CONFIG["max_inflight"]:
        return True
    if recent_p95_ttft_ms is not None and recent_p95_ttft_ms > 650.0 and inflight >= 6:
        return True
    return False


def now() -> float:
    return time.monotonic()

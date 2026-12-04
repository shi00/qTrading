import asyncio
import logging
import threading
import time

logger = logging.getLogger(__name__)


class TokenBucket:
    """
    A thread-safe Token Bucket rate limiter with adaptive rate control.

    When the server signals rate-limiting (429), call reduce_rate() to slow down.
    After consecutive successes, the rate gradually recovers toward original_rate.

    Important constraints:
    - Single-event-loop assumption: a TokenBucket instance must only be used from
      ONE asyncio event loop throughout its lifetime. Sharing the same instance
      across different loops (e.g. after loop restart) may cause state
      inconsistency because ``consume_async`` relies on ``asyncio.sleep`` whose
      scheduling behavior is loop-local. For per-loop isolation, create a
      separate TokenBucket per loop via ``get_loop_local(key, factory)``.
    - ``consume()`` must NOT be called from an async context; use
      ``consume_async()`` instead. A ``RuntimeError`` is raised if ``consume()``
      detects an active event loop.

    Attributes:
        rate (float): Current rate (tokens/sec). Adjusted adaptively.
        original_rate (float): The initial configured rate (tokens/sec).
        capacity (float): Maximum tokens the bucket can hold.
        min_rate (float): Floor rate to prevent over-reduction. Always satisfies
            ``0 < min_rate <= rate`` so that ``reduce_rate()`` never speeds up.
    """

    _RECOVERY_STEP = 0.1
    _RECOVERY_INTERVAL = 30.0

    def __init__(self, start_tokens, capacity, rate, min_rate=None):
        self.capacity = float(capacity)
        self.rate = float(rate)

        if self.capacity <= 0:
            self.capacity = 1.0
        if self.rate <= 0:
            self.rate = 1.0

        # D01-04：original_rate 必须与纠正后的初始 rate 一致（rate<=0 时同步为 1.0）
        self.original_rate = self.rate

        # D01-04：恒有 0 < min_rate <= rate，避免低速率桶降速时反向升速
        if min_rate is not None and float(min_rate) > 0:
            self.min_rate = min(self.rate, float(min_rate))
        else:
            self.min_rate = min(self.rate, max(0.05, self.rate * 0.1))

        # tokens 上限归一化：起始余额不得超过容量，维持不变式 0 <= tokens <= capacity
        # （E5 属性测试发现：start_tokens > capacity 时构造后余额越界）
        self.tokens = min(float(start_tokens), self.capacity)

        self.last_update = time.monotonic()
        self.lock = threading.Lock()

        self._consecutive_successes = 0
        self._last_recovery_time = time.monotonic()

    def _consume_reserve(self, tokens):
        """原子预留：令牌足够则扣减并返回 0，不足则不扣减并返回需等待的秒数。

        D1-5 修复：原实现令牌不足时仍 ``self.tokens -= tokens`` 使余额转负，
        高并发瞬间可透支多个令牌击穿 Tushare 硬限流。现改为"要么全额成功要么失败"，
        不足时不动余额（任意时刻 ``self.tokens >= 0``），调用方须 sleep 后再次调用以真正扣减。
        """
        if tokens > self.capacity:
            raise ValueError(f"Requested tokens ({tokens}) exceed bucket capacity ({self.capacity})")

        with self.lock:
            now = time.monotonic()
            elapsed = max(0, now - self.last_update)
            self.last_update = now

            new_tokens = self.tokens + elapsed * self.rate
            self.tokens = min(self.capacity, new_tokens)

            if self.tokens < tokens:
                # 不足则返回等待时长，不扣减（余额永不为负）
                return (tokens - self.tokens) / self.rate

            self.tokens -= tokens
            return 0.0

    def consume(self, tokens=1):
        """
        Consume tokens from the bucket. Blocks thread if insufficient tokens.
        Raises RuntimeError if called from async context (use consume_async instead).
        """
        try:
            loop = asyncio.get_running_loop()
            if loop is not None:
                raise RuntimeError(
                    "TokenBucket.consume() called from async context. "
                    "Use consume_async() instead to avoid blocking the event loop."
                )
        except RuntimeError as exc:
            if "TokenBucket.consume()" in str(exc):
                raise
            pass

        wait_time = self._consume_reserve(tokens)
        while wait_time > 0:
            time.sleep(wait_time)
            wait_time = self._consume_reserve(tokens)

    async def consume_async(self, tokens=1):
        """
        Consume tokens from the bucket. Suspends coroutine if insufficient tokens.
        ST-04: Non-blocking equivalent of consume.
        """
        wait_time = self._consume_reserve(tokens)
        while wait_time > 0:
            await asyncio.sleep(wait_time)
            wait_time = self._consume_reserve(tokens)

    def reduce_rate(self, factor=0.5):
        """
        Reduce the current rate by the given factor (adaptive backoff).
        Called when the server signals rate-limiting (429 / 频次超限).

        Args:
            factor: Multiplier to reduce rate by. 0.5 = halve the rate.
                Non-positive values are ignored (no state change).
        """
        if factor <= 0:
            return
        with self.lock:
            old_rate = self.rate
            # D01-04：min(old_rate, ...) 保证严格单调不增（factor>1 时也不升速）
            self.rate = min(old_rate, max(self.min_rate, old_rate * factor))
            self._consecutive_successes = 0
            if old_rate != self.rate:
                logger.info(
                    "[RateLimiter] Rate reduced: %.2f -> %.2f req/s (%.0f/min, was %.0f/min)",
                    old_rate,
                    self.rate,
                    self.rate * 60,
                    old_rate * 60,
                )

    def on_success(self):
        """
        Called after a successful API response.
        Tracks consecutive successes and gradually recovers rate.
        """
        with self.lock:
            self._consecutive_successes += 1
            now = time.monotonic()

            if (
                self.rate < self.original_rate
                and self._consecutive_successes >= 10
                and (now - self._last_recovery_time) >= self._RECOVERY_INTERVAL
            ):
                old_rate = self.rate
                self.rate = min(self.original_rate, self.rate + self._RECOVERY_STEP * self.original_rate)
                self._last_recovery_time = now
                self._consecutive_successes = 0
                if old_rate != self.rate:
                    logger.debug(
                        "[RateLimiter] Rate recovered: %.2f -> %.2f req/s (%.0f/min)",
                        old_rate,
                        self.rate,
                        self.rate * 60,
                    )

    @property
    def current_rate_per_min(self) -> float:
        with self.lock:
            return self.rate * 60

    @property
    def original_rate_per_min(self) -> float:
        return self.original_rate * 60

    def reconfigure(self, rate=None, capacity=None):
        """
        Safely update rate/capacity at runtime (e.g. when user changes config).
        Resets adaptive state so the new rate takes effect immediately.
        """
        with self.lock:
            if rate is not None:
                new_rate = float(rate)
                if new_rate <= 0:
                    new_rate = 1.0
                self.rate = new_rate
                self.original_rate = new_rate
                # D01-04：保持 0 < min_rate <= new_rate
                self.min_rate = min(new_rate, max(0.05, new_rate * 0.1))
            if capacity is not None:
                new_cap = float(capacity)
                if new_cap <= 0:
                    new_cap = 1.0
                self.capacity = new_cap
                self.tokens = min(self.tokens, new_cap)
            self._consecutive_successes = 0
            self._last_recovery_time = time.monotonic()

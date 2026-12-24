"""按源熔断器单测（N1-4）。

覆盖：closed → open（达阈值）→ 冷却窗口快速失败 → half_open 探活 → 成功闭合 / 失败重开路，
参数校验、状态属性，以及 D07-04 的「冷却计时只依赖单调时钟（挂钟校时不影响）」。
"""

import datetime

import pytest

from data.external.news_sources.circuit_breaker import (
    DEFAULT_COOLDOWN_SECONDS,
    DEFAULT_FAILURE_THRESHOLD,
    CircuitBreaker,
)

pytestmark = [pytest.mark.unit, pytest.mark.no_auto_mock]


class _FakeMonotonicClock:
    """可推进的单调时钟替身（秒），替代真实 sleep 熬冷却窗口。"""

    def __init__(self, start: float = 1000.0) -> None:
        self._now = start

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds


def _breaker(
    clock: _FakeMonotonicClock,
    *,
    threshold: int = DEFAULT_FAILURE_THRESHOLD,
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
) -> CircuitBreaker:
    return CircuitBreaker("test_source", threshold=threshold, cooldown_seconds=cooldown_seconds, clock=clock)


def test_starts_closed_and_allows_request():
    breaker = _breaker(_FakeMonotonicClock())
    assert breaker.state() == "closed"
    assert breaker.is_open is False
    assert breaker.allow_request() is True


def test_opens_after_threshold_failures():
    breaker = _breaker(_FakeMonotonicClock(), threshold=3)
    assert breaker.record_failure(RuntimeError("x")) is False
    assert breaker.record_failure(RuntimeError("x")) is False
    assert breaker.record_failure(RuntimeError("x")) is True  # 刚好触发开路
    assert breaker.is_open is True
    assert breaker.consecutive_failures == 3
    assert breaker.state() == "open"


def test_open_state_fast_fails_within_cooldown():
    clock = _FakeMonotonicClock()
    breaker = _breaker(clock, threshold=2, cooldown_seconds=60)
    breaker.record_failure(RuntimeError("x"))
    breaker.record_failure(RuntimeError("x"))
    clock.advance(30)
    assert breaker.state() == "open"
    assert breaker.allow_request() is False


def test_half_open_after_cooldown():
    clock = _FakeMonotonicClock()
    breaker = _breaker(clock, threshold=2, cooldown_seconds=60)
    breaker.record_failure(RuntimeError("x"))
    breaker.record_failure(RuntimeError("x"))
    clock.advance(61)
    assert breaker.state() == "half_open"
    assert breaker.allow_request() is True


def test_success_closes_and_resets_counter():
    clock = _FakeMonotonicClock()
    breaker = _breaker(clock, threshold=2, cooldown_seconds=60)
    breaker.record_failure(RuntimeError("x"))
    breaker.record_failure(RuntimeError("x"))
    clock.advance(61)
    assert breaker.record_success() is True  # 此前处于开路 → 发生闭合恢复
    assert breaker.consecutive_failures == 0
    assert breaker.state() == "closed"
    assert breaker.record_success() is False  # 已闭合状态下成功不构成恢复


def test_half_open_failure_reopens_and_resets_cooldown():
    clock = _FakeMonotonicClock()
    breaker = _breaker(clock, threshold=2, cooldown_seconds=60)
    breaker.record_failure(RuntimeError("x"))
    breaker.record_failure(RuntimeError("x"))
    clock.advance(61)
    assert breaker.state() == "half_open"
    assert breaker.record_failure(RuntimeError("x")) is False  # 已开路，非再次触发
    clock.advance(30)  # 冷却自探活失败时刻重新计时
    assert breaker.state() == "open"
    clock.advance(31)
    assert breaker.state() == "half_open"


def test_cooldown_ignores_wall_clock(monkeypatch):
    """D07-04：冷却窗口只由注入的单调时钟推进，系统挂钟（NTP 校时）不参与判定。

    若实现退回 ``get_now()`` / 挂钟计时，本用例会在「挂钟跳变」后给出 open/half_open 的错误状态。
    """
    clock = _FakeMonotonicClock()
    breaker = _breaker(clock, threshold=2, cooldown_seconds=60)
    breaker.record_failure(RuntimeError("x"))
    breaker.record_failure(RuntimeError("x"))

    # 挂钟向后校时 10 年（真实时间里冷却尚未结束）→ 仍必须判定为 open
    monkeypatch.setattr("utils.time_utils.get_now", lambda: datetime.datetime(2036, 1, 1, tzinfo=datetime.UTC))
    assert breaker.state() == "open"

    # 挂钟向前校时回退到过去（真实时间里冷却尚未结束）→ 仍必须判定为 open
    monkeypatch.setattr("utils.time_utils.get_now", lambda: datetime.datetime(2000, 1, 1, tzinfo=datetime.UTC))
    assert breaker.state() == "open"

    # 只有单调时钟推进 61s 才允许进入半开
    clock.advance(61)
    assert breaker.state() == "half_open"


def test_validation_rejects_invalid_params():
    clock = _FakeMonotonicClock()
    with pytest.raises(ValueError, match="threshold"):
        _breaker(clock, threshold=0)
    with pytest.raises(ValueError, match="cooldown"):
        _breaker(clock, cooldown_seconds=-1)

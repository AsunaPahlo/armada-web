"""Quartermaster restock: auth failure rate limiter."""
from app.services.restock.ratelimit import AuthRateLimiter


def test_rate_limiter_blocks_sixth_failure_within_window():
    t = [0.0]
    rl = AuthRateLimiter(clock=lambda: t[0])
    for _ in range(5):
        assert not rl.blocked('1.2.3.4')
        rl.fail('1.2.3.4')
    assert rl.blocked('1.2.3.4')
    assert not rl.blocked('5.6.7.8')


def test_rate_limiter_forgets_after_window():
    t = [0.0]
    rl = AuthRateLimiter(clock=lambda: t[0])
    for _ in range(5):
        rl.fail('1.2.3.4')
    t[0] = 61.0
    assert not rl.blocked('1.2.3.4')


def test_rate_limiter_window_slides():
    t = [0.0]
    rl = AuthRateLimiter(limit=2, window=10.0, clock=lambda: t[0])
    rl.fail('a')
    t[0] = 6.0
    rl.fail('a')
    assert rl.blocked('a')
    t[0] = 11.0  # first failure expired
    assert not rl.blocked('a')

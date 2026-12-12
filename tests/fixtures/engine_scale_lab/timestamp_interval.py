"""Pure bounded Vulkan queue-timestamp interval judgement.

A modulo tick difference is only a plausible GPU interval when it fits
inside the host window that encloses the GPU work (host time just before
submission through the host observation of fence completion).  Only
durations are compared; uncalibrated CPU and GPU absolute timestamps are
never subtracted from each other.  Identity (run/frame/queue) stays with
the callers, which already own those records.
"""
import math


REASONS = (
    'INVALID_CLOCK',
    'INVALID_TICK',
    'UNAVAILABLE',
    'UNKNOWN_WRAP',
    'IMPLAUSIBLE_INTERVAL',
)


class TimestampIntervalError(ValueError):
    """ValueError carrying a machine-readable ``reason`` from REASONS."""

    def __init__(self, reason, detail=''):
        if reason not in REASONS:
            raise ValueError(f'unknown timestamp interval reason: {reason}')
        self.reason = reason
        super().__init__(f'{reason}: {detail}' if detail else reason)


def _is_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def bounded_interval_ns(*, start_tick, end_tick, valid_bits, period_ns,
                        available=(1, 1), host_upper_bound_ns,
                        tolerance_ns=None, strict_disambiguation=False):
    """Return the modulo interval in ns, or raise TimestampIntervalError.

    ``host_upper_bound_ns`` is the duration of the enclosing host window,
    not an absolute timestamp.  ``None`` (or a non-finite/negative bound)
    means no bound was recorded and the wrap cannot be judged:
    ``UNKNOWN_WRAP``.  With ``strict_disambiguation`` the bound must also
    be shorter than one full wrap period; without it, a bound spanning
    whole wrap periods only checks ``interval <= bound + tolerance`` and
    multi-wrap ambiguity remains a declared limitation of the caller.
    The default tolerance is one timestamp period, covering tick
    truncation.  Ticks at or above ``2**valid_bits`` are masked, matching
    Vulkan's undefined high bits.
    """
    if type(valid_bits) is not int or not 1 <= valid_bits <= 64 \
            or not _is_number(period_ns) or period_ns <= 0:
        raise TimestampIntervalError(
            'INVALID_CLOCK',
            f'valid_bits={valid_bits!r} period_ns={period_ns!r}')
    for tick in (start_tick, end_tick):
        if type(tick) is not int or not 0 <= tick < 1 << 64:
            raise TimestampIntervalError('INVALID_TICK', f'tick={tick!r}')
    if not isinstance(available, (tuple, list)) or len(available) != 2 \
            or any(type(value) is not int or value <= 0 for value in available):
        raise TimestampIntervalError(
            'UNAVAILABLE', f'availability={available!r}')
    if not _is_number(host_upper_bound_ns) or host_upper_bound_ns < 0:
        raise TimestampIntervalError(
            'UNKNOWN_WRAP', f'host_upper_bound_ns={host_upper_bound_ns!r}')
    if tolerance_ns is None:
        tolerance_ns = period_ns
    if not _is_number(tolerance_ns) or tolerance_ns < 0:
        raise TimestampIntervalError(
            'UNKNOWN_WRAP', f'tolerance_ns={tolerance_ns!r}')
    if strict_disambiguation and valid_bits < 64 \
            and host_upper_bound_ns >= (1 << valid_bits) * period_ns:
        raise TimestampIntervalError(
            'UNKNOWN_WRAP',
            'host bound spans a full timestamp wrap period')
    mask = (1 << valid_bits) - 1
    interval_ns = ((end_tick - start_tick) & mask) * period_ns
    if interval_ns > host_upper_bound_ns + tolerance_ns:
        raise TimestampIntervalError(
            'IMPLAUSIBLE_INTERVAL',
            f'interval {interval_ns} ns exceeds enclosing host window '
            f'{host_upper_bound_ns} ns (+{tolerance_ns} ns tolerance)')
    return interval_ns

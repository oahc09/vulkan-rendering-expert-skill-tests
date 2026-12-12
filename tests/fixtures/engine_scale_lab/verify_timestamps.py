"""Check diagnostic timestamp provenance without claiming measurement coverage."""
import math

try:
    from timestamp_interval import bounded_interval_ns
except ImportError:  # loaded by path without the fixture dir on sys.path
    import importlib.util
    from pathlib import Path
    _spec = importlib.util.spec_from_file_location(
        'timestamp_interval', Path(__file__).with_name('timestamp_interval.py'))
    _module = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_module)
    bounded_interval_ns = _module.bounded_interval_ns


INTERVALS = {
    'update': (0, 1),
    'wall_depth_readback': (1, 2),
    'hiz': (3, 4),
    'cull_finalize': (4, 5),
    'draw': (5, 6),
    'readback': (6, 7),
}


def verify(rows, capability, mode_key='mode', host_bounds_ns=None):
    # host_bounds_ns, when given, holds one enclosing host-window duration
    # per timestamp sample (same order); each sub-interval must fit inside
    # it.  Without bounds the legacy diagnostic semantics are unchanged and
    # no measurement coverage is inferred.
    if capability is None:
        return {'status': 'LEGACY_SOURCE_NOT_RECORDED'}
    expected = sum(mode_key in row for row in rows)
    samples = [row for row in rows if 'timestamp_source' in row or 'gpu_timestamps_ms' in row]
    if not capability['timestamps_selected']:
        if samples:
            raise ValueError('timestamps present on a disabled path')
        return {'status': 'TIMESTAMPS_NOT_SELECTED', 'observations': expected}
    bits = capability['timestamp_valid_bits']
    period = capability['timestamp_period_ns']
    if type(bits) is not int or not 1 <= bits <= 64 or type(period) not in (float, int) or not (
            math.isfinite(period) and period > 0):
        raise ValueError('invalid queue timestamp properties')
    if len(samples) != expected or not samples:
        raise ValueError('missing or duplicate diagnostic timestamp sample')
    # A timestamp immediately precedes the mode row for the same diagnostic run.
    pending = False
    for row in rows:
        if 'timestamp_source' in row or 'gpu_timestamps_ms' in row:
            if pending:
                raise ValueError('duplicate timestamp before diagnostic observation')
            pending = True
        elif mode_key in row:
            if not pending:
                raise ValueError('diagnostic observation lacks its timestamp')
            pending = False
    if pending:
        raise ValueError('timestamp lacks its diagnostic observation')

    if host_bounds_ns is not None and len(host_bounds_ns) != len(samples):
        raise ValueError('host bound count does not match timestamp samples')
    mask = (1 << bits) - 1
    for position, row in enumerate(samples):
        source, durations = row.get('timestamp_source'), row.get('gpu_timestamps_ms')
        if type(source) is not dict or type(durations) is not dict or durations.keys() != INTERVALS.keys():
            raise ValueError('missing timestamp source or intervals')
        if (source.get('clock'), source.get('unit'), source.get('availability'), source.get('wrap')) != (
                'vulkan_queue_timestamp', 'ticks', 'all_available_after_fence', 'modulo_only'):
            raise ValueError('timestamp clock, unit, availability or wrap policy mismatch')
        for name in ('queue_family', 'queue_index', 'valid_bits', 'period_ns'):
            key = {'valid_bits': 'timestamp_valid_bits', 'period_ns': 'timestamp_period_ns'}.get(name, name)
            if type(source.get(name)) not in (int, float) or source[name] != capability[key]:
                raise ValueError('timestamp source does not match selected queue')
        ticks = source.get('ticks')
        if type(ticks) is not list or len(ticks) != 8 or any(type(t) is not int or not 0 <= t < 1 << 64 for t in ticks):
            raise ValueError('invalid or missing raw timestamp ticks')
        for name, (start, stop) in INTERVALS.items():
            value = durations[name]
            elapsed = ((ticks[stop] - ticks[start]) & mask) * period / 1e6
            if type(value) not in (float, int) or not math.isclose(value, elapsed, rel_tol=1e-5, abs_tol=1e-12):
                raise ValueError('timestamp duration cannot be reproduced')
            if host_bounds_ns is not None:
                bound = host_bounds_ns[position]
                # Host durations are printed with limited precision, so the
                # tolerance also covers that rounding.
                bounded_interval_ns(
                    start_tick=ticks[start], end_tick=ticks[stop],
                    valid_bits=bits, period_ns=period,
                    host_upper_bound_ns=bound,
                    tolerance_ns=max(period, bound * 1e-4)
                    if type(bound) in (int, float) else None)
    return {'status': 'DIAGNOSTIC_TIMESTAMPS_REPRODUCED', 'observations': expected,
            'timestamp_samples': len(samples), 'measurement_coverage': 'NOT_INFERRED'}

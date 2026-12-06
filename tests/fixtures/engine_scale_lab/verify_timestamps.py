"""Check diagnostic timestamp provenance without claiming measurement coverage."""
import math


INTERVALS = {
    'update': (0, 1),
    'wall_depth_readback': (1, 2),
    'hiz': (3, 4),
    'cull_finalize': (4, 5),
    'draw': (5, 6),
    'readback': (6, 7),
}


def verify(rows, capability, mode_key='mode'):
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

    mask = (1 << bits) - 1
    for row in samples:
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
    return {'status': 'DIAGNOSTIC_TIMESTAMPS_REPRODUCED', 'observations': expected,
            'timestamp_samples': len(samples), 'measurement_coverage': 'NOT_INFERRED'}

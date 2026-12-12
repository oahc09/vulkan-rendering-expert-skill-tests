"""Frame-ring sample retirement and identity regression."""
import runpy
from pathlib import Path
import sys

import pytest


FIXTURE = Path(__file__).parent / 'fixtures/engine_scale_lab'


@pytest.fixture
def inspect_phase():
    sys.path.insert(0, str(FIXTURE))
    try:
        return runpy.run_path(str(FIXTURE / 'run_frame_ring.py'))['inspect_phase']
    finally:
        sys.path.pop(0)


@pytest.mark.parametrize('fault', [None, 'reuse', 'availability'])
def test_slot_retirement_and_timestamp_read(inspect_phase, fault):
    windows = [(0, 10, 32, 34, 36), (10, 20, 49, 50, 51),
               (20, 30, 52, 53, 54), (36, 46, 55, 56, 57)]
    rows = [dict(run_id='run', frame_index=index, slot=index % 3, arm='cpu',
                 start_ns=start, submitted_ns=submit, wait_start_ns=wait,
                 wait_end_ns=complete, query_read_end_ns=retired,
                 mapped_bytes=320, update_ns=3, record_ns=5, submit_ns=2,
                 previous_fence_pending_after_submit=int(index > 0),
                 ticks=[1, 2, 3, 4, 5, 6, 7, 8], available=[1] * 8)
            for index, (start, submit, wait, complete, retired) in enumerate(windows)]
    if fault == 'reuse':
        rows[0]['query_read_end_ns'] = 37
    if fault == 'availability':
        rows[0]['available'][0] = 0
    args = (dict(ring_phase='measurement', first_frame=0, frames=4, start_ns=0, end_ns=60),
            rows, 0, 4, 'measurement', {'instances': 1000, 'updates': 'sparse'},
            {'depth': 3, 'mode': 'cpu'}, 'run',
            {'timestamp_valid_bits': 32, 'timestamp_period_ns': 1})
    if fault:
        with pytest.raises(ValueError, match={'reuse': 'slot reused', 'availability': 'unavailable'}[fault]):
            inspect_phase(*args)
    else:
        result = inspect_phase(*args)
        assert result['previous_fence_pending_observations'] == 3
        assert result['phase_ns_per_frame'] == 15
        assert result['mapped_bytes_total'] == 1280


def phase_rows():
    windows = [(0, 10, 32, 34, 36), (10, 20, 49, 50, 51),
               (20, 30, 52, 53, 54), (36, 46, 55, 56, 57)]
    return [dict(run_id='run', frame_index=index, slot=index % 3, arm='cpu',
                 start_ns=start, submitted_ns=submit, wait_start_ns=wait,
                 wait_end_ns=complete, query_read_end_ns=retired,
                 mapped_bytes=320, update_ns=3, record_ns=5, submit_ns=2,
                 previous_fence_pending_after_submit=int(index > 0),
                 ticks=[1, 2, 3, 4, 5, 6, 7, 8], available=[1] * 8)
            for index, (start, submit, wait, complete, retired) in enumerate(windows)]


def phase_args(rows):
    return (dict(ring_phase='measurement', first_frame=0, frames=4, start_ns=0, end_ns=60),
            rows, 0, 4, 'measurement', {'instances': 1000, 'updates': 'sparse'},
            {'depth': 3, 'mode': 'cpu'}, 'run',
            {'timestamp_valid_bits': 32, 'timestamp_period_ns': 1})


@pytest.mark.parametrize('fault,match', [
    ('impossible_interval', 'IMPLAUSIBLE_INTERVAL'),
    ('cross_run', 'identity'),
    ('cross_frame', 'identity'),
    ('availability_missing', 'unavailable'),
])
def test_frame_ring_rejects_impossible_interval_and_foreign_identity(inspect_phase, fault, match):
    rows = phase_rows()
    if fault == 'impossible_interval':
        # 8 -> 1 at 32 bits inside a 34 ns host window (audit counterexample
        # shape): the modulo span must not enter the GPU summary.
        rows[0]['ticks'] = [8, 2, 3, 4, 5, 6, 7, 1]
    elif fault == 'cross_run':
        rows[1]['run_id'] = 'other-run'
    elif fault == 'cross_frame':
        rows[2]['frame_index'] = 7
    else:
        rows[0]['available'][7] = 0
    with pytest.raises(ValueError, match=match):
        inspect_phase(*phase_args(rows))


def test_frame_ring_legal_wrap_inside_host_window_passes(inspect_phase):
    rows = phase_rows()
    for row in rows:
        row['ticks'] = [250, 251, 252, 253, 254, 255, 0, 5]
    args = list(phase_args(rows))
    args[-1] = {'timestamp_valid_bits': 8, 'timestamp_period_ns': 1}
    result = inspect_phase(*args)
    assert result['gpu_queue_ns']['render_work_span']['p50'] == 11


def test_frame_ring_decision_rejects_wrong_queue_across_arms():
    sys.path.insert(0, str(FIXTURE))
    try:
        decision = runpy.run_path(str(FIXTURE / 'run_frame_ring.py'))['decision']
    finally:
        sys.path.pop(0)
    plan = {'thermal': {'start_pair_max_delta_c': 5, 'per_arm_max_swing_c': 8},
            'improvement_fraction': .03}
    def arm(queue_family):
        return {'status': 'PASS', 'phase_ns_per_frame': 10.0,
                'capability': {'queue_family': queue_family, 'queue_index': 0},
                'temperature_before': {'temperature_c': 50},
                'temperature_after': {'temperature_c': 51}}
    rounds = [{'a': arm(0), 'b': arm(1)} for _ in range(3)]
    with pytest.raises(ValueError, match='capabilities changed'):
        decision(rounds, plan)

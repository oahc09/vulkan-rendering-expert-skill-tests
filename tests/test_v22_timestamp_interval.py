"""Host controls for the bounded GPU timestamp interval judgement (FIX-01)."""
import importlib.util
import math
from pathlib import Path

import pytest


FIXTURE = Path(__file__).parent / 'fixtures/engine_scale_lab'


def load(name):
    spec = importlib.util.spec_from_file_location(name, FIXTURE / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MODEL = load('timestamp_interval')
bounded = MODEL.bounded_interval_ns
Error = MODEL.TimestampIntervalError


def interval(**overrides):
    fields = dict(start_tick=10, end_tick=25, valid_bits=32, period_ns=2,
                  host_upper_bound_ns=1000)
    fields.update(overrides)
    return bounded(**fields)


def reason(**overrides):
    with pytest.raises(Error) as caught:
        interval(**overrides)
    return caught.value.reason


def test_normal_and_legal_wrap_intervals_pass():
    assert interval() == 30
    # Legal wrap: 250 -> 5 at 8 valid bits is an 11-tick interval.
    assert interval(start_tick=250, end_tick=5, valid_bits=8, period_ns=1,
                    host_upper_bound_ns=60) == 11
    # High bits above valid_bits are undefined and masked.
    assert interval(start_tick=(1 << 40) | 250, end_tick=5, valid_bits=8,
                    period_ns=1, host_upper_bound_ns=60) == 11
    assert interval(start_tick=7, end_tick=7) == 0


def test_impossible_interval_counterexample_is_rejected():
    # Audit counterexample: 32-bit ticks 8 -> 1 inside a 60 ns host window
    # is a 4,294,967,289 ns modulo difference, not a performance sample.
    assert reason(start_tick=8, end_tick=1, valid_bits=32, period_ns=1,
                  host_upper_bound_ns=60) == 'IMPLAUSIBLE_INTERVAL'
    assert reason(start_tick=8, end_tick=1, valid_bits=32, period_ns=1,
                  host_upper_bound_ns=60,
                  strict_disambiguation=True) == 'IMPLAUSIBLE_INTERVAL'


def test_tolerance_boundary():
    # Interval == bound + one period (tick truncation) passes; +1 ns more fails.
    assert interval(start_tick=0, end_tick=61, period_ns=1,
                    host_upper_bound_ns=60) == 61
    assert reason(start_tick=0, end_tick=62, period_ns=1,
                  host_upper_bound_ns=60) == 'IMPLAUSIBLE_INTERVAL'
    assert interval(start_tick=0, end_tick=70, period_ns=1,
                    host_upper_bound_ns=60, tolerance_ns=10) == 70


@pytest.mark.parametrize('available', [(0, 1), (1, 0), (0, 0), (-1, 1),
                                       (None, 1), (1,), None, 'yes', (True, 1)])
def test_unavailable_results_are_rejected(available):
    assert reason(available=available) == 'UNAVAILABLE'


@pytest.mark.parametrize('bound', [None, -1, math.nan, math.inf, True, '60'])
def test_missing_or_invalid_bound_is_unknown_wrap(bound):
    assert reason(host_upper_bound_ns=bound) == 'UNKNOWN_WRAP'


def test_strict_disambiguation_rejects_bound_spanning_wrap_period():
    # 8 bits * 1 ns wraps every 256 ns; a 300 ns bound cannot disambiguate.
    assert reason(start_tick=250, end_tick=5, valid_bits=8, period_ns=1,
                  host_upper_bound_ns=300,
                  strict_disambiguation=True) == 'UNKNOWN_WRAP'
    # Non-strict callers keep the declared multi-wrap limitation.
    assert interval(start_tick=250, end_tick=5, valid_bits=8, period_ns=1,
                    host_upper_bound_ns=300) == 11


@pytest.mark.parametrize('bits,period', [(0, 1), (65, 1), (True, 1), (32.0, 1),
                                         (32, 0), (32, -1), (32, math.nan),
                                         (32, math.inf), (32, True)])
def test_invalid_clock_is_rejected(bits, period):
    assert reason(valid_bits=bits, period_ns=period) == 'INVALID_CLOCK'


@pytest.mark.parametrize('tick', [-1, 1 << 64, 1.5, True, None, '7'])
def test_invalid_tick_is_rejected(tick):
    assert reason(start_tick=tick) == 'INVALID_TICK'
    assert reason(end_tick=tick) == 'INVALID_TICK'


def test_verify_timestamps_bounds_are_opt_in():
    verify_model = load('verify_timestamps')
    capability = dict(queue_family=0, queue_index=0, timestamp_valid_bits=32,
                      timestamp_period_ns=1, timestamps_selected=1)
    ticks = [8, 9, 10, 11, 12, 13, 14, 1]
    durations = dict(update=1e-6, wall_depth_readback=1e-6, hiz=1e-6,
                     cull_finalize=1e-6, draw=1e-6, readback=4294967283e-6)
    rows = [{'timestamp_source': dict(
                clock='vulkan_queue_timestamp', unit='ticks',
                availability='all_available_after_fence', wrap='modulo_only',
                queue_family=0, queue_index=0, valid_bits=32, period_ns=1,
                ticks=ticks),
             'gpu_timestamps_ms': durations},
            {'measurement_mode': 'cpu'}]
    # Legacy diagnostic path without bounds keeps its old semantics.
    legacy = verify_model.verify(rows, capability, mode_key='measurement_mode')
    assert legacy['measurement_coverage'] == 'NOT_INFERRED'
    # With the enclosing host bound the impossible sub-interval is rejected.
    with pytest.raises(ValueError, match='IMPLAUSIBLE_INTERVAL') as caught:
        verify_model.verify(rows, capability, mode_key='measurement_mode',
                            host_bounds_ns=[60])
    assert caught.value.reason == 'IMPLAUSIBLE_INTERVAL'
    with pytest.raises(ValueError, match='host bound count'):
        verify_model.verify(rows, capability, mode_key='measurement_mode',
                            host_bounds_ns=[60, 60])

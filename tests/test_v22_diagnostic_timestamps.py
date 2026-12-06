"""Host controls for diagnostic timestamps, independent of a Vulkan device."""
import copy
import importlib.util
from pathlib import Path

import pytest


SPEC = importlib.util.spec_from_file_location(
    'v22_diagnostic_timestamps',
    Path(__file__).parent / 'fixtures/engine_scale_lab/verify_timestamps.py',
)
MODEL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODEL)


def sample():
    capability = dict(queue_family=2, queue_index=0, timestamp_valid_bits=8,
                      timestamp_period_ns=2, timestamps_selected=1)
    rows = [
        {'timestamp_source': dict(clock='vulkan_queue_timestamp', unit='ticks',
                                  availability='all_available_after_fence', wrap='modulo_only',
                                  queue_family=2, queue_index=0, valid_bits=8, period_ns=2,
                                  ticks=[253, 0, 4, 5, 7, 9, 10, 12]),
         'gpu_timestamps_ms': dict(update=6e-6, wall_depth_readback=8e-6, hiz=4e-6,
                                   cull_finalize=4e-6, draw=2e-6, readback=4e-6)},
        {'mode': 'cpu'},
    ]
    return rows, capability


def test_modulo_delta_keeps_diagnostic_scope():
    rows, capability = sample()
    report = MODEL.verify(rows, capability)
    assert report['timestamp_samples'] == 1
    assert report['measurement_coverage'] == 'NOT_INFERRED'
    assert MODEL.verify([{'mode': 'cpu'}], None)['status'] == 'LEGACY_SOURCE_NOT_RECORDED'


@pytest.mark.parametrize('key,bad', [
    ('clock', 'cpu_monotonic'), ('unit', 'ms'), ('availability', 'missing'), ('queue_family', 3),
])
def test_mislabeled_timestamps_are_rejected(key, bad):
    rows, capability = sample()
    rows[0]['timestamp_source'][key] = bad
    with pytest.raises(ValueError):
        MODEL.verify(rows, capability)


def test_equal_counts_cannot_hide_duplicate_and_missing_samples():
    rows, capability = sample()
    rows = [rows[0], copy.deepcopy(rows[0]), rows[1], copy.deepcopy(rows[1])]
    with pytest.raises(ValueError, match='duplicate timestamp'):
        MODEL.verify(rows, capability)

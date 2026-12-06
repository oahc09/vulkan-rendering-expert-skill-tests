"""Host controls for the serialized static measurement report."""
import importlib.util
import json
from pathlib import Path

import pytest


FIXTURE = Path(__file__).parent / 'fixtures/engine_scale_lab'


@pytest.fixture
def model(monkeypatch):
    monkeypatch.syspath_prepend(str(FIXTURE))
    spec = importlib.util.spec_from_file_location('static_measurement', FIXTURE / 'run_static_measurement.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def capture():
    capability = dict(device_uuid='a' * 32, selection='explicit_uuid', timestamps_selected=True,
                      timestamp_valid_bits=8, timestamp_period_ns=1, queue_family=0, queue_index=0)
    source = dict(clock='vulkan_queue_timestamp', unit='ticks', availability='all_available_after_fence',
                  wrap='modulo_only', valid_bits=8, period_ns=1, queue_family=0, queue_index=0,
                  ticks=[254, 255, 0, 1, 2, 3, 4, 5])
    intervals = dict.fromkeys(('update', 'wall_depth_readback', 'hiz', 'cull_finalize', 'draw', 'readback'), 1e-6)
    return [{'capability_snapshot': capability, 'device': 'fixture', 'validation': 0}, {'phase': 'warmup', 'frames': 1},
            {'measurement_mode': 'cpu', 'host_serialized_frame_ms': 33},
            {'phase': 'measurement', 'frames': 1},
            {'timestamp_source': source, 'gpu_timestamps_ms': intervals},
            {'measurement_mode': 'cpu', 'host_serialized_frame_ms': 2},
            {'phase': 'final_readback'},
            {'status': 'PASS', 'scope': 'serialized_static_offscreen_measurement', 'final_image_compare': 'PASS'}]


def write(path, rows):
    path.write_text('\n'.join(map(json.dumps, rows)), encoding='utf-8')


def test_reports_wrap_delta_without_warmup_sample(model, tmp_path):
    log = tmp_path / 'out'
    write(log, capture())
    result = model.inspect_output(log, 'a' * 32, 'cpu', 1)
    assert result['host_serialized_frame_ms'] == {'samples': 1, 'p50': 2, 'p95': 2, 'p99': 2}
    assert result['gpu_queue_interval_ms']['p95'] == 7e-6
    assert result['validation_enabled'] is False


@pytest.mark.parametrize('defect', ['wrong_device', 'missing_frame', 'wrong_arm', 'no_final_image'])
def test_rejects_unusable_capture(model, tmp_path, defect):
    rows = capture()
    if defect == 'wrong_device':
        rows[0]['capability_snapshot']['device_uuid'] = 'b' * 32
    elif defect == 'missing_frame':
        rows.pop(5)
    elif defect == 'wrong_arm':
        rows[5]['measurement_mode'] = 'count'
    else:
        rows.pop()
    log = tmp_path / 'out'
    write(log, rows)
    with pytest.raises(ValueError):
        model.inspect_output(log, 'a' * 32, 'cpu', 1)

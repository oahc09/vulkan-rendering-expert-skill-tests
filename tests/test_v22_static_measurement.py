"""Host controls for the serialized static measurement report."""
import copy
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


def identified_capture():
    old = capture()
    run_id = 'b' * 32
    rows = old[:1] + [
        {'measurement_identity': 'frame-pair-v2', 'run_id': run_id, 'warmup_frames': 1},
        old[1],
    ]
    for frame in range(3):
        if frame == 1:
            rows.append({'phase': 'measurement', 'frames': 2})
        timestamp = copy.deepcopy(old[4])
        measurement = copy.deepcopy(old[5])
        timestamp.update(run_id=run_id, frame_index=frame, sample_kind='gpu_timestamp')
        measurement.update(run_id=run_id, frame_index=frame, sample_kind='host_frame')
        rows.extend((timestamp, measurement))
    return rows + old[-2:]


def test_identified_frames_can_have_equal_timestamp_values(model, tmp_path):
    log = tmp_path / 'out'
    write(log, identified_capture())
    result = model.inspect_output(log, 'a' * 32, 'cpu', 2, run_id='b' * 32, warmup_frames=1)
    assert result['sample_identity']['measured_frames'] == 2
    assert result['gpu_queue_interval_ms']['p95'] == 7e-6


@pytest.mark.parametrize('defect', ['copied_pair', 'foreign_run', 'reordered', 'wrong_kind', 'no_header'])
def test_identified_measurement_rejects_corrupted_sample_identity(model, tmp_path, defect):
    rows = identified_capture()
    if defect == 'copied_pair':
        rows[8:10] = copy.deepcopy(rows[6:8])
    elif defect == 'foreign_run':
        rows[9]['run_id'] = 'c' * 32
    elif defect == 'reordered':
        rows[6:10] = rows[8:10] + rows[6:8]
    elif defect == 'wrong_kind':
        rows[8]['sample_kind'] = 'host_frame'
    else:
        rows.pop(1)
    log = tmp_path / 'out'
    write(log, rows)
    with pytest.raises(ValueError, match='identity'):
        model.inspect_output(log, 'a' * 32, 'cpu', 2, run_id='b' * 32, warmup_frames=1)


def test_static_rejects_gpu_span_longer_than_host_window(model, tmp_path):
    rows = capture()
    capability = rows[0]['capability_snapshot']
    capability.update(timestamp_valid_bits=32)
    source = rows[4]['timestamp_source']
    source.update(valid_bits=32, ticks=[8, 9, 10, 11, 12, 13, 14, 1])
    rows[4]['gpu_timestamps_ms'] = dict(
        update=1e-6, wall_depth_readback=1e-6, hiz=1e-6,
        cull_finalize=1e-6, draw=1e-6, readback=4294967283e-6)
    # Host window is 2 ms; the 4,294,967,289 ns span cannot fit inside it.
    log = tmp_path / 'out'
    write(log, rows)
    with pytest.raises(ValueError, match='IMPLAUSIBLE_INTERVAL'):
        model.inspect_output(log, 'a' * 32, 'cpu', 1)


@pytest.mark.parametrize('defect', [None, 'still_enabled', 'selection_mismatch',
                                    'first_instance_keeps_count'])
def test_single_feature_disable_is_verified(model, tmp_path, defect):
    rows = capture()
    capability = rows[0]['capability_snapshot']
    disabled = ['multiDrawIndirect']
    enabled = dict(firstInstance=1, multiDrawIndirect=0, drawIndirectCount=1)
    if defect == 'still_enabled':
        enabled['multiDrawIndirect'] = 1
    elif defect == 'selection_mismatch':
        disabled = ['drawIndirectCount']
    elif defect == 'first_instance_keeps_count':
        disabled = ['firstInstance']
        enabled = dict(firstInstance=0, multiDrawIndirect=1, drawIndirectCount=1)
    capability.update(disabled_features=disabled, enabled=enabled)
    log = tmp_path / 'out'
    write(log, rows)
    if defect:
        with pytest.raises(ValueError, match='disabled'):
            model.inspect_output(log, 'a' * 32, 'cpu', 1,
                                 disabled_features=tuple(disabled))
    else:
        result = model.inspect_output(log, 'a' * 32, 'cpu', 1,
                                      disabled_features=('multiDrawIndirect',))
        assert result['gpu_queue_interval_ms']['p95'] == 7e-6

"""Host unit tests for Android verifier logic with mock adb output.

All log/PNG/dumpsys fixtures below are SYNTHETIC harness fixtures. Passing
proves parsing and assertion logic only; it is not emulator, physical
device, presentation or display evidence.
"""
import importlib.util
import json
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

LAB = Path(__file__).parent / 'fixtures' / 'android_vulkan_lab'
sys.path.insert(0, str(LAB))


def load(name):
    spec = importlib.util.spec_from_file_location(name, LAB / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


common = load('verify_common')
physical = load('verify_physical_device')

GOOD_LOG = """\
01-01 00:00:01.000  100  100 I V22VulkanLab: surface_created
01-01 00:00:01.100  100  100 I V22VulkanLab: surface_probe generation=3 width=1080 height=2400 present_supported=1 queue_family=0 api_version=4206592 driver_version=123 format=44 present_mode=2 validation_enabled=1 device=Synthetic GPU
01-01 00:00:02.000  100  100 I V22VulkanLab: offscreen_pass generation=3 instances=1000 visible=900 paths=cpu,fixed,count validation_enabled=1 device=Synthetic GPU
01-01 00:00:03.000  100  100 I V22VulkanLab: present_pass generation=3 frames_accepted=12 presents_suboptimal=0 presents_out_of_date=0 submit_fence_waits=10 recreations=0 paths=cpu,fixed,count validation_enabled=1 validation_errors=0 display=NOT_OBSERVED
01-01 00:00:04.000  100  100 I V22VulkanLab: activity_pause invalidated_generation=3
01-01 00:00:04.100  100  100 I V22VulkanLab: session_teardown wait_idle_result=0 order=wait_idle,swapchain,device,surface,instance display=NOT_OBSERVED
01-01 00:00:04.200  100  100 I V22VulkanLab: session_stopped generation=3 frames_accepted=40 submit_fence_waits=38 recreations=1 display=NOT_OBSERVED
01-01 00:00:04.300  100  100 I V22VulkanLab: session_stop_wait generation=3 result=stopped waited_ms=120
"""


def make_png(width, height, rgb):
    def chunk(kind, payload):
        return (struct.pack('>I', len(payload)) + kind + payload
                + struct.pack('>I', zlib.crc32(kind + payload) & 0xFFFFFFFF))
    raw = b''.join(b'\x00' + bytes(rgb) * width for _ in range(height))
    return (b'\x89PNG\r\n\x1a\n'
            + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw))
            + chunk(b'IEND', b''))


@pytest.mark.host_unit
def test_present_stage_assertions_pass_on_synthetic_log():
    summary = common.assert_present_stage(GOOD_LOG, 3, require_validation=True)
    assert summary['frames_accepted'] == 12
    assert summary['width'] == 1080 and summary['height'] == 2400
    assert summary['layers']['display'] == 'NOT_OBSERVED_BY_APP'
    assert common.find_present_generation(GOOD_LOG, after=2) == 3
    assert common.find_present_generation(GOOD_LOG, after=3) is None
    retired = common.assert_session_retired(GOOD_LOG, 3)
    assert retired['retirement'] == 'WAIT_IDLE_THEN_DESTROY_ORDER'


@pytest.mark.host_unit
@pytest.mark.parametrize('mutate', [
    lambda log: log.replace('present_supported=1', 'present_supported=0'),
    lambda log: log.replace('frames_accepted=12', 'frames_accepted=3'),
    lambda log: log.replace('validation_errors=0', 'validation_errors=2'),
    lambda log: log.replace('display=NOT_OBSERVED\n01-01 00:00:04',
                            'display=OBSERVED\n01-01 00:00:04'),
    lambda log: log.replace('offscreen_pass', 'offscreen_skip'),
    lambda log: log + 'x native_fail generation=3 boom\n',
])
def test_present_stage_assertions_reject_bad_logs(mutate):
    with pytest.raises(AssertionError):
        common.assert_present_stage(mutate(GOOD_LOG), 3)


@pytest.mark.host_unit
def test_validation_requirement_is_explicit():
    log = GOOD_LOG.replace('validation_enabled=1', 'validation_enabled=0')
    common.assert_present_stage(log, 3)  # recorded, not required by default
    with pytest.raises(AssertionError, match='validation'):
        common.assert_present_stage(log, 3, require_validation=True)


@pytest.mark.host_unit
def test_session_retirement_rejects_timeout_and_wrong_order():
    with pytest.raises(AssertionError):
        common.assert_session_retired(
            GOOD_LOG.replace('result=stopped', 'result=timeout'), 3)
    with pytest.raises(AssertionError):
        common.assert_session_retired(
            GOOD_LOG.replace('order=wait_idle,swapchain,device,surface,instance',
                             'order=surface,device'), 3)


@pytest.mark.host_unit
def test_marker_pixel_check_on_synthetic_png():
    assert common.marker_pixel_fraction(make_png(8, 8, (255, 0, 255))) == 1.0
    assert common.marker_pixel_fraction(make_png(8, 8, (0, 0, 0))) == 0.0
    assert common.assert_marker_pixels(make_png(8, 8, (250, 10, 250))) > 0.9
    with pytest.raises(AssertionError, match='marker pixel'):
        common.assert_marker_pixels(make_png(8, 8, (0, 0, 0)))
    with pytest.raises(ValueError):
        common.marker_pixel_fraction(b'not a png')


@pytest.mark.host_unit
def test_adb_wrapper_records_artifacts_and_budget(tmp_path):
    calls = []

    def fake_runner(command, capture_output, timeout):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, b'hello\n', b'')

    adb = common.Adb('serial-1', tmp_path, runner=fake_runner)
    assert adb('shell', 'getprop', 'ro.product.model', name='model.txt') == 'hello\n'
    assert (tmp_path / 'model.txt').read_bytes() == b'hello\n'
    assert (tmp_path / 'model.txt.exit').read_text() == '0\n'
    apk = tmp_path / 'app.apk'
    apk.write_bytes(b'x' * 1024)
    adb.install(apk)
    assert adb.pushed_bytes == 1024
    adb.pushed_bytes = common.USB_TRANSFER_BUDGET_BYTES
    with pytest.raises(RuntimeError, match='USB transfer budget'):
        adb.install(apk)


@pytest.mark.host_unit
def test_physical_parsers_on_synthetic_output():
    assert physical.parse_vulkan_features(
        'feature:android.hardware.vulkan.version=4206592\n'
        'feature:android.hardware.vulkan.level=1\n'
        'feature:android.hardware.camera\n') == {
        'android.hardware.vulkan.version': 4206592,
        'android.hardware.vulkan.level': 1}
    battery = physical.parse_battery('  level: 87\n  scale: 100\n'
                                     '  temperature: 315\n  voltage: 4200\n')
    assert battery['level'] == 87 and battery['temperature_celsius'] == 31.5
    thermal = physical.parse_thermal(
        'Thermal Status: 1\n'
        'Temperature{mValue=41.5, mType=3, mName=skin, mStatus=1}\n')
    assert thermal == {'thermal_status': 1, 'sensors_celsius': {'skin': 41.5}}
    assert physical.parse_cpu_frequencies('1800000\n2400000\ngarbage\n') == [
        1800000, 2400000, None]
    framestats = physical.parse_gfxinfo_framestats(
        'Flags,SyncStart,FrameCompleted\n'
        '0,1000000,17000000\n0,2000000,19000000\n')
    assert framestats['frames'] == 2
    assert framestats['duration_ms_median'] == 16.5
    assert physical.parse_gfxinfo_framestats('no data')['frames'] == 0


@pytest.mark.host_unit
def test_feature_states_and_comparison_honesty():
    summary = common.assert_present_stage(GOOD_LOG, 3)
    states = physical.feature_states(summary)
    assert states['gpu_draw_indirect_count']['executed'] is True
    assert states['tile_input_attachment']['executed'] is False
    comparisons = physical.performance_comparisons(None)
    assert [c['status'] for c in comparisons] == ['NOT_WIRED', 'NOT_WIRED', 'NOT_RUN']
    measured = physical.performance_comparisons({'seconds': 60})
    assert measured[2]['status'] == 'MEASURED'
    assert measured[0]['status'] == 'NOT_WIRED'  # sustain does not wire A/B


@pytest.mark.host_unit
def test_blocked_environment_receipt(tmp_path):
    out = tmp_path / 'run'
    assert physical.blocked_receipt(out, 'no device (synthetic test)', 'serial-x') == 2
    report = json.loads((out / 'receipt.json').read_text())
    assert report['status'] == 'BLOCKED_ENVIRONMENT'
    assert report['physical_device'] == 'NOT_RUN'
    assert report['usb_transfer_budget_bytes'] == 250 * 1024 * 1024

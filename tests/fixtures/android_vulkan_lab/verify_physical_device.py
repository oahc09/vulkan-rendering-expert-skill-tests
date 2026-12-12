"""Verify the lab on one authorized physical Android Vulkan device.

Collects device identity (model/SoC/GPU/driver/Vulkan), feature
support/enabled/executed state from native logs, the four presentation
evidence layers, foreground/background and surface-recreation behavior,
and optional sustained-run thermal/frequency/battery samples. Raw logs,
screenshots and performance artifacts are archived under --out with a
SHA-256 receipt. USB transfer is budgeted at 250 MB total.

Honesty rules:
- No adb / no authorized device -> receipt status BLOCKED_ENVIRONMENT,
  exit 2. Nothing is simulated.
- An emulator target is rejected unless --allow-emulator-harness is given,
  in which case the receipt is downgraded to harness-only and
  physical_device stays NOT_RUN.
- GPU-driven A/B timing and tile-attachment comparison are not wired into
  the Android carrier yet; those comparisons report NOT_WIRED instead of
  invented numbers. The offscreen diagnostic verifies cpu/fixed/count
  content correctness on device, which is recorded as executed paths.
- Display evidence is the host screenshot marker check only; the app logs
  display=NOT_OBSERVED.

Current authoring-host status: BLOCKED_ENVIRONMENT (no adb, no device).
Host unit tests use mock adb output (tests/test_v22_android_verify.py).
"""
import argparse
import json
import re
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_common import (  # noqa: E402
    ACTIVITY, PACKAGE, USB_TRANSFER_BUDGET_BYTES, Adb, assert_marker_pixels,
    assert_present_stage, assert_session_retired, find_present_generation,
    parse_events, sha256_file, write_receipt)

OBSERVE_TIMEOUT_SECONDS = 30

IDENTITY_PROPS = {
    'model': 'ro.product.model',
    'manufacturer': 'ro.product.manufacturer',
    'board_platform': 'ro.board.platform',
    'soc_model': 'ro.soc.model',
    'soc_manufacturer': 'ro.soc.manufacturer',
    'fingerprint': 'ro.build.fingerprint',
    'abilist': 'ro.product.cpu.abilist',
    'sdk': 'ro.build.version.sdk',
    'release': 'ro.build.version.release',
}


# ---------------------------------------------------------------------------
# Pure parsers (mock-tested on host; synthetic fixtures are labeled as such).

def parse_getprop(text):
    return text.strip() or None


def parse_vulkan_features(text):
    """pm list features lines -> {feature: version or True} for vulkan.*"""
    features = {}
    for line in text.splitlines():
        match = re.match(r'feature:(android\.hardware\.vulkan\.\w+)(?:=(\d+))?', line.strip())
        if match:
            features[match.group(1)] = int(match.group(2)) if match.group(2) else True
    return features


def parse_battery(text):
    """dumpsys battery -> selected numeric fields (missing -> None)."""
    fields = {}
    for key in ('level', 'scale', 'temperature', 'voltage', 'status', 'health'):
        match = re.search(rf'^\s*{key}:\s*(-?\d+)', text, re.M)
        fields[key] = int(match.group(1)) if match else None
    if fields['temperature'] is not None:
        fields['temperature_celsius'] = fields['temperature'] / 10.0
    return fields


def parse_thermal(text):
    """dumpsys thermalservice -> thermal status + sensor temperatures."""
    status = re.search(r'Thermal Status:\s*(\d+)', text)
    sensors = {}
    for value, name in re.findall(
            r'Temperature\{mValue=([\d.]+),\s*mType=\d+,\s*mName=([^,}]+)', text):
        sensors[name.strip()] = float(value)
    # Older format: "skin: 36.5" style lines under a temperatures header.
    if not sensors:
        for name, value in re.findall(r'^\s*([\w .-]+):\s*([\d.]+)\s*$', text, re.M):
            if 'temp' in name.lower() or 'skin' in name.lower():
                sensors[name.strip()] = float(value)
    return {'thermal_status': int(status.group(1)) if status else None,
            'sensors_celsius': sensors or None}


def parse_cpu_frequencies(text):
    """One scaling_cur_freq value (kHz) per line -> list of ints/None."""
    values = []
    for line in text.splitlines():
        line = line.strip()
        values.append(int(line) if line.isdecimal() else None)
    return values


def parse_gfxinfo_framestats(text):
    """dumpsys gfxinfo <pkg> framestats -> frame count and duration stats.

    Frame duration uses FrameCompleted - SyncStart when both columns exist.
    Returns NOT_AVAILABLE fields (None) instead of guessing on format drift.
    """
    lines = [line for line in text.splitlines() if ',' in line]
    header_index = next((i for i, line in enumerate(lines)
                         if line.startswith('Flags,')), None)
    if header_index is None:
        return {'frames': 0, 'duration_ms_median': None, 'duration_ms_p95': None}
    header = lines[header_index].split(',')
    try:
        sync = header.index('SyncStart')
        completed = header.index('FrameCompleted')
    except ValueError:
        return {'frames': 0, 'duration_ms_median': None, 'duration_ms_p95': None}
    durations = []
    for line in lines[header_index + 1:]:
        parts = line.split(',')
        if len(parts) <= max(sync, completed):
            continue
        try:
            start, end = int(parts[sync]), int(parts[completed])
        except ValueError:
            continue
        if end > start > 0:
            durations.append((end - start) / 1e6)
    if not durations:
        return {'frames': 0, 'duration_ms_median': None, 'duration_ms_p95': None}
    durations.sort()
    p95 = durations[min(len(durations) - 1, int(0.95 * len(durations)))]
    return {'frames': len(durations),
            'duration_ms_median': statistics.median(durations),
            'duration_ms_p95': p95}


def feature_states(summary):
    """Supported/enabled/executed tri-state from a present-stage summary.

    Unknown stays NOT_OBSERVED; executed paths come from the offscreen
    diagnostic's paths= field (content-verified on device).
    """
    paths = (summary.get('paths') or '').split(',') if summary else []
    return {
        'present': {'supported': True, 'enabled': True, 'executed': True},
        'vk_khr_swapchain': {'supported': True, 'enabled': True, 'executed': True},
        'gpu_fixed_slot': {'supported': 'fixed' in paths, 'enabled': 'fixed' in paths,
                           'executed': 'fixed' in paths},
        'gpu_draw_indirect_count': {
            'supported': 'count' in paths if paths else 'NOT_OBSERVED',
            'enabled': 'count' in paths,
            'executed': 'count' in paths},
        'validation_layer': {
            'supported': 'NOT_OBSERVED',
            'enabled': summary.get('validation_enabled') == '1' if summary else 'NOT_OBSERVED',
            'executed': summary.get('validation_enabled') == '1' if summary else 'NOT_OBSERVED'},
        'tile_input_attachment': {'supported': 'NOT_OBSERVED',
                                  'enabled': False, 'executed': False},
    }


def performance_comparisons(sustain):
    """Three independent comparison slots; unwired ones say so explicitly."""
    return [
        {'id': 'gpu_driven_bounded_ab', 'status': 'NOT_WIRED',
         'reason': 'Android carrier runs cpu/fixed/count content correctness '
                   'only; no per-path timing harness on device yet. Desktop '
                   'engine_scale_lab conclusions do not transfer.'},
        {'id': 'tile_attachment_sampled_vs_input', 'status': 'NOT_WIRED',
         'reason': 'tile_attachment_lab is a desktop fixture; no Android '
                   'carrier or off-chip traffic counters wired yet.'},
        {'id': 'present_pacing_sustained',
         'status': 'MEASURED' if sustain else 'NOT_RUN',
         'reason': None if sustain else 'rerun with --sustain-seconds > 0',
         'data': sustain},
    ]


def blocked_receipt(out, reason, serial=None):
    out.mkdir(parents=True, exist_ok=True)
    report = {'scope': 'ANDROID_PHYSICAL_DEVICE', 'status': 'BLOCKED_ENVIRONMENT',
              'reason': reason, 'serial': serial, 'physical_device': 'NOT_RUN',
              'usb_transfer_budget_bytes': USB_TRANSFER_BUDGET_BYTES,
              'comparisons': performance_comparisons(None)}
    write_receipt(out, report)
    print(json.dumps(report, ensure_ascii=False))
    return 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--serial', required=True)
    parser.add_argument('--apk', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--present-frames', type=int, default=0,
                        help='bounded present count per session (0 = until stopped)')
    parser.add_argument('--sustain-seconds', type=int, default=0,
                        help='sustained present run with thermal/frequency sampling')
    parser.add_argument('--sample-interval-seconds', type=int, default=10)
    parser.add_argument('--require-validation', action='store_true')
    parser.add_argument('--skip-rotation', action='store_true')
    parser.add_argument('--allow-emulator-harness', action='store_true',
                        help='harness debugging only; receipt is not physical evidence')
    args = parser.parse_args(argv)

    if shutil.which('adb') is None:
        return blocked_receipt(args.out, 'adb not found on host', args.serial)
    devices = subprocess.run(['adb', 'devices'], capture_output=True,
                             text=True, timeout=25).stdout
    states = dict(line.split('\t') for line in devices.splitlines()[1:]
                  if '\t' in line)
    if states.get(args.serial) != 'device':
        return blocked_receipt(
            args.out,
            f'device {args.serial} not in authorized "device" state '
            f'(seen: {states.get(args.serial, "absent")})', args.serial)

    apk = args.apk.resolve(strict=True)
    if apk.stat().st_size > USB_TRANSFER_BUDGET_BYTES:
        return blocked_receipt(args.out, 'APK alone exceeds 250 MB USB budget',
                               args.serial)
    for sub in ('identity', 'logs', 'screenshots', 'traces', 'performance'):
        (args.out / sub).mkdir(parents=True, exist_ok=True)
    (args.out / 'traces' / 'README.txt').write_text(
        'NOT_CAPTURED: no Perfetto config supplied to this verifier; '
        'logcat and gfxinfo framestats are archived instead.\n', encoding='utf-8')
    adb = Adb(args.serial, args.out)
    is_emulator = adb('shell', 'getprop', 'ro.kernel.qemu').strip() == '1'
    if is_emulator and not args.allow_emulator_harness:
        return blocked_receipt(
            args.out, 'target is an emulator; use verify_emulator.py', args.serial)

    report = {'scope': 'ANDROID_PHYSICAL_DEVICE' if not is_emulator
              else 'ANDROID_EMULATOR_HARNESS_ONLY',
              'serial': args.serial, 'apk_sha256': sha256_file(apk),
              'physical_device': 'NOT_RUN' if is_emulator else 'RUNNING',
              'usb_transfer_budget_bytes': USB_TRANSFER_BUDGET_BYTES,
              'identity': {}, 'stages': []}
    pid = None
    started = 0
    rotation = None
    rotated = False

    def observe(label, predicate):
        timeout = time.monotonic() + OBSERVE_TIMEOUT_SECONDS
        while time.monotonic() < timeout:
            output = adb('logcat', '-d', '-v', 'epoch', '--pid', pid,
                         '-s', 'V22VulkanLab', 'AndroidRuntime')
            logs = '\n'.join(line for line in output.splitlines()
                             if (m := re.match(r'\s*(\d+)\.\d+', line))
                             and int(m.group(1)) >= started)
            if 'FATAL EXCEPTION' in logs:
                raise RuntimeError(f'Android failure during {label}')
            result = predicate(logs)
            if result:
                (args.out / 'logs' / (label + '.log')).write_text(
                    logs + '\n', encoding='utf-8')
                return result, logs
            time.sleep(.5)
        raise RuntimeError(f'Timed out awaiting {label}')

    def completed(label, after=0, require_recreation=False):
        generation, logs = observe(
            label, lambda log: find_present_generation(log, after, require_recreation))
        summary = assert_present_stage(logs, generation,
                                       require_validation=args.require_validation)
        png = adb('exec-out', 'screencap', '-p', name=f'screenshots/{label}.png')
        summary['marker_pixel_fraction'] = assert_marker_pixels(png)
        summary['stage'] = label
        summary['layers']['display'] = 'SCREENSHOT_MARKER_PIXELS'
        report['stages'].append(summary)
        return generation, summary

    def start_activity(name):
        command = ['shell', 'am', 'start', '-W', '-n', ACTIVITY]
        if args.present_frames > 0:
            command += ['--ei', 'present_frames', str(args.present_frames)]
        adb(*command, name=name)

    try:
        for key, prop in IDENTITY_PROPS.items():
            report['identity'][key] = parse_getprop(
                adb('shell', 'getprop', prop, name=f'identity/{key}.txt'))
        report['identity']['vulkan_features'] = parse_vulkan_features(
            adb('shell', 'pm', 'list', 'features', name='identity/features.txt'))
        adb('shell', 'dumpsys', 'gpu', name='identity/dumpsys-gpu.txt', check=False)
        adb.install(apk)
        adb('shell', 'am', 'force-stop', PACKAGE, name='logs/cold-stop.txt')
        started = int(adb('shell', 'date', '+%s').strip())
        start_activity('logs/cold-start.txt')
        pid = adb('shell', 'pidof', '-s', PACKAGE).strip()
        if not pid.isdecimal():
            raise RuntimeError('Application PID unavailable')
        report['pid'] = int(pid)
        first, summary = completed('cold')
        report['identity']['gpu_device'] = summary.get('device')
        report['identity']['vulkan_api_version'] = summary.get('api_version')
        report['identity']['driver_version'] = summary.get('driver_version')
        report['features'] = feature_states(summary)

        sustain = None
        if args.sustain_seconds > 0:
            samples = []
            deadline = time.monotonic() + args.sustain_seconds
            index = 0
            while time.monotonic() < deadline:
                sample = {'elapsed_seconds': round(
                    args.sustain_seconds - (deadline - time.monotonic()), 1)}
                sample['battery'] = parse_battery(adb(
                    'shell', 'dumpsys', 'battery',
                    name=f'performance/battery-{index}.txt', check=False))
                sample['thermal'] = parse_thermal(adb(
                    'shell', 'dumpsys', 'thermalservice',
                    name=f'performance/thermal-{index}.txt', check=False))
                freqs = adb('shell', 'cat',
                            '/sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq',
                            name=f'performance/cpu-freq-{index}.txt', check=False)
                sample['cpu_freq_khz'] = parse_cpu_frequencies(freqs)
                samples.append(sample)
                index += 1
                time.sleep(min(args.sample_interval_seconds,
                               max(0.0, deadline - time.monotonic())))
            framestats = parse_gfxinfo_framestats(adb(
                'shell', 'dumpsys', 'gfxinfo', PACKAGE, 'framestats',
                name='performance/gfxinfo-framestats.txt', check=False))
            sustain = {'seconds': args.sustain_seconds, 'samples': samples,
                       'gfxinfo_framestats': framestats,
                       'power': 'BATTERY_LEVEL_AND_TEMPERATURE_ONLY; '
                                'no power-rail measurement available via adb'}
        report['comparisons'] = performance_comparisons(sustain)

        adb('shell', 'input', 'keyevent', 'KEYCODE_HOME', name='logs/home.txt')
        _, logs = observe('background',
                          lambda log: f'activity_pause invalidated_generation={first}' in log
                          and 'session_stop_wait' in log)
        report['background_retirement'] = assert_session_retired(logs, first)
        start_activity('logs/resume-start.txt')
        resumed, _ = completed('resumed', first)
        if not args.skip_rotation:
            rotation = adb('shell', 'wm', 'user-rotation',
                           name='logs/original-rotation.txt').strip().split()
            if rotation not in (['free'], ['lock', '0'], ['lock', '1'],
                                ['lock', '2'], ['lock', '3']):
                raise RuntimeError('Unrecognized original rotation policy')
            width, height = summary['width'], summary['height']
            rotated = True
            adb('shell', 'wm', 'user-rotation', 'lock',
                '1' if height > width else '0', name='logs/rotate.txt')
            _, rotated_summary = completed('rotated', resumed, require_recreation=True)
            if (height > width) == (rotated_summary['height'] > rotated_summary['width']):
                raise RuntimeError('Surface orientation did not change')
        report['layers'] = {'submit_completion': 'FENCE_WAITS_RECORDED',
                            'present_request': 'ACCEPTED_RECORDED',
                            'display': 'SCREENSHOT_MARKER_PIXELS',
                            'presentation_retirement': 'WAIT_IDLE_THEN_DESTROY_ORDER'}
        report['status'] = ('PASSED_EMULATOR_HARNESS_ONLY' if is_emulator
                            else 'PASSED_PHYSICAL_DEVICE_PRESENT')
        if not is_emulator:
            report['physical_device'] = 'PASSED_PRESENT_LAYERS'
    except (AssertionError, OSError, ValueError, RuntimeError,
            subprocess.TimeoutExpired) as error:
        report.update(status='FAILED_OR_INCOMPLETE', error=str(error))
        report.setdefault('comparisons', performance_comparisons(None))
    finally:
        if rotated and rotation:
            try:
                adb('shell', 'wm', 'user-rotation', *rotation,
                    name='logs/restore-rotation.txt', check=False)
                if adb('shell', 'wm', 'user-rotation').strip().split() != rotation:
                    report.update(status='FAILED_OR_INCOMPLETE',
                                  error='Original rotation policy not restored')
            except Exception as error:  # noqa: BLE001 - recorded in receipt
                report.update(status='FAILED_OR_INCOMPLETE',
                              error=f'Rotation restore failed: {error}')
        if pid and pid.isdecimal():
            adb('logcat', '-d', '-v', 'epoch', '--pid', pid, '-s', 'V22VulkanLab',
                'AndroidRuntime', name='logs/run-logcat.txt', check=False)
        report['usb_transfer_bytes'] = adb.pushed_bytes
        write_receipt(args.out, report)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report['status'].startswith('PASSED') else 1


if __name__ == '__main__':
    raise SystemExit(main())

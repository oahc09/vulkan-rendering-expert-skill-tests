"""Install the lab APK on one emulator and verify Surface/swapchain/present.

Asserts, per stage (cold, background/resume, rotation): present_supported=1,
offscreen content pass, >=12 accepted presents with submit-fence evidence,
zero validation errors, marker pixels visible in a host screenshot (the
display layer; the app itself reports display=NOT_OBSERVED), and bounded
session stop with waitIdle-then-destroy teardown ordering.

Emulator results are not physical-device evidence: the receipt records
physical_device=NOT_RUN. Host unit tests for the parsing/assertion logic
live in tests/test_v22_android_verify.py (mock adb; harness only).
"""
import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_common import (  # noqa: E402
    ACTIVITY, PACKAGE, Adb, assert_marker_pixels, assert_present_stage,
    assert_session_retired, find_present_generation, sha256_file, write_receipt)

OBSERVE_TIMEOUT_SECONDS = 30  # > native fence (5s) and stop-wait (10s) bounds.


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--serial', required=True)
    parser.add_argument('--apk', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--require-validation', action='store_true',
                        help='fail unless the validation layer was enabled')
    args = parser.parse_args(argv)
    apk = args.apk.resolve(strict=True)
    args.out.mkdir(parents=True, exist_ok=False)
    adb = Adb(args.serial, args.out)

    if adb('shell', 'getprop', 'ro.kernel.qemu').strip() != '1':
        raise RuntimeError('Verification target must be an emulator; '
                           'use verify_physical_device.py for hardware')
    report = {'scope': 'ANDROID_EMULATOR_SURFACE_SWAPCHAIN_PRESENT',
              'serial': args.serial, 'apk_sha256': sha256_file(apk),
              'physical_device': 'NOT_RUN', 'stages': [],
              'layers': {'submit_completion': 'UNVERIFIED',
                         'present_request': 'UNVERIFIED',
                         'display': 'UNVERIFIED',
                         'presentation_retirement': 'UNVERIFIED'}}
    rotation = adb('shell', 'wm', 'user-rotation', name='original-rotation.txt').strip().split()
    if rotation not in (['free'], ['lock', '0'], ['lock', '1'], ['lock', '2'], ['lock', '3']):
        raise RuntimeError('Unrecognized original rotation policy')
    pid = None
    rotated = False
    started = 0

    def observe(label, predicate):
        timeout = time.monotonic() + OBSERVE_TIMEOUT_SECONDS
        logs = ''
        while time.monotonic() < timeout:
            output = adb('logcat', '-d', '-v', 'epoch', '--pid', pid,
                         '-s', 'V22VulkanLab', 'AndroidRuntime')
            logs = '\n'.join(line for line in output.splitlines()
                             if (match := re.match(r'\s*(\d+)\.\d+', line))
                             and int(match.group(1)) >= started)
            if 'FATAL EXCEPTION' in logs:
                raise RuntimeError(f'Android failure during {label}')
            result = predicate(logs)
            if result:
                (args.out / (label + '.log')).write_text(logs + '\n', encoding='utf-8')
                return result, logs
            time.sleep(.5)
        raise RuntimeError(f'Timed out awaiting {label}')

    def completed(label, after=0, require_recreation=False):
        generation, logs = observe(
            label, lambda log: find_present_generation(log, after, require_recreation))
        summary = assert_present_stage(logs, generation,
                                       require_validation=args.require_validation)
        # Display layer: external screenshot evidence, taken while the
        # session is still presenting the steady marker color.
        png = adb('exec-out', 'screencap', '-p', name=label + '.png')
        summary['marker_pixel_fraction'] = assert_marker_pixels(png)
        summary['stage'] = label
        summary['layers']['display'] = 'SCREENSHOT_MARKER_PIXELS'
        report['stages'].append(summary)
        return generation, summary['width'], summary['height']

    try:
        adb('shell', 'getprop', 'ro.build.fingerprint', name='emulator-fingerprint.txt')
        adb('shell', 'getprop', 'ro.product.cpu.abilist', name='emulator-abis.txt')
        adb('shell', 'getprop', 'ro.build.version.sdk', name='emulator-sdk.txt')
        adb.install(apk)
        adb('shell', 'am', 'force-stop', PACKAGE, name='cold-stop.txt')
        started = int(adb('shell', 'date', '+%s').strip())
        adb('shell', 'am', 'start', '-W', '-n', ACTIVITY, name='cold-start.txt')
        pid = adb('shell', 'pidof', '-s', PACKAGE).strip()
        if not pid.isdecimal():
            raise RuntimeError('Application PID unavailable')
        report['pid'] = int(pid)
        first, width, height = completed('cold')
        adb('shell', 'input', 'keyevent', 'KEYCODE_HOME', name='home.txt')
        _, logs = observe('background',
                          lambda log: f'activity_pause invalidated_generation={first}' in log
                          and 'session_stop_wait' in log)
        report['background_retirement'] = assert_session_retired(logs, first)
        adb('shell', 'am', 'start', '-W', '-n', ACTIVITY, name='resume-start.txt')
        resumed, _, _ = completed('resumed', first)
        rotated = True
        adb('shell', 'wm', 'user-rotation', 'lock', '1' if height > width else '0',
            name='rotate.txt')
        _, rotated_width, rotated_height = completed('rotated', resumed,
                                                     require_recreation=True)
        if (height > width) == (rotated_height > rotated_width):
            raise RuntimeError('Surface orientation did not change')
        if int(adb('shell', 'pidof', '-s', PACKAGE).strip()) != report['pid']:
            raise RuntimeError('Expected Activity recreation within the same process')
        report['layers'] = {'submit_completion': 'FENCE_WAITS_RECORDED',
                            'present_request': 'ACCEPTED_RECORDED',
                            'display': 'SCREENSHOT_MARKER_PIXELS_EMULATOR_ONLY',
                            'presentation_retirement': 'WAIT_IDLE_THEN_DESTROY_ORDER'}
        report['status'] = 'PASSED_EMULATOR_PRESENT'
    except (AssertionError, OSError, ValueError, RuntimeError,
            subprocess.TimeoutExpired) as error:
        report.update(status='FAILED_OR_INCOMPLETE', error=str(error))
    finally:
        # Restoration and receipt writing must not mask the stage result or
        # lose the receipt (old D8): failures are recorded, not raised.
        if rotated:
            try:
                adb('shell', 'wm', 'user-rotation', *rotation,
                    name='restore-rotation.txt', check=False)
                if adb('shell', 'wm', 'user-rotation').strip().split() != rotation:
                    report.update(status='FAILED_OR_INCOMPLETE',
                                  error='Original rotation policy not restored')
            except Exception as error:  # noqa: BLE001 - recorded in receipt
                report.update(status='FAILED_OR_INCOMPLETE',
                              error=f'Rotation restore failed: {error}')
        if pid and pid.isdecimal():
            adb('logcat', '-d', '-v', 'epoch', '--pid', pid, '-s', 'V22VulkanLab',
                'AndroidRuntime', name='run-logcat.txt', check=False)
        report['usb_transfer_bytes'] = adb.pushed_bytes
        write_receipt(args.out, report)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report['status'] == 'PASSED_EMULATOR_PRESENT' else 1


if __name__ == '__main__':
    raise SystemExit(main())

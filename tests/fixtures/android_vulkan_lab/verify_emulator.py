"""Install the diagnostic APK and verify its Surface lifecycle on one emulator."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import time


PACKAGE = 'org.vulkanexpert.lab'
ACTIVITY = PACKAGE + '/.MainActivity'
APPLIED = re.compile(r'result_applied generation=(\d+) result=PASS: offscreen Vulkan content verified')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--serial', required=True)
    parser.add_argument('--apk', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    apk = args.apk.resolve(strict=True)
    args.out.mkdir(parents=True, exist_ok=False)

    def adb(*command, name=None, check=True):
        run = subprocess.run(['adb', '-s', args.serial, *command], capture_output=True, timeout=25)
        if name:
            (args.out / name).write_bytes(run.stdout)
            (args.out / (name + '.stderr')).write_bytes(run.stderr)
            (args.out / (name + '.exit')).write_text(str(run.returncode) + '\n', encoding='utf-8')
        if check and run.returncode != 0:
            raise RuntimeError(f'ADB command failed ({run.returncode}): {command}')
        return run.stdout.decode('utf-8', 'replace') if name is None or not name.endswith('.png') else None

    if adb('shell', 'getprop', 'ro.kernel.qemu').strip() != '1':
        raise RuntimeError('Verification target must be an emulator')
    report = {'scope': 'ANDROID_EMULATOR_OFFSCREEN_AND_SURFACE_LIFECYCLE',
              'serial': args.serial, 'apk_sha256': hashlib.sha256(apk.read_bytes()).hexdigest(),
              'present_execution': 'NOT_RUN', 'physical_device': 'NOT_RUN', 'stages': []}
    rotation = adb('shell', 'wm', 'user-rotation', name='original-rotation.txt').strip().split()
    if rotation not in (['free'], ['lock', '0'], ['lock', '1'], ['lock', '2'], ['lock', '3']):
        raise RuntimeError('Unrecognized original rotation policy')
    pid = None
    rotated = False
    started = 0
    logs = ''

    def observe(label, predicate):
        nonlocal logs
        timeout = time.monotonic() + 25
        while time.monotonic() < timeout:
            output = adb('logcat', '-d', '-v', 'epoch', '--pid', pid, '-s', 'V22VulkanLab', 'AndroidRuntime')
            logs = '\n'.join(line for line in output.splitlines()
                             if (match := re.match(r'\s*(\d+)\.\d+', line))
                             and int(match.group(1)) >= started)
            if 'FATAL EXCEPTION' in logs or 'native_fail generation=' in logs:
                raise RuntimeError(f'Native or Android failure during {label}')
            match = predicate(logs)
            if match:
                (args.out / (label + '.log')).write_text(logs + '\n', encoding='utf-8')
                return match
            time.sleep(.5)
        raise RuntimeError(f'Timed out awaiting {label}')

    def completed(label, generation=0, require_recreation=False):
        def match(log):
            if require_recreation and ('activity_destroy' not in log or log.count('surface_created') < 2):
                return None
            for item in reversed(list(APPLIED.finditer(log))):
                current = int(item.group(1))
                if current <= generation:
                    continue
                probe = re.search(rf'surface_probe generation={current} width=(\d+) height=(\d+) present_supported=(\d+)', log)
                native = re.search(rf'native_pass generation={current}\b[^\n]*', log)
                if probe and native:
                    return current, int(probe.group(1)), int(probe.group(2)), int(probe.group(3)), native.group()
            return None

        current, width, height, support, result = observe(label, match)
        adb('exec-out', 'screencap', '-p', name=label + '.png')
        report['stages'].append(dict(stage=label, generation=current, width=width, height=height,
                                     surface_present_support=bool(support), native_result=result))
        return current, width, height

    try:
        adb('shell', 'getprop', 'ro.build.fingerprint', name='emulator-fingerprint.txt')
        adb('shell', 'getprop', 'ro.product.cpu.abilist', name='emulator-abis.txt')
        adb('shell', 'getprop', 'ro.build.version.sdk', name='emulator-sdk.txt')
        adb('install', '-r', str(apk), name='install.txt')
        adb('shell', 'am', 'force-stop', PACKAGE, name='cold-stop.txt')
        started = int(adb('shell', 'date', '+%s').strip())
        adb('shell', 'am', 'start', '-W', '-n', ACTIVITY, name='cold-start.txt')
        pid = adb('shell', 'pidof', '-s', PACKAGE).strip()
        if not pid.isdecimal():
            raise RuntimeError('Application PID unavailable')
        report['pid'] = int(pid)
        first, width, height = completed('cold')
        adb('shell', 'input', 'keyevent', 'KEYCODE_HOME', name='home.txt')
        observe('background', lambda log: f'activity_pause invalidated_generation={first}' in log)
        adb('shell', 'am', 'start', '-W', '-n', ACTIVITY, name='resume-start.txt')
        resumed, _, _ = completed('resumed', first)
        rotated = True
        adb('shell', 'wm', 'user-rotation', 'lock', '1' if height > width else '0', name='rotate.txt')
        _, rotated_width, rotated_height = completed('rotated', resumed, require_recreation=True)
        if (height > width) == (rotated_height > rotated_width):
            raise RuntimeError('Surface orientation did not change')
        if int(adb('shell', 'pidof', '-s', PACKAGE).strip()) != report['pid']:
            raise RuntimeError('Expected Activity recreation within the same process')
        report['status'] = 'PASSED_EMULATOR_DIAGNOSTIC'
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        report.update(status='FAILED_OR_INCOMPLETE', error=str(error))
    finally:
        if rotated:
            adb('shell', 'wm', 'user-rotation', *rotation, name='restore-rotation.txt', check=False)
            if adb('shell', 'wm', 'user-rotation').strip().split() != rotation:
                report.update(status='FAILED_OR_INCOMPLETE', error='Original rotation policy not restored')
        if pid and pid.isdecimal():
            adb('logcat', '-d', '-v', 'epoch', '--pid', pid, '-s', 'V22VulkanLab', 'AndroidRuntime',
                name='run-logcat.txt', check=False)
        report['sha256'] = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                            for path in sorted(args.out.iterdir()) if path.is_file()}
        (args.out / 'receipt.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report))
    return 0 if report['status'] == 'PASSED_EMULATOR_DIAGNOSTIC' else 1


if __name__ == '__main__':
    raise SystemExit(main())

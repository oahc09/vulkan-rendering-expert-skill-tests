"""Shared host-side verification logic for the Android Vulkan lab.

Used by verify_emulator.py and verify_physical_device.py. The parsing and
assertion helpers are pure functions over log text / PNG bytes so they can
be unit-tested with mock adb output on a host with no device. Passing those
unit tests proves only the harness logic, never device behavior.

Evidence layers asserted separately:
  1. submit completion      - submit_fence_waits in present_pass log.
  2. present request        - frames_accepted / present_result counts.
  3. actual display         - only the host screenshot pixel check; the
                              app itself logs display=NOT_OBSERVED.
  4. presentation retirement- session_teardown / presentation_retirement
                              ordering lines after stop.
"""
import hashlib
import json
import re
import struct
import subprocess
import zlib
from pathlib import Path

PACKAGE = 'org.vulkanexpert.lab'
ACTIVITY = PACKAGE + '/.MainActivity'
TAG = 'V22VulkanLab'
# Steady clear color presented after the pass threshold (see android_lab.cpp).
MARKER_RGB = (255, 0, 255)
USB_TRANSFER_BUDGET_BYTES = 250 * 1024 * 1024

_KV = re.compile(r'(\w+)=([^\s]+)')


def parse_events(log):
    """Return [(event_name, {key: value})] for lab log lines in order."""
    events = []
    for line in log.splitlines():
        # logcat lines carry a prefix; lab events are the first token that
        # is followed by key=value pairs or stands alone as a known event.
        match = re.search(r'\b(surface_probe|offscreen_pass|present_pass|'
                          r'present_frame|swapchain_created|resize_pending|'
                          r'presentation_retirement|session_teardown|'
                          r'session_stopped|session_stop_wait|native_fail|'
                          r'acquire_result|swapchain_zero_extent|'
                          r'activity_pause|activity_resume|activity_destroy|'
                          r'surface_created|surface_destroyed|surface_changed|'
                          r'surface_zero_size|run_scheduled|schedule_coalesced|'
                          r'schedule_resize|result_applied|stale_result_discarded|'
                          r'native_result_null|native_library_unavailable)\b(.*)$', line)
        if match:
            events.append((match.group(1), dict(_KV.findall(match.group(2)))))
    return events


def _int(fields, key, default=None):
    try:
        return int(fields[key])
    except (KeyError, ValueError):
        return default


def find_present_generation(log, after=0, require_recreation=False):
    """Latest generation with a complete present_pass, or None."""
    if require_recreation:
        events = parse_events(log)
        if not any(name == 'activity_destroy' for name, _ in events):
            return None
        if sum(1 for name, _ in events if name == 'surface_created') < 2:
            return None
    best = None
    for name, fields in parse_events(log):
        if name == 'present_pass':
            generation = _int(fields, 'generation')
            if generation is not None and generation > after:
                best = generation
    return best


def assert_present_stage(log, generation, min_frames=12, require_validation=False):
    """Assert the four evidence layers for one generation; return summary.

    Raises AssertionError listing every failed check. Display is NOT
    asserted here: the app cannot observe it (display=NOT_OBSERVED is
    required to be present and honest); use assert_marker_pixels on a host
    screenshot for that layer.
    """
    events = parse_events(log)
    failures = []

    def find(event):
        return [f for name, f in events
                if name == event and _int(f, 'generation') == generation]

    probes = find('surface_probe')
    if not probes:
        failures.append('missing surface_probe')
    elif probes[-1].get('present_supported') != '1':
        failures.append(
            f"present_supported must be 1, got {probes[-1].get('present_supported')!r}")
    if not find('offscreen_pass'):
        failures.append('missing offscreen_pass')
    passes = find('present_pass')
    summary = {}
    if not passes:
        failures.append('missing present_pass')
    else:
        fields = passes[-1]
        summary = {
            'generation': generation,
            'frames_accepted': _int(fields, 'frames_accepted'),
            'presents_suboptimal': _int(fields, 'presents_suboptimal'),
            'presents_out_of_date': _int(fields, 'presents_out_of_date'),
            'submit_fence_waits': _int(fields, 'submit_fence_waits'),
            'recreations': _int(fields, 'recreations'),
            'paths': fields.get('paths'),
            'validation_enabled': fields.get('validation_enabled'),
            'validation_errors': _int(fields, 'validation_errors'),
            'display': fields.get('display'),
        }
        if (summary['frames_accepted'] or 0) < min_frames:
            failures.append(f"frames_accepted {summary['frames_accepted']} < {min_frames}")
        if (summary['submit_fence_waits'] or 0) < 1:
            failures.append('no submit fence wait evidence')
        if summary['validation_errors'] != 0:
            failures.append(f"validation_errors={summary['validation_errors']}")
        if require_validation and summary['validation_enabled'] != '1':
            failures.append('validation layer required but not enabled')
        if summary['display'] != 'NOT_OBSERVED':
            failures.append('app must not claim display observation')
    if find('native_fail'):
        failures.append('native_fail present for generation')
    if failures:
        raise AssertionError('; '.join(failures))
    if probes:
        summary.update({
            'width': _int(probes[-1], 'width'),
            'height': _int(probes[-1], 'height'),
            'queue_family': _int(probes[-1], 'queue_family'),
            'device': probes[-1].get('device'),
            'api_version': _int(probes[-1], 'api_version'),
            'driver_version': _int(probes[-1], 'driver_version'),
            'format': _int(probes[-1], 'format'),
            'present_mode': _int(probes[-1], 'present_mode'),
        })
    summary['layers'] = {
        'submit_completion': 'FENCE_WAITS_RECORDED',
        'present_request': 'ACCEPTED_RECORDED',
        'display': 'NOT_OBSERVED_BY_APP',
        'presentation_retirement': 'PENDING_STOP',
    }
    return summary


def assert_session_retired(log, generation):
    """Assert stop wait + teardown ordering evidence for a generation."""
    events = parse_events(log)
    failures = []
    waits = [f for name, f in events if name == 'session_stop_wait'
             and _int(f, 'generation') == generation]
    if not waits:
        failures.append('missing session_stop_wait')
    elif waits[-1].get('result') != 'stopped':
        failures.append(f"session stop result={waits[-1].get('result')!r}")
    if not any(name == 'session_stopped' and _int(f, 'generation') == generation
               for name, f in events):
        failures.append('missing session_stopped')
    teardowns = [f for name, f in events if name == 'session_teardown']
    if not teardowns:
        failures.append('missing session_teardown')
    elif teardowns[-1].get('order') != 'wait_idle,swapchain,device,surface,instance':
        failures.append(f"teardown order={teardowns[-1].get('order')!r}")
    if failures:
        raise AssertionError('; '.join(failures))
    return {'generation': generation, 'retirement': 'WAIT_IDLE_THEN_DESTROY_ORDER'}


# ---------------------------------------------------------------------------
# Minimal PNG decoding (8-bit RGB/RGBA, non-interlaced) for screenshot
# pixel assertions without third-party dependencies.

def decode_png(data):
    if data[:8] != b'\x89PNG\r\n\x1a\n':
        raise ValueError('not a PNG')
    pos = 8
    width = height = bit_depth = color_type = interlace = None
    idat = b''
    while pos < len(data):
        (length,) = struct.unpack('>I', data[pos:pos + 4])
        chunk_type = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        if chunk_type == b'IHDR':
            width, height, bit_depth, color_type, _, _, interlace = struct.unpack(
                '>IIBBBBB', chunk)
        elif chunk_type == b'IDAT':
            idat += chunk
        elif chunk_type == b'IEND':
            break
        pos += 12 + length
    if bit_depth != 8 or color_type not in (2, 6) or interlace != 0:
        raise ValueError(
            f'unsupported PNG depth={bit_depth} type={color_type} interlace={interlace}')
    channels = 3 if color_type == 2 else 4
    raw = zlib.decompress(idat)
    stride = width * channels
    rows = []
    prev = bytearray(stride)
    offset = 0
    for _ in range(height):
        filter_type = raw[offset]
        offset += 1
        line = bytearray(raw[offset:offset + stride])
        offset += stride
        for i in range(stride):
            left = line[i - channels] if i >= channels else 0
            up = prev[i]
            up_left = prev[i - channels] if i >= channels else 0
            if filter_type == 1:
                line[i] = (line[i] + left) & 0xFF
            elif filter_type == 2:
                line[i] = (line[i] + up) & 0xFF
            elif filter_type == 3:
                line[i] = (line[i] + (left + up) // 2) & 0xFF
            elif filter_type == 4:
                p = left + up - up_left
                pa, pb, pc = abs(p - left), abs(p - up), abs(p - up_left)
                predictor = left if pa <= pb and pa <= pc else (up if pb <= pc else up_left)
                line[i] = (line[i] + predictor) & 0xFF
            elif filter_type != 0:
                raise ValueError(f'unsupported PNG filter {filter_type}')
        rows.append(bytes(line))
        prev = line
    return width, height, channels, rows


def marker_pixel_fraction(data, marker=MARKER_RGB, tolerance=48):
    """Fraction of screenshot pixels near the presented marker color."""
    width, height, channels, rows = decode_png(data)
    hits = 0
    for row in rows:
        for x in range(width):
            r, g, b = row[x * channels:x * channels + 3]
            if (abs(r - marker[0]) <= tolerance and abs(g - marker[1]) <= tolerance
                    and abs(b - marker[2]) <= tolerance):
                hits += 1
    return hits / (width * height) if width and height else 0.0


def assert_marker_pixels(data, min_fraction=0.05):
    fraction = marker_pixel_fraction(data)
    if fraction < min_fraction:
        raise AssertionError(
            f'marker pixel fraction {fraction:.4f} < {min_fraction}: '
            'presented content not visible in screenshot')
    return fraction


# ---------------------------------------------------------------------------

class Adb:
    """adb wrapper recording raw artifacts; runner injectable for mock tests."""

    def __init__(self, serial, out_dir, runner=subprocess.run):
        self.serial = serial
        self.out = Path(out_dir)
        self.runner = runner
        self.pushed_bytes = 0

    def __call__(self, *command, name=None, check=True, timeout=25):
        run = self.runner(['adb', '-s', self.serial, *command],
                          capture_output=True, timeout=timeout)
        if name:
            target = self.out / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(run.stdout)
            target.with_name(target.name + '.stderr').write_bytes(run.stderr)
            target.with_name(target.name + '.exit').write_text(
                str(run.returncode) + '\n', encoding='utf-8')
        if check and run.returncode != 0:
            raise RuntimeError(f'ADB command failed ({run.returncode}): {command}')
        if name and name.endswith('.png'):
            return run.stdout
        return run.stdout.decode('utf-8', 'replace')

    def install(self, apk):
        size = Path(apk).stat().st_size
        if self.pushed_bytes + size > USB_TRANSFER_BUDGET_BYTES:
            raise RuntimeError(
                f'USB transfer budget exceeded: {self.pushed_bytes + size} '
                f'> {USB_TRANSFER_BUDGET_BYTES} bytes')
        result = self('install', '-r', str(apk), name='install.txt', timeout=180)
        self.pushed_bytes += size
        return result


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_receipt(out_dir, report):
    out = Path(out_dir)
    report['sha256'] = {
        str(path.relative_to(out)): sha256_file(path)
        for path in sorted(out.rglob('*')) if path.is_file()
        and path.name != 'receipt.json'}
    (out / 'receipt.json').write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    return report

"""Measure serialized opaque-frustum pairs with predeclared A/B rounds."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

from timestamp_interval import bounded_interval_ns
from verify_timestamps import verify

FEATURES = ('firstInstance', 'multiDrawIndirect', 'drawIndirectCount')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def summarize(samples):
    ordered = sorted(samples)
    return {'samples': len(ordered), **{
        name: ordered[math.ceil(quantile * len(ordered)) - 1]
        for name, quantile in (('p50', .50), ('p95', .95), ('p99', .99))
    }}


def check_frame_pairs(rows, run_id, first, count, arm):
    if len(rows) != 2 * count:
        raise ValueError('incomplete sample pairs')
    for offset in range(count):
        timestamp, host = rows[2 * offset:2 * offset + 2]
        for row, kind in ((timestamp, 'gpu_timestamp'), (host, 'host_frame')):
            if (row.get('run_id') != run_id or type(row.get('frame_index')) is not int
                    or row['frame_index'] != first + offset or row.get('sample_kind') != kind):
                raise ValueError('sample identity mismatch: repeated, missing, reordered or foreign frame')
        if 'timestamp_source' not in timestamp or host.get('measurement_mode') != arm:
            raise ValueError('wrong sample payload for frame pair')


def inspect_output(path, device, arm, frames, *, run_id=None, warmup_frames=None,
                   dynamic_updates=None, instances=None, force_low=False,
                   disabled_features=()):
    rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.startswith('{')]
    scope = 'serialized_dynamic_offscreen_measurement' if dynamic_updates else 'serialized_static_offscreen_measurement'
    if not rows or rows[-1] != {'status': 'PASS', 'scope': scope,
                                'final_image_compare': 'PASS'}:
        raise ValueError('missing successful final image comparison')
    capabilities = [row['capability_snapshot'] for row in rows if 'capability_snapshot' in row]
    if len(capabilities) != 1 or capabilities[0]['device_uuid'] != device or capabilities[0]['selection'] != 'explicit_uuid':
        raise ValueError('measurement device identity mismatch')
    capability = capabilities[0]
    validation, = [row['validation'] for row in rows if 'device' in row and 'validation' in row]
    if type(validation) is not int or validation not in (0, 1):
        raise ValueError('invalid validation-layer observation')
    disabled = tuple(disabled_features)
    if len(set(disabled)) != len(disabled) or any(name not in FEATURES for name in disabled):
        raise ValueError('invalid disabled feature selection')
    # Old captures predate the disabled_features snapshot field; they only
    # match an empty selection.  A recorded selection must match the plan
    # exactly and every disabled feature must actually be off.  Disabling
    # firstInstance also disables Count, which depends on it.
    recorded_disabled = capability.get('disabled_features', [])
    if (type(recorded_disabled) is not list
            or sorted(recorded_disabled) != sorted(disabled)
            or len(set(recorded_disabled)) != len(recorded_disabled)):
        raise ValueError('disabled feature selection does not match plan')
    if disabled or force_low:
        enabled = capability.get('enabled') or {}
        must_be_off = set(FEATURES if force_low else disabled)
        if 'firstInstance' in must_be_off:
            must_be_off.add('drawIndirectCount')
        if any(enabled.get(field) for field in must_be_off):
            raise ValueError('run enabled a disabled indirect capability')
    first, = [i for i, row in enumerate(rows) if row.get('phase') == 'measurement' and row.get('frames') == frames]
    last, = [i for i, row in enumerate(rows) if row.get('phase') == 'final_readback']
    identities = [(i, row) for i, row in enumerate(rows) if 'measurement_identity' in row]
    if run_id is not None or identities or any('run_id' in row for row in rows):
        if len(identities) != 1:
            raise ValueError('missing or duplicate measurement identity')
        i, identity = identities[0]
        observed_run = identity.get('run_id')
        warmup = identity.get('warmup_frames')
        if (identity['measurement_identity'] != 'frame-pair-v2'
                or not isinstance(observed_run, str) or not re.fullmatch('[0-9a-f]{32}', observed_run)
                or (run_id is not None and observed_run != run_id)
                or type(warmup) is not int or not 0 <= warmup <= 1000
                or (warmup_frames is not None and warmup != warmup_frames)):
            raise ValueError('measurement identity does not match run plan')
        j, = [k for k, row in enumerate(rows) if row.get('phase') == 'warmup' and row.get('frames') == warmup]
        if not i < j < first < last:
            raise ValueError('measurement phases out of order')
        check_frame_pairs(rows[j + 1:first], observed_run, 0, warmup, arm)
        check_frame_pairs(rows[first + 1:last], observed_run, warmup, frames, arm)
    samples = rows[first + 1:last]
    frame_rows = [row for row in samples if 'measurement_mode' in row]
    if len(frame_rows) != frames or any(row['measurement_mode'] != arm for row in frame_rows):
        raise ValueError('missing measurement frames or incorrect arm')
    host_ms = [row['host_serialized_frame_ms'] for row in frame_rows]
    if any(type(sample) not in (int, float) or not math.isfinite(sample) or sample <= 0 for sample in host_ms):
        raise ValueError('invalid serialized host interval')
    # The serialized host interval (prepare through fence) encloses the GPU
    # work, so every GPU sub-interval and the full span must fit inside it.
    host_bounds_ns = [sample * 1e6 for sample in host_ms]
    check = verify(samples, capability, mode_key='measurement_mode',
                   host_bounds_ns=host_bounds_ns)
    if check['status'] != 'DIAGNOSTIC_TIMESTAMPS_REPRODUCED':
        raise ValueError('queue timestamp observations are unavailable')
    stamp_rows = [row['timestamp_source'] for row in samples if 'timestamp_source' in row]
    period = capability['timestamp_period_ns']
    gpu_ms = [bounded_interval_ns(
                  start_tick=stamp['ticks'][0], end_tick=stamp['ticks'][7],
                  valid_bits=capability['timestamp_valid_bits'], period_ns=period,
                  host_upper_bound_ns=bound,
                  tolerance_ns=max(period, bound * 1e-4)) / 1e6
              for stamp, bound in zip(stamp_rows, host_bounds_ns)]
    result = {'host_serialized_frame_ms': summarize(host_ms), 'gpu_queue_interval_ms': summarize(gpu_ms),
            'host_interval_sum_ms': sum(host_ms), 'timestamp_checks': check,
            'capability_snapshot': capability, 'validation_enabled': bool(validation),
            'final_image_compare': 'PASS'}
    if dynamic_updates:
        changed = instances if dynamic_updates == 'full' else instances // 100
        workload, = [row for row in rows if 'dynamic_updates' in row]
        if workload != {'dynamic_updates': dynamic_updates, 'changed_objects': changed, 'calibrated_states': 2}:
            raise ValueError('dynamic workload does not match plan')
        if capability['force_low_requested'] != int(force_low):
            raise ValueError('dynamic capability control does not match plan')
        if force_low and any(capability['enabled'][field]
                             for field in ('firstInstance', 'multiDrawIndirect', 'drawIndirectCount')):
            raise ValueError('forced-low run enabled a disabled indirect capability')
        if arm == 'count' and not capability['enabled']['drawIndirectCount']:
            raise ValueError('Count measurement did not enable Count')
        bytes_written = changed * 32
        allocations = {row['lab_allocation_bytes'] for row in frame_rows}
        if (any(row['host_mapped_write_bytes'] != bytes_written for row in frame_rows)
                or len(allocations) != 1 or any(type(size) is not int or size <= 0 for size in allocations)):
            raise ValueError('dynamic mapped-write or allocation accounting mismatch')
        stages = ('host_update_ms', 'host_record_ms', 'host_submit_ms', 'host_fence_wait_ms')
        for row in frame_rows:
            intervals = [row[stage] for stage in stages]
            if (any(type(value) not in (int, float) or not math.isfinite(value) or value < 0 for value in intervals)
                    or not math.isclose(sum(intervals), row['host_serialized_frame_ms'], rel_tol=1e-5, abs_tol=1e-7)):
                raise ValueError('host stage accounting does not cover the serialized frame')
        result['dynamic_cost'] = {
            'workload': workload, 'mapped_write_bytes_per_frame': bytes_written,
            'lab_allocation_bytes': allocations.pop(),
            **{stage: summarize([row[stage] for row in frame_rows]) for stage in stages},
        }
    if identities:
        result['sample_identity'] = {'schema': 'frame-pair-v2', 'run_id': observed_run,
                                     'warmup_frames': warmup, 'measured_frames': frames}
    return result


def comparison(rounds, threshold, candidate='count'):
    if not rounds or not all(pair[arm]['status'] == 'PASS'
                             for pair in rounds for arm in ('cpu', candidate)):
        return {'decision': 'NEEDS_MEASUREMENT'}
    delta = [pair[candidate]['host_serialized_frame_ms']['p95'] / pair['cpu']['host_serialized_frame_ms']['p95'] - 1
             for pair in rounds]
    decision = 'NEEDS_MEASUREMENT'
    if any(value > 0 for value in delta):
        decision = 'KEEP_BASELINE'
    elif all(value <= -threshold for value in delta):
        decision = 'BOUNDED_CANDIDATE_ADVANTAGE'
    return {'relative_p95_delta': delta, 'decision': decision}


def observe_temperature(selector, device_uuid):
    try:
        process = subprocess.run(
            ['nvidia-smi', '-i', selector, '--query-gpu=uuid,temperature.gpu',
             '--format=csv,noheader,nounits'],
            capture_output=True, text=True, timeout=5, check=False,
        )
        result = {'source': 'nvidia-smi', 'exit': process.returncode,
                  'stdout': process.stdout, 'stderr': process.stderr}
        identity, temperature = (field.strip() for field in process.stdout.strip().split(','))
        if process.returncode == 0 and identity.removeprefix('GPU-').replace('-', '') == device_uuid:
            return result | {'temperature_c': int(temperature)}
        return result | {'temperature_c': None}
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        return {'source': 'nvidia-smi', 'temperature_c': None, 'error': str(exc)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--device-uuid', required=True)
    parser.add_argument('--instances', type=int, choices=(1000, 10000, 100000), default=10000)
    parser.add_argument('--frames', type=int, default=2000)
    parser.add_argument('--warmup', type=int, default=64)
    parser.add_argument('--dynamic-updates', choices=('sparse', 'full'))
    parser.add_argument('--candidate', choices=('count', 'fixed'), default='count')
    parser.add_argument('--force-low', action='store_true')
    parser.add_argument('--disable-feature', action='append', choices=FEATURES, default=[],
                        help='Disable one indirect feature (repeatable); '
                             'disabling firstInstance also disables Count')
    parser.add_argument('--nvidia-thermal-device', help='Explicit nvidia-smi GPU selector for start/end observations')
    args = parser.parse_args()
    if not 1 <= args.frames <= 100000 or not 0 <= args.warmup <= 1000:
        parser.error('unsupported sample count')
    if len(args.device_uuid) != 32 or any(char not in '0123456789abcdef' for char in args.device_uuid):
        parser.error('device UUID must be 32 lowercase hexadecimal digits')
    if (args.candidate == 'fixed' or args.force_low or args.nvidia_thermal_device) and not args.dynamic_updates:
        parser.error('candidate overrides and thermal observations require dynamic measurement')
    if args.force_low and args.candidate != 'fixed':
        parser.error('force-low requires the fixed candidate')
    if len(set(args.disable_feature)) != len(args.disable_feature):
        parser.error('duplicate --disable-feature')
    if args.disable_feature and args.force_low:
        parser.error('--disable-feature and --force-low are alternative controls')
    if args.disable_feature and not args.dynamic_updates:
        parser.error('feature-disable controls require dynamic measurement')
    if args.candidate == 'count' and {'firstInstance', 'drawIndirectCount'} & set(args.disable_feature):
        parser.error('Count candidate requires firstInstance and drawIndirectCount enabled')
    exe = args.build.resolve() / ('engine_scale_lab.exe' if os.name == 'nt' else 'engine_scale_lab')
    shaders = args.build.resolve() / 'shaders'
    plan = {'scope': 'SERIALIZED_STATIC_OFFSCREEN', 'device_uuid': args.device_uuid,
            'binary_sha256': digest(exe), 'shader_sha256': {p.name: digest(p) for p in sorted(shaders.glob('*.spv'))},
            'instances': args.instances, 'seed': 24301, 'view_x': .75, 'width': 65, 'height': 49,
            'frames': args.frames, 'warmup_frames': args.warmup, 'image_tolerance': 0,
            'order': [['cpu', 'count'], ['count', 'cpu'], ['cpu', 'count']],
            'retirement': 'one fence wait per frame', 'process': 'fresh per arm',
            'host_interval': 'CPU prepare through frame fence, before query readback and logging',
            'gpu_interval': 'same-queue timestamp ticks 0 to 7, modulo delta bounded by the enclosing host interval',
            'minimum_p95_improvement_fraction': 0.03,
            'environment': {key: os.environ.get(key) for key in ('VK_DRIVER_FILES', 'VK_LAYER_ENABLES', 'VK_LAYER_PATH')},
            'unobserved': ['presentation', 'thermal_steady_state', 'energy', 'cpu_stage_breakdown']}
    if args.dynamic_updates:
        plan.update(scope='SERIALIZED_DYNAMIC_OFFSCREEN', dynamic_updates=args.dynamic_updates,
                    force_low=args.force_low, candidate=args.candidate,
                    disabled_features=sorted(args.disable_feature),
                    order=[['cpu', args.candidate], [args.candidate, 'cpu'], ['cpu', args.candidate]],
                    nvidia_thermal_device=args.nvidia_thermal_device,
                    unobserved=['presentation', 'thermal_steady_state', 'energy', 'external_memory_traffic'])
    args.out.mkdir(parents=True, exist_ok=False)
    plan['sample_identity'] = 'frame-pair-v2'
    plan['run_ids'] = {f'round-{i}-{arm}': uuid.uuid4().hex
                       for i, order in enumerate(plan['order'], 1) for arm in order}
    plan_path = args.out / 'plan.json'
    plan_path.write_text(json.dumps(plan, indent=2) + '\n', encoding='utf-8')
    report = {'plan_sha256': digest(plan_path), 'rounds': [], 'decision': 'NEEDS_MEASUREMENT'}
    identity = None
    with (args.out / 'attempts.jsonl').open('x', encoding='utf-8') as journal:
        for index, order in enumerate(plan['order'], 1):
            pair = {}
            for arm in order:
                name = f'round-{index}-{arm}'
                run_id = plan['run_ids'][name]
                command = [str(exe), '--shaders', str(shaders), '--instances', str(args.instances),
                           '--device-uuid', args.device_uuid, '--measure-static', arm,
                           '--frames', str(args.frames), '--warmup', str(args.warmup), '--sample-run-id', run_id]
                if args.dynamic_updates:
                    command += ['--dynamic-updates', args.dynamic_updates]
                if args.force_low:
                    command.append('--force-low')
                for feature in sorted(args.disable_feature):
                    command += ['--disable-feature', feature]
                stdout, stderr = (args.out / (name + suffix) for suffix in ('.stdout', '.stderr'))
                event = {'attempt_id': name, 'run_id': run_id, 'plan_sha256': report['plan_sha256'], 'command': command}
                journal.write(json.dumps(event | {'event': 'started', 'unix_ns': time.time_ns()}) + '\n')
                journal.flush()
                os.fsync(journal.fileno())
                evidence = {'exit_code': None, 'status': 'FAIL'}
                try:
                    if args.nvidia_thermal_device:
                        evidence['temperature_before'] = observe_temperature(args.nvidia_thermal_device, args.device_uuid)
                    with stdout.open('xb') as out_stream, stderr.open('xb') as err_stream:
                        outcome = subprocess.run(command, stdout=out_stream, stderr=err_stream, timeout=180)
                    evidence['exit_code'] = outcome.returncode
                    if outcome.returncode != 0:
                        raise ValueError('measurement process failed')
                    evidence.update(inspect_output(stdout, args.device_uuid, arm, args.frames,
                                                   run_id=run_id, warmup_frames=args.warmup,
                                                   dynamic_updates=args.dynamic_updates, instances=args.instances,
                                                   force_low=args.force_low,
                                                   disabled_features=args.disable_feature))
                    current = evidence['capability_snapshot'], evidence['validation_enabled']
                    if identity is None:
                        identity = current
                    if current != identity:
                        raise ValueError('execution capability changed between arms')
                    evidence['status'] = 'PASS'
                except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
                    evidence['error'] = str(error)
                finally:
                    if args.nvidia_thermal_device:
                        evidence['temperature_after'] = observe_temperature(args.nvidia_thermal_device, args.device_uuid)
                evidence['sha256'] = {p.name: digest(p) for p in (stdout, stderr) if p.is_file()}
                journal.write(json.dumps(event | {'event': 'finished', 'unix_ns': time.time_ns()} | evidence) + '\n')
                journal.flush()
                os.fsync(journal.fileno())
                pair[arm] = evidence
            report['rounds'].append(pair)
    report.update(comparison(report['rounds'], plan['minimum_p95_improvement_fraction'], args.candidate))
    (args.out / 'report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'decision': report['decision'], 'relative_p95_delta': report.get('relative_p95_delta')}))
    return 0 if 'relative_p95_delta' in report else 1


if __name__ == '__main__':
    raise SystemExit(main())

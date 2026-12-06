"""Measure the serialized opaque-frustum pair with predeclared A/B rounds."""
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

from verify_timestamps import verify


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


def inspect_output(path, device, arm, frames, *, run_id=None, warmup_frames=None):
    rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.startswith('{')]
    if not rows or rows[-1] != {'status': 'PASS', 'scope': 'serialized_static_offscreen_measurement',
                                'final_image_compare': 'PASS'}:
        raise ValueError('missing successful final image comparison')
    capabilities = [row['capability_snapshot'] for row in rows if 'capability_snapshot' in row]
    if len(capabilities) != 1 or capabilities[0]['device_uuid'] != device or capabilities[0]['selection'] != 'explicit_uuid':
        raise ValueError('measurement device identity mismatch')
    capability = capabilities[0]
    validation, = [row['validation'] for row in rows if 'device' in row and 'validation' in row]
    if type(validation) is not int or validation not in (0, 1):
        raise ValueError('invalid validation-layer observation')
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
    check = verify(samples, capability, mode_key='measurement_mode')
    if check['status'] != 'DIAGNOSTIC_TIMESTAMPS_REPRODUCED':
        raise ValueError('queue timestamp observations are unavailable')
    frame_rows = [row for row in samples if 'measurement_mode' in row]
    if len(frame_rows) != frames or any(row['measurement_mode'] != arm for row in frame_rows):
        raise ValueError('missing measurement frames or incorrect arm')
    host_ms = [row['host_serialized_frame_ms'] for row in frame_rows]
    if any(type(sample) not in (int, float) or not math.isfinite(sample) or sample <= 0 for sample in host_ms):
        raise ValueError('invalid serialized host interval')
    stamp_rows = [row['timestamp_source'] for row in samples if 'timestamp_source' in row]
    mask = (1 << capability['timestamp_valid_bits']) - 1
    gpu_ms = [((stamp['ticks'][7] - stamp['ticks'][0]) & mask) * capability['timestamp_period_ns'] / 1e6
              for stamp in stamp_rows]
    result = {'host_serialized_frame_ms': summarize(host_ms), 'gpu_queue_interval_ms': summarize(gpu_ms),
            'host_interval_sum_ms': sum(host_ms), 'timestamp_checks': check,
            'capability_snapshot': capability, 'validation_enabled': bool(validation),
            'final_image_compare': 'PASS'}
    if identities:
        result['sample_identity'] = {'schema': 'frame-pair-v2', 'run_id': observed_run,
                                     'warmup_frames': warmup, 'measured_frames': frames}
    return result


def comparison(rounds, threshold):
    if not rounds or not all(pair[arm]['status'] == 'PASS'
                             for pair in rounds for arm in ('cpu', 'count')):
        return {'decision': 'NEEDS_MEASUREMENT'}
    delta = [pair['count']['host_serialized_frame_ms']['p95'] / pair['cpu']['host_serialized_frame_ms']['p95'] - 1
             for pair in rounds]
    decision = 'NEEDS_MEASUREMENT'
    if any(value > 0 for value in delta):
        decision = 'KEEP_BASELINE'
    elif all(value <= -threshold for value in delta):
        decision = 'BOUNDED_CANDIDATE_ADVANTAGE'
    return {'relative_p95_delta': delta, 'decision': decision}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--device-uuid', required=True)
    parser.add_argument('--instances', type=int, choices=(1000, 10000, 100000), default=10000)
    parser.add_argument('--frames', type=int, default=2000)
    parser.add_argument('--warmup', type=int, default=64)
    args = parser.parse_args()
    if not 1 <= args.frames <= 100000 or not 0 <= args.warmup <= 1000:
        parser.error('unsupported sample count')
    if len(args.device_uuid) != 32 or any(char not in '0123456789abcdef' for char in args.device_uuid):
        parser.error('device UUID must be 32 lowercase hexadecimal digits')
    exe = args.build.resolve() / ('engine_scale_lab.exe' if os.name == 'nt' else 'engine_scale_lab')
    shaders = args.build.resolve() / 'shaders'
    plan = {'scope': 'SERIALIZED_STATIC_OFFSCREEN', 'device_uuid': args.device_uuid,
            'binary_sha256': digest(exe), 'shader_sha256': {p.name: digest(p) for p in sorted(shaders.glob('*.spv'))},
            'instances': args.instances, 'seed': 24301, 'view_x': .75, 'width': 65, 'height': 49,
            'frames': args.frames, 'warmup_frames': args.warmup, 'image_tolerance': 0,
            'order': [['cpu', 'count'], ['count', 'cpu'], ['cpu', 'count']],
            'retirement': 'one fence wait per frame', 'process': 'fresh per arm',
            'host_interval': 'CPU prepare through frame fence, before query readback and logging',
            'gpu_interval': 'same-queue timestamp ticks 0 to 7, modulo only',
            'minimum_p95_improvement_fraction': 0.03,
            'environment': {key: os.environ.get(key) for key in ('VK_DRIVER_FILES', 'VK_LAYER_ENABLES', 'VK_LAYER_PATH')},
            'unobserved': ['presentation', 'thermal_steady_state', 'energy', 'cpu_stage_breakdown']}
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
                stdout, stderr = (args.out / (name + suffix) for suffix in ('.stdout', '.stderr'))
                event = {'attempt_id': name, 'run_id': run_id, 'plan_sha256': report['plan_sha256'], 'command': command}
                journal.write(json.dumps(event | {'event': 'started', 'unix_ns': time.time_ns()}) + '\n')
                journal.flush()
                os.fsync(journal.fileno())
                evidence = {'exit_code': None, 'status': 'FAIL'}
                try:
                    with stdout.open('xb') as out_stream, stderr.open('xb') as err_stream:
                        outcome = subprocess.run(command, stdout=out_stream, stderr=err_stream, timeout=180)
                    evidence['exit_code'] = outcome.returncode
                    if outcome.returncode != 0:
                        raise ValueError('measurement process failed')
                    evidence.update(inspect_output(stdout, args.device_uuid, arm, args.frames,
                                                   run_id=run_id, warmup_frames=args.warmup))
                    current = evidence['capability_snapshot'], evidence['validation_enabled']
                    if identity is None:
                        identity = current
                    if current != identity:
                        raise ValueError('execution capability changed between arms')
                    evidence['status'] = 'PASS'
                except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
                    evidence['error'] = str(error)
                evidence['sha256'] = {p.name: digest(p) for p in (stdout, stderr) if p.is_file()}
                journal.write(json.dumps(event | {'event': 'finished', 'unix_ns': time.time_ns()} | evidence) + '\n')
                journal.flush()
                os.fsync(journal.fileno())
                pair[arm] = evidence
            report['rounds'].append(pair)
    report.update(comparison(report['rounds'], plan['minimum_p95_improvement_fraction']))
    (args.out / 'report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'decision': report['decision'], 'relative_p95_delta': report.get('relative_p95_delta')}))
    return 0 if 'relative_p95_delta' in report else 1


if __name__ == '__main__':
    raise SystemExit(main())

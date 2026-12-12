"""Paired offscreen measurements with bounded in-flight frame storage."""
import argparse
import json
import math
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

from run_static_measurement import digest, observe_temperature, summarize
from timestamp_interval import bounded_interval_ns


SCOPE = 'FRAME_RING_DYNAMIC_OFFSCREEN'
ARM_CONFIGS = {
    'overlap': {'a': {'mode': 'cpu', 'depth': 1}, 'b': {'mode': 'cpu', 'depth': 3}},
    'candidate': {'a': {'mode': 'cpu', 'depth': 3}, 'b': {'mode': 'count', 'depth': 3}},
}
ORDER = [['a', 'b'], ['b', 'a'], ['a', 'b']]
HOST_FIELDS = ('start_ns', 'submitted_ns', 'wait_start_ns', 'wait_end_ns', 'query_read_end_ns')
HOST_WORK = ('update_ns', 'record_ns', 'submit_ns')
GPU_INTERVALS = {'render_work_span': (0, 7), 'update': (0, 1), 'wall': (1, 2),
                 'cull_finalize': (4, 5), 'draw': (5, 6)}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def trials(plan):
    require(plan['scope'] == SCOPE and plan['arms'] == ARM_CONFIGS.get(plan['comparison'])
            and plan['order'] == ORDER, 'invalid frame ring plan')
    require(plan['updates'] in ('sparse', 'full') and plan['instances'] in (1000, 10000, 100000)
            and type(plan['frames']) is int and 3 <= plan['frames'] <= 10000
            and type(plan['warmup']) is int and 0 <= plan['warmup'] <= 1000,
            'invalid frame ring workload')
    require(plan['thermal'] == {'start_pair_max_delta_c': 5, 'per_arm_max_swing_c': 8}
            and plan['improvement_fraction'] == .03 and plan['image_tolerance'] == 0,
            'invalid decision thresholds')
    rows = [(index, arm, f'round-{index}-{arm}')
            for index, order in enumerate(ORDER, 1) for arm in order]
    ids = plan['run_ids']
    require(ids.keys() == {name for _, _, name in rows} and len(set(ids.values())) == len(rows)
            and all(re.fullmatch('[0-9a-f]{32}', value) for value in ids.values()), 'invalid run identities')
    return rows


def inspect_phase(header, frames, first, expected_count, phase, plan, arm, run_id, clock):
    depth = arm['depth']
    begin, end = header['start_ns'], header['end_ns']
    require((header['ring_phase'], header['first_frame'], header['frames']) == (phase, first, expected_count)
            and len(frames) == expected_count and type(begin) is type(end) is int
            and 0 <= begin <= end and (not expected_count or begin < end),
            f'{phase}: phase/sample count or host window mismatch')
    bits, period = clock['timestamp_valid_bits'], clock['timestamp_period_ns']
    require(type(bits) is int and 1 <= bits <= 64 and type(period) in (int, float)
            and math.isfinite(period) and period > 0, f'{phase}: invalid timestamp clock properties')
    require(end - begin < (1 << bits) * period, f'{phase}: the phase cannot disambiguate timestamp wrap')
    payload_size = 32 * (plan['instances'] if plan['updates'] == 'full' else plan['instances'] // 100)
    for index, frame in enumerate(frames):
        expected = (run_id, first + index, index % depth, arm['mode'], payload_size)
        require(tuple(frame[key] for key in ('run_id', 'frame_index', 'slot', 'arm', 'mapped_bytes')) == expected,
                'unexpected frame identity, slot, arm or mapped byte count')
        marks = [frame[key] for key in HOST_FIELDS]
        require(all(type(value) is int for value in marks)
                and [begin, *marks, end] == sorted([begin, *marks, end]), 'misordered host timing or fence evidence')
        work = [frame[key] for key in HOST_WORK]
        require(all(type(value) is int and value >= 0 for value in work)
                and sum(work) == frame['submitted_ns'] - frame['start_ns'], 'host stage cost does not cover submission')
        if index:
            require(frames[index - 1]['submitted_ns'] <= frame['start_ns']
                    and frames[index - 1]['query_read_end_ns'] <= frame['wait_start_ns'],
                    'out-of-order host submission or retirement')
        if index >= depth:
            require(frames[index - depth]['query_read_end_ns'] <= frame['start_ns'],
                    'frame slot reused before fence and query retirement')
        pending = frame['previous_fence_pending_after_submit']
        require(type(pending) is int and pending in (0, 1) and (not pending or (index > 0 and depth > 1)),
                'unexpected pending-fence observation')
        ticks, available = frame['ticks'], frame['available']
        require(len(ticks) == len(available) == 8
                and all(type(tick) is int and 0 <= tick < 1 << 64 for tick in ticks)
                and all(type(value) is int and value > 0 for value in available),
                'invalid ticks or unavailable results after fence')
    if not frames:
        return
    host = {name: summarize([sample[name] for sample in frames]) for name in HOST_WORK}
    for name, begin_key, end_key in (
        ('retirement_wait_ns', 'wait_start_ns', 'wait_end_ns'),
        ('query_read_ns', 'wait_end_ns', 'query_read_end_ns'),
        ('prepare_to_fence_observed_ns', 'start_ns', 'wait_end_ns'),
    ):
        host[name] = summarize([sample[end_key] - sample[begin_key] for sample in frames])
    # Each GPU interval must fit inside its own enclosing host window
    # (preparation start through the observed fence completion); a modulo
    # difference longer than that window is impossible, not a sample.
    gpu = {name: summarize([bounded_interval_ns(
               start_tick=frame['ticks'][i], end_tick=frame['ticks'][j],
               valid_bits=bits, period_ns=period,
               available=(frame['available'][i], frame['available'][j]),
               host_upper_bound_ns=frame['wait_end_ns'] - frame['start_ns'],
               strict_disambiguation=True) for frame in frames])
           for name, (i, j) in GPU_INTERVALS.items()}
    return {'elapsed_ns': end - begin, 'phase_ns_per_frame': (end - begin) / expected_count,
            'mapped_bytes_total': expected_count * payload_size,
            'previous_fence_pending_observations': sum(row['previous_fence_pending_after_submit'] for row in frames),
            'host_ns': host, 'gpu_queue_ns': gpu}


def inspect_output(path, plan, name, arm):
    rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.startswith('{')]
    run_id = plan['run_ids'][name]
    capability, = [row['capability_snapshot'] for row in rows if 'capability_snapshot' in row]
    validation, = [row['validation'] for row in rows if 'device' in row]
    identity, = [row for row in rows if 'measurement_identity' in row]
    workload, = [row for row in rows if 'dynamic_updates' in row]
    require(capability['device_uuid'] == plan['device_uuid'] and capability['selection'] == 'explicit_uuid'
            and capability['timestamps_selected'] == 1 and capability['force_low_requested'] == 0
            and type(capability.get('queue_family')) is int and capability['queue_family'] >= 0
            and type(capability.get('queue_index')) is int and capability['queue_index'] >= 0,
            'device or queue capability mismatch')
    bits, period = capability['timestamp_valid_bits'], capability['timestamp_period_ns']
    require(type(bits) is int and 1 <= bits <= 64 and type(period) in (float, int)
            and math.isfinite(period) and period > 0, 'invalid timestamp clock properties')
    require(validation == 0 and (arm['mode'] != 'count' or capability['enabled']['drawIndirectCount'] == 1),
            'unexpected validation or Count state during timing')
    require((identity['measurement_identity'], identity['run_id'], identity['depth'])
            == ('frame-ring-v1', run_id, arm['depth']), 'frame ring identity mismatch')
    memory = identity['lab_allocation_bytes']
    require(type(memory) is int and memory > 0, 'invalid frame resource allocation total')
    changed = plan['instances'] if plan['updates'] == 'full' else plan['instances'] // 100
    require(workload == dict(dynamic_updates=plan['updates'], changed_objects=changed, calibrated_states=2),
            'runtime workload differs from plan')
    require(rows[-1] == {'status': 'PASS', 'scope': 'frame_ring_dynamic_offscreen_measurement',
                         'final_image_compare': 'PASS', 'slots_checked': arm['depth']},
            'missing final pixel validation for all slots')
    warm, measured = [i for i, row in enumerate(rows) if 'ring_phase' in row]
    require(warm < measured and rows[warm]['end_ns'] <= rows[measured]['start_ns'], 'phase overlap or ordering mismatch')
    inspect_phase(rows[warm], rows[warm + 1:measured], 0, plan['warmup'], 'warmup', plan, arm, run_id, capability)
    result = inspect_phase(rows[measured], rows[measured + 1:-1], plan['warmup'],
                           plan['frames'], 'measurement', plan, arm, run_id, capability)
    return {'arm': arm, 'capability': capability, 'lab_allocation_bytes': memory, **result}


def decision(rounds, plan):
    if any(row[arm]['status'] != 'PASS' for row in rounds for arm in ('a', 'b')):
        return {'decision': 'NEEDS_MEASUREMENT', 'reason': 'one or more attempts failed'}
    groups = [tuple(pair[key] for key in ('a', 'b')) for pair in rounds]
    require(len({json.dumps(row['capability'], sort_keys=True) for group in groups for row in group}) == 1,
            'device or queue capabilities changed across attempts')
    swings, delta = [], []
    for a, b in groups:
        temps = [row[key]['temperature_c'] for row in (a, b) for key in ('temperature_before', 'temperature_after')]
        limits = plan['thermal']
        swings.append(all(type(temp) is int for temp in temps)
                      and abs(temps[0] - temps[2]) <= limits['start_pair_max_delta_c']
                      and max(abs(temps[0] - temps[1]), abs(temps[2] - temps[3])) <= limits['per_arm_max_swing_c'])
        delta.append(b['phase_ns_per_frame'] / a['phase_ns_per_frame'] - 1)
    status = 'NEEDS_MEASUREMENT'
    if all(swings):
        if any(value > 0 for value in delta):
            status = 'KEEP_BASELINE'
        elif all(value <= -plan['improvement_fraction'] for value in delta):
            status = 'BOUNDED_CANDIDATE_ADVANTAGE'
    return {'decision': status, 'relative_phase_cost_delta': delta, 'thermal_pairs_comparable': swings}


def replay_ring(root):
    load = lambda name: json.loads((root / name).read_bytes())
    plan, report = load('plan.json'), load('report.json')
    plan_hash = digest(root / 'plan.json')
    require(report['plan_sha256'] == plan_hash, 'mismatched plan hash')
    journal = [json.loads(line) for line in (root / 'attempts.jsonl').read_text(encoding='utf-8').splitlines()]
    trial_order = trials(plan)
    require(len(journal) == 2 * len(trial_order) and len(report['rounds']) == len(ORDER),
            'missing or extra attempt events')
    for position, (index, arm, name) in enumerate(trial_order):
        start, finish = journal[position * 2: position * 2 + 2]
        record = report['rounds'][index - 1][arm]
        for event, state in ((start, 'started'), (finish, 'finished')):
            require((event['attempt_id'], event['plan_sha256'], event['event'])
                    == (name, plan_hash, state), 'attempt journal identity mismatch')
        require(start['unix_ns'] <= finish['unix_ns'] and finish['result'] == record,
                'attempt journal does not match report')
        for end in ('.stdout', '.stderr'):
            file = name + end
            require(digest(root / file) == record['sha256'][file], f'attempt output hash mismatch: {file}')
        if record['status'] == 'PASS':
            require(record['exit'] == 0, 'nonzero attempt cannot pass')
            observed = inspect_output(root / (name + '.stdout'), plan, name, plan['arms'][arm])
            require(all(record[key] == value for key, value in observed.items()), 'derived output differs from raw samples')
        else:
            require(record['status'] == 'FAIL', 'unrecognized attempt state')
    comparison = decision(report['rounds'], plan)
    require(all(report[key] == value for key, value in comparison.items()), 'adoption decision differs from replay')
    return {'plan_sha256': plan_hash, 'rounds': report['rounds'], **comparison}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--device-uuid', required=True)
    parser.add_argument('--nvidia-thermal-device', required=True)
    parser.add_argument('--updates', choices=('sparse', 'full'), required=True)
    parser.add_argument('--comparison', choices=ARM_CONFIGS, required=True)
    parser.add_argument('--instances', type=int, choices=(1000, 10000, 100000), default=10000)
    parser.add_argument('--frames', type=int, default=2000)
    parser.add_argument('--warmup', type=int, default=64)
    args = parser.parse_args()
    require(re.fullmatch('[0-9a-f]{32}', args.device_uuid), 'expected explicit Vulkan device UUID')
    exe = args.build.resolve() / ('engine_scale_lab.exe' if os.name == 'nt' else 'engine_scale_lab')
    shaders = args.build.resolve() / 'shaders'
    plan = {'scope': SCOPE, 'device_uuid': args.device_uuid,
            'build_sha256': digest(exe), 'shader_sha256': {p.name: digest(p) for p in sorted(shaders.glob('*.spv'))},
            'instances': args.instances, 'seed': 24301, 'view_x': .75, 'extent': [65, 49],
            'updates': args.updates, 'frames': args.frames, 'warmup': args.warmup,
            'sampling_window': 'fixed frame count, from first frame preparation through last query retirement',
            'timeout_seconds': 180, 'image_tolerance': 0, 'improvement_fraction': .03,
            'comparison': args.comparison, 'arms': ARM_CONFIGS[args.comparison], 'order': ORDER,
            'run_ids': {f'round-{i}-{arm}': uuid.uuid4().hex for i, order in enumerate(ORDER, 1) for arm in order},
            'thermal': {'start_pair_max_delta_c': 5, 'per_arm_max_swing_c': 8},
            'thermal_device': args.nvidia_thermal_device,
            'unobserved': ['present', 'device_energy', 'external_memory_traffic', 'driver_residency', 'thermal_steady_state',
                           'clock_alignment_between_host_and_gpu', 'production_scene_update']}
    order = trials(plan)
    args.out.mkdir(parents=True, exist_ok=False)
    plan_path = args.out / 'plan.json'
    plan_path.write_text(json.dumps(plan, indent=2) + '\n', encoding='utf-8')
    report = {'plan_sha256': digest(plan_path), 'rounds': [{}, {}, {}]}
    with (args.out / 'attempts.jsonl').open('x', encoding='utf-8') as journal:
        def write(name, event, **fields):
            journal.write(json.dumps(dict(attempt_id=name, event=event, plan_sha256=report['plan_sha256'],
                                          unix_ns=time.time_ns(), **fields)) + '\n')
            journal.flush()
            os.fsync(journal.fileno())
        for index, key, name in order:
            arm = plan['arms'][key]
            command = [str(exe), '--shaders', str(shaders), '--device-uuid', args.device_uuid,
                       '--instances', str(args.instances), '--dynamic-updates', args.updates,
                       '--measure-static', arm['mode'], '--frame-ring', str(arm['depth']), '--frames', str(args.frames),
                       '--warmup', str(args.warmup), '--sample-run-id', plan['run_ids'][name]]
            stdout, stderr = (args.out / (name + suffix) for suffix in ('.stdout', '.stderr'))
            write(name, 'started', command=command)
            result = {'status': 'FAIL', 'exit': None,
                      'temperature_before': observe_temperature(args.nvidia_thermal_device, args.device_uuid)}
            try:
                with stdout.open('xb') as logs, stderr.open('xb') as diagnostics:
                    process = subprocess.run(command, stdout=logs, stderr=diagnostics, timeout=plan['timeout_seconds'])
                result['exit'] = process.returncode
                require(process.returncode == 0, 'frame ring process failed')
                result.update(inspect_output(stdout, plan, name, arm))
                result['status'] = 'PASS'
            except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
                result['error'] = str(exc)
            finally:
                result['temperature_after'] = observe_temperature(args.nvidia_thermal_device, args.device_uuid)
            result['sha256'] = {file.name: digest(file) for file in (stdout, stderr)}
            report['rounds'][index - 1][key] = result
            write(name, 'finished', result=result)
    report.update(decision(report['rounds'], plan))
    (args.out / 'report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({key: report[key] for key in ('decision', 'relative_phase_cost_delta') if key in report}))
    return int(not all(row['status'] == 'PASS' for pair in report['rounds'] for row in pair.values()))


if __name__ == '__main__':
    raise SystemExit(main())

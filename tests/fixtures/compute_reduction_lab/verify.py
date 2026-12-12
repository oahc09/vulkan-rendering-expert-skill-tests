"""Recompute the fixed desktop reduction receipt from the run log and plan."""
import argparse
import hashlib
import json
from pathlib import Path
import importlib.util
import math
import statistics


def _load_timestamp_interval():
    path = Path(__file__).resolve().parents[1] / 'engine_scale_lab' / 'timestamp_interval.py'
    spec = importlib.util.spec_from_file_location('timestamp_interval', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bounded_interval_ns = _load_timestamp_interval().bounded_interval_ns


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _host_window_ns(row, name):
    start, end = row['host_start_ns'], row['host_end_ns']
    require(type(start) is int and type(end) is int and end >= start,
            f'{name}: invalid enclosing host window')
    return end - start


def verify(root, binary_name='reduce.exe'):
    plan_path = root / 'plan.json'
    plan = json.loads(plan_path.read_text(encoding='utf-8-sig'))
    require(plan['scope'] == 'V22_14_DESKTOP_INTEGER_REDUCTION' and plan['workgroups'] == [32, 64]
            and plan['segment'] == 128, 'invalid probe scope')
    execution_path = plan.get('execution_path', 'legacy-graphics-context')
    require(execution_path in ('legacy-graphics-context', 'compute-only'), 'unknown reduction execution path')
    if execution_path == 'compute-only':
        require(plan['shader_inventory'] == ['reduce.comp.spv'] and
                sorted(p.name for p in (root / 'shaders').glob('*.spv')) == plan['shader_inventory'],
                'unexpected compute-only shader inventory')
    require(binary_name in ('reduce', 'reduce.exe'), 'invalid archived reduction binary name')
    require(sha(root / binary_name) == plan['binary_sha256'] and
            sha(root / 'shaders/reduce.comp.spv') == plan['shader_sha256'], 'artifact changed')
    require('SpecId 0' in (root / 'reduce.spvasm').read_text(), 'missing workgroup specialization')
    results = {}
    for target in plan['targets']:
        name = target['name']

        def rows(mode, expected_exit=0):
            stem = f'{name}-{mode}'
            actual = int((root / (stem + '.exit')).read_text(encoding='utf-8-sig'))
            require(actual == expected_exit, f'{stem}: wrong exit {actual}')
            raw = (root / (stem + '.stdout')).read_text(encoding='utf-8-sig')
            return ([json.loads(line) for line in raw.splitlines() if line.startswith('{')],
                    (root / (stem + '.stderr')).read_text(encoding='utf-8-sig', errors='replace'))

        def verify_capture(capture, mode):
            device, = [row for row in capture if 'device' in row and 'validation' in row]
            identity, = [row['capability_snapshot'] for row in capture if 'capability_snapshot' in row]
            subgroup, = [row for row in capture if 'subgroup_used' in row]
            require(identity['device_uuid'] == target['uuid'] and
                    device['validation'] == (1 if mode == 'check' else 0) and
                    subgroup['subgroup_used'] is False, f'{name}: wrong execution identity')
            if execution_path == 'compute-only':
                require(identity['execution_path'] == 'compute-only' and
                        type(identity['queue_flags']) is int and identity['queue_flags'] & 2 and
                        identity['queue_has_graphics'] is bool(identity['queue_flags'] & 1) and
                        identity['storage_bindings'] == 2, f'{name}: invalid compute-only capability')
            require(capture[-1] == {'status': 'PASS', 'mode': mode}, f'{name}: incomplete {mode}')
            return identity, subgroup, [row for row in capture if 'workgroup' in row]

        def verify_output(row, count):
            total = sum((i * 73 + 19) & 1023 for i in range(count))
            require(row['count'] == count and row['groups'] == max(1, (count + 127) // 128) and
                    row['total'] == total and row['reference'] == 'PASS',
                    f'{name}: numerical output differs from independent integer reference')

        check, check_log = rows('check')
        _, subgroup, verified = verify_capture(check, 'check')
        require('Loading layer library' in check_log and 'VkLayer_khronos_validation.dll' in check_log,
                f'{name}: validation layer not observed')
        expected = [(size, count) for count in plan['correct_counts'] for size in plan['workgroups']]
        require([(row['workgroup'], row['count']) for row in verified] == expected, f'{name}: missing boundary cases')
        for row in verified:
            verify_output(row, row['count'])
            count = row['count']
            sums = [sum((i * 73 + 19) & 1023 for i in range(first, min(count, first + 128)))
                    for first in range(0, max(1, count), 128)]
            require(row['segment_sums'] == sums, f'{name}: raw GPU segment output differs')
        negative, negative_log = rows('wrong-reference', 1)
        require('Reduction CPU reference mismatch' in negative_log and
                not any(row.get('status') == 'PASS' for row in negative), f'{name}: negative control not detected')
        timing, _ = rows('timing')
        identity, _, observations = verify_capture(timing, 'timing')
        require(identity['timestamps_selected']
                and type(identity['timestamp_valid_bits']) is int
                and 1 <= identity['timestamp_valid_bits'] <= 64
                and type(identity['timestamp_period_ns']) in (int, float)
                and math.isfinite(identity['timestamp_period_ns'])
                and identity['timestamp_period_ns'] > 0,
                f'{name}: invalid timestamp scope')
        block = plan['samples_per_arm'] + plan['warmup_per_arm']
        order = [(round_no, int(arm)) for round_no, pair in enumerate(plan['round_order'], 1)
                 for arm in pair.split('/') for _ in range(block)]
        require([(row['round'], row['workgroup']) for row in observations] == order,
                f'{name}: timing coverage or order mismatch')
        for row in observations:
            verify_output(row, plan['timing_elements'])
        # New captures record the enclosing host window and availability per
        # sample and are bound-checked; legacy archives without those fields
        # replay with the bound explicitly unverified, never as a pass.
        bound_fields = ('host_start_ns', 'host_end_ns', 'available')
        present = [all(field in row for field in bound_fields) for row in observations]
        require(all(present) or not any(present),
                f'{name}: partial timestamp bound fields')
        timestamp_bound = 'BOUNDED_BY_HOST_WINDOW' if all(present) else 'UNVERIFIED_LEGACY'
        queue_indices = {row['queue_index'] for row in observations if 'queue_index' in row}
        require(len(queue_indices) <= 1
                and all(type(value) is int and value >= 0 for value in queue_indices),
                f'{name}: inconsistent queue identity')
        if timestamp_bound == 'BOUNDED_BY_HOST_WINDOW':
            for row in observations:  # warmup samples are judged too
                bounded_interval_ns(
                    start_tick=row['ticks'][0], end_tick=row['ticks'][1],
                    valid_bits=identity['timestamp_valid_bits'],
                    period_ns=identity['timestamp_period_ns'],
                    available=row['available'],
                    host_upper_bound_ns=_host_window_ns(row, name))
        period_us = identity['timestamp_period_ns'] / 1000
        timings = {}
        for round_no, pair in enumerate(plan['round_order'], 1):
            by_arm = {}
            for arm in plan['workgroups']:
                rows = [row for row in observations if row['round'] == round_no and row['workgroup'] == arm]
                rows = rows[plan['warmup_per_arm']:]
                require(all(type(row['ticks']) is list and len(row['ticks']) == 2
                            and all(type(tick) is int and 0 <= tick < 2**64 for tick in row['ticks'])
                            for row in rows), f'{name}: invalid timestamp data')
                if timestamp_bound == 'BOUNDED_BY_HOST_WINDOW':
                    times = sorted(bounded_interval_ns(
                        start_tick=row['ticks'][0], end_tick=row['ticks'][1],
                        valid_bits=identity['timestamp_valid_bits'],
                        period_ns=identity['timestamp_period_ns'],
                        available=row['available'],
                        host_upper_bound_ns=_host_window_ns(row, name)) / 1000
                        for row in rows)
                else:
                    mask = (1 << identity['timestamp_valid_bits']) - 1
                    times = sorted(((row['ticks'][1] - row['ticks'][0]) & mask) * period_us
                                   for row in rows)
                by_arm[str(arm)] = {'samples': len(times), 'median_us': statistics.median(times),
                                    'min_us': times[0], 'max_us': times[-1]}
            timings[str(round_no)] = by_arm
        results[name] = {'correctness_cases': len(expected), 'negative_control': 'EXPECTED_REFUSAL',
                         'subgroup': subgroup, 'queue': identity['queue_family'],
                         'timestamp_valid_bits': identity['timestamp_valid_bits'], 'clock_period_ns': identity['timestamp_period_ns'],
                         'timed_dispatch_pairs': len(observations) // 2 - len(plan['round_order']) * plan['warmup_per_arm'],
                         'timestamp_bound': timestamp_bound,
                         'timings': timings}
        if execution_path == 'compute-only':
            results[name].update(execution_path=execution_path, queue_flags=identity['queue_flags'],
                                 queue_has_graphics=identity['queue_has_graphics'])
    return {'status': 'PASS_DESKTOP_WORKGROUP_COMPARISON', 'plan_sha256': sha(plan_path),
            'scope': 'EXACT_INTEGER_AND_MODULO_QUEUE_TIMESTAMPS', 'targets': results,
            'physical_android': 'NOT_RUN', 'release_status': 'BLOCKED'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    print(json.dumps(verify(parser.parse_args().directory), indent=2))

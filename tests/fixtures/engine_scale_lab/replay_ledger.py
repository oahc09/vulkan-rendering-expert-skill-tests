"""Replay attempt status from pinned diagnostic plan bytes and a JSONL journal."""
import argparse
import hashlib
import json
from pathlib import Path


def replay(plan_bytes, journal, expected_sha256):
    plan_sha256 = hashlib.sha256(plan_bytes).hexdigest()
    if plan_sha256 != expected_sha256:
        raise ValueError('diagnostic plan hash mismatch')
    plan = json.loads(plan_bytes)
    if plan['schema'] != 'engine-scale-diagnostic-plan-v22' or plan['mode'] != 'diagnostic':
        raise ValueError('unsupported diagnostic plan')
    registered = plan['registered_unix_ns']
    if type(registered) is not int or registered <= 0:
        raise ValueError('invalid registration time')

    declared = {}
    for attempt in plan['attempts']:
        key = attempt['attempt_id']
        if not isinstance(key, str) or not key or key in declared:
            raise ValueError('invalid or duplicate planned attempt ID')
        declared[key] = {'name': attempt['name'], 'status': 'NOT_STARTED'}
    if not declared:
        raise ValueError('empty attempt plan')

    for line in journal.splitlines():
        row = json.loads(line)
        attempt = declared.get(row['attempt_id'])
        if (row['schema'] != 'engine-scale-attempt-v22' or row['plan_sha256'] != plan_sha256 or
                attempt is None or row['name'] != attempt['name']):
            raise ValueError('attempt or journal plan mismatch')
        stamp = row['wall_unix_ns']
        if type(stamp) is not int or stamp < registered:
            raise ValueError('attempt timestamp precedes registration')
        if row['event'] == 'started' and attempt['status'] == 'NOT_STARTED':
            attempt.update(status='STARTED_NO_TERMINAL', started_unix_ns=stamp)
        elif row['event'] == 'finished' and attempt['status'] == 'STARTED_NO_TERMINAL':
            status, code = row['status'], row['exit_code']
            if (status not in ('PASS', 'FAIL', 'FAILED', 'TIMEOUT') or
                    (code is not None and type(code) is not int) or
                    (status == 'PASS' and code != 0) or stamp < attempt['started_unix_ns']):
                raise ValueError('invalid terminal observation')
            attempt.update(status=status, exit_code=code, ended_unix_ns=stamp)
        else:
            raise ValueError('invalid or duplicate attempt transition')
    return {'scope': 'ARCHIVED_DIAGNOSTIC_JOURNAL_ONLY', 'plan_sha256': plan_sha256,
            'attempts': declared, 'acceptance': 'UNVERIFIED'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('--expected-plan-sha256', required=True)
    args = parser.parse_args()
    plan = (args.directory / 'run-plan-v22.json').read_bytes()
    journal_path = args.directory / 'run-ledger.jsonl'
    journal = journal_path.read_text(encoding='utf-8') if journal_path.exists() else ''
    try:
        print(json.dumps(replay(plan, journal, args.expected_plan_sha256), indent=2))
    except (ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()

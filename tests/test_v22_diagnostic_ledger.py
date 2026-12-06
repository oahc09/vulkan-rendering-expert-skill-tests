"""Host controls for the versioned Engine Scale Lab diagnostic journal."""
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest


SPEC = importlib.util.spec_from_file_location(
    'v22_diagnostic_ledger',
    Path(__file__).parent / 'fixtures/engine_scale_lab/replay_ledger.py',
)
MODEL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODEL)


def fixture():
    plan = json.dumps({'schema': 'engine-scale-diagnostic-plan-v22', 'mode': 'diagnostic',
                       'registered_unix_ns': 10,
                       'attempts': [{'attempt_id': key, 'name': key} for key in ('a', 'b', 'c')]}).encode()
    digest = hashlib.sha256(plan).hexdigest()
    rows = [
        dict(attempt_id='a', name='a', event='started', wall_unix_ns=11),
        dict(attempt_id='a', name='a', event='finished', wall_unix_ns=12, status='FAIL', exit_code=7),
        dict(attempt_id='b', name='b', event='started', wall_unix_ns=13),
    ]
    for row in rows:
        row.update(schema='engine-scale-attempt-v22', plan_sha256=digest)
    return plan, digest, rows


def journal(rows):
    return '\n'.join(json.dumps(row) for row in rows)


def test_replay_preserves_failed_interrupted_and_unstarted_rows():
    plan, digest, rows = fixture()
    first = MODEL.replay(plan, journal(rows), digest)
    assert first == MODEL.replay(plan, journal(rows), digest)
    assert [(key, row['status']) for key, row in first['attempts'].items()] == [
        ('a', 'FAIL'), ('b', 'STARTED_NO_TERMINAL'), ('c', 'NOT_STARTED'),
    ]
    assert first['attempts']['a']['exit_code'] == 7
    assert first['acceptance'] == 'UNVERIFIED'


@pytest.mark.parametrize('edit', ['changed_plan', 'duplicate', 'missing_start', 'foreign_attempt'])
def test_replay_refuses_unbound_or_inconsistent_records(edit):
    plan, digest, rows = fixture()
    if edit == 'changed_plan':
        plan += b' '
    elif edit == 'duplicate':
        rows.append(rows[-1])
    elif edit == 'missing_start':
        rows.pop(0)
    else:
        rows[0]['attempt_id'] = 'unregistered'
    with pytest.raises(ValueError):
        MODEL.replay(plan, journal(rows), digest)

"""Independent change cases for measurement conclusions, without device execution."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from tools.delivery19 import plan_measurement_revalidation, plan_revalidation


BEFORE = dict(sdk='headers-368', shader_compile='glslang-A', loader='loader-A',
              device='gpu-A', driver='driver-A', quality_scope='exact-image',
              validation_layer='VVL-A', spec_rule='368', collector='collector-A',
              trace_sql='sql-A', trace_schema='schema-A', timestamp_scope='queue0-64bit',
              thermal_scope='ambient-A')


@pytest.mark.parametrize('change,expected', [
    ('sdk', ['verify_build_identity', 'compare_reference_output', 'recheck_validation',
             'verify_gpu_intervals', 'repeat_matched_ab']),
    ('shader_compile', ['verify_build_identity', 'compare_reference_output', 'recheck_validation',
                        'verify_gpu_intervals', 'repeat_matched_ab']),
    ('driver', ['compare_reference_output', 'recheck_validation', 'verify_gpu_intervals',
                'replay_trace_summary', 'repeat_matched_ab']),
    ('loader', ['compare_reference_output', 'recheck_validation', 'verify_gpu_intervals', 'repeat_matched_ab']),
    ('collector', ['verify_gpu_intervals', 'replay_trace_summary', 'repeat_matched_ab']),
    ('trace_sql', ['replay_trace_summary', 'repeat_matched_ab']),
    ('trace_schema', ['replay_trace_summary', 'repeat_matched_ab']),
    ('timestamp_scope', ['verify_gpu_intervals', 'repeat_matched_ab']),
    ('quality_scope', ['compare_reference_output', 'repeat_matched_ab']),
    ('thermal_scope', ['repeat_matched_ab']),
    ('validation_layer', ['recheck_validation', 'repeat_matched_ab']),
    ('documentation', []),
])
def test_independent_change_scope(change, expected):
    observed = plan_measurement_revalidation(BEFORE, BEFORE | {change: 'different'}, 'a' * 64)
    assert observed['ordered_checks'] == expected
    assert observed['execution'] == 'NOT_RUN'
    if change == 'documentation':
        assert observed['package_changes'] == ['documentation']
        assert {row['status'] for row in observed['claims']} == {'STILL_APPLICABLE'}


def test_unknown_changes_and_missing_thermal_identity_require_review():
    after = BEFORE | {'v22_unknown_track': 'new', 'trace_sql': 'sql-B', 'thermal_scope': None}
    result = plan_measurement_revalidation(BEFORE, after, 'a' * 64)
    assert result['unclassified_changes'] == ['v22_unknown_track']
    assert result['ordered_checks'] == ['replay_trace_summary']
    by_claim = {row['id']: row for row in result['claims']}
    assert by_claim['build_identity']['status'] == 'INSUFFICIENT_ASSOCIATION'
    assert by_claim['trace_summary']['status'] == 'REVALIDATE'
    assert by_claim['ab_decision']['missing_identities'] == ['thermal_scope']
    assert all(row['manual_review_required'] for row in result['claims'])


def test_cli_preserves_referenced_evidence(tmp_path):
    evidence = tmp_path / 'prior.json'
    evidence.write_bytes(b'{"archived": true}\n')
    digest = hashlib.sha256(evidence.read_bytes()).hexdigest()
    change = tmp_path / 'change.json'
    change.write_text(json.dumps({'before': BEFORE, 'after': BEFORE | {'trace_sql': 'sql-B'},
                                  'evidence_sha256': digest}), encoding='utf-8')
    cli = Path(__file__).resolve().parents[1] / 'tools/delivery19.py'
    result = json.loads(subprocess.check_output([sys.executable, str(cli), 'measurement-revalidate', str(change)]))
    assert result['scope'] == 'MEASUREMENT_REVALIDATION_PLAN_V22'
    assert result['ordered_checks'] == ['replay_trace_summary', 'repeat_matched_ab']
    assert all(row['evidence_sha256'] == digest for row in result['claims'])
    assert hashlib.sha256(evidence.read_bytes()).hexdigest() == digest


def test_v21_does_not_acquire_v22_identity_semantics():
    claims = [{'id': 'compiled', 'depends_on': ['shader_compile'], 'checks': ['compile'],
               'evidence_sha256': 'b' * 64}]
    result = plan_revalidation({'shader_compile': 'fixed'}, {'shader_compile': 'fixed', 'trace_sql': 'v2'}, claims)
    assert result['unclassified_changes'] == ['trace_sql']
    assert result['claims'][0]['status'] == 'INSUFFICIENT_ASSOCIATION'


def test_v22_refuses_structured_or_boolean_identity():
    with pytest.raises(ValueError, match='timestamp_scope'):
        plan_measurement_revalidation(BEFORE, BEFORE | {'timestamp_scope': True}, 'c' * 64)


def test_trace_sql_is_irrelevant_to_native_timestamps():
    result = plan_measurement_revalidation(BEFORE, BEFORE | {'trace_sql': 'sql-B'}, 'a' * 64,
                                           profile='native-timestamps')
    assert result['ordered_checks'] == []
    assert {row['id'] for row in result['claims']} == {
        'build_identity', 'content_equivalence', 'validation', 'gpu_intervals', 'ab_decision',
    }
    assert {row['status'] for row in result['claims']} == {'STILL_APPLICABLE'}

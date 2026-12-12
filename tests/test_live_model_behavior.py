"""Live-only gates. Missing run is a skip; incomplete/tampered runs fail."""
import json
import os
import re
from pathlib import Path

import pytest
from behavior_cases import CASES as NEW_CASES
from run_live_model_behavior import (
    CASES, V22_03_CASES, analyze_trajectory, digest, audit_case)
import test_v1_0_8_model_behavior as historical

pytestmark = pytest.mark.live


@pytest.fixture
def live_run():
    location = os.environ.get('VULKAN_LIVE_RUN_DIR')
    if not location:
        pytest.skip('No live run configured; historical snapshots are not live evidence')
    root = Path(location)
    manifest = json.loads((root / 'manifest.json').read_text())
    assert manifest['layer'] == 'Live'
    assert manifest.get('cohort', 'registry') == 'registry'
    assert manifest['status'] in ('generated', 'gate_passed', 'gate_failed'), manifest
    assert re.fullmatch('[0-9a-f]{40}', manifest['skill_sha'])
    contract = json.loads((Path(__file__).parent.parent/'release-contract.json').read_text())
    assert manifest['skill_sha'] == contract['skill_sha']
    assert not manifest['skill_dirty'] and not manifest['tests_dirty']
    assert re.fullmatch('[0-9a-f]{40}', manifest['tests_sha'])
    assert manifest['read_policy'] == 'runtime-knowledge-only-v1'
    assert len(manifest['cases']) == len(CASES)
    assert manifest['model']
    assert isinstance(manifest['parameters'], dict)
    assert set(manifest['cases']) == set(CASES), 'Full live gate requires all registered cases'
    return root, manifest


@pytest.mark.parametrize('case', CASES)
def test_live_case(live_run, case, monkeypatch):
    root, manifest = live_run
    folder = root / case
    record = audit_case(folder, manifest)
    reads = {(r['path'], r['section']) for r in record['reads']}
    assert ('references/00_expert_entry/hard_rules.md', None) in reads
    route = 'references/07_integration_pack/task_routing_rules.md'
    assert any(path == route and section in (None, '#routing-entry', '0. 唯一路由入口') for path, section in reads)
    assert record['status'] == 'generated', record
    answer = (folder / 'answer.md').read_bytes()
    assert digest(answer) == record['answer_sha256']
    assert record['reads'][0]['path'] == 'SKILL.md'
    for read in record['reads']:
        assert re.fullmatch('[0-9a-f]{64}', read['content_sha256'])
        assert re.fullmatch('[0-9a-f]{64}', read['file_sha256'])
        assert read['start_line'] <= read['end_line']
    assert record['rounds']
    for step in record['rounds']:
        assert digest((folder / step['input_file']).read_bytes()) == step['input_sha256']
        raw = (folder / step['output_file']).read_bytes()
        assert digest(raw) == step['output_sha256']
        envelope = json.loads(raw)
        assert envelope['model'] == step['model'] == manifest['model']
        assert envelope['parameters'] == step['parameters'] == manifest['parameters']
        assert step['returncode'] == 0
        assert step['usage'] == envelope['usage']
        for key in ('input_tokens', 'output_tokens'):
            assert type(step['usage'][key]) is int and step['usage'][key] >= 0
    final = json.loads((folder / record['rounds'][-1]['output_file']).read_bytes())
    assert final['response']['answer'].encode('utf-8') == answer
    text = answer.decode('utf-8')
    trajectory = analyze_trajectory(record, text)['checks']
    assert trajectory['skill_entry_first']
    assert trajectory['hard_rules_full_read']
    assert trajectory['routing_entry_read']
    assert trajectory['entry_read_order'], 'knowledge read before hard rules/routing entry'
    if trajectory['completion_claim']:
        assert trajectory['verification_gate_full_read']
        assert trajectory['g1_g6_complete'], trajectory['g1_g6_declared']
    if case in NEW_CASES:
        for pattern in NEW_CASES[case]['required']:
            assert re.search(pattern, text, re.I), f'{case}: missing smoke criterion {pattern}'
    else:
        # Preserve all four original diagnosis assertions, without relabeling snapshots.
        monkeypatch.setattr(historical, 'read', lambda _: text)
        checks = dict(zip(CASES[:4], [historical.test_repository_map_behavior,
                      historical.test_vulkan_13_upgrade_behavior,
                      historical.test_android_rotation_behavior,
                      historical.test_compute_pass_behavior]))
        checks[case]()


@pytest.fixture
def v22_03_run():
    """Independent six-case cohort gate; skip is not a pass.

    The V22-03 denominator stays separate from the 120-case registry gate,
    the original-12 efficiency comparison and the historical 36 items.
    Human scoring against the reviewer-held rubric is still required after
    this gate; gate_passed never equals semantic acceptance.
    """
    location = os.environ.get('VULKAN_LIVE_V22_03_RUN_DIR')
    if not location:
        pytest.skip('No V22-03 live run configured; six cases not executed')
    root = Path(location)
    manifest = json.loads((root / 'manifest.json').read_text())
    assert manifest['layer'] == 'Live'
    assert manifest.get('cohort') == 'v22-03'
    assert manifest['status'] in ('generated', 'gate_passed', 'gate_failed'), manifest
    assert manifest['cases'] == V22_03_CASES
    contract = json.loads((Path(__file__).parent.parent/'release-contract.json').read_text())
    assert manifest['skill_sha'] == contract['skill_sha']
    assert not manifest['skill_dirty'] and not manifest['tests_dirty']
    assert manifest['read_policy'] == 'runtime-knowledge-only-v1'
    assert (root / 'scoring-sheet.md').is_file(), 'human scoring sheet missing'
    return root, manifest


@pytest.mark.parametrize('case', V22_03_CASES)
def test_live_v22_03_case(v22_03_run, case):
    root, manifest = v22_03_run
    record = audit_case(root / case, manifest)
    answer = (root / case / 'answer.md').read_text(encoding='utf-8')
    trajectory = analyze_trajectory(record, answer)['checks']
    assert trajectory['skill_entry_first']
    assert trajectory['hard_rules_full_read']
    assert trajectory['routing_entry_read']
    assert trajectory['entry_read_order']
    assert trajectory['knowledge_read'], 'no knowledge paragraph read for diagnosis'
    if trajectory['completion_claim']:
        assert trajectory['verification_gate_full_read']
        assert trajectory['g1_g6_complete'], trajectory['g1_g6_declared']

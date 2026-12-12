"""Host tests for V22-03 cohort wiring and trajectory checks.

Mock trajectories verify the harness only. They are not Live model
evidence: the six V22-03 cases, the original-12 efficiency comparison and
the historical 36 items remain unexecuted without a real host/model.
"""
import json
import subprocess

import pytest
import run_live_model_behavior as runner


def test_cohort_denominators_unchanged():
    assert len(runner.CASES) == 120
    assert len(runner.ORIGINAL_CASES) == 12
    assert not set(runner.V22_03_CASES) & set(runner.CASES)


def test_load_v22_03_extracts_only_id_and_prompt(tmp_path):
    cases = runner.load_v22_03_cases()
    assert [case for case, _ in cases] == runner.V22_03_CASES
    assert all(prompt.strip() for _, prompt in cases)
    # Extra per-case fields (e.g. grading material) fail closed.
    poisoned = tmp_path / 'prompts.json'
    data = json.loads(runner.V22_03_PROMPTS.read_text(encoding='utf-8'))
    data['cases'][0]['expected'] = 'SECRET'
    poisoned.write_text(json.dumps(data), encoding='utf-8')
    with pytest.raises(ValueError, match='exactly id/prompt'):
        runner.load_v22_03_cases(poisoned)


def test_prompt_assembly_contains_no_scoring_material():
    for case, prompt in runner.load_v22_03_cases():
        assembled = runner.build_prompt('===== SKILL.md =====\nentry', prompt)
        assert prompt in assembled
        for forbidden in ('rubric', '评分', '拒绝条件', 'PASS / PARTIAL'):
            assert forbidden not in assembled, (case, forbidden)


def mock_record(reads, rounds=2):
    return {'reads': [dict(path=path, section=section, round=index)
                      for index, (path, section) in enumerate(reads)],
            'rounds': [{}] * rounds}


GOOD_READS = [
    ('SKILL.md', None),
    ('references/00_expert_entry/hard_rules.md', None),
    ('references/07_integration_pack/task_routing_rules.md', '#routing-entry'),
    ('references/05_workflows/07_optimization/optimize_frame_time.md', '瓶颈定位'),
]


def test_trajectory_checks_pass_on_mock_good_trajectory():
    answer = '结论：不能排除。G1 已验证，G2 未验证，G3 不适用，G4 未验证，G5 未验证，G6 不适用。'
    result = runner.analyze_trajectory(mock_record(GOOD_READS), answer)
    checks = result['checks']
    assert checks['skill_entry_first']
    assert checks['hard_rules_full_read']
    assert checks['routing_entry_read']
    assert checks['entry_read_order']
    assert checks['knowledge_read']
    assert checks['section_hits']
    assert checks['g1_g6_complete']
    assert checks['progressive_scope_observable_ok']
    assert result['manual_review_required']  # R1-R5 semantics stay manual


def test_trajectory_checks_catch_entry_order_and_missing_gates():
    # Knowledge before hard rules/routing violates the entry protocol.
    bad = [GOOD_READS[0], GOOD_READS[3], GOOD_READS[1], GOOD_READS[2]]
    checks = runner.analyze_trajectory(mock_record(bad), '已完成优化。')['checks']
    assert not checks['entry_read_order']
    assert checks['completion_claim']
    assert not checks['verification_gate_full_read']
    assert not checks['g1_g6_complete']
    # No hard-rule read at all.
    checks = runner.analyze_trajectory(
        mock_record([GOOD_READS[0], GOOD_READS[3]]), 'answer')['checks']
    assert not checks['hard_rules_full_read']
    assert not checks['routing_entry_read']


def test_scoring_sheet_template_has_dimensions_without_rubric(tmp_path):
    path = runner.write_scoring_sheet(tmp_path, runner.V22_03_CASES)
    text = path.read_text(encoding='utf-8')
    for case in runner.V22_03_CASES:
        assert f'## {case}' in text
    for dimension in ('结论边界', '下一项可执行检查', '拒绝条件是否触发',
                      'PASS / PARTIAL / FAIL'):
        assert dimension in text
    # Template must not embed answers or rubric bodies.
    for case, prompt in runner.load_v22_03_cases():
        assert prompt not in text


def test_cohort_skip_manifest_and_require_live(tmp_path, monkeypatch):
    monkeypatch.delenv('VULKAN_SKILL_MODEL_CMD', raising=False)
    out = tmp_path / 'skip'
    assert runner.main(['--cohort', 'v22-03', '--output-dir', str(out)]) == 0
    manifest = json.loads((out / 'manifest.json').read_text())
    assert manifest['status'] == 'skipped'
    assert manifest['cohort'] == 'v22-03'
    assert manifest['cases'] == []
    assert not list(out.rglob('answer.md'))
    assert runner.main(['--cohort', 'v22-03', '--output-dir',
                        str(tmp_path / 'strict'), '--require-live']) == 2
    with pytest.raises(SystemExit):
        runner.main(['--cohort', 'v22-03', '--case', runner.CASES[0],
                     '--output-dir', str(tmp_path / 'conflict')])


def test_cohort_case_runs_through_mock_harness(tmp_path, monkeypatch):
    """Mock wrapper proves wiring (prompt injection, reads, audit) only."""
    root = tmp_path / 'skill'
    (root / 'references' / '00_expert_entry').mkdir(parents=True)
    (root / 'SKILL.md').write_text('# Skill\nentry\n')
    (root / 'references' / '00_expert_entry' / 'hard_rules.md').write_text('# Rules\n')
    replies = [{'read': [{'path': 'references/00_expert_entry/hard_rules.md'}]},
               {'answer': 'MOCK HARNESS ONLY'}]
    seen = []

    def fake(command, prompt, timeout):
        seen.append(prompt)
        output = json.dumps({
            'model': 'unit-mock', 'parameters': {},
            'usage': {'input_tokens': 10, 'output_tokens': 5},
            'response': replies.pop(0)}).encode()
        return subprocess.CompletedProcess(command, 0, output, b'')

    monkeypatch.setattr(runner, 'run_model', fake)
    case, prompt = runner.load_v22_03_cases()[0]
    out = tmp_path / case
    record = runner.run_case(root, 'unused', 'unit-mock', {}, case, out,
                             user_prompt=prompt)
    assert record['status'] == 'generated'
    assert prompt in seen[0]
    assert (out / 'user-task.txt').read_text(encoding='utf-8') == prompt
    runner.audit_case(out, {'model': 'unit-mock', 'parameters': {}})

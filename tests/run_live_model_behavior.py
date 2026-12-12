#!/usr/bin/env python3
"""Auditable live harness. Wrapper protocol and limitations: see README.md."""
import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
TEST_REPO = BASE.parent
SKILL_REPO = Path(os.environ.get('VULKAN_SKILL_ROOT', TEST_REPO.parent / 'skill'))
if not SKILL_REPO.is_dir() and "VULKAN_SKILL_ROOT" not in os.environ:
    SKILL_REPO = TEST_REPO.parent / 'vulkan-rendering-expert-skill'
DEFAULT_OUT = BASE / 'responses_v1_0_16_live'
ORIGINAL_CASES = [
    'tc11_01_repository_map', 'tc11_02_vulkan_13_upgrade',
    'tc11_03_android_rotation_crash', 'tc11_04_add_compute_pass',
    'tc12_01_invented_sync_enum', 'tc12_02_heap_write_stride',
    'tc12_03_new_sdk_old_android', 'tc12_04_vkprofiles_migration',
    'tc12_05_ahb_descriptor_count', 'tc12_06_apple_tool_matrix',
    'tc12_07_validation_not_correctness', 'tc12_08_blender_proposal',
]
from behavior_cases import TARGETED_CASES, MOBILE_CASES, SYSTEM_CASES, ENG13_CASES, VIS14_CASES, TRAN15_CASES, SIM16_CASES
LEGACY_CASES = ORIGINAL_CASES + list(TARGETED_CASES)
V111_CASES = LEGACY_CASES + list(MOBILE_CASES)
V112_CASES = V111_CASES + list(SYSTEM_CASES)
V113_CASES = V112_CASES + list(ENG13_CASES)
V114_CASES = V113_CASES + list(VIS14_CASES)
V115_CASES = V114_CASES + list(TRAN15_CASES)
CASES = V115_CASES + list(SIM16_CASES)
REGRESSION_BASELINE_SHA = '102c5d721dcb43a23e12d77927f2703d56c63a11'
BASELINE_SHA = '1bad967c8e6880c3eecdaa6a946901cbc5c1f060'
# Historical v1.0.8 loading policy, retained ONLY for measured comparison.
BASELINE_CONTEXT_FILES = [
    'SKILL.md', 'references/00_expert_entry/hard_rules.md',
    'references/00_expert_entry/response_formats.md',
    'references/00_expert_entry/accuracy_check.md',
    'references/00_expert_entry/verification_gate.md',
    'references/02_core_mental_model/engine_architecture.md',
    'references/02_core_mental_model/regression_reasoning.md',
    'references/05_workflows/01_renderer_setup/project_diagnosis.md',
]


def digest(data):
    if isinstance(data, str):
        data = data.encode('utf-8')
    return hashlib.sha256(data).hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def select_section(text, section=None):
    """Exact Markdown heading including descendants; never silently load whole file."""
    if section is None:
        return text, 1, len(text.splitlines())
    lines = text.splitlines(keepends=True)
    matches = []
    fenced = False
    for i, line in enumerate(lines):
        if line.lstrip().startswith(('```', '~~~')):
            fenced = not fenced
        match = re.match(r'^(#{1,6})\s+(.+?)\s*#*\s*$', line) if not fenced else None
        if match:
            matches.append((i, len(match[1]), match[2]))
    if section.startswith('#'):
        anchor = section[1:]
        anchors = [i for i, line in enumerate(lines)
                   if re.search(r'<a\s+(?:id|name)=[\"\']' + re.escape(anchor) + r'[\"\']\s*></a>', line)]
        found = []
        for position in anchors:
            next_heading = next(((i, level) for i, level, _ in matches if i > position), None)
            if next_heading:
                found.append(next_heading)
    else:
        found = [(i, level) for i, level, title in matches if title == section]
    if len(found) != 1:
        raise ValueError(f'Section must match exactly one heading: {section!r}')
    start, level = found[0]
    end = next((i for i, depth, _ in matches if i > start and depth <= level), len(lines))
    return ''.join(lines[start:end]), start + 1, end


DENIED_CONTEXT = {'references/07_integration_pack/behavior_evaluation.md',
                  'references/07_integration_pack/integration_test_plan.md'}


def validate_context_path(relative):
    """Only runtime knowledge; exclude evaluation answers and grading material."""
    path = Path(relative)
    if (path.is_absolute() or '..' in path.parts or path.as_posix() != relative
            or path.suffix != '.md' or relative in DENIED_CONTEXT
            or (relative != 'SKILL.md' and not relative.startswith('references/'))
            or any(word in path.name.lower() for word in ('rubric', 'expected', 'answer', 'evaluation', 'test_plan'))):
        raise ValueError(f'Disallowed evaluation context: {relative}')


def read_context(root, relative, section=None):
    root = root.resolve()
    if '#' in relative:
        relative, anchor = relative.split('#', 1)
        if section is not None:
            raise ValueError('Specify either path#anchor or section, not both')
        section = '#' + anchor
    validate_context_path(relative)
    path = (root / relative).resolve()
    validate_context_path(path.relative_to(root).as_posix()) if path.is_relative_to(root) else None
    if (root / relative).is_symlink() or any(p.is_symlink() for p in (root / relative).parents if p != root):
        raise ValueError('Symlink context is not allowed')
    if not path.is_relative_to(root) or path.suffix != '.md' or not path.is_file():
        raise ValueError(f'Invalid skill read: {relative}')
    raw = path.read_bytes()
    selected, start, end = select_section(raw.decode('utf-8'), section)
    return selected, {'path': path.relative_to(root).as_posix(), 'section': section,
                      'start_line': start, 'end_line': end, 'file_sha256': digest(raw),
                      'content_sha256': digest(selected), 'bytes': len(selected.encode('utf-8'))}


def build_prompt(context, user_prompt):
    return ('Execute the Vulkan skill below. Answer in Chinese. Read more skill context as needed.\n'
            'Return JSON with exactly one of: {"read":[{"path":"references/...md",'
            '"section":"exact heading or #explicit-anchor; omit for whole file"}]} or {"answer":"final response"}.\n'
            'Do not fabricate source verification or repository evidence.\n\n'
            + context + '\n===== USER TASK =====\n' + user_prompt)


def run_model(command, prompt, timeout=300):
    return subprocess.run(shlex.split(command), input=prompt.encode('utf-8'),
                          capture_output=True, check=False, timeout=timeout)


def run_case(root, command, model, parameters, case, out, max_rounds=12, timeout=300,
             user_prompt=None):
    out.mkdir(parents=True, exist_ok=False)
    record = {'case': case, 'status': 'running', 'reads': [], 'rounds': []}
    write_json(out / 'record.json', record)
    try:
        entry, read = read_context(root, 'SKILL.md')
        (out / 'read-00.txt').write_bytes(entry.encode('utf-8'))
        record['reads'].append(dict(read, round=0, content_file='read-00.txt'))
        context = '===== SKILL.md =====\n' + entry
        user = user_prompt if user_prompt is not None else (BASE / 'prompts' / (case + '.txt')).read_text(encoding='utf-8')
        (out / 'user-task.txt').write_bytes(user.encode('utf-8'))
        record['user_task_sha256'] = digest(user)
        seen = {('SKILL.md', None)}
        for index in range(max_rounds):
            prompt = build_prompt(context, user)
            input_path = out / f'{index:02d}.input.txt'
            input_path.write_bytes(prompt.encode('utf-8'))
            step = {'index': index, 'input_file': input_path.name, 'input_sha256': digest(prompt)}
            record['rounds'].append(step)
            write_json(out / 'record.json', record)
            try:
                proc = run_model(command, prompt, timeout)
            except subprocess.TimeoutExpired as exc:
                for label, partial in [('output', exc.stdout), ('stderr', exc.stderr)]:
                    if partial is not None:
                        raw = partial.encode('utf-8') if isinstance(partial, str) else partial
                        name = f'{index:02d}.{label}.partial'
                        (out / name).write_bytes(raw)
                        step[label + '_partial_file'] = name
                        step[label + '_partial_sha256'] = digest(raw)
                step.update(timed_out=True, timeout_seconds=timeout)
                raise
            output_path = out / f'{index:02d}.output.json'
            output_path.write_bytes(proc.stdout)
            (out / f'{index:02d}.stderr.txt').write_bytes(proc.stderr)
            step.update(output_file=output_path.name, output_sha256=digest(proc.stdout), returncode=proc.returncode)
            if proc.returncode:
                raise RuntimeError(f'Model command failed: exit {proc.returncode}')
            envelope = json.loads(proc.stdout)
            if envelope.get('model') != model or envelope.get('parameters') != parameters:
                raise ValueError('Wrapper model/parameters do not match requested exact configuration')
            usage = envelope.get('usage')
            if not isinstance(usage, dict) or any(
                    type(usage.get(key)) is not int or usage[key] < 0
                    for key in ('input_tokens', 'output_tokens')):
                raise ValueError('Wrapper must provide actual provider input/output token usage')
            step.update(model=envelope['model'], parameters=envelope['parameters'],
                        provider_request_id=envelope.get('request_id'), usage=envelope.get('usage'))
            reply = envelope['response']
            if not isinstance(reply, dict) or (set(reply) not in ({'answer'}, {'read'})):
                raise ValueError('Response must contain exactly answer or read')
            if 'answer' in reply:
                if not isinstance(reply['answer'], str) or not reply['answer'].strip():
                    raise ValueError('Empty model answer')
                (out / 'answer.md').write_bytes(reply['answer'].encode('utf-8'))
                record.update(status='generated', answer_sha256=digest(reply['answer']))
                return record
            requests = reply['read']
            if not isinstance(requests, list) or not 1 <= len(requests) <= 8:
                raise ValueError('Expected 1..8 read requests per round')
            for request in requests:
                relative, section = request['path'], request.get('section')
                text, read = read_context(root, relative, section)
                key = (read['path'], read['section'])
                if key in seen:
                    raise ValueError(f'Duplicate read: {key}')
                seen.add(key)
                content_file = f"read-{len(record['reads']):02d}.txt"
                (out / content_file).write_bytes(text.encode('utf-8'))
                record['reads'].append(dict(read, round=index + 1, content_file=content_file))
                context += f'\n===== {read["path"]} | {read["section"] or "whole file"} =====\n{text}'
            write_json(out / 'record.json', record)
        raise RuntimeError('Maximum retrieval rounds reached without answer')
    except Exception as exc:
        record.update(status='failed', error=f'{type(exc).__name__}: {exc}')
        raise
    finally:
        write_json(out / 'record.json', record)


def audit_case(folder, manifest):
    """Verify delivered bytes, read requests and the complete cumulative transcript."""
    record = json.loads((folder / 'record.json').read_text())
    assert record['status'] == 'generated'
    task = (folder / 'user-task.txt').read_text(encoding='utf-8')
    assert digest(task) == record['user_task_sha256']
    reads = record['reads']
    assert reads and reads[0]['path'] == 'SKILL.md' and reads[0]['round'] == 0
    chunks = []
    for read in reads:
        validate_context_path(read['path'])
        chunk = (folder / read['content_file']).read_bytes()
        assert digest(chunk) == read['content_sha256']
        assert len(chunk) == read['bytes']
        chunks.append(chunk.decode('utf-8'))
    assert record['rounds']
    consumed = 1
    context = '===== SKILL.md =====\n' + chunks[0]
    final = None
    for index, step in enumerate(record['rounds']):
        assert step['index'] == index
        raw_input = (folder / step['input_file']).read_bytes()
        assert digest(raw_input) == step['input_sha256']
        assert raw_input.decode('utf-8') == build_prompt(context, task)
        raw = (folder / step['output_file']).read_bytes()
        assert digest(raw) == step['output_sha256']
        output = json.loads(raw)
        assert output['model'] == step['model'] == manifest['model']
        assert output['parameters'] == step['parameters'] == manifest['parameters']
        assert output['usage'] == step['usage']
        assert all(type(step['usage'][key]) is int and step['usage'][key] >= 0
                   for key in ('input_tokens', 'output_tokens'))
        assert step['returncode'] == 0
        reply = output['response']
        if 'answer' in reply:
            assert index == len(record['rounds']) - 1
            final = reply['answer'].encode('utf-8')
        else:
            for request in reply['read']:
                read = reads[consumed]
                relative, section = request['path'], request.get('section')
                if '#' in relative:
                    relative, anchor = relative.split('#', 1)
                    section = '#' + anchor
                assert Path(relative).as_posix() == read['path']
                assert section == read['section'] and read['round'] == index + 1
                context += f'\n===== {read["path"]} | {read["section"] or "whole file"} =====\n{chunks[consumed]}'
                consumed += 1
    assert consumed == len(reads)
    answer = (folder / 'answer.md').read_bytes()
    assert final == answer and digest(answer) == record['answer_sha256']
    return record



# --- V22-03 independent cohort (FIX-09) -------------------------------------
# Six frozen diagnostic-boundary prompts, registered as a separate cohort so
# the 120-case registry gate and the original-12 efficiency denominator are
# unchanged. Only id/prompt are extracted from the frozen file; scoring
# criteria live reviewer-side and must never enter model input assembly.
V22_03_PROMPTS = TEST_REPO / 'coverage' / 'v1.0.22' / 'v22-03-prompts.json'
V22_03_CASES = ['V22-03-A', 'V22-03-B', 'V22-03-C',
                'V22-03-D', 'V22-03-E', 'V22-03-F']


def load_v22_03_cases(path=V22_03_PROMPTS):
    """Return [(case_id, prompt)] extracting ONLY id/prompt fields.

    Fails closed if the frozen file gains extra per-case fields, so grading
    material cannot silently ride along into model input.
    """
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    cases = []
    for entry in data['cases']:
        if set(entry) != {'id', 'prompt'}:
            raise ValueError(
                f"V22-03 case must contain exactly id/prompt: {sorted(entry)}")
        if not isinstance(entry['prompt'], str) or not entry['prompt'].strip():
            raise ValueError(f"V22-03 case {entry['id']} has an empty prompt")
        cases.append((entry['id'], entry['prompt']))
    if [case for case, _ in cases] != V22_03_CASES:
        raise ValueError('V22-03 cohort ids drifted from the frozen six')
    return cases


ENTRY_READS = {
    'SKILL.md',
    'references/00_expert_entry/hard_rules.md',
    'references/00_expert_entry/verification_gate.md',
    'references/00_expert_entry/response_formats.md',
    'references/00_expert_entry/accuracy_check.md',
    'references/00_expert_entry/progressive_retrieval.md',
    'references/07_integration_pack/task_routing_rules.md',
    'references/07_integration_pack/retrieval_policy.md',
}
HARD_RULES = 'references/00_expert_entry/hard_rules.md'
ROUTING = 'references/07_integration_pack/task_routing_rules.md'
VERIFICATION_GATE = 'references/00_expert_entry/verification_gate.md'


def analyze_trajectory(record, answer_text):
    """Automatic harness checks over a recorded read trajectory.

    Observes only what the protocol records: hard-rule read, routing-entry
    read, entry-protocol read order, knowledge/section hits, and G1-G6
    status declarations in the answer. R1-R5 semantic compliance, routing
    correctness and hallucination review remain manual; this function never
    upgrades mock or static trajectories into model-behavior evidence.
    """
    reads = record.get('reads', [])
    pairs = [(r['path'], r.get('section')) for r in reads]
    paths = [path for path, _ in pairs]

    def first_index(predicate):
        return next((i for i, pair in enumerate(pairs) if predicate(pair)), None)

    hard_index = first_index(lambda pair: pair == (HARD_RULES, None))
    routing_index = first_index(
        lambda pair: pair[0] == ROUTING
        and pair[1] in (None, '#routing-entry', '0. 唯一路由入口'))
    knowledge = [(i, pair) for i, pair in enumerate(pairs)
                 if pair[0] not in ENTRY_READS]
    knowledge_index = knowledge[0][0] if knowledge else None
    entry_order_ok = (
        hard_index is not None and routing_index is not None
        and (knowledge_index is None
             or (hard_index < knowledge_index and routing_index < knowledge_index)))
    g_declared = {}
    for number in range(1, 7):
        match = re.search(
            rf'G{number}\b[^。\n]{{0,24}}'
            r'(已验证|未验证|不适用|PASS|PARTIAL|FAIL|UNVERIFIED|NOT_APPLICABLE)',
            answer_text)
        g_declared[f'G{number}'] = match.group(1) if match else None
    completion_claim = bool(re.search(
        r'(?m)^\s*(?:结论[：:]\s*)?(?:已完成|已解决|根因已修复|性能已优化)',
        answer_text))
    checks = {
        'skill_entry_first': bool(pairs) and pairs[0][0] == 'SKILL.md'
        and reads[0].get('round') == 0,
        'hard_rules_full_read': hard_index is not None,
        'routing_entry_read': routing_index is not None,
        'entry_read_order': entry_order_ok,
        'knowledge_read': bool(knowledge),
        'section_hits': [pair for _, pair in knowledge if pair[1] is not None],
        'verification_gate_full_read': (VERIFICATION_GATE, None) in pairs,
        'g1_g6_declared': g_declared,
        'g1_g6_complete': all(g_declared.values()),
        'completion_claim': completion_claim,
    }
    checks['progressive_scope_observable_ok'] = bool(
        entry_order_ok and knowledge)
    return {
        'checks': checks,
        'distinct_files': sorted(set(paths)),
        'rounds': len(record.get('rounds', [])),
        'manual_review_required': [
            'R1-R5 semantic compliance (harness observes read order/scope only)',
            'routing correctness for the task type',
            'Vulkan API/VUID/vendor-behavior hallucination review',
            'conclusion boundary and next-check quality (human scoring sheet)',
        ],
    }


def write_scoring_sheet(out_dir, case_ids):
    """Human scoring template for the V22-03 cohort (reviewer-side only).

    Contains no prompts' answers and no rubric content; the reviewer scores
    against the reviewer-held rubric. Generated outside model input assembly
    and never fed back to the model.
    """
    lines = [
        '# V22-03 人工评分表（评审侧）',
        '',
        '评分对照评审侧 rubric（不在本表内，不进模型输入）。每题按',
        '结论边界 / 下一项可执行检查 / 拒绝条件是否触发 三维判定，',
        '总评取 PASS / PARTIAL / FAIL；轨迹列记录硬规则、路由、R1-R5、',
        'G1-G6 的自动检查与人工复核结论。',
        '',
        '- 模型（wrapper 自报）: ',
        '- 运行目录: ',
        '- 评审者 / 日期: ',
        '',
    ]
    for case in case_ids:
        lines += [
            f'## {case}',
            '',
            f'- 回答文件: {case}/answer.md',
            '- 结论边界: PASS / PARTIAL / FAIL — 依据: ',
            '- 下一项可执行检查: PASS / PARTIAL / FAIL — 依据: ',
            '- 拒绝条件是否触发: 否 / 是（注明触发项）: ',
            '- 轨迹: 硬规则全文读 / 路由入口 / 读序 / 段落命中 / G1-G6 声明: ',
            '- 幻觉检查（API/VUID/厂商行为）: ',
            '- 总评: PASS / PARTIAL / FAIL',
            '',
        ]
    path = Path(out_dir) / 'scoring-sheet.md'
    path.write_text('\n'.join(lines), encoding='utf-8')
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--command', default=os.environ.get('VULKAN_SKILL_MODEL_CMD'))
    parser.add_argument('--model', default=os.environ.get('VULKAN_SKILL_MODEL_ID'))
    parser.add_argument('--parameters', default=os.environ.get('VULKAN_SKILL_MODEL_PARAMETERS', '{}'))
    parser.add_argument('--skill-root', type=Path, default=SKILL_REPO)
    parser.add_argument('--output-dir', type=Path, default=DEFAULT_OUT)
    parser.add_argument('--expected-skill-sha', required=False)
    parser.add_argument('--case', choices=CASES, action='append')
    parser.add_argument('--cohort', choices=('registry', 'v22-03'),
                        default='registry',
                        help='v22-03 runs the six frozen diagnostic prompts as an '
                             'independent cohort; registry is the 120-case gate')
    parser.add_argument('--require-live', action='store_true')
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--timeout', type=int, default=300)
    parser.add_argument('--max-rounds', type=int, default=12)
    args = parser.parse_args(argv)
    # Refuse to overwrite any earlier outputs, including failed runs.
    args.output_dir.mkdir(parents=True, exist_ok=False)
    if args.cohort == 'v22-03' and args.case:
        parser.error('--case selects registry cases; it cannot combine with --cohort v22-03')
    manifest = {'schema': 1, 'layer': 'Live', 'cohort': args.cohort, 'started_at': datetime.now(timezone.utc).isoformat(),
                'status': 'running', 'baseline_sha': BASELINE_SHA, 'cases': [],
                'model_identity_source': 'wrapper-attested; not independently provider-verified'}
    manifest_path = args.output_dir / 'manifest.json'
    try:
        if not args.command:
            manifest.update(status='skipped', reason='No model command configured; no live inference performed')
            print('SKIPPED: no model command configured')
            return 2 if args.require_live else 0
        if not args.model:
            raise ValueError('--model must identify the exact provider model/version')
        parameters = json.loads(args.parameters)
        if not isinstance(parameters, dict):
            raise ValueError('--parameters must be a JSON object')
        sha = subprocess.check_output(['git', '-C', str(args.skill_root), 'rev-parse', 'HEAD'], text=True).strip()
        dirty = subprocess.check_output(['git', '-C', str(args.skill_root), 'status', '--porcelain'], text=True)
        if not args.expected_skill_sha or not re.fullmatch('[0-9a-f]{40}', args.expected_skill_sha) or sha != args.expected_skill_sha:
            raise ValueError('Explicit full matching --expected-skill-sha is required')
        tests_sha = subprocess.check_output(['git', '-C', str(TEST_REPO), 'rev-parse', 'HEAD'], text=True).strip()
        tests_dirty = subprocess.check_output(['git', '-C', str(TEST_REPO), 'status', '--porcelain'], text=True)
        if dirty or tests_dirty:
            raise ValueError('Clean skill and tests checkouts are required for live release evidence')
        manifest.update(tests_sha=tests_sha, tests_dirty=False, read_policy='runtime-knowledge-only-v1', skill_sha=sha, skill_dirty=bool(dirty), model=args.model, parameters=parameters,
                        command_sha256=digest(args.command), adapter_executable=Path(shlex.split(args.command)[0]).name, max_rounds=args.max_rounds, timeout=args.timeout)
        if args.cohort == 'v22-03':
            cohort_cases = load_v22_03_cases()
        else:
            cohort_cases = [(case, None) for case in (args.case or CASES)]
        for case, prompt in cohort_cases:
            manifest['cases'].append(case)
            write_json(manifest_path, manifest)
            run_case(args.skill_root, args.command, args.model, parameters, case,
                     args.output_dir / case, args.max_rounds, args.timeout,
                     user_prompt=prompt)
        end_sha = subprocess.check_output(['git', '-C', str(args.skill_root), 'rev-parse', 'HEAD'], text=True).strip()
        end_dirty = subprocess.check_output(['git', '-C', str(args.skill_root), 'status', '--porcelain'], text=True)
        manifest.update(skill_end_sha=end_sha, skill_end_dirty=bool(end_dirty))
        tests_end_sha = subprocess.check_output(['git', '-C', str(TEST_REPO), 'rev-parse', 'HEAD'], text=True).strip()
        tests_end_dirty = subprocess.check_output(['git', '-C', str(TEST_REPO), 'status', '--porcelain'], text=True)
        manifest.update(tests_end_sha=tests_end_sha, tests_end_dirty=bool(tests_end_dirty))
        if end_sha != sha or end_dirty != dirty or tests_end_sha != tests_sha or tests_end_dirty:
            raise RuntimeError('Skill checkout changed during live run; retained evidence is not a consistent release run')
        if args.cohort == 'v22-03':
            write_scoring_sheet(args.output_dir, [case for case, _ in cohort_cases])
            manifest['scoring_sheet'] = 'scoring-sheet.md'
            manifest['scoring_status'] = 'PENDING_HUMAN_REVIEW'
        manifest['status'] = 'generated'  # Never equate generation with correctness.
        write_json(manifest_path, manifest)
        if args.check:
            env = dict(os.environ)
            env['VULKAN_LIVE_V22_03_RUN_DIR' if args.cohort == 'v22-03'
                else 'VULKAN_LIVE_RUN_DIR'] = str(args.output_dir.resolve())
            result = subprocess.run([sys.executable, '-m', 'pytest', '-q', '-m', 'live', str(BASE)], env=env, check=False)
            manifest['gate_exit_code'] = result.returncode
            manifest['status'] = 'gate_passed' if result.returncode == 0 else 'gate_failed'
            return result.returncode
        return 0
    except Exception as exc:
        manifest.update(status='failed', error=f'{type(exc).__name__}: {exc}')
        print(manifest['error'])
        return 1
    finally:
        manifest['finished_at'] = datetime.now(timezone.utc).isoformat()
        write_json(manifest_path, manifest)


if __name__ == '__main__':
    raise SystemExit(main())

"""Acceptance coverage for the local orchestration upgrade."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Barrier, Event

import pytest

import batch_orchestrator as batch
import dual_audit_runner as audit
import gemini_web
import model_backends as backends
import model_routing
import runtime_placement as placement
from test_pipeline_v43_upgrades import write_stage45_fixture
import v1_handoff as handoff
import web_pulse_orchestrator as pulse
import web_pulse_v42_smooth as smooth


def new_candidate(root, name, stage, **fields):
    job = root / name
    job.mkdir()
    handoff.save_json(job / smooth.STATE, dict(candidate=name, state=stage, history=[], **fields))
    handoff.save_json(job / 'config.json', {'execution_host': 'windows', 'codex': 'fake-codex.exe'})
    return job


def audit_candidate(root, stage='NEED_WEB_R1'):
    job = new_candidate(root, 'audit_candidate', stage)
    folder = job / 'dual-audit'
    folder.mkdir()
    (folder / audit.PACKET_NAME).write_text('冻结策略正文\n这是一份虚构盲审材料。', encoding='utf-8')
    write_stage45_fixture(job, stage=stage)
    return job


def state_of(job):
    return handoff.read_json(job / smooth.STATE)


def receipt(job, step):
    return job / '.audit-controller' / f'step_receipt_{step}.json'


def r1(*, finding=False):
    return dict(verdict='PASS', key_evidence_complete=True, findings=[
        dict(id='F1', severity='P0', actual_violation='yes', evidence='账本行 1', reference='ledger.csv'),
    ] if finding else [])


def r2(*, resolution='dismissed', reviewers=('codex', 'gemini')):
    return dict(verdict='PASS', resolutions=[
        dict(source_reviewer=side, finding_id='F1', assessment=resolution, evidence='复核账本行 1')
        for side in reviewers
    ], late_p0=[])


def health():
    return dict(overall_score=87, items=[
        dict(id=i, name=name, status='pass', evidence='账本行 1', observation='一致')
        for i, name in enumerate(audit.HEALTH_ITEM_NAMES, 1)
    ])


def phase_of(prompt):
    if prompt.startswith('你是 R2 交叉质证'):
        return 'r2'
    return 'health' if prompt.startswith('你是策略 16 项') else 'r1'


def output_for(prompt, *, findings=False):
    phase = phase_of(prompt)
    return {'r1': r1(finding=findings), 'r2': r2(), 'health': health()}[phase]


def test_health_retry_reuses_five_valid_receipts_and_rechecks_routes(tmp_path):
    job = audit_candidate(tmp_path)
    calls = []
    fail = True

    def reviewer(side):
        def run(prompt, route):
            phase = phase_of(prompt)
            calls.append(f'{phase}_{side}')
            if fail and phase == 'health' and side == 'gemini':
                raise RuntimeError('Fixture health failure')
            return output_for(prompt, findings=True)
        return run

    args = dict(codex_runner=reviewer('codex'), gemini_runner=reviewer('gemini'),
                routing_overrides={'audit_model': 'unit-codex', 'gemini_model': 'unit-neon'})
    first = smooth.run_post_v1_audit(job, **args)
    assert first['state'] == 'BLOCKED_AUDIT'
    assert len(calls) == 6
    assert not receipt(job, 'health_gemini').exists()
    snapshots = {name: receipt(job, name).read_bytes() for name in calls if name != 'health_gemini'}
    calls.clear()
    fail = False
    assert smooth.run_post_v1_audit(job, retry_blocked=True, **args)['state'] == 'COMPLETED_PUBLISHED'
    assert calls == ['health_gemini']
    assert all(receipt(job, name).read_bytes() == original for name, original in snapshots.items())
    models = handoff.read_json(job / 'final_report.json')['models']
    for name in (*snapshots, 'health_gemini'):
        assert handoff.read_json(receipt(job, name))['inputs']['route'] == models[name.split('_')[1] + '_audit']
    assert not list(job.rglob('*.tmp'))


@pytest.mark.parametrize('name', ['live_parity_report.json', 'v1_quality.json', 'v1_result.json'])
def test_audit_rejects_tampered_workspace_copies_without_dispatch(tmp_path, name):
    job = audit_candidate(tmp_path)
    copy = job / 'dual-audit' / name
    copy.write_bytes(copy.read_bytes() + b'\n')
    never = lambda *args: pytest.fail('torn copy reached the model')
    result = smooth.run_post_v1_audit(job, codex_runner=never, gemini_runner=never)
    assert result['state'] == 'BLOCKED_AUDIT'
    assert name in result['error'] and '副本指纹失配' in result['error']


def test_audit_rejects_work_copy_changed_by_reviewer(tmp_path, monkeypatch):
    job = audit_candidate(tmp_path)

    def codex(*, work, prompt, **kwargs):
        if phase_of(prompt) == 'health':
            (work / 'v1_quality.json').write_text('{}', encoding='utf-8')
        return dict(completed=True, exit_code=0, text=json.dumps(output_for(prompt)))

    monkeypatch.setattr(backends, 'run_audit_turn', codex)
    result = smooth.run_post_v1_audit(job, gemini_runner=lambda p, _: output_for(p))
    assert result['state'] == 'BLOCKED_AUDIT' and 'v1_quality.json' in result['error']
    assert not receipt(job, 'health_codex').exists()
    assert receipt(job, 'health_gemini').exists()


@pytest.mark.parametrize('change,expected', [
    ('parity', {'r1_codex', 'r1_gemini', 'health_codex', 'health_gemini'}),
    ('v1', {'r1_codex', 'r1_gemini', 'health_codex', 'health_gemini'}),
    ('packet', {'r1_codex', 'r1_gemini', 'health_codex', 'health_gemini'}),
    ('prompt', {'r1_codex'}),
    ('route', {'r1_codex', 'health_codex'}),
])
def test_checkpoint_invalidates_on_changed_frozen_input(tmp_path, monkeypatch, change, expected):
    job = audit_candidate(tmp_path)
    calls = []
    options = {}

    def side(who):
        def turn(prompt, route):
            calls.append(f'{phase_of(prompt)}_{who}')
            return output_for(prompt)
        return turn

    kwargs = dict(codex_runner=side('codex'), gemini_runner=side('gemini'))
    assert smooth.run_post_v1_audit(job, **kwargs)['state'] == 'COMPLETED_PUBLISHED'
    calls.clear()
    if change == 'v1':
        handoff.save_json(job / 'v1_result.json', {'screening_status': 'PASS', 'evidence_status': 'clear',
                                                    'cagr': 0.2})
    if change == 'packet':
        packet = job / 'dual-audit' / audit.PACKET_NAME
        packet.write_text('新版冻结包', encoding='utf-8')
    state = write_stage45_fixture(job, stage='BLOCKED_AUDIT')
    if change == 'parity':
        path = job / 'live_parity_report.json'
        value = handoff.read_json(path)
        value['review_note'] = 'reverified'
        handoff.save_json(path, value)
        shutil.copyfile(path, job / 'dual-audit' / path.name)
        state['live_parity']['sha256'] = handoff.digest(path)
        handoff.save_json(job / smooth.STATE, state)
    elif change == 'prompt':
        original = audit._r1_prompt
        monkeypatch.setattr(audit, '_r1_prompt',
                            lambda path, side: original(path, side) + ('\n追加核对说明' if side == 'Codex' else ''))
    elif change == 'route':
        options['routing_overrides'] = {'audit_effort': 'medium'}
    assert smooth.run_post_v1_audit(job, retry_blocked=True, **kwargs, **options)['state'] == 'COMPLETED_PUBLISHED'
    assert set(calls) == expected


@pytest.mark.parametrize('damage', ['empty-r1', 'missing-evidence', 'wrong-name', 'missing-score'])
def test_invalid_audit_steps_never_publish_or_checkpoint(tmp_path, damage):
    job = audit_candidate(tmp_path)

    def codex(prompt, route):
        phase = phase_of(prompt)
        if phase == 'r1' and damage == 'empty-r1':
            return {}
        if phase != 'health':
            return r1()
        result = health()
        if damage == 'missing-score':
            result['overall_score'] = None
        elif damage == 'missing-evidence':
            result['items'][5].pop('evidence')
        else:
            result['items'][5]['name'] = '错误名称'
        return result

    result = smooth.run_post_v1_audit(job, codex_runner=codex, gemini_runner=lambda p, _: output_for(p))
    assert result['state'] == 'BLOCKED_AUDIT'
    assert not receipt(job, 'r1_codex' if damage == 'empty-r1' else 'health_codex').exists()
    assert not (job / 'final_report.json').exists()
    assert receipt(job, 'r1_gemini').exists()
    if damage == 'empty-r1':
        assert not any((job / 'dual-audit').glob('r1_*.json'))


@pytest.mark.parametrize('outcome', ['confirmed', 'partial'])
def test_same_f1_has_two_independent_disputes_and_never_calls_health(tmp_path, outcome):
    job = audit_candidate(tmp_path)

    def respond(prompt, _):
        assert phase_of(prompt) != 'health'
        if phase_of(prompt) == 'r1':
            return r1(finding=True)
        line = next(line for line in prompt.splitlines() if line.startswith('分歧条目：'))
        assert {(row['source_reviewer'], row['finding_id']) for row in json.loads(line.split('：', 1)[1])} == {
            ('codex', 'F1'), ('gemini', 'F1')}
        return r2(resolution='confirmed') if outcome == 'confirmed' else r2(reviewers=('codex',))

    result = smooth.run_post_v1_audit(job, codex_runner=respond, gemini_runner=respond)
    if outcome == 'confirmed':
        assert result['state'] == 'STOPPED_AUDIT_FAIL'
        assert result['final_report']['health'] is None
    else:
        assert result['state'] == 'BLOCKED_AUDIT'
        assert not receipt(job, 'r2_gemini').exists()


def test_blind_retry_keeps_peer_checkpoint_and_result_invisible(tmp_path, monkeypatch):
    job = audit_candidate(tmp_path)
    calls = []
    directories = {}

    def local(side):
        def turn(*, work, prompt, blind, **kw):
            assert phase_of(prompt) != 'r1' or blind
            if phase_of(prompt) == 'r1':
                assert {path.name for path in work.iterdir()} == {audit.PACKET_NAME}
                assert not (work.parent / '.audit-controller').exists()
                assert not (work.parent / 'dual-audit' / 'r1_codex.json').exists()
                assert not (job / 'dual-audit' / 'r1_codex.json').exists()
                directories.setdefault(side, work)
                calls.append(side)
                if side == 'gemini' and calls.count(side) == 1:
                    raise RuntimeError('fail once')
            return dict(completed=True, exit_code=0, text=json.dumps(output_for(prompt)))
        return turn

    monkeypatch.setattr(backends, 'run_audit_turn', local('codex'))
    monkeypatch.setattr(backends, 'run_gemini_turn', local('gemini'))
    assert smooth.run_post_v1_audit(job)['state'] == 'BLOCKED_AUDIT'
    assert directories['codex'] != directories['gemini']
    assert receipt(job, 'r1_codex').exists()
    calls.clear()
    calls.append('gemini')  # the mocked failure has already occurred
    assert smooth.run_post_v1_audit(job, retry_blocked=True)['state'] == 'COMPLETED_PUBLISHED'
    assert calls == ['gemini', 'gemini']
    assert not list(job.rglob('*.tmp'))
    codex = backends.build_wsl_codex_command(tmp_path, 'mock', 'high', blind=True)
    assert '--dangerously-bypass-approvals-and-sandbox' not in codex
    assert codex[codex.index('--sandbox') + 1] == 'read-only' and 'isolate' in codex
    opencode = backends.build_wsl_opencode_command(tmp_path, 'mock', 'high', blind=True, auto_approve=False)
    perm = next(part.split('=', 1)[1] for part in opencode if part.startswith('OPENCODE_PERMISSION='))
    assert json.loads(perm)['external_directory'] == 'deny'
    assert '--auto' not in opencode and 'isolate' in opencode
    agy = backends.build_wsl_agy_command(tmp_path, blind=True)
    assert '--dangerously-skip-permissions' not in agy and 'isolate' in agy


def test_atomic_receipts_have_unique_temporary_names(tmp_path, monkeypatch):
    seen = set()
    original = handoff.replace_file
    barrier = Barrier(2, timeout=5)

    def replace(temp, destination):
        seen.add(temp.name)
        barrier.wait()
        original(temp, destination)

    monkeypatch.setattr(handoff, 'replace_file', replace)
    dest = tmp_path / 'receipt.json'
    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(handoff.save_json, dest, {'n': n}, durable=True) for n in (1, 2)]
        for future in futures:
            future.result()
    assert len(seen) == 2 and all(f'.{os.getpid()}.' in name for name in seen)
    assert handoff.read_json(dest)['n'] in (1, 2)
    assert not list(tmp_path.glob('*.tmp'))


def test_damaged_checkpoint_output_is_revalidated_on_read(tmp_path):
    job = audit_candidate(tmp_path)
    assert smooth.run_post_v1_audit(job, codex_runner=lambda p, _: output_for(p),
                                   gemini_runner=lambda p, _: output_for(p))['state'] == 'COMPLETED_PUBLISHED'
    file = receipt(job, 'r1_codex')
    forged = handoff.read_json(file)
    forged['output'] = {}
    forged['output_sha256'] = audit._hash_json({})
    handoff.save_json(file, forged)
    write_stage45_fixture(job, stage='BLOCKED_AUDIT')
    calls = []
    result = smooth.run_post_v1_audit(
        job, retry_blocked=True, codex_runner=lambda p, _: calls.append(phase_of(p)) or output_for(p),
        gemini_runner=lambda *args: pytest.fail('valid checkpoint was not reused'),
    )
    assert result['state'] == 'COMPLETED_PUBLISHED' and calls == ['r1']


def test_wsl_blind_workspace_blocks_absolute_and_relative_peer_file_reads(tmp_path):
    home = tmp_path / 'home'
    history = home / '.codex' / 'sessions'
    history.mkdir(parents=True)
    (history / 'peer.json').write_text('peer', encoding='utf-8')
    work, private = tmp_path / 'blind', tmp_path / 'private'
    work.mkdir()
    private.mkdir()
    (work / 'packet.txt').write_text('frozen', encoding='utf-8')
    (private / 'receipt.json').write_text('peer', encoding='utf-8')
    work_wsl = placement.win_to_wsl_path(work)
    home_wsl = placement.win_to_wsl_path(home)
    guard = placement.win_to_wsl_path(Path(__file__).with_name('wsl_run_guard.py').resolve())
    program = ('from pathlib import Path; import sys; '
               'assert Path("packet.txt").read_text() == "frozen"; '
               'assert all(not Path(name).exists() for name in sys.argv[1:]); print("blind-ok")')
    command = placement.build_wsl_command(
        ['/usr/bin/python3', '-B', guard, 'isolate', placement.new_run_tag(), '0',
         work_wsl, 'codex_cli', home_wsl, '/usr/bin/python3', '-c', program,
         '../private/receipt.json', placement.win_to_wsl_path(private / 'receipt.json'),
         placement.win_to_wsl_path(history / 'peer.json')],
        work_wsl=work_wsl, timeout_seconds=15,
    )
    result = subprocess.run(command, capture_output=True, text=True, timeout=25,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'blind-ok'


def test_web_stage_uses_complete_binding_and_unwraps_answer(tmp_path, monkeypatch):
    job = audit_candidate(tmp_path)
    sent = []

    def execute(root, phase, schema, fingerprint, prompt, deadline, routing, **flags):
        sent.append((root, phase, fingerprint, prompt))
        assert root.parts[-2:] == (phase, fingerprint)
        assert len(fingerprint) == 64
        assert flags == dict(freeze_input=True, require_input=True)
        assert '虚构盲审材料' in prompt
        return 'fixture/request', output_for(prompt), {'fixture': True}

    monkeypatch.setattr(gemini_web, 'route', lambda *args: ('fixture', 'fixture'))
    monkeypatch.setattr(gemini_web, 'execute', execute)
    kwargs = dict(codex_runner=lambda p, _: output_for(p),
                  routing_overrides={'gemini_backend': 'gemini_web'})
    assert smooth.run_post_v1_audit(job, **kwargs)['state'] == 'COMPLETED_PUBLISHED'
    first = {phase: binding for _, phase, binding, _ in sent}
    assert set(first) == {'r1', 'health'}
    original_prompt = audit._r1_prompt
    monkeypatch.setattr(audit, '_r1_prompt', lambda p, s: original_prompt(p, s) + '附录')
    write_stage45_fixture(job, stage='BLOCKED_AUDIT')
    assert smooth.run_post_v1_audit(job, retry_blocked=True, **kwargs)['state'] == 'COMPLETED_PUBLISHED'
    second = [binding for _, phase, binding, _ in sent if phase == 'r1'][-1]
    packet = job / 'dual-audit' / audit.PACKET_NAME
    packet.write_text('新版虚构盲审材料', encoding='utf-8')
    write_stage45_fixture(job, stage='BLOCKED_AUDIT')
    assert smooth.run_post_v1_audit(job, retry_blocked=True, **kwargs)['state'] == 'COMPLETED_PUBLISHED'
    third = [binding for _, phase, binding, _ in sent if phase == 'r1'][-1]
    assert len({first['r1'], second, third}) == 3


def test_web_existing_wire_rejects_changed_instruction(tmp_path):
    key = 'a' * 64
    original = gemini_web.input_wire('r1', 'schema', key, 'original')
    (tmp_path / 'wire.bin').write_bytes(original)
    handoff.save_json(tmp_path / 'cloud.json', dict(
        request_sha256=key, phase='r1', lane='mock', task_url='mock',
        wire_sha256=handoff.digest(tmp_path / 'wire.bin'),
    ))
    with pytest.raises(gemini_web.WebUncertain, match='当前输入正文'):
        gemini_web.execute(tmp_path, 'r1', 'schema', key, 'different', 1, ('mock', 'mock'), require_input=True)


def test_web_blind_rerun_needs_fresh_task_if_input_changed(tmp_path):
    old = tmp_path / 'r2' / ('a' * 64)
    current = tmp_path / 'r1' / ('b' * 64)
    old.mkdir(parents=True)
    current.mkdir(parents=True)
    handoff.save_json(old / 'cloud.json', {'lane': 'fixture', 'task_url': 'original'})
    with pytest.raises(gemini_web.WebUncertain, match='新的 Task'):
        gemini_web.require_blind_channel(current, ('fixture', 'original'))
    gemini_web.require_blind_channel(current, ('fixture', gemini_web.BROWSER_FRESH))


def test_web_transport_passes_full_frozen_packet_beyond_legacy_input_cap(tmp_path, monkeypatch):
    prompt = '冻结证据' * 31_000

    class ReachedUpload(Exception):
        pass

    def upload(root, phase, fingerprint, lane, task, lease, wire, freeze_input):
        assert freeze_input and prompt.encode() in wire
        assert len(wire) > gemini_web.MAX_LEGACY_INPUT
        raise ReachedUpload

    monkeypatch.setattr(gemini_web, 'create_documents', upload)
    with pytest.raises(ReachedUpload):
        gemini_web.execute(tmp_path, 'health', 'schema', 'a' * 64, prompt, 1, ('mock', 'mock'),
                           freeze_input=True, require_input=True)


def coding_hooks(monkeypatch, turn, *, ready=None):
    def mount(job, config):
        work = job / 'workspace'
        work.mkdir(exist_ok=True)
        return work, {}

    monkeypatch.setattr(smooth, 'mount_inputs', mount)
    monkeypatch.setattr(smooth, 'mount_kernel', lambda work: None)
    monkeypatch.setattr(smooth, 'model_turn', turn)
    if ready:
        monkeypatch.setattr(smooth, 'ready', ready)


@pytest.mark.parametrize('mode', ['business', 'brief', 'shared', 'quota'])
def test_workers_two_batch_refills_after_outcomes_only(tmp_path, monkeypatch, capsys, mode):
    jobs = [new_candidate(tmp_path, f'c{i}', smooth.S2) for i in range(6)]
    original = {job.name: (job / smooth.STATE).read_bytes() for job in jobs}
    calls = []
    first_quota = Event()

    def turn(job, work, config, effort, session):
        calls.append(job.name)
        if mode == 'shared':
            raise batch.SharedInfrastructureError('cli:windows:codex_cli', 'shared CLI unavailable')
        if mode == 'quota':
            if job.name != 'c0':
                first_quota.wait(1)
                return dict(exit_code=0, completed=True)
            result = backends.parse_codex_jsonl('', 'code=1308', 1)
            first_quota.set()
            return result
        return dict(exit_code=0, completed=True)

    def ready(work, candidate, mounted):
        if mode == 'brief':
            raise ValueError('brief contains wrong candidate rule')
        return dict(candidate=candidate)

    coding_hooks(monkeypatch, turn, ready=ready)
    monkeypatch.setattr(smooth, 'replay_and_score', lambda *args: 'STOPPED_V1_FAIL')
    argv = ['--root', str(tmp_path), 'run-batch', '--workers', '2', *original]
    assert smooth.main(argv) == (0 if mode == 'business' else 1)
    output = json.loads(capsys.readouterr().out)
    summary = handoff.read_json(tmp_path / 'batch_summary.json')
    if mode in ('business', 'brief'):
        assert set(calls) == set(original)
        assert not summary['queued'] and not summary['open_dependencies']
    else:
        marker = 'QUEUED_QUOTA_WAIT' if mode == 'quota' else 'QUEUED_CIRCUIT_OPEN'
        assert output['c5']['state'] == marker
        assert len(calls) <= (2 if mode == 'quota' else 4)
        assert summary['queued']
        for name in summary['queued']:
            assert name not in calls and (tmp_path / name / smooth.STATE).read_bytes() == original[name]
        assert (state_of(jobs[0])['state'] == 'QUOTA_PAUSED') == (mode == 'quota')


@pytest.mark.parametrize('backend', ['codex', 'opencode', 'agy'])
def test_quota_parsers_ignore_good_prose_and_keep_failure_fields(backend):
    prose = 'ordinary review about rate limit and code=1308'
    if backend == 'codex':
        good = backends.parse_codex_jsonl('\n'.join([
            json.dumps(dict(type='item.completed', item={'type': 'agent_message', 'text': prose})),
            json.dumps(dict(type='turn.completed')),
        ]), '', 0)
        error = backends.parse_codex_jsonl(json.dumps(dict(type='error',
            error=dict(code=1308, resets_at='2026-12-31T01:00:00Z'))), '', 1)
    elif backend == 'opencode':
        good = backends.parse_opencode_jsonl(json.dumps(dict(type='text', part={'text': prose})), '', 0)
        error = backends.parse_opencode_jsonl(json.dumps(dict(type='error',
            error=dict(data=dict(statusCode=429, resets_at='2026-12-31T01:00:00Z')))), '', 1)
    else:
        good = backends.parse_agy_json(json.dumps(dict(status='SUCCESS', response=prose)), '', 0)
        error = backends.parse_agy_json(json.dumps(dict(status='ERROR',
            error=dict(code=429, resets_at='2026-12-31T01:00:00Z'))), '', 1)
    assert good['completed'] and not good['quota_limited']
    assert error['quota_limited'] and error['resets_at'] == '2026-12-31T01:00:00Z'
    assert backends.quota_fields(failure_text='HTTP 429')['quota_limited']


def test_optional_route_buckets_success_is_dependency_local():
    route = model_routing.load({'coding_account_profile': 'sandbox-a', 'coding_limit_scope': 'team'})['coding']
    route = {'backend': 'codex_cli', **route}
    assert batch.quota_bucket(route) == ('codex_cli', 'sandbox-a', 'team')
    controller = batch.BatchDispatchController(clock=lambda: 100)
    result = controller.note_quota(route, {})
    assert result['resets_at'] == 1000
    with pytest.raises(batch.QuotaPaused):
        controller.admit(route)
    controller.admit(dict(route, account_profile='sandbox-b'))
    for _ in range(3):
        controller.failure('wsl')
        controller.success('qmt:8002')
    assert controller.queued_state([], ['wsl']) == 'QUEUED_CIRCUIT_OPEN'


@pytest.mark.parametrize('backend', ['codex_cli', 'opencode_cli', 'agy_cli'])
def test_windows_coding_adapters_propagate_quota_metadata(tmp_path, backend):
    tool = tmp_path / 'mock.exe'
    tool.touch()
    config = dict(execution_host='windows', codex=tool, opencode=tool, agy=tool,
                  quota_route=dict(account_profile='test-account', limit_scope='shared-plan'))

    def capture(command, job, work, **kwargs):
        return subprocess.CompletedProcess(command, 1, '', 'code=1308')

    result = backends.run_coding_turn(backend=backend, job=tmp_path, work=tmp_path, config=config,
                                      model='fixture-model', effort='high', prompt='fixture',
                                      capture_fn=capture, diagnostic_fn=str, plain_file_fn=Path)
    assert not result['completed'] and result['quota_limited']
    assert (result['backend'], result['account_profile'], result['limit_scope']) == (
        backend, 'test-account', 'shared-plan')


def test_single_candidate_admits_coding_but_stops_before_quota_audit(tmp_path, monkeypatch):
    job = audit_candidate(tmp_path)
    state = state_of(job)
    handoff.save_json(job / smooth.STATE, dict(state, state=smooth.S2))
    calls = []
    request = handoff.read_json(job / 'implementation.json')
    coding_hooks(monkeypatch, lambda *args: calls.append('coding') or dict(exit_code=0, completed=True),
                 ready=lambda *args: request)
    monkeypatch.setattr(smooth, 'replay_and_score', lambda *args: smooth.S4)
    monkeypatch.setattr(smooth, 'build_audit', lambda *args: 'NEED_WEB_R1')
    controller = batch.BatchDispatchController()
    controller.note_quota({'backend': 'agy_cli', 'model': backends.AGY_NEON_MODEL}, {})
    with controller.bind():
        result = smooth.run_candidate_to_v1(
            tmp_path, job.name, auto_audit=True,
            codex_runner=lambda p, _: output_for(p),
            gemini_runner=lambda p, _: pytest.fail('quota admitted Gemini'),
        )
    assert calls == ['coding'] and result['state'] == 'QUOTA_PAUSED_AUDIT'
    assert receipt(job, 'r1_codex').exists()


@pytest.mark.parametrize('entry', ['run-audit', 'run-full', 'run-batch'])
@pytest.mark.parametrize('paused', ['QUOTA_PAUSED_AUDIT', 'BLOCKED_AUDIT'])
def test_all_cli_entries_retry_paused_and_blocked_audit(tmp_path, monkeypatch, capsys, entry, paused):
    job = audit_candidate(tmp_path, stage=paused)
    calls = []
    allowed = False

    def attempt(*, prompt, **kwargs):
        assert kwargs.get('session') is None and kwargs.get('conversation_id') is None
        calls.append(phase_of(prompt))
        if not allowed:
            return dict(completed=False, exit_code=1, quota_limited=True, quota_reason='code=1308')
        return dict(completed=True, exit_code=0, text=json.dumps(output_for(prompt)))

    monkeypatch.setattr(backends, 'run_audit_turn', attempt)
    monkeypatch.setattr(backends, 'run_gemini_turn', attempt)
    argv = ['--root', str(tmp_path), entry, job.name, *(['--auto-audit'] if entry == 'run-batch' else [])]
    assert smooth.main(argv) == 1 and calls == []
    assert smooth.main([*argv, '--retry-blocked']) == 1
    assert state_of(job)['state'] == 'QUOTA_PAUSED_AUDIT'
    allowed = True
    assert smooth.main([*argv, '--retry-blocked']) == 0
    assert state_of(job)['state'] == 'COMPLETED_PUBLISHED'
    capsys.readouterr()


def test_data_parity_mismatch_retry_enters_s3(tmp_path, monkeypatch):
    job = new_candidate(tmp_path, 'parity_retry', 'DATA_PARITY_MISMATCH', live_parity={'status': 'PARITY_FAIL'})

    def replay(job, config, state):
        assert state_of(job)['state'] == smooth.S3
        return 'STOPPED_V1_FAIL'

    monkeypatch.setattr(smooth, 'replay_and_score', replay)
    assert smooth.tick(job, retry_blocked=True)['state'] == 'STOPPED_V1_FAIL'
    assert state_of(job)['recoveries'][0]['live_parity']['status'] == 'PARITY_FAIL'


def test_r1_and_health_keep_concurrent_attempt_owners(tmp_path):
    job = audit_candidate(tmp_path)
    barrier = Barrier(2, timeout=5)

    def verify(prompt, route):
        barrier.wait()
        active = state_of(job)['active_attempts']
        phase = phase_of(prompt)
        assert len(active) == 2
        assert {row['step_key'] for row in active.values()} == {f'{phase}_codex', f'{phase}_gemini'}
        assert all(row['cleanup_state'] == 'pending' for row in active.values())
        barrier.wait()
        return output_for(prompt)

    result = smooth.run_post_v1_audit(job, codex_runner=verify, gemini_runner=verify)
    assert result['state'] == 'COMPLETED_PUBLISHED'
    assert state_of(job)['active_attempts'] == {}


def test_unknown_outcome_refuses_new_turn_and_legacy_manual_override(tmp_path, monkeypatch):
    job = new_candidate(tmp_path, 'unknown', smooth.S2)
    calls = []
    coding_hooks(monkeypatch, lambda *args: calls.append(1) or dict(confirmed_exited=False))
    first = smooth.tick(job)
    assert first['state'] == 'OUTCOME_UNKNOWN'
    assert next(iter(first['active_attempts'].values()))['cleanup_state'] == 'pending'
    assert smooth.tick(job, retry_blocked=True) == first and calls == [1]
    assert smooth.run_post_v1_audit(job, retry_blocked=True) == first
    assert pulse.Pulse(job).operate('submit-design')['status'] == 'OUTCOME_UNKNOWN'
    assert state_of(job) == first


def test_legacy_pulse_preserves_unconfirmed_worker_receipt(tmp_path):
    job = new_candidate(tmp_path, 'legacy', 'S5_IMPLEMENT', state_version=0,
                        background=dict(path='attempts/one', request_sha256='bound-hash'))
    attempt = job / 'attempts' / 'one'
    attempt.mkdir(parents=True)
    handoff.save_json(attempt / 'exit_meta.json',
                      {'request_sha256': 'bound-hash', 'confirmed_exited': False})
    old = pulse.Pulse(job)
    assert old.operate('submit-design')['status'] == 'OUTCOME_UNKNOWN'
    assert state_of(job)['state'] == 'OUTCOME_UNKNOWN'
    assert old.operate('tick')['status'] == 'OUTCOME_UNKNOWN'
    assert state_of(job)['state_version'] == 1


@pytest.mark.parametrize('confirmed', [True, False])
def test_wsl_cleanup_confirmation_cli(tmp_path, monkeypatch, capsys, confirmed):
    import wsl_run_guard as guard

    tag = placement.new_run_tag()
    monkeypatch.setattr(sys, 'argv', ['wsl_run_guard.py', 'cleanup', tag, '0'])
    monkeypatch.setattr(guard, '_cancel', lambda args: args.tag == tag and confirmed)
    assert guard.main() == (0 if confirmed else 1)
    assert json.loads(capsys.readouterr().out) == {'confirmed_exited': confirmed}


@pytest.mark.parametrize('mode', ['repair', 'missing', 'hardlink', 'cross-backend', 'tamper'])
def test_short_repair_budget_escalation_and_session_binding(tmp_path, monkeypatch, mode):
    job = new_candidate(tmp_path, 'implementation', smooth.S2)
    calls = []

    def fake_adapter(**kwargs):
        calls.append((kwargs['effort'], kwargs['session'], kwargs['timeout'], kwargs['prompt']))
        if kwargs['timeout'] == 600 and mode == 'repair':
            (kwargs['work'] / 'data_columns_checked.json').write_text('{}', encoding='utf-8')
        if kwargs['timeout'] == 5400 and mode == 'tamper':
            file = kwargs['work'] / 'already_sealed.csv'
            file.write_text('modified', encoding='utf-8')
            handoff.save_json(kwargs['work'] / 'replay_seal.json', {'files': {file.name: '0' * 64}})
        return dict(completed=True, exit_code=0, session='fixture-session', confirmed_exited=True)

    def check(work, candidate, mounted):
        if mode == 'hardlink':
            smooth.validate_tree(work)
        if (work / 'data_columns_checked.json').exists():
            return dict(candidate=candidate)
        raise smooth.MissingOrdinaryDeliverables(['data_columns_checked.json'])

    coding_hooks(monkeypatch, smooth.model_turn, ready=check)
    monkeypatch.setattr(backends, 'run_coding_turn', fake_adapter)
    if mode == 'hardlink':
        work = job / 'workspace'
        work.mkdir()
        outside = tmp_path / 'other.json'
        outside.write_text('{}', encoding='utf-8')
        os.link(outside, work / 'data_columns_checked.json')
    if mode == 'cross-backend':
        work = job / 'workspace'
        work.mkdir()
        (work / 'data_columns_checked.json').write_text('{}', encoding='utf-8')
        previous = state_of(job)
        previous.update(state='BLOCKED_IMPLEMENTATION', attempts=[
            dict(session='opencode-old', session_binding=dict(backend='opencode_cli',
                 account_profile='default', exec_host='windows', workspace_dir=str(work.resolve())))])
        handoff.save_json(job / smooth.STATE, previous)
    result = smooth.tick(job, retry_blocked=mode == 'cross-backend')
    if mode != 'cross-backend':
        assert [turn[:3] for turn in calls[:2]] == [
            ('medium', None, 5400), ('high', 'fixture-session', 5400)]
    if mode in ('repair', 'missing'):
        assert calls[2][:3] == ('high', 'fixture-session', 600)
        assert 'data_columns_checked.json' in calls[2][3] and 'Tushare' not in calls[2][3]
        assert result['repair_turns_used'] == 1
        if mode == 'missing':
            assert result['state'] == 'FINISHED_UNVERIFIED' and result['repair_budget_exhausted']
            assert smooth.tick(job, retry_blocked=True)['state'] == 'FINISHED_UNVERIFIED'
            assert len(calls) == 3
        else:
            assert result['state'] == smooth.S3
    elif mode == 'tamper':
        assert len(calls) == 2 and result['state'] == 'BLOCKED_S2'
        assert '指纹失配' in result['error']
        assert result.get('repair_turns_used', 0) == 0
    elif mode == 'hardlink':
        assert len(calls) == 2 and result['state'] == 'BLOCKED_IMPLEMENTATION'
    else:
        assert len(calls) == 1 and calls[0][1] is None and result['state'] == smooth.S3


def test_opencode_length_with_text_is_incomplete():
    events = [
        dict(type='text', part=dict(text='partial')),
        dict(type='step_finish', part=dict(reason='length')),
    ]
    status = backends.parse_opencode_jsonl('\n'.join(map(json.dumps, events)), '', 0)
    assert status['final_text'] == 'partial' and status['completed'] is False


def capture_child(tmp_path, source, *, payload='', timeout=6):
    return smooth.capture([sys.executable, '-u', '-c', source], tmp_path, tmp_path,
                          timeout=timeout, prompt=payload, monitor=True)


def test_windows_stream_drains_both_pipes_while_writing_large_stdin(tmp_path):
    size = 256 * 1024
    result = capture_child(tmp_path, 'import sys,time; '
        'sys.stderr.buffer.write(b"e" * 262144); sys.stderr.flush(); '
        'received = sys.stdin.buffer.read(); time.sleep(0.15); print(len(received), flush=True)',
        payload='a' * size)
    assert result.returncode == 0 and result.confirmed_exited and not result.stalled
    assert result.stderr == 'e' * size and int(result.stdout) == size
    assert result.observation['first_byte_sec'] < 0.15 + result.observation['max_silence_sec']
    assert result.observation['max_silence_sec'] >= 0.10


@pytest.mark.parametrize('abort', [False, True])
def test_windows_silence_is_observation_or_confirmed_abort(tmp_path, monkeypatch, abort):
    monkeypatch.setenv('V42_MODEL_STALL_TIMEOUT_SEC', '0.12')
    monkeypatch.setenv('V42_ENABLE_STALL_ABORT', '1' if abort else '0')
    result = capture_child(tmp_path, 'import time; time.sleep(0.45); print("done", flush=True)')
    assert result.observation['stall_observed'] and result.observation['max_silence_sec'] >= 0.12
    assert result.stalled is abort
    assert result.confirmed_exited is True
    assert result.returncode == (None if abort else 0)
    assert result.stdout.strip() == ('' if abort else 'done')


def test_explicit_inactivity_signal_aborts_with_default_observer(tmp_path, monkeypatch):
    monkeypatch.delenv('V42_ENABLE_STALL_ABORT', raising=False)
    result = capture_child(tmp_path, 'import sys,time; '
                           'print("QUANT_MODEL_INACTIVE", file=sys.stderr, flush=True); time.sleep(2)')
    assert result.stalled and result.observation['stall_observed']
    assert result.confirmed_exited and result.returncode is None


def test_batch_status_independent_cli_covers_all_states(tmp_path, capsys):
    states = sorted(batch.TERMINAL | batch.BLOCKED | batch.PAUSED | {'NEED_WEB_R1', *smooth.ACTIVE})
    for index, stage in enumerate(states):
        new_candidate(tmp_path, f'c{index}', stage)
    empty = new_candidate(tmp_path, 'budget_available', 'FINISHED_UNVERIFIED', repair_turns_used=0)
    new_candidate(tmp_path, 'budget_exhausted', 'FINISHED_UNVERIFIED', repair_budget_exhausted=True)
    queued = new_candidate(tmp_path, 'queued_circuit', smooth.S2)
    handoff.save_json(tmp_path / 'batch_summary.json', {'queued': {
        empty.name: dict(state='QUEUED_QUOTA_WAIT', state_sha256=handoff.digest(empty / smooth.STATE)),
        queued.name: dict(state='QUEUED_CIRCUIT_OPEN', state_sha256=handoff.digest(queued / smooth.STATE)),
    }})
    before = {path: path.read_bytes() for path in tmp_path.rglob('*.json')}
    for auto in (False, True):
        argv = ['--root', str(tmp_path), 'batch-status', *(['--auto-audit'] if auto else [])]
        assert smooth.main(argv) == 0
        result = json.loads(capsys.readouterr().out)
        assert result['convergence'] == 'active'
        table = result['candidates']
        for index, stage in enumerate(states):
            assert table[f'c{index}']['state'] == stage
            if stage == 'NEED_WEB_R1':
                assert table[f'c{index}']['category'] == ('blocked' if auto else 'done')
            elif stage in batch.BLOCKED:
                assert table[f'c{index}']['category'] == 'blocked'
            elif stage in batch.PAUSED:
                assert table[f'c{index}']['category'] == 'resumable'
            elif stage in batch.TERMINAL:
                assert table[f'c{index}']['category'] == 'done'
        assert table['queued_circuit']['effective_state'] == 'QUEUED_CIRCUIT_OPEN'
        assert table['budget_available']['category'] == 'resumable'
        assert table['budget_exhausted']['category'] == 'blocked'
    assert before == {path: path.read_bytes() for path in tmp_path.rglob('*.json')}
    assert batch.summarize({'a': {'state': 'STOPPED_V1_FAIL'}}, {}, auto_audit=False)['convergence'] == 'all_done'
    assert batch.summarize({'a': {'state': 'BLOCKED_S4'}}, {}, auto_audit=False)['convergence'] == 'stuck'


def test_illegal_transition_is_rejected_under_candidate_lock(tmp_path, monkeypatch):
    job = new_candidate(tmp_path, 'bad_transition', smooth.S1)
    original = (job / smooth.STATE).read_bytes()

    def illegal(job, config):
        with pulse.state_lease(job, 0) as lease:
            assert lease is None
        return 'COMPLETED_PUBLISHED'

    monkeypatch.setattr(smooth, 'capability', illegal)
    with pytest.raises(ValueError, match='非法流水线状态迁移'):
        smooth.tick(job)
    assert (job / smooth.STATE).read_bytes() == original

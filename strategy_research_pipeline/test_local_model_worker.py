"""Offline protocol, restart, and Linux lease regressions with synthetic CLI output."""
import json

import pytest

import dual_pilot as pilot
import local_model_worker as worker
import runner
from test_dual_pilot import fake_worker, response


SCHEMA = pilot.obj(answer=pilot.STRING)


def terminal(who, model=pilot.NEON):
    if who == 'gemini':
        return json.dumps(dict(event='init', init=dict(model=model))) + '\n' + response()
    return '\n'.join(map(json.dumps, [
        dict(type='thread.started', thread_id='fixture'),
        dict(type='item.completed', item=dict(type='agent_message', text='{"answer":"ready"}')),
        dict(type='turn.completed'),
    ]))


def emit(who, phase, work, wire, stdout, stderr):
    record = pilot.read_json(work/'dispatch.json')
    stdout.write(terminal(who, record['model']).encode())
    stderr.write(b'diagnostic fixture\n')
    return 0


def test_config_file_frozen_across_stages_and_model_run(tmp_path, monkeypatch):
    policy = tmp_path/'fixture-policy.json'
    selected = dict(provider='local', gemini_model='gemini-4-hydrogen-high', gemini_effort='xhigh',
                    codex_model='fixture-codex', allowed_codex_models=['fixture-codex'],
                    codex_impl_effort='low', codex_review_effort='medium', codex_audit_effort='high')
    pilot.save_json(policy, selected)
    monkeypatch.setenv('QUANT_PILOT_MODEL_POLICY', str(policy))
    job = tmp_path/'job'
    fake_worker(monkeypatch, emit)
    _, first = pilot.dispatch(job/'dual-design', 'design-0', 'gemini', 'fixture', SCHEMA, {})
    freeze = job/'run-model-policy.json'
    original = freeze.read_bytes()
    assert pilot.read_json(freeze) == pilot.validate_policy(dict(selected, protocol_version=2))
    assert pilot.read_json(first)['effort'] == 'xhigh'
    pilot.save_json(policy, dict(gemini_model=pilot.NEON))
    monkeypatch.setenv('QUANT_PILOT_GEMINI_MODEL', 'invalid-current-config')
    _, review = pilot.dispatch(job/'dual-design', 'review-0', 'codex', 'fixture', SCHEMA, {})
    _, audit = pilot.dispatch(job/'audits'/'a0'/'dual-audit', 'r2', 'codex', 'fixture', SCHEMA, {})
    assert (pilot.read_json(review)['model'], pilot.read_json(review)['effort']) == ('fixture-codex', 'medium')
    assert (pilot.read_json(audit)['model'], pilot.read_json(audit)['effort']) == ('fixture-codex', 'high')
    assert freeze.read_bytes() == original
    monkeypatch.setattr(runner, 'DUAL_PILOT', True)
    monkeypatch.setattr(runner, 'dual_pilot', pilot, raising=False)

    def staged(job, phase, instruction, command, model, effort, schema, proof):
        assert (model, effort) == ('fixture-codex', 'low')
        assert '--dangerously-bypass-approvals-and-sandbox' in command
        assert command[command.index('--output-schema') + 1] == runner.wsl_path(job / f'{phase}_schema.json')
        return {'fixture': 'implementation'}

    monkeypatch.setattr(runner, 'staged_response', staged)
    assert runner.model_run(job, 'research_implementation', 'fixture', runner.RESEARCH_MODEL,
                            stage='implement') == {'fixture': 'implementation'}


def test_old_implementation_preserves_frozen_request(tmp_path, monkeypatch):
    import hashlib
    phase = 'research_implementation'
    _, _, _, dispatch_path = runner.research_turn.paths(tmp_path, phase)
    model, effort = 'historical-codex', 'xhigh'
    expected = {}
    monkeypatch.setattr(runner, 'DUAL_PILOT', True)
    monkeypatch.setattr(runner, 'dual_pilot', pilot, raising=False)

    def cached(job, phase, signature):
        assert signature == expected['signature']
        return dict(status='replay_ready', reason='historical')

    original = runner.staged_response
    def check(job, phase, instruction, command, found_model, found_effort, schema, proof):
        assert (found_model, found_effort) == (model, effort)
        expected['signature'] = hashlib.sha256(json.dumps([model, effort, schema, proof, instruction]).encode()).hexdigest()
        pilot.save_json(dispatch_path, dict(model=model, effort=effort, request_sha256=expected['signature']))
        return original(job, phase, instruction, command, found_model, found_effort, schema, proof)

    pilot.save_json(dispatch_path, dict(model=model, effort=effort))
    monkeypatch.setattr(runner, 'staged_response', check)
    monkeypatch.setattr(runner.research_turn, 'cached', cached)
    assert runner.model_run(tmp_path, phase, 'legacy', runner.RESEARCH_MODEL, stage='implement')['status'] == 'replay_ready'
    assert not (tmp_path/'run-model-policy.json').exists()


@pytest.mark.parametrize('model', sorted(pilot.GEMINI_MODELS))
def test_old_index_only_matches_frozen_model(tmp_path, monkeypatch, model):
    phase, provider, instruction, binding = 'design-0', 'gemini', 'old evidence', ['old']
    parent = tmp_path/'dual-design'
    parent.mkdir()
    identity = dict(run_path='fixture/dual-design', stage=phase, role=provider)
    fields = [pilot.TRANSPORT, phase, provider, model, 'high', instruction, SCHEMA, binding, []]
    signature = pilot.token(['phase-request-v1', identity, fields])
    stage = parent/f'.{phase}-{provider}-current.json'
    pilot.save_json(stage, dict(version=1, identity=identity, fields_sha256=pilot.token(fields),
                                signature=signature, route=None))
    frozen = stage.read_bytes()
    monkeypatch.setenv('QUANT_PILOT_GEMINI_MODEL', 'invalid-current-config')
    fake_worker(monkeypatch, emit)
    _, path = pilot.dispatch(parent, phase, provider, instruction, SCHEMA, binding)
    proof = pilot.read_json(path)
    assert proof['model'] == model and proof['request_sha256'] == signature
    assert 'protocol_version' not in proof
    assert stage.read_bytes() == frozen and not (tmp_path/'run-model-policy.json').exists()
    with pytest.raises(pilot.RecoveryHold, match='无法唯一匹配'):
        pilot.dispatch(parent, phase, provider, 'changed evidence', SCHEMA, binding)


@pytest.mark.parametrize('edit', ('stdout.txt', 'stderr.txt', 'schema.json', 'wire.bin', 'input.txt',
                                 'exit_meta.json', 'failure.json', 'valid'))
@pytest.mark.parametrize('who', ('gemini', 'codex'))
def test_interrupted_attempt_reuses_only_verified_bytes(tmp_path, monkeypatch, edit, who):
    starts = []
    def record(*args):
        starts.append(args[2])
        return emit(*args)

    class Interrupted(RuntimeError):
        pass

    fake_worker(monkeypatch, record)
    actual_commit = pilot.commit_attempt
    def interrupt(*args, **kwargs):
        raise Interrupted
    monkeypatch.setattr(pilot, 'commit_attempt', interrupt)
    request = (tmp_path, 'fixture', who, 'fixed bytes', SCHEMA, {})
    with pytest.raises(Interrupted):
        pilot.dispatch(*request)
    assert len(starts) == 1 and not list(tmp_path.rglob('receipt.json'))
    original = starts[0]
    if edit == 'failure.json':
        pilot.save_json(original/edit, dict(exit_code=0))
    elif edit == 'exit_meta.json':
        (original/edit).unlink()
    elif edit != 'valid':
        with (original/edit).open('ab') as stream:
            stream.write(b' ')
    monkeypatch.setattr(pilot, 'commit_attempt', actual_commit)
    result, path = pilot.dispatch(*request)
    assert result == {'answer': 'ready'}
    assert len(starts) == (1 if edit == 'valid' else 2)
    assert pilot.read_json(path)['attempt'] == starts[-1].name
    assert (original/'answer.json').is_file() == (edit == 'valid')


def test_receipt_self_check_fails_before_publication(tmp_path, monkeypatch):
    fake_worker(monkeypatch, emit)
    def change_before_commit(*args):
        attempt = next(tmp_path.glob('fixture-gemini-*/*/wire.bin'))
        attempt.write_bytes(b'frozen wire was replaced')
    with pytest.raises(pilot.RecoveryHold, match='指纹|正文'):
        pilot.dispatch(tmp_path, 'fixture', 'gemini', 'fixture', SCHEMA, {}, validate=change_before_commit)
    assert not list(tmp_path.rglob('*answer.json')) and not list(tmp_path.rglob('*receipt.json'))


@pytest.mark.parametrize('initial', ('missing', 'empty', 'duplicate', 'wrong'))
def test_v2_requires_one_matching_init(tmp_path, monkeypatch, initial):
    def broken(who, phase, work, wire, stdout, stderr):
        init = dict(event='init', init=dict(model={'empty': '', 'wrong': pilot.HYDROGEN_MEDIUM}
                                          .get(initial, pilot.NEON)))
        events = [] if initial == 'missing' else [init] * (2 if initial == 'duplicate' else 1)
        stdout.write((''.join(json.dumps(event)+'\n' for event in events) + response()).encode())
        return 0

    fake_worker(monkeypatch, broken)
    expected = pilot.RecoveryHold if initial == 'wrong' else pilot.Retryable
    with pytest.raises(expected, match='模型'):
        pilot.dispatch(tmp_path, 'fixture', 'gemini', 'fixture', SCHEMA, {})
    assert not list(tmp_path.rglob('receipt.json'))


@pytest.mark.parametrize('mode', ('conflict', 'double-deletion'))
def test_dispatch_rejects_version_conflict_and_double_deletion(tmp_path, monkeypatch, mode):
    fake_worker(monkeypatch, emit)
    args = (tmp_path, 'fixture', 'gemini', 'fixture', SCHEMA, {})
    _, receipt = pilot.dispatch(*args)
    proof = pilot.read_json(receipt)
    dispatch = receipt.parent/proof['attempt']/'dispatch.json'
    issued = pilot.read_json(dispatch)
    assert proof['protocol_version'] == issued['protocol_version'] == 2
    if mode == 'conflict':
        proof['protocol_version'] = 1
    else:
        proof.pop('protocol_version')
        issued.pop('protocol_version')
    pilot.save_json(receipt, proof)
    pilot.save_json(dispatch, issued)
    monkeypatch.setattr(pilot, 'local_worker', lambda *a: pytest.fail('existing receipt may not relaunch'))
    with pytest.raises(pilot.RecoveryHold, match='协议版本'):
        pilot.dispatch(*args)


@pytest.mark.parametrize('who', ('gemini', 'codex'))
@pytest.mark.parametrize('write', (False, True))
def test_native_command_paths_and_permissions(tmp_path, who, write):
    path = runner.wsl_path(tmp_path)
    cmd = pilot.native_command(who, 'high', tmp_path, 900, write)
    assert cmd[cmd.index('--cd') + 1] == path
    assert not any('bwrap' in part or part.startswith('/work') for part in cmd)
    if who == 'gemini':
        assert cmd[cmd.index('--json-schema') + 1] == f'{path}/schema.json'
        assert cmd[cmd.index('--effort') + 1] == 'high'
        assert ('--dangerously-skip-permissions' in cmd) == write
        if write:
            assert '--mode' not in cmd
        else:
            assert cmd[cmd.index('--mode') + 1] == 'plan'
    else:
        assert cmd[cmd.index('-C') + 1] == path
        assert cmd[cmd.index('--output-schema') + 1] == f'{path}/schema.json'
        assert ('--dangerously-bypass-approvals-and-sandbox' in cmd) == write
        if not write:
            assert cmd[cmd.index('--sandbox') + 1] == 'read-only'
            assert 'approval_policy="never"' in cmd and 'shell_tool' in cmd


@pytest.mark.parametrize('reverse', (False, True))
@pytest.mark.parametrize('lower,higher', [
    (pilot.Pending('pending'), pilot.Retryable('r2', 'quota', retry_after=600)),
    (pilot.Retryable('r2', 'quota', retry_after=900), pilot.BrowserWait('browser')),
    (pilot.BrowserWait('browser'), runner.CandidateBusy('busy', deadline=3700)),
    (runner.CandidateBusy('busy', deadline=3700), pilot.RecoveryHold('login')),
    (runner.CandidateBusy('busy'), runner.CandidateBusy('busy', deadline=3700)),
    (pilot.Retryable('r2', 'quota', retry_after=600), pilot.Retryable('r2', 'quota', retry_after=900)),
])
def test_pair_collects_both_in_priority_order(tmp_path, reverse, lower, higher):
    calls = set()
    sides = dict(zip(('gemini', 'codex') if reverse else ('codex', 'gemini'), (lower, higher)))
    def call(parent, phase, who, *args, **kwargs):
        calls.add(who)
        raise sides[who]
    with pytest.raises(type(higher)) as caught:
        pilot.pair(tmp_path, 'r2', 'fixture', SCHEMA, {}, call=call)
    assert calls == {'codex', 'gemini'}
    for field in ('deadline', 'retry_after'):
        if hasattr(higher, field):
            assert getattr(caught.value, field) == getattr(higher, field)


def test_wsl_real_lease_metrics_and_dual_hashes(tmp_path):
    # Only shell builtins and a missing executable run under the real WSL wrapper.
    root = tmp_path/'r2-codex-signature'
    root.mkdir()
    failed, success = root/'1234567812345678', root/'abcdef12abcdef12'
    for attempt in (failed, success):
        attempt.mkdir()
        (attempt/'wire.bin').write_bytes(b'fixture')
    with pilot.local_worker(tmp_path, 'r2', 'codex', 3600) as execute:
        state = pilot.read_json(tmp_path/'.r2-codex.wsl.running.json')
        assert state['status'] == 'checking'
        with pytest.raises(runner.CandidateBusy) as busy:
            with pilot.local_worker(tmp_path, 'r2', 'codex', 3600):
                pytest.fail('different signatures must share a lock')
        assert busy.value.deadline == state['deadline']
        with pilot.local_worker(tmp_path, 'r2', 'gemini', 30):
            assert (tmp_path/'.r2-gemini.wsl.lock').is_file()
        command = runner.wsl_command(failed, '/definitely-missing-fixture-executable')
        with pytest.raises(pilot.Retryable, match='启动失败'):
            execute(failed, command)
    assert not (root/'dispatch_metrics.json').exists()
    with pilot.local_worker(tmp_path, 'r2', 'codex', 30) as execute:
        command = runner.wsl_command(success, '/bin/sh', '-c', 'printf "%s" "$PWD"; printf errors >&2')
        assert execute(success, command) == 0
    assert (success/'stdout.txt').read_text() == runner.wsl_path(success)
    assert (success/'stderr.txt').read_bytes() == b'errors'
    assert pilot.exit_proof(success) == 0
    counts = pilot.read_json(root/'dispatch_metrics.json')
    assert counts['attempt_count'] == 1 and counts['starts'][0]['attempt'] == success.name
    assert (tmp_path/'.r2-codex.wsl.lock').is_file()
    assert not (tmp_path/'.r2-codex.wsl.running.json').exists()


def test_startup_grace_then_hold_and_reacquire(tmp_path, monkeypatch):
    state = tmp_path/'state.json'
    marker = tmp_path/'startup'
    with marker.open('wb') as stream:
        stream.write(b'')
    now = marker.stat().st_mtime
    monkeypatch.setattr(worker, 'time', lambda: now + 1)
    assert worker.contention(None, state, marker) == dict(status='busy', deadline=now+5)
    monkeypatch.setattr(worker, 'time', lambda: now + 5)
    assert worker.contention(None, state, marker)['status'] == 'hold'
    children = {'pid': 13}
    pilot.save_json(state, dict(supervisor={'pid': 12}, child=children, status='running', deadline=now))
    monkeypatch.setattr(worker, 'process_identity', lambda pid: children if pid == 13 else None)
    monkeypatch.setattr(worker, 'signal_group', lambda child, sig: child == children)
    monkeypatch.setattr(worker, 'group_exists', lambda pid: False)
    acquired = []
    monkeypatch.setattr(worker, 'try_lock', lambda lease: acquired.append(lease) or True)
    assert worker.contention('lease', state, marker) is None
    assert acquired == ['lease']

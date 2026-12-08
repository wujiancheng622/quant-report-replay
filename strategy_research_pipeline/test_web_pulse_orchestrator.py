"""Offline Batch 5 contracts and pulse transitions."""

import json
import os
from pathlib import Path
import runpy
import time
from types import SimpleNamespace

import pandas as pd
import pytest

import web_pulse_orchestrator as pulse
from test_quant_gate_v41 import issue
from test_v4_universal_pipeline import cover, proposal


def mock_extract(source, destination):
    pages = destination / 'pages'
    pages.mkdir(parents=True)
    entries = []
    for number in (1, 2):
        stem = f'pages/page-{number:04}'
        entry = dict(page=number, ocr='not_requested')
        for key, suffix in dict(image='png', layout='json', markdown='md', text='txt').items():
            entry[key] = f'{stem}.{suffix}'
            (destination / entry[key]).write_text(f'逐页证据 {number}\n', encoding='utf-8')
        entries.append(entry)
    (destination / 'index.md').write_text('目录\n', encoding='utf-8')
    (destination / 'document.md').write_text('# 全文\n\n## 第 1 页\n公式\n## 第 2 页\n信号\n', encoding='utf-8')
    files = {path.relative_to(destination).as_posix(): pulse.digest(path)
             for path in destination.rglob('*') if path.is_file()}
    pulse.put(destination / 'manifest.json', dict(format=pulse.document_extract.FORMAT, kind='.pdf',
              page_count=2, pages=entries, artifacts=files, sha256=pulse.digest(source)))


def audit_answer(*, dispute=False):
    refs = [dict(file='source.txt', location='page 1')]
    checks = [dict(id=key, status='pass', severity='none', evidence='独立夹具核查',
                   references=refs, actual_violation='no') for key in sorted(pulse.runner.RULE_IDS)]
    if dispute:
        checks[0].update(status='unverified', actual_violation='unknown')
    return dict(checks=checks, key_evidence_complete=True, summary='fixture',
                numbers={key: dict(value=None, basis='缺实测') for key in pulse.runner.AUDIT_NUMBERS},
                validation_timeline=dict(evaluation_use='no_selection', target='none', references=refs,
                                         first_evaluation_signal=None, last_selection_signal=None,
                                         last_training_label_observation=None))


def health_answer():
    return dict(items=[dict(id=i, observation='夹具观测', evidence='冻结材料')
                       for i in range(1, 17)], assessments=[], summary='fixture')


class Workflow:
    def __init__(self, tmp_path, *, override=False, ceiling=25):
        self.root = tmp_path
        self.now = 1000
        self.calls = []
        self.answers = {}
        self.diagnostics = {}
        self.score = 'PASS'
        self.real_score = False
        source = tmp_path / 'input.pdf'
        source.write_bytes(b'fixture PDF')
        self.protected = tmp_path / 'formal.fixture'
        self.protected.write_bytes(b'formal')
        helper = tmp_path / 'helper.py'
        helper.write_bytes(b'# offline read-only data helper')
        self.job, _ = pulse.initialize(tmp_path / 'isolated', 'test-candidate', source,
                                       protected=[self.protected], helper=helper,
                                       helper_sha=pulse.digest(helper), extract=mock_extract,
                                       preflight=self.preflight, override=override, max_ticks=ceiling)
        self.pulse = pulse.Pulse(self.job, launch=self.launch, clock=lambda: self.now)

    def preflight(self, job):
        self.sessions = pd.bdate_range('2018-01-02', '2026-07-03').strftime('%Y-%m-%d').tolist()
        path = job / 'review-preflight/calendar.json'
        pulse.put(path, dict(source='Tushare trade_cal SSE+SZSE', start='2018-01-01',
                             end='2026-07-03', sessions=self.sessions))
        return dict(source_sha256=pulse.digest(job / 'source.pdf'), market={},
                    completed_through='2026-07-05', files={'review-preflight/calendar.json': pulse.digest(path)})

    @property
    def state(self):
        return pulse.read_json(self.job / pulse.STATE)

    def tick(self):
        return self.pulse.operate('tick')

    def design(self, value=None, *, bad_audit=None, direct=False):
        state = self.state
        rev = state['revision']
        names = (f'design_{rev}.json', f'source_reading_audit_r{rev}.json')
        folder = self.job if direct else self.root
        design, receipt = [folder / name for name in names]
        pulse.put(design, proposal(warmup=0) if value is None else value)
        markdown = self.job / 'document/document.md'
        lines, sections = pulse.reading_sections(markdown.read_text(encoding='utf-8'))
        proof = dict(document_md_sha256=pulse.digest(markdown), total_lines=lines,
                     read_lines=lines, remaining=0, sections_read=sections, design_sha256=pulse.digest(design))
        pulse.put(receipt, dict(proof, **(bad_audit or {})))
        if direct:
            return self.tick()
        return self.pulse.operate('submit-design', [design, receipt])

    def supplement(self, *, invalid=False):
        cover(self.job, self.sessions, excluded=pulse.market.MARKET_FIELDS if invalid else ())
        path = self.root / 'supplement.json'
        (self.job / pulse.market.SUPPLEMENT).replace(path)
        return self.pulse.operate('submit-coverage-supplement', [path])

    def web(self, phase, answer, **updates):
        ref = self.state[f'{phase}_request']
        request = pulse.pinned_value(self.job, ref)
        proof = dict(candidate_id=self.job.name, phase=phase, request_sha256=ref['sha256'],
                     input_sha256=request['input_sha256'], contract_version='v4.1',
                     answer=answer, session_id=f'offline-web-{phase}')
        receipt = self.root / f'{phase}.json'
        pulse.put(receipt, dict(proof, **updates))
        return self.pulse.operate(f'submit-{phase}', [receipt])

    def launch(self, job, relative):
        # Record a detached launch. Tests release the synthetic result explicitly
        # to exercise a live worker and the pulse-level overlap protection.
        self.calls.append((job, relative))

    def finish(self):
        job, relative = self.calls[-1]
        state = self.state
        attempt = job / relative
        request = pulse.read_json(attempt / 'request.json')
        phase = request['phase']
        raw, stderr, output = b'', b'', None
        code = 0
        if phase in self.diagnostics:
            code, stderr = self.diagnostics.pop(phase)
        elif phase == 'approve':
            output = pulse.finish_approval(job, state)
        elif phase == 'implement':
            workspace = job / request['workspace']
            output = pulse.replay_workspace(job, state, pulse.read_json(job / pulse.CONFIG), workspace)
            self.implement(workspace)
        elif phase == 'replay':
            self.replay(job / state['book'], state['candidate'])
            output = pulse.replay_receipt(job, state, request['binding'])
        elif phase == 'score':
            output = pulse.score_book(job, state) if self.real_score else self.fixture_score(state)
        if phase not in ('approve', 'score', 'replay') and not code:
            default = {'r1': audit_answer(), 'r2': dict(verdicts=[], late_p0=[]),
                       'implement': dict(status='replay_ready', reason='offline fixture')}
            answer = self.answers.get(phase, default.get(phase, dict(findings=[])))
            events = [dict(type='thread.started', thread_id=f'offline-local-{phase}'),
                      dict(type='item.completed', item=dict(type='agent_message', text=json.dumps(answer))),
                      dict(type='turn.completed')]
            raw = '\n'.join(map(json.dumps, events)).encode()
        fingerprint = pulse.digest(attempt / 'request.json')
        pulse.put(attempt / 'started.json', dict(pid=os.getpid(), request_sha256=fingerprint))
        (attempt / 'stdout.txt').write_bytes(raw)
        (attempt / 'stderr.txt').write_bytes(stderr)
        pulse.put(attempt / 'exit_meta.json', dict(
            request_sha256=fingerprint, phase=phase, returncode=code, reason='',
            stdout_sha256=pulse.digest_bytes(raw), stderr_sha256=pulse.digest_bytes(stderr),
            workspace=request['workspace'], mail='disabled', network='disabled',
            allowlist=[request['workspace']], allowed_data_port=8002, output=output,
            mode=pulse.phase_mode(phase), command_sha256=pulse.pilot.token(['offline', phase]),
        ))

    def pump(self, target):
        for _ in range(24):
            if self.state['state'] == target or self.state['state'] in pulse.STOP:
                break
            if self.state['background']:
                self.finish()
            self.tick()
        assert self.state['state'] == target, self.state
        return self.state

    def implement(self, book):
        (book / 'replay.py').write_text('# offline fixture\n', encoding='utf-8')
        (book / 'quotes.csv').write_text(
            'date,symbol,open,high,low,close,volume,upper,lower,suspended,buy_min,buy_step,t_plus\n'
            '2018-01-02,510300.SH,1,1,1,1,1000,1.1,0.9,0,100,100,1\n',
            encoding='utf-8')
        (book / 'fee.csv').write_text(
            'date,symbol,side,start,end,commission_rate,min_commission,tax_rate,other_rate,slippage_rate\n',
            encoding='utf-8')
        pulse.put(book / 'replay_inputs.json', dict(execution=pulse.managed_replay.POLICY,
                  entrypoint='replay.py', files=['replay.py', 'quotes.csv', 'fee.csv', 'rights.json']))
        pulse.put(book / 'rights.json', dict(coverage=[], actions=[]))
        pulse.put(book / 'replay_sample_plan.json', dict(cases=[], gaps={
            key: 'fixture with no independent sample observations' for key in ('signal', 'weights', 'execution')}))

    def replay(self, book, candidate):
        pulse.handoff.freeze_sample(book, candidate)
        pulse.handoff.seal_replay(book, candidate)
        plan = pulse.read_json(book / 'protocol.json')['v1_preflight']
        capital = plan['initial_capital']
        (book / 'ledger.csv').write_text('date,equity,cash,receivable\n' + '\n'.join(
            f'{day},{capital},{capital},0' for day in pulse.read_json(book / plan['calendar_path'])), encoding='utf-8')
        (book / 'trades.csv').write_text('date,symbol,signal_date,seq,quantity,price,commission,tax,other_fee,slippage\n',
                                        encoding='utf-8')
        (book / 'positions.csv').write_text('date,symbol,quantity,mark\n', encoding='utf-8')
        (book / 'events.csv').write_text('date,symbol,kind,source,seq,cash_delta,receivable_delta,quantity\n',
                                        encoding='utf-8')
        pulse.put(book / 'account_evidence.json', dict(events='events.csv', quotes='quotes.csv', fills='trades.csv',
                  positions='positions.csv', fee_schedule='fee.csv', cash_actions='rights.json'))
        pulse.put(book / 'submission_evidence_draft.json', dict(
            v1_readiness=dict(blockers=[], observations=[]), signal_timing=['replay.py'],
            execution_and_cost=['fee.csv'], ledger_reconciliation=['ledger.csv']))

    def fixture_score(self, state):
        job = self.job
        audit = job / 'dual-audit'
        audit.mkdir(exist_ok=True)
        path = job / 'v1_result.json'
        pulse.put(path, dict(cagr=0.15 if self.score == 'PASS' else 0.02, mdd=0.09, inputs={}))
        result = dict(verdict=self.score, score=pulse.ref_for(job, path))
        if self.score != 'PASS' and not state['workflow_test_override']:
            return result
        packet = audit / 'r1_blind_packet.txt'
        packet.write_text('--- 原文 （文件 source.txt） ---\n--- PDF 第 1 页 ---\n正文\n', encoding='utf-8')
        receipt = audit / 'audit_packet_receipt.json'
        pulse.put(receipt, [dict(artifact='source.txt', coverage=dict(pages=[1], lines=3))])
        return dict(result, packet=pulse.ref_for(job, packet), audit_receipt=pulse.ref_for(job, receipt),
                    ledger=pulse.ref_for(job, job / state['book'] / 'ledger.csv'))

    def begin(self):
        assert self.tick()['state'] == 'S2_WEB_DESIGN'
        assert self.design()['state'] == 'S3_WAIT_REVIEW'

    def to_r1(self):
        self.begin()
        self.pump('S4_DATA_RETRY_HOLD')
        assert self.supplement()['last_status'] == 'COVERAGE_SUPPLEMENT_ACCEPTED'
        return self.pump('S7_WAIT_R1')


def test_q5_1_kernel_import_origins_and_foreign_alias(tmp_path, monkeypatch):
    assert all(Path(origin).parent == pulse.KERNEL for origin in pulse.verify_kernel_origin().values())
    import sys
    monkeypatch.setitem(sys.modules, 'quant_gate', SimpleNamespace(__file__=str(tmp_path / 'quant_gate.py')))
    with pytest.raises(ImportError, match='quant_gate'):
        pulse.verify_kernel_origin()


def test_q5_2_source_text_is_lossless_and_preflight_is_bound(tmp_path):
    flow = Workflow(tmp_path)
    job = flow.job
    blob = (job / 'source.txt').read_bytes()
    index = pulse.read_json(job / 'page_index.json')['pages']
    assert pulse.v4.pages_for(job) == [1, 2]
    for item in index:
        data = blob[item['byte_start']:item['byte_end']]
        assert data == (job / 'document' / item['path']).read_bytes()
    assert pulse.read_json(job / 'execution_data_policy.json')['page_text_count'] == 2
    assert pulse.digest(job / 'review-preflight/review-preflight.json') == pulse.digest(
        job / 'dual-design/review-preflight.json')


@pytest.mark.parametrize('bad', ['missing-key', 'empty-signal', 'embedded-audit', 'short-audit', 'wrong-hash'])
def test_q5_3_invalid_designs_never_launch_codex(tmp_path, bad):
    flow = Workflow(tmp_path)
    flow.tick()
    design = proposal()
    audit = {}
    if bad == 'missing-key':
        del design['rule_contract']['signal']
    elif bad == 'empty-signal':
        design['rule_contract']['signal']['rule'] = ' '
    elif bad == 'embedded-audit':
        design['source_reading_audit'] = {}
    elif bad == 'short-audit':
        audit = dict(read_lines=2, remaining=4)
    else:
        audit = dict(design_sha256='0' * 64)
    result = flow.design(design, bad_audit=audit, direct=True)
    assert result['last_status'] == 'NEED_WEB_DESIGN_FIX'
    assert result['last_error']
    assert flow.calls == []
    assert flow.design()['state'] == 'S3_WAIT_REVIEW'


def test_q5_4_and_16_blocker_wins_and_retry_requires_changelog(tmp_path):
    flow = Workflow(tmp_path)
    flow.answers['review-0'] = dict(findings=[issue('CORE', 'CORE-RULE-MISSING'), issue('UNCLEAR')])
    flow.begin()
    state = flow.pump('S2_WEB_DESIGN')
    assert state['revision'] == 1
    resolution = pulse.read_json(flow.job / 'dual-design/review-resolution-0.json')
    assert resolution['blockers'] and resolution['needs_arbitration']
    assert resolution['decision'] == 'RETURN'
    assert resolution['adjudication_version'] == 2
    assert [path.split('/')[-1].rsplit('-', 1)[0] for _, path in flow.calls] == ['review-0']
    answer = flow.design()
    assert '$.revision_changelog' in answer['last_error']
    design = dict(proposal(warmup=0), revision_changelog=[dict(issue_id='CORE', change='修正文档缺项')])
    assert flow.design(design)['state'] == 'S3_WAIT_REVIEW'
    flow.pump('S4_DATA_RETRY_HOLD')
    assert pulse.pinned_value(flow.job, flow.state['resolution'])['prior_resolution_ref']['sha256'] == (
        pulse.digest(flow.job / 'dual-design/review-resolution-0.json'))


def test_q5_5_web_request_and_receipt_are_candidate_bound(tmp_path):
    flow = Workflow(tmp_path)
    flow.begin()
    state = flow.state
    request = pulse.pinned_value(flow.job, state['design_request'])
    receipt = pulse.pinned_value(flow.job, state['draft'])
    for key, value in dict(candidate_id=flow.job.name, phase='design-0', contract_version='v4.1',
                           model_policy_sha256=pulse.digest(flow.job / pulse.POLICY)).items():
        assert request[key] == receipt[key] == value
    assert receipt['output_sha256'] == pulse.digest(flow.job / 'design_0.json')
    assert receipt['reading_audit_sha256'] == pulse.digest(flow.job / 'source_reading_audit_r0.json')
    assert request['input_sha256'] == pulse.digest_bytes(request['instruction'].encode())


def test_q5_6_nonblocking_lease_and_monotonic_commit(tmp_path):
    flow = Workflow(tmp_path)
    flow.begin()
    job = flow.job
    launch = flow.tick()
    assert launch['last_status'] == 'WAIT_BG'
    assert flow.tick()['last_status'] == 'WAIT_BG'
    assert len(flow.calls) == 1
    with pulse.state_lease(job, flow.now):
        old_version = flow.state['state_version']
        reply = flow.tick()
        assert reply['status'] == 'WAIT_BG'
        assert reply['busy_until'] > flow.now
        assert flow.state['state_version'] == old_version
    pulse.put(job / 'pulse-lock.json', dict(owner='existing', pid=os.getpid(),
              acquired_at=flow.now, lease_expires_at=flow.now + 30))
    assert flow.tick()['status'] == 'WAIT_BG'
    assert pulse.read_json(job / 'pulse-lock.json')['owner'] == 'existing'
    flow.now += 31
    assert flow.tick()['state_version'] == old_version + 1
    flow.finish()
    assert flow.tick()['last_status'] == 'SIGNED_APPROVAL_PENDING'


def test_detached_native_approval_worker_has_bound_exit(tmp_path):
    flow = Workflow(tmp_path)
    flow.begin()
    flow.tick()
    flow.finish()
    assert flow.tick()['last_status'] == 'SIGNED_APPROVAL_PENDING'
    flow.pulse.launch = pulse.worker_pid
    running = flow.tick()
    assert running['last_status'] == 'WAIT_BG'
    exit_file = flow.job / running['background']['path'] / 'exit_meta.json'
    deadline = time.monotonic() + 15
    while not exit_file.exists() and time.monotonic() < deadline:
        time.sleep(0.03)
    assert exit_file.is_file()
    assert flow.tick()['state'] == 'S4_DATA_RETRY_HOLD'


def test_tick_ceiling_is_explicit_recovery_hold(tmp_path):
    flow = Workflow(tmp_path, ceiling=1)
    flow.tick()
    stopped = flow.tick()
    assert stopped['state'] == 'RECOVERY_HOLD' and 'tick_count' in stopped['hold_reason']


def test_q5_7_no_bwrap_relative_workspace_and_pinned_helper(tmp_path):
    flow = Workflow(tmp_path)
    flow.begin()
    flow.pump('S4_DATA_RETRY_HOLD')
    flow.supplement()
    flow.pump('S5_WAIT_IMPL')
    scheduled = flow.tick()
    flow.finish()
    prepared = flow.tick()
    workspace = pulse.strict_child(flow.job, prepared['book'])
    helper = workspace / 'inputs/data_helper.py'
    assert pulse.digest(helper) == prepared['book_inputs']['inputs/data_helper.py']
    with pytest.raises(pulse.Hold):
        pulse.strict_child(workspace, '../outside')
    with pytest.raises(pulse.Hold):
        pulse.strict_child(workspace, '/work/replay.py')
    args = pulse.model_command('codex.exe', workspace, workspace / 'schema.json', 'gpt-6.2-sol', 'high', False)
    assert args[args.index('--sandbox') + 1] == 'read-only'
    assert ('--disable', 'shell_tool') in zip(args, args[1:])
    request = pulse.read_json(flow.job / scheduled['background']['path'] / 'request.json')
    assert request['deadline'] == 1800
    assert 'bwrap' not in request['instruction'] and '/work/' not in request['instruction']
    receipt, = (flow.job / pulse.WORK).glob('implement-codex-*/receipt.json')
    assert pulse.read_json(receipt)['effort'] == 'medium'


def test_q5_8_rate_limit_persists_and_never_dispatches_early(tmp_path):
    flow = Workflow(tmp_path)
    flow.begin()
    flow.tick()
    flow.diagnostics['review-0'] = (1, b'HTTP 429 retry_after: 63')
    flow.finish()
    cooled = flow.tick()
    assert cooled['state'] == 'COOLDOWN_WAIT'
    assert cooled['earliest_retry_ts'] == flow.now + 63
    flow.now += 62
    assert flow.tick()['last_status'] == 'WAIT_COOLDOWN'
    assert len(flow.calls) == 1
    flow.now += 1
    assert flow.tick()['last_status'] == 'RETRY_READY'
    flow.tick()
    assert len(flow.calls) == 2


@pytest.mark.parametrize('diagnostic', [b'login expired', b'isolation failure', b'whitelist tampered'])
def test_worker_recovery_is_terminal(tmp_path, diagnostic):
    flow = Workflow(tmp_path)
    flow.begin()
    flow.tick()
    flow.diagnostics['review-0'] = (1, diagnostic)
    flow.finish()
    assert flow.tick()['state'] == 'RECOVERY_HOLD'
    flow.tick()
    assert len(flow.calls) == 1


def test_q5_9_does_not_discard_review_during_coverage_retry(tmp_path):
    flow = Workflow(tmp_path)
    flow.begin()
    waiting = flow.pump('S4_DATA_RETRY_HOLD')
    assert flow.supplement(invalid=True)['last_status'] == 'NEED_INPUT_FIX'
    assert flow.state['pending'] == waiting['pending']
    assert flow.supplement()['last_status'] == 'COVERAGE_SUPPLEMENT_ACCEPTED'
    approved = flow.pump('S5_WAIT_IMPL')
    assert pulse.pinned_value(flow.job, approved['approval'])['resolution_sha256'] == waiting['resolution']['sha256']
    assert (flow.job / 'freeze_receipt.json').is_file()
    assert sum('review-0-' in path for _, path in flow.calls) == 1


@pytest.mark.parametrize('override', [False, True])
def test_q5_10_native_account_and_shared_v1_with_offline_cash_ledger(tmp_path, override):
    flow = Workflow(tmp_path, override=override)
    flow.real_score = True
    flow.begin()
    flow.pump('S4_DATA_RETRY_HOLD')
    flow.supplement()
    outcome = flow.pump('S7_WAIT_R1' if override else 'STOPPED_V1_FAIL')
    result = pulse.pinned_value(flow.job, outcome['v1']['score'])
    assert result['benchmark_revision'].startswith('V1-R6-')
    assert result['screening_status'] == 'FAIL'
    assert pulse.read_json(flow.job / outcome['book'] / 'account_validation.json')['cash_actions_verified']
    if override:
        assert outcome['v1']['packet']['sha256'] == pulse.digest(flow.job / 'dual-audit/r1_blind_packet.txt')
        request = pulse.pinned_value(flow.job, outcome['r1_request'])
        assert request['input_sha256'] == outcome['v1']['packet']['sha256']


@pytest.mark.parametrize('guard_id', list(pulse.execution_profiles.GUARD_REGISTRY))
def test_q5_11_each_guard_requires_independent_feed_and_explicit_zero_proof(tmp_path, guard_id):
    (tmp_path / 'quotes.csv').write_text('quotes', encoding='utf-8')
    (tmp_path / 'feed.json').write_text('{}', encoding='utf-8')
    pulse.put(tmp_path / 'account_evidence.json', dict(quotes='quotes.csv'))
    pulse.put(tmp_path / pulse.v4.GUARD_EVIDENCE, dict(ISSUE='event-receipt.json'))
    guard = dict(issue_id='ISSUE', guard_id=guard_id)
    protocol = dict(runtime_guards=[guard])
    receipt = tmp_path / 'event-receipt.json'
    pulse.put(receipt, dict(events=[]))
    with pytest.raises(pulse.Hold, match='event_feed_source'):
        pulse.guard_feeds(tmp_path, tmp_path, protocol, {}, {})
    data = dict(events=[], event_feed_source=dict(kind='corporate_action_event_feed',
                path='feed.json', sha256=pulse.digest(tmp_path / 'feed.json')))
    pulse.put(receipt, data)
    inputs = pulse.sealed_evidence(tmp_path, ['event-receipt.json', 'feed.json'])
    with pytest.raises(pulse.Hold, match='零事件'):
        pulse.guard_feeds(tmp_path, tmp_path, protocol, inputs, inputs)
    pulse.put(receipt, dict(data, zero_events=True))
    inputs = pulse.sealed_evidence(tmp_path, ['event-receipt.json', 'feed.json'])
    pulse.guard_feeds(tmp_path, tmp_path, protocol, inputs, inputs)


@pytest.mark.parametrize('result', ['FAIL', 'DIAGNOSTIC_ONLY', 'REJECTED'])
def test_q5_12_v1_never_silently_allows_downstream(tmp_path, result):
    flow = Workflow(tmp_path)
    flow.score = result
    flow.begin()
    flow.pump('S4_DATA_RETRY_HOLD')
    flow.supplement()
    stopped = flow.pump('STOPPED_V1_FAIL')
    assert stopped['v1']['verdict'] == result
    assert 'r1_request' not in stopped


def test_q5_13_explicit_r2_fail_propagates(tmp_path):
    flow = Workflow(tmp_path)
    flow.to_r1()
    missing = audit_answer()
    missing['checks'].pop()
    assert flow.web('r1', missing)['last_status'] == 'NEED_INPUT_FIX'
    assert flow.web('r1', audit_answer(), input_sha256='0' * 64)['last_status'] == 'NEED_INPUT_FIX'
    flow.web('r1', audit_answer(dispute=True))
    state = flow.pump('S8_WAIT_R2')
    disputes = pulse.pinned_value(flow.job, state['disputes'])
    assert disputes
    rows = [dict(finding_id=item['finding_id'], assessment='dismissed', evidence='synthetic',
                 references=[dict(file='source.txt', location='page 1')]) for item in disputes]
    flow.answers['r2'] = dict(verdicts=rows, late_p0=[])
    assert flow.web('r2', dict(verdicts=[], late_p0=[]))['last_status'] == 'NEED_INPUT_FIX'
    flow.web('r2', flow.answers['r2'], verdict='FAIL')
    result = flow.pump('STOPPED_AUDIT_FAIL')
    assert pulse.pinned_value(flow.job, result['audit_status'])['r2_verdict'] == 'FAIL'
    assert pulse.read_json(flow.job / 'final_report.json')['conclusion'] == 'NOT_PUBLISHABLE'


def test_q5_14_health_conversion_matches_26_rubric_keys_and_fails_inconsistency():
    items = pulse.convert_health(assessments={})
    assert len(items) == 16
    checks = pulse.convert_health(items=items)
    assert len(checks) == 26 and {row['status'] for row in checks.values()} == {'unknown'}
    script = pulse.runner.SKILLS / 'quant-strategy-healthcheck/scripts/summarize.py'
    shared = runpy.run_path(str(script))
    names = {key for rows in shared['SECTIONS'].values() for _, _, *keys in rows for key in keys}
    assert names == set(checks)
    report = pulse.health_result(health_answer(), dict(strategy_id='fixture', strategy_version='1'),
                                 dict(cagr=0.15, mdd=0.09), 'fixture-profile', False)
    assert shared['summarize'](report)['assessed_weight'] == 20
    checks['cagr_floor'] = dict(status='unmet', basis='fixture')
    checks['cagr_target'] = dict(status='met', basis='fixture')
    with pytest.raises(pulse.Hold, match='矛盾'):
        pulse.convert_health(assessments=checks)


@pytest.mark.parametrize('fault', ['drift', 'missing', 'port', 'email'])
def test_q5_15_fail_closed_prevents_done(tmp_path, fault):
    flow = Workflow(tmp_path)
    flow.to_r1()
    flow.web('r1', audit_answer())
    flow.pump('S9_WAIT_HEALTH')
    flow.web('health', health_answer())
    flow.tick()
    assert flow.state['state'] == 'S10_VERIFY_ISOLATION'
    if fault == 'drift':
        flow.protected.write_bytes(b'changed')
    elif fault == 'missing':
        (flow.job / flow.state['isolation_runs'][0]['path']).unlink()
    elif fault == 'port':
        path = flow.job / 'protocol.json'
        pulse.put(path, dict(pulse.read_json(path), endpoint='http://localhost:8003'))
    else:
        (flow.job / 'sent-mail.json').touch()
    assert flow.tick()['state'] == 'RECOVERY_HOLD'
    assert not (flow.job / 'final_report.json').exists()


@pytest.mark.parametrize('override', [False, True])
def test_full_twelve_states_one_arbitration_and_final_label(tmp_path, override):
    flow = Workflow(tmp_path, override=override)
    flow.score = 'DIAGNOSTIC_ONLY' if override else 'PASS'
    flow.answers['review-0'] = dict(findings=[issue('EDGE')])
    flow.answers['arbitrate-0'] = dict(rulings=[dict(issue_id='EDGE', decision='caveat', reason='fixture')])
    observed = [flow.state['state']]
    observed.append(flow.tick()['state'])
    observed.append(flow.design()['state'])
    observed.append(flow.pump('S4_WAIT_ARBITRATION')['state'])
    observed.append(flow.pump('S4_DATA_RETRY_HOLD')['state'])
    proof = pulse.pinned_value(flow.job, flow.state['pending'])
    assert proof['arbitration_receipt']['answer'] == flow.answers['arbitrate-0']
    assert proof['waivers_sha256'] == pulse.v4.current_waivers()[1]
    flow.supplement()
    for step in ('S5_WAIT_IMPL', 'S6_V1_AND_GUARDS', 'S7_WAIT_R1'):
        observed.append(flow.pump(step)['state'])
    flow.web('r1', audit_answer())
    observed.append(flow.pump('S8_WAIT_R2')['state'])
    observed.append(flow.pump('S9_WAIT_HEALTH')['state'])
    assert flow.web('health', health_answer())['last_status'] == 'HEALTH_ACCEPTED'
    observed.append(flow.tick()['state'])
    observed.append(flow.tick()['state'])
    assert len(observed) == len(set(observed)) == 12 and observed[-1] == 'DONE'
    assert sum('arbitrate-0-' in path for _, path in flow.calls) == 1
    assert flow.state['workflow_test_override'] is override
    report = pulse.read_json(flow.job / 'final_report.json')
    assert report['conclusion'] == ('NOT_PUBLISHABLE' if override else 'PUBLISHABLE')
    assert report['run_role'] == ('DIAGNOSTIC_ONLY' if override else 'OFFICIAL_MAIN')

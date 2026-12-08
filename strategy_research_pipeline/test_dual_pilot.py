"""Fault injection for the pilot. No billable model calls or production files."""
from copy import deepcopy
from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

import dual_pilot as pilot
import manual_pilot
import runner


def response(status='SUCCESS'):
    return json.dumps({'event':'result', 'result':{'conversation_id':'unique',
                       'structured_output':{'answer':'ready'}, 'status':status}})


def fake_worker(monkeypatch, respond):
    @contextmanager
    def worker(parent, phase, provider, deadline):
        def execute(work, command):
            wire = (work/'wire.bin').read_bytes()
            with (work/'stdout.txt').open('wb') as stdout, (work/'stderr.txt').open('wb') as stderr:
                code = respond(provider, phase, work, wire, stdout, stderr)
            pilot.save_json(work/'exit_meta.json', dict(
                exit_code=code, finished_at=1, stdout_sha256=pilot.digest(work/'stdout.txt'),
                stderr_sha256=pilot.digest(work/'stderr.txt')))
            return code
        yield execute
    monkeypatch.setattr(pilot, 'local_worker', worker)


def test_evidence_digest_stable_across_text_boundaries(tmp_path):
    (tmp_path/'audit_packet.txt').write_bytes(b'alpha\r\nbeta\n')
    assert pilot.token(pilot.frozen_packet(tmp_path)) == pilot.token('alpha\r\nbeta\n')


def test_skill_view_copies_long_nested_paths(tmp_path, monkeypatch):
    source = tmp_path/'skills'
    skill = source/'quant-strategy-healthcheck'
    (skill/'references').mkdir(parents=True)
    instructions = skill/'SKILL.md'
    reference = skill/'references'/'audit-handoff.md'
    instructions.write_text('Rubric instructions', encoding='utf-8')
    reference.write_text('Audit evidence', encoding='utf-8')
    monkeypatch.setattr(runner,'SKILLS',source)
    workspace = tmp_path/('w'*max(80,238-len(str(tmp_path))))
    assert len(str(workspace/'.agents'/'skills'/skill.name/'references'/reference.name)) > 260
    assert pilot.skill_view(workspace,[skill.name]) == {
        str(Path(skill.name)/instructions.name): pilot.digest(instructions),
        str(Path(skill.name)/'references'/reference.name): pilot.digest(reference),
    }


def test_pilot_model_override_is_explicit(monkeypatch):
    monkeypatch.delenv('QUANT_PILOT_GEMINI_PROVIDER',raising=False)
    monkeypatch.delenv('QUANT_PILOT_GEMINI_MODEL',raising=False)
    assert pilot.gemini_model() == 'gemini-4-neon-high'
    monkeypatch.setenv('QUANT_PILOT_GEMINI_MODEL','gemini-4-hydrogen-high')
    assert pilot.gemini_model() == 'gemini-4-hydrogen-high'
    monkeypatch.setenv('QUANT_PILOT_GEMINI_MODEL','gemini-4-hydrogen-medium')
    assert pilot.gemini_model() == 'gemini-4-hydrogen-medium'
    monkeypatch.setenv('QUANT_PILOT_GEMINI_PROVIDER','web')
    assert pilot.gemini_model() == pilot.gemini_web.MODEL
    monkeypatch.setenv('QUANT_PILOT_GEMINI_PROVIDER','local')
    monkeypatch.setenv('QUANT_PILOT_GEMINI_MODEL','unexpected-model')
    with pytest.raises(pilot.Pending, match='未派发'):
        pilot.gemini_model()


def test_manual_worker_only_claims_queued_tasks(tmp_path,monkeypatch):
    for identity, state in [('a'*64,'completed'),('b'*64,'queued')]:
        path = manual_pilot.task_path(tmp_path,identity)
        path.mkdir(parents=True)
        pilot.save_json(path/'task.json',dict(task_id=identity,state=state))
    called = []
    monkeypatch.setattr(manual_pilot,'run_task',lambda root,identity: called.append((root,identity)))
    assert manual_pilot.work_next(tmp_path,0) == 'b'*64
    assert called == [(tmp_path,'b'*64)]


def audit():
    result = {'summary':'fixture', 'key_evidence_complete':True, 'checks': [],
              'validation_timeline':{}, 'numbers':{}}
    for rule in sorted(runner.RULE_IDS):
        result['checks'].append(dict(id=rule,status='pass',actual_violation='no',
                                     severity='none',evidence='fixture',
                                     references=[dict(file='facts.csv',location='row 1')]))
    return result


def test_terminal_and_required_product(tmp_path):
    assert pilot.decode('gemini', 0, response(), '') == ('unique', {'answer':'ready'})
    for stdout, stderr, files in [
        ('', '', ()), ('{}','',()), (response('ERROR'),'',()),
        (response(), 'requires approval', ()), (response(),'',(tmp_path/'required.json',)),
    ]:
        with pytest.raises(pilot.Pending):
            pilot.decode('gemini',0,stdout,stderr,files)
    for result in ('{"type":"turn.started"}', '{"type":"thread.started","thread_id":"s"}'):
        with pytest.raises(pilot.Pending):
            pilot.decode('codex',0,result,'')


@pytest.mark.parametrize('received_tail', (True,False))
def test_terminal_with_truncated_evidence_is_rejected(tmp_path, monkeypatch, received_tail):
    monkeypatch.setenv('QUANT_PILOT_GEMINI_PROVIDER','local')
    binding = {'evidence_sha256':'synthetic'}
    def simulate(who, phase, work, wire, stdout, stderr):
        assert b'evidence_tail' in wire
        marker = pilot.token(['evidence-tail',binding])[:20] if received_tail else 'not received'
        payload = dict(conversation_id='fixture',status='SUCCESS',
                       structured_output=dict(answer='READY',evidence_tail=marker))
        events = [dict(event='init', init=dict(model=pilot.NEON)), dict(event='result', result=payload)]
        stdout.write('\n'.join(map(json.dumps, events)).encode())
        return 0
    fake_worker(monkeypatch, simulate)
    if received_tail:
        value, receipt = pilot.dispatch(tmp_path,'r1','gemini','fixture',pilot.obj(answer=pilot.STRING),binding)
        assert value['evidence_tail'] == pilot.token(['evidence-tail',binding])[:20]
        assert pilot.read_json(receipt)['transport'] == pilot.TRANSPORT
    else:
        with pytest.raises(pilot.Pending,match='截断'):
            pilot.dispatch(tmp_path,'r1','gemini','fixture',pilot.obj(answer=pilot.STRING),binding)
        assert not list(tmp_path.rglob('receipt.json'))


def test_dismissed_disagreement_and_late_p0():
    audits = dict(codex=audit(),gemini=audit())
    audits['gemini']['checks'][0].update(status='hit',severity='P0',actual_violation='yes')
    disputed = pilot.disputes(audits)
    decision = dict(finding_id=disputed[0]['finding_id'], assessment='dismissed',
                    evidence='fixture counterproof',references=[dict(file='facts.csv',location='row 1')])
    votes = dict(codex=dict(verdicts=[decision],late_p0=[]),gemini=dict(verdicts=[decision],late_p0=[]))
    gates = dict(codex=dict(hard=[],pending=[],notes=[]),gemini=dict(hard=[],pending=[],notes=[]))
    coverage = {'facts.csv': {'rows':1}}
    assert pilot.adjudicate(audits,gates,disputed,votes,coverage)['status'] == 'passed'
    votes['gemini']['late_p0'] = [dict(rule='QG-04', evidence='new evidence',
                                       references=[dict(file='facts.csv',location='row 1')])]
    assert pilot.adjudicate(audits,gates,disputed,votes,coverage)['status'] == 'audit_hold'


def test_program_hold_not_overridden():
    audits = dict(codex=audit(),gemini=audit())
    gates = dict(codex=dict(hard=[],pending=[('accounting','unconfirmed balance')],notes=[]),
                 gemini=dict(hard=[],pending=[],notes=[]))
    assert pilot.adjudicate(audits,gates,[],{}, {})['status'] == 'audit_hold'


def test_review_derives_blocker_category_from_basis_and_preserves_raw_label():
    reported = dict(issue_id='F16',category='data',basis='rule_not_executable',field='history',
                    evidence='Undefined historical mapping',impact='Cannot construct universe',acceptance='Define source')
    prior = [{**reported,'category':'ambiguity'}]
    blockers, advisories = pilot.resolve_review({'findings':[reported]},prior)
    assert blockers==[{**reported,'category':'ambiguity','reported_category':'data'}]
    assert reported['category']=='data' and not advisories
    with pytest.raises(pilot.Pending,match='没有保留原问题编号'):
        pilot.resolve_review({'findings':[{**reported,'issue_id':'other'}]},prior)
    new_issue = {**reported,'issue_id':'F17','evidence':'Different fact about the same field'}
    blockers,_ = pilot.resolve_review({'findings':[new_issue]},prior)
    assert blockers[0]['issue_id']=='F17'
    with pytest.raises(pilot.Pending,match='阻断依据无效'):
        pilot.resolve_review({'findings':[{**reported,'basis':'unsupported'}]},prior)


def test_review_resume_refuses_new_web_dispatch(tmp_path,monkeypatch):
    monkeypatch.setenv('QUANT_PILOT_NO_NEW_WEB_DISPATCH','1')
    monkeypatch.setenv('QUANT_PILOT_GEMINI_PROVIDER','web')
    monkeypatch.setattr(pilot.gemini_web,'route',lambda *a:('lane',pilot.gemini_web.BROWSER_FRESH,'lease'))
    with pytest.raises(pilot.Pending,match='禁止新派发'):
        pilot.dispatch(tmp_path,'design-2','gemini','unknown draft',pilot.DESIGN,[])
    assert not list(tmp_path.iterdir())


def test_approved_spec_rejects_other_contract(tmp_path):
    design = dict(rule_contract={'signal':{}}, source_kind='original',
                  planned_start='2020-01-02', planned_end='2026-03-01')
    mismatch = deepcopy(design)
    mismatch['rule_contract']['signal']['rule'] = 'changed'
    pilot.save_json(tmp_path/'protocol.json', dict(
        **mismatch,v1_preflight={key:design[key] for key in ('planned_start','planned_end')}))
    with pytest.raises(pilot.Pending,match='规格不一致'):
        pilot.match_protocol(tmp_path,design)


@pytest.fixture
def draft_design(tmp_path):
    (tmp_path/'source.pdf').write_bytes(b'synthetic PDF identity')
    return dict(title='fixture',source_kind='reconstruction',planned_start='2020-01-02',planned_end='2026-01-06',
                rule_contract={key:dict(kind='assumption',rule='次日成交',basis='fixture')
                               for key in pilot.RULE_FIELDS},caveats=[],handoff=dict(
                    original_pages={key:[] for key in pilot.RULE_FIELDS},
                    data_inputs=[dict(field='open',source='QMT',known_at='当日开盘',
                                      status='unverified',coverage_start=None,coverage_end=None,
                                      evidence='待本机核对数据覆盖',proxy=None)],
                    sample=dict(rule='execution',inputs='前一日信号及次日开盘价',
                                calculation='信号后次日撮合',expected_check='成交价等于次日开盘价',basis='独立验算')))


@pytest.fixture
def v2_draft(tmp_path,draft_design):
    work = tmp_path/'dual-design'
    work.mkdir()
    pilot.save_json(work/'design-contract-version.json',{'version':2})
    return draft_design


def test_timing_fault_revision_and_delayed_approval(tmp_path, v2_draft):
    draft_design = v2_draft
    work = tmp_path/'dual-design'
    pilot.save_json(work/'test_timing_fault.json', {})
    timing = dict(issue_id='TIMING-01',category='timing',basis='information_unavailable_at_trade',
                  field='execution',evidence='盘后信号',impact='成交前不可知',acceptance='改次日')
    caveat = dict(issue_id='LIMIT-01',category='timing',basis='caveat',field='execution',
                  evidence='日线撮合精度',impact='现实成交价格可能不同',acceptance='留档')
    calls = []
    def fake(parent, phase, model, prompt, schema, binding, **kwargs):
        calls.append(phase)
        receipt = parent/f'{phase}.json'
        pilot.save_json(receipt,dict(binding=binding))
        if model == 'gemini':
            if phase == 'design-1':
                assert 'TIMING-01' in prompt and 'LIMIT-01' not in prompt
            return deepcopy(draft_design),receipt
        if phase == 'review-0':
            assert '同一收盘价成交' in prompt
            return dict(findings=[timing,caveat]),receipt
        assert 'TIMING-01' in prompt and '次日成交' in prompt and 'expected_check' in prompt
        return dict(findings=[]),receipt
    assert pilot.prepare_design(tmp_path,'fixture evidence',call=fake)[0] == draft_design
    assert calls == ['design-0','review-0','design-1','review-1']
    first = pilot.read_json(work/'review-resolution-0.json')
    assert first['blockers'] == [timing] and first['advisories'] == [caveat]
    state = pilot.read_json(work/'approved.json')
    assert state['revisions'] == 1
    pilot.save_json(work/state['review_receipt'],pilot.read_json(work/'review-0.json'))
    with pytest.raises(pilot.Pending,match='指纹不符'):
        pilot.prepare_design(tmp_path,'fixture evidence',call=fake)


def test_advisories_advance_without_revision_and_checks_survive_restart(tmp_path, v2_draft):
    draft_design = v2_draft
    coverage = dict(issue_id='DATA-01',category='data',basis='implementation_check',field='data_availability',
                    evidence='输入已在本机，缺逐日覆盖报表',impact='需要验证覆盖',acceptance='实施阶段用小样本核对')
    caveat = dict(issue_id='TIMING-01',category='timing',basis='caveat',field='execution',
                  evidence='未使用的开盘状态字段释义待核查',impact='按既定上下限执行',acceptance='留档')
    calls = []
    def fake(parent, phase, model, prompt, schema, binding, **kwargs):
        calls.append(phase)
        receipt = parent/f'{phase}.json'
        pilot.save_json(receipt,dict(binding=binding))
        return (draft_design if model == 'gemini' else dict(findings=[coverage,caveat])),receipt

    work = tmp_path/'dual-design'
    approved = pilot.prepare_design(tmp_path,'fixture evidence',call=fake)
    assert approved[0] == draft_design and approved[2] == [coverage]
    assert pilot.prepare_design(tmp_path,'fixture evidence',call=fake) == approved
    assert calls == ['design-0','review-0']
    assert 'TIMING-01' in (work/'design_plan.md').read_text(encoding='utf-8')
    pilot.save_json(work/'review-resolution-0.json',{})
    with pytest.raises(pilot.Pending,match='指纹不符'):
        pilot.prepare_design(tmp_path,'fixture evidence',call=fake)


def test_unresolved_core_rule_still_stops_after_three_rounds(tmp_path, v2_draft):
    draft_design = v2_draft
    core_rule = dict(issue_id='AMBIGUITY-03',category='ambiguity',basis='rule_not_executable',field='allocation',
                     evidence='目标市值需要卖后权益，卖单需先知道目标市值',impact='无法唯一复算订单',acceptance='确定计算顺序')
    calls = []
    def fake(parent, phase, model, prompt, schema, binding, **kwargs):
        calls.append(phase)
        receipt = parent/f'{phase}.json'
        pilot.save_json(receipt,dict(binding=binding))
        return (draft_design if model == 'gemini' else dict(findings=[core_rule])),receipt

    with pytest.raises(pilot.Pending,match='仍有硬伤（AMBIGUITY-03）'):
        pilot.prepare_design(tmp_path,'fixture evidence',call=fake)
    assert len(calls) == 6
    assert not (tmp_path/'dual-design'/'approved.json').exists()


def test_retry_only_missing_side(tmp_path):
    completed, calls = {}, []
    def fake(parent, phase, who, prompt, schema, binding, **kwargs):
        if who in completed:
            return completed[who]
        calls.append(who)
        if who == 'gemini' and calls.count(who)==1:
            raise pilot.Pending('fixture timeout')
        completed[who] = ({'who':who},parent/f'{who}.json')
        return completed[who]
    with pytest.raises(pilot.Pending):
        pilot.pair(tmp_path,'r1','',{},[],call=fake)
    previous = completed['codex']
    assert pilot.pair(tmp_path,'r1','',{},[],call=fake)['codex'] is previous
    assert calls.count('codex')==1 and calls.count('gemini')==2


def test_summary_does_not_release_pending_and_is_idempotent(tmp_path):
    fact = dict(status='audit_hold', binding={'ledger':'fixture'}, score={'cagr':.1},
                hard=[], pending=[['QG-04','unknown']])
    with pytest.raises(pilot.Pending):
        pilot.compose(tmp_path,fact,None,fallback=True)
    assert not (tmp_path/'test_outbox').exists()
    fact.update(status='passed',pending=[])
    health = {'codex':{'points':40}, 'gemini':{'points':41}}
    def unsupported(*args,**kwargs):
        return {'explanation':'可实盘，收益99%'}, None
    with pytest.raises(pilot.Pending):
        pilot.compose(tmp_path,fact,health,call=unsupported)
    path = pilot.compose(tmp_path,fact,health,fallback=True)
    assert pilot.read_json(path)['health']==health
    assert pilot.compose(tmp_path,fact,health,fallback=True)==path
    assert len(list(path.parent.glob('*.json')))==1


def test_health_scorer_full_and_partial(tmp_path):
    skill = runner.SKILLS/'quant-strategy-healthcheck'/'scripts'/'summarize.py'
    import runpy
    implementation = runpy.run_path(str(skill))
    sections = implementation['SECTIONS']
    assessments = {check:{'status':'met','basis':'explicit synthetic fixture'}
                   for items in sections.values() for _,_,*checks in items for check in checks}
    source = dict(rubric_version='1.0', profile_id='synthetic', profile_reference='fixed fixtures',
                  strategy_id='synthetic', strategy_version='1', assessments=assessments,blocking_findings=[])
    path = tmp_path/'fixture.json'
    pilot.save_json(path,source)
    def calculate():
        return json.loads(subprocess.check_output([sys.executable,'-B',str(skill),str(path)],encoding='utf-8'))
    result = calculate()
    assert result['complete_score']==100
    assert [sum(item[1] for item in group) for group in sections.values()]==[30,30,25,15]
    source['assessments'].pop('cagr_target')
    pilot.save_json(path,source)
    assert calculate()['possible_points']==[95,100]


def test_manual_tool_identity_and_sandbox_confirmation(tmp_path):
    case = tmp_path/'case'
    case.mkdir()
    candidate_id = 's-1000000000000000'
    pilot.save_json(case/'candidate.json',dict(candidate_id=candidate_id,binding={'ledger':'fixed'}))
    pilot.save_json(case/'facts.json',dict(status='audit_hold'))
    assert manual_pilot.request(tmp_path,'lookup_candidate',dict(candidate_id=candidate_id),launch=False)['candidate_id']==candidate_id
    read = manual_pilot.request(tmp_path,'request_review',dict(candidate_id=candidate_id,question='验证回撤'),launch=False)
    with pytest.raises(ValueError, match='明确授权'):
        manual_pilot.request(tmp_path,'request_sandbox_experiment',
                             dict(candidate_id=candidate_id,question='验证回撤',authorized=False),launch=False)
    trial = manual_pilot.request(tmp_path,'request_sandbox_experiment',
                                 dict(candidate_id=candidate_id,question='验证回撤',authorized=True),launch=False)
    assert read['task_id']!=trial['task_id'] and trial['result_tier']=='SANDBOX'
    assert manual_pilot.request(tmp_path,'get_task',dict(task_id=read['task_id']))==read


def test_mail_window_starts_only_after_health_receipts(tmp_path):
    fact = dict(status='passed', binding={'ledger':'fixture'}, score={'cagr':.1}, hard=[],pending=[])
    with pytest.raises(pilot.Pending):
        pilot.compose_after_retry(tmp_path,fact,None,now=100,wait_seconds=30)
    assert not list(tmp_path.glob('summary-*'))
    health = {'codex':{'points':40}, 'gemini':{'points':41}}
    def unavailable(*args,**kwargs):
        raise pilot.Pending('fixture timeout')
    with pytest.raises(pilot.Pending):
        pilot.compose_after_retry(tmp_path,fact,health,now=100,wait_seconds=30,call=unavailable)
    result = pilot.compose_after_retry(tmp_path,fact,health,now=130,wait_seconds=30,call=unavailable)
    assert pilot.read_json(result)['format']=='程序短版'


def test_synthetic_pass_to_two_healthchecks_and_outbox(tmp_path, monkeypatch):
    book = tmp_path/'book'
    book.mkdir()
    ledger = book/'ledger.csv'
    ledger.write_text('session,nav\n2020-01-02,100\n2020-01-03,120\n2020-01-06,96\n',encoding='utf-8')
    pilot.save_json(book/'official_submission.json',dict(date_column='session',equity_column='nav'))
    pilot.save_json(book/'protocol.json',dict(strategy_id='synthetic',strategy_version='fixture'))
    out = tmp_path/'new-audit'
    out.mkdir()
    (out/'audit_packet.txt').write_text('synthetic frozen evidence',encoding='utf-8')
    score = dict(screening_status='PASS',cagr=.1,mdd=.2)
    binding = dict(ledger_sha256=pilot.digest(ledger),score_sha256=pilot.token(score))
    proofs = {}
    for model in ('codex','gemini'):
        proof = out/f'{model}-r1.json'
        pilot.save_json(proof,dict(binding=binding))
        proofs[model] = dict(file=proof.name,sha256=pilot.digest(proof))
    facts = dict(status='passed',binding=binding,score=score,hard=[],pending=[],r1=proofs)
    monkeypatch.setattr(pilot,'verify_facts',lambda *args: {'status':'passed'})
    def fake(parent, phase, who, prompt, schema, binding, **kwargs):
        assert phase == 'health' and binding[0] == facts['binding']
        report = dict(items=[dict(id=n,observation='fixture',evidence='fixture') for n in range(1,17)],
                      assessments=[dict(check=check,status=status,basis='fixture') for check,status in
                                   zip(pilot.PROFILE['metrics'],('met','unmet','met','unmet'))],summary='fixture')
        receipt = out/f'{who}-health.json'
        pilot.save_json(receipt,dict(binding=binding))
        return report,receipt
    results = pilot.healthcheck(book,ledger,score,facts,out,call=fake)
    assert {side['results']['earned'] for side in results.values()} == {10}
    assert {side['results']['assessed_weight'] for side in results.values()} == {20}
    assert {tuple(side['results']['possible_points']) for side in results.values()} == {(10,90)}
    event = pilot.compose(out,facts,results,fallback=True)
    assert pilot.read_json(event)['health'].keys() == {'codex','gemini'}


def test_design_evidence_checks_invalid_date_pages_and_unverified_fields(draft_design):
    pilot.validate_design(draft_design, {2})
    for change, message in (
        (lambda d: d.update(planned_start='?'), '计划日期'),
        (lambda d: d['handoff']['original_pages'].update(execution=[99]), '原文页码'),
        (lambda d: d['handoff']['data_inputs'][0].update(status='verified'), '覆盖依据'),
        (lambda d: d['handoff']['sample'].update(expected_check='  '), '最小验算'),
    ):
        draft = deepcopy(draft_design)
        change(draft)
        with pytest.raises(pilot.Pending, match=message):
            pilot.validate_design(draft, {2})


def test_inflight_design_keeps_legacy_request_schema(tmp_path, draft_design):
    work = tmp_path/'dual-design'
    (work/'design-0-gemini-old').mkdir(parents=True)
    legacy = {key:value for key,value in draft_design.items() if key!='handoff'}
    def fake(parent, phase, model, prompt, schema, binding, **kwargs):
        assert 'validate' not in kwargs
        receipt = parent/f'{phase}.json'
        pilot.save_json(receipt,dict(binding=binding))
        if model == 'gemini':
            assert schema == pilot.DESIGN
            return legacy, receipt
        return dict(findings=[]),receipt
    assert pilot.prepare_design(tmp_path,'fixture evidence',call=fake)[0] == legacy
    assert pilot.read_json(work/'design-contract-version.json') == {'version':1}


def test_failed_codex_waits_for_the_same_browser_reply(tmp_path):
    calls = []
    def fake(parent, phase, who, prompt, schema, binding, **kwargs):
        calls.append(who)
        if who == 'codex' and calls.count(who) == 1:
            raise pilot.Retryable(phase,'CLI timeout')
        if who == 'gemini' and calls.count(who) < 3:
            raise pilot.BrowserWait('same browser task')
        return {'model':who},parent/f'{who}.json'
    for _ in range(2):
        with pytest.raises(pilot.BrowserWait,match='same browser task'):
            pilot.pair(tmp_path,'r1','',{},[],call=fake)
    assert calls.count('codex') == 1
    assert set(pilot.pair(tmp_path,'r1','',{},[],call=fake)) == {'codex','gemini'}
    assert calls.count('codex') == 2


def test_health_retry_preserves_dual_audit_facts(tmp_path, monkeypatch):
    output = tmp_path/'dual-audit'
    output.mkdir()
    facts = dict(status='passed',codex_summary='both auditors passed')
    pilot.save_json(output/'facts.json',facts)
    monkeypatch.setattr(runner,'DUAL_PILOT',True)
    monkeypatch.setattr(runner,'dual_pilot',pilot,raising=False)
    monkeypatch.setattr(pilot,'verify_facts',lambda *args: facts)
    def no_audit(*args, **kwargs):
        pytest.fail('completed audit may not be dispatched again')
    def unavailable(*args, **kwargs):
        raise pilot.Pending('health measurement unavailable')
    monkeypatch.setattr(pilot,'dual_audit',no_audit)
    monkeypatch.setattr(pilot,'healthcheck',unavailable)
    with pytest.raises(pilot.Retryable) as held:
        runner.run_independent_audit(tmp_path,None,None,None,tmp_path)
    assert held.value.phase == 'health'
    assert (output/'health_pending.json').is_file()
    assert pilot.read_json(output/'facts.json') == facts
    monkeypatch.setattr(pilot,'healthcheck',lambda *args: {'codex':{}, 'gemini':{}})
    assert runner.run_independent_audit(tmp_path,None,None,None,tmp_path)[0] == 'passed'
    assert not (output/'health_pending.json').exists()


def test_hydrogen_receipt_rejects_wrong_cli_model():
    model = pilot.HYDROGEN_MEDIUM
    reply = {'event': 'result', 'result': {
        'status': 'SUCCESS', 'conversation_id': 'fresh', 'structured_output': {'status': 'READY'}}}

    def output(selected):
        return '\n'.join(map(json.dumps, [{'event': 'init', 'init': {'model': selected}}, reply]))

    assert pilot.decode('gemini', 0, output(model), '', expected_model=model) == ('fresh', {'status': 'READY'})
    with pytest.raises(pilot.Pending, match='指定模型不一致'):
        pilot.decode('gemini', 0, output(pilot.NEON), '', expected_model=model)

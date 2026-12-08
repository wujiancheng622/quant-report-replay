"""Offline regression fixtures for the v4.1 review and replay quality gate."""

from copy import deepcopy
from datetime import date

import pandas as pd
import pytest

import account_checks
import design_v4 as v4
import dual_pilot as pilot
import execution_profiles as profiles
import managed_replay
import quant_gate as gate
import review_preflight as market
import runner
from test_v4_universal_pipeline import candidate, cover, finding, local_receipt, proposal, resume
from v1_handoff import digest, read_json, replay_fingerprints, save_json


def issue(number='EDGE', rule='UNCOVERED', status='unverified_trigger', synthetic=False, **updates):
    return finding(status, number, **dict(dict(rule_id=rule, uses_synthetic_only=synthetic,
                                             guard_id=None, field=f'execution.{number}'), **updates))


def resolve(*findings, **options):
    return v4.resolve_review(dict(findings=list(findings)), pages=[1], **v4.V41, **options)


def run_review(candidate, designs, findings, rulings=None, calls=None):
    job,calendar,days = candidate
    facts = market.prepare(job,calendar,date(2026,7,6),universal=True)
    calls = [] if calls is None else calls

    def offline(parent, phase, who, prompt, schema, binding, **options):
        calls.append((phase,schema,prompt))
        revision = int(phase.rsplit('-',1)[1])
        if who=='gemini':
            answer = designs[revision]
        elif phase.startswith('arbitrate-'):
            assert rulings is not None
            answer = dict(rulings=rulings[revision])
        else:
            answer = dict(findings=findings[revision])
        if options.get('validate'):
            options['validate'](answer)
        return local_receipt(parent,phase,who,prompt,schema,binding,answer)

    with pytest.raises(v4.CoveragePending):
        pilot.prepare_design(job,'offline v4.1',preflight=facts,source_id='market-1',call=offline)
    return job,facts,days,calls


def change(design, number):
    result = deepcopy(design)
    result['revision_changelog'] = [dict(issue_id=number, change='按原文修复该规则')]
    return result


@pytest.mark.parametrize('rule', sorted(gate.NON_WAIVABLE_RULES))
def test_nonwaivable_rules_are_blockers_and_invalid_in_policy(tmp_path,monkeypatch,rule):
    assert resolve(issue(rule=rule, synthetic=True))['decision']=='RETURN'
    bad = tmp_path/'waivers.json'
    save_json(bad,[dict(rule_id=rule.lower(),scope='execution',reason='test')])
    monkeypatch.setattr(gate,'WAIVERS_PATH',bad)
    with pytest.raises(pilot.RecoveryHold,match='不可豁免'):
        resolve()


def test_waiver_scope_path_profile_and_canonical_digest(tmp_path):
    path = tmp_path/'waivers.json'
    entries = [dict(rule_id='UNKNOWN',scope='Execution',reason='scope'),
               dict(rule_id='STANDARD_PROFILE_COVERED',scope=profiles.PROFILE_ID.upper(),reason='profile')]
    save_json(path,entries)
    waivers,sha256 = gate.load_waivers(path)
    save_json(path,list(reversed(entries)))
    assert gate.load_waivers(path)==(waivers,sha256)
    good = issue('GOOD',rule='UNKNOWN',field='EXECUTION.rule')
    bad = issue('BAD',rule='UNKNOWN',field='rule_contract.non_execution_notes')
    profile = issue('PROFILE',rule='STANDARD_PROFILE_COVERED',field='unrelated')
    verdict = resolve(good,bad,profile,waivers=waivers)
    assert [item['issue_id'] for item in verdict['waived']]==['GOOD','PROFILE']
    assert verdict['needs_arbitration']==[bad]


@pytest.mark.parametrize('status', ['paper_conflict','verified_trigger','core_unexecutable'])
def test_strong_evidence_preempts_waivers_and_synthetic_routing(status):
    row = issue(rule='STANDARD_PROFILE_COVERED',status=status,synthetic=True,guard_id=profiles.SPLIT_GUARD)
    verdict = resolve(row)
    assert verdict['blockers']==[row]
    assert not verdict['waived'] and not verdict['runtime_guards']
    assert verdict['consistency_violations']==([] if status=='paper_conflict' else ['EDGE'])


def test_synthetic_unknown_and_explicit_guard_validation():
    plain = issue('NO-GUARD',rule='VERIFIED-DATA-TRIGGER',synthetic=True)
    guarded = issue('GUARDED',rule='VERIFIED-DATA-TRIGGER',synthetic=True,guard_id=profiles.SPLIT_GUARD)
    verdict = resolve(plain,guarded)
    assert verdict['decision']=='APPROVE_WITH_CAVEATS'
    assert verdict['filtered_noise']==[plain]
    assert [row['issue_id'] for row in verdict['runtime_guards']]==['GUARDED']
    assert resolve(issue(rule='CORE-RULE-MISSING',synthetic=True))['decision']=='RETURN'
    assert resolve(issue(rule='AN-UNKNOWN-RULE'))['decision']=='NEEDS_ARBITRATION'
    assert resolve(issue())['needs_arbitration'][0]['guard_id'] is None
    assert resolve(issue(status='verified_not_triggered'))['decision']=='APPROVE_WITH_CAVEATS'
    with pytest.raises(pilot.Pending,match='未知运行时守卫'):
        resolve(issue(guard_id='unregistered'))


def test_cross_round_same_evidence_cross_classification_and_redline():
    noise = issue(synthetic=True)
    first = resolve(noise)
    ordinary = dict(noise, rule_id='VERIFIED-DATA-TRIGGER',uses_synthetic_only=False,impact_level='core_strategy')
    second = resolve(ordinary,seen_ids=first['seen_ids'],carry=['EDGE'])
    assert second['decision']=='APPROVE_WITH_CAVEATS' and second['filtered_noise']==[noise]
    assert second['contradiction_filtered']==['EDGE']
    redline = dict(ordinary,rule_id='DATA-LOOKAHEAD',impact_level='core_strategy')
    third = resolve(redline,seen_ids=second['seen_ids'],carry=['EDGE'])
    assert third['blockers']==[redline] and not third['contradiction_filtered']
    with pytest.raises(pilot.RecoveryHold,match='无新增证据'):
        resolve(redline,seen_ids=third['seen_ids'])
    new = dict(redline,evidence='新增原页证明未来数据')
    assert resolve(new,seen_ids=third['seen_ids'])['blockers']==[new]
    conflict = dict(noise,evidence_status='paper_conflict',impact_level='core_strategy')
    assert resolve(conflict,seen_ids=first['seen_ids'],carry=['EDGE'])['blockers']==[conflict]


def test_old_contract_and_review_instructions_have_batch3_fingerprint():
    assert pilot.token([v4.FIRST_REVIEW,v4.INCREMENTAL_REVIEW,pilot.CONTRACT_V4_REVIEW])==(
        'ca8c1da0054ab9bbd9813ce4d9c1f8b7254a16021a7da5f9dff57cb92d51bf7e')
    assert pilot.conforms(dict(findings=[finding()]),pilot.CONTRACT_V4_REVIEW)
    assert not pilot.conforms(dict(findings=[finding()]),pilot.CONTRACT_V4_1_REVIEW)
    assert pilot.conforms(dict(findings=[issue()]),pilot.CONTRACT_V4_1_REVIEW)


@pytest.fixture
def chained(candidate):
    blocked = issue('CORE',rule='CORE-RULE-MISSING')
    carried = issue('EDGE',synthetic=True)
    promoted = dict(carried,rule_id='VERIFIED-DATA-TRIGGER',uses_synthetic_only=False)
    unknown = issue('NEW',rule='NEW-UNCOVERED-RULE')
    waived = issue('WAIVE',rule='STANDARD_PROFILE_COVERED')
    original = proposal()
    findings = [[blocked,carried],[promoted,unknown,waived]]
    answer = dict(issue_id='NEW',decision='caveat',reason='按标准底座实现时验算即可')
    return run_review(candidate,[original,change(original,'CORE')],findings,{1:[answer]})


def test_signed_prior_arbitration_and_waiver_bindings_in_all_three_stages(chained):
    job,facts,days,calls = chained
    work = job/'dual-design'
    assert [phase for phase,_,_ in calls]==['design-0','review-0','design-1','review-1','arbitrate-1']
    assert calls[1][1]==calls[3][1]==pilot.CONTRACT_V4_1_REVIEW
    assert calls[-1][1]==pilot.CONTRACT_V4_1_ARBITRATION
    pending = read_json(work/v4.PENDING)
    assert pending['contract_version']=='v4.1' and pending['adjudication_version']==2
    resolution = read_json(work/pending['resolution_path'])
    for key in v4.V41_BINDINGS:
        assert resolution[key]==pending[key]
    assert pending['prior_resolution_ref']['sha256']==digest(work/'review-resolution-0.json')
    assert pending['waivers_sha256']==gate.load_waivers()[1]
    assert pending['waived_findings'][0]['issue_id']=='WAIVE'
    assert pending['arbitration_receipt']['answer']['rulings'][0]['decision']=='caveat'
    assert resolution['contradiction_filtered']==['EDGE']
    cover(job,days)
    design,_,_ = resume(job,facts)
    approved = read_json(work/v4.APPROVAL)
    for key in v4.V41_BINDINGS:
        assert approved[key]==pending[key]
    verdict = v4.match(job,read_json(job/'protocol.json'),design)
    assert verdict['decision']=='APPROVE_WITH_CAVEATS' and not verdict['needs_arbitration']
    assert verdict['advisories'][0]['basis']=='implementation_check'


@pytest.mark.parametrize('tamper', ['missing','answer','request','file','prior','waived'])
def test_data_retry_holds_on_changed_binding(chained,tamper):
    job,facts,days,_ = chained
    work = job/'dual-design'
    pending = read_json(work/v4.PENDING)
    path = work/pending['resolution_path']
    resolution = read_json(path)
    receipt = resolution['arbitration_receipt']
    if tamper=='missing':
        resolution['arbitration_receipt'] = None
    elif tamper=='answer':
        receipt['answer']['rulings'][0]['decision'] = 'block'
    elif tamper=='request':
        receipt['request_sha256'] = '0'*64
    elif tamper=='file':
        (work/receipt['path']).unlink()
    elif tamper=='prior':
        prior_path = work/resolution['prior_resolution_ref']['path']
        prior = read_json(prior_path)
        save_json(prior_path,dict(prior,seen_ids={}))
        resolution['prior_resolution_ref']['sha256'] = digest(prior_path)
    else:
        resolution['waived_findings'] = []
    save_json(path,resolution)
    for key in v4.V41_BINDINGS:
        pending[key] = resolution[key]
    save_json(work/v4.PENDING,dict(pending,resolution_sha256=digest(path)))
    cover(job,days)
    with pytest.raises(pilot.RecoveryHold):
        resume(job,facts)
    assert not (job/'protocol.json').exists()


def test_waivers_pending_before_first_verification_and_drift_holds(candidate,monkeypatch):
    original = v4.approval_evidence
    validated = []
    def verify(job, approval):
        assert read_json(job/'dual-design'/v4.PENDING)==approval
        assert approval['waivers_sha256']==gate.load_waivers()[1]
        validated.append(True)
        return original(job,approval)
    waiver = issue(rule='STANDARD_PROFILE_COVERED')
    with monkeypatch.context() as during:
        during.setattr(v4,'approval_evidence',verify)
        job,facts,days,_ = run_review(candidate,[proposal()],[[waiver]])
    assert validated==[True]
    cover(job,days)
    waiver_path = job/'changed-waivers.json'
    waivers,_ = gate.load_waivers()
    waivers[0]['reason'] = '已修改原豁免理由'
    save_json(waiver_path,waivers)
    monkeypatch.setattr(gate,'WAIVERS_PATH',waiver_path)
    with pytest.raises(pilot.RecoveryHold,match='豁免指纹'):
        resume(job,facts)


def test_arbitration_block_returns_for_revision_and_signed_prior_is_recomputed(candidate):
    design = proposal()
    row = issue('UNCLASSIFIED','REVIEW-EXCEPTION')
    ruling = dict(issue_id=row['issue_id'],decision='block',reason='实际成交时序不能成立')
    job,facts,days,calls = run_review(candidate,[design,change(design,row['issue_id'])],[[row],[]],{0:[ruling]})
    assert [phase for phase,*_ in calls]==['design-0','review-0','arbitrate-0','design-1','review-1']
    first = read_json(job/'dual-design'/'review-resolution-0.json')
    assert first['decision']=='RETURN' and first['blockers'][0]['arbitration_reason']==ruling['reason']
    cover(job,days)
    resume(job,facts)


@pytest.mark.parametrize('structured', [True,False])
def test_unreported_auction_gate_returns_to_gemini_without_codex_retry(candidate,structured):
    bad = proposal()
    if structured:
        bad['data_dependencies'] = [dict(field='opening_auction_ticks',required=True)]
    else:
        bad['rule_contract']['execution']['rule'] = '09:25集合竞价逐笔数据缺失则中止正式回放'
    fixed = change(proposal(),'SOURCE-EXEC-AUCTION')
    job,_,_,calls = run_review(candidate,[bad,fixed],[[],[]])
    assert [phase for phase,*_ in calls]==['design-0','review-0','design-1','review-1']
    assert 'SOURCE-EXEC-AUCTION' in calls[2][2]
    verdict = read_json(job/'dual-design'/'review-resolution-0.json')
    blocker, = verdict['blockers']
    assert blocker['issue_id']=='SOURCE-EXEC-AUCTION' and blocker['rule_id']=='UNGROUNDED-AUCTION-GATE'


def test_same_auction_blocker_stops_without_a_third_dispatch(candidate):
    bad = proposal()
    bad['execution'] = dict(auction_matching_required=True)
    calls = []
    with pytest.raises(pilot.RecoveryHold,match='SOURCE-EXEC-AUCTION'):
        run_review(candidate,[bad,change(bad,'SOURCE-EXEC-AUCTION')],[[],[]],calls=calls)
    assert [phase for phase,*_ in calls]==['design-0','review-0','design-1','review-1']


@pytest.fixture
def replay_book(candidate):
    findings = [issue(name,synthetic=True,guard_id=guard) for name,guard in (
        ('SPLIT',profiles.SPLIT_GUARD),('SUSPEND',profiles.SUSPENDED_ACTION_GUARD),
        ('DELIST',profiles.DELIST_GUARD))]
    job,facts,days,_ = run_review(candidate,[proposal()],[findings])
    cover(job,days)
    resume(job,facts)
    protocol = read_json(job/'protocol.json')
    start,halt,delist = read_json(job/v4.CALENDAR)[:3]
    symbol = '600000.SH'
    source = 'market-notice.json'
    reference = 'reference-price.json'
    terms = 'liquidation-terms.json'
    save_json(job/source,dict(source='synthetic exchange notice'))
    save_json(job/reference,dict(source='synthetic valuation reference',price=8))
    save_json(job/terms,[dict(date=delist,symbol=symbol,source=source,settlement='cash_only',
                             cash_per_share=9,release_available_before_open=True)])
    save_json(job/'account_evidence.json',dict(quotes='quotes.csv',positions='positions.csv',
              fills='fills.csv',events='events.csv',liquidation_terms=terms))
    pd.DataFrame([dict(date=halt,symbol=symbol,suspended=1,close=8,reference_source=reference)]
                 ).to_csv(job/'quotes.csv',index=False)
    pd.DataFrame([dict(date=start,symbol=symbol,quantity=100,mark=10),
                  dict(date=halt,symbol=symbol,quantity=125,mark=8)]).to_csv(job/'positions.csv',index=False)
    pd.DataFrame([dict(date=start,symbol=symbol,quantity=100)]).to_csv(job/'fills.csv',index=False)
    events = pd.DataFrame([
        dict(date=halt,symbol=symbol,kind='share_change',source=source,action_id='RIGHT',
             quantity=25,cash_delta=0,receivable_delta=0),
        dict(date=halt,symbol=symbol,kind='distribution',source=source,action_id='RIGHT',
             quantity=0,cash_delta=0,receivable_delta=10),
        dict(date=delist,symbol=symbol,kind='liquidation',source=source,action_id='DELIST',
             quantity=-125,cash_delta=1125,receivable_delta=0)])
    events.to_csv(job/'events.csv',index=False)
    files = ['run-replay.py', source, reference, terms, 'quotes.csv', v4.GUARD_EVIDENCE]
    (job/files[0]).write_text('# synthetic fixture only\n', encoding='utf-8')
    window = protocol['formal_replay_window']
    evidence = {'SPLIT':[], 'SUSPEND':[dict(ex_date=halt,record_date=start,symbol=symbol,id='RIGHT',
        source=source,reference_price=8,reference_source=reference,share_factor=1.25,cash_per_share=0.1)],
        'DELIST':[dict(date=delist,symbol=symbol,source=source)]}
    mapping = {key:f'{key.lower()}-coverage.json' for key in evidence}
    save_json(job/v4.GUARD_EVIDENCE,mapping)
    for key,name in mapping.items():
        save_json(job/name,dict(status='verified',scope='all_replay_symbols', coverage_start=window['start'],
                               coverage_end=window['end'],events=evidence[key]))
    save_json(job/'replay_inputs.json',dict(execution=managed_replay.POLICY,entrypoint=files[0],
              files=[*files,*mapping.values()]))
    plan,expected,result = (job/name for name in managed_replay.SAMPLE_FILES)
    for path in (plan,expected):
        save_json(path,{})
    save_json(result,dict(status='verified',plan_sha256=digest(plan),expected_sha256=digest(expected),gaps={}))
    reseal(job,protocol)
    return job,protocol,events


def reseal(job,protocol):
    sample = digest(job/managed_replay.SAMPLE_FILES[-1])
    save_json(job/'replay_seal.json',dict(replay_fingerprints(job,protocol),sample_check_sha256=sample))


def test_all_three_registered_guards_pass_sealed_evidence(replay_book):
    job,protocol,_ = replay_book
    assert set(profiles.GUARD_REGISTRY)=={profiles.SPLIT_GUARD,profiles.SUSPENDED_ACTION_GUARD,profiles.DELIST_GUARD}
    v4.enforce_guards(job,job,protocol)


@pytest.mark.parametrize(('kind','message'), [
    ('share_change','归并权益'),('distribution','归并权益'),('liquidation','liquidation 冲销')])
def test_sealed_independent_event_blocks_omitted_replay_posting(replay_book,monkeypatch,kind,message):
    job,protocol,events = replay_book
    events[events['kind'].ne(kind)].to_csv(job/'events.csv',index=False)
    monkeypatch.setattr(runner,'gather_v1_evidence',lambda *_:pytest.fail('guard failure reached V1'))
    with pytest.raises(account_checks.AccountMismatch,match=message):
        runner.prepare_v1(job,job,protocol,job/'ledger.csv','market-1',0)
    (job/managed_replay.WORK).mkdir()
    with pytest.raises(account_checks.AccountMismatch,match=message):
        managed_replay.validate_publication(job,job,'fixture','attempt',job/'synthetic.log')
    failure = read_json(job/managed_replay.WORK/'failure.json')
    assert failure['status']=='account_mismatch'


@pytest.mark.parametrize(('mode','message'), [
    ('reference','依据未封存'),('terms','回收条款'),('coverage','缺完整适用范围'),
    ('split','split_factor=2')])
def test_guard_dispatch_validates_frozen_inputs(replay_book,mode,message):
    job,protocol,events = replay_book
    if mode=='reference':
        path = job/'suspend-coverage.json'
        coverage = read_json(path)
        coverage['events'][0]['reference_source'] = 'unsealed-price.json'
        save_json(path,coverage)
        save_json(job/'unsealed-price.json',dict(price=8))
    elif mode=='terms':
        save_json(job/'liquidation-terms.json',[])
    elif mode=='coverage':
        path = job/'delist-coverage.json'
        save_json(path,dict(read_json(path),status='unknown'))
    else:
        path = job/'split-coverage.json'
        coverage = read_json(path)
        coverage['events'] = [dict(symbol='600000.SH',ex_date=events.iloc[0].date,split_factor=2)]
        save_json(path,coverage)
    reseal(job,protocol)
    with pytest.raises(account_checks.AccountMismatch,match=message):
        v4.enforce_guards(job,job,protocol)


def test_independent_event_for_unheld_symbol_does_not_block(replay_book):
    job,protocol,events = replay_book
    for name in ('suspend','delist'):
        path = job/f'{name}-coverage.json'
        coverage = read_json(path)
        coverage['events'][0]['symbol'] = '600001.SH'
        save_json(path,coverage)
    events.iloc[:0].to_csv(job/'events.csv',index=False)
    reseal(job,protocol)
    v4.enforce_guards(job,job,protocol)


def test_suspended_rights_posting_must_be_incorporated_into_positions(replay_book):
    job,protocol,_ = replay_book
    positions = pd.read_csv(job/'positions.csv')
    positions.loc[1,'quantity'] = 100
    positions.to_csv(job/'positions.csv',index=False)
    with pytest.raises(account_checks.AccountMismatch,match='停牌持仓未归并'):
        v4.enforce_guards(job,job,protocol)


def test_verified_not_triggered_and_caveat_downgrade_never_false_block():
    import quant_gate
    waivers, _ = quant_gate.load_waivers()
    verdict = quant_gate.evaluate_design_gate([
        finding('CLOSED-PIT', rule_id='DATA-LOOKAHEAD', evidence_status='verified_not_triggered',
                verification_action='caveat', guard_params={'symbol': None}, uses_synthetic_only=False),
        finding('CLOSED-CORE', rule_id='CORE-RULE-MISSING', evidence_status='verified_not_triggered',
                verification_action='caveat', guard_params={'symbol': None}, uses_synthetic_only=False),
        finding('DEFER-S4', rule_id='CORE-RULE-MISSING', evidence_status='unverified_trigger',
                verification_action='caveat', guard_params={'symbol': None}, uses_synthetic_only=False),
    ], waivers=waivers, execution_profile_id='cn_daily_standard_v1')
    assert verdict['blockers'] == []
    assert verdict['decision'] == 'APPROVE_WITH_CAVEATS'
    assert len(verdict['advisories']) == 3

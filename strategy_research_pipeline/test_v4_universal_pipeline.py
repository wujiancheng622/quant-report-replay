"""Offline fixtures for the v4 design, coverage, cash and submission contracts."""

from copy import deepcopy
from datetime import date
from pathlib import Path
from types import SimpleNamespace
import json
import sys

import pandas as pd
import pytest

import account_checks
import design_v4 as v4
import dual_pilot as pilot
import execution_profiles as profiles
import gemini_web
import managed_replay
import review_preflight as market
import runner
import tushare_probe
from v1_handoff import check_research_freeze, digest, read_json, replay_fingerprints, save_json


@pytest.fixture
def candidate(tmp_path,monkeypatch):
    (tmp_path/'source.pdf').write_bytes(b'synthetic PDF')
    (tmp_path/'source.txt').write_text('--- PDF 第 1 页 ---\n全A股按收盘信号轮动。',encoding='utf-8')
    calendar = tmp_path/'market_calendar.json'
    days = pd.bdate_range('2018-01-02','2026-07-05').strftime('%Y-%m-%d').tolist()
    save_json(calendar,dict(source='Tushare trade_cal SSE+SZSE',start='2018-01-01',
                           end='2026-07-05',sessions=days))
    monkeypatch.setattr(market,'fetch_sample',lambda provider,request:(
        request['fields'].split(','),[{key:1 for key in request['fields'].split(',')}]))
    monkeypatch.setattr(pilot,'FORMAL_MODEL_POLICY',dict(pilot.MODEL_DEFAULTS))
    return tmp_path,calendar,days


def proposal(*, warmup=350):
    return dict(title='全 A 股夹具',source_kind='original',planned_start='2000-01-01',planned_end='2012-01-01',
                paper_window=dict(start='1998-01-01',end='2012-01-01'),
                market_request=dict(symbols=[],warmup_sessions=warmup),
                rule_contract={key:dict(kind='paper',rule='按原页执行，收盘选股次日成交',basis='第1页')
                               for key in pilot.RULE_FIELDS},caveats=[],handoff=dict(
                    original_pages={key:[1] for key in pilot.RULE_FIELDS},
                    data_inputs=[dict(field='a_share_daily_ohlcv',source='Tushare',known_at='收盘',
                                      status='unverified',coverage_start=None,coverage_end=None,
                                      evidence='待独立覆盖回执',proxy=None)],
                    sample=dict(rule='execution',inputs='前日信号及次日价',calculation='次日成交',
                                expected_check='使用次日价格',basis='独立验算')))


def finding(status='unverified_trigger',number='EDGE-1',**updates):
    return dict(dict(issue_id=number,field='corporate_actions',original_pages=[1],evidence='拆并股待核',
                     impact='持仓股数可能变化',acceptance='核对公司行为实际记录',
                     impact_level='execution_edge',trigger_condition='有拆并股',
                     applicable_window=None,evidence_source='第1页与公司行为范围',
                     evidence_status=status,verification_action='block_design',
                     guard_id=profiles.SPLIT_GUARD,guard_params={}),**updates)


def local_receipt(parent,phase,who,prompt,schema,binding,answer):
    policy = pilot.run_model_policy(parent.parent,freeze=True,parent=parent)
    version = policy['protocol_version']
    model,effort = pilot.phase_settings(parent,phase,who,prompt,schema,binding,(),'high',policy)
    signature = pilot.token(pilot.request_fields(phase,who,model,effort,prompt,schema,binding,(),version))
    root = parent/f'{phase}-{who}-{signature[:20]}'
    receipt = root/'receipt.json'
    options = dict(signature=signature,protocol_version=version,policy=policy,
                   expected_model=model,expected_effort=effort)
    if receipt.is_file():
        recovered,_ = pilot.verify_dispatch_receipt(receipt,phase,who,binding,prompt,schema,**options)
        return recovered,receipt
    attempt = root/'abcdef0123456789'
    attempt.mkdir(parents=True)
    record = dict(request_sha256=signature,model=model,effort=effort,binding=binding,skills={})
    if version==2:
        record['protocol_version'] = 2
    save_json(attempt/'dispatch.json',record)
    save_json(attempt/'schema.json',schema)
    (attempt/'input.txt').write_bytes(prompt.encode())
    (attempt/'wire.bin').write_bytes(pilot.cli_wire(who,prompt))
    if who=='codex':
        events = [dict(type='thread.started',thread_id='synthetic'),
                  dict(type='item.completed',item=dict(type='agent_message',text=json.dumps(answer))),
                  dict(type='turn.completed')]
    else:
        events = [dict(event='init',init=dict(model=model)),dict(event='result',result=dict(
            conversation_id='synthetic',status='SUCCESS',structured_output=answer))]
    (attempt/'stdout.txt').write_text('\n'.join(map(json.dumps,events)),encoding='utf-8')
    (attempt/'stderr.txt').touch()
    return pilot.commit_attempt(root,attempt,phase,who,prompt,schema,record,'synthetic',answer,options)


def models(design,findings,calls):
    def call(parent,phase,who,prompt,schema,binding,**options):
        calls.append((phase,schema,prompt))
        if who=='gemini':
            reply = design(phase) if callable(design) else design
        else:
            reply = dict(findings=findings(phase) if callable(findings) else findings)
        if options.get('validate'):
            options['validate'](reply)
        return local_receipt(parent,phase,who,prompt,schema,binding,reply)
    return call


def use_legacy_v4(job):
    work = job/'dual-design'
    work.mkdir(exist_ok=True)
    save_json(work/v4.VERSION_FILE, {'version': 4})


def prepare(candidate,findings=()):
    job,calendar,days = candidate
    use_legacy_v4(job)
    facts = market.prepare(job,calendar,date(2026,7,6),universal=True)
    calls = []
    reply = models(proposal(),list(findings),calls)
    with pytest.raises(v4.CoveragePending):
        pilot.prepare_design(job,'fixture',preflight=facts,source_id='market-1',call=reply)
    return job,facts,days,calls


def cover(job,days,*,excluded=(),trim_field=None):
    work = job/'dual-design'
    request = read_json(work/'coverage_pending.json')
    files = {}
    for field,scope in request['required']:
        if field=='calendar' or field in excluded:
            continue
        covered = days[1:] if field==trim_field else days
        columns = list(market.MARKET_FIELDS[field])
        raw = f'review-preflight/{field}.data.json'
        save_json(job/raw,[dict.fromkeys(columns,1)])
        name = f'review-preflight/{field}.receipt.json'
        save_json(job/name,dict(field=field,scope=scope,status='ok',provider='Tushare',columns=columns,
                  request=market.request_spec('daily',{},','.join(columns)),data=raw,sha256=digest(job/raw),
                  coverage_start=covered[0],coverage_end=covered[-1],sessions=covered))
        files[name] = digest(job/name)
    save_json(job/market.SUPPLEMENT,dict(preflight_sha256=request['preflight_sha256'],
              design_token=request['design_token'],receipts=files))


def resume(job,facts):
    return pilot.prepare_design(job,'fixture',preflight=facts,source_id='market-1',
                                call=lambda *_a,**_k:pytest.fail('an accepted review was redispatched'))


@pytest.fixture
def guarded(candidate):
    job,facts,days,_ = prepare(candidate,[finding()])
    cover(job,days)
    final,_,_ = resume(job,facts)
    return job,final,read_json(job/'protocol.json')


def test_all_a_market_projection_uses_session_endpoints_and_cached_samples(candidate,monkeypatch):
    job,calendar,days = candidate
    calls = []
    def fetch(provider,request):
        calls.append((provider,request['api']))
        if provider=='QMT 8002':
            raise RuntimeError('HTTP 429 mocked')
        if request['api']=='stock_basic':
            return ['ts_code'],[{'ts_code':'600000.SH'}]
        if request['api']=='suspend_d':
            day = request['params']['trade_date']
            return ['suspend_type'],[],dict(verified=True,start=day,end=day)
        fields = request['fields'].split(',')
        return fields,[dict.fromkeys(fields,1)]
    monkeypatch.setattr(market,'fetch_sample',fetch)
    facts = market.prepare(job,calendar,date(2026,7,6),universal=True)
    caps = facts['market_capabilities']
    assert set(caps)==set(market.MARKET_FIELDS)
    assert facts['market']=={}
    assert facts['calendar']==dict(first=days[0],last=days[-1],sessions_count=len(days))
    assert facts['last_complete_session']==days[-1]
    assert caps['a_share_universe']['status']=='field_absent'
    assert caps['a_share_suspension']['status']=='verified_empty'
    assert caps['a_share_daily_ohlcv']['status']=='unverified'
    assert caps['a_share_daily_ohlcv']['coverage_start'] is None
    assert all(digest(job/name)==h for name,h in facts['files'].items())
    calls.clear()
    market.market_capabilities(job,facts['calendar'],date(2026,7,5),fetch=fetch)
    assert calls==[('QMT 8002','market_data')]*4
    sample = read_json(job/caps['a_share_suspension']['sample_receipt'])
    (job/sample['data']).write_bytes(b'changed content')
    calls.clear()
    market.market_capabilities(job,facts['calendar'],date(2026,7,5),fetch=fetch)
    assert ('Tushare','suspend_d') in calls


def test_tushare_reuses_only_empty_with_matching_covered_request(tmp_path,monkeypatch):
    monkeypatch.setattr(tushare_probe,'fetch_request',lambda request:pd.DataFrame(columns=['suspend_type']))
    request = market.request_spec('suspend_d',dict(trade_date='20200102'),'suspend_type')
    receipt = tushare_probe.run_probe(tmp_path,'probe.json',request)
    with pytest.raises(ValueError,match='覆盖凭证'):
        tushare_probe.run_probe(tmp_path,'probe.json',request,reuse=True)
    receipt['coverage'] = dict(verified=True,start='20200102',end='20200102')
    save_json(tmp_path/'probe.json',receipt)
    assert tushare_probe.run_probe(tmp_path,'probe.json',request,reuse=True)['reused']
    with pytest.raises(ValueError,match='请求不一致'):
        tushare_probe.run_probe(tmp_path,'probe.json',dict(request,params={'trade_date':'20200103'}),reuse=True)
    (tmp_path/receipt['data']).write_bytes(b'tampered')
    with pytest.raises(ValueError,match='数据指纹'):
        tushare_probe.run_probe(tmp_path,'probe.json',request,reuse=True)


def test_etf_path_is_unchanged_and_v4_keeps_more_than_300_observations(candidate,monkeypatch):
    job,calendar,days = candidate
    (job/'source.txt').write_text('510300.SH',encoding='utf-8')
    calls = []
    def probe(job,path,request):
        fields = request['fields'].split(',')[2:]
        dates = [day.replace('-','') for day in days if
                 request['params']['start_date']<=day.replace('-','')<=request['params']['end_date']]
        name = Path(path).with_suffix('.parquet').as_posix()
        pd.DataFrame([dict(ts_code='510300.SH',trade_date=day,**dict.fromkeys(fields,1)) for day in dates],
                     columns=request['fields'].split(',')).to_parquet(job/name,index=False)
        receipt = dict(status='ok' if dates else 'empty',receipt=path,data=name,sha256=digest(job/name),
                       rows=len(dates),provider='Tushare',request=request)
        save_json(job/path,receipt)
        calls.append(request['api'])
        return receipt
    monkeypatch.setattr(market,'run_probe',probe)
    monkeypatch.setattr(market,'fetch_sample',lambda *_:pytest.fail('ETF path entered universal sample probe'))
    facts = market.prepare(job,calendar,date(2026,7,6),universal=True)
    assert set(calls)=={'fund_daily','fund_adj'}
    assert 'market_capabilities' not in facts
    assert facts['market']['510300.SH']['observation_dates']==days
    legacy,_ = market.coverage(job,'510300.SH',job/market.FOLDER/'calendar.json',date(2026,7,5))
    assert legacy['observation_dates']==days[:300]
    design = proposal()
    design['market_request']['symbols'] = ['510300.SH']
    assert market.formal_windows(job,facts,design,pilot.token(design))['formal_replay_window']['start']==days[350]


def test_pending_v4_freezes_only_after_verified_common_history(candidate):
    job,facts,days,calls = prepare(candidate,[finding()])
    work = job/'dual-design'
    assert read_json(work/v4.VERSION_FILE)=={'version':4}
    assert [schema for _,schema,_ in calls]==[pilot.CONTRACT_V4_DESIGN,pilot.CONTRACT_V4_REVIEW]
    pending = (work/v4.PENDING).read_bytes()
    for path in (work/v4.APPROVAL,job/'protocol.json',job/'freeze_receipt.json'):
        assert not path.exists()
    cover(job,days,excluded={'a_share_suspension'})
    with pytest.raises(v4.CoveragePending,match='a_share_suspension'):
        resume(job,facts)
    cover(job,[day for day in days if day>='2020-01-03'])
    with pytest.raises(v4.CoveragePending,match='2020 年首个'):
        resume(job,facts)
    assert (work/v4.PENDING).read_bytes()==pending and not (job/'protocol.json').exists()
    cover(job,days,trim_field='a_share_turnover')
    final,_,_ = resume(job,facts)
    approved = read_json(work/v4.APPROVAL)
    protocol = check_research_freeze(job,'market-1')
    assert final['paper_window']==dict(start='1998-01-01',end='2012-01-01')
    assert final['common_data_coverage']==dict(start=days[1],end=days[-1])
    assert final['formal_replay_window']==dict(start=days[351],end=days[-1])
    assert protocol['v1_preflight']['planned_start']==days[351]
    assert protocol['v1_preflight']['planned_end']==days[-1]
    assert protocol['v1_preflight']['initial_capital']==10_000_000
    assert approved['runtime_guards']==protocol['runtime_guards']
    assert not (work/v4.PENDING).exists()
    prior = {path:path.read_bytes() for path in (work/v4.APPROVAL,job/'protocol.json',job/'freeze_receipt.json')}
    assert resume(job,facts)[0]==final
    assert all(path.read_bytes()==blob for path,blob in prior.items())


def test_missing_calendar_accepts_signed_design_and_requires_an_independent_calendar(candidate):
    job,calendar,days = candidate
    initial = calendar.read_bytes()
    calendar.unlink()
    job,facts,_,_ = prepare(candidate)
    assert facts['market_capabilities']['calendar']['status']=='unverified'
    cover(job,days)
    with pytest.raises(v4.CoveragePending,match='calendar/CN'):
        resume(job,facts)
    supplemental = job/market.SUPPLEMENT
    proof = read_json(supplemental)
    path = job/market.FOLDER/'provider-calendar.json'
    path.write_bytes(initial)
    proof['calendar'] = dict(path=path.relative_to(job).as_posix(),sha256='0'*64)
    save_json(supplemental,proof)
    with pytest.raises(v4.CoveragePending,match='日历指纹'):
        resume(job,facts)
    proof['calendar']['sha256'] = digest(path)
    save_json(supplemental,proof)
    assert resume(job,facts)[0]['formal_replay_window']['start']==days[350]


def test_interrupted_final_approval_reuses_durable_protocol(candidate,monkeypatch):
    job,facts,days,_ = prepare(candidate,[finding()])
    cover(job,days)
    original = v4.immutable_json
    def interrupt(path,value):
        if path.name==v4.APPROVAL:
            raise OSError('fixture approval write interruption')
        original(path,value)
    with monkeypatch.context() as crash:
        crash.setattr(v4,'immutable_json',interrupt)
        with pytest.raises(pilot.RecoveryHold,match='approval write interruption'):
            resume(job,facts)
    work = job/'dual-design'
    assert (work/v4.PENDING).is_file() and not (work/v4.APPROVAL).exists()
    artifacts = {job/name:(job/name).read_bytes() for name in ('protocol.json','freeze_receipt.json')}
    resume(job,facts)
    assert (work/v4.APPROVAL).is_file() and not (work/v4.PENDING).exists()
    assert all(path.read_bytes()==value for path,value in artifacts.items())


def test_runner_queues_same_candidate_as_data_retry_and_resumes_its_signed_design(candidate,monkeypatch):
    job,calendar,days = candidate
    use_legacy_v4(job)
    calls = []
    offline_models = models(proposal(),[],calls)
    orig_prepare = pilot.prepare_design
    monkeypatch.setattr(pilot,'prepare_design',lambda *a,**kw:orig_prepare(*a,call=offline_models,**kw))
    monkeypatch.setattr(runner,'DUAL_PILOT',True)
    monkeypatch.setattr(runner,'dual_pilot',pilot,raising=False)
    monkeypatch.setattr(runner,'RUNTIME',job)
    monkeypatch.setattr(runner,'refresh_calendar',lambda *_:calendar)
    monkeypatch.setattr(runner,'wsl_path',lambda path:str(path))
    monkeypatch.setattr(runner,'forecast_start',lambda *_:({},None))
    monkeypatch.setattr(runner,'job_directory',lambda row:job)
    monkeypatch.setattr(runner,'research_run_id',lambda row:'candidate-run')
    monkeypatch.setattr(runner,'load_source',lambda *_:None)
    monkeypatch.setattr(runner,'catalog_id',lambda *_:{'id':'market-1'})
    monkeypatch.setattr(runner,'start_research',lambda *_:None)
    monkeypatch.setattr(runner,'summarize',lambda *_:None)
    monkeypatch.setattr(runner,'emit',lambda *_:None)
    updates = []
    monkeypatch.setattr(runner,'update',lambda db,sha,**patch:updates.append((sha,patch)))
    monkeypatch.setattr(runner,'model_run',lambda *_a,**_k:pytest.fail('model reached before coverage'))
    row = dict(sha=digest(job/'source.pdf'),title='fixture',status='research',pending_audit=None,retest=0)
    runner.process(None,row)
    assert updates[-1][0]==row['sha'] and updates[-1][1]['status']=='data_retry'
    assert updates[-1][1]['candidate']=='market-1'
    cover(job,days)
    monkeypatch.setattr(runner,'refresh_calendar',lambda *_:pytest.fail('pending resume refreshed the pinned calendar'))
    stages = []
    def model_run(job,phase,*_args,stage,**_kwargs):
        stages.append((phase,stage))
        assert check_research_freeze(job,'market-1')['formal_replay_window']['end']==days[-1]
        return dict(status='frozen' if stage=='plan' else 'unverified',reason='synthetic handoff')
    monkeypatch.setattr(runner,'model_run',model_run)
    out,_ = runner.research_result(None,dict(row,status='data_retry'),job,{'id':'market-1'})
    assert out['reason']=='synthetic handoff'
    assert stages==[('research_plan','plan'),('research_implementation','implement')]
    assert [phase for phase,*_ in calls]==['design-0','review-0']


@pytest.mark.parametrize('field,value',[('execution_profile_id','fake'),('execution_profile_sha256','0'*64),
    ('runtime_guards',[]),('formal_replay_window',{'start':'2020-01-02','end':'2026-01-02'})])
def test_match_protocol_blocks_v4_tampering(guarded,field,value):
    job,design,protocol = guarded
    assert protocol['execution_profile_sha256']==profiles.EXECUTION_PROFILE_SHA256==(
        '8e7afdc1647167a29b79d4ba20a961dd7d326808ead24e762dcf4f32a57ca45d')
    pilot.match_protocol(job,design)
    save_json(job/'protocol.json',dict(protocol,**{field:value}))
    with pytest.raises(pilot.Pending,match='不一致'):
        pilot.match_protocol(job,design)


def replay_inputs(job,protocol,mode):
    (job/'run-replay.py').write_text('# synthetic entrypoint, never executed\n',encoding='utf-8')
    files = ['run-replay.py','corporate-actions.json']
    window = protocol['formal_replay_window']
    events = ([dict(ex_date=window['start'],symbol='600000.SH',split_factor=2)] if mode=='hit' else [])
    save_json(job/'corporate-actions.json',dict(status='verified',scope='all_replay_symbols',
        coverage_start=window['start'],coverage_end=window['end'],events=events))
    if mode!='missing':
        files.append(v4.GUARD_EVIDENCE)
        save_json(job/v4.GUARD_EVIDENCE,{'EDGE-1':'corporate-actions.json'})
    save_json(job/'replay_inputs.json',dict(execution=managed_replay.POLICY,entrypoint=files[0],files=files))
    plan,expected,result = (job/name for name in managed_replay.SAMPLE_FILES)
    for path in (plan,expected):
        save_json(path,{})
    save_json(result,dict(status='verified',plan_sha256=digest(plan),expected_sha256=digest(expected),gaps={}))
    save_json(job/'replay_seal.json',dict(replay_fingerprints(job,protocol),sample_check_sha256=digest(result)))


@pytest.mark.parametrize('mode',['missing','hit','unknown','cleared','pass'])
def test_common_v1_gate_precedes_evidence_and_official_scoring(guarded,mode,monkeypatch):
    job,_,protocol = guarded
    replay_inputs(job,protocol,mode)
    book = job/'resumed-book'
    book.mkdir()
    if mode in ('unknown','cleared'):
        guards = [dict(protocol['runtime_guards'][0],guard_id='unknown')] if mode=='unknown' else []
        protocol = dict(protocol,runtime_guards=guards)
        save_json(job/'protocol.json',protocol)
    save_json(book/'protocol.json',protocol)
    # A copied child book must still use the independently signed root verdict.
    if mode in ('missing','hit','pass'):
        for path in (job/'replay_inputs.json',job/'replay_seal.json',job/'run-replay.py',
                     job/v4.GUARD_EVIDENCE,job/'corporate-actions.json',job/'freeze_receipt.json',
                     *(job/name for name in managed_replay.SAMPLE_FILES)):
            if path.is_file():
                (book/path.name).write_bytes(path.read_bytes())
    ledger = book/'ledger.csv'
    ledger.write_text('synthetic',encoding='utf-8')
    submission = job/'official_submission.json'
    if mode=='pass':
        monkeypatch.setattr(runner,'gather_v1_evidence',lambda *_:([],[],[]))
        monkeypatch.setattr(runner,'verify_account',lambda *_:None)
        assert runner.prepare_v1(job,book,protocol,ledger,'market-1',None)['run_role']=='OFFICIAL_MAIN'
        return
    monkeypatch.setattr(runner,'gather_v1_evidence',lambda *_:pytest.fail('guard failure reached V1 evidence'))
    with pytest.raises(account_checks.AccountMismatch):
        runner.prepare_v1(job,book,protocol,ledger,'market-1',None)
    assert not (job/'v1_quality.json').exists()
    save_json(submission,dict(ledger_path='resumed-book/ledger.csv'))
    monkeypatch.setattr(runner,'official_inputs',lambda *_:pytest.fail('guard failure reached V1 evaluation'))
    with pytest.raises(account_checks.AccountMismatch):
        runner.evaluate_verified(job,submission,job/'v1_result.json')
    assert not (job/'v1_result.json').exists()


@pytest.mark.parametrize('mode',['missing','hit','pass'])
@pytest.mark.parametrize('recover',[False,True])
def test_managed_publication_applies_guard_on_fresh_and_recovered_rename(guarded,monkeypatch,mode,recover):
    job,_,protocol = guarded
    replay_inputs(job,protocol,mode)
    managed_replay.arm(job,'market-1')
    monkeypatch.setitem(sys.modules,'fcntl',SimpleNamespace(LOCK_EX=1,LOCK_NB=2,flock=lambda *_:None))
    runs = []
    def fake_replay(book,request,*args):
        runs.append(book)
        days = read_json(book/v4.CALENDAR)
        pd.DataFrame(dict(date=days,equity=10000000)).to_csv(book/request['ledger'],index=False)
    monkeypatch.setattr(managed_replay,'replay',fake_replay)
    if recover:
        with monkeypatch.context() as crash:
            crash.setattr(managed_replay,'validate_publication',lambda *_:None)
            crash.setattr(Path,'rename',lambda *_:(_ for _ in ()).throw(OSError('synthetic rename interruption')))
            with pytest.raises(OSError,match='rename interruption'):
                managed_replay.run(job)
    if mode=='pass':
        assert managed_replay.run(job)==0
        assert managed_replay.published(job)['status']=='completed'
    else:
        with pytest.raises(account_checks.AccountMismatch,match='守卫'):
            managed_replay.run(job)
        assert not (job/managed_replay.BOOK).exists()
        failure = read_json(job/managed_replay.WORK/'failure.json')
        assert failure['status']=='account_mismatch'
        with pytest.raises(account_checks.AccountMismatch):
            managed_replay.replay_failure(job)
        with pytest.raises(account_checks.AccountMismatch):
            managed_replay.run(job)
    assert len(runs)==1


def test_managed_guard_failure_propagates_across_worker_transport(guarded,monkeypatch):
    job,_,protocol = guarded
    replay_inputs(job,protocol,'missing')
    managed_replay.arm(job,'market-1')
    request = job/managed_replay.WORK/'request.json'
    save_json(request.parent/'failure.json',dict(status='account_mismatch',request_sha256=digest(request),
              reason='synthetic runtime guard block'))
    monkeypatch.setattr(runner,'wsl_path',lambda path:str(path))
    monkeypatch.setattr(runner,'wsl_command',lambda *_:['worker-fixture'])
    monkeypatch.setattr(runner.subprocess,'run',lambda *_a,**_k:SimpleNamespace(
        returncode=managed_replay.ACCOUNT_MISMATCH))
    with pytest.raises(account_checks.AccountMismatch,match='synthetic runtime guard block'):
        runner.run_program_replay(job,'market-1')


def test_distribution_cash_before_open_v4_and_v3_remain_distinct(tmp_path):
    save_json(tmp_path/'source.json',{'source':'synthetic exchange evidence'})
    days = ['2026-07-01','2026-07-02','2026-07-03','2026-07-06']
    action = dict(id='PAY',symbol='600000.SH',source='source.json',record_date=days[0],
                  ex_date=days[1],pay_date=days[2],cash_per_share=1)
    holdings = dict(on_date={day:{'600000.SH':100} for day in days},
                    spans={'600000.SH':(days[0],days[-1])})
    coverage = [dict(symbol='600000.SH',start=days[0],end=days[-1],source='source.json')]
    seal = dict(files={'source.json':digest(tmp_path/'source.json')})
    def check(posted,standard,**updates):
        events = pd.DataFrame([dict(date=day,kind=kind,action_id='PAY',symbol='600000.SH',
                                    source='source.json',cash_delta=cash,receivable_delta=due)
                              for day,kind,cash,due in [(days[1],'distribution',0,100),
                                                      (posted,'settlement',100,-100)]])
        account_checks.verify_distributions(tmp_path,{},seal,days,holdings,events,
            dict(coverage=coverage,actions=[dict(action,**updates)]),standard=standard)
    check(days[2],False)
    check(days[3],True)
    check(days[2],True,pay_available_before_open=True)
    with pytest.raises(account_checks.AccountMismatch):
        check(days[2],True)
    with pytest.raises(account_checks.AccountMismatch):
        check(days[3],False)


def test_v4_liquidation_recovery_stays_receivable_until_release(tmp_path):
    days = ['2026-07-03','2026-07-06']
    key = dict(symbol='600000.SH',source='liquidation-evidence.json')
    terms = tmp_path/'terms.json'
    term = dict(key,id='LIQ',date=days[0],cash_release_date=days[0])
    save_json(terms,[term])
    post = dict(key,date=days[0],kind='liquidation',cash_delta=0,receivable_delta=100)
    release = dict(key,date=days[1],kind='settlement',action_id='LIQ',cash_delta=100,receivable_delta=-100)
    assert account_checks.verify_liquidation_releases(terms,days,pd.DataFrame([post,release]))=={1}
    immediate = pd.DataFrame([dict(post,cash_delta=100,receivable_delta=0)])
    with pytest.raises(account_checks.AccountMismatch,match='早于可用日'):
        account_checks.verify_liquidation_releases(terms,days,immediate)
    save_json(terms,[dict(term,release_available_before_open=True)])
    assert account_checks.verify_liquidation_releases(terms,days,immediate)==set()


def test_program_verdict_and_cross_round_issue_identity():
    assert v4.resolve_review({'findings':[]},pages=[1])['decision']=='APPROVE'
    no_trigger = finding()
    verdict = v4.resolve_review({'findings':[no_trigger]},pages=[1])
    assert verdict['decision']=='APPROVE_WITH_CAVEATS' and not verdict['blockers']
    assert verdict['runtime_guards'][0]['issue_id']=='EDGE-1'
    assert verdict['advisories'][0]['verification_action']=='runtime_guard_halt'
    conflict = finding('paper_conflict',number='ORIG-1',field='signal',trigger_condition='原文信号被替换')
    first = v4.resolve_review({'findings':[conflict,no_trigger]},pages=[1])
    assert first['decision']=='RETURN' and first['blockers']==[conflict]
    checks = dict(pages=[1],seen_ids=first['seen_ids'],carry=['EDGE-1'])
    assert v4.resolve_review({'findings':[no_trigger]},**checks)['decision']=='APPROVE_WITH_CAVEATS'
    with pytest.raises(pilot.Pending,match='编号'):
        v4.resolve_review({'findings':[dict(no_trigger,field='other')]},**checks)
    with pytest.raises(pilot.Pending,match='重复打回'):
        v4.resolve_review({'findings':[conflict,no_trigger]},**checks)
    with pytest.raises(pilot.Pending,match='裁决矛盾'):
        v4.resolve_review({'findings':[dict(no_trigger,evidence_status='verified_trigger')]},**checks)
    with pytest.raises(pilot.Pending,match='缺沿用'):
        v4.resolve_review({'findings':[]},**checks)


def test_v4_incremental_review_uses_changelog_and_preserves_prior_advisory(candidate):
    job,calendar,days = candidate
    use_legacy_v4(job)
    facts = market.prepare(job,calendar,date(2026,7,6),universal=True)
    original = proposal()
    fixed = deepcopy(original)
    fixed['rule_contract']['signal']['rule'] = '维持原文收盘信号定义'
    fixed['revision_changelog'] = [dict(issue_id='ORIG-1',change='按第1页修复信号')]
    conflict = finding('paper_conflict',number='ORIG-1',field='signal',trigger_condition='换信号')
    calls = []
    fake = models(lambda phase:original if phase.endswith('-0') else fixed,
        lambda phase:[conflict,finding()] if phase.endswith('-0') else [finding()],calls)
    with pytest.raises(v4.CoveragePending):
        pilot.prepare_design(job,'fixture',preflight=facts,source_id='market-1',call=fake)
    assert [phase for phase,*_ in calls]==['design-0','review-0','design-1','review-1']
    assert v4.INCREMENTAL_REVIEW in calls[-1][2] and 'revision_changelog' in calls[-1][2]
    assert read_json(job/'dual-design'/'review-resolution-1.json')['runtime_guards'][0]['issue_id']=='EDGE-1'


def test_v3_receipts_are_byte_stable_and_repair_uses_distinct_identity(candidate,monkeypatch):
    job,calendar,_ = candidate
    work = job/'dual-design'
    work.mkdir()
    save_json(work/v4.VERSION_FILE,{'version':3})
    facts = market.prepare(job,calendar,date(2026,7,6))
    design = {key:value for key,value in proposal().items() if key!='paper_window'}
    calls = []
    fake = models(design,[],calls)
    approved = pilot.prepare_design(job,'fixture',preflight=facts,call=fake)
    assert [schema for _,schema,_ in calls]==[pilot.PREFLIGHT_DESIGN,pilot.PREFLIGHT_REVIEW]
    originals = {path:path.read_bytes() for path in work.rglob('*') if path.is_file() and path.suffix!='.lock'}
    assert pilot.prepare_design(job,'fixture',preflight=facts,call=fake)==approved
    assert all(path.read_bytes()==raw for path,raw in originals.items())
    phases = [path for path in originals if path.name=='receipt.json']
    assert len(phases)==2
    (work/v4.APPROVAL).rename(work/'original-approval.json')
    index = work/'.design-0-gemini-current.json'
    save_json(index,dict(legacy='frozen v3 index'))
    index_bytes = index.read_bytes()
    seed = work/'supplemental-design-repair.json'
    issue = dict(issue_id='ORIG-1',category='timing',basis='information_unavailable_at_trade',
                 field='execution',evidence='盘后形成',impact='时点错误',acceptance='使用下一开市日')
    save_json(seed,dict(source_sha256=digest(job/'source.pdf'),previous_design='design_spec.json',
                        previous_design_sha256=digest(work/'design_spec.json'),findings=[issue],facts=[]))
    identity = digest(seed)[:8]
    pilot.prepare_design(job,'fixture',preflight=facts,call=fake)
    phase = f'repair-{identity}-design-0'
    assert [name for name,*_ in calls[-2:]]==[phase,f'repair-{identity}-review-0']
    assert index.read_bytes()==index_bytes and all(path.read_bytes()==originals[path] for path in phases)
    pilot.prepare_design(job,'fixture',preflight=facts,call=lambda *_a,**_k:pytest.fail('v3 repair redispatched'))
    monkeypatch.setenv('QUANT_DUAL_ROOT',str(job))
    parent = job/'runner'/'jobs'/'fixture'/'dual-design'
    parent.mkdir(parents=True)
    config = {'fixture':{'design':dict(lane='d',task_url='https://gemini.google.com/app/123'),
                         'audit':dict(lane='a',task_url='https://gemini.google.com/app/456')}}
    monkeypatch.setattr(gemini_web,'route_config',lambda *_:config)
    monkeypatch.setattr(gemini_web,'rotation_identity',lambda route:(route['lane'],route['task_url']))
    assert gemini_web.route(parent,phase)[:2]==('d','https://gemini.google.com/app/123')

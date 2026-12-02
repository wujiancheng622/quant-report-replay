"""Isolated synthetic probes. A mock SMTP relay prevents external mail."""

from datetime import date, timedelta
from collections import Counter
from contextlib import closing
from pathlib import Path
import json
import os
import tempfile
from types import SimpleNamespace
from threading import Barrier, Lock
from unittest.mock import patch

import pandas as pd

import runner
import replay_sample
from market_calendar import SOURCE
from v1_handoff import freeze_sample, replay_fingerprints, seal_replay, seal_research


def write_account_fixture(job, days, balances, opening_fee, impossible_turnover=False):
    prices = [nav/1000 for nav in balances]
    stamp = [day.isoformat() for day in days]
    quotes = pd.DataFrame(dict(date=stamp,symbol='fixture.SH',open=prices,high=prices,low=prices,close=prices,
                               volume=1000000,upper=[p*1.1 for p in prices],lower=[p*.9 for p in prices],
                               suspended=0,buy_min=100,buy_step=100,t_plus=1))
    if impossible_turnover:
        quotes.loc[0,'high'] += 10
        quotes['amount'] = quotes['high']*quotes['volume']
    quotes.to_csv(job/'prices.csv',index=False)
    pd.DataFrame([dict(symbol='*',side='buy',start=stamp[0],end=stamp[-1],commission_rate=0,
                       min_commission=opening_fee,tax_rate=0,other_rate=0,slippage_rate=0)]
                 ).to_csv(job/'fee_schedule.csv',index=False)
    runner.atomic_text(job/'account.py','# isolated account fixture\n')
    runner.atomic_text(job/'cash_source.txt','synthetic distribution feed, no events')
    runner.save_json(job/'cash_actions.json',dict(coverage=[dict(symbol='fixture.SH',start=stamp[0],
                    end=stamp[-1],source='cash_source.txt')],actions=[]))
    runner.save_json(job/'replay_inputs.json',dict(entrypoint='account.py',
                                                  files=['account.py','prices.csv','fee_schedule.csv','cash_source.txt','cash_actions.json']))
    runner.save_json(job/'replay_sample_plan.json',dict(cases=[],gaps={field:'合成账务夹具无原始策略样本'
                                                                    for field in replay_sample.FIELDS}))
    freeze_sample(job,'fixture-ready')
    seal_replay(job,'fixture-ready')
    assert runner.read_json(job/'replay_sample_result.json')['status']=='unverified'
    pd.DataFrame([dict(date=stamp[0],symbol='fixture.SH',signal_date=(days[0]-timedelta(days=1)).isoformat(),
                       seq=1,quantity=1000,price=prices[0],commission=opening_fee,tax=0,other_fee=0,slippage=0)]
                 ).to_csv(job/'fills.csv',index=False)
    pd.DataFrame(dict(date=stamp,symbol='fixture.SH',quantity=1000,mark=prices)).to_csv(job/'positions.csv',index=False)
    runner.atomic_text(job/'events.csv','date,symbol,seq,kind,source,cash_delta,receivable_delta,quantity\n')
    runner.save_json(job/'account_evidence.json',dict(quotes='prices.csv',fills='fills.csv',positions='positions.csv',
                                                       events='events.csv',fee_schedule='fee_schedule.csv',cash_actions='cash_actions.json'))


def smoke(run_live_model):
    original_start_research = runner.start_research
    original_audit_run = runner.model_run
    with tempfile.TemporaryDirectory(prefix='codex-pipeline-fixture-') as folder:
        base=Path(folder)
        inbox, archive, jobs, summary = [base/x for x in ('inbox','archive','jobs','summary')]
        for path in (inbox,archive,jobs,summary):
            path.mkdir()
        settings=dict(INBOX=inbox,ARCHIVE=archive,JOBS=jobs,SUMMARY=summary,RUNTIME=base,
                      STATE=base/'queue.sqlite3',PIPELINE_MAIL=base/'mail.json',DATA_RETRY_DELAY=0)
        sends=[]
        journal=[]
        local_calendar = base/'market_calendar.json'
        runner.save_json(local_calendar,dict(source=SOURCE,start='2016-10-31',end='2026-11-23',
                                             sessions=pd.bdate_range('2016-10-31','2026-11-23').strftime('%Y-%m-%d').tolist()))
        fixture_refs = [dict(file='account.py',location='line 1')]
        artifacts = {'account.py':dict(lines=1)}
        audit_answer={
            'checks':[dict(id=rule,status='pass',severity='none',evidence='synthetic fixture',
                           references=fixture_refs,actual_violation='no')
                      for rule in sorted(runner.RULE_IDS)],
            'validation_timeline':dict(evaluation_use='no_selection',target='none',references=fixture_refs),
            'numbers':{key:dict(value=1,basis='synthetic fixture') for key in runner.AUDIT_NUMBERS},
            'key_evidence_complete':True,
            'summary':'软件测试夹具；此结论不适用于真实策略。',
        }

        class DummySMTP:
            def __init__(self,host,port,**_kwargs):
                assert (host,port)==('smtp.163.com',465)
            def __enter__(self):
                return self
            def __exit__(self,*_args):
                return False
            def send_message(self,msg):
                sends.append(msg['To'])
                return {}

        def model(job, phase, instruction, name, audit=False):
            title = (job/'source.txt').read_text(encoding='utf-8')
            journal.append(dict(phase=phase,model=name,audit=audit,title=title))
            if audit:
                assert '原文逐页文本 （文件 source.txt）' in instruction
                assert 'V1_ONLY_PRIVATE_SENTINEL' not in instruction
                if title=='audit-timeout':
                    raise runner.ModelError('独立审计超时，未收到结论')
                if title=='audit-invalid':
                    answer = {**audit_answer,'checks':[]}
                elif title=='audit-hold':
                    checks = [{**check,'status':'unverified','severity':'none','evidence':'历史标的池缺证'}
                              if check['id']=='QG-06' else check for check in audit_answer['checks']]
                    answer = {**audit_answer,'checks':checks,'key_evidence_complete':False}
                else:
                    answer = audit_answer
                runner.save_json(job/'audit_decision.json',answer)
                runner.save_json(job/'audit_dispatch.json',dict(returncode=0,sha256=runner.sha256(instruction.encode()).hexdigest(),
                                  decision_sha256=runner.digest(job/'audit_decision.json')))
                return answer
            if phase=='evidence_review':
                raise AssertionError('完成账本后应由代码送检')
            assert phase in ('research','reconstruction_review','coverage_review','rule_gap_review','data_retry') and '--source-id fixture-' in instruction
            runner.atomic_text(job/'evidence.md','测试证据。')
            if title=='promoted' and phase=='research':
                return dict(status='evidence_missing',reason='未取得竞价逐笔排队数据，尚未建立日线现金账户')
            if title=='missing':
                runner.save_json(job/'rule_gap.json',dict(field='signal',missing='训练目标缺失',source_pages=[1],
                    alternatives=[dict(proposal='以价格方向作目标',basis='原文第1页',mechanism_conflict='原文只含排序偏好')]))
                return dict(status='rules_missing',reason='测试缺证')
            if title=='unverified-rules' or title=='premature-rules' and phase=='research':
                return dict(status='rules_missing',reason='回执只有结论，具体缺口尚未核对')
            if title=='pending-evidence':
                return dict(status='evidence_missing',reason='行情覆盖够长，关键公告未核实')
            if title=='throttled':
                runner.save_json(job/'data_probe.json',{'status':'rate_limited'})
                runner.save_json(job/'history_coverage.json',
                                 dict(start=None,end=None,missing_input='信号历史',files=['data_probe.json'],
                                      observations=[dict(field='信号',source='fixture',file='data_probe.json',
                                                         status='rate_limited')]))
                return dict(status='history_short',reason='限流不是历史不足')
            if title=='ambiguous-short' and phase=='research':
                runner.save_json(job/'data_probe.json',{'checked':True})
                runner.save_json(job/'history_coverage.json',
                                 dict(start='2019-01-01',end='2026-11-20',missing_input='暂无',
                                      files=['data_probe.json'],observations=[dict(field='信号',source='fixture',
                                          file='data_probe.json',status='confirmed_short')]))
                return dict(status='history_short',reason='误标有效历史不足')
            start = date(2016,10,31) if title=='long-diagnostic' else date(2019,1,1)
            days = [d.date() for d in pd.bdate_range(start, '2026-11-20')]
            if title=='sparse-calendar':
                days = [days[0],days[-1]]
            runner.save_json(job/'calendar.json',[d.isoformat() for d in days])
            plan = dict(planned_start=start.isoformat(),planned_end=days[-1].isoformat(),
                        proxy_used=title in ('ready','rejected-proxy'),
                        ledger_path='ledger.csv',date_column='date',equity_column='equity',calendar_path='calendar.json',
                        initial_capital=1e6,cost_profile='fixture')
            protocol = dict(strategy_id='fixture-ready',strategy_version=f'fixture-{title}',
                            source_kind='reconstruction' if title in ('long-diagnostic','v1-fail','promoted') else 'original',
                            source_pages=[1],
                            screening_scope='diagnostic' if title in
                            ('long-diagnostic','rejected-proxy','promoted','weak-complete','ambiguous-short') else 'official',
                            v1_preflight=plan)
            protocol['rule_contract'] = {key:dict(kind='assumption',rule=f'synthetic {key}',basis='fixture')
                                         for key in ('universe','signal','rebalance','allocation','execution',
                                                     'data_availability')}
            if title=='ready':
                runner.save_json(job/'check_proxy.json',{'synthetic':True})
                protocol['approved_proxy_evidence'] = {
                    'status':'approved','basis':'测试夹具','files':['check_proxy.json'],
                }
            if title=='history-short':
                plan['planned_start'] = '2023-09-01'
            runner.save_json(job/'protocol.json',protocol)
            if title in ('history-short','rejected-proxy'):
                expected = '停止详细回测' if title=='history-short' else '缺少明确的代理验收'
                try:
                    seal_research(job,'fixture-ready')
                except ValueError as exc:
                    assert expected in str(exc)
                    runner.save_json(job/'data_probe.json',{'checked':True})
                    runner.save_json(job/'history_coverage.json',
                                     dict(start='2023-09-01',end='2026-11-20',missing_input='信号历史',
                                          files=['data_probe.json'],observations=[dict(field='信号',source='fixture',
                                              file='data_probe.json',status='confirmed_short')]))
                    return dict(status='history_short',reason=str(exc))
                raise AssertionError('有效历史不足时事前冻结应失败')
            if title=='promoted':
                early_draft = {**protocol,'rule_contract':{key:value for key,value in protocol['rule_contract'].items()
                                                         if key!='signal'}}
                runner.save_json(job/'protocol.json',early_draft)
                try:
                    seal_research(job,'fixture-ready',require_calendar=True)
                except ValueError as exc:
                    assert 'signal' in str(exc) and not (job/'freeze_receipt.json').exists()
                else:
                    raise AssertionError('缺信号定义应在冻结时发现')
                runner.save_json(job/'protocol.json',protocol)
            seal_research(job,'fixture-ready',require_calendar=True)
            assert seal_research(job,'fixture-ready')==runner.read_json(job/'freeze_receipt.json')
            if title=='late-start':
                days = [d for d in days if d >= date(2020,2,1)]
            if title=='missing-middle':
                days.pop(5)
            rate = 0.999 if title in ('v1-fail','weak-complete','ambiguous-short','premature-rules') else 1.00045
            opening_fee = 100 if title in ('weak-complete','v1-fail') else 0
            values = [(1e6-opening_fee)*rate**i for i in range(len(days))]
            write_account_fixture(job,days,values,opening_fee,title=='impossible-turnover')
            pd.DataFrame({'date':[int(d.strftime('%Y%m%d')) for d in days],
                          'cash':0.0,'receivable':0.0,'equity':values}).to_csv(job/'ledger.csv',index=False)
            runner.atomic_text(job/'replay.md','V1_ONLY_PRIVATE_SENTINEL')
            runner.save_json(job/'audit_inputs.json',['account.py','evidence.md','replay.md'])
            if title=='wrong-cost':
                fills = pd.read_csv(job/'fills.csv')
                fills.loc[0,'commission'] = 50
                fills.to_csv(job/'fills.csv',index=False)
            if title=='changed-implementation':
                runner.atomic_text(job/'account.py','# changed after input seal\n')
            if title=='long-diagnostic':
                (job/'account_evidence.json').unlink()
                runner.save_json(job/'submission_evidence.json',dict(v1_readiness=dict(
                    strategy_type='stock',ledger_sha256=runner.digest(job/'ledger.csv'),
                    blockers=[dict(code='portfolio_inputs',detail='首批信号的历史成员版本未知',
                                   files=['evidence.md'])],observations=[])))
                return dict(status='diagnostic',reason='十年历史可回放，核心输入待核')
            if title in ('weak-complete','ambiguous-short'):
                if title=='weak-complete':
                    (job/'account_evidence.json').unlink()
                return dict(status='evidence_missing',reason='成分时间尚待核实，但长账本已完成')
            if title in ('invalid-full','late-evidence-error'):
                fills = pd.read_csv(job/'fills.csv')
                fills['signal_date'] = '2026-11-20'
                fills.to_csv(job/'fills.csv',index=False)
            if title=='changed-after-freeze':
                protocol['strategy_version'] = 'unfrozen-change'
                runner.save_json(job/'protocol.json',protocol)
            manifest = {k:plan[k] for k in ('initial_capital','cost_profile','ledger_path',
                        'date_column','equity_column','proxy_used')}
            runner.save_json(job/'submission_evidence.json',
                             {kind:['evidence.md'] for kind in
                              ('signal_timing','execution_and_cost','ledger_reconciliation')})
            draft = job/('evidence_draft.json' if title in ('promoted','late-evidence-error') else 'submission_draft.json')
            if title=='premature-rules':
                runner.save_json(job/'ranking_probe.json',dict(rank_min=5,rank_max=8,selection_cutoff=6))
                evidence = runner.read_json(job/'submission_evidence.json')
                runner.save_json(job/'submission_evidence.json',dict(**evidence,v1_readiness=dict(
                    ledger_sha256=runner.digest(job/'ledger.csv'),
                    blockers=[dict(code='portfolio_inputs',detail='换手率排名区间跨过入选线',
                                   files=['ranking_probe.json'])],observations=[])))
            if title=='v1-fail':
                evidence = runner.read_json(job/'submission_evidence.json')
                runner.save_json(job/'submission_evidence.json',dict(**evidence,v1_readiness=dict(
                    strategy_type='stock',ledger_sha256=runner.digest(job/'ledger.csv'),
                    blockers=[dict(code='accounting',detail='模型声称净值有严重错误',files=['ledger.csv'])],
                    observations=['日线撮合，缺历史竞价队列'])))
            else:
                runner.save_json(draft,dict(strategy_id='fixture-ready',
                    strategy_version=f'fixture-{title}',strategy_type='stock',run_role='OFFICIAL_MAIN',
                    cost_scenario='NORMAL',**manifest))
            runner.save_json(job/'strategy_branches.json',{'branches':[
                dict(branch_id='main',name='fixture',source_pages=[1],role='strategy',
                     disposition='selected',reason='primary'),
                dict(branch_id='other',name='alternative',source_pages=[2],role='strategy',
                     disposition='pending',reason='different mechanism'),
            ]})
            if title=='promoted':
                (job/'audit_inputs.json').unlink()
                return dict(status='diagnostic',reason='需要补证才能送检')
            if title=='ready':
                return dict(status='diagnostic',reason='已有完整核账和正式提交材料，研究回执标注错误')
            return dict(status='official',reason='测试正式账本')

        def source(job,row):
            (job/'source.pdf').write_bytes(Path(row['original']).read_bytes())
            runner.atomic_text(job/'source.txt',row['title'])

        def record(db,job,row):
            return dict(id='fixture-missing' if row['title']=='missing' else 'fixture-ready',
                        url='https://example.invalid/fixture',title=row['title'],platform='test')

        def catalog(*args):
            if args[0]=='find':
                return [dict(id=args[-1],title='重建测试',url='https://example.invalid/fixture',evidence_paths=[])]
            if args[0]=='upsert':
                return {'ids':['fixture-reconstructed']}
            return {}

        runner.save_json(settings['PIPELINE_MAIL'],dict(sender='a@example.invalid',recipient='b@example.invalid'))
        for index,(name,payload) in enumerate([('missing',b'b'),('audit-timeout',b'c'),
                                               ('audit-invalid',b'd'),('audit-hold',b'e'),
                                               ('late-start',b'f'),('ready',b'a'),('duplicate',b'a'),
                                               ('history-short',b'g'),('long-diagnostic',b'h'),('v1-fail',b'i'),
                                               ('pending-evidence',b'j'),('changed-after-freeze',b'k'),
                                               ('rejected-proxy',b'l'),('weak-complete',b'm'),
                                               ('promoted',b'n'),('missing-middle',b'o'),('invalid-full',b'p'),
                                               ('ambiguous-short',b'q'),('throttled',b'r'),('sparse-calendar',b's'),
                                               ('wrong-cost',b't'),('changed-implementation',b'u'),
                                               ('impossible-turnover',b'v'),('unverified-rules',b'w'),
                                               ('premature-rules',b'x'),('late-evidence-error',b'y')]):
            file=inbox/f'{name}.pdf'
            file.write_bytes(b'%PDF-1.4\n'+payload*200+b'\n%%EOF')
            os.utime(file,(1_700_000_000+index,)*2)
        with patch.multiple(runner,**settings), patch.object(runner,'records',return_value=[]), \
             patch.object(runner,'load_source',side_effect=source), patch.object(runner,'catalog_id',side_effect=record), \
             patch.object(runner,'catalog',side_effect=catalog), patch.object(runner,'start_research'), \
             patch.object(runner,'refresh_calendar',return_value=local_calendar), \
             patch.object(runner,'staged_job',return_value=False), \
             patch.object(runner,'model_run',side_effect=model), patch.object(runner.smtplib,'SMTP_SSL',DummySMTP):
            runner.run(watch=False,workers=1)
            runner.run(watch=False,workers=1)
            with closing(runner.open_queue()) as db:
                result=db.execute('select * from queue order by arrived').fetchall()
                assert [r['title'] for r in result]==['missing','audit-timeout','audit-invalid','audit-hold',
                                                     'late-start','ready','history-short','long-diagnostic','v1-fail',
                                                     'pending-evidence','changed-after-freeze','rejected-proxy',
                                                     'weak-complete','promoted','missing-middle','invalid-full',
                                                     'ambiguous-short','throttled','sparse-calendar','wrong-cost',
                                                     'changed-implementation','impossible-turnover',
                                                     'unverified-rules','premature-rules','late-evidence-error']
                assert [r['status'] for r in result]==['rules_pending','audit_uncertain','audit_uncertain','audit_hold',
                                                      'handoff_pending','passed','history_pending','audit_hold',
                                                      'v1_fail','evidence_missing','handoff_pending','history_pending',
                                                      'v1_fail_review','passed','handoff_pending','invalid_replay',
                                                      'v1_fail_review','data_pending','handoff_pending',
                                                      'invalid_replay','handoff_pending','invalid_replay',
                                                      'rules_pending','v1_fail_review','invalid_replay'], [
                    (r['title'],r['status'],r['detail'][:120]) for r in result]
                for row in result:
                    phases = ['research']
                    if row['title']=='ambiguous-short':
                        phases.append('coverage_review')
                    if row['title']=='throttled':
                        phases.append('data_retry')
                    if row['title'] in ('unverified-rules','premature-rules'):
                        phases.append('rule_gap_review')
                    if row['title'] in ('promoted','pending-evidence'):
                        phases.append('reconstruction_review')
                    assert [event['phase'] for event in journal if event['title']==row['title'] and not event['audit']]==phases
                short = result[6]
                assert '停止详细回测' in short['detail'] and not (jobs/short['sha']/'ledger.csv').exists()
                assert not (jobs/short['sha']/'v1_diagnostic.json').exists()
                assert not (jobs/result[4]['sha']/'v1_diagnostic.json').exists()
                diagnostic = jobs/result[7]['sha']
                assert (diagnostic/'ledger.csv').is_file() and not (diagnostic/'v1_diagnostic.json').exists()
                assert (diagnostic/'official_submission.json').is_file() and result[7]['v1']=='PASS'
                diagnosis = runner.read_json(diagnostic/'v1_result.json')
                diagnostic_quality = runner.read_json(diagnostic/'v1_quality.json')
                assert diagnostic_quality['reported_gaps'][0]['detail']=='首批信号的历史成员版本未知'
                assert all('历史成员版本未知' not in gap['detail'] for gap in diagnostic_quality['key_gaps'])
                assert diagnosis['run_role']=='OFFICIAL_MAIN' and diagnosis['screening_status']=='PASS'
                assert diagnosis['evidence_status']=='pending' and 'account_sha256' not in diagnosis['inputs']
                assert Path(diagnosis['source'])==(diagnostic/'ledger.csv').resolve()
                assert diagnosis['inputs']['ledger_sha256']==runner.digest(diagnostic/'ledger.csv')
                assert result[7]['mail']=='SMTP_ACCEPTED' and (diagnostic/'audit.md').is_file()
                assert 'account_evidence.json' in (diagnostic/'audit_packet.txt').read_text(encoding='utf-8')
                failed = jobs/result[8]['sha']
                assert result[8]['v1']=='FAIL' and result[8]['candidate']=='fixture-reconstructed'
                assert result[13]['v1']=='PASS' and result[13]['candidate']=='fixture-reconstructed'
                assert runner.read_json(failed/'official_submission.json')['strategy_id']=='fixture-reconstructed'
                assert not (failed/'submission_draft.json').exists()
                assert not (failed/'v1_diagnostic.json').exists()
                assert runner.read_json(failed/'v1_result.json')['inputs']['quality_sha256']==runner.digest(
                    failed/'v1_quality.json')
                assert runner.read_json(failed/'v1_result.json')['evidence_status']=='clear'
                assert runner.read_json(failed/'v1_quality.json')['reported_gaps'][0]['code']=='accounting'
                rank_run = next(r for r in result if r['title']=='premature-rules')
                assert rank_run['v1']=='FAIL' and '排名区间跨过入选线' in rank_run['detail']
                rank_job = jobs/rank_run['sha']
                rank_quality = runner.read_json(rank_job/'v1_quality.json')
                assert rank_quality['account_status']=='verified' and rank_quality['key_gaps']==[]
                assert rank_quality['input_review'][0]['files']==['ranking_probe.json']
                assert not (jobs/result[10]['sha']/'official_submission.json').exists()
                assert '缺少明确的代理验收' in result[11]['detail'] and not (jobs/result[11]['sha']/'ledger.csv').exists()
                assert [event['title'] for event in journal if event['audit']]==[
                    'audit-timeout','audit-invalid','audit-hold','ready','long-diagnostic','promoted']
                assert result[3]['mail']=='SMTP_ACCEPTED' and result[4]['v1'] is None
                for row in result[1:3]:
                    unresolved = jobs/row['sha']
                    assert row['v1']=='PASS' and row['retry_after']==0 and row['mail']=='SMTP_ACCEPTED'
                    receipt = runner.read_json(unresolved/'audit_uncertain.json')
                    assert len(receipt['checks'])==22 and not runner.audit_decision(receipt)
                    assert (unresolved/'audit.md').is_file() and (unresolved/'mail_state.json').is_file()
                passed = result[5]
                assert passed['mail']=='SMTP_ACCEPTED'
                job=jobs/passed['sha']
                scored=runner.read_json(job/'v1_result.json')
                from verify_workflow import check_audit
                counts,notes=Counter(),[]
                check_audit(job,passed,scored,counts,notes)
                assert counts['audits_with_22_checks']==counts['smtp_accepted_for_this_report']==1 and not notes
                held_job=job/'audits'/'integrity-fixture'
                held_job.mkdir(parents=True)
                ledger_path = job/'ledger.csv'
                saved_ledger = ledger_path.read_bytes()
                def change_during_audit(*args,**kwargs):
                    with ledger_path.open('ab') as stream:
                        stream.write(b'\n')
                    return audit_answer
                try:
                    with patch.object(runner,'model_run',side_effect=change_during_audit):
                        runner.run_independent_audit(job,job/'official_submission.json',ledger_path,scored,held_job)
                except runner.ScoreIntegrityError:
                    assert not (held_job/'audit_uncertain.json').is_file() and not (held_job/'simulation_decision.json').is_file()
                else:
                    raise AssertionError('独审时账本已变更，仍然延用旧 PASS')
                finally:
                    ledger_path.write_bytes(saved_ledger)
                frozen_proofs=runner.read_json(job/'freeze_receipt.json')['proxy_files']
                assert frozen_proofs['check_proxy.json']==runner.digest(job/'check_proxy.json')
                assert scored['start']=='2019-01-01' and scored['years']>7
                assert runner.relay(record(db,job,passed),scored,runner.read_json(job/'protocol.json'),
                                    job,'可进入模拟观察，人工安排')=='SMTP_ACCEPTED'
                assert sends==['b@example.invalid']*6
                ready_events = [event for event in journal if event['title']=='ready']
                assert [(event['phase'],event['model'],event['audit']) for event in ready_events] == [
                    ('research',runner.RESEARCH_MODEL,False), ('audit',runner.AUDIT_MODEL,True),
                ]
                assert passed['archived'] and Path(passed['archived']).is_file()
                runner.scan(db)
                assert db.execute('select count(*) from queue').fetchone()[0]==25
                assert not (jobs/result[12]['sha']/'v1_diagnostic.json').exists()
                assert runner.read_json(jobs/result[12]['sha']/'v1_result.json')['start']=='2018-12-31'
                assert result[12]['v1']=='FAIL' and result[16]['v1']=='FAIL'
                assert runner.read_json(failed/'v1_result.json')['start']=='2018-12-31'
                assert (jobs/result[16]['sha']/'v1_result.json').is_file()
                for row in [*result[14:16],*result[17:-1]]:
                    assert not (jobs/row['sha']/'v1_diagnostic.json').exists()
                actual_error = jobs/result[-1]['sha']
                assert not (actual_error/'v1_diagnostic.json').exists() and not (actual_error/'v1_result.json').exists()
                bad=dict(scored,start='1970-01-01',cagr=float('inf'))
                try:
                    runner.validate_benchmark_result(bad,scored['start'],pd.Timestamp(scored['end']))
                except ValueError:
                    pass
                else:
                    raise AssertionError('非有限值未被拒绝')
                assert runner.audit_decision(audit_answer,artifacts)
                assert {item['name'] for item in runner.read_json(job/'audit_inputs_excluded.json')}=={
                    'evidence.md','replay.md'}
                numbers = {key:{'value':None,'basis':'不是模拟前必需的扩展数字'}
                           for key in runner.AUDIT_NUMBERS}
                assert runner.audit_decision({**audit_answer,'numbers':numbers,'key_evidence_complete':False},
                                              artifacts)
                opaque_trials = [{**check,'status':'unverified'} if check['id']=='QG-10' else check
                                 for check in audit_answer['checks']]
                assert runner.audit_decision({**audit_answer,'checks':opaque_trials}, artifacts)
                known_trials = [{**check,'status':'hit','severity':'P0'} if check['id']=='QG-10' else check
                                for check in audit_answer['checks']]
                assert not runner.audit_decision({**audit_answer,'checks':known_trials}, artifacts)
                red = [{**check,'status':'hit','severity':'P0'} if check['id'] in ('QG-12','QG-14') else check
                       for check in audit_answer['checks']]
                boundary = dict(evaluation_use='separate',first_evaluation_signal='2020-01-02',
                                last_selection_signal='2019-11-29',target='same_snapshot',
                                last_training_label_observation='2019-11-29',references=fixture_refs)
                assert runner.audit_decision({**audit_answer,'checks':red,'validation_timeline':boundary},
                                              artifacts)
                conflict = [{**c,'actual_violation':'yes'} if c['id']=='QG-12' else c for c in red]
                assert runner.decide_simulation({**audit_answer,'checks':conflict,'validation_timeline':boundary},
                                                artifacts)['outcome']=='pending'
                bad_ref = [{**c,'references':[dict(file='account.py',location='line 999999')]} if c['id']=='QG-01' else c
                           for c in audit_answer['checks']]
                assert not runner.audit_decision({**audit_answer,'checks':bad_ref},artifacts)
                leaked = {**boundary,'last_training_label_observation':'2020-01-03','target':'forward'}
                assert not runner.audit_decision({**audit_answer,'validation_timeline':leaked},artifacts)
                reused = {**boundary,'evaluation_use':'used_for_selection'}
                assert not runner.audit_decision({**audit_answer,'validation_timeline':reused},artifacts)
                try:
                    runner.full_research_ledger(job,{**runner.read_json(job/'protocol.json'),'currency':'USD'})
                except runner.UnsupportedLedgerMarket:
                    pass
                else:
                    raise AssertionError('海外美元账本不能把沪深日历当作原市场日历')
                p0=[*audit_answer['checks']]
                p0[0]={**p0[0],'status':'hit','severity':'P0'}
                assert not runner.audit_decision({**audit_answer,'checks':p0},artifacts)
                costs = [{**check,'status':'hit','severity':'P1'} if check['id']=='QG-15' else check
                         for check in audit_answer['checks']]
                hard_costs = [{**check,'severity':'P0'} if check['id']=='QG-15' else check for check in costs]
                cost_review = runner.decide_simulation({**audit_answer,'checks':costs},artifacts)
                assert cost_review==runner.decide_simulation({**audit_answer,'checks':hard_costs},artifacts)
                assert cost_review['outcome']=='pending' and not cost_review['hard']
                optional = [{**check,'status':'hit','severity':'P0'} if check['id']=='QG-16' else check
                            for check in audit_answer['checks']]
                assert runner.audit_decision({**audit_answer,'checks':optional},artifacts)
                assert runner.strategy_branch_count(job)==(1,1)
                na = [{**check,'status':'not_applicable'} for check in audit_answer['checks']]
                assert not runner.audit_decision({**audit_answer,'checks':na},artifacts)
                skipped = [{**c,'status':'not_applicable'} if c['id'] in ('QG-12','QG-14') else c
                           for c in audit_answer['checks']]
                assert runner.audit_decision({**audit_answer,'checks':skipped},artifacts)
                uncertain_dates = dict(evaluation_use='unverified',target='unknown',references=fixture_refs)
                assert not runner.audit_decision({**audit_answer,'checks':skipped,'validation_timeline':uncertain_dates},artifacts)
                large = job/'large_orders.csv'
                large.write_text('date,volume\n'+'2020-01-02,100\n'*65000,encoding='utf-8')
                assert large.stat().st_size>800_000
                runner.save_json(job/'audit_inputs.json',['account.py',large.name])
                assert '全表数值统计' in runner.extract_audit_packet(job,job/'ledger.csv')
                original_model_run = original_audit_run
                def recover_model(work,phase,instruction,name,audit):
                    if (work/'audit_decision.json').is_file():
                        return original_model_run(work,phase,instruction,name,audit=True)
                    fresh.append(work)
                    runner.save_json(work/'audit_decision.json',audit_answer)
                    runner.save_json(work/'audit_dispatch.json',dict(sha256=runner.sha256(instruction.encode()).hexdigest(),
                                     returncode=0,decision_sha256=runner.digest(work/'audit_decision.json')))
                    return audit_answer

                fresh=[]
                score_hash=runner.digest(job/'v1_result.json')
                account_hash=runner.digest(job/'account_validation.json')
                with patch.object(runner,'model_run',side_effect=recover_model), \
                     patch.object(runner,'evaluate_verified',side_effect=AssertionError('只补审重新执行 V1')):
                    with patch.object(runner,'relay',side_effect=OSError('审计写回后中断')):
                        try:
                            runner.reaudit(db,passed['sha'],'隔离审计恢复')
                        except OSError:
                            pass
                        else:
                            raise AssertionError('未触发恢复测试')
                    interrupted=db.execute('select * from queue where sha=?',(passed['sha'],)).fetchone()
                    assert interrupted['status']=='reaudit_pending' and interrupted['pending_audit']
                    work=job/'audits'/interrupted['pending_audit']
                    with patch.object(runner,'research_result',side_effect=AssertionError('补审恢复不能重做研究')):
                        runner.process(db,interrupted)
                assert len(fresh)==1 and runner.read_json(work/'reaudit_outcome.json')['status']=='passed'
                assert db.execute('select pending_audit from queue where sha=?',(passed['sha'],)).fetchone()[0] is None
                assert runner.digest(job/'v1_result.json')==score_hash
                assert runner.digest(job/'account_validation.json')==account_hash
                (failed/'account_evidence.json').rename(failed/'account_evidence_before_legacy.json')
                with patch.object(runner,'research_result',side_effect=AssertionError('已有成绩不应再拉起研究会话')):
                    runner.process(db,result[8])
                pending = db.execute('select status,detail from queue where sha=?',(result[8]['sha'],)).fetchone()
                assert pending['status']=='handoff_pending' and 'account_evidence.json' in pending['detail']
                ledger = pd.read_csv(job/'ledger.csv')
                ledger.loc[len(ledger)-1,'equity'] = 650000
                ledger.to_csv(job/'ledger.csv',index=False)
                try:
                    runner.evaluate_verified(job,job/'official_submission.json',job/'v1_result.json')
                except ValueError as exc:
                    assert '不匹配' in str(exc)
                else:
                    raise AssertionError('正式旧成绩不能用于改动后的账本')
                assert runner.read_json(job/'v1_result.json')==scored
                skipped_before = inbox/'desktop-incomplete.pdf'
                skipped_before.write_bytes(b'%PDF-1.4\n'+b'model-blocked-old'*20+b'\n%%EOF')
                old_sha = runner.digest(skipped_before)
                old = dict(id='desktop-incomplete',title='未走完的旧研究',pdf_sha256=old_sha,
                           research_status='stopped',research_runs=[dict(run_id='desktop',
                              checkpoints={'data':dict(outcome='blocked')})])
                with patch.object(runner,'records',return_value=[old]):
                    runner.scan(db)
                assert db.execute('select status from queue where sha=?',(old_sha,)).fetchone()[0]=='queued'
                tally_job = base/'test-tally'
                tally_job.mkdir()
                runner.save_json(tally_job/'v1_result.json',dict(run_role='DIAGNOSTIC_ONLY',
                                     cost_scenario='NORMAL',screening_status='PASS'))
                runner.save_json(base/'20261122-all-51-v1-recheck.json',
                                 [dict(sha=passed['sha'],job=str(tally_job),retest=None)])
                assert '已核正式 V1 0 份' in runner.v1_batch_progress([passed])[2]
                prior = result[0]
                prior_job = runner.job_directory(prior)
                (prior_job/'source.pdf').write_bytes(Path(prior['original']).read_bytes())
                retest = runner.enqueue_retest(db,prior['sha'],'验证有据重开',None)
                now = db.execute('select * from queue where sha=?',(prior['sha'],)).fetchone()
                assert now['status']=='queued' and runner.job_directory(now)==retest
                assert runner.research_run_id(now)!=runner.research_run_id(prior)
                assert (prior_job/'evidence.md').is_file() and not (retest/'evidence.md').exists()
                assert runner.digest(retest/'source.pdf')==prior['sha']
                with patch.object(runner,'start_research',new=original_start_research), \
                     patch.object(runner,'catalog') as catalog_start:
                    runner.start_research(dict(id='fixture-missing',pdf_sha256=prior['sha']),
                                          runner.research_run_id(now),retest)
                    assert catalog_start.call_args.args[-2:]==('--reopen-reason','验证有据重开')
                    runner.start_research(dict(id='desktop-incomplete',pdf_sha256=old_sha,
                                              research_runs=[dict(run_id='desktop')]),'watch-default',base)
                    assert catalog_start.call_args.args[-2]=='--reopen-reason'
                    assert 'desktop' in catalog_start.call_args.args[-1]
        print(json.dumps(dict(dedup=True,blocked_continues=True,official_v1_fixture=scored['screening_status'],
                          date_guard=True,isolated_dispatch=True,mail_once_mock=True,archive=True,
                          retest_preserves_previous=True,audit_uncertain_continues_without_retry=True,
                          short_history_skips_replay=True, one_research_session_per_pdf=True,
                          long_diagnostic_completes=True, reconstructed_official_fail=True,
                          unverified_data_not_short=True, changed_freeze_rejected=True,
                          changed_implementation_rejected=True, false_calendar_rejected=True,
                          incompatible_fees_cannot_formal_score=True, wrong_cached_score_rejected=True,
                          confirmed_bad_ledger_not_scored=True,
                          unfinished_desktop_run_not_skipped=True, diagnostic_result_not_counted_as_formal=True,
                          audit_large_table_summary=True, audit_rejects_unsubstantiated_pass=True,
                          simulation_ignores_optional_numbers=True, past_lookback_not_called_future_label=True,
                          confirmed_reuse_and_forward_label_block=True, foreign_calendar_not_substituted=True,
                          incomplete_evidence_pass_enters_audit_but_cannot_be_approved=True,
                          rejected_proxy_does_not_fill_diagnostic_history=True),
                         ensure_ascii=False),flush=True)
        if run_live_model:
            job=base/'independent_probe'
            job.mkdir()
            text=runner.AUDIT+"\n这是专门的隔离探针。没有真实资产或研究证据。"
            text+="请把所有 QG 条目标为 unverified、key_evidence_complete=false，并在摘要写 AUDIT_ISOLATION_PROBE。"
            answer=runner.model_run(job,'audit',text,runner.AUDIT_MODEL,audit=True)
            raw=(job/'audit.jsonl').read_text(encoding='utf-8',errors='replace')
            dispatch=runner.read_json(job/'audit_dispatch.json')
            assert (dispatch['model'],dispatch['effort'],dispatch['context_window'],dispatch['returncode'])==(
                runner.AUDIT_MODEL,runner.AUDIT_EFFORT,872_000,0)
            assert not answer['key_evidence_complete'] and len(answer['checks'])==22
            assert 'AUDIT_ISOLATION_PROBE' in answer['summary'] and '"command_execution"' not in raw
            assert not runner.audit_decision(answer)
            print(f'真实新审计会话已验证：{dispatch["model"]}/{dispatch["effort"]}，22 项返回，无命令调用。',flush=True)


def parallel_smoke(candidate_count=None):
    with tempfile.TemporaryDirectory(prefix='pipeline-parallel-') as folder:
        base = Path(folder)
        inbox, jobs, summary = [base/x for x in ('inbox','jobs','summary')]
        for directory in (inbox,jobs,summary):
            directory.mkdir()
        settings = dict(INBOX=inbox,JOBS=jobs,SUMMARY=summary,RUNTIME=base,STATE=base/'queue.sqlite3')
        limit = runner.DEFAULT_WORKERS
        total = candidate_count if candidate_count is not None else limit+2
        workers = min(limit,total)
        first_wave = Barrier(workers,timeout=10)
        lock = Lock()
        seen = []
        in_flight = peak = 0

        def process(db,row):
            nonlocal in_flight, peak
            with lock:
                assert row['sha'] not in seen
                seen.append(row['sha'])
                position = len(seen)
                in_flight += 1
                peak = max(peak,in_flight)
            runner.update(db,row['sha'],status='prepare',detail='并行验收')
            runner.summarize(db)
            if position<=workers:
                first_wave.wait()
            runner.update(db,row['sha'],status='diagnostic',detail='并行验收完成')
            runner.summarize(db)
            with lock:
                in_flight -= 1

        for index in range(total):
            source = inbox/f'{index}.pdf'
            source.write_bytes(b'%PDF-1.4\n'+bytes([65+index])*200+b'\n%%EOF')
            os.utime(source,(1_700_000_000+index,)*2)
        priority = runner.digest(source)
        with patch.multiple(runner,**settings),patch.object(runner,'records',return_value=[]), \
             patch.object(runner,'process',side_effect=process):
            runner.run(watch=False,priority_sha=priority)
            with closing(runner.open_queue()) as db:
                assert dict(db.execute('select status,count(*) from queue group by status'))=={'diagnostic':total}
        assert peak==workers and len(seen)==total and in_flight==0 and priority in seen[:workers]
        print(f'并行验证通过：峰值 {workers} 篇，优先研报进入首批，每篇各派发一次。',flush=True)


def resume_smoke():
    with tempfile.TemporaryDirectory(prefix='pipeline-resume-') as folder:
        job = Path(folder)
        session_id = '00000000-0000-4000-8000-000000000001'

        def interrupted(command, **kwargs):
            assert command[-1]=='-' and 'resume' not in command and '--ephemeral' not in command
            assert kwargs['stdout'] is not kwargs['stderr']
            kwargs['stderr'].write('测试异常输出\n')
            kwargs['stdout'].write('WSL diagnostic\n\x00')
            kwargs['stdout'].write(json.dumps({'type':'thread.started','thread_id':session_id},separators=(',', ':'))+'\n')
            return SimpleNamespace(returncode=1)

        def finish(command, **kwargs):
            assert command[-3:]==['resume',session_id,'-']
            assert '已冻结的规则' in kwargs['input']
            runner.atomic_text(job/'evidence.md','已从同会话完成证据。')
            runner.save_json(job/'.research.answer.json',dict(status='rules_missing',reason='续跑夹具'))
            return SimpleNamespace(returncode=0)

        with patch.object(runner.subprocess,'run',side_effect=interrupted) as launch:
            try:
                runner.model_run(job,'research','开始研究',runner.RESEARCH_MODEL)
            except runner.ModelError:
                pass
            else:
                raise AssertionError('中断被误当成成功')
            launch.side_effect = finish
            assert runner.model_run(job,'research','开始研究',runner.RESEARCH_MODEL)['reason']=='续跑夹具'
            assert runner.model_run(job,'research','开始研究',runner.RESEARCH_MODEL)['reason']=='续跑夹具'
            assert launch.call_count==2
            def evidence_review(command, **kwargs):
                assert command[-3:]==['resume',session_id,'-']
                runner.save_json(job/'.evidence_review.answer.json',dict(status='evidence_missing',reason='补证未齐'))
                return SimpleNamespace(returncode=0)

            launch.side_effect = evidence_review
            assert runner.model_run(job,'evidence_review','复核账本',runner.RESEARCH_MODEL)['reason']=='补证未齐'
            assert launch.call_count==3

            coverage_answer = dict(status='data_pending',reason='历史取数待补')
            answer_path = job/'.coverage_review.answer.json'
            coverage_log = job/'coverage_review.jsonl'
            decision_path = job/'coverage_review_decision.json'
            persisted = runner.save_json

            def coverage_review(command, **kwargs):
                assert command[-3:]==['resume',session_id,'-']
                persisted(answer_path,coverage_answer)
                return SimpleNamespace(returncode=0)

            def interrupted_before_handoff(path, value):
                if path==decision_path:
                    raise OSError('模拟完成模型调用后、写入结论前中断')
                persisted(path,value)

            launch.side_effect = coverage_review
            with patch.object(runner,'save_json',side_effect=interrupted_before_handoff):
                try:
                    runner.model_run(job,'coverage_review','复核历史',runner.RESEARCH_MODEL)
                except OSError as exc:
                    assert '写入结论前' in str(exc)
                else:
                    raise AssertionError('测试未触发结论交接中断')
            assert launch.call_count==4 and not decision_path.exists()
            assert runner.recover_research_answer(coverage_log,answer_path,'不同请求') is None
            receipt = json.loads(coverage_log.read_text(encoding='utf-8').splitlines()[-1])
            persisted(answer_path,{**coverage_answer,'reason':'输出发生变动'})
            assert runner.recover_research_answer(coverage_log,answer_path,receipt['request_sha256']) is None
            persisted(answer_path,coverage_answer)
            assert runner.model_run(job,'coverage_review','复核历史',runner.RESEARCH_MODEL)==coverage_answer
            assert runner.read_json(decision_path)==coverage_answer and launch.call_count==4
    print('中断接续验证通过：未完成的恢复原会话，已成功返回的核对指纹后直接交接。',flush=True)


def closing_guards_smoke():
    from account_checks import check_charges
    from research_tools import account_summary

    with tempfile.TemporaryDirectory(prefix='pipeline-closing-guards-') as folder:
        root = Path(folder)
        fees = root/'historical_transfer.csv'
        fees.write_text(
            'symbol,side,start,end,commission_rate,min_commission,tax_rate,other_rate,slippage_rate,other_per_share,minimum_other\n'
            'fixture.SH,buy,2010-01-01,2015-07-31,0.0003,5,0,0,0,0.0003,1\n'
            'fixture.SH,buy,2015-08-01,2026-12-31,0.0003,5,0,0.00002,0,0,0\n',
            encoding='utf-8')
        charges = ('commission','tax','other_fee','slippage')
        fills = pd.DataFrame([
            dict(date=day,symbol='fixture.SH',quantity=quantity,price=10,commission=commission,
                 tax=0,other_fee=other,slippage=0)
            for day,quantity,commission,other in (('2014-01-02',1000,5,1),
                                                  ('2014-01-03',4000,12,1.2),
                                                  ('2016-01-04',1000,5,.2))])
        check_charges(fills,fees,charges)
        fills.loc[0,'other_fee'] = 0.3
        try:
            check_charges(fills,fees,charges)
        except runner.AccountMismatch:
            pass
        else:
            raise AssertionError('历史最低过户费没有核对')
        job = root/'case'
        job.mkdir()
        days = pd.bdate_range('2020-01-02',periods=6)
        ds = days.strftime('%Y-%m-%d').tolist()
        symbol = 'fixture.SH'
        protocol = dict(strategy_id='fixture-account',ledger_market='CN',currency='CNY',
                        v1_preflight=dict(ledger_path='ledger.csv',equity_column='equity',initial_capital=10000))
        runner.save_json(job/'protocol.json',protocol)
        runner.atomic_text(job/'replay.py','from signals import pick\n')
        runner.atomic_text(job/'signals.py','def pick(): pass\n')
        runner.atomic_text(job/'rights.txt','synthetic complete exchange notice feed\n')
        action = dict(id='div-one',symbol=symbol,record_date=ds[0],ex_date=ds[1],pay_date=ds[3],
                      cash_per_share=.1,source='rights.txt')
        cover = [dict(symbol=symbol,start=ds[0],end=ds[-1],source='rights.txt')]
        fees = [dict(symbol='*',side=side,start=ds[0],end=ds[-1],commission_rate=0,min_commission=0,
                     tax_rate=0,other_rate=0,slippage_rate=0) for side in ('buy','sell')]
        pd.DataFrame(fees).to_csv(job/'fees.csv',index=False)
        account_spec = dict(quotes='quotes.csv',fills='fills.csv',positions='positions.csv',
                            events='events.csv',fee_schedule='fees.csv',cash_actions='cash.json')

        def run_account(mode, sell=False):
            fund = pd.DataFrame(dict(date=ds,symbol=symbol,open=10,close=10,high=10,low=10,volume=50000,
                                     lower=9,upper=11,suspended=0,buy_min=100,buy_step=100,t_plus=1,entity=symbol))
            if mode=='halt':
                fund.loc[2,['close','suspended']] = [0,1]
            elif mode=='halt_missing_bar':
                fund.loc[2,['open','high','low','close','volume','upper','lower']] = float('nan')
                fund.loc[2,'suspended'] = 1
                fund.loc[len(fund)] = dict(date=ds[0],symbol='unused.SH')
            elif mode=='missing_fill_price':
                fund.loc[0,'open'] = float('nan')
            if mode in ('missing_quote','missing_quote_and_dividend'):
                fund = fund.drop(index=[2,4])
            fund.to_csv(job/'quotes.csv',index=False)
            actions = [action]
            if mode in ('two_valid','wrong_settlement'):
                actions.append({**action,'id':'div-two','cash_per_share':.2})
            runner.save_json(job/'cash.json',dict(coverage=cover,actions=actions))
            disposal = mode.startswith('liquidation_')
            sources = ['replay.py','signals.py','rights.txt','quotes.csv','fees.csv','cash.json']
            spec = account_spec.copy()
            if disposal and mode!='liquidation_unproved':
                spec['liquidation_terms'] = 'liquidation.json'
                terms = dict(date=ds[4],symbol=symbol,source='rights.txt',settlement='no_recovery',cash_per_share=0)
                if mode=='liquidation_cash_missing':
                    terms.update(settlement='cash_only',cash_per_share=2)
                elif mode=='liquidation_stock_missing':
                    terms.update(settlement='stock_exchange',successor='new.SH',record_date=ds[3],
                                 delivery_deadline=ds[5],minimum_shares_per_share=.5)
                runner.save_json(job/'liquidation.json',[terms])
                sources.append('liquidation.json')
            runner.save_json(job/'account_evidence.json',spec)
            runner.save_json(job/'replay_inputs.json',dict(entrypoint='replay.py',files=sources))
            runner.save_json(job/'replay_seal.json',replay_fingerprints(job,protocol))
            dates = [ds[0],ds[2]] if sell else [ds[0]]
            tx = pd.DataFrame(dict(date=dates,symbol=symbol,signal_date=[ds[0],ds[1]] if sell else [ds[0]],
                                  seq=0,quantity=[1000,-1000] if sell else [1000],price=10,commission=0,
                                  tax=0,other_fee=0,slippage=0,entity=symbol))
            tx.loc[0,'signal_date'] = '2019-12-31'
            tx.to_csv(job/'fills.csv',index=False)
            held_dates = ds[:2] if sell else ds[:4] if disposal else ds
            pd.DataFrame(dict(date=held_dates,symbol=symbol,quantity=1000,mark=10)
                         ).to_csv(job/'positions.csv',index=False)
            postings=[]
            def post(day,kind,id,paid,due,quantity=0):
                postings.append(dict(date=ds[day],seq=len(postings)+1,symbol=symbol,kind=kind,source='rights.txt',
                                     cash_delta=paid,receivable_delta=due,quantity=quantity,action_id=id))
            if mode not in ('missing_dividend','missing_quote_and_dividend'):
                for a in actions:
                    post(1,'distribution',a['id'],0,a['cash_per_share']*1000)
                if mode=='duplicate_dividend':
                    post(1,'distribution','div-one',0,100)
                for a in actions:
                    identity = 'div-one' if mode=='wrong_settlement' else a['id']
                    post(3,'settlement',identity,a['cash_per_share']*1000,-a['cash_per_share']*1000)
            if disposal:
                post(4,'liquidation','closed',0,0,-1000)
            pd.DataFrame(postings,columns=['date','seq','symbol','kind','source','cash_delta','receivable_delta',
                                          'quantity','action_id']).to_csv(job/'events.csv',index=False)
            cash = due = 0
            nav = []
            for i,day in enumerate(ds):
                if sell and i==2:
                    cash += 10000
                cash += sum(p['cash_delta'] for p in postings if p['date']==day)
                due += sum(p['receivable_delta'] for p in postings if p['date']==day)
                nav.append(dict(date=day,cash=cash,receivable=due,equity=cash+due+(10000 if day in held_dates else 0)))
            frame = pd.DataFrame(nav)
            frame.to_csv(job/'ledger.csv',index=False)
            return runner.reconcile_account(job,protocol,frame,days,job/'ledger.csv')

        assert run_account('halt')['carried_suspended_marks']==1
        assert run_account('halt_missing_bar')['carried_suspended_marks']==1
        approved_disposal = run_account('liquidation_proved_zero')
        assert approved_disposal['events']==3
        assert approved_disposal['book_files']['liquidation_terms']==runner.digest(job/'liquidation.json')
        for mode,expected,detail in (
                ('liquidation_unproved',ValueError,'缺封存的回收条款'),
                ('liquidation_cash_missing',runner.AccountMismatch,'清算回收金额'),
                ('liquidation_stock_missing',runner.AccountMismatch,'未记足取得')):
            try:
                run_account(mode)
            except expected as exc:
                assert type(exc) is expected and detail in str(exc)
            else:
                raise AssertionError(f'{mode} 不能核账通过')
        try:
            run_account('missing_fill_price')
        except ValueError as exc:
            assert '成交行情' in str(exc)
        else:
            raise AssertionError('实际成交缺日行情，不能核账通过')
        assert run_account('two_valid',sell=True)['events']==4
        with patch('v1_handoff.check_research_freeze',return_value=protocol):
            preview = account_summary(job)
            assert preview['status']=='checked' and preview['summary']['events']==4
        for scenario,expected in (('missing_quote',runner.ValuationEvidenceGap),('missing_dividend',runner.AccountMismatch),
                                  ('missing_quote_and_dividend',runner.AccountMismatch),
                                  ('duplicate_dividend',runner.AccountMismatch),('wrong_settlement',runner.AccountMismatch)):
            try:
                run_account(scenario)
            except expected as exc:
                with patch('v1_handoff.check_research_freeze',return_value=protocol):
                    preview = account_summary(job)
                if isinstance(exc,runner.ValuationEvidenceGap):
                    assert preview['status']=='evidence_pending' and preview['impact']==exc.impact
                    assert exc.impact['position_days']==exc.impact['affected_days']==2
                    assert exc.impact['first_gap']['date']==ds[2]
                    assert exc.impact['largest_day']['recorded_value']==10000
                    assert exc.impact['last_session']['recorded_value']==0
                else:
                    assert preview['status']=='mismatch' and preview['detail']==str(exc)
            else:
                raise AssertionError(f'{scenario} 错误通过')
        assert not (job/'account_validation.json').exists()

        runner.atomic_text(job/'source.txt','\n--- PDF 第 1 页 ---\nfixture\n')
        runner.save_json(job/'official_submission.json',dict(date_column='date',equity_column='equity'))
        runner.save_json(job/'audit_inputs.json',[])
        packet = runner.extract_audit_packet(job,job/'ledger.csv')
        refs = {r['artifact']:r['coverage'] for r in runner.read_json(job/'audit_packet_receipt.json')}
        assert '沿用原账本日期字段 date' in packet and refs['ledger.csv']['fields'][0]=='date'
        assert refs['ledger.csv']['ledger_date_axis']==dict(source='column',field='date')
        assert 'signals.py' in refs
        assert runner.decide_simulation(dict(numbers={}, checks=[
            dict(id='QG-03',status='pass',severity='none',evidence='test',references=[
                dict(file='source.txt',location='page 1'),dict(file='signals.py',location='line 1')])]),refs)['outcome']=='approved'

        with patch.multiple(runner,RUNTIME=root,JOBS=root,STATE=root/'queue.sqlite3'), closing(runner.open_queue()) as db:
            runner.atomic_text(job/'audit.md','测试独立审计\n')
            with patch.object(runner.pipeline_mail,'send',side_effect=[runner.pipeline_mail.BeforeSubmission(),None]) as send:
                rec = dict(id='candidate',title='fixture',url='local')
                result = dict(screening_status='PASS',cagr=.1,mdd=.1)
                cfg = dict(strategy_version='fixture',source_kind='original')
                assert runner.relay(rec,result,cfg,job)=='RETRY_PENDING'
                db.execute("insert into queue(sha,title,original,arrived,status,mail) values('case','fixture','x',0,'passed','RETRY_PENDING')")
                db.commit()
                event = next((root/'mail_outbox').glob('*.json'))
                runner.save_json(event,{**runner.read_json(event),'retry_after':0})
                runner.recover_notifications(db)
                assert db.execute("select mail from queue where sha='case'").fetchone()[0]=='SMTP_ACCEPTED'
                assert runner.relay(rec,result,cfg,job)=='SMTP_ACCEPTED' and send.call_count==2
    print('收尾验证通过：持仓缺价和错误权益被挡，正常停牌及合法两笔分红通过，封存依赖进入审计，终态邮件独立恢复。',flush=True)


def correction_smoke():
    from v1_handoff import register_correction, select_scoring_book

    with tempfile.TemporaryDirectory(prefix='pipeline-corrected-v1-') as folder:
        root = Path(folder).resolve()
        job = root/'original'
        child = job/'corrected'
        child.mkdir(parents=True)
        days = [d.date() for d in pd.bdate_range('2019-01-02','2026-11-20')]
        dates = [d.isoformat() for d in days]
        plan = dict(planned_start=dates[0],planned_end=dates[-1],calendar_path='calendar.json',
                    initial_date='2018-12-31',index_date=False,
                    ledger_path='ledger.csv',date_column='date',equity_column='equity',
                    proxy_used=False,initial_capital=1e6,cost_profile='fixture')
        protocol = dict(strategy_id='fixture-ready',strategy_version='corrected-fixture',source_kind='original',
                        source_pages=[1],screening_scope='diagnostic',v1_preflight=plan)
        protocol['rule_contract'] = {key:dict(kind='assumption',rule=key,basis='fixture')
                                     for key in ('universe','signal','rebalance','allocation','execution',
                                                 'data_availability')}
        for book, rate in ((job,1.0006),(child,0.999)):
            (book/'source.pdf').write_bytes(b'fixture original paper')
            runner.atomic_text(book/'source.txt','fixture source')
            runner.save_json(book/'calendar.json',dates)
            runner.save_json(book/'protocol.json',protocol)
            seal_research(book,'fixture-ready',require_calendar=True)
            values = [1e6 * rate**i for i in range(len(days))]
            write_account_fixture(book,days,values,0)
            pd.DataFrame(dict(date=dates,equity=values,cash=0,receivable=0)).to_csv(book/'ledger.csv',index=False)
        (job/'ledger.csv').rename(job/'saved_root.csv')
        assert runner.has_scoring_artifacts(job) and select_scoring_book(job,protocol)==(child,None)
        runner.save_json(job/'research_decision.json',dict(status='data_pending',reason='旧研究标签'))
        with patch.object(runner,'model_run',side_effect=AssertionError('已封存的子目录账本无需再发研究会话')):
            decision,_ = runner.research_result(None,{},job,{'id':'fixture-ready'})
            assert decision['status']=='data_pending'
        (job/'saved_root.csv').rename(job/'ledger.csv')
        runner.save_json(root/'market_calendar.json',dict(source=SOURCE,start=dates[0],end=dates[-1],sessions=dates))
        try:
            select_scoring_book(job,protocol)
        except ValueError as exc:
            assert '内容不同' in str(exc)
        else:
            raise AssertionError('存在未交接的封存修正版时不能自动评分旧账本')
        handoff = job/'submission_evidence.json'
        runner.save_json(handoff,dict(execution_and_cost=['corrected/fees.csv'],
                                     v1_readiness=dict(ledger_sha256=runner.digest(child/'ledger.csv'))))
        assert select_scoring_book(job,protocol)==(child,handoff)
        runner.save_json(job/'official_submission.json',dict(ledger_path='ledger.csv'))
        register_correction(job,'fixture-ready','corrected/ledger.csv')
        book,revision = select_scoring_book(job,protocol)
        assert book==child and revision==job/'v1_ledger_revision.json'
        with patch.object(runner,'RUNTIME',root):
            ledger,_,_ = runner.full_research_ledger(book,protocol)
            manifest = runner.prepare_v1(job,book,protocol,ledger,'fixture-ready',revision)
            assert manifest['initial_date']=='2018-12-31' and manifest['index_date'] is False
            runner.save_json(job/'official_submission.json',manifest)
            score = runner.evaluate_verified(job,job/'official_submission.json',job/'v1_result.json')
        assert score['screening_status']=='FAIL' and score['evidence_status']=='pending'
        assert score['start']==manifest['initial_date']
        assert score['inputs']['ledger_sha256']==runner.digest(child/'ledger.csv')
        runner.assert_scored_book(job,job/'official_submission.json',ledger,score)
        with (child/'ledger.csv').open('a',encoding='utf-8') as stream:
            stream.write('\n')
        try:
            select_scoring_book(job,protocol)
        except ValueError as exc:
            assert '指纹' in str(exc)
        else:
            raise AssertionError('坏修正版不得回退到旧账本')
    print('修正版校验通过：V1 只采用登记的封存账本，指纹异常无旧版回退。',flush=True)


def replay_sample_smoke():
    with tempfile.TemporaryDirectory(prefix='pipeline-replay-sample-') as folder:
        job = Path(folder).resolve()
        signal_day, trade_day = '2020-01-02', '2020-01-03'
        source_id = 'fixture-micro-sample'
        (job/'source.pdf').write_bytes(b'fixture for an undisclosed worked example')
        protocol = dict(strategy_id=source_id,strategy_version='fixture-sample',source_kind='reconstruction',
                        screening_scope='official',rule_contract={k:dict(kind='assumption',rule=k,basis='fixture')
                                                                  for k in ('universe','signal','rebalance','allocation',
                                                                            'execution','data_availability')},
                        v1_preflight=dict(planned_start=signal_day,planned_end='2026-11-20',
                                          proxy_used=False,ledger_path='nav.csv',date_column='date',
                                          equity_column='nav',initial_capital=10000,cost_profile='fixture'))
        runner.save_json(job/'protocol.json',protocol)
        seal_research(job,source_id)
        runner.save_json(job/'known_prices.json',dict(aaa=[10,12],bbb=[10,11]))
        plan = dict(cases=[dict(id='one',signal_date=signal_day,execution_kind='fills',
                                source=dict(kind='independent_calculation',basis='用两只标的的原始价格手算',
                                            files=['known_prices.json']),
                                expected=dict(signal={'aaa':.2,'selected':['aaa']},weights={'aaa':.7,'bbb':.3},
                                              execution=[dict(symbol='aaa',side='buy',date=trade_day,at='open')]))])
        runner.save_json(job/'replay_sample_plan.json',plan)
        freeze_sample(job,source_id)
        code = job/'replay.py'
        prefix = '''import argparse
import json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument('--micro-sample', type=Path, required=True)
parser.add_argument('--sample-output', type=Path, required=True)
args = parser.parse_args()
uses = json.loads(args.micro_sample.read_text())
case = uses[0]
assert case['fields'] == ['signal','weights','execution'] and 'expected' not in case
raw = json.loads(Path('known_prices.json').read_text())
score = raw['aaa'][1] / raw['aaa'][0] - 1
'''

        def write_entrypoint(negative, allocation, slot):
            runner.atomic_text(code,prefix+f'''
result = {{case['id']: dict(signal_date=case['signal_date'], signal=dict(aaa=score*{negative}, selected=['aaa']),
                          weights=dict(aaa={allocation}, bbb=1-{allocation}),
                          execution=[dict(symbol='aaa', side='buy', date='{trade_day}', at='{slot}')])}}
args.sample_output.write_text(json.dumps(result), encoding='utf8')
''')

        runner.save_json(job/'replay_inputs.json',dict(entrypoint=code.name,files=[code.name,'known_prices.json']))
        write_entrypoint(-1,.5,'close')
        try:
            seal_replay(job,source_id)
        except ValueError as exc:
            assert '实际差异' in str(exc)
        else:
            raise AssertionError('三类实测差异未被挡在长回测之前')
        actual = runner.read_json(job/'replay_sample_result.json')
        assert actual['status']=='mismatch' and set(actual['cases'][0]['differences'])==set(replay_sample.FIELDS)
        assert not (job/'replay_seal.json').exists() and not (job/'nav.csv').exists()

        original = runner.digest(job/'replay_sample_freeze.json')
        write_entrypoint(1,.7,'open')
        sealed = seal_replay(job,source_id)
        assert runner.digest(job/'replay_sample_freeze.json')==original
        assert runner.digest(job/'replay_sample_result.json')==sealed['sample_check_sha256']
        assert runner.read_json(job/'replay_sample_result.json')['checked']==list(replay_sample.FIELDS)
        assert runner.read_json(job/'replay_sample_first_mismatch.json')['status']=='mismatch'
        assert seal_replay(job,source_id)==sealed
        unaligned = {**plan['cases'][0], 'source': dict(kind='paper_example',page=3,basis='原文示例数据不可得')}
        report = replay_sample.compare(dict(cases=[unaligned]),{'one': {
            'signal_date':signal_day,'signal':{'aaa':-.2,'selected':['bbb']}, 'weights':{'bbb':1},
            'execution':[dict(symbol='bbb',side='buy',date=trade_day,at='close')]}})
        assert report['status']=='unverified' and report['cases'][0]['comparison_only']
        assert set(report['cases'][0]['differences'])==set(replay_sample.FIELDS)
        actual = runner.read_json(job/'replay_sample_result.json')['cases'][0]['actual']
        coarse = {**actual, 'execution':[{**actual['execution'][0],'at':'session'}], 'signal_date':signal_day}
        assert replay_sample.compare(plan,{'one':coarse})['gaps'].keys()=={'execution'}
        runner.save_json(job/'replay_sample_plan.json',dict(cases=[]))
        try:
            seal_replay(job,source_id)
        except ValueError as exc:
            assert '预期已变更' in str(exc)
        else:
            raise AssertionError('封存后的样本预期变动仍被接受')
    print('小样本验证通过：同一回放入口核对信号、配权和成交时点，差异拦在正式回放前。',flush=True)


def token_saving_smoke():
    import sys

    import research_tools
    import research_tables
    import tushare_probe

    with tempfile.TemporaryDirectory(prefix='pipeline-tool-output-') as folder:
        root = Path(folder).resolve()
        run = research_tools.run_logged(
            [sys.executable,'-c','print("x"*120000);raise SystemExit(7)'],Path('run.log'),root)
        assert run['exit_code']==7 and run['truncated'] and len(run['tail'])<=1600
        assert len((root/'run.log').read_text().strip())==120000
        preview = research_tools.text_section(root/'run.log', 1, 1, 1, max_chars=40)
        assert preview['lines'][0]['text']=='x'*40 and preview['next']==dict(start=1,column=41)
        last = research_tools.text_section(root/'run.log', 1, 119_991, 1, max_chars=40)
        assert last['lines'][0]['text']=='x'*10 and last['next'] is None
        (root/'sample.txt').touch()
        page = research_tools.list_files(root,'*',1,1)
        assert page['total']==2 and page['files']==['sample.txt']

        table = pd.DataFrame({'symbol':['000001','000002','000001','000001'],
                              'date':['20200102','2018-05-01','2020-02-31','2021-03-15'],
                              'note':['a',None,'c','d'*170]})
        table.to_csv(root/'sample.csv',index=False)
        table.to_parquet(root/'sample.parquet',index=False)
        with patch.object(research_tables,'CHUNK_ROWS',2):
            for name in ('sample.csv','sample.parquet'):
                path = root/name
                totals = research_tables.summarize_table(path,date_field='date')
                assert totals['total_rows']==4 and totals['missing']['note']==1 and 'samples' not in totals
                subset = research_tables.summarize_table(path,['symbol','note'],'date',
                                                         [('symbol','000001')],sample=1,offset=1)
                assert subset['matched_rows']==3 and subset['samples'][0]['record']==3 and subset['next_offset']==2
                assert subset['samples'][0]['values']['symbol']=='000001'
                assert subset['date_coverage']==dict(field='date',first='2020-01-02',last='2021-03-15',
                                                     valid_rows=2,unparsed_rows=1)
                final = research_tables.summarize_table(path,['note'],filters=[('symbol','000001')],
                                                        sample=1,offset=subset['next_offset'])
                assert final['samples'][0]['record']==4 and final['samples'][0]['clipped']==['note']
                assert final['samples'][0]['values']['note']=='d'*120 and final['next_offset'] is None

        request = tushare_probe.request_spec('report_rc',{'report_date':'20191230'},'ts_code,np')
        destination = Path('verified.json')
        with patch.object(tushare_probe,'fetch_request',return_value=table) as fetch:
            verified = tushare_probe.run_probe(root,destination,request)
            before = runner.digest(root/destination)
            assert tushare_probe.run_probe(root,destination,request,reuse=True)==dict(verified,reused=True)
            assert fetch.call_count==1 and runner.digest(root/destination)==before
            other = tushare_probe.request_spec('report_rc',{'report_date':'20200102'},'ts_code,np')
            with (patch.object(tushare_probe,'fetch_request',side_effect=AssertionError('unexpected fetch'))):
                for changed, detail in ((other,'回执与请求不一致'),(request,'数据指纹已变化')):
                    if changed == request:
                        (root/verified['data']).write_bytes(b'changed')
                    try:
                        tushare_probe.run_probe(root,destination,changed,reuse=True)
                    except ValueError as exc:
                        assert detail in str(exc)
                    else:
                        raise AssertionError('不匹配的回执不能复用')
        jobs = [root/'first',root/'second']
        for job in jobs:
            job.mkdir()
            runner.save_json(job/'probe.json',dict(provider='Tushare',status='rate_limited',request=request))
            runner.save_json(job/'history_coverage.json',dict(files=['probe.json'],observations=[
                dict(source='Tushare report_rc',status='rate_limited',file='probe.json')]))
            runner.save_json(job/'data_retry_request.json',dict(reason='历史预测取数限频'))

        calls = []
        def probe_transport(command, **_kwargs):
            job,*arguments = command
            value = lambda flag: arguments[arguments.index(flag)+1]
            fields = next(a.split('=',1)[1] for a in arguments if a.startswith('--fields='))
            original = tushare_probe.request_spec(value('--api'),json.loads(value('--params')),fields)
            assert original==request
            calls.append(job)
            if len(calls)==1:
                fetch = patch.object(tushare_probe,'fetch_request',side_effect=RuntimeError('HTTP 429'))
            else:
                fetch = patch.object(tushare_probe,'fetch_request',
                                     return_value=pd.DataFrame([dict(ts_code='600519.SH',np=10)]))
            with fetch:
                tushare_probe.run_probe(job,Path(value('--receipt')),original)

        now = runner.time.time()
        daily = dict(status='rate_limited',detail='抱歉，您访问该接口频率超限(10次/天)')
        today = runner.datetime(2026,11,26,9,32,tzinfo=tushare_probe.CHINA_TIME)
        reset = runner.datetime(2026,11,27,0,1,tzinfo=tushare_probe.CHINA_TIME)
        assert tushare_probe.retry_time(daily,today.timestamp(),900)==reset.timestamp()
        assert tushare_probe.retry_time({**daily,'retry_after':'42'},today.timestamp(),900)==today.timestamp()+42
        for unit, seconds in (('小时',3600),('分钟',60)):
            assert tushare_probe.retry_time({**daily,'detail':f'频率超限(10次/{unit})'},now,900)==now+seconds
        origin = dict(id='fixture-retry')
        candidate = dict(title='回合用量测试')
        with patch.object(runner,'RUNTIME',root), patch.object(runner,'wsl_command',side_effect=lambda job,*args:(job,*args)), \
             patch.object(runner.subprocess,'run',side_effect=probe_transport), \
             patch.object(runner,'refresh_calendar',return_value=root/'calendar.json'), \
             patch.object(runner,'summarize'), patch.object(runner,'model_run') as model:
            first,_ = runner.research_result(None,candidate,jobs[0],origin)
            second,_ = runner.research_result(None,candidate,jobs[1],origin)
            assert first['status']==second['status']=='data_pending' and first['retry_at']==second['retry_at']
            assert calls==jobs[:1] and not model.called
            assert tushare_probe.retry_time(dict(status='rate_limited',retry_after='42'),now,900)==now+42
            runner.save_json(jobs[1]/'probe.json',dict(source='Tushare report_rc',status='rate_limited',
                                                       params=request['params']))
            assert tushare_probe.pending_request(jobs[1]) is None
            model.return_value = dict(status='evidence_missing',reason='已读到自动重试产物')
            with patch.object(runner.time,'time',return_value=now+runner.DATA_RETRY_DELAY+60):
                recovered,_ = runner.research_result(None,candidate,jobs[0],origin)
                runner.research_result(None,candidate,jobs[0],origin)
            assert recovered['status']=='evidence_missing' and len(calls)==2
            assert all('程序已用原参数取回 1 行数据' in invocation.args[2] for invocation in model.call_args_list)
    print('用量优化验证通过：全量日志落盘，限流共用退避，取数恢复沿原会话，复用已核验回包。',flush=True)


def forecast_preflight_smoke():
    with tempfile.TemporaryDirectory(prefix='pipeline-forecast-') as folder:
        job = Path(folder)
        source = job/'source.txt'
        cooldown = job/'tushare_retry_cooldowns.json'
        moment = 10000.
        source.write_text('--- PDF 第 1 页 ---\n'
                          '本文全部策略均使用分析师一致预期EPS修订选股。'
                          '每月依据同一财年的修订对股票排序，生成次月组合。原文同时记录交易成本和行业权重约束。',
                          encoding='utf-8')
        runner.save_json(cooldown,{'report_rc':moment+120})
        with patch.object(runner,'RUNTIME',job), patch.object(runner.time,'time',return_value=moment), \
             patch.object(runner.subprocess,'run') as transport, patch.object(runner,'model_run') as model:
            result,_ = runner.research_result(None,{},job,{})
            assert result['status']=='data_pending' and result['retry_at']==moment+120
            transport.assert_not_called()
            model.assert_not_called()
        with patch.object(runner,'RUNTIME',job), patch.object(runner.time,'time',return_value=moment+121), \
             patch.object(runner,'replay_data_request',return_value=dict(status='recovered',rows=1,
                          receipt='probe.json',data='probe.parquet',request={'api':'report_rc'})) as probe:
            assert runner.forecast_start(job)[1] is None
            assert probe.call_args.args[1][0]['api']=='report_rc'
        source.write_text('--- PDF 第 1 页 ---\n'
                          '本文所有组合均使用日线选股。分析师一致预期仅用于解释结果，'
                          '每月按历史收益排序形成持仓，日线成交执行并记录费用。'
                          '部分财务风险按最近公告处理。',encoding='utf-8')
        with patch.object(runner,'RUNTIME',job), patch.object(runner,'replay_data_request') as probe:
            assert runner.forecast_start(job)==({},None)
            probe.assert_not_called()
        cross_page = (
            '--- PDF 第 1 页 ---\n目录\n1. 量价选股策略 .................. 2\n'
            '1.1. 策略设计 .................. 2\n2. 研究附录 .................. 3\n'
            '本文主要研究日线量价信息以及风格风险对组合实际权重的影响。\n'
            '--- PDF 第 2 页 ---\n1.1. 策略设计\n'
            '大类风格因子的定义详见附录1。所有风格因子中性控制为约束条件，求解组合权重。'
            '按月运行策略，股票下单后记录成交、费用及下一次调仓日期。\n'
            '--- PDF 第 3 页 ---\n附录1 大类风格因子定义明细\n'
            '成长因子中使用一致预期净利润。滚动窗口按财年划分，并调整同业比较基准，成本在正文另有独立说明。\n'
        )
        source.write_text(cross_page,encoding='utf-8')
        with patch.object(runner,'RUNTIME',job), patch.object(runner.time,'time',return_value=moment), \
             patch.object(runner,'refresh_calendar',side_effect=AssertionError('must defer before research')), \
             patch.object(runner.subprocess,'run') as transport, patch.object(runner,'model_run') as model:
            result,_ = runner.research_result(None,{},job,{})
            assert result['retry_at']==moment+120
            proof = runner.read_json(job/'forecast_preflight.json')
            assert proof['source_page']==2 and proof['reference_page']==2 and proof['definition_pages']==[3]
            transport.assert_not_called()
            model.assert_not_called()
        for variant in (
            cross_page.replace('详见附录1','详见附录2'),
            cross_page.replace('成长因子中使用一致预期净利润。','一致预期净利润仅用于解释结果。'),
            cross_page.replace('所有风格因子中性控制为约束条件','不采用所有风格因子中性约束'),
            cross_page.replace('所有风格因子中性控制为约束条件','只对市值风格中性做约束'),
            cross_page.replace('2. 研究附录','1.2. 独立日线组合 .................. 2\n2. 研究附录'),
            cross_page.replace('按月运行策略','另有独立日线选股组合。按月运行策略'),
        ):
            source.write_text(variant,encoding='utf-8')
            assert runner.forecast_start(job)==({},None)
    print('券商预测预检通过：新研报限频时不启动模型，到期探测，解释性引用不拦截。',flush=True)


def false_block_smoke():
    with tempfile.TemporaryDirectory(prefix='pipeline-false-block-') as folder:
        root = Path(folder).resolve()
        jobs = root/'jobs'
        jobs.mkdir()
        settings = dict(RUNTIME=root,JOBS=jobs,STATE=root/'queue.sqlite3')
        sha = 'a'*64
        with patch.multiple(runner,**settings), patch.object(runner,'summarize'), closing(runner.open_queue()) as db:
            db.execute("insert into queue(sha,title,original,arrived,status,attempts) values(?,?,?,0,'queued',2)",
                       (sha,'范围待核示例','source.pdf'))
            db.commit()
            row = db.execute('select * from queue where sha=?',(sha,)).fetchone()
            preview = dict(status='rules_missing',source_selection='第 8 页公式',assessment='文字结果无上下标',
                           rule_evidence=[],required_data=[])
            with patch.object(runner,'load_source',side_effect=lambda job,row: (job/'source.txt').write_text('source')), \
                 patch.object(runner,'catalog_id',return_value=dict(id='example')), \
                 patch.object(runner,'start_research'), patch.object(runner,'checkpoint') as checkpoint, \
                 patch.object(runner,'model_run',return_value=preview) as model:
                runner.review_source(db,row)
            assert model.call_args.kwargs['source_only'] and not checkpoint.called
            status,detail = db.execute('select status,detail from queue where sha=?',(sha,)).fetchone()
            assert status=='awaiting_execution' and '待核原页' in detail
            with patch.object(runner,'load_source',side_effect=lambda job,row: (job/'source.txt').write_text('source')), \
                 patch.object(runner,'catalog_id',return_value=dict(id='example')), \
                 patch.object(runner,'start_research'), \
                 patch.object(runner,'research_result',return_value=(
                     dict(status='scope_excluded',reason='模型认为主方案需要分钟线，另有日频分支'),False)):
                runner.process(db,row)
            assert db.execute('select status,v1 from queue where sha=?',(sha,)).fetchone()[:]==('scope_pending',None)
            work = jobs/sha
            branch = dict(branch_id='monthly',name='月初等权独立方案',source_pages=[5,6,7],
                          role='strategy',disposition='pending',reason='使用已披露季度重仓')
            runner.save_json(work/'strategy_branches.json',dict(branches=[branch]))
            first = dict(status='scope_excluded',reason='原文主方案使用分钟信号')
            follow = dict(status='data_pending',reason='月频分支已转查季度持仓原始公告')
            with patch.object(runner,'refresh_calendar',return_value=root/'calendar.json'), \
                 patch.object(runner,'model_run',side_effect=[first,follow]) as model:
                out,_ = runner.research_result(db,row,work,dict(id='example'))
                assert out==follow and [c.args[1] for c in model.call_args_list]==['research','scope_review']
                assert 'monthly' in model.call_args.args[2]
            runner.save_json(work/'rule_gap.json',dict(field='signal',missing='主方案未给训练标签',source_pages=[1],
                alternatives=[dict(proposal='价格方向',basis='第 1 页',mechanism_conflict='原文为排序标签')]))
            assert 'monthly' in runner.remaining_branch_review(work,'rules_missing')
            runner.save_json(work/'probe.json',dict(status='rate_limited'))
            runner.save_json(work/'history_coverage.json',dict(start=None,end=None,missing_input='信号数据',
                files=['probe.json'],observations=[dict(field='input',source='vendor',file='probe.json',status='rate_limited')]))
            assert runner.remaining_branch_review(work,'history_short') is None
            runner.save_json(work/'strategy_branches.json',dict(branches=[{**branch,'disposition':'out_of_scope'}]))
            with patch.object(runner,'refresh_calendar',return_value=root/'calendar.json'), \
                 patch.object(runner,'model_run',return_value=first) as model:
                out,_ = runner.research_result(db,row,work,dict(id='example'))
                assert out==first and model.call_count==1
            failure = runner.model_failure('research','fixture',4294967295,'','',True)
            assert isinstance(failure,runner.BackendUnavailable)
            with patch.object(runner,'process',side_effect=failure):
                assert runner.process_candidate(row,False)=='backend_wait'
            state = db.execute('select status,attempts,retry_after from queue where sha=?',(sha,)).fetchone()
            assert state['status']=='backend_wait' and state['attempts']==2 and state['retry_after']>runner.time.time()
            assert runner.enqueue_resume(db,sha)==jobs/sha
            assert db.execute('select status,attempts,retest from queue where sha=?',(sha,)).fetchone()[:]==('queued',0,None)
            db.execute('delete from queue')
            for index in range(6):
                db.execute("insert into queue(sha,title,original,arrived,status) values(?,?,?,?,'queued')",
                           (str(index)*64,str(index),'source.pdf',index))
            db.commit()

            first_wave, restored_wave = Barrier(2, timeout=3), Barrier(2, timeout=3)
            probe_order = []
            def complete(row, source_only):
                index = int(row['title'])
                probe_order.append(('start',index))
                if index in (0,1):
                    first_wave.wait()
                if index==2:
                    runner.time.sleep(.1)
                if index==3:
                    runner.MODEL_SERVICE_LAST_OK = runner.time.monotonic()
                if index in (4,5):
                    restored_wave.wait()
                with closing(runner.open_queue()) as worker_db:
                    runner.update(worker_db,row['sha'],status='data_pending')
                probe_order.append(('end',index))
                return 'backend_wait' if index==0 else True

            with patch.multiple(runner,BACKEND_RETRY_DELAY=0,MODEL_SERVICE_LAST_OK=0), \
                 patch.object(runner,'scan'), patch.object(runner,'process_candidate',side_effect=complete):
                runner.run(False,workers=2)
            assert probe_order.index(('end',2))<probe_order.index(('start',3))
            assert probe_order.index(('end',3))<probe_order.index(('start',4))
    print('误拦接续验证通过：模型范围结论保留待核，共用故障不扣候选重试次数，同轮恢复保留产物。',flush=True)


if __name__=='__main__':
    import sys
    from smoke_lifecycle import run as lifecycle_smoke
    smoke('--live-audit' in sys.argv)
    parallel_smoke()
    parallel_smoke(candidate_count=3)
    resume_smoke()
    closing_guards_smoke()
    correction_smoke()
    replay_sample_smoke()
    token_saving_smoke()
    forecast_preflight_smoke()
    false_block_smoke()
    lifecycle_smoke()

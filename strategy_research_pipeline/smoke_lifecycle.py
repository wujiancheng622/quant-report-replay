"""Offline regression cases for failures at the boundaries between pipeline stages."""

from contextlib import closing
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

import pandas as pd

import runner


def intake(root):
    inbox, jobs = root/'inbox', root/'jobs'
    inbox.mkdir()
    jobs.mkdir()
    settings = dict(RUNTIME=root,STATE=root/'queue.sqlite3',DB_PATH=root/'catalog.sqlite3',INBOX=inbox,JOBS=jobs)
    with patch.multiple(runner,**settings), closing(runner.open_queue()) as db:
        runner.catalog('init')
        before = inbox/'drop.pdf'
        before.write_bytes(b'%PDF-1.4\n'+b'x'*130+b'\n%%EOF')
        old_pdf = before.read_bytes()
        first = runner.digest(before)
        runner.scan(db)
        after = inbox/'renamed.pdf'
        before.rename(after)
        runner.scan(db)
        get = lambda token: db.execute('select * from queue where sha=?',(token,)).fetchone()
        assert Path(get(first)['original'])==after
        after.write_bytes(b'%PDF-1.4\n'+b'y'*130+b'\n%%EOF')
        with patch.object(runner,'summarize'),patch.object(runner,'model_run',side_effect=AssertionError('原件不对应')):
            runner.process_candidate(get(first),False)
        assert get(first)['status']=='awaiting_source'
        second = runner.digest(after)
        before.write_bytes(old_pdf)
        runner.scan(db)
        assert get(first)['status']=='queued' and Path(get(first)['original'])==before

        # The same inbox basename can later be reused for an entirely different PDF.
        owners, rebuilt = [], []
        for sha,content in ((first,old_pdf),(second,after.read_bytes())):
            row=dict(get(sha),original=str(before))
            job=jobs/sha
            job.mkdir(exist_ok=True)
            (job/'source.pdf').write_bytes(content)
            runner.save_json(job/'protocol.json',{})
            origin = runner.catalog_id(db,job,row)
            config = dict(strategy_version='local-v1',source_kind='reconstruction')
            child = runner.resolved_candidate(origin,config,job)
            assert runner.resolved_candidate(origin,config,job)['id']==child['id']
            owners.append(origin['id'])
            rebuilt.append(child['id'])
        assert len(set(owners))==len(set(rebuilt))==2
        assert runner.catalog('find','--id',owners[0])[0]['pdf_sha256']==first
        (inbox/'copy.pdf').write_bytes(old_pdf)
        runner.scan(db)
        assert db.execute('select count(*) from queue').fetchone()[0]==2

        new = inbox/'manual-pass.pdf'
        new.write_bytes(b'%PDF-1.4\n'+b'z'*130+b'\n%%EOF')
        previous = dict(id='external',title='只完成外部初筛',pdf_sha256=runner.digest(new),research_status='backtested',
                        research_runs=[dict(run_id='desktop',checkpoints={'screen':{'outcome':'pass'},
                                          'gate':{'outcome':'pass','evidence_paths':[str(new)]}})])
        with patch.object(runner,'records',return_value=[previous]):
            runner.scan(db)
        assert get(previous['pdf_sha256'])['status']=='queued'
        closed = inbox/'manual-audited.pdf'
        closed.write_bytes(b'%PDF-1.4\n'+b'w'*130+b'\n%%EOF')
        complete = {**previous,'pdf_sha256':runner.digest(closed),'research_status':'audited',
                    'research_runs':[dict(run_id='desktop',checkpoints={'screen':{'outcome':'pass'},
                                     'audit':{'outcome':'pass','evidence_paths':[str(closed)]}})]}
        with patch.object(runner,'records',return_value=[complete]):
            runner.scan(db)
        assert get(complete['pdf_sha256'])['status']=='previous'


def workers_and_transport(root):
    with patch.multiple(runner,RUNTIME=root,STATE=root/'workers.sqlite3'),closing(runner.open_queue()) as db:
        for number in range(3):
            db.execute("insert into queue(sha,original,title,arrived,status) values(?,?,?,?,'queued')",
                       (str(number)*64,'x',str(number),number))
        db.commit()

        def run_one(worker_db,row):
            if row['title']=='0':
                raise IndexError('孤立的空表错误')
            runner.update(worker_db,row['sha'],status='previous')
            if row['title']=='1':
                raise RuntimeError('完成后的清理异常')

        with patch.object(runner,'process',side_effect=run_one),patch.object(runner,'scan'),patch.object(runner,'summarize'):
            runner.run(watch=False,workers=1)
        assert [x[0] for x in db.execute('select status from queue order by arrived')]==['run_failed','previous','previous']
        request = dict(api='report_rc',params={'trade_date':'20190102'},fields='ts_code')
        with patch.object(runner.tushare_probe,'pending_request',return_value=(request,'source.json')), \
             patch.object(runner,'wsl_command',return_value=['fixture']), \
             patch.object(runner.subprocess,'run',side_effect=OSError('临时进程故障')) as transport:
            a,b = root/'request1',root/'request2'
            a.mkdir()
            b.mkdir()
            retry = runner.replay_data_request(a)
            follower = runner.replay_data_request(b)
            assert retry['retry_at']==follower['retry_at']>runner.time.time() and transport.call_count==1


def consecutive_requests(root):
    job = root/'job'
    job.mkdir()
    specs = [runner.tushare_probe.request_spec('report_rc',{'trade_date':d},'ts_code') for d in ('20190102','20190103')]
    observations=[]
    def ask_for(index):
        path = f'source-{index}.json'
        runner.save_json(job/path,dict(provider='Tushare',status='rate_limited',request=specs[index]))
        observations.append(dict(field='历史预测',source='Tushare report_rc',file=path,status='rate_limited'))
        runner.save_json(job/'history_coverage.json',dict(start=None,end=None,missing_input='历史预测',
                         observations=observations,files=[item['file'] for item in observations]))
    ask_for(0)
    runner.save_json(job/'data_retry_request.json',{'reason':'隔离回归'})
    runner.save_json(job/'data_retry_decision.json',dict(status='data_pending',reason='旧的通用重试结论'))
    calls=[]
    def transport(command,**kwargs):
        target = Path(command[-1])
        request = specs[len(calls)]
        calls.append(request)
        runner.tushare_probe.run_probe(job,target,request)
    used=[]
    def model(work,phase,instruction,name):
        saved=work/f'{phase}_decision.json'
        if saved.is_file():
            return runner.read_json(saved)
        assert phase==runner.tushare_probe.retry_phase(specs[len(used)])
        used.append(phase)
        if len(used)==1:
            ask_for(1)
            result=dict(status='data_pending',reason='已收到前一日，需要后一日')
        else:
            result=dict(status='evidence_missing',reason='两次精确取数已交接，另缺分类字段')
        runner.save_json(saved,result)
        return result
    with (patch.object(runner,'RUNTIME',root), patch.object(runner,'summarize'),
          patch.object(runner,'refresh_calendar',return_value=root/'calendar.json'),
          patch.object(runner,'wsl_command',side_effect=lambda directory,*args:args),
          patch.object(runner.subprocess,'run',side_effect=transport),
          patch.object(runner.tushare_probe,'fetch_request',return_value=pd.DataFrame([{'ts_code':'fixture'}])),
          patch.object(runner,'model_run',side_effect=model)):
        first,_=runner.research_result(None,{'title':'test'},job,{'id':'fixture'})
        assert first['status']=='data_pending' and first['retry_at']>runner.time.time()
        second,_=runner.research_result(None,{'title':'test'},job,{'id':'fixture'})
        cached,_=runner.research_result(None,{'title':'test'},job,{'id':'fixture'})
        assert second==cached and second['status']=='evidence_missing'
        assert calls==specs and len(set(used))==len(used)==2


def cached_scores(root):
    dates = pd.bdate_range('2018-01-02','2025-01-02')
    for growth,correct in ((1.12,'PASS'),(.97,'FAIL')):
        job=root/correct
        job.mkdir()
        manifest=dict(strategy_id='fixture',strategy_version='one',strategy_type='fund',cost_profile='fee paid',
                      run_role='OFFICIAL_MAIN',cost_scenario='NORMAL',ledger_path='ledger.parquet',date_column='trading_day',
                      index_date=True,initial_date='2017-12-29',equity_column='equity',initial_capital=1e6)
        ledger=job/'ledger.parquet'
        pd.DataFrame({'equity':[1e6*growth**((day-dates[0]).days/365.25) for day in dates]},
                     index=dates.rename('trading_day')).to_parquet(ledger)
        sub, result = job/'official_submission.json',job/'v1_result.json'
        runner.save_json(sub,manifest)
        official=runner.evaluate_verified(job,sub,result)
        assert official['screening_status']==correct and official['start']==manifest['initial_date']
        for changes in (dict(screening_status='FAIL' if correct=='PASS' else 'PASS',numeric_v1_pass=correct!='PASS',
                             return_drawdown_pass=correct!='PASS'),dict(cagr=.01),dict(strategy_version='other')):
            runner.save_json(result,{**official,**changes})
            with TestCase().assertRaises(ValueError):
                runner.evaluate_verified(job,sub,result)
        runner.save_json(result,official)
        assert runner.evaluate_verified(job,sub,result)==official
        corrected=job/'v1_result_verified.json'
        runner.save_json(corrected,official)
        assert runner.official_score_path(job)==corrected


def audit_and_mail(root):
    job = root/'archive-sample'
    job.mkdir()
    runner.atomic_text(job/'source.txt','a'*415_000)
    runner.atomic_text(job/'engine.py','def signal(): return 0\n')
    runner.atomic_text(job/'ledger.csv','date,equity\n2020-01-02,1000\n2026-01-02,1000\n')
    runner.save_json(job/'audit_inputs.json',[])
    runner.save_json(job/'protocol.json',dict(rule='fixture'))
    runner.save_json(job/'official_submission.json',dict(date_column='date',equity_column='equity'))
    runner.save_json(job/'replay_inputs.json',dict(entrypoint='engine.py',files=['engine.py']))
    sealed = dict(files={'engine.py':runner.digest(job/'engine.py')})
    runner.save_json(job/'replay_seal.json',sealed)
    runner.extract_audit_packet(job,job/'ledger.csv')
    body_size=sum(i['chars'] for i in runner.read_json(job/'audit_packet_receipt.json'))
    runner.save_json(job/'replay_sample_result.json',{'status':'verified'})
    runner.save_json(job/'replay_sample_plan.json',{'worked_example':'x'*(620_000-body_size+1000)})
    runner.save_json(job/'replay_seal.json',{**sealed,'sample_check_sha256':runner.digest(job/'replay_sample_result.json')})
    packet=runner.extract_audit_packet(job,job/'ledger.csv')
    refs=runner.read_json(job/'audit_packet_receipt.json')
    assert 'engine.py' in {i['artifact'] for i in refs} and 'replay_sample_plan.json' not in {i['artifact'] for i in refs}
    assert (job/'audit_packet.txt').read_bytes()==packet.encode()
    runner.save_json(job/'audit_decision.json',dict(summary='独立旧回复'))
    runner.save_json(job/'audit_dispatch.json',dict(sha256=runner.sha256(packet.encode()).hexdigest(),returncode=0,
                                                   decision_sha256=runner.digest(job/'audit_decision.json')))
    runner.save_json(job/'audit_decision.json',dict(summary='另一份回复'))
    with TestCase().assertRaisesRegex(runner.ModelError,'实际返回不一致'):
        runner.model_run(job,'audit',packet,runner.AUDIT_MODEL,audit=True)

    with patch.multiple(runner,RUNTIME=root,JOBS=root,STATE=root/'mail.sqlite3'),closing(runner.open_queue()) as db:
        db.execute("insert into queue(sha,original,title,arrived,status,mail) values(?, 'x', 'x', 0, 'passed','UPDATE_NOT_SENT')",
                   (job.name,))
        db.commit()
        runner.atomic_text(job/'audit.md','新的报告\n')
        new=dict(event='current',status='UPDATE_NOT_SENT')
        runner.save_json(job/'mail_state.json',new)
        outbox=root/'mail_outbox'
        outbox.mkdir()
        for token,state in (('old-attempt','ATTEMPTED'),('old-ready','READY')):
            runner.save_json(outbox/f'{token}.json',dict(event=token,job=str(job),report='旧报告',
                                                        status=state,attempts=1,retry_after=0))
        with patch.object(runner.pipeline_mail,'send',side_effect=AssertionError('旧报告不能再提交')):
            runner.recover_notifications(db)
        assert runner.read_json(job/'mail_state.json')==new
        assert runner.read_json(outbox/'old-attempt.json')['status']=='UNCONFIRMED'
        assert runner.read_json(outbox/'old-ready.json')['status']=='SUPERSEDED'


def run():
    for check in (intake,workers_and_transport,consecutive_requests,cached_scores,audit_and_mail):
        with tempfile.TemporaryDirectory(prefix='pipeline-stage-regression-') as folder:
            check(Path(folder).resolve())
    print('全流程交接验证通过：原件与版本、候选隔离、取数恢复、缓存成绩、独审材料与通知归属。',flush=True)


if __name__=='__main__':
    run()

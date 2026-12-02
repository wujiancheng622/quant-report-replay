"""Fault-injection tests for staged recovery and the real WSL replay worker."""

from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch

import pandas as pd

import managed_replay as replay
import research_turn
import runner
from smoke_workflow import parallel_smoke
from v1_handoff import digest, freeze_sample, read_json, save_json, seal_replay, seal_research


SOURCE = 'smoke-staged'
SESSION = '01234567-8901-4000-8000-000000000001'
DAYS = pd.bdate_range('2020-01-02','2026-01-05').strftime('%Y-%m-%d').tolist()

ENTRY = """
import argparse
import csv
import json
from pathlib import Path
from time import sleep

def signal():
    return json.loads(Path('input.json').read_text())['score']

parser = argparse.ArgumentParser()
parser.add_argument('--micro-sample')
parser.add_argument('--sample-output')
args = parser.parse_args()
if args.micro_sample:
    rows = json.loads(Path(args.micro_sample).read_text())
    Path(args.sample_output).write_text(json.dumps({
        row['id']: dict(signal_date=row['signal_date'],signal={'score':signal()}) for row in rows
    }))
else:
    days = json.loads(Path('calendar.json').read_text())
    print('replay-started',flush=True)
    {before}
    with Path('ledger.csv').open('w',newline='') as out:
        writer = csv.writer(out)
        writer.writerow(['date','equity'])
        for i, day in enumerate({days}):
            writer.writerow([day,100_000+signal()*i])
    {after}
"""


def fixture(root, name, before='pass', days='days', after='pass'):
    job = root/name
    job.mkdir()
    (job/'source.pdf').write_bytes(b'%PDF-1.4 test raw source\n%%EOF\n')
    (job/'source.txt').write_text('Fixture source.',encoding='utf-8')
    (job/'evidence.md').write_text('Fixture rules.',encoding='utf-8')
    save_json(job/'calendar.json',DAYS)
    save_json(job/'input.json',dict(score=19))
    plan = dict(planned_start=DAYS[0],planned_end=DAYS[-1],proxy_used=False,ledger_path='ledger.csv',
                date_column='date',equity_column='equity',initial_capital=100000,cost_profile='NORMAL',
                calendar_path='calendar.json')
    contract = {field:dict(rule='Explicit fixed test rule',kind='assumption',basis='Fixture source')
                for field in ('universe','signal','rebalance','allocation','execution','data_availability')}
    save_json(job/'protocol.json',dict(strategy_id=SOURCE,strategy_version='smoke-v1',source_kind='original',
                                     screening_scope='official',rule_contract=contract,v1_preflight=plan))
    seal_research(job,SOURCE,require_calendar=True)
    save_json(job/'replay_sample_plan.json',dict(cases=[
        dict(id='first',signal_date=DAYS[0],
             source=dict(kind='independent_calculation',basis='Direct fixture snapshot',files=['input.json']),
             expected=dict(signal={'score':19}))],
        gaps=dict(weights='No allocations in this worker test',execution='No fills in this worker test')))
    freeze_sample(job,SOURCE)
    (job/'replay.py').write_text(ENTRY.replace('{before}',before).replace('{after}',after).replace('{days}',days),
                               encoding='utf-8')
    save_json(job/'submission_evidence_draft.json',dict(
        signal_timing=['input.json'],execution_and_cost=[],ledger_reconciliation=['ledger.csv'],
        v1_readiness=dict(blockers=[],observations=['Worker fixture'])))
    save_json(job/'replay_inputs.json',dict(entrypoint='replay.py',execution=replay.POLICY,
                                          files=['replay.py','calendar.json','input.json',
                                                 'submission_evidence_draft.json']))
    seal_replay(job,SOURCE)
    replay.arm(job,SOURCE)
    return job


def launch(job,*args,check=True):
    return subprocess.run(runner.wsl_command(job,runner.WSL_PYTHON,'-B',runner.wsl_path(runner.HERE/'managed_replay.py'),
                                             *args),capture_output=True,check=check,timeout=35)


def rejected(action,message):
    try:
        action()
    except ValueError as exc:
        assert message in str(exc),exc
    else:
        raise AssertionError('Expected rejection: '+message)


def wait_for(check, seconds=20):
    deadline = monotonic()+seconds
    while monotonic()<deadline:
        if check():
            return
        sleep(.1)
    raise AssertionError('Worker did not reach test checkpoint')


def replay_faults(root):
    success = fixture(root,'success')
    launch(success)
    receipt = replay.published(success)
    book = success/replay.BOOK
    assert receipt['rows']==len(DAYS)
    assert read_json(book/'submission_evidence.json')['v1_readiness']['ledger_sha256']==receipt['ledger_sha256']
    assert not (success/'ledger.csv').exists()
    launch(success)
    assert replay.published(success)==receipt
    (book/'ledger.csv').write_bytes(b'altered')
    rejected(lambda:replay.published(success),'回执不符')

    for filename in ('input.json','replay.py','protocol.json','source.pdf','calendar.json'):
        job = fixture(root,'changed-'+filename)
        with (job/filename).open('ab') as stream:
            stream.write(b' ')
        if filename=='protocol.json':
            message = '冻结协议已变动'
        elif filename=='source.pdf':
            message = '原文指纹发生变化'
        elif filename=='calendar.json':
            message = '交易日历发生变化'
        else:
            message = '输入快照在锁定后发生变化'
        rejected(lambda:replay.arm(job,SOURCE),message)
        assert launch(job,check=False).returncode!=0 and not (job/replay.BOOK).exists()

    for name,kwargs,arguments,reason in (
        ('partial',dict(days='days[:-1]'),(),'完整逐日账本'),
        ('failed_after_write',dict(after='raise SystemExit(19)'),(),'退出码 19'),
        ('time_limit',dict(before='sleep(8)'),('--timeout','1'),'已结束该次运行'),
    ):
        job = fixture(root,name,**kwargs)
        launch(job,*arguments)
        work = job/replay.WORK
        failure = read_json(work/'failure.json')
        assert reason in failure['reason'] and not runner.has_scoring_artifacts(job)
        assert not (job/replay.BOOK).exists()
        launch(job)
        assert read_json(work/'failure.json')==failure and len(list(work.glob('*.log')))==1

    job = fixture(root,'ack_interrupted')
    work = job/replay.WORK
    # Kill the worker at the boundary between writing a valid receipt and
    # publishing the directory. The next invocation must finish the rename.
    code = ('from pathlib import Path\nfrom unittest.mock import patch\nimport managed_replay as r\n'
            'with patch.object(Path,"rename",side_effect=SystemExit(81)):\n r.run(Path.cwd())')
    child = subprocess.run(runner.wsl_command(job,'/usr/bin/env','PYTHONPATH='+runner.wsl_path(runner.HERE),
                                               runner.WSL_PYTHON,'-B','-c',code),capture_output=True,timeout=35)
    assert child.returncode==81
    attempt = read_json(work/'active.json')['attempt']
    assert (work/attempt/replay.RECEIPT).is_file() and not runner.has_scoring_artifacts(job)
    launch(job)
    assert replay.published(job)['attempt']==attempt and len(list(work.glob('*.log')))==1


def lost_controller(root):
    job = fixture(root,'controller_exit',before='sleep(12)')
    # Record the running interpreter's PID rather than the Windows venv stub PID.
    code = (
        'import os, subprocess, sys\nfrom pathlib import Path\n'
        'Path("test-controller.pid").write_text(str(os.getpid()))\n'
        'subprocess.run(sys.argv[1:],check=True)'
    )
    command = runner.wsl_command(job,runner.WSL_PYTHON,'-B',runner.wsl_path(runner.HERE/'managed_replay.py'))
    controller = subprocess.Popen([sys.executable,'-B','-c',code,*command],cwd=job,
                                  stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                  creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        work = job/replay.WORK
        wait_for(lambda:any('replay-started' in log.read_text(encoding='utf-8') for log in work.glob('*.log')))
        pid = int((job/'test-controller.pid').read_text())
        subprocess.run(['taskkill.exe','/F','/PID',str(pid)],check=True,capture_output=True,timeout=10)
        assert controller.wait(timeout=10)!=0
        assert launch(job,check=False).returncode==replay.BUSY
        wait_for(lambda:(job/replay.BOOK/replay.RECEIPT).is_file())
        receipt = replay.published(job)
        launch(job)
        assert replay.published(job)==receipt and len(list(work.glob('*.log')))==1
    finally:
        if controller.poll() is None:
            controller.kill()
            controller.wait(timeout=10)


def turn_transport(root):
    job = root/'turns'
    job.mkdir()
    (job/'evidence.md').write_text('Fixture evidence',encoding='utf-8')
    phase = 'research_plan'
    log,_,answer,dispatch = research_turn.paths(job,phase)
    reply = dict(status='frozen',reason='Finite state test')
    request = dict(request_sha256='a'*64,model='fixture',effort='high',command=['/bin/false'],
                   instruction='Only used if recovery is broken.')
    events = [dict(type='thread.started',thread_id=SESSION),
              dict(type='item.completed',item=dict(type='agent_message',text=json.dumps(reply))),
              dict(type='turn.completed',usage=dict(input_tokens=15))]
    log.write_text(''.join(json.dumps(event)+'\n' for event in events),encoding='utf-8')
    save_json(answer,reply)
    save_json(dispatch,dict(request_sha256=request['request_sha256'],model='fixture',effort='high',
                            status='running',resume_id=None,log_offset=0,stderr_offset=0))
    wrapper = runner.wsl_command(job,runner.WSL_PYTHON,'-B',runner.wsl_path(runner.HERE/'research_turn.py'),phase)
    subprocess.run(wrapper,input=json.dumps(request),encoding='utf-8',check=True,timeout=30)
    assert research_turn.cached(job,phase,request['request_sha256'])==reply
    assert read_json(dispatch)['thread_id']==SESSION
    changed = subprocess.run(wrapper,input=json.dumps(dict(request,request_sha256='b'*64)),
                             encoding='utf-8',timeout=30)
    assert changed.returncode==research_turn.REQUEST_CHANGED
    save_json(answer,dict(reply,reason='Edited after completion'))
    assert research_turn.cached(job,phase,request['request_sha256']) is None


def retry_route(root):
    job = root/'retry-route'
    job.mkdir()
    (job/'source.pdf').write_bytes(b'%PDF-1.4 untouched test source\n')
    (job/'source.txt').write_text('Fixture text',encoding='utf-8')
    sha = digest(job/'source.pdf')
    with (patch.object(runner,'STATE',root/'test_queue.sqlite3'),closing(runner.open_queue()) as db):
        db.execute("insert into queue(sha,original,title,arrived,status) values(?,?,?,0,'queued')",
                   (sha,str(job/'source.pdf'),'dispatch fixture'))
        db.commit()
        row = db.execute('select * from queue').fetchone()
        feedback = 'already accepted route before controller lost connection'
        save_json(job/research_turn.STAGES,dict(version=1,source_id=SOURCE))
        save_json(job/'research_active_route.json',dict(phase='scope_review',feedback=feedback))
        with (patch.object(runner,'refresh_calendar',return_value=job/'calendar.json'),
              patch.object(runner,'summarize'),
              patch.object(runner,'forecast_start',side_effect=AssertionError('route must be resumed first')),
              patch.object(runner,'model_run',side_effect=[runner.CandidateBusy('busy'),
                  dict(status='source_pending',reason='intentionally cannot verify formula')]) as model):
            try:
                runner.research_result(db,row,job,{'id':SOURCE})
            except runner.CandidateBusy:
                pass
            else:
                raise AssertionError('Busy is a retryable transport state')
            assert (job/'research_active_route.json').is_file()
            out,_ = runner.research_result(db,row,job,{'id':SOURCE})
            assert out['status']=='source_pending' and not (job/'research_active_route.json').exists()
            assert all(c.args[1]=='scope_review_plan' and feedback in c.args[2] for c in model.call_args_list)
            assert all(c.kwargs['stage']=='plan' and c.kwargs['proof']==sha for c in model.call_args_list)


def repair_route(root):
    job = fixture(root,'repair-route')
    book,source = job/'protocol.json', job/'freeze_receipt.json'
    before = (digest(book),digest(source))
    row = dict(title='repair fixture',sha=digest(job/'source.pdf'))
    managed_failure = (None,'captured deterministic execution failure')
    responses = [dict(status='replay_ready',reason='Sealed'),
                 dict(status='implementation_blocked',reason='Needs detailed runtime repair'),
                 dict(status='evidence_missing',reason='Unverified original evidence')]
    with (patch.object(runner,'update'),patch.object(runner,'summarize'),
          patch.object(runner,'run_program_replay',return_value=managed_failure),
          patch.object(runner,'model_run',side_effect=responses) as model):
        result = runner.staged_research(None,row,job,SOURCE,'research','','','')
    assert result==responses[-1] and [c.kwargs['stage'] for c in model.call_args_list]==['implement','repair','escalate']
    assert (digest(book),digest(source))==before and not runner.has_scoring_artifacts(job)

    def replace_frozen_receipt(*args,**kwargs):
        protocol = read_json(book)
        protocol['v1_preflight']['cost_profile'] = 'Altered after the design'
        save_json(book,protocol)
        save_json(source,dict(read_json(source),sha256=digest(book)))
        return responses[0]

    with (patch.object(runner,'update'),patch.object(runner,'summarize'),
          patch.object(runner,'run_program_replay') as launch_worker,
          patch.object(runner,'model_run',side_effect=replace_frozen_receipt)):
        rejected(lambda:runner.staged_research(None,row,job,SOURCE,'research','','',''),
                 '冻结回执与开始实现时不一致')
    assert not launch_worker.called


if __name__=='__main__':
    with TemporaryDirectory(prefix='pipeline-staged-smoke-') as directory:
        root = Path(directory)
        replay_faults(root)
        lost_controller(root)
        turn_transport(root)
        retry_route(root)
        repair_route(root)
    with patch.object(runner,'DEFAULT_WORKERS',10):
        parallel_smoke(12)
    print('Staged WSL recovery, published receipt, input mutations, timeout, route resume and concurrency: passed.')

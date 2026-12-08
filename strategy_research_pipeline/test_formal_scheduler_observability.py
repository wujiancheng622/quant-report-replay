"""Offline scheduler regression tests using temporary Windows and WSL fixtures."""

from contextlib import closing, contextmanager
from functools import partial
import json
from pathlib import Path
import runpy
import subprocess
import sys
from threading import Event
import time

import pytest

import dual_pilot as pilot
import formal_observability as obs
import runner
import v1_handoff as handoff
from test_dual_pilot import fake_worker


A, B = 'a'*64, 'b'*64
OLD, NEW = 'retest-'+'1'*12, 'retest-'+'2'*12
HERE = Path(__file__).parent


def row(sha=A, **values):
    return dict(sha=sha, retest=None, pending_audit=None, status='queued',
                retry_after=0, arrived=sha == B) | values


def wsl(tmp_path, program, *args):
    return runner.wsl_command(tmp_path, '/usr/bin/python3', '-B', '-c', program, *args)


@contextmanager
def locked(path, *additional):
    program = """
import fcntl, sys
files = [open(name, 'ab') for name in sys.argv[1:]]
for file in files:
    fcntl.flock(file, fcntl.LOCK_EX)
print('locked', flush=True)
sys.stdin.read()
"""
    paths = [runner.wsl_path(file) for file in (path, *additional)]
    with subprocess.Popen(wsl(path.parent, program, *paths), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, encoding='utf-8',
                          creationflags=subprocess.CREATE_NO_WINDOW) as proc:
        assert proc.stdout.readline().strip() == 'locked'
        try:
            yield
        finally:
            proc.communicate(timeout=5)
            assert proc.returncode == 0


def snapshot(jobs, details=True):
    return obs.probe(jobs, (A,B), obs.ShortProcess(), details=details)


@pytest.fixture
def scheduler(tmp_path, monkeypatch):
    project = tmp_path/'project'
    runtime = project/'strategy_research_pipeline'/'runtime'
    pilot_root = tmp_path/'pilot'
    jobs = pilot_root/'runner'/'jobs'
    jobs.mkdir(parents=True)
    runtime.mkdir(parents=True)
    handoff.save_json(pilot_root/'formal-local-owned.json',dict(provider='local',sha256=[A,B]))
    monkeypatch.setenv('QUANT_DUAL_ROOT', str(pilot_root))
    monkeypatch.setenv('QUANT_FORMAL_ROOT', str(project))
    monkeypatch.setenv('QUANT_DUAL_PILOT', '1')
    monkeypatch.setattr(runner,'dual_pilot',pilot,raising=False)
    monkeypatch.setattr(runner,'STATE',runtime/'queue.sqlite3')
    monkeypatch.setattr(runner,'JOBS',jobs)
    monkeypatch.setattr(runner,'INBOX',tmp_path/'empty-inbox')
    monkeypatch.setattr(runner,'FORMAL_MAIL_SINCE_NS',None)
    monkeypatch.setattr(runner,'emit',lambda message: None)
    monkeypatch.setattr(runner,'recover_notifications',lambda db: None)
    with closing(runner.open_queue()) as db, db:
        db.executemany('INSERT INTO queue(sha,original,title,arrived,status) VALUES (?,?,?,?,?)',
                       [(sha,f'{sha}.pdf',sha,index,'queued') for index,sha in enumerate((A,B))])
    return runpy.run_path(str(HERE/'run_dual_formal.py')), jobs, runtime/'STOP', pilot_root/'formal-local-state.json'


def update(sha, **fields):
    with closing(runner.open_queue()) as db:
        runner.update(db, sha, **fields)


def test_model_wait_immediately_advances_next_candidate(scheduler, monkeypatch):
    entry, _, stop, state = scheduler
    calls = []

    def process(candidate, source_only):
        calls.append(candidate['sha'])
        if candidate['sha'] == A:
            update(A, status='model_wait', retry_after=time.time()+600)
        else:
            stop.touch()

    monkeypatch.setattr(runner,'process_candidate',process)
    entry['work']()
    assert calls == [A,B]
    saved = handoff.read_json(state)
    assert 590 < saved['waiting_retry'][A] <= 600 and saved['blocked_by_live_lock'] is None


def test_probe_failure_keeps_queue_closed(scheduler, monkeypatch):
    entry, _, stop, state = scheduler

    def unavailable(*args, **kwargs):
        stop.touch()
        raise subprocess.TimeoutExpired('fixture probe',2)

    monkeypatch.setattr(obs,'probe',unavailable)
    monkeypatch.setattr(runner,'process_candidate',lambda *args: pytest.fail('probe failure dispatched work'))
    entry['work']()
    assert 'fixture probe' in handoff.read_json(state)['lock_probe_error']


@pytest.mark.parametrize('status,expected', [('fault',A), ('timed_out',A), ('recovery_hold',None)])
def test_live_lock_blocks_next_candidate_even_during_cooldown(tmp_path, status, expected):
    job = tmp_path/A
    job.mkdir()
    now = time.time()
    handoff.save_json(job/'research_plan_dispatch.json',
                      dict(status='timed_out' if status == 'timed_out' else 'running',
                           request_sha256=A, deadline=now-5, started_at=now-15))
    (job/'research.jsonl').write_bytes(b'progress')
    (job/'research_plan.jsonl').write_bytes(b'wrong file')
    rows = {A:row(status=status,retry_after=now+500), B:row(B)}
    with locked(job/'.research_turn.lock'):
        live = snapshot(tmp_path)
        active, candidate, recovery, _ = obs.select_local(rows,B,live,now)
        assert active == A and (candidate['sha'] if candidate else None) == expected and recovery is None
        assert obs.active_detail(tmp_path,rows[A],live,now,blocked=True)['stdout_bytes'] == len(b'progress')
    assert obs.select_local(rows,A,snapshot(tmp_path),now)[1]['sha'] == B


def test_old_retest_recovers_exact_phase_and_then_obeys_current_cooldown(scheduler, monkeypatch):
    entry, jobs, stop, state = scheduler
    old = jobs/A/OLD
    old.mkdir(parents=True)
    update(A, retest=NEW, status='model_wait', retry_after=time.time()+600)
    handoff.save_json(old/'research_plan_dispatch.json',
                      dict(status='timed_out', request_sha256=A, deadline=time.time()-10, started_at=1))
    locks = locked(old/'.research_turn.lock')
    locks.__enter__()
    released = False
    events = []

    def recover(jobs_arg, sha, lease):
        nonlocal released
        assert jobs_arg == jobs and sha == A
        assert (lease['parent'],lease['phase'],lease['request']) == (OLD,'research_plan',A)
        assert handoff.read_json(state)['active_detail']['job_dir'] == str(old)
        events.append('recover')
        released = True
        locks.__exit__(None,None,None)

    def process(candidate, source_only):
        events.append(candidate['sha'])
        stop.touch()

    monkeypatch.setattr(obs,'recover_lease',recover)
    monkeypatch.setattr(runner,'process_candidate',process)
    try:
        entry['work']()
    finally:
        if not released:
            locks.__exit__(None,None,None)
    assert events == ['recover',B]


def test_timed_out_orphan_recovered_by_original_wsl_entry(tmp_path):
    program = """
import fcntl, json, os, signal, subprocess, sys
from pathlib import Path
from time import time
sys.path.insert(0, sys.argv[1])
import research_turn as turn
job = Path.cwd()
lease = (job/'.research_turn.lock').open('ab')
fcntl.flock(lease, fcntl.LOCK_EX)
child = subprocess.Popen(['/bin/sleep','30'], start_new_session=True, pass_fds=(lease.fileno(),))
try:
    lease.close()
    token = 'a'*64
    dispatch = turn.paths(job,'research_plan')[3]
    record = dict(status='timed_out', request_sha256=token, deadline=time()-1,
                  supervisor=dict(turn.process_identity(os.getpid()),start='incorrect-start'),
                  child=turn.process_identity(child.pid))
    turn.save_json(dispatch,record)
    assert turn.recover_only(job,'research_plan','b'*64) == turn.BUSY
    assert child.poll() is None
    assert turn.recover_only(job,'research_plan',token) == turn.WAIT_EXPIRED
    assert child.wait(timeout=1) == -signal.SIGTERM
    assert turn.recover_only(job,'research_plan',token) == 0
finally:
    if child.poll() is None:
        child.kill()
        child.wait()
"""
    command = runner.wsl_command(tmp_path, runner.WSL_PYTHON, '-B', '-c', program, runner.wsl_path(HERE))
    subprocess.run(command,check=True,timeout=20,creationflags=subprocess.CREATE_NO_WINDOW)


@pytest.mark.parametrize('case', ['running','published','failed','pending_publication','idle',
                                  'stale_attempt','mismatched_request'])
def test_managed_replay_observability(tmp_path, case):
    job = tmp_path/A
    work = job/'.managed-replay'
    attempt = '1'*32
    (work/attempt).mkdir(parents=True)
    request = work/'request.json'
    handoff.save_json(request,dict(fixture=True))
    token = handoff.digest(request)
    handoff.save_json(work/'active.json',dict(request_sha256=A if case == 'mismatched_request' else token,
                                            attempt=attempt,started_at=time.time()))
    if case == 'published':
        (job/'managed_replay_book').mkdir()
        handoff.save_json(job/'managed_replay_book'/'replay_execution.json',{})
    elif case == 'failed':
        handoff.save_json(work/'failure.json',dict(request_sha256=token))
    elif case == 'pending_publication':
        handoff.save_json(work/attempt/'replay_execution.json',{})
    primary = work/'worker.lock'
    if case == 'idle':
        primary.touch()
        observed = snapshot(tmp_path)
    else:
        held = (work/f'{attempt}.lock',) if case in ('running','mismatched_request') else ()
        with locked(primary,*held):
            observed = snapshot(tmp_path)
    detail = obs.active_detail(tmp_path,row(),observed,time.time())
    assert detail['phase'] == 'managed_replay'
    assert detail['observed_state'] == ('starting' if case in ('stale_attempt','mismatched_request') else case)


def test_replay_binds_new_attempt_before_validating_or_running(tmp_path):
    # The worker logic runs against WSL flock while request construction and
    # replay use fixture functions. No replay interpreter is dispatched.
    program = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import managed_replay as m
from formal_wsl_probe import replay_detail
job = Path.cwd()
work = job/m.WORK
work.mkdir()
request = dict(source_id='fixture', files={})
m.save_json(work/'request.json', request)
old = '1'*32
m.save_json(work/'active.json', dict(attempt=old,request_sha256=m.digest(work/'request.json')))
calls = 0
def seal(path, source):
    global calls
    pointer = m.read_json(work/'active.json')
    assert pointer['attempt'] != old
    assert replay_detail(job,'.')[0]['observed_state'] == 'running'
    calls += 1
    raise ValueError('fixture stops before dispatch')
m.request_for = seal
try:
    m.run(job)
except ValueError as exc:
    assert str(exc) == 'fixture stops before dispatch'
else:
    raise AssertionError('replay reached dispatch')
assert calls == 1
"""
    command = runner.wsl_command(tmp_path, runner.WSL_PYTHON, '-B', '-c', program, runner.wsl_path(HERE))
    subprocess.run(command,check=True,timeout=20,creationflags=subprocess.CREATE_NO_WINDOW)


def test_expired_replay_recovery_uses_bound_attempt_and_verified_child(tmp_path):
    program = """
from contextlib import ExitStack
import fcntl, os, signal, subprocess, sys
from pathlib import Path
from threading import Thread
from time import time
sys.path.insert(0,sys.argv[1])
import managed_replay as m
job = Path.cwd()
work = job/m.WORK
work.mkdir()
request = work/'request.json'
m.save_json(request,dict(fixture=True))
token = m.digest(request)
attempt = '1'*32
with ExitStack() as stack:
    leases = [stack.enter_context((work/name).open('ab')) for name in ('worker.lock', attempt+'.lock')]
    for lease in leases:
        fcntl.flock(lease,fcntl.LOCK_EX)
    child = subprocess.Popen(['/bin/sleep','20'],start_new_session=True,
                             pass_fds=tuple(lease.fileno() for lease in leases))
reaper = Thread(target=child.wait)
reaper.start()
try:
    state = dict(attempt=attempt,request_sha256=token,deadline=time()-1,
                 supervisor=m.process_identity(os.getpid()),child=m.process_identity(child.pid))
    pointer = work/'active.json'
    m.save_json(pointer,state)
    assert not m.recover_only(job,token,attempt)
    state['supervisor']['start'] = 'old-start'
    m.save_json(pointer,state)
    assert not m.recover_only(job,'a'*64,attempt)
    assert child.poll() is None
    assert m.recover_only(job,token,attempt)
    assert child.wait(timeout=1) == -signal.SIGTERM
finally:
    if child.poll() is None:
        child.kill()
    reaper.join(timeout=3)
"""
    command = runner.wsl_command(tmp_path, runner.WSL_PYTHON, '-B', '-c', program, runner.wsl_path(HERE))
    result = subprocess.run(command,timeout=20,capture_output=True,encoding='utf-8',
                            creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.returncode == 0, (result.stdout,result.stderr)


def test_retest_tracking_follows_only_committed_successors(tmp_path):
    base = tmp_path/A
    (base/OLD).mkdir(parents=True)
    (base/NEW).mkdir()
    handoff.save_json(base/NEW/'retest_receipt.json',dict(previous_directory=str(base/OLD)))
    assert obs.active_detail(tmp_path,row(retest=OLD),snapshot(tmp_path),0)['retest'] == OLD
    handoff.save_json(base/OLD/'next-retest-committed.json',dict(retest=NEW))
    assert obs.active_detail(tmp_path,row(retest=OLD),snapshot(tmp_path),0)['retest'] == NEW


@pytest.mark.parametrize('case', ['valid','one_item','phase_validate','historical','bad_hash','no_stdout','live','failed'])
def test_completed_uncommitted_requires_current_attempt_and_full_validation(tmp_path, monkeypatch, case):
    tmp_path = tmp_path.with_name('c'+tmp_path.name[-1])
    job = tmp_path/A
    pending = '5'*20
    output = job/'audits'/pending/'dual-audit'
    output.mkdir(parents=True)
    phase, who = 'health', 'codex'
    lock = output/'.health-codex.wsl.lock'
    lock.touch()
    data = dict(items=[dict(id=i, observation='fixture',evidence='fixture')
                     for i in range(1,2 if case == 'one_item' else 17)],
                assessments=[dict(check=name,status='met',basis='fixture') for name in pilot.PROFILE['metrics']],
                summary='fixture')
    if case == 'phase_validate':
        data['assessments'][0]['status'] = 'unknown'

    def emit(provider, stage, attempt, wire, stdout, stderr):
        if case != 'no_stdout':
            events = [dict(type='thread.started',thread_id='fixture'),
                      dict(type='item.completed',item=dict(type='agent_message',text=json.dumps(data))),
                      dict(type='turn.completed')]
            stdout.write('\n'.join(map(json.dumps,events)).encode())
        return 0

    if case != 'live':
        fake_worker(monkeypatch,emit)
        monkeypatch.setattr(pilot,'commit_attempt',lambda *args: None)
        validate = partial(pilot.validate_observed_output,'health',
                           dict(strategy='fixture',version='v1',metrics=dict(net_cagr=.15,full_mdd=.1),
                                reference='fixture'))
        if case in ('one_item','phase_validate','no_stdout'):
            with pytest.raises(pilot.Retryable):
                pilot.dispatch(output,phase,who,'fixture',pilot.HEALTH,{},validate=validate)
            # Fault-inject loss before the controller could write its failure marker.
            next(output.glob('health-codex-*/*/failure.json')).unlink()
        else:
            pilot.dispatch(output,phase,who,'fixture',pilot.HEALTH,{},validate=validate)
    if case == 'bad_hash':
        next(output.glob('health-codex-*/*/stderr.txt')).write_bytes(b'edited')
    elif case == 'historical':
        pointer = output/'.health-codex.wsl.request.json'
        handoff.save_json(pointer,handoff.read_json(pointer) | {'request_sha256':B})
    elif case == 'failed':
        failure = next(output.glob('health-codex-*/*/stdout.txt')).with_name('failure.json')
        handoff.save_json(failure, {})
    candidate = row(pending_audit=pending)
    if case == 'live':
        with locked(lock):
            detail = obs.active_detail(tmp_path,candidate,snapshot(tmp_path),time.time(),validate=True)
    else:
        detail = obs.active_detail(tmp_path,candidate,snapshot(tmp_path),time.time(),validate=True)
    assert (detail['observed_state'] == 'completed_uncommitted') == (case == 'valid')


def test_posix_reader_allows_research_dispatch_replacement_on_ntfs(tmp_path):
    program = """
import errno, fcntl, json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import research_turn as turn
from formal_wsl_probe import probe
job = Path.cwd()/('a'*64)
job.mkdir()
dispatch = turn.paths(job,'research_plan')[3]
turn.save_json(dispatch,dict(status='running',last_progress=1))
with (job/'.research_turn.lock').open('ab') as lease, dispatch.open('rb') as reader:
    fcntl.flock(lease,fcntl.LOCK_EX)
    for stamp in range(2,12):
        turn.save_json(dispatch,dict(status='running',last_progress=stamp),durable=True)
        snapshot = probe(job.parent,['a'*64],True)
        assert snapshot['a'*64]['.']['leases'][0]['last_progress_at'] == stamp
    try:
        assert json.load(reader)['last_progress'] == 1
    except OSError as exc:
        assert exc.errno == errno.ENODATA
"""
    command = runner.wsl_command(tmp_path, runner.WSL_PYTHON, '-B', '-c', program, runner.wsl_path(HERE))
    result = subprocess.run(command,timeout=20,capture_output=True,encoding='utf-8',
                            creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.returncode == 0, (result.stdout,result.stderr)


@pytest.mark.parametrize('winerror', [5,32])
def test_save_json_retries_transient_windows_replace(tmp_path, monkeypatch, winerror):
    attempts, delays = [], []
    original = Path.replace

    def replace(self, target):
        attempts.append(target)
        if len(attempts) < 5:
            exc = PermissionError('fixture')
            exc.winerror = winerror
            raise exc
        return original(self,target)

    monkeypatch.setattr(Path,'replace',replace)
    monkeypatch.setattr(handoff,'sleep',delays.append)
    handoff.save_json(tmp_path/'state.json',dict(success=True),durable=winerror==32)
    assert len(attempts) == 5 and delays == [.01,.02,.04,.08]


@pytest.mark.parametrize('outcome', ['success','false','exception','stop'])
def test_heartbeat_revocation_cancels_blocked_probe_and_joins(tmp_path, monkeypatch, outcome):
    entered, cancelled = Event(), Event()
    threads = []
    original_thread = obs.Thread
    writer = obs.HeartbeatWriter()
    state = tmp_path/'formal-local-state.json'
    handoff.save_json(state,dict(heartbeat_at=0))

    def thread(*args, **kwargs):
        task = original_thread(*args, **kwargs)
        threads.append(task)
        return task

    def lagged(jobs, sources, transport, stopped, *, details):
        entered.set()
        assert cancelled.wait(5)
        assert stopped() and writer.generation == 2
        return {'stale':True}

    def cancel(self):
        cancelled.set()

    def process():
        assert entered.wait(3)
        if outcome == 'exception':
            raise ValueError('fixture')
        if outcome == 'stop':
            (tmp_path/'STOP').touch()
        handoff.save_json(state,dict(heartbeat_at=100))
        return outcome != 'false'

    monkeypatch.setattr(obs,'Thread',thread)
    monkeypatch.setattr(obs,'HEARTBEAT_INTERVAL_SEC',.01)
    monkeypatch.setattr(obs,'probe',lagged)
    monkeypatch.setattr(obs.ShortProcess,'cancel',cancel)
    started = time.monotonic()
    invoke = partial(writer.process,tmp_path,state,row(),{},process)
    if outcome == 'exception':
        with pytest.raises(ValueError,match='fixture'):
            invoke()
    else:
        assert invoke() is (outcome != 'false')
    assert time.monotonic()-started < 5
    assert len(threads) == 1 and not threads[0].is_alive()
    assert handoff.read_json(state)['heartbeat_at'] == (0 if outcome == 'exception' else 100)


@pytest.mark.parametrize('operation', ['probe','publication'])
def test_heartbeat_kills_inflight_process_before_next_writer(tmp_path, monkeypatch, operation):
    entered = tmp_path/'entered'
    state = tmp_path/'formal-local-state.json'
    runs = []
    program = """
from pathlib import Path
import sys, time
Path(sys.argv[1]).touch()
time.sleep(8)
Path(sys.argv[2]).write_text('stale')
"""
    original = obs.ShortProcess.run
    stalled = [sys.executable, '-B', '-c', program, str(entered), str(state)]

    def transport(transport, command, payload, stopped, *, capture=False):
        runs.append(transport)
        return original(transport, stalled, payload, stopped, capture=capture)

    def probe(jobs, sources, transport, stopped, *, details):
        return transport.run(stalled,{},stopped,capture=True) if operation == 'probe' else {}

    def process():
        until = time.monotonic()+3
        while not entered.exists() and time.monotonic() < until:
            time.sleep(.01)
        assert entered.exists() and runs[0].process is not None
        children.append(runs[0].process)

    children = []
    monkeypatch.setattr(obs,'HEARTBEAT_INTERVAL_SEC',.01)
    monkeypatch.setattr(obs,'probe',probe)
    monkeypatch.setattr(obs.ShortProcess,'run',transport)
    before = time.monotonic()
    obs.HeartbeatWriter().process(tmp_path,state,row(),{},process)
    assert time.monotonic()-before < 5 and children[0].poll() is not None
    handoff.save_json(state,dict(heartbeat_at=100))
    assert handoff.read_json(state)['heartbeat_at'] == 100


def test_heartbeat_refreshes_twice_during_35_second_call_and_uses_1200_second_threshold(tmp_path):
    job = tmp_path/A
    job.mkdir()
    state = tmp_path/'formal-local-state.json'
    now = time.time()
    handoff.save_json(state,dict(heartbeat_at=now))
    handoff.save_json(job/'research_plan_dispatch.json',
                      dict(status='running',started_at=now,last_progress=now,deadline=now+3600))
    (job/'research.jsonl').write_bytes(b'fixture')
    seen = set()

    def process():
        until = time.monotonic()+35
        while time.monotonic() < until:
            saved = handoff.read_json(state)
            if saved['heartbeat_at'] > now:
                assert saved['active_detail']['observed_state'] == 'running'
                seen.add(saved['heartbeat_at'])
            time.sleep(.2)

    with locked(job/'.research_turn.lock'):
        captured = snapshot(tmp_path)
        assert obs.active_detail(tmp_path,row(),captured,now+1200)['observed_state'] == 'running'
        assert obs.active_detail(tmp_path,row(),captured,now+1201)['observed_state'] == 'stalled'
        obs.HeartbeatWriter().process(tmp_path,state,row(),{},process)
    assert len(seen) >= 2

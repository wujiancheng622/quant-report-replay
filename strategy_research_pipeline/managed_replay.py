"""Run one sealed, offline Python replay in an unpublished copy of its inputs."""

import argparse
from contextlib import ExitStack
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
from time import time
from uuid import uuid4

import pandas as pd

from account_checks import AccountMismatch
from design_v4 import enforce_guards
from local_model_worker import finite_deadline, reclaim, try_lock, verified
from research_turn import process_identity
from v1_handoff import (
    check_replay_seal, check_research_freeze, digest, expected_sessions, inside, ledger_rows,
    read_json, save_json,
)


POLICY = 'pipeline-python-v1'
WORK = '.managed-replay'
BOOK = 'managed_replay_book'
RECEIPT = 'replay_execution.json'
BUSY = 75
ACCOUNT_MISMATCH = 76
TIMEOUT_SECONDS = 14_400
SAMPLE_FILES = ('replay_sample_plan.json','replay_sample_freeze.json','replay_sample_result.json')
EVIDENCE_FIELDS = ('signal_timing','execution_and_cost','ledger_reconciliation')


def request_for(job, source_id):
    protocol = check_research_freeze(job,source_id)
    sealed = check_replay_seal(job,protocol)
    manifest = read_json(inside(job,'replay_inputs.json'))
    if manifest.get('execution')!=POLICY:
        raise ValueError('已锁定的回放清单未声明程序可直接运行')
    plan = protocol['v1_preflight']
    freeze = read_json(inside(job,'freeze_receipt.json'))
    metadata = ['protocol.json','freeze_receipt.json','source.pdf','replay_inputs.json','replay_seal.json']
    if 'source_text_sha256' in freeze:
        metadata.append('source.txt')
    if plan.get('calendar_path'):
        metadata.append(plan['calendar_path'])
    if 'sample_check_sha256' in sealed:
        metadata.extend(SAMPLE_FILES)
    metadata.extend(freeze.get('proxy_files',{}))
    files = dict(sealed['files'])
    for name in metadata:
        path = inside(job,name)
        files[path.relative_to(job.resolve()).as_posix()] = digest(path)
    return dict(policy=POLICY,source_id=source_id,argv=['-B',manifest['entrypoint']],
                ledger=plan['ledger_path'],files=files)


def arm(job, source_id):
    request = request_for(job,source_id)
    work = job/WORK
    work.mkdir(exist_ok=True)
    path = work/'request.json'
    if path.is_file():
        if read_json(path)!=request:
            raise ValueError('程序回放请求与先前封存不一致')
    else:
        if (job/request['ledger']).exists() or (job/BOOK).exists():
            raise ValueError('主账本已经存在，不能重新派发程序回放')
        save_json(path,request)
    return request


def validate_ledger(book, request):
    plan = read_json(inside(book,'protocol.json'))['v1_preflight']
    ledger = inside(book,request['ledger'])
    frame,dates = ledger_rows(ledger,plan)
    calendar = expected_sessions(book,plan)
    if (dates[0]!=pd.Timestamp(plan['planned_start']) or dates[-1]!=pd.Timestamp(plan['planned_end'])
            or calendar is not None and not dates.equals(calendar)):
        raise ValueError('程序回放未生成冻结区间的完整逐日账本')
    equity = pd.to_numeric(frame[plan['equity_column']],errors='raise')
    if not equity.map(math.isfinite).all() or not (equity>0).all():
        raise ValueError('程序回放账本包含无效权益')
    return ledger,dates


def bind_evidence(book, ledger_sha):
    template = book/'submission_evidence_draft.json'
    if not template.is_file() or (book/'submission_evidence.json').is_file():
        return None
    try:
        data = read_json(template)
        readiness = data['v1_readiness']
        if ('ledger_sha256' in readiness or not isinstance(readiness.get('blockers'),list)
                or not isinstance(readiness.get('observations'),list)):
            raise ValueError('送检底稿的 v1_readiness 格式有误')
        for field in EVIDENCE_FIELDS:
            if not isinstance(data[field],list):
                raise ValueError(f'送检底稿的 {field} 须为文件路径数组')
            for name in data[field]:
                inside(book,name)
        readiness['ledger_sha256'] = ledger_sha
        save_json(book/'submission_evidence.json',data)
    except (OSError,ValueError,KeyError,TypeError,AttributeError) as exc:
        # Keep the completed book. V1 already has a policy for missing evidence.
        return str(exc)
    return None


def completed(book, request, token):
    receipt = read_json(inside(book,RECEIPT))
    if (receipt.get('status')!='completed' or receipt.get('request_sha256')!=token
            or receipt.get('ledger_sha256')!=digest(inside(book,request['ledger']))
            or request_for(book,request['source_id'])!=request):
        raise ValueError('程序回放输出或封存输入与完成回执不符')
    return receipt


def published(job):
    path = inside(job, f'{WORK}/request.json')
    book = job/BOOK
    receipt = completed(book,read_json(path),digest(path))
    enforce_guards(job,book,read_json(inside(job,'protocol.json')))
    return receipt


def replay_failure(job):
    work = job/WORK
    failure = read_json(inside(work,'failure.json'))
    if failure.get('request_sha256')!=digest(inside(work,'request.json')):
        raise ValueError('程序回放失败回执与本次请求不一致')
    if failure.get('status')=='account_mismatch':
        raise AccountMismatch(failure['reason'])
    return failure


def validate_publication(job, book, token, attempt, logfile):
    try:
        enforce_guards(job,book,read_json(inside(job,'protocol.json')))
    except AccountMismatch as exc:
        save_json(job/WORK/'failure.json',dict(status='account_mismatch',request_sha256=token,
                  attempt=attempt,log=logfile.relative_to(job).as_posix(),reason=str(exc)),durable=True)
        raise


def replay(book, request, log, leases, timeout, pointer, state):
    # Use the WSL interpreter that ran the small sample. Give the new interpreter
    # the job's frozen files and a small runtime environment without data API keys.
    allowed = ('HOME','LANG','LC_ALL','PATH','SYSTEMROOT','TMP','TEMP','TMPDIR')
    env = {name:os.environ[name] for name in allowed if name in os.environ}
    with log.open('wb') as output:
        with subprocess.Popen([sys.executable,*request['argv']],cwd=book,stdin=subprocess.DEVNULL,
                              stdout=output,stderr=subprocess.STDOUT,start_new_session=True,env=env,
                              pass_fds=tuple(lease.fileno() for lease in leases)) as process:
            try:
                started = time()
                save_json(pointer,dict(state,child=process_identity(process.pid),started_at=started,
                                       deadline=started+timeout),durable=True)
                returncode = process.wait(timeout=timeout)
            except (OSError, subprocess.TimeoutExpired) as exc:
                try:
                    os.killpg(process.pid,signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
                if isinstance(exc, subprocess.TimeoutExpired):
                    raise ValueError(f'程序回放超过 {timeout} 秒，已结束该次运行') from None
                raise
    if returncode:
        raise ValueError(f'程序回放退出码 {returncode}')


def recover_only(job, token, attempt):
    work = job/WORK
    try:
        with (work/'worker.lock').open('rb') as lease:
            if try_lock(lease):
                return True
            with (work/f'{attempt}.lock').open('rb') as attempt_lease:
                if try_lock(attempt_lease):
                    return False
            state = read_json(work/'active.json')
            deadline = state['deadline']
            if (state['attempt'] != attempt or state['request_sha256'] != token
                    or digest(work/'request.json') != token or not finite_deadline(deadline)
                    or time() < deadline or not state.get('supervisor') or verified(state['supervisor'])
                    or not verified(state['child']) or (job/BOOK/RECEIPT).exists()
                    or (work/attempt/RECEIPT).exists()):
                return False
            failure = work/'failure.json'
            if failure.is_file() and read_json(failure).get('request_sha256') == token:
                return False
            return reclaim(lease,state['child'])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def run(job, timeout=TIMEOUT_SECONDS):
    import fcntl

    work = job/WORK
    with ExitStack() as stack:
        lease = stack.enter_context((work/'worker.lock').open('ab'))
        try:
            fcntl.flock(lease,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return BUSY
        path = inside(job,f'{WORK}/request.json')
        request,token = read_json(path),digest(path)
        if (job/BOOK).exists():
            published(job)
            return 0
        failure = work/'failure.json'
        if failure.is_file() and read_json(failure).get('request_sha256')==token:
            replay_failure(job)
            if request!=request_for(job,request['source_id']):
                raise ValueError('调度后的原文、冻结协议或回放输入发生变化')
            return 0
        pointer = work/'active.json'
        if pointer.is_file():
            previous = read_json(pointer)
            name = previous.get('attempt','')
            if not re.fullmatch(r'[0-9a-f]{32}',name):
                raise ValueError('回放接续记录无效')
            ready = work/name
            if previous.get('request_sha256')==token and (ready/RECEIPT).is_file():
                validate_publication(job,ready,token,name,work/f'{name}.log')
                if request!=request_for(job,request['source_id']):
                    raise ValueError('调度后的原文、冻结协议或回放输入发生变化')
                completed(ready,request,token)
                ready.rename(job/BOOK)
                return 0
        attempt = uuid4().hex
        book = work/attempt
        book.mkdir()
        attempt_lease = stack.enter_context((work/f'{attempt}.lock').open('ab'))
        fcntl.flock(attempt_lease,fcntl.LOCK_EX | fcntl.LOCK_NB)
        started = time()
        state = dict(attempt=attempt,request_sha256=token,started_at=started,deadline=started+timeout,
                     supervisor=process_identity(os.getpid()))
        save_json(pointer,state)
        if request!=request_for(job,request['source_id']):
            raise ValueError('调度后的原文、冻结协议或回放输入发生变化')
        logfile = work/f'{attempt}.log'
        try:
            for name in request['files']:
                target = book/name
                target.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(inside(job,name),target)
            if request_for(book,request['source_id'])!=request:
                raise ValueError('工作副本与封存输入不一致')
            replay(book,request,logfile,(lease,attempt_lease),timeout,pointer,state)
            if request_for(book,request['source_id'])!=request or request_for(job,request['source_id'])!=request:
                raise ValueError('回放期间封存输入发生变化')
            ledger,days = validate_ledger(book,request)
            ledger_sha = digest(ledger)
            evidence_error = bind_evidence(book,ledger_sha)
        except (OSError,ValueError,KeyError,TypeError,AttributeError) as exc:
            save_json(failure,dict(status='failed',request_sha256=token,attempt=attempt,
                                   log=logfile.relative_to(job).as_posix(),reason=str(exc)))
            return 0
        save_json(book/RECEIPT,dict(status='completed',request_sha256=token,attempt=attempt,
                                   interpreter=sys.executable,argv=request['argv'],
                                   ledger_sha256=ledger_sha,rows=len(days),start=str(days[0].date()),
                                   end=str(days[-1].date()),evidence_error=evidence_error,
                                   log=logfile.relative_to(job).as_posix()))
        # Readers can only discover a sealed child book after successful completion.
        validate_publication(job,book,token,attempt,logfile)
        book.rename(job/BOOK)
        return 0


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--timeout',type=int,default=TIMEOUT_SECONDS)
    parser.add_argument('--recover',nargs=2,metavar=('REQUEST','ATTEMPT'))
    args = parser.parse_args()
    if args.recover is not None:
        token, attempt = args.recover
        if not re.fullmatch(r'[0-9a-f]{64}',token) or not re.fullmatch(r'[0-9a-f]{32}',attempt):
            parser.error('回放请求或尝试编号无效')
        sys.exit(0 if recover_only(Path.cwd(),token,attempt) else BUSY)
    if args.timeout<1:
        parser.error('回放时限必须为正秒数')
    try:
        sys.exit(run(Path.cwd(),args.timeout))
    except AccountMismatch as exc:
        print(str(exc),file=sys.stderr)
        sys.exit(ACCOUNT_MISMATCH)

"""Run and acknowledge a staged Codex turn while holding its WSL job lock."""

import argparse
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from time import monotonic, sleep, time

from v1_handoff import digest, read_json, save_json


BUSY = 75
REQUEST_CHANGED = 76
WAIT_EXPIRED = 77
TURN_SECONDS = 3600
NO_PROGRESS_SECONDS = 1200
STAGES = 'research_stages.json'
PHASE_NAME = re.compile(r'[a-z][a-z_0-9]{0,95}')
SESSION_ID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')


def events(log, offset=0):
    if log.is_file():
        with log.open('rb') as stream:
            stream.seek(offset)
            for line in stream:
                try:
                    event = json.loads(line.decode('utf-8',errors='replace').lstrip('\x00\ufeff'))
                except ValueError:
                    continue
                if isinstance(event,dict):
                    yield event


def session_id(log):
    for event in events(log):
        value = event.get('thread_id','')
        if event.get('type')=='thread.started' and isinstance(value,str) and SESSION_ID.fullmatch(value):
            return value
    return None


def paths(job, phase):
    log_name = 'research' if phase=='research_plan' else phase
    return (job/f'{log_name}.jsonl', job/f'{phase}.stderr.log',
            job/f'.{phase}.answer.json', job/f'{phase}_dispatch.json')


def cached(job, phase, request_sha):
    _,_,answer,dispatch = paths(job,phase)
    if not dispatch.is_file():
        return None
    receipt = read_json(dispatch)
    if (receipt.get('request_sha256')==request_sha and receipt.get('status')=='completed'
            and answer.is_file() and receipt.get('answer_sha256')==digest(answer)
            and receipt.get('thread_id')==session_id(job/'research.jsonl')
            and (job/'evidence.md').is_file()):
        return read_json(answer)
    return None


def finish(job, phase, receipt):
    log,_,answer,dispatch = paths(job,phase)
    if not answer.is_file() or not (job/'evidence.md').is_file():
        return False
    returned, thread, usage = None, None, None
    for event in events(log,receipt['log_offset']):
        kind = event.get('type')
        if kind=='thread.started':
            thread = event.get('thread_id')
        elif kind=='item.completed':
            item = event.get('item') or {}
            if item.get('type')=='agent_message':
                returned = item.get('text')
        elif kind=='turn.completed':
            usage = event.get('usage',{})
        elif kind=='turn.failed':
            return False
    expected = receipt['resume_id'] or session_id(job/'research.jsonl')
    if thread!=expected or not expected or usage is None or not isinstance(returned,str):
        return False
    try:
        if json.loads(returned)!=read_json(answer):
            return False
    except (ValueError,OSError):
        return False
    save_json(dispatch,dict(receipt,status='completed',thread_id=thread,usage=usage,answer_sha256=digest(answer)))
    return True


def process_identity(pid):
    try:
        fields = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8').rsplit(') ',1)[1].split()
        if fields[0]=='Z':
            return None
        return dict(pid=pid,start=fields[19],boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip())
    except (OSError, IndexError):
        return None


def signal_group(identity, sig):
    if not identity or process_identity(identity['pid'])!=identity:
        return False
    try:
        pid = identity['pid']
        if os.getpgid(pid)!=pid or os.getsid(pid)!=pid:
            return False
        os.killpg(pid,sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def finish_orphan(job, phase, request, lease):
    # A live original supervisor alone owns its child. When the supervisor
    # died, only a child with the recorded Linux boot/start identity is eligible.
    import fcntl
    _,_,_,dispatch = paths(job,phase)
    if not dispatch.is_file():
        return BUSY
    record = read_json(dispatch)
    if (record.get('request_sha256')!=request['request_sha256'] or record.get('status') not in ('running','timed_out')
            or 'deadline' not in record or time()<record['deadline']):
        return BUSY
    supervisor = record.get('supervisor')
    child = record.get('child')
    if not supervisor or process_identity(supervisor['pid'])==supervisor or not signal_group(child,signal.SIGTERM):
        return BUSY
    until = monotonic()+4
    while monotonic()<until:
        try:
            fcntl.flock(lease,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sleep(.15)
            continue
        if finish(job,phase,record):
            return 0
        save_json(dispatch,dict(record,status='timed_out'))
        return WAIT_EXPIRED
    signal_group(child,signal.SIGKILL)
    return BUSY


def recover_only(job, phase, token):
    """Revisit the original lease without launching another turn."""
    import fcntl

    try:
        with (job/'.research_turn.lock').open('rb') as lease:
            try:
                fcntl.flock(lease,fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return finish_orphan(job,phase,{'request_sha256':token},lease)
    except FileNotFoundError:
        pass
    return 0


def wait_for_turn(job, phase, request, receipt, command, advice, lease):
    log,errors,_,dispatch = paths(job,phase)
    with log.open('ab') as output, errors.open('ab') as stderr:
        # Linux keeps the job lease even if the Windows transport dies.
        child = subprocess.Popen([*command,'-'],stdin=subprocess.PIPE,text=True,encoding='utf-8',
                                 cwd=job,stdout=output,stderr=stderr,start_new_session=True,pass_fds=(lease.fileno(),))
        receipt['child'] = process_identity(child.pid)
        save_json(dispatch,receipt,durable=True)
        progress_cursor = receipt['log_offset']
        input_text = advice
        while True:
            remaining = min(receipt['deadline']-time(),
                            receipt['last_progress']+receipt['no_progress_seconds']-time())
            if remaining<=0:
                break
            try:
                child.communicate(input=input_text,timeout=min(remaining,5))
                return child.returncode
            except subprocess.TimeoutExpired:
                input_text = None
                with log.open('rb') as stream:
                    stream.seek(progress_cursor)
                    progressed = False
                    while line := stream.readline():
                        if not line.endswith(b'\n'):
                            break
                        progress_cursor = stream.tell()
                        try:
                            event = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(event,dict) and event.get('type') in ('item.completed','turn.completed'):
                            progressed = True
                    if progressed:
                        receipt['last_progress'] = time()
                        save_json(dispatch,receipt,durable=True)
        if signal_group(receipt.get('child'),signal.SIGTERM):
            try:
                child.wait(timeout=4)
            except subprocess.TimeoutExpired:
                if signal_group(receipt.get('child'),signal.SIGKILL):
                    try:
                        child.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
        if finish(job,phase,receipt):
            return 0
        # A surviving child/group keeps the original OS lock. An explicit
        # resume can observe it, but cannot acquire the job while it is alive.
        save_json(dispatch,dict(receipt,status='timed_out'))
        return None


def run(job, phase, request):
    import fcntl

    log,errors,answer,dispatch = paths(job,phase)
    with (job/'.research_turn.lock').open('ab') as lease:
        try:
            fcntl.flock(lease,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return finish_orphan(job,phase,request,lease)
        token = request['request_sha256']
        if cached(job,phase,token) is not None:
            return 0
        if dispatch.is_file():
            previous = read_json(dispatch)
            if previous.get('request_sha256')!=token or previous.get('status')=='completed':
                return REQUEST_CHANGED
            if previous.get('status') in ('running','timed_out') and finish(job,phase,previous):
                return 0
        thread = session_id(job/'research.jsonl')
        if thread is None and phase!='research_plan':
            raise ValueError('后续阶段缺少原研究会话 ID')
        started = time()
        deadline = started+request.get('timeout_seconds',TURN_SECONDS)
        if previous_deadline := (previous.get('deadline') if dispatch.is_file()
                                 and previous.get('status')=='running' else None):
            deadline = min(deadline,previous_deadline)
        receipt = dict(request_sha256=token,model=request['model'],effort=request['effort'],
                       status='running',resume_id=thread,supervisor=process_identity(os.getpid()),
                       started_at=started,deadline=deadline,last_progress=started,
                       no_progress_seconds=request.get('no_progress_seconds',NO_PROGRESS_SECONDS),
                       log_offset=log.stat().st_size if log.is_file() else 0,
                       stderr_offset=errors.stat().st_size if errors.is_file() else 0)
        if time()>=deadline:
            save_json(dispatch,dict(previous,status='timed_out'))
            return WAIT_EXPIRED
        answer.unlink(missing_ok=True)
        save_json(dispatch,receipt,durable=True)
        command = request['command']
        advice = request['instruction']
        if thread:
            command += ['resume',thread]
            advice += '\n在本候选原会话接续。以落盘资料和本回合边界为准，复用原有产物。'
        returncode = wait_for_turn(job,phase,request,receipt,command,advice,lease)
        if returncode is None:
            return WAIT_EXPIRED
        if returncode==0 and finish(job,phase,receipt):
            return 0
        save_json(dispatch,dict(receipt,status='incomplete',returncode=returncode))
        return 1


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('phase')
    parser.add_argument('--recover')
    args = parser.parse_args()
    if not PHASE_NAME.fullmatch(args.phase):
        parser.error('研究阶段名称无效')
    if args.recover is not None:
        if not re.fullmatch(r'[0-9a-f]{64}',args.recover):
            parser.error('研究请求指纹无效')
        sys.exit(recover_only(Path.cwd(),args.phase,args.recover))
    sys.exit(run(Path.cwd(),args.phase,json.load(sys.stdin)))

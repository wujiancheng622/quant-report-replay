"""Run and acknowledge a staged Codex turn while holding its WSL job lock."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

from v1_handoff import digest, read_json, save_json


BUSY = 75
REQUEST_CHANGED = 76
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


def run(job, phase, request):
    import fcntl

    log,errors,answer,dispatch = paths(job,phase)
    with (job/'.research_turn.lock').open('ab') as lease:
        try:
            fcntl.flock(lease,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return BUSY
        token = request['request_sha256']
        if cached(job,phase,token) is not None:
            return 0
        if dispatch.is_file():
            previous = read_json(dispatch)
            if previous.get('request_sha256')!=token or previous.get('status')=='completed':
                return REQUEST_CHANGED
            if previous.get('status')=='running':
                if finish(job,phase,previous):
                    return 0
        thread = session_id(job/'research.jsonl')
        if thread is None and phase!='research_plan':
            raise ValueError('后续阶段缺少原研究会话 ID')
        answer.unlink(missing_ok=True)
        receipt = dict(request_sha256=token,model=request['model'],effort=request['effort'],
                       status='running',resume_id=thread,
                       log_offset=log.stat().st_size if log.is_file() else 0,
                       stderr_offset=errors.stat().st_size if errors.is_file() else 0)
        save_json(dispatch,receipt)
        command = request['command']
        advice = request['instruction']
        if thread:
            command += ['resume',thread]
            advice += '\n在本候选原会话接续。以落盘资料和本回合边界为准，复用原有产物。'
        with log.open('ab') as output, errors.open('ab') as stderr:
            # If the supervisor dies without a WSL shutdown, the CLI still holds the lease.
            result = subprocess.run([*command,'-'],input=advice,encoding='utf-8',cwd=job,
                                    stdout=output,stderr=stderr,pass_fds=(lease.fileno(),))
        if result.returncode==0 and finish(job,phase,receipt):
            return 0
        save_json(dispatch,dict(receipt,status='incomplete',returncode=result.returncode))
        return 1


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('phase')
    args = parser.parse_args()
    if not PHASE_NAME.fullmatch(args.phase):
        parser.error('研究阶段名称无效')
    sys.exit(run(Path.cwd(),args.phase,json.load(sys.stdin)))

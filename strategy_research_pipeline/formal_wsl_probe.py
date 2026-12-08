"""Read formal-run receipts and probe existing flock leases from WSL."""

import errno
import fcntl
from hashlib import file_digest
import json
import math
from pathlib import Path
import re
import signal
import sys


PHASE = r'[a-z][a-z_0-9-]{0,95}'
LOCAL_LOCK = re.compile(rf'\.({PHASE})-(codex|gemini)\.wsl\.lock')
SHA = re.compile(r'[0-9a-f]{64}')
RETEST = re.compile(r'retest-[0-9a-f]{12}')
AUDIT = re.compile(r'[0-9a-f]{20}')
RECEIPT = 'replay_execution.json'


def read(path):
    for attempt in range(3):
        try:
            value = json.loads(path.read_text(encoding='utf-8-sig'))
            return value if isinstance(value, dict) else {}
        except (FileNotFoundError, ValueError):
            return {}
        except OSError as exc:
            # DrvFs can invalidate a handle to the replaced inode mid-read.
            if exc.errno != errno.ENODATA or attempt == 2:
                raise


def directory(path):
    return not path.is_symlink() and path.is_dir()


def busy(path):
    if path.is_symlink():
        raise ValueError('unexpected symlink at lock path')
    try:
        with path.open('rb') as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except FileNotFoundError:
        pass
    return False


def timestamp(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


def stat(path):
    try:
        return path.stat()
    except FileNotFoundError:
        return None


def lease_detail(kind, phase, provider, parent, record, log=None):
    progress = stat(log) if log is not None else None
    return dict(kind=kind, phase=phase, provider=provider, parent=parent,
                request=record.get('request_sha256'), attempt=record.get('attempt'),
                deadline=timestamp(record.get('deadline')), started_at=timestamp(record.get('started_at')),
                last_progress_at=timestamp(record.get('last_progress')) or
                (progress.st_mtime if progress else timestamp(record.get('started_at'))),
                stdout_bytes=progress.st_size if progress else 0)


def replay_detail(job, parent):
    work = job/'.managed-replay'
    if not directory(work):
        return None, False
    locked = busy(work/'worker.lock')
    if (job/'managed_replay_book'/RECEIPT).is_file():
        return lease_detail('replay','managed_replay','replay',parent,{}) | {'observed_state':'published'}, locked
    try:
        with (work/'request.json').open('rb') as stream:
            token = file_digest(stream, 'sha256').hexdigest()
    except FileNotFoundError:
        return None, locked
    pointer = read(work/'active.json')
    failure = read(work/'failure.json')
    attempt = pointer.get('attempt')
    if failure.get('request_sha256') == token:
        state = 'failed'
        pointer = failure
    elif (pointer.get('request_sha256') != token or not isinstance(attempt,str)
          or not re.fullmatch(r'[0-9a-f]{32}',attempt)):
        return None, locked
    elif (work/attempt/RECEIPT).is_file():
        state = 'pending_publication'
    elif locked:
        state = 'running' if busy(work/f'{attempt}.lock') else 'starting'
    else:
        state = 'idle'
    log = work/f'{attempt}.log' if isinstance(attempt,str) and re.fullmatch(r'[0-9a-f]{32}',attempt) else None
    return lease_detail('replay','managed_replay','replay',parent,pointer,log) | {'observed_state':state}, locked


def scan_job(base, job, *, details):
    job_name = job.relative_to(base).as_posix()
    leases, completed = [], []
    if busy(job/'.research_turn.lock'):
        turns = []
        for path in job.glob('*_dispatch.json'):
            phase = path.name.removesuffix('_dispatch.json')
            if not re.fullmatch(PHASE,phase):
                continue
            record = read(path)
            if record.get('status') in ('running','timed_out'):
                log = job/('research.jsonl' if phase == 'research_plan' else f'{phase}.jsonl')
                turns.append(lease_detail('research',phase,'codex',job_name,record,log))
        if turns:
            leases.append(max(turns, key=lambda item: item['started_at'] or 0))
        else:
            leases.append(lease_detail('research',None,'codex',job_name,{}))
    replay, replay_locked = replay_detail(job, job_name)
    if replay_locked:
        leases.append(replay or (lease_detail('replay','managed_replay','replay',job_name,{})
                                 | {'observed_state':'starting'}))

    parents = [job, job/'dual-design', job/'dual-audit']
    if directory(job/'audits'):
        parents.extend(path/'dual-audit' for path in (job/'audits').iterdir()
                       if AUDIT.fullmatch(path.name) and directory(path))
    for parent in parents:
        if not directory(parent):
            continue
        parent_name = parent.relative_to(base).as_posix()
        for path in parent.glob('.*.wsl.lock'):
            match = LOCAL_LOCK.fullmatch(path.name)
            if match is None:
                continue
            phase, provider = match.groups()
            prefix = path.name.removesuffix('.lock')
            if not busy(path):
                if details:
                    pointer = read(parent/f'{prefix}.request.json')
                    if pointer and not (parent/f"{phase}-{provider}-{str(pointer.get('request_sha256'))[:20]}"/'receipt.json').is_file():
                        completed.append(dict(kind='local', phase=phase, provider=provider,
                                              parent=parent_name, pointer=pointer))
                continue
            record = read(parent/f'{prefix}.running.json')
            name = record.get('attempt')
            log = None
            if isinstance(name,str) and re.fullmatch(r'[0-9a-f]{16}', name):
                matches = list(parent.glob(f'{phase}-{provider}-*/{name}/dispatch.json'))
                if len(matches) == 1:
                    dispatch = read(matches[0])
                    record['request_sha256'] = dispatch.get('request_sha256')
                    log = matches[0].with_name('stdout.txt')
            leases.append(lease_detail('local',phase,provider,parent_name,record,log))
    latest = read(job/'latest_audit.json').get('id') if details else None
    successor = read(job/'next-retest-committed.json').get('retest') if details else None
    return dict(leases=leases, replay=replay, completed=completed, latest_audit=latest, successor=successor)


def probe(jobs, sources, details=False):
    result = {}
    for sha in sources:
        if not SHA.fullmatch(sha):
            raise ValueError('invalid candidate identity')
        base = jobs/sha
        if directory(base):
            runs = [base, *(path for path in base.glob('retest-*')
                            if RETEST.fullmatch(path.name) and directory(path))]
            result[sha] = {job.relative_to(base).as_posix():scan_job(base,job,details=details) for job in runs}
    return result


if __name__ == '__main__':
    signal.alarm(2)
    print(json.dumps(probe(Path(sys.argv[1]), json.load(sys.stdin), '--details' in sys.argv[2:])))

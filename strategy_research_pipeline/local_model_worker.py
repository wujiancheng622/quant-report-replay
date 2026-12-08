"""Hold the Linux phase lease while Windows checks output and a local CLI runs."""

from contextlib import suppress
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
from time import monotonic, sleep, time

from research_turn import process_identity, signal_group
from v1_handoff import digest, read_json, save_json


STARTUP_GRACE_SECONDS = 5


def finite_deadline(value):
    return type(value) in (int, float) and math.isfinite(value)


def verified(identity):
    return (isinstance(identity, dict) and type(identity.get('pid')) is int
            and identity['pid'] > 0 and process_identity(identity['pid']) == identity)


def try_lock(lease):
    import fcntl

    try:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def group_exists(pid):
    try:
        os.killpg(pid, 0)
        return True
    except ProcessLookupError:
        return False


def reclaim(lease, child):
    if not signal_group(child, signal.SIGTERM):
        return False
    for wait, sig in ((3, getattr(signal, 'SIGKILL', signal.SIGTERM)), (3, None)):
        until = monotonic() + wait
        while monotonic() < until:
            if not group_exists(child['pid']) and try_lock(lease):
                return True
            sleep(.1)
        if sig is not None:
            signal_group(child, sig)
    return False


def contention(lease, state_path, observation):
    try:
        state = read_json(state_path)
        supervisor, child = state['supervisor'], state['child']
        deadline = state['deadline']
        if finite_deadline(deadline):
            live_supervisor, live_child = verified(supervisor), verified(child)
            if (state['status'] in ('checking', 'running') and live_supervisor
                    or state['status'] == 'running' and live_child):
                if time() < deadline:
                    return dict(status='busy', deadline=deadline)
                if live_child and not live_supervisor and reclaim(lease, child):
                    return None
                return dict(status='hold', reason='原 WSL 进程组超过期限，未能确认退出并重新获锁')
    except (OSError, ValueError, TypeError, KeyError):
        pass
    # The OS lock precedes publication. Remember the first observation across retries.
    try:
        observation.touch(exist_ok=False)
    except FileExistsError:
        pass
    try:
        deadline = observation.stat().st_mtime + STARTUP_GRACE_SECONDS
    except FileNotFoundError:
        deadline = time() + STARTUP_GRACE_SECONDS
    if time() < deadline:
        return dict(status='busy', deadline=deadline)
    return dict(status='hold', reason='WSL 锁持续被占，启动窗口后仍无法核验持锁进程身份')


def report(**status):
    print(json.dumps(status, ensure_ascii=True), flush=True)


def launch(attempt, command, lease, state_path, state):
    stdout, stderr = attempt/'stdout.txt', attempt/'stderr.txt'
    with (attempt/'wire.bin').open('rb') as wire, stdout.open('wb') as output, stderr.open('wb') as errors:
        try:
            child = subprocess.Popen(command, cwd=attempt, stdin=wire, stdout=output, stderr=errors,
                                     start_new_session=True, pass_fds=(lease.fileno(),))
        except OSError as exc:
            report(status='launch_error', reason=str(exc))
            return
        started = time()
        state.update(status='running', child=process_identity(child.pid), attempt=attempt.name,
                     deadline=started + state['timeout'], started_at=started, last_progress=started)
        save_json(state_path, state, durable=True)
        metrics = attempt.parent/'dispatch_metrics.json'
        counts = read_json(metrics) if metrics.is_file() else {'attempt_count': 0, 'starts': []}
        counts['starts'].append(dict(attempt=attempt.name, pid=child.pid, started_at=started))
        counts['attempt_count'] += 1
        save_json(metrics, counts, durable=True)
        try:
            sizes = (0, 0)
            while True:
                remaining = max(0, state['deadline'] - time())
                try:
                    exit_code = child.wait(timeout=min(5, remaining))
                    break
                except subprocess.TimeoutExpired:
                    if time() >= state['deadline']:
                        raise
                    current = (stdout.stat().st_size, stderr.stat().st_size)
                    if current != sizes:
                        sizes = current
                        state['last_progress'] = time()
                        save_json(state_path, state, durable=True)
        except subprocess.TimeoutExpired:
            identity = state['child']
            signal_group(identity, signal.SIGTERM)
            try:
                child.wait(timeout=4)
            except subprocess.TimeoutExpired:
                signal_group(identity, signal.SIGKILL)
                try:
                    child.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    report(status='hold', reason='本次 WSL 进程组超过期限且仍未退出')
                    return
            exit_code = 124
    save_json(attempt/'exit_meta.json', dict(exit_code=exit_code, stdout_sha256=digest(stdout),
              stderr_sha256=digest(stderr), finished_at=time()), durable=True)
    report(status='finished', exit_code=exit_code)


def run(parent, phase, provider, timeout):
    prefix = parent/f'.{phase}-{provider}.wsl'
    path = prefix.with_suffix('.wsl.running.json')
    observation = prefix.with_suffix('.wsl.startup')
    with prefix.with_suffix('.wsl.lock').open('ab') as lease:
        if not try_lock(lease):
            status = contention(lease, path, observation)
            if status is not None:
                report(**status)
                return
        now = time()
        state = dict(status='checking', supervisor=process_identity(os.getpid()), child=None,
                     attempt=None, deadline=now + timeout, started_at=now, last_progress=now, timeout=timeout)
        save_json(path, state, durable=True)
        observation.unlink(missing_ok=True)
        try:
            report(status='ready')
            if line := sys.stdin.readline():
                request = json.loads(line)
                launch(Path(request['attempt']), request['command'], lease, path, state)
        finally:
            # Retain a live child's identity if the supervisor cannot reap it.
            if not verified(state['child']):
                with suppress(OSError):
                    path.unlink(missing_ok=True)
                    observation.unlink(missing_ok=True)


def recover_only(parent, phase, provider, attempt, token):
    """Recover the original worker lease without arming a new request."""
    prefix = parent/f'.{phase}-{provider}.wsl'
    try:
        with prefix.with_suffix('.wsl.lock').open('rb') as lease:
            if try_lock(lease):
                return True
            state = read_json(prefix.with_suffix('.wsl.running.json'))
            deadline = state['deadline']
            if (state['status'] != 'running' or state['attempt'] != attempt
                    or not finite_deadline(deadline) or time() < deadline
                    or not verified(state['child']) or verified(state['supervisor'])):
                return False
            record = read_json(parent/f'{phase}-{provider}-{token[:20]}'/attempt/'dispatch.json')
            return record.get('request_sha256') == token and reclaim(lease, state['child'])
    except (OSError, ValueError, KeyError, TypeError):
        return False


if __name__ == '__main__':
    if sys.argv[1] == '--recover':
        _, parent, phase, provider, attempt, token = sys.argv[1:]
        sys.exit(0 if recover_only(Path(parent), phase, provider, attempt, token) else 75)
    else:
        parent, phase, provider, timeout = sys.argv[1:]
        run(Path(parent), phase, provider, int(timeout))

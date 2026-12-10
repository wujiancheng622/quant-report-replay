"""Linux-side lifecycle for a single, uniquely tagged WSL worker."""

import argparse
import ctypes
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
from time import monotonic, sleep


def _identity(pid):
    try:
        stat = (Path('/proc') / str(pid) / 'stat').read_text().rsplit(')', 1)[1].split()
        return stat[0], int(stat[1]), stat[19]
    except (OSError, ValueError, IndexError):
        return None


def _worker_processes(owner, tag):
    processes = {}
    tagged = set()
    token = ('QUANT_WSL_RUN_TAG=' + tag).encode()
    for directory in Path('/proc').iterdir():
        if not directory.name.isdecimal():
            continue
        pid = int(directory.name)
        if pid in (owner, os.getpid()):
            continue
        info = _identity(pid)
        if not info or info[0] == 'Z':
            continue
        processes[pid] = info
        try:
            if token in (directory / 'environ').read_bytes().split(b'\0'):
                tagged.add(pid)
        except OSError:
            continue
    # Follow both normal descendants and children adopted by the Linux subreaper.
    descendants = {owner}
    while True:
        children = {pid for pid, info in processes.items() if info[1] in descendants} - descendants
        if not children:
            break
        descendants.update(children)
    return {pid: processes[pid][2] for pid in tagged | (descendants - {owner})}


def _cleanup(owner, worker, worker_identity, tag, scope):
    if scope:
        try:
            subprocess.run(['systemctl', '--user', 'kill', '--signal=KILL', scope],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass
    members = _worker_processes(owner, tag)
    current = _identity(worker)
    if current is None or current[2] == worker_identity:
        try:
            os.killpg(worker, signal.SIGKILL)
        except ProcessLookupError:
            pass
    for pid, start in members.items():
        info = _identity(pid)
        if info and info[2] == start:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def _watch(args):
    owner, worker, owner_start, worker_start, scope = args.command
    owner, worker = int(owner), int(worker)
    last_update = monotonic()
    last_mtime = args.heartbeat.stat().st_mtime_ns
    deadline = last_update + args.timeout + 15 if args.timeout else None
    while True:
        info = _identity(owner)
        if not info or info[0] == 'Z' or info[2] != owner_start:
            break
        try:
            mtime = args.heartbeat.stat().st_mtime_ns
        except FileNotFoundError:
            break
        now = monotonic()
        if mtime != last_mtime:
            last_update, last_mtime = now, mtime
        if now - last_update >= 20 or (deadline is not None and now >= deadline):
            break
        sleep(0.25)
    _cleanup(owner, worker, worker_start, args.tag, scope)
    args.heartbeat.unlink(missing_ok=True)


def _systemd_scope(tag):
    if not shutil.which('systemd-run'):
        return ''
    try:
        result = subprocess.run(['systemd-run', '--user', '--scope', '--quiet', '--', '/bin/true'],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return ''
    return f'{tag}.scope' if result.returncode == 0 else ''


def _run(args):
    # Keep detached descendants attributable even if they clear the environment.
    if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), 'PR_SET_CHILD_SUBREAPER')
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    scope = _systemd_scope(args.tag) if args.mode == 'run' else ''
    command = args.command
    if args.timeout:
        command = ['timeout', '--foreground', '-k', '10s', f'{args.timeout}s', *command]
    if scope:
        command = ['systemd-run', '--user', '--scope', '--quiet', '--unit', scope, '--', *command]
    args.heartbeat.touch(exist_ok=False)
    owner = os.getpid()
    worker = None
    watchdog = None
    worker_start = ''
    try:
        worker = subprocess.Popen(command, cwd=args.work, stdin=sys.stdin, start_new_session=True)
        identity = _identity(worker.pid)
        if identity is None:
            return worker.wait()
        worker_start = identity[2]
        watchdog = subprocess.Popen(
            [sys.executable, __file__, 'watch', args.tag, str(args.timeout),
             str(owner), str(worker.pid), _identity(owner)[2], worker_start, scope],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        code = worker.wait()
        return code if code >= 0 else 128 - code
    finally:
        if watchdog and watchdog.poll() is None:
            watchdog.kill()
            watchdog.wait()
        if worker:
            _cleanup(owner, worker.pid, worker_start, args.tag, scope)
            worker.wait()
        args.heartbeat.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=('run', 'run-session', 'watch'))
    parser.add_argument('tag')
    parser.add_argument('timeout', type=int)
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not re.fullmatch(r'qwl_[0-9a-f]{32}', args.tag):
        parser.error('invalid worker tag')
    args.heartbeat = Path('/tmp') / f'qwl_hb_{args.tag}'
    if args.mode == 'watch':
        _watch(args)
        return 0
    args.work, *args.command = args.command
    return _run(args)


if __name__ == '__main__':
    sys.exit(main())

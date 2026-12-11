"""Linux-side lifecycle for a single, uniquely tagged WSL worker."""

import argparse
import ctypes
import json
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
    deadline = monotonic() + 5
    while True:
        members = _worker_processes(owner, tag)
        current = _identity(worker) if worker else None
        if current and current[2] == worker_identity and current[0] != 'Z':
            try:
                os.killpg(worker, signal.SIGKILL)
            except ProcessLookupError:
                pass
        elif not members:
            return True
        for pid, start in members.items():
            info = _identity(pid)
            if info and info[2] == start:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if monotonic() >= deadline:
            return False
        sleep(0.05)


def _cancel(args):
    import fcntl

    # Fence a transport that may have been interrupted before the worker launch.
    args.cancelled.touch(exist_ok=True)
    try:
        heartbeat = args.heartbeat.open()
    except FileNotFoundError:
        return _cleanup(None, None, None, args.tag, f'{args.tag}.scope')
    with heartbeat:
        fcntl.flock(heartbeat, fcntl.LOCK_SH)
        try:
            record = json.load(heartbeat)
        except ValueError:
            return False
    owner = record.get('owner')
    identity = _identity(owner) if owner else None
    if not identity or identity[2] != record.get('owner_start'):
        owner = None
    return _cleanup(owner, record.get('worker'), record.get('worker_start'), args.tag, record.get('scope'))


def _isolate(args):
    work, backend, home, executable, *argv = args.command
    runtime_by_backend = {
        'codex_cli': ('.codex/auth.json',),
        'opencode_cli': ('.local/share/opencode/auth.json',),
        'agy_cli': ('.gemini/antigravity-cli/antigravity-oauth-token', '.gemini/antigravity-cli/bin/agentapi',
                    '.gemini/antigravity-cli/cache/default_project_id.txt', '.config/antigravity/credential-user-scope'),
    }
    command = ['/usr/bin/bwrap', '--unshare-pid', '--unshare-ipc', '--die-with-parent',
               '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp']
    for path in ('/usr', '/bin', '/lib', '/lib64', '/etc'):
        if Path(path).exists():
            command.extend(['--ro-bind', path, path])
    # Bind individual runtime files and use a fresh HOME view. Provider history,
    # tool hooks and prior R2/health sessions stay outside the mount namespace.
    for relative in runtime_by_backend[backend]:
        path = Path(home) / relative
        if path.is_file():
            command.extend(['--ro-bind', str(path.resolve(strict=True)), str(path)])
    command.extend(['--ro-bind', str(Path(executable).resolve(strict=True)), executable])
    command.extend(['--ro-bind', work, work, '--chdir', work, '--', executable, *argv])
    os.execv(command[0], command)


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
    identity = _identity(owner)
    return _cleanup(owner if identity and identity[2] == owner_start else None,
                    worker, worker_start, args.tag, scope)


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
    import fcntl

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
    owner = os.getpid()
    worker = None
    watchdog = None
    worker_start = ''
    owns_heartbeat = False
    confirmed = False
    try:
        if args.cancelled.exists():
            return 125
        with args.heartbeat.open('x') as heartbeat:
            owns_heartbeat = True
            fcntl.flock(heartbeat, fcntl.LOCK_EX)
            if args.cancelled.exists():
                return 125
            worker = subprocess.Popen(command, cwd=args.work, stdin=sys.stdin, start_new_session=True)
            identity = _identity(worker.pid)
            worker_start = identity[2] if identity else ''
            owner_start = _identity(owner)[2]
            json.dump(dict(owner=owner, owner_start=owner_start, worker=worker.pid,
                           worker_start=worker_start, scope=scope), heartbeat)
            heartbeat.flush()
        if identity:
            watchdog = subprocess.Popen(
                [sys.executable, __file__, 'watch', args.tag, str(args.timeout),
                 str(owner), str(worker.pid), owner_start, worker_start, scope],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        code = worker.wait()
    finally:
        if watchdog and watchdog.poll() is None:
            watchdog.kill()
            watchdog.wait()
        confirmed = _cleanup(owner, worker.pid if worker else None, worker_start, args.tag, scope)
        if owns_heartbeat and confirmed:
            args.heartbeat.unlink(missing_ok=True)
    if not confirmed:
        return 125
    return code if code >= 0 else 128 - code


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=('run', 'run-session', 'watch', 'cleanup', 'isolate'))
    parser.add_argument('tag')
    parser.add_argument('timeout', type=int)
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not re.fullmatch(r'qwl_[0-9a-f]{32}', args.tag):
        parser.error('invalid worker tag')
    args.heartbeat = Path('/tmp') / f'qwl_hb_{args.tag}'
    args.cancelled = Path('/tmp') / f'qwl_cancel_{args.tag}'
    if args.mode == 'cleanup':
        confirmed = _cancel(args)
        print(json.dumps({'confirmed_exited': confirmed}), flush=True)
        return 0 if confirmed else 1
    if args.mode == 'isolate':
        return _isolate(args)
    if args.mode == 'watch':
        return 0 if _watch(args) else 125
    args.work, *args.command = args.command
    return _run(args)


if __name__ == '__main__':
    sys.exit(main())

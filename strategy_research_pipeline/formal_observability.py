"""Local scheduler snapshots, lease recovery, and cancellable heartbeat publication."""

from contextlib import suppress
from datetime import datetime
import json
from pathlib import Path
import re
import subprocess
import sys
from threading import Event, Thread
import time

import runner
from v1_handoff import read_json, save_json


HEARTBEAT_INTERVAL_SEC = 15
STALL_THRESHOLD_SEC = runner.research_turn.NO_PROGRESS_SECONDS
HEARTBEAT_LOST_SEC = 90
PROBE_TIMEOUT_SEC = 2
HERE = Path(__file__).resolve().parent
RETEST = re.compile(r'retest-[0-9a-f]{12}')
AUDIT = re.compile(r'[0-9a-f]{20}')
TOKEN = re.compile(r'[0-9a-f]{64}')
ATTEMPT = re.compile(r'[0-9a-f]{16}')
PROBE_ERRORS = (OSError, ValueError, subprocess.SubprocessError)


class ShortProcess:
    """Expose the current process so revocation can interrupt either I/O operation."""

    def __init__(self):
        self.process = None

    def cancel(self):
        if (process := self.process) is not None:
            with suppress(ProcessLookupError, PermissionError):
                process.kill()

    def run(self, command, payload, stopped, *, capture=False):
        if stopped():
            return None
        with subprocess.Popen(command, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, encoding='utf-8',
                              creationflags=subprocess.CREATE_NO_WINDOW) as process:
            self.process = process
            try:
                if stopped():
                    self.cancel()
                    return None
                output, _ = process.communicate(json.dumps(payload), timeout=PROBE_TIMEOUT_SEC)
                if stopped():
                    return None
                if process.returncode:
                    raise subprocess.CalledProcessError(process.returncode, command)
                return json.loads(output) if capture else None
            except subprocess.TimeoutExpired:
                self.cancel()
                raise
            finally:
                self.process = None


def probe(jobs, sources, transport, stopped=lambda: False, *, details=False):
    if not sources:
        return {}
    command = runner.wsl_command(HERE, '/usr/bin/python3', '-B', runner.wsl_path(HERE/'formal_wsl_probe.py'),
                                 runner.wsl_path(jobs), *(['--details'] if details else []))
    return transport.run(command, list(sources), stopped, capture=True)


def owned_leases(snapshot):
    return [(sha, retest, item) for sha, runs in snapshot.items() for retest, run in runs.items()
            for item in run['leases']]


def select_local(rows, active, snapshot, now, *, foreign=()):
    """Return display owner, eligible queue row, exact historical recovery, and sleep."""
    leases = owned_leases(snapshot)
    if leases:
        sha = active if any(owner == active for owner, _, _ in leases) else min(
            (owner for owner, _, _ in leases), key=lambda owner: (rows[owner]['arrived'], owner))
        row = rows[sha]
        retry_at = float(row['retry_after'] or 0)
        owned = [(run, lease) for owner, run, lease in leases if owner == sha]
        expired = [(owner, lease) for owner, _, lease in leases
                   if owner not in foreign and rows[owner]['status'] != 'recovery_hold'
                   and lease['deadline'] is not None and lease['deadline'] <= now]
        other_owner = any(owner != sha for owner, _, _ in leases)
        historical = any(not current_lease(row, run, lease) for run, lease in owned)
        exact_only = historical or other_owner or sha in foreign or row['status'] in runner.END_STATES
        if recovery := next(((owner, lease) for owner, lease in expired
                             if (exact_only or lease['kind'] == 'replay') and recoverable(lease)), None):
            return sha, None, recovery, .5
        if not exact_only and (retry_at <= now or expired):
            return sha, row, None, 0
        return sha, None, None, min(5., max(.5, retry_at - now))
    pending = [row for row in rows.values() if row['sha'] not in foreign and row['status'] not in runner.END_STATES]
    ready = {row['sha']: row for row in pending if float(row['retry_after'] or 0) <= now}
    if ready:
        row = ready.get(active) or min(ready.values(), key=lambda row: (row['arrived'], row['sha']))
        return row['sha'], row, None, 0
    delay = min((float(row['retry_after'] or 0)-now for row in pending), default=5.)
    return None, None, None, min(5., max(.5, delay))


def current_lease(row, run, lease):
    if run != (row['retest'] or '.'):
        return False
    parent = Path(lease['parent'])
    audit = row['pending_audit']
    expected = Path(run)/('audits/'+audit if audit else '')/'dual-audit'
    return parent.name != 'dual-audit' or parent == expected


def recoverable(lease):
    request = lease.get('request')
    if not isinstance(request, str) or not TOKEN.fullmatch(request) or not lease['phase']:
        return False
    if lease['kind'] == 'research':
        return True
    name = lease.get('attempt')
    pattern = r'[0-9a-f]{32}' if lease['kind'] == 'replay' else ATTEMPT.pattern
    return isinstance(name, str) and bool(re.fullmatch(pattern,name))


def recover_lease(jobs, sha, lease):
    parent = jobs/sha/lease['parent']
    phase, request = lease['phase'], lease['request']
    if lease['kind'] == 'research':
        args = (runner.wsl_path(HERE/'research_turn.py'), phase, '--recover', request)
    elif lease['kind'] == 'replay':
        args = (runner.wsl_path(HERE/'managed_replay.py'), '--recover', request, lease['attempt'])
    else:
        args = (runner.wsl_path(HERE/'local_model_worker.py'), '--recover', runner.wsl_path(parent),
                phase, lease['provider'], lease['attempt'], request)
    try:
        subprocess.run(runner.wsl_command(parent, runner.WSL_PYTHON, '-B', *args), timeout=12,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    except PROBE_ERRORS as exc:
        runner.emit(f'原 WSL 执行回收暂不可用 {sha[:12]} {runner.safe_text(exc)}')


def committed_run(row, runs):
    current = row['retest'] or '.'
    seen = {current}
    while current in runs:
        successor = runs[current]['successor']
        if (not isinstance(successor, str) or not RETEST.fullmatch(successor)
                or successor not in runs or successor in seen):
            break
        current = successor
        seen.add(current)
    return current


def completed_detail(jobs, sha, candidates):
    import dual_pilot

    for item in sorted(candidates, key=lambda item: item['pointer'].get('prepared_at', 0), reverse=True):
        try:
            attempt = dual_pilot.validate_observed_attempt(jobs/sha/item['parent'], item['phase'],
                                                          item['provider'], item['pointer'])
            output = (attempt/'stdout.txt').stat()
            return dict(item, observed_state='completed_uncommitted', stdout_bytes=output.st_size,
                        last_progress_at=output.st_mtime, started_at=item['pointer'].get('prepared_at'))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, dual_pilot.Pending):
            continue
    return None


def active_detail(jobs, row, snapshot, now, *, blocked=False, validate=False):
    sha = row['sha']
    runs = snapshot.get(sha, {})
    retest = committed_run(row, runs)
    run = runs.get(retest, {})
    audit = row['pending_audit'] if retest == (row['retest'] or '.') else None
    audit_paths = [Path(retest)/'audits'/value/'dual-audit' for value in (audit, run.get('latest_audit'))
                   if isinstance(value,str) and AUDIT.fullmatch(value)]
    audit_paths.append(Path(retest)/'dual-audit')
    leases = [(name, item) for name, data in runs.items() for item in data['leases']
              if blocked or name == retest]
    if leases:
        retest, stage = max(leases, key=lambda entry: (entry[1].get('observed_state','running') == 'running',
                                                       entry[1]['started_at'] or 0))
    else:
        candidates = [item for item in run.get('completed', [])
                      if Path(item['parent']).name != 'dual-audit' or Path(item['parent']) in audit_paths]
        for area in audit_paths:
            if (jobs/sha/area).is_dir():
                candidates = [item for item in candidates if Path(item['parent']).name != 'dual-audit'
                              or Path(item['parent']) == area]
                break
        stage = (completed_detail(jobs, sha, candidates) if validate else None) or run.get('replay') or {}
    observed = stage.get('observed_state', 'running' if stage.get('phase') else 'starting')
    last = stage.get('last_progress_at')
    if observed == 'running' and last is not None and now - last > STALL_THRESHOLD_SEC:
        observed = 'stalled'
    return dict(sha=sha, retest=None if retest == '.' else retest, job_dir=str(jobs/sha/retest),
                queue_status=row['status'], phase=stage.get('phase'), provider=stage.get('provider'),
                started_at=stage.get('started_at'), last_progress_at=last, stdout_bytes=stage.get('stdout_bytes',0),
                observed_state=observed, stall_threshold_sec=STALL_THRESHOLD_SEC)


def waiting_retries(deadlines, now):
    return {sha: deadline-now for sha, deadline in deadlines.items() if deadline > now}


def publish_heartbeat(path, payload):
    state = read_json(path)
    now = time.time()
    if payload['snapshot'] is not None:
        state['blocked_by_live_lock'] = payload['row']['sha'] if owned_leases(payload['snapshot']) else None
        state['active_detail'] = active_detail(Path(payload['jobs']), payload['row'], payload['snapshot'],
                                               now, validate=True)
    state.update(heartbeat_at=now, updated=datetime.fromtimestamp(now).astimezone().isoformat(),
                 waiting_retry=waiting_retries(payload['deadlines'], now))
    save_json(path,state)


class HeartbeatWriter:
    def __init__(self):
        self.generation = 0

    def process(self, jobs, state, row, deadlines, call):
        self.generation += 1
        generation = self.generation
        stop = Event()
        transport = ShortProcess()

        def revoked():
            return stop.is_set() or self.generation != generation

        def refresh():
            while not stop.wait(HEARTBEAT_INTERVAL_SEC):
                try:
                    snapshot = probe(jobs, (row['sha'],), transport, revoked, details=True)
                except PROBE_ERRORS:
                    snapshot = None
                if revoked():
                    return
                try:
                    payload = dict(jobs=str(jobs), row=row, deadlines=deadlines, snapshot=snapshot)
                    transport.run([sys.executable, '-B', '-X', 'utf8', str(HERE/'formal_observability.py'), str(state)],
                                  payload, revoked)
                except PROBE_ERRORS:
                    # The next refresh may succeed. The last published heartbeat
                    # remains the time of the last successful state write.
                    continue

        thread = Thread(target=refresh, name='formal-local-heartbeat')
        thread.start()
        try:
            return call()
        finally:
            # The controller and helper never publish concurrently. Revoke
            # without a file lock, kill in-flight I/O, then hand back the writer.
            stop.set()
            self.generation += 1
            transport.cancel()
            thread.join(timeout=5)
            if thread.is_alive():
                raise RuntimeError('本地调度心跳线程未结束')


if __name__ == '__main__':
    publish_heartbeat(Path(sys.argv[1]), json.load(sys.stdin))

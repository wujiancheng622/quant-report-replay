"""Formal research queue with a selectable Gemini provider and configured result mail."""
from contextlib import closing
from datetime import datetime
import errno
import os
from pathlib import Path
import sqlite3
import time


HERE = Path(__file__).resolve().parent
PROJECT = Path(os.environ.get('QUANT_FORMAL_ROOT', HERE.parent)).resolve()
FORMAL = PROJECT/'strategy_research_pipeline'/'runtime'
CATALOG = PROJECT/'strategy_catalog'
if not os.environ.get('QUANT_DUAL_ROOT'):
    raise SystemExit('Set QUANT_DUAL_ROOT to the configured workspace for this provider.')
PILOT = Path(os.environ['QUANT_DUAL_ROOT']).resolve(strict=True)
if PILOT == PROJECT or PILOT.is_relative_to(FORMAL):
    raise SystemExit('The provider workspace must be separate from formal queue storage.')
os.environ['QUANT_DUAL_PILOT'] = '1'

import formal_publication
import formal_observability as observation
import runner
from v1_handoff import inside, read_json, save_json

PROVIDER = 'local'


def verify_publication(job, row):
    if (job/'freeze_receipt.json').is_file():
        frozen = read_json(inside(job,'protocol.json'))
        runner.check_research_freeze(job,frozen['strategy_id'])
        spec = job/'dual-design/design_spec.json'
        if spec.is_file():
            try:
                runner.dual_pilot.match_protocol(job,read_json(spec))
            except runner.dual_pilot.Pending as exc:
                raise formal_publication.PublicationConflict(str(exc)) from exc
    if row['v1']:
        submission = inside(job,'official_submission.json')
        ledger = inside(job,read_json(submission)['ledger_path'])
        score = read_json(runner.official_score_path(job))
        try:
            runner.assert_scored_book(job,submission,ledger,score)
            if row['status']=='passed':
                audit = runner.current_audit_directory(job)/'dual-audit'
                runner.dual_pilot.verify_facts(job,ledger,score,audit,read_json(audit/'facts.json'))
        except (runner.ScoreIntegrityError,runner.dual_pilot.Pending) as exc:
            raise formal_publication.PublicationConflict(str(exc)) from exc


def publish_terminal(db, rows):
    results = {}
    for row in rows:
        if row['status'] not in runner.END_STATES or row['status']=='recovery_hold' or row['pending_audit']:
            continue
        try:
            result = formal_publication.reconcile(FORMAL,db,row,runner.job_directory(row),verify=verify_publication)
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
            result = dict(status='publication_hold',reason=runner.safe_text(exc))
        if result:
            results[row['sha']] = result
    return results


def register_owner(db, row):
    run = row['retest'] or 'original'
    query = 'SELECT provider,workspace FROM formal_owner WHERE sha=? AND run=?'
    owner = db.execute(query,(row['sha'],run)).fetchone()
    if owner is not None:
        return tuple(owner)==(PROVIDER,str(PILOT))
    with db:
        db.execute('INSERT OR IGNORE INTO formal_owner VALUES (?,?,?,?)',
                   (row['sha'],run,PROVIDER,str(PILOT)))
        owner = db.execute(query,(row['sha'],run)).fetchone()
    return tuple(owner)==(PROVIDER,str(PILOT))


def enroll(db, owned, roster, excluded):
    for path in runner.INBOX.glob('*.pdf'):
        received = runner.received_pdf(path)
        if received is None:
            continue
        sha, arrived = received
        if sha in excluded or db.execute('SELECT 1 FROM queue WHERE sha=?',(sha,)).fetchone():
            continue
        if runner.existing_by_hash(runner.records(),sha):
            continue
        db.execute('INSERT INTO queue(sha,original,title,arrived,status,detail,updated) VALUES (?,?,?,?,?,?,?)',
                   (sha,str(path),path.stem,arrived,'queued',f'正式 Gemini {PROVIDER} 入队',runner.local_now().isoformat()))
        owned.add(sha)
        save_json(roster,{'provider':PROVIDER,'sha256':sorted(owned)})
        db.commit()


def reclaim_web_slots(db, owned, excluded, active):
    web = runner.dual_pilot.gemini_web
    for sha in web.assigned_sources(PILOT) & (owned | excluded):
        if sha == active:
            continue
        row = db.execute('SELECT status FROM queue WHERE sha=?',(sha,)).fetchone()
        if row and row['status'] in runner.END_STATES and row['status']!='recovery_hold':
            # An explicitly excluded historical row is sealed. Unresolved work
            # owned by this scheduler keeps its lease and original send permit.
            web.release_source(PILOT,sha,terminal=sha in excluded)


def work():
    provider_file = PILOT/'formal-provider.json'
    previous_provider = read_json(provider_file)['provider'] if provider_file.is_file() else None
    if previous_provider is None and (PILOT/'formal-neon-owned.json').is_file():
        previous_provider = 'web'
    if previous_provider is not None and previous_provider!=PROVIDER:
        raise ValueError('切换 Gemini 执行方式时须使用独立的工作区，保留旧任务回执')
    save_json(provider_file,{'provider':PROVIDER})
    roster = PILOT/'formal-neon-owned.json' if PROVIDER=='web' else PILOT/'formal-local-owned.json'
    state = PILOT/'formal-neon-state.json' if PROVIDER=='web' else PILOT/'formal-local-state.json'
    config_path = PILOT/'formal-routing.json'
    config = read_json(config_path) if config_path.is_file() else {}
    excluded = set(config.get('exclude', []))
    saved = read_json(roster) if roster.is_file() else {'sha256':config.get('adopt',[])}
    if saved.get('provider',PROVIDER)!=PROVIDER:
        raise ValueError('既有任务归属另一个 Gemini 执行方式')
    owned = set(saved['sha256']) - excluded
    marker = PILOT/'browser-canary-source.json'
    active = None
    writer = observation.HeartbeatWriter()
    with closing(runner.open_queue()) as db:
        save_json(roster,{'provider':PROVIDER,'sha256':sorted(owned)})
        db.execute("""CREATE TABLE IF NOT EXISTS formal_owner (
            sha TEXT NOT NULL, run TEXT NOT NULL, provider TEXT NOT NULL, workspace TEXT NOT NULL,
            PRIMARY KEY (sha,run))""")
        offline_mail = runner.FORMAL_MAIL_SINCE_NS is None
        mail_mode = '离线邮件' if offline_mail else '163 新结果通知'
        effort = runner.dual_pilot.configured_policy()['codex_impl_effort']
        runner.emit(f'正式 Gemini {PROVIDER} 已启动，PID {os.getpid()}，实现 {effort}，{mail_mode}')
        while not (FORMAL/'STOP').exists():
            enroll(db,owned,roster,excluded)
            roster_rows = {row['sha']:row for row in db.execute('SELECT * FROM queue') if row['sha'] in owned}
            foreign = {sha for sha,row in roster_rows.items() if not register_owner(db,row)}
            rows = {sha:row for sha,row in roster_rows.items() if sha not in foreign}
            runner.recover_notifications(db)
            publications = publish_terminal(db,rows.values())
            if PROVIDER == 'web':
                if active and (active not in rows or rows[active]['status'] in runner.END_STATES):
                    active = None
                reclaim_web_slots(db, owned-foreign, excluded, active)
                if active is None:
                    available = [row for row in rows.values() if row['status'] not in runner.END_STATES]
                    recorded = read_json(marker).get('source_sha256') if marker.is_file() else None
                    if available:
                        active = min(available,key=lambda row:(row['sha']!=recorded,row['arrived']))['sha']
                        save_json(marker,{'source_sha256':active})
            snapshot_fields = dict(pid=os.getpid(), updated=datetime.now().astimezone().isoformat(),
                                   active=active, provider=PROVIDER, offline_email=offline_mail,
                                   gemini_model=runner.dual_pilot.gemini_model(), implementation_effort=effort,
                                   queue={sha:row['status'] for sha,row in rows.items()},
                                   publication=publications, workspace_conflicts=sorted(foreign))
            if PROVIDER == 'web':
                save_json(state,snapshot_fields)
                if active and rows[active]['retry_after']<=time.time():
                    if runner.process_candidate(rows[active],False) is False:
                        return
                else:
                    time.sleep(5)
                continue

            now = time.time()
            deadlines = {sha: float(row['retry_after'] or 0) for sha,row in rows.items()
                         if row['status'] not in runner.END_STATES}
            try:
                snapshot = observation.probe(runner.JOBS, roster_rows, observation.ShortProcess(), details=True)
                active, row, recovery, delay = observation.select_local(roster_rows, active, snapshot, now, foreign=foreign)
                blocked = active if observation.owned_leases(snapshot) else None
                detail = observation.active_detail(runner.JOBS, roster_rows[active], snapshot, now,
                                                   blocked=blocked is not None) if active else None
            except observation.PROBE_ERRORS as exc:
                # Unknown lock state cannot authorize a different candidate.
                snapshot_fields['lock_probe_error'] = runner.safe_text(exc)
                active = row = recovery = blocked = detail = None
                delay = 5
            snapshot_fields.update(active=active, heartbeat_at=now, blocked_by_live_lock=blocked,
                                   waiting_retry=observation.waiting_retries(deadlines, now), active_detail=detail)
            save_json(state,snapshot_fields)
            if (FORMAL/'STOP').exists():
                return
            if row is not None:
                result = writer.process(runner.JOBS, state, dict(row), deadlines,
                                        lambda: runner.process_candidate(row,False))
                if result is False:
                    return
                if blocked and deadlines.get(active,0) > now:
                    time.sleep(.5)
            else:
                if recovery is not None:
                    observation.recover_lease(runner.JOBS, *recovery)
                time.sleep(delay)


def verify_provider_policy():
    path = FORMAL/'formal-provider-policy.json'
    policy = read_json(path) if path.is_file() else {}
    pilot = runner.dual_pilot
    pilot.FORMAL_MODEL_POLICY = pilot.validate_policy(policy, formal=True, defaults=pilot.model_policy_defaults())


def main():
    verify_provider_policy()
    if not runner.DUAL_PILOT or runner.PILOT_DATA!=PILOT:
        raise ValueError('正式双模型入口必须使用已配置的独立工作区')
    mail_policy = FORMAL/'formal-notification.json'
    if mail_policy.is_file():
        since = read_json(mail_policy)['send_from_ns']
        if type(since) is not int or since <= 0 or since > time.time_ns():
            raise ValueError('正式通知启用时间无效')
        runner.FORMAL_MAIL_SINCE_NS = since
    runner.STATE = FORMAL/'queue.sqlite3'
    runner.DB_PATH = CATALOG/'strategies.sqlite3'
    runner.INBOX = CATALOG/'research_materials'/'inbox'
    runner.ARCHIVE = runner.INBOX.parent/'archive'
    runner.BENCHMARK = PROJECT/'strategy_benchmark_v1'/'evaluate.py'
    runner.summarize = lambda db: None
    if PROVIDER=='web' and os.environ.get('QUANT_WEB_GOOGLE_CLIENT_ROOT'):
        # The native host runs independently and needs the same authorized adapter for arm.
        save_json(PILOT/'web-client-root.json',dict(root=str(Path(os.environ['QUANT_WEB_GOOGLE_CLIENT_ROOT']).resolve())))
    runner.emit(f'正式 Gemini {PROVIDER} 入口就绪，等待正式队列独占锁')
    while not (FORMAL/'STOP').exists():
        runner.RUNTIME = FORMAL
        with closing((FORMAL/'runner.lock').open('a+b')) as lock:
            lock.seek(0)
            try:
                runner.msvcrt.locking(lock.fileno(),runner.msvcrt.LK_NBLCK,1)
            except OSError as exc:
                if exc.errno not in (errno.EACCES,errno.EAGAIN,errno.EDEADLK):
                    raise
            else:
                runner.RUNTIME = PILOT/'runner'
                work()
                return
        time.sleep(5)


if __name__=='__main__':
    main()

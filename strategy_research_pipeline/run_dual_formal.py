"""Formal research queue with a selectable Gemini provider and offline mail."""
from contextlib import closing
from datetime import datetime
import errno
import os
from pathlib import Path
import shutil
import sys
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

import runner
from v1_handoff import digest, read_json, save_json

PROVIDER = runner.dual_pilot.gemini_provider()
if PROVIDER == 'web':
    os.environ['QUANT_PILOT_DEFER_BROWSER'] = '1'


def publish(job, sha):
    if not (job/'source.pdf').is_file():
        return
    if digest(job/'source.pdf')!=sha:
        raise ValueError('拒绝发布与正式任务不符的原件')
    destination = FORMAL/'jobs'/sha
    if destination.exists() and digest(destination/'source.pdf')!=sha:
        raise ValueError('正式工作目录原件指纹不符')
    prefix = '\\\\?\\' if os.name=='nt' else ''
    staging = destination.with_name('.'+sha+'.neon-publish')
    if destination.exists():
        shutil.copytree(prefix+str(job),prefix+str(destination),dirs_exist_ok=True,symlinks=True)
    else:
        shutil.copytree(prefix+str(job),prefix+str(staging),symlinks=True)
        staging.rename(destination)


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
                   (sha,str(path),path.stem,arrived,'queued',f'正式 Gemini {PROVIDER} 入队，离线邮件',runner.local_now().isoformat()))
        owned.add(sha)
        save_json(roster,{'provider':PROVIDER,'sha256':sorted(owned)})
        db.commit()


def reclaim_web_slots(db, owned, excluded, active):
    web = runner.dual_pilot.gemini_web
    for sha in web.assigned_sources(PILOT) & (owned | excluded):
        if sha == active:
            continue
        row = db.execute('SELECT status FROM queue WHERE sha=?',(sha,)).fetchone()
        if row and row['status'] in runner.END_STATES:
            # A released lease fences late browser operations. Keep all request
            # and receipt rows so an explicit resume can still verify old work.
            web.release_source(PILOT, sha, terminal=True)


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
    with closing(runner.open_queue()) as db:
        save_json(roster,{'provider':PROVIDER,'sha256':sorted(owned)})
        for sha in owned:
            row = db.execute('SELECT * FROM queue WHERE sha=?',(sha,)).fetchone()
            if row and row['status'] in runner.END_STATES and not (FORMAL/'jobs'/sha).exists():
                publish(runner.job_directory(row),sha)
        runner.emit(f'正式 Gemini {PROVIDER} 已启动，PID {os.getpid()}，实现 {runner.IMPLEMENTATION_EFFORT}，离线邮件')
        while not (FORMAL/'STOP').exists():
            enroll(db,owned,roster,excluded)
            rows = {row['sha']:row for row in db.execute('SELECT * FROM queue') if row['sha'] in owned}
            if active and rows[active]['status'] in runner.END_STATES:
                publish(runner.job_directory(rows[active]),active)
                active = None
            if PROVIDER == 'web':
                reclaim_web_slots(db, owned, excluded, active)
            if active is None:
                available = [row for row in rows.values() if row['status'] not in runner.END_STATES]
                recorded = read_json(marker).get('source_sha256') if PROVIDER=='web' and marker.is_file() else None
                if available:
                    active = min(available,key=lambda row:(row['sha']!=recorded,row['arrived']))['sha']
                    if PROVIDER=='web':
                        save_json(marker,{'source_sha256':active})
            save_json(state,{'pid':os.getpid(),'updated':datetime.now().astimezone().isoformat(),
                             'active':active,'provider':PROVIDER,'offline_email':True,'implementation_effort':runner.IMPLEMENTATION_EFFORT,
                             'queue':{sha:row['status'] for sha,row in rows.items()}})
            if active and rows[active]['retry_after']<=time.time():
                if runner.process_candidate(rows[active],False) is False:
                    return
            else:
                time.sleep(5)


def main():
    if not runner.DUAL_PILOT or runner.PILOT_DATA!=PILOT:
        raise ValueError('正式双模型入口必须使用已配置的独立工作区')
    runner.STATE = FORMAL/'queue.sqlite3'
    runner.DB_PATH = CATALOG/'strategies.sqlite3'
    runner.INBOX = CATALOG/'research_materials'/'inbox'
    runner.ARCHIVE = runner.INBOX.parent/'archive'
    runner.BENCHMARK = PROJECT/'strategy_benchmark_v1'/'evaluate.py'
    runner.summarize = lambda db: None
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

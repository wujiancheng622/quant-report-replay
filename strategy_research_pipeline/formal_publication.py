"""Recoverable publication of a single frozen result from the formal queue."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time
from uuid import uuid4

from v1_handoff import digest, inside, read_json, save_json


QUEUE_FIELDS = ('sha','retest','pending_audit','candidate','status','v1','net_cagr','mdd','mail','updated')
MAX_RETRIES = 3


class PublicationConflict(ValueError):
    """The current queue or snapshot no longer authorizes this publication."""


def identity(row):
    return {key:row[key] for key in QUEUE_FIELDS}


def token(value):
    return sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode('utf-8')).hexdigest()


def native_path(path):
    if os.name!='nt':
        return path
    absolute = str(path.absolute())
    if absolute.startswith('\\\\?\\'):
        return Path(absolute)
    prefix = '\\\\?\\UNC\\' if absolute.startswith('\\\\') else '\\\\?\\'
    return Path(prefix+(absolute[2:] if absolute.startswith('\\\\') else absolute))


def directory(runtime, sha):
    if not re.fullmatch(r'[0-9a-f]{64}',sha):
        raise PublicationConflict('正式发布需要完整的原件指纹')
    return native_path(runtime/'jobs'/sha/'.publications')


def snapshot_identity(row, job):
    audit = job/'latest_audit.json'
    revision = read_json(audit)['id'] if audit.is_file() else None
    if revision is not None and not re.fullmatch(r'[0-9a-f]{20}',revision):
        raise PublicationConflict('正式发布的补审编号无效')
    scope = dict(queue=identity(row),run=row['retest'] or 'original',audit=revision,
                 audit_sha256=digest(audit) if revision else None)
    return scope


def files(root, *, audit=None, source=False):
    """Enumerate one unchanged run, excluding sibling retests and live temporary files."""
    result = {}
    for folder, folders, names in os.walk(root,followlinks=False):
        here = Path(folder)
        if source:
            rel = here.relative_to(root)
            if here==root:
                folders[:] = [name for name in folders if not name.startswith('retest-') and name!='.publications']
            elif rel.parts==('audits',):
                folders[:] = [name for name in folders if name==audit]
            folders[:] = [name for name in folders if name!='__pycache__']
            names = [name for name in names if not name.endswith(('.lock','.tmp','.pyc'))]
        for name in folders+names:
            path = here/name
            if path.is_symlink() or path.is_junction():
                raise PublicationConflict('正式快照含可变路径链接')
        for name in names:
            path = here/name
            if not path.is_file():
                raise PublicationConflict('正式发布材料不是普通文件')
            result[path.relative_to(root).as_posix()] = digest(path)
    return result


def check_run(job, scope):
    row = scope['queue']
    state = read_json(job/'run_state.json')
    if state != dict(sha=row['sha'],retest=row['retest'],status=row['status']):
        raise PublicationConflict('源目录运行状态与本轮发布队列不符')
    if digest(job/'source.pdf')!=row['sha']:
        raise PublicationConflict('正式发布的原件指纹错误')
    audit = job/'latest_audit.json'
    if (digest(audit) if audit.is_file() else None)!=scope['audit_sha256']:
        raise PublicationConflict('发布时补审指针已变更')
    official = job/'v1_result_verified.json'
    if not official.is_file():
        official = job/'v1_result.json'
    if not row['v1']:
        if official.is_file():
            raise PublicationConflict('本轮队列未确认 V1，不能发布未经确认的成绩')
        return
    score = read_json(official)
    manifest = read_json(job/'official_submission.json')
    if ((score['screening_status'],score['cagr'],score['mdd'],manifest['strategy_id']) !=
            (row['v1'],row['net_cagr'],row['mdd'],row['candidate'])):
        raise PublicationConflict('发布成绩与本轮队列不一致')
    if score['inputs']['ledger_sha256']!=digest(inside(job,manifest['ledger_path'])):
        raise PublicationConflict('发布成绩与本轮主账本不一致')
    if row['status']=='passed':
        work = job/'audits'/scope['audit'] if scope['audit'] else job
        audit = work/'dual-audit'
        facts = read_json(audit/'facts.json')
        health = read_json(audit/'health-results.json')
        if (facts['status']!='passed' or facts['binding']['ledger_sha256']!=score['inputs']['ledger_sha256']
                or set(health)!={'codex','gemini'} or not any((audit/'test_outbox').glob('*.eml'))):
            raise PublicationConflict('发布通过结论缺同版审计、双体检或离线结案产物')


def current_pointer(base):
    path = base/'current.json'
    return read_json(path) if path.is_file() else None


def current_job(runtime, row):
    """Pin one immutable export for all readers of this queue result."""
    base = directory(runtime,row['sha'])
    pointer = current_pointer(base)
    if pointer is None:
        return None
    publication = pointer['publication']
    if not re.fullmatch(r'[0-9a-f]{64}',publication):
        raise PublicationConflict('正式发布指针无效')
    generation = base/publication
    manifest_path = inside(generation,'manifest.json')
    manifest = read_json(manifest_path)
    if (digest(manifest_path)!=pointer['manifest_sha256'] or token(manifest['scope'])!=publication
            or manifest['scope']['queue']!=identity(row)):
        raise PublicationConflict('当前轮次尚无对应的已提交发布快照')
    snapshot = generation/'snapshot'
    if not snapshot.is_dir() or snapshot.is_symlink() or snapshot.is_junction() or files(snapshot)!=manifest['files']:
        raise PublicationConflict('正式发布的不可变快照缺件或被改写')
    return snapshot


def copy_snapshot(job, staging, manifest):
    dest = staging/'snapshot'
    dest.mkdir(parents=True)
    for name in sorted(manifest['files']):
        path = inside(job,name)
        target = dest/name
        target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(native_path(path),native_path(target))


def commit_pointer(db, base, intent, target_pointer, job):
    scope = intent['scope']
    with db:
        db.execute('BEGIN IMMEDIATE')
        live = db.execute('SELECT * FROM queue WHERE sha=?',(scope['queue']['sha'],)).fetchone()
        if not live or snapshot_identity(live,job)!=scope:
            raise PublicationConflict('发布授权已离开本运行或补审，旧快照保留于历史')
        current = current_pointer(base)
        if current==target_pointer:
            return
        if current!=intent['previous']:
            raise PublicationConflict('当前发布代次已变化，拒绝迟到结果覆盖')
        save_json(base/'current.json',target_pointer,durable=True)


def complete(db, base, job, scope, publication, *, verify):
    destination = base/publication
    staging = base/f'.{publication}.staging'
    path = base/f'{publication}.intent.json'
    if path.is_file():
        intent = read_json(path)
        if intent.get('scope')!=scope:
            raise PublicationConflict('发布意图已与本轮授权脱钩')
    else:
        check_run(job,scope)
        intent = dict(scope=scope,previous=current_pointer(base),files=files(native_path(job),audit=scope['audit'],source=True))
        save_json(path,intent,durable=True)
    manifest = dict(version=1,scope=scope,files=intent['files'])
    if not destination.exists():
        if staging.exists():
            staging.rename(base/f'.interrupted-{publication[:12]}-{uuid4().hex[:12]}')
        copy_snapshot(native_path(job),staging,manifest)
        if files(native_path(job),audit=scope['audit'],source=True)!=manifest['files']:
            raise PublicationConflict('复制期间源材料变动，发布保留待核')
        if files(staging/'snapshot')!=manifest['files']:
            raise PublicationConflict('暂存快照缺件或内容不相符')
        check_run(staging/'snapshot',scope)
        verify(staging/'snapshot',scope['queue'])
        save_json(staging/'manifest.json',manifest,durable=True)
        staging.rename(destination)
    manifest_path = destination/'manifest.json'
    if (destination.is_symlink() or destination.is_junction()
            or read_json(manifest_path)!=manifest or files(destination/'snapshot')!=manifest['files']):
        raise PublicationConflict('同一发布身份已存在不同内容，保留原件待核')
    pointer = dict(publication=publication,manifest_sha256=digest(manifest_path))
    commit_pointer(db,base,intent,pointer,job)


def reconcile(runtime, db, row, job, *, verify, now=None):
    """Advance one export without changing the candidate's research status."""
    if not (job/'source.pdf').is_file():
        return None
    now = time.time() if now is None else now
    base = directory(runtime,row['sha'])
    base.mkdir(parents=True,exist_ok=True)
    scope = snapshot_identity(row,job)
    publication = token(scope)
    state_path = base/f'{publication}.status.json'
    state = read_json(state_path) if state_path.is_file() else {'attempts':0}
    if state.get('status')=='publication_hold' or state.get('retry_after',0)>now:
        return state
    try:
        if state.get('status')=='published':
            pointer = current_pointer(base)
            manifest = base/publication/'manifest.json'
            if (pointer and pointer.get('publication')==publication and manifest.is_file()
                    and pointer.get('manifest_sha256')==digest(manifest)):
                return state
        complete(db,base,job,scope,publication,verify=verify)
    except (OSError, sqlite3.OperationalError, ValueError, KeyError, TypeError) as exc:
        attempts = state['attempts']+1
        retry = (isinstance(exc,(OSError,sqlite3.OperationalError)) and
                 not isinstance(exc,(FileNotFoundError,FileExistsError)) and attempts<=MAX_RETRIES)
        state = dict(status='publication_wait' if retry else 'publication_hold',
                     attempts=attempts,reason=str(exc),retry_after=now+min(60*attempts,300) if retry else 0)
    else:
        state = dict(status='published',attempts=state['attempts'])
    save_json(state_path,state,durable=True)
    return state

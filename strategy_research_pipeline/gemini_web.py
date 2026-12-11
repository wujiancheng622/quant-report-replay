"""Isolated Gemini Task provider using authenticated Gmail and private Drive Docs."""

from base64 import urlsafe_b64encode
from email.message import EmailMessage
from contextlib import closing, contextmanager
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from threading import Lock
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener
from uuid import uuid4

from v1_handoff import read_json, save_json


TRANSPORT = 'gmail-drive-v1'
MODEL = 'gemini-web-task-neon'
DRIVE = 'https://www.googleapis.com/drive/v3/files'
DOC_MIME = 'application/vnd.google-apps.document'
DOCS = 'https://docs.google.com/document/d/'
GMAIL = 'https://gmail.googleapis.com/gmail/v1/users/me/messages/send'
MAX_RESULT = 100_000
MAX_LEGACY_INPUT = 230_000
MAX_AUDIT_INPUT = 3_000_000
BROWSER_FRESH = 'browser-fresh-neon-v1'
_client_lock = Lock()


class WebPending(RuntimeError):
    """The cloud task has not returned a verified result."""


class ApiIncomplete(WebPending):
    """The server response was not received."""


class WebUncertain(WebPending):
    """An existing request must keep its identity while evidence is unresolved."""


class MailUnconfirmed(WebUncertain):
    """Gmail send outcome is unknown; never retry a possible successful POST."""


class BrowserWaiting(WebPending):
    """An existing browser request is waiting for a handoff or result."""


def google():
    # lru_cache can run a first miss concurrently on multiple threads.
    with _client_lock:
        return _google_client()


@lru_cache(maxsize=1)
def _google_client():
    # Reuse the verified offline OAuth pilot. DPAPI secrets remain in its own store.
    configured = os.environ.get('QUANT_WEB_GOOGLE_CLIENT_ROOT')
    if not configured:
        configured = read_json(Path(os.environ['QUANT_DUAL_ROOT'])/'web-client-root.json')['root']
    client_root = Path(configured).resolve(strict=True)
    sys.path.insert(0, str(client_root))
    from refresh_trial import RefreshingGoogle
    from cli_handoff import NoRedirect, ACCOUNT
    return RefreshingGoogle(), NoRedirect, ACCOUNT


def api(method, url, payload=None, content_type='application/json', *, max_bytes=300_000):
    client, no_redirect, _ = google()
    with client.refresh_lock:
        if client.access_token is None or time.monotonic() >= client.deadline:
            client.refresh()
        access = client.access_token
    headers = {'Authorization': 'Bearer ' + access}
    if payload is not None:
        headers['Content-Type'] = content_type
        if not isinstance(payload, bytes):
            payload = json.dumps(payload).encode()
    for attempt in range(3):
        try:
            with build_opener(no_redirect()).open(Request(url, payload, headers, method=method), timeout=25) as response:
                result = response.read(max_bytes + 1)
            if len(result) > max_bytes:
                raise WebPending('Google API 回执超过预设上限')
            return result
        except HTTPError as exc:
            retry = (exc.headers.get('Retry-After') or '').strip()
            delay = int(retry) if retry.isdigit() else 2 ** attempt
            if method != 'GET' or attempt == 2 or exc.code not in (429, 500, 502, 503, 504) or delay > 30:
                error = ApiIncomplete if method == 'GET' and exc.code in (429,500,502,503,504) else WebPending
                failure = error(f'Google API 返回 HTTP {exc.code}')
                failure.code = exc.code
                if exc.code == 429 and retry.isdigit():
                    failure.resets_at = time.time() + int(retry)
                raise failure from None
            time.sleep(max(1, delay))
        except (OSError, URLError):
            if method != 'GET' or attempt == 2:
                raise ApiIncomplete('Google API 请求未完成') from None
            time.sleep(2 ** attempt)


def document(file_id, name):
    if not re.fullmatch(r'[A-Za-z0-9_-]{20,100}', file_id):
        raise WebPending('Drive 文档 ID 无效')
    fields = 'id,name,mimeType,shared,owners(emailAddress),trashed,version'
    info = json.loads(api('GET', f'{DRIVE}/{file_id}?'+urlencode({'fields': fields})))
    _, _, account = google()
    if (info.get('id') != file_id or info.get('name') != name or info.get('mimeType') != DOC_MIME
            or info.get('shared') is not False or info.get('trashed') is not False
            or [o.get('emailAddress') for o in info.get('owners', ())] != [account]
            or not info.get('version')):
        raise WebPending('文档名称、属主、私有状态或版本与派发不符')
    return info['version']


def upload_input(name, content):
    boundary = 'qrweb-' + uuid4().hex
    prefix = '--' + boundary + '\r\n'
    metadata = json.dumps({'name': name, 'mimeType': DOC_MIME}).encode()
    payload = (prefix.encode() + b'Content-Type: application/json; charset=UTF-8\r\n\r\n'
               + metadata + b'\r\n' + prefix.encode() + b'Content-Type: text/plain; charset=UTF-8\r\n\r\n'
               + content + ('\r\n--' + boundary + '--\r\n').encode())
    result = json.loads(api('POST', 'https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&fields=id',
                            payload, 'multipart/related; boundary=' + boundary))
    return result['id']


def new_output(name):
    result = json.loads(api('POST', DRIVE + '?fields=id', {'name': name, 'mimeType': DOC_MIME}))
    return result['id']


def route_config(pilot_root):
    name = os.environ.get('QUANT_WEB_ROUTES_NAME','gemini-web-routes.json')
    if not re.fullmatch(r'gemini-web-routes(?:-[a-z0-9]+)?\.json',name):
        raise WebPending('网页路由配置须位于试点数据根')
    path = pilot_root/name
    return read_json(path) if path.is_file() else {}


def channel_identity(routing):
    lane, url = routing.get('lane', ''), routing.get('task_url', '')
    match = re.fullmatch(r'https://gemini\.google\.com/(?:u/\d+/)?app/([a-f0-9]+)(?:\?pli=1)?',url)
    if not re.fullmatch(r'QRWEB-[A-F0-9]{6}-[A-Z0-9]{2,12}', lane) or not match:
        raise WebPending('候选缺少已核对的网页 Task 收件通道')
    return lane, match[1]


@contextmanager
def rotation_db(root):
    with closing(sqlite3.connect(root/'gemini-web-rotation.sqlite3', timeout=15)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("""CREATE TABLE IF NOT EXISTS lease (
            id TEXT PRIMARY KEY, source_sha TEXT NOT NULL, slot TEXT NOT NULL,
            routes TEXT NOT NULL, released INTEGER NOT NULL DEFAULT 0)""")
        db.execute('CREATE UNIQUE INDEX IF NOT EXISTS active_slot ON lease(slot) WHERE released=0')
        db.execute('CREATE UNIQUE INDEX IF NOT EXISTS active_source ON lease(source_sha) WHERE released=0')
        db.execute("""CREATE TABLE IF NOT EXISTS request (
            signature TEXT PRIMARY KEY, lease_id TEXT NOT NULL, finished INTEGER NOT NULL DEFAULT 0)""")
        yield db


def rotation_enabled(root):
    return (root/'gemini-web-rotation.json').is_file()


def rotation_identity(routing):
    if routing.get('task_url')==BROWSER_FRESH:
        return routing['lane'],routing['lane']
    return channel_identity(routing)


def reserve_rotating(root, source, available):
    if not available or len(available)>5:
        raise WebPending('网页轮换试点需配置一至五组 Task')
    with rotation_db(root) as db:
        row = db.execute('SELECT id,routes FROM lease WHERE source_sha=? AND released=0',(source,)).fetchone()
        if row:
            return json.loads(row[1])
        occupied = {row[0] for row in db.execute('SELECT slot FROM lease WHERE released=0')}
        if len(occupied)>=5:
            raise WebPending('网页 Task 通道池已用尽，保留队列等待回池')
        # Keep an active route stable even if the pool file was edited.
        active_routes = [routing for (raw,) in db.execute('SELECT routes FROM lease WHERE released=0')
                         for routing in json.loads(raw).values()]
        active_lanes = {rotation_identity(r)[0] for r in active_routes}
        active_tasks = {rotation_identity(r)[1] for r in active_routes}
        for slot,(channels,identities) in sorted(available.items()):
            if slot in occupied or any(lane in active_lanes or task in active_tasks for lane,task in identities):
                continue
            lease_id = uuid4().hex
            routes = {kind:dict(routing, lease_id=lease_id) for kind,routing in channels.items()}
            db.execute('INSERT INTO lease(id,source_sha,slot,routes) VALUES (?,?,?,?)',
                       (lease_id,source,slot,json.dumps(routes,sort_keys=True)))
            return routes
        raise WebPending('网页 Task 通道池已用尽，保留队列等待回池')


def release_source(root, source, *, terminal=False):
    with rotation_db(root) as db:
        row = db.execute('SELECT id FROM lease WHERE source_sha=? AND released=0',(source,)).fetchone()
        if row is None or (not terminal and db.execute(
                'SELECT 1 FROM request WHERE lease_id=? AND finished=0',row).fetchone()):
            return False
        db.execute('UPDATE lease SET released=1 WHERE id=?',row)
        return True


def assigned_sources(root):
    database = root/'gemini-web-rotation.sqlite3'
    if not database.is_file():
        return set()
    with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True,timeout=15)) as db:
        return {source for (source,) in db.execute('SELECT source_sha FROM lease WHERE released=0')}


def track_request(lease_id, signature, *, finished=False):
    root = Path(os.environ['QUANT_DUAL_ROOT']).resolve(strict=True)
    with rotation_db(root) as db:
        row = db.execute('SELECT released FROM lease WHERE id=?',(lease_id,)).fetchone()
        if row is None or row[0]:
            raise WebPending('网页派发的工位已回池，拒绝旧批次操作')
        db.execute('INSERT OR IGNORE INTO request(signature,lease_id) VALUES (?,?)',(signature,lease_id))
        if db.execute('SELECT lease_id FROM request WHERE signature=?',(signature,)).fetchone()[0]!=lease_id:
            raise WebPending('网页请求与当前工位批次不符')
        if finished:
            db.execute('UPDATE request SET finished=1 WHERE signature=?',(signature,))


def reserve_channels(pilot_root, source_sha, config):
    """Pin distinct preconfigured monitors to a verified original, once."""
    if not re.fullmatch(r'[a-f0-9]{64}',source_sha):
        raise WebPending('网页通道申请缺少有效的原件指纹')
    if rotation_enabled(pilot_root):
        rotation = read_json(pilot_root/'gemini-web-rotation.json')
        if rotation.get('browser_fresh') is True:
            count = rotation.get('slots',5)
            if type(count) is not int or not 1<=count<=5:
                raise WebPending('新网页会话的并发槽须为一至五')
            prefix = sha256(str(pilot_root).encode()).hexdigest()[:6].upper()
            slots = {str(i):{kind:dict(lane=f'QRWEB-{prefix}-S{i}{kind[0].upper()}',task_url=BROWSER_FRESH)
                             for kind in ('design','audit')} for i in range(1,count+1)}
            return reserve_rotating(pilot_root,source_sha,{
                name:(channels,[rotation_identity(r) for r in channels.values()]) for name,channels in slots.items()})
    pool_file = pilot_root/'gemini-web-pool.json'
    pool = read_json(pool_file) if pool_file.is_file() else {}
    used_lanes, used_tasks = set(), set()
    for channels in config.values():
        for routing in channels.values():
            lane, task = channel_identity(routing)
            used_lanes.add(lane)
            used_tasks.add(task)
    available = {}
    for slot, channels in pool.items():
        if not re.fullmatch(r'[a-zA-Z0-9_-]{1,40}',slot) or set(channels) != {'design','audit'}:
            raise WebPending('网页通道池须为每个槽配置 design 和 audit')
        identities = []
        for routing in channels.values():
            lane, task = channel_identity(routing)
            if lane in used_lanes or task in used_tasks:
                raise WebPending('网页通道池发现重复的邮箱过滤或 Task 会话')
            used_lanes.add(lane)
            used_tasks.add(task)
            identities.append((lane,task))
        available[slot] = channels, identities
    if rotation_enabled(pilot_root):
        return reserve_rotating(pilot_root,source_sha,available)
    db = sqlite3.connect(pilot_root/'gemini-web-allocations.sqlite3',timeout=10)
    try:
        db.execute('PRAGMA synchronous = FULL')
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS assignments (source_sha TEXT PRIMARY KEY, '
                   'slot TEXT UNIQUE NOT NULL, routes TEXT NOT NULL, allocated_at TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS used_channels (lane TEXT PRIMARY KEY, task TEXT UNIQUE NOT NULL)')
        row = db.execute('SELECT routes FROM assignments WHERE source_sha=?',(source_sha,)).fetchone()
        if row:
            return json.loads(row[0])
        occupied = {x[0] for x in db.execute('SELECT slot FROM assignments')}
        consumed = list(db.execute('SELECT lane,task FROM used_channels'))
        for slot,(channels,identities) in sorted(available.items()):
            if slot in occupied or any(lane==old_lane or task==old_task for lane,task in identities
                                       for old_lane,old_task in consumed):
                continue
            db.execute("INSERT INTO assignments VALUES (?,?,?,datetime('now'))",
                       (source_sha,slot,json.dumps(channels,sort_keys=True)))
            db.executemany('INSERT INTO used_channels VALUES (?,?)',identities)
            db.commit()
            return channels
        raise WebPending('网页 Task 通道池已用尽，保留队列等待独立通道')
    finally:
        db.close()


def reserve_for_source(source_sha):
    pilot_root = Path(os.environ['QUANT_DUAL_ROOT']).resolve(strict=True)
    config = route_config(pilot_root)
    if source_sha not in config and (rotation_enabled(pilot_root) or (pilot_root/'gemini-web-pool.json').is_file()):
        reserve_channels(pilot_root,source_sha,config)


def route_kind(phase):
    return 'design' if phase.startswith('design-') or re.fullmatch(r'repair-[0-9a-f]{8}-design-\d+',phase) else 'audit'


def retired_routes(parent, phase):
    configured = os.environ.get('QUANT_DUAL_ROOT')
    if not configured:
        return []
    pilot = Path(configured).resolve(strict=True)
    database = pilot/'gemini-web-rotation.sqlite3'
    if not database.is_file():
        return []
    source = parent.resolve().relative_to((pilot/'runner'/'jobs').resolve()).parts[0]
    kind = route_kind(phase)
    with closing(sqlite3.connect(database.as_uri()+'?mode=ro', uri=True, timeout=15)) as db:
        rows = db.execute('SELECT id,routes FROM lease WHERE source_sha=? AND released=1 ORDER BY rowid DESC',
                          (source,))
        return [(route['lane'], route['task_url'], lease)
                for lease, raw in rows if (route := json.loads(raw).get(kind))]


def route(parent, phase):
    pilot_root = Path(os.environ['QUANT_DUAL_ROOT']).resolve(strict=True)
    config = route_config(pilot_root)
    root = (pilot_root/'runner'/'jobs').resolve()
    relative = parent.resolve().relative_to(root)
    if not relative.parts:
        raise WebPending('网页通道要求候选工作目录')
    source_sha = relative.parts[0]
    kind = route_kind(phase)
    if source_sha not in config and (rotation_enabled(pilot_root) or (pilot_root/'gemini-web-pool.json').is_file()
                                    or (pilot_root/'gemini-web-allocations.sqlite3').is_file()):
        config[source_sha] = reserve_channels(pilot_root,source_sha,config)
    routing = config.get(source_sha, {}).get(kind, {})
    lane, task_id = rotation_identity(routing)
    for candidate, channels in config.items():
        for stage, other in channels.items():
            other_lane,other_task = rotation_identity(other)
            if (candidate,stage) != (source_sha,kind) and (other_lane==lane or other_task==task_id):
                raise WebPending('网页设计与独审须使用各自的 Gmail 通道和 Task 会话')
    lease_id = routing.get('lease_id')
    if lease_id:
        if routing['task_url']==BROWSER_FRESH or read_json(pilot_root/'gemini-web-rotation.json').get('browser_fresh') is True:
            return lane, BROWSER_FRESH, lease_id
        if phase == 'r1':
            with rotation_db(pilot_root) as db:
                used = any(channel_identity(json.loads(raw)['audit'])[1] == task_id
                           for (raw,) in db.execute('SELECT routes FROM lease WHERE id!=?', (lease_id,)))
            if used:
                raise WebPending('网页独审需要新会话，复用工位尚未通过上下文隔离验收')
        return lane, routing['task_url'], lease_id
    return lane, routing['task_url']


def require_blind_channel(root, routing):
    """A new blind input must not reach a Task that already has another audit turn."""
    lane, task_url, *_ = routing
    if task_url == BROWSER_FRESH or (root / 'cloud.json').is_file():
        return
    for manifest in root.parent.parent.glob('*/*/cloud.json'):
        prior = read_json(manifest)
        if prior.get('lane') == lane or prior.get('task_url') == task_url:
            raise WebUncertain('新版盲审输入需要新的 Task 会话')


def accept_browser_start(attempt, proof):
    """Register the trusted local browser worker's observation."""
    job = read_json(attempt/'cloud.json')
    request = read_json(attempt/'browser-request.json')
    keys = ('request_sha256','lease_id','request_id')
    if (job['task_url']!=BROWSER_FRESH or proof.get('model_before_submit')!='Neon'
            or proof.get('task_mode_before_submit') is not True
            or not (attempt/'browser-claim.json').is_file()
            or any(read_json(attempt/'browser-claim.json').get(key)!=job[key] for key in keys)
            or any(proof.get(key)!=request[key] or request[key]!=job[key] for key in keys)):
        raise WebPending('新网页任务缺少本轮 Neon 和 Task 模式的派发证明')
    _, task_id = channel_identity({'lane':job['lane'],'task_url':proof.get('task_url','')})
    root = Path(os.environ['QUANT_DUAL_ROOT']).resolve(strict=True)
    attempt.resolve().relative_to((root/'runner'/'jobs').resolve())
    with rotation_db(root) as db:
        row = db.execute("""SELECT l.released FROM request r JOIN lease l ON r.lease_id=l.id
                         WHERE signature=? AND r.lease_id=?""",
                         (job['request_sha256'],job['lease_id'])).fetchone()
        if row is None or row[0]:
            raise WebPending('新网页任务对应的本机批次已失效')
        db.execute("""CREATE TABLE IF NOT EXISTS browser_task (
            task_id TEXT PRIMARY KEY, signature TEXT UNIQUE NOT NULL)""")
        if any(task_id == rotation_identity(routing)[1]
               for (raw,) in db.execute('SELECT routes FROM lease')
               for routing in json.loads(raw).values()):
            raise WebPending('发现旧监控 Task，不能充当新会话')
        existing = db.execute('SELECT task_id,signature FROM browser_task WHERE task_id=? OR signature=?',
                              (task_id,job['request_sha256'])).fetchall()
        if existing and existing != [(task_id,job['request_sha256'])]:
            raise WebPending('网页 Task 会话或本机派发已绑定到其他身份')
        db.execute('INSERT OR IGNORE INTO browser_task VALUES (?,?)',(task_id,job['request_sha256']))
        filename = attempt/'browser-start.json'
        if filename.is_file():
            if read_json(filename)!=proof:
                raise WebPending('已保存的浏览器回执与本轮证据有出入')
        else:
            save_json(filename,proof)


def claim_browser_pickup(attempt, worker_id=None):
    request = read_json(attempt/'browser-request.json')
    job = read_json(attempt/'cloud.json')
    root = Path(os.environ['QUANT_DUAL_ROOT']).resolve(strict=True)
    relative = attempt.resolve().relative_to((root/'runner'/'jobs').resolve())
    if not relative.parts or job.get('task_url')!=BROWSER_FRESH or request!=browser_pickup_packet(job):
        raise WebPending('浏览器派发单与本轮私有文档不匹配')
    if (attempt/'browser-start.json').is_file():
        raise WebPending('该浏览器任务已绑定')
    with rotation_db(root) as db:
        owner = db.execute("""
            SELECT source_sha FROM lease JOIN request ON request.lease_id=lease.id
             WHERE lease.id=? AND request.signature=? AND lease.released=0 AND request.finished=0
            """,(job['lease_id'],job['request_sha256'])).fetchone()
        if owner!=(relative.parts[0],):
            raise WebPending('浏览器派发已经完结或当前研报与工位身份不符')
        claim = {key:request[key] for key in ('request_id','request_sha256','lease_id')}
        if worker_id is not None:
            claim['worker_id'] = worker_id
        filename = attempt/'browser-claim.json'
        try:
            with filename.open('x',encoding='utf-8') as handle:
                json.dump(claim,handle)
                handle.flush()
                os.fsync(handle.fileno())
        except FileExistsError as exc:
            if worker_id is None or read_json(filename)!=claim:
                raise WebPending('浏览器派发已领取，须确认原会话再恢复') from exc
    return request


def check_browser_receipt(attempt, returned):
    raw = (attempt/'browser-start.json').read_bytes()
    proof = json.loads(raw)
    job = read_json(attempt/'cloud.json')
    if (sha256(raw).hexdigest()!=returned.get('browser_start_sha256')
            or proof.get('task_url')!=returned.get('task_url')
            or proof.get('model_before_submit')!='Neon'
            or proof.get('task_mode_before_submit') is not True
            or any(proof.get(key)!=job[key] for key in ('request_sha256','request_id','lease_id'))):
        raise ValueError('新网页会话的模型或绑定证明与回执不符')


def browser_pickup_packet(job):
    if any(not re.fullmatch(r'[A-Za-z0-9_-]{6,128}', job[key]) for key in ('input_id','output_id')):
        raise WebPending('浏览器派发缺少合法的私有文档 ID')
    return dict(request_id=job['request_id'],request_sha256=job['request_sha256'],lease_id=job['lease_id'],
                  prompt=(
                      f'处理本轮请求 {job["request_id"]}。只用下列两份私有 Google Docs，'
                      '无需调用本地插件、查询邮箱或查看其他材料。'
                      '用 Google Drive 或 Docs 读完整输入约定，然后把规定的 JSON 和完成行写入已存在的输出文档。'
                      f'输入 {DOCS}{job["input_id"]}/edit 。输出 {DOCS}{job["output_id"]}/edit 。'))


def browser_pointer(attempt, job):
    pilot = Path(os.environ['QUANT_DUAL_ROOT']).resolve(strict=True)
    relative = attempt.resolve().relative_to((pilot/'runner'/'jobs').resolve())
    path = pilot/'browser-requests'/(job['request_id']+'.json')
    if path.is_file():
        record = read_json(path)
        if record.get('attempt')!=relative.as_posix() or record.get('signature')!=job['request_sha256']:
            raise WebUncertain('原网页派发索引指向另一运行，禁止重复提交')
    return path,relative


def prepare_browser_pickup(root, job, wait_error=WebPending, *, deadline=None):
    packet = browser_pickup_packet(job)
    request = root/'browser-request.json'
    if request.is_file():
        if read_json(request)!=packet:
            raise WebPending('浏览器派发文档或身份已变动')
    else:
        save_json(request,packet)
    if deadline is not None:
        pointer, relative = browser_pointer(root,job)
        pointer.parent.mkdir(exist_ok=True)
        if not pointer.is_file():
            save_json(pointer, dict(attempt=relative.as_posix(), signature=job['request_sha256'],
                                    expires_at=request.stat().st_mtime + deadline),durable=True)
    start = root/'browser-start.json'
    if not start.is_file():
        if (root/'browser-click-intent.json').is_file():
            raise wait_error('已授权一次网页提交，等待原标签确认会话。保留原任务核实，禁止重发。')
        if (root/'browser-claim.json').is_file():
            raise wait_error('专用 Chrome 已领单，等待核实账号、Task 模式和 Neon 后提交。')
        raise wait_error('已生成新 Neon 会话的派发单，等待浏览器绑定。请保持专用 Chrome 运行。')
    proof = read_json(start)
    accept_browser_start(root,proof)
    return proof['task_url']


def send(root, job):
    if (root/'gmail.json').exists():
        receipt = read_json(root/'gmail.json')
        if receipt.get('request_sha256') != job['request_sha256'] or not receipt.get('id'):
            raise WebPending('旧 Gmail 回执与本次请求不相符')
        return receipt
    marker = root/'gmail-attempt.json'
    if marker.exists():
        if read_json(marker).get('request_sha256')!=job['request_sha256']:
            raise WebPending('旧发信尝试指纹与当前请求不符')
        raise MailUnconfirmed('先前 Gmail 发送状态不明，禁止自动重发')
    if 'input_snapshot' in job:
        verify_live_input(root,job)
    _, _, account = google()
    message = EmailMessage()
    message['From'] = message['To'] = account
    message['Subject'] = f'{job["lane"]}-INPUT {job["request_id"]} {job["phase"]}'
    message['Message-ID'] = f'<{job["request_id"]}@quant-web-pilot.invalid>'
    message.set_content(json.dumps({
        'task': job['request_id'], 'phase': job['phase'], 'request_sha256': job['request_sha256'],
        'input': DOCS + job['input_id'] + '/edit', 'output': DOCS + job['output_id'] + '/edit',
        'rule': '读取完整输入私有文档。按输入内的合同生成结果，写入指定输出。'
    }, ensure_ascii=False))
    with marker.open('x', encoding='utf-8') as stream:
        json.dump({'request_sha256': job['request_sha256']}, stream)
        stream.flush()
        os.fsync(stream.fileno())
    wire = urlsafe_b64encode(message.as_bytes()).decode('ascii')
    try:
        response = json.loads(api('POST', GMAIL, {'raw': wire}))
    except ApiIncomplete as exc:
        raise MailUnconfirmed('Gmail 提交未返回确认，禁止自动重发') from exc
    if not response.get('id'):
        raise MailUnconfirmed('未取得 Gmail 确认，禁止自动重发')
    receipt = {'id': response['id'], 'request_sha256': job['request_sha256']}
    save_json(root/'gmail.json', receipt)
    return receipt


def parse_receipt(raw, job):
    text = raw.decode('utf-8-sig').strip()
    lines = text.splitlines()
    if not lines or lines[-1].strip() != 'QRWEB_DONE=' + job['request_id']:
        return None
    def unique_pairs(pairs):
        decoded = dict(pairs)
        if len(decoded) != len(pairs):
            raise ValueError('duplicate object keys')
        return decoded

    def forbidden_constant(value):
        raise ValueError(f'invalid JSON constant {value}')

    try:
        envelope = json.loads('\n'.join(lines[:-1]),object_pairs_hook=unique_pairs,parse_constant=forbidden_constant)
    except ValueError as exc:
        raise WebPending('网页 Task 已标记完成，但正文不是合规 JSON') from exc
    if (not isinstance(envelope, dict) or set(envelope) != {'task','request_sha256','answer'}
            or envelope['task'] != job['request_id'] or envelope['request_sha256'] != job['request_sha256']):
        raise WebPending('网页 Task 回执绑定与本次派发不符')
    return envelope['answer']


def browser_output_pending(attempt, deadline):
    start = attempt / 'browser-start.json'
    return start.is_file() and time.time() - start.stat().st_mtime < deadline


def input_wire(phase, schema, binding_hash, instruction):
    if not re.fullmatch(r'[A-Za-z0-9_-]+', phase) or not re.fullmatch(r'[0-9a-f]{64}', binding_hash):
        raise WebPending('网页阶段或完整输入指纹无效')
    request_id = 'qrw-' + binding_hash[:24]
    preface = (
        f'任务号 {request_id}。请求指纹 {binding_hash}。阶段 {phase}。\n'
        '最终输出是四部分：一个标准 JSON 对象，其字段 task、request_sha256、answer，'
        '以及 JSON 后单独一行完成标记。task 是上面任务号，request_sha256 是上面指纹，'
        'answer 是严格符合下列 schema 的对象。不要代码围栏、弯引号或 Markdown 标题。\n'
        f'完成标记：QRWEB_DONE={request_id}\n'
        'JSON schema:\n' + json.dumps(schema, ensure_ascii=False) + '\n\n'
    )
    return (preface + instruction + f'\n[INPUT_END {request_id}]\n').encode()


def _export_input(job):
    url = f'{DRIVE}/{job["input_id"]}/export?mimeType=text%2Fplain'
    size = job.get('input_size', 0)
    if MAX_LEGACY_INPUT < size <= MAX_AUDIT_INPUT:
        # Docs can add paragraph separators while round-tripping the frozen body.
        return api('GET', url, max_bytes=min(MAX_AUDIT_INPUT, size) + 300_000)
    return api('GET', url)


def input_export(job):
    version = document(job['input_id'], job['input_name'])
    raw = _export_input(job)
    if version != document(job['input_id'], job['input_name']):
        raise WebUncertain('远端输入在读取期间变动，保留原任务')
    return version, raw


def docs_revision(job):
    reply = json.loads(api('GET', 'https://docs.googleapis.com/v1/documents/'
                           + job['input_id'] + '?fields=revisionId'))
    revision = reply.get('revisionId')
    if not isinstance(revision,str) or not revision:
        raise WebUncertain('Google Docs 未返回可核验的正文修订号')
    return revision


def revision_export(job):
    document(job['input_id'],job['input_name'])
    revision = docs_revision(job)
    raw = _export_input(job)
    if revision != docs_revision(job):
        raise WebUncertain('远端正文在读取期间变动，保留原任务')
    return revision,raw


def same_input(wire, exported):
    # Docs text export may normalize newlines and append a terminal newline.
    expected = wire.replace(b'\r\n', b'\n')
    text = exported.decode('utf-8-sig').encode('utf-8').replace(b'\r\n', b'\n')
    # Drive can insert one extra separator at imported paragraph breaks.
    # Every nonblank line and every single-line break must still match.
    expected_parts = re.split(rb'(\n+)',expected.rstrip(b'\n'))
    exported_parts = re.split(rb'(\n+)',text.rstrip(b'\n'))
    return (abs((len(expected)-len(expected.rstrip(b'\n'))) -
                (len(text)-len(text.rstrip(b'\n')))) <= 1
            and expected_parts[::2] == exported_parts[::2]
            and all(a == b or (len(a)>=2 and b==a+b'\n')
                    for a,b in zip(expected_parts[1::2],exported_parts[1::2],strict=True)))


def verify_frozen_input(root, job):
    snapshot = job['input_snapshot']
    wire, exported = ((root/name).read_bytes() for name in ('wire.bin','input-export.bin'))
    if (set(snapshot) != {'document_id','version','export_sha256','normalization'} or not snapshot['version']
            or snapshot['document_id']!=job['input_id'] or snapshot['normalization'] not in ('docs-plain-v1','docs-revision-v2')
            or sha256(wire).hexdigest()!=job['wire_sha256']
            or sha256(exported).hexdigest()!=snapshot['export_sha256'] or not same_input(wire,exported)):
        raise WebUncertain('远端输入冻结凭据与实际派发文本不符')


def verify_live_input(root, job):
    verify_frozen_input(root,job)
    exporter = revision_export if job['input_snapshot']['normalization']=='docs-revision-v2' else input_export
    version, raw = exporter(job)
    if version != job['input_snapshot']['version'] or sha256(raw).hexdigest()!=job['input_snapshot']['export_sha256']:
        raise WebUncertain('远端输入文档已改版，保留原结果和许可待核')


def decode_document(raw, job, repair=None):
    if repair is None:
        return parse_receipt(raw,job), None
    raw_hash = sha256(raw).hexdigest()
    if (repair.get('kind')!='append_outer_closing_brace' or repair.get('raw_sha256')!=raw_hash
            or set(repair)-{'kind','raw_sha256','corrected_sha256'}):
        raise WebUncertain('网页原稿与已登记的有限转换不符')
    try:
        parse_receipt(raw,job)
    except WebPending as exc:
        lines = raw.decode('utf-8-sig').strip().splitlines()
        body = '\n'.join(lines[:-1])
        if not isinstance(exc.__cause__,json.JSONDecodeError) or exc.__cause__.pos!=len(body):
            raise WebUncertain('网页原稿不是可补唯一外层括号的结果') from exc
        corrected = (body+'}\n'+lines[-1]+'\n').encode()
        if repair.get('corrected_sha256',sha256(corrected).hexdigest())!=sha256(corrected).hexdigest():
            raise WebUncertain('网页转换后的稿件指纹不符')
        return parse_receipt(corrected,job), corrected
    raise WebUncertain('合规网页原稿不可应用旧稿转换')


def create_documents(root, phase, binding_hash, lane, task_url, lease, wire, freeze_input):
    request_id = 'qrw-' + binding_hash[:24]
    job = dict(request_id=request_id, request_sha256=binding_hash, phase=phase, lane=lane, task_url=task_url,
               input_name=request_id+'-input', output_name=request_id+'-output', wire_sha256=sha256(wire).hexdigest())
    if freeze_input and len(wire) > MAX_LEGACY_INPUT:
        job['input_size'] = len(wire)
    if lease:
        job['lease_id'] = lease[0]
    (root/'wire.bin').write_bytes(wire)
    intent = root/'cloud-create.json'
    if freeze_input:
        created = read_json(intent) if intent.is_file() else {'request_sha256':binding_hash}
        if created.get('request_sha256')!=binding_hash or created.get('creating'):
            raise WebUncertain('远端文档创建状态不明，保留原请求待核')
        for key, name, create in (
                ('input_id','input_name',lambda label: upload_input(label, wire)),
                ('output_id','output_name',new_output)):
            if key not in created:
                save_json(intent,{**created,'creating':key},durable=True)
                created[key] = create(job[name])
                save_json(intent,created,durable=True)
            job[key] = created[key]
        version, exported = revision_export(job)
        if not same_input(wire,exported):
            raise WebUncertain('Google Docs 输入读回与本机派发原文不一致')
        (root/'input-export.bin').write_bytes(exported)
        job['input_snapshot'] = dict(document_id=job['input_id'],version=version,export_sha256=sha256(exported).hexdigest(),
                                     normalization='docs-revision-v2')
        document(job['output_id'],job['output_name'])
    else:
        job['input_id'] = upload_input(job['input_name'],wire)
        job['output_id'] = new_output(job['output_name'])
    save_json(root/'cloud.json',job,durable=True)
    return job


def execute(root, phase, schema, binding_hash, instruction, deadline, routing, *, defer_browser=False,
            freeze_input=False, require_input=False):
    lane, task_url, *lease = routing
    root.mkdir(exist_ok=True)
    request_id = 'qrw-' + binding_hash[:24]
    wire = input_wire(phase, schema, binding_hash, instruction)
    manifest = root/'cloud.json'
    if manifest.exists():
        job = read_json(manifest)
        if (job['request_sha256'], job['phase'], job['lane'], job['task_url']) != (
                binding_hash, phase, lane, task_url):
            raise WebUncertain('云端派发身份与当前输入不符')
    else:
        if any((root/name).is_file() for name in ('browser-request.json','browser-click-intent.json',
                                                  'browser-start.json','gmail.json','gmail-attempt.json')):
            raise WebUncertain('已有网页提交证据但缺失原云端文档清单，禁止重新创建派发')
        limit = MAX_AUDIT_INPUT if require_input and freeze_input and phase in ('r1', 'r2', 'health') else MAX_LEGACY_INPUT
        if len(wire) > limit:
            raise WebPending('网页 Task 输入超过试点证据预算')
        job = create_documents(root,phase,binding_hash,lane,task_url,lease,wire,freeze_input)
    if job.get('lease_id') != (lease[0] if lease else None):
        raise WebPending('云端文档属于其他工位批次')
    if sha256((root/'wire.bin').read_bytes()).hexdigest() != job['wire_sha256']:
        raise WebPending('已记录的文档输入指纹不吻合')
    if require_input and sha256(wire).hexdigest() != job['wire_sha256']:
        raise WebUncertain('当前输入正文与已绑定网页请求不符')
    if lease:
        track_request(lease[0], binding_hash)
    browser = task_url == BROWSER_FRESH
    gmail = None
    if browser:
        marker = root/'browser-request.json'
        expired = marker.is_file() and time.time()-marker.stat().st_mtime >= deadline
        wait_error = BrowserWaiting if defer_browser and not expired else WebPending
        try:
            task_url = prepare_browser_pickup(root,job,wait_error,deadline=deadline if defer_browser else None)
        except WebPending as exc:
            if expired and (root/'browser-click-intent.json').is_file():
                raise WebUncertain('原网页发送状态不明，保留原许可，禁止重发') from exc
            raise
        if defer_browser:
            # Start the document wait when the original browser task is bound.
            # A late bind cannot renew the one-time submission permit.
            wait_error = BrowserWaiting if browser_output_pending(root, deadline) else WebPending
    else:
        try:
            gmail = send(root, job)
        except MailUnconfirmed:
            # A bound response can recover a lost Gmail confirmation. Never resend.
            pass
    stop = time.monotonic() + (0 if browser and defer_browser else deadline)
    previous = None
    exported = 0.0
    poll_marker = root/'browser-poll.json' if browser and defer_browser else None
    if poll_marker is not None and poll_marker.is_file():
        try:
            prior = read_json(poll_marker)
            age = time.time() - prior['exported_at']
            if prior['request_sha256']==binding_hash and 0<=age<60:
                previous = prior['drive_version']
                exported = time.monotonic() - age
        except (OSError, ValueError, KeyError, TypeError):
            pass
    while True:
        version = document(job['output_id'], job['output_name'])
        if version != previous or time.monotonic() - exported > 60:
            raw = api('GET', f'{DRIVE}/{job["output_id"]}/export?mimeType=text%2Fplain')
            if len(raw)>MAX_RESULT:
                raise WebPending('网页 Task 回执超过阶段大小上限')
            exported = time.monotonic()
            if version == document(job['output_id'], job['output_name']):
                previous = version
                repair_path = root/'transport-repair.json'
                repair = read_json(repair_path) if repair_path.is_file() else None
                try:
                    answer, corrected = decode_document(raw,job)
                    repair = None
                except WebPending as exc:
                    if repair is not None and isinstance(exc.__cause__,json.JSONDecodeError):
                        answer, corrected = decode_document(raw,job,repair)
                    elif browser and isinstance(exc.__cause__,json.JSONDecodeError) and wait_error is BrowserWaiting:
                        raise BrowserWaiting('输出已出现完成标记，正文尚未写成完整 JSON；继续读取同一份文档') from exc
                    else:
                        (root/'stdout-unverified.txt').write_bytes(raw)
                        if browser and wait_error is WebPending:
                            raise WebUncertain('原网页结果未达到验收要求，保留原稿待核') from exc
                        raise
                if answer is not None:
                    try:
                        if 'input_snapshot' in job:
                            verify_live_input(root,job)
                        elif require_input:
                            raise WebUncertain('旧在途请求没有派发时的远端输入版本，原回复保存待核')
                    except WebPending:
                        (root/'stdout-unverified.txt').write_bytes(raw)
                        raise
                    if corrected is not None:
                        (root/'transport-repaired-output.txt').write_bytes(corrected)
                        repair = {**repair,'corrected_sha256':sha256(corrected).hexdigest()}
                    (root/'stdout.txt').write_bytes(raw)
                    cloud = dict(document_id=job['output_id'],drive_version=version,
                                 gmail_id=gmail['id'] if gmail else None,gmail_confirmation=None if browser else
                                 'api-receipt' if gmail else 'bound-result-after-unconfirmed-mail',
                                 task_url=task_url,request_id=request_id,transport_repair=repair,
                                 browser_start_sha256=sha256((root/'browser-start.json').read_bytes()).hexdigest() if browser else None)
                    if 'input_snapshot' in job:
                        cloud['input_snapshot'] = job['input_snapshot']
                    return lane+'/'+request_id, answer, cloud
                if poll_marker is not None:
                    save_json(poll_marker,dict(request_sha256=binding_hash,drive_version=version,exported_at=time.time()))
        remaining = stop - time.monotonic()
        if remaining <= 0:
            if browser:
                error = WebUncertain if defer_browser and wait_error is WebPending else wait_error
                raise error('网页 Task 尚无合规交稿，保留同一任务号等待续接')
            if gmail is None and not browser:
                raise MailUnconfirmed('Gmail 状态不明且未收到合规稿件，保留原任务并禁止自动重发')
            raise WebPending('网页 Task 尚无合规交稿，保留同一任务号等待续接')
        time.sleep(min(15, remaining))

"""Chrome native messaging for the isolated Neon browser queue."""
from contextlib import closing, redirect_stdout
import json
import os
from pathlib import Path
import re
import sqlite3
import struct
import sys
import time

import gemini_web as web
from v1_handoff import read_json


IDENTITY = ('request_id', 'request_sha256', 'lease_id')
HOME = 'https://gemini.google.com/u/0/app'
FRAME_LIMIT = 32_768
REQUEST = re.compile(r'qrw-[0-9a-f]{24}')
WORKER = re.compile(r'[0-9a-f]{32}')
ACCOUNT = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}')


def pilot_root():
    root = Path(os.environ['QUANT_DUAL_ROOT']).resolve(strict=True)
    expected = {'purpose':'dual-model-test', 'checkout':str(Path(__file__).resolve().parent)}
    if (read_json(root/'isolation.json')!=expected
            or read_json(root/'gemini-web-rotation.json').get('browser_fresh') is not True):
        raise web.WebPending('Chrome 任务桥仅接受当前检出的新会话隔离试点')
    return root


def request_path(root, request_id, action="state"):
    if not isinstance(request_id,str) or not REQUEST.fullmatch(request_id):
        raise web.WebPending('非法浏览器任务号')
    index = read_json(root/'browser-requests'/f'{request_id}.json')
    signature = index['signature']
    if not re.fullmatch(r'[0-9a-f]{64}',signature) or request_id!='qrw-'+signature[:24]:
        raise web.WebPending('派发索引指纹不符')
    jobs = (root/'runner'/'jobs').resolve()
    attempt = (jobs/index['attempt']).resolve(strict=True)
    relative = attempt.relative_to(jobs)
    record = read_json(attempt/'cloud.json')
    packet = read_json(attempt/'browser-request.json')
    if (len(relative.parts)<3 or attempt.name!=signature[:16]
            or record.get('request_sha256')!=signature or record.get('task_url')!=web.BROWSER_FRESH
            or packet!=web.browser_pickup_packet(record)):
        raise web.WebPending('派发索引不是当前隔离目录下的请求')
    with closing(sqlite3.connect((root/'gemini-web-rotation.sqlite3').as_uri()+'?mode=ro',uri=True)) as db:
        owner = db.execute("""
            SELECT l.source_sha,l.released,r.finished FROM request r JOIN lease l ON r.lease_id=l.id
             WHERE r.signature=? AND l.id=?
            """,(signature,record['lease_id'])).fetchone()
    if owner is None or owner[0]!=relative.parts[0]:
        raise web.WebPending('浏览器派发和当前研报工位不符')
    claim = attempt/'browser-claim.json'
    state = ('closed' if owner[1] or owner[2] else
             'bound' if (attempt/'browser-start.json').is_file() else
             'armed' if (attempt/'browser-click-intent.json').is_file() else
             'expired' if time.time()>=index['expires_at'] else
             'claimed' if claim.is_file() else 'ready')
    canary = root/'browser-canary-source.json'
    if (canary.is_file() and read_json(canary).get('source_sha256') != relative.parts[0]
            and not (action in ('state','bind') and state in ('closed','armed','bound'))):
        raise web.WebPending('当前网页工位仅放行指定灰度研报')
    return attempt, packet, state, index['expires_at']


def available_requests(root):
    database = root/'gemini-web-rotation.sqlite3'
    if not database.is_file():
        return []
    with closing(sqlite3.connect(database.as_uri()+'?mode=ro',uri=True)) as db:
        signatures = db.execute("""
            SELECT signature FROM request r JOIN lease l ON r.lease_id=l.id
             WHERE r.finished=0 AND l.released=0 ORDER BY l.rowid,r.rowid
            """).fetchall()
    ready = []
    for (signature,) in signatures:
        try:
            _,packet,state,_=request_path(root,'qrw-'+signature[:24],action='claim')
        except (web.WebPending,OSError,TypeError,ValueError,KeyError):
            continue
        if state=='ready':
            ready.append(packet['request_id'])
        if len(ready)==5:
            break
    return ready


def command(root, msg):
    action = msg.get('action')
    if (root/'browser-disabled.json').is_file():
        if action=='list':
            return []
        raise web.WebPending('本工作区已关闭网页派发')
    if action=='list':
        return available_requests(root)
    if action not in ('state','claim','arm','bind'):
        raise web.WebPending('不支持的 Chrome 任务操作')
    worker = msg.get('worker_id')
    if not isinstance(worker,str) or not WORKER.fullmatch(worker):
        raise web.WebPending('非法浏览器执行器身份')
    attempt,packet,state,deadline = request_path(root,msg.get('request_id'),action)
    if action=='state':
        return state
    if action=='claim':
        if state not in ('ready','claimed') or time.time()>=deadline:
            raise web.WebPending('任务已经派出或超时，保留原会话')
        account = read_json(root/'gemini-web-rotation.json').get('browser_account','')
        if not ACCOUNT.fullmatch(account):
            raise web.WebPending('浏览器试点没有锁定账号')
        return {**web.claim_browser_pickup(attempt,worker), 'account':account}
    claim = read_json(attempt/'browser-claim.json')
    if claim!={**{key:packet[key] for key in IDENTITY}, 'worker_id':worker}:
        raise web.WebPending('本轮网页派发由另一个执行器领取')
    intent = attempt/'browser-click-intent.json'
    if action=='arm':
        if (state!='claimed' or time.time()>=deadline or msg.get('initial_url')!=HOME
                or msg.get('model_before_submit')!='Neon' or msg.get('task_mode_before_submit') is not True):
            raise web.WebPending('派发未确认处于空白 Neon Task 页面或已经提交')
        job = read_json(attempt/'cloud.json')
        if 'input_snapshot' in job:
            web.verify_live_input(attempt,job)
        with web.rotation_db(root):
            if request_path(root,packet['request_id'],action='arm')[2]!='claimed' or time.time()>=deadline:
                raise web.WebPending('网页提交许可已变更或过期')
            try:
                with intent.open('x',encoding='utf-8') as fp:
                    json.dump(claim,fp)
                    fp.flush()
                    os.fsync(fp.fileno())
            except FileExistsError as exc:
                raise web.WebPending('本轮只能发出一次提交许可') from exc
        return True
    if state not in ('armed','bound') or read_json(intent)!=claim:
        raise web.WebPending('缺少本轮已核实的提交许可')
    task_url = msg.get('task_url')
    if not isinstance(task_url,str) or msg.get('observed_request')!=packet['request_id']:
        raise web.WebPending('新会话没有显示本次任务号')
    proof = {key:packet[key] for key in IDENTITY}
    proof.update(model_before_submit='Neon',task_mode_before_submit=True,task_url=task_url,
                 observed_initial_url=HOME,browser_worker=worker)
    web.accept_browser_start(attempt,proof)
    return True


def serve(root, reader, writer):
    header = reader.read(4)
    if not header:
        return
    if len(header)!=4:
        raise ValueError('Truncated native frame')
    size, = struct.unpack('=I',header)
    if not 0<size<=FRAME_LIMIT:
        raise ValueError('Invalid native frame length')
    raw = reader.read(size)
    if len(raw)!=size:
        raise ValueError('Truncated native message')
    try:
        with redirect_stdout(sys.stderr):
            result = {'ok':True,'result':command(root,json.loads(raw))}
    except (web.WebPending,OSError,ValueError,TypeError,KeyError,AttributeError,sqlite3.Error):
        result = {'ok':False,'error':'浏览器派发未执行，请核对试点队列或已领取的任务'}
    response = json.dumps(result,ensure_ascii=False).encode('utf-8')
    writer.write(struct.pack('=I',len(response)))
    writer.write(response)
    writer.flush()


if __name__=='__main__':
    origin = os.environ.get('QUANT_BROWSER_EXTENSION_ORIGIN')
    if (not origin or not re.fullmatch(r'chrome-extension://[a-p]{32}/',origin)
            or len(sys.argv)<2 or sys.argv[1]!=origin):
        raise SystemExit('Unrecognized Chrome native messaging origin')
    serve(pilot_root(),sys.stdin.buffer,sys.stdout.buffer)

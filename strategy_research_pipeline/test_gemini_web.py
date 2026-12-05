import json
import io
import os
import runpy
import sqlite3
import struct
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import lru_cache
from threading import Barrier
from time import sleep, time

import pytest

import dual_pilot
import gemini_web as web
from v1_handoff import save_json


ROUTE = ('QRWEB-123ABC-PDES', 'https://gemini.google.com/u/0/app/0123456789abcdef')
DIGEST = 'a'*64


def result(task, digest=DIGEST, answer=None):
    payload = dict(task=task, request_sha256=digest, answer=answer or {'valid': True})
    return (json.dumps(payload,ensure_ascii=False)+'\nQRWEB_DONE='+task+'\n').encode('utf-8')


def test_receipt_needs_exact_terminator_and_binding():
    job = dict(request_id='qrw-case', request_sha256=DIGEST)
    assert web.parse_receipt(b'working', job) is None
    assert web.parse_receipt(result('qrw-case'), job) == {'valid': True}
    assert web.parse_receipt(result('qrw-other'), job) is None
    with pytest.raises(web.WebPending, match='绑定'):
        web.parse_receipt(result('qrw-case', 'b'*64), job)
    with pytest.raises(web.WebPending, match='JSON'):
        web.parse_receipt(b'not-json\nQRWEB_DONE=qrw-case', job)


def test_default_provider_and_no_implicit_web(monkeypatch):
    monkeypatch.delenv('QUANT_PILOT_GEMINI_PROVIDER', raising=False)
    monkeypatch.delenv('QUANT_PILOT_GEMINI_MODEL', raising=False)
    assert dual_pilot.gemini_model() == dual_pilot.NEON
    monkeypatch.setenv('QUANT_PILOT_GEMINI_PROVIDER', 'web')
    assert dual_pilot.gemini_model() == web.MODEL
    monkeypatch.setenv('QUANT_PILOT_GEMINI_PROVIDER', 'invalid')
    with pytest.raises(dual_pilot.Pending):
        dual_pilot.gemini_model()


def test_google_client_cold_start_is_shared_by_five_workers(monkeypatch):
    concurrent = Barrier(5)
    initialized = []

    @lru_cache(maxsize=1)
    def slow_client():
        initialized.append(object())
        # Give simultaneous cold callers time to arrive at the cache.
        sleep(.02)
        return initialized[-1]

    monkeypatch.setattr(web,'_google_client',slow_client)
    def open_client(_):
        concurrent.wait(timeout=5)
        return web.google()

    with ThreadPoolExecutor(max_workers=5) as executor:
        clients = list(executor.map(open_client,range(5)))
    assert len(initialized)==1 and all(client is initialized[0] for client in clients)


def test_lanes_are_bound_to_each_candidate_and_phase(tmp_path, monkeypatch):
    monkeypatch.setenv('QUANT_DUAL_ROOT',str(tmp_path))
    monkeypatch.delenv('QUANT_WEB_ROUTES_NAME',raising=False)
    job = tmp_path/'runner'/'jobs'/('f'*64)
    parent = job/'dual-design'
    parent.mkdir(parents=True)
    save_json(tmp_path/'gemini-web-routes.json',{job.name:{'design':dict(zip(('lane','task_url'),ROUTE))}})
    assert web.route(parent,'design-0') == ROUTE
    with pytest.raises(web.WebPending,match='收件通道'):
        web.route(parent,'r1')
    with pytest.raises(ValueError):
        web.route(tmp_path,'design-0')

    duplicate = dict(zip(('lane','task_url'),ROUTE))
    save_json(tmp_path/'gemini-web-routes.json',{job.name:{'design':duplicate,'audit':duplicate}})
    with pytest.raises(web.WebPending, match='各自'):
        web.route(parent,'r1')


def pool_slot(design, audit):
    return {
        'design': {'lane': f'QRWEB-123ABC-{design}', 'task_url': f'https://gemini.google.com/u/0/app/{design.lower()}'},
        'audit': {'lane': f'QRWEB-123ABC-{audit}', 'task_url': f'https://gemini.google.com/app/{audit.lower()}'},
    }


def test_pool_allocates_once_across_concurrent_candidates_and_restart(tmp_path):
    channels = {'a':pool_slot('AD','AA'),'b':pool_slot('BD','BB')}
    save_json(tmp_path/'gemini-web-pool.json',channels)
    with ThreadPoolExecutor(max_workers=6) as pool:
        requests = list(pool.map(lambda sha: web.reserve_channels(tmp_path,sha,{}), ['a'*64,'b'*64]*3))
    assert requests[0]==requests[2]==requests[4]
    assert requests[1]==requests[3]==requests[5]
    assert requests[0]!=requests[1]
    assert {x['audit']['lane'] for x in requests}=={'QRWEB-123ABC-AA','QRWEB-123ABC-BB'}
    with pytest.raises(web.WebPending,match='用尽'):
        web.reserve_channels(tmp_path,'c'*64,{})
    # Replacing or removing a pool entry never rebinds an assigned source.
    save_json(tmp_path/'gemini-web-pool.json',{'c':pool_slot('CD','CC')})
    assert web.reserve_channels(tmp_path,'a'*64,{})==requests[0]
    assert web.reserve_channels(tmp_path,'c'*64,{})==pool_slot('CD','CC')


def test_pool_rejects_duplicate_task_with_alternate_google_path(tmp_path):
    save_json(tmp_path/'gemini-web-pool.json',{'a':pool_slot('AD','AA')})
    fixed = {'z'*64:{'audit':{'lane':'QRWEB-123ABC-ZZ','task_url':'https://gemini.google.com/u/1/app/aa'}}}
    with pytest.raises(web.WebPending,match='重复'):
        web.reserve_channels(tmp_path,'a'*64,fixed)


def test_five_rotating_slots_hold_pending_and_fence_late_result(tmp_path,monkeypatch):
    monkeypatch.setenv('QUANT_DUAL_ROOT',str(tmp_path))
    save_json(tmp_path/'gemini-web-rotation.json',{})
    save_json(tmp_path/'gemini-web-pool.json',{str(i):pool_slot(f'D{i}',f'A{i}') for i in range(5)})
    first_sources = [str(i)*64 for i in range(5)]
    with ThreadPoolExecutor(max_workers=5) as executor:
        leases = list(executor.map(lambda source: web.reserve_channels(tmp_path,source,{}),first_sources))
    assert len({lease['design']['lane'] for lease in leases}) == 5
    second_source = 'f'*64
    with pytest.raises(web.WebPending,match='用尽'):
        web.reserve_channels(tmp_path,second_source,{})

    old = leases[0]['design']
    web.track_request(old['lease_id'],DIGEST)
    assert not web.release_source(tmp_path,first_sources[0])
    web.track_request(old['lease_id'],DIGEST,finished=True)
    assert web.release_source(tmp_path,first_sources[0])
    assert not web.release_source(tmp_path,first_sources[0])

    new = web.reserve_channels(tmp_path,second_source,{})['design']
    assert new['task_url']==old['task_url'] and new['lease_id']!=old['lease_id']
    assert web.parse_receipt(result('qrw-old'),dict(request_id='qrw-new',request_sha256='b'*64)) is None
    with pytest.raises(web.WebPending,match='已回池'):
        web.track_request(old['lease_id'],DIGEST,finished=True)
    with pytest.raises(web.WebPending,match='批次'):
        web.track_request(new['lease_id'],DIGEST)

    parent = tmp_path/'runner'/'jobs'/second_source/'dual-audit'
    parent.mkdir(parents=True)
    with pytest.raises(web.WebPending,match='需要新会话'):
        web.route(parent,'r1')


@pytest.mark.parametrize('outcome', ['v1_fail', 'audit_hold', 'scope_excluded'])
def test_runner_scan_returns_completed_slot_and_wakes_next(tmp_path,monkeypatch,outcome):
    import runner
    monkeypatch.setenv('QUANT_DUAL_ROOT',str(tmp_path))
    monkeypatch.setenv('QUANT_PILOT_GEMINI_PROVIDER','web')
    monkeypatch.setattr(runner,'DUAL_PILOT',True)
    monkeypatch.setattr(runner,'dual_pilot',dual_pilot,raising=False)
    monkeypatch.setattr(runner,'PILOT_DATA',tmp_path)
    monkeypatch.setattr(runner,'INBOX',tmp_path)
    monkeypatch.setattr(runner,'RUNTIME',tmp_path)
    monkeypatch.setattr(runner,'STATE',tmp_path/'queue.sqlite3')
    monkeypatch.setattr(runner,'records',lambda: [])
    monkeypatch.setattr(runner,'received_pdf',lambda p:(p.stem,int(p.stem[0])))
    for digit in '12':
        (tmp_path/(digit*64+'.pdf')).touch()
    save_json(tmp_path/'gemini-web-rotation.json',{})
    save_json(tmp_path/'gemini-web-pool.json',{'one':pool_slot('AD','AA')})
    a,b = '1'*64,'2'*64
    monkeypatch.setattr(runner,'JOBS',tmp_path/'runner'/'jobs')
    with closing(runner.open_queue()) as db:
        runner.scan(db)
        def state(sha):
            return db.execute('SELECT status FROM queue WHERE sha=?',(sha,)).fetchone()[0]
        assert state(a)=='queued' and state(b)=='awaiting_web_channel'
        runner.update(db,a,status=outcome)
        if outcome=='scope_excluded':
            save_json(tmp_path/'scope_exclusions.json',{a:'Fixture excluded from this run'})
        runner.scan(db,active={a})
        assert state(b)=='awaiting_web_channel'
        if outcome=='audit_hold':
            runner.scan(db)
            assert state(b)=='awaiting_web_channel'
            job = runner.JOBS/a
            output = job/'dual-audit'
            output.mkdir(parents=True)
            save_json(output/'facts.json',{'status':'audit_hold'})
            save_json(job/'official_submission.json',{'ledger_path':'daily.csv'})
            save_json(runner.official_score_path(job),{'screening_status':'PASS'})
            (job/'daily.csv').touch()
            monkeypatch.setattr(runner,'assert_scored_book',lambda *args: None)
            monkeypatch.setattr(dual_pilot,'verify_facts',lambda *args: args[-1])
        if outcome in ('audit_hold','scope_excluded'):
            lease = web.reserve_channels(tmp_path,a,{})['audit']['lease_id']
            web.track_request(lease,DIGEST)
            runner.scan(db)
            assert state(b)=='awaiting_web_channel'
            web.track_request(lease,DIGEST,finished=True)
        runner.scan(db)
        assert state(a)==outcome and state(b)=='queued'


def test_browser_spool_requires_fresh_neon_task_and_uses_private_receipt(tmp_path,monkeypatch):
    monkeypatch.setenv('QUANT_DUAL_ROOT',str(tmp_path))
    save_json(tmp_path/'gemini-web-rotation.json',{'browser_fresh':True})
    monkeypatch.setattr(web,'upload_input',lambda name,data:'input-id')
    monkeypatch.setattr(web,'new_output',lambda name:'output-id')
    output_version = '1'
    exports = []
    finished = False
    monkeypatch.setattr(web,'document',lambda doc,name:output_version)
    monkeypatch.setattr(web,'send',lambda *args: pytest.fail('unexpected email'))
    def export(method,url):
        exports.append(output_version)
        return result('qrw-'+DIGEST[:24]) if finished else b''
    monkeypatch.setattr(web,'api',export)

    with ThreadPoolExecutor(max_workers=5) as executor:
        routes = list(executor.map(lambda s: web.reserve_channels(tmp_path,s,{}),[str(i)*64 for i in range(5)]))
    assert len({route['audit']['lane'] for route in routes})==5
    with pytest.raises(web.WebPending,match='用尽'):
        web.reserve_channels(tmp_path,'f'*64,{})
    a = tmp_path/'runner'/'jobs'/('0'*64)/'attempt'
    b = tmp_path/'runner'/'jobs'/('1'*64)/'attempt'
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    task = 'https://gemini.google.com/app/0123456789abcdef'

    def prepare(path, signature):
        route = web.route(path,'r1')
        assert route[1]==web.BROWSER_FRESH
        with pytest.raises(web.WebPending,match='等待浏览器绑定'):
            web.execute(path,'r1',{},signature,'sample',0,route)
        request = web.claim_browser_pickup(path)
        with pytest.raises(web.WebPending,match='已领取'):
            web.claim_browser_pickup(path)
        proof = {key:request[key] for key in ('request_sha256','request_id','lease_id')}
        return route,dict(proof,task_url=task,task_mode_before_submit=True,model_before_submit='Neon')

    route, proof = prepare(a,DIGEST)
    with pytest.raises(web.WebPending,match='缺少'):
        web.accept_browser_start(a,dict(proof,model_before_submit='Hydrogen'))
    web.accept_browser_start(a,proof)
    for _ in range(2):
        with pytest.raises(web.BrowserWaiting,match='合规交稿'):
            web.execute(a,'r1',{},DIGEST,'sample',1200,route,defer_browser=True)
    assert exports==['1']
    output_version = '2'
    finished = True
    _,data,receipt = web.execute(a,'r1',{},DIGEST,'sample',1200,route,defer_browser=True)
    assert exports==['1','2']
    assert data=={'valid':True} and receipt['task_url']==task and receipt['browser_start_sha256']
    _, another = prepare(b,'b'*64)
    with pytest.raises(web.WebPending,match='绑定到其他身份'):
        web.accept_browser_start(b,another)


def test_browser_wait_is_rescheduled_without_consuming_an_attempt(tmp_path,monkeypatch):
    import runner
    monkeypatch.setattr(runner,'DUAL_PILOT',True)
    monkeypatch.setattr(runner,'dual_pilot',dual_pilot,raising=False)
    monkeypatch.setattr(runner,'STATE',tmp_path/'queue.sqlite3')
    monkeypatch.setattr(runner,'JOBS',tmp_path/'jobs')
    monkeypatch.setattr(runner,'summarize',lambda db:None)
    monkeypatch.setattr(runner,'process',lambda db,row:wait_for_task())
    def wait_for_task():
        raise dual_pilot.BrowserWait('fixture existing dispatch')
    with closing(runner.open_queue()) as db:
        db.execute('INSERT INTO queue(sha,original,title,arrived,status) VALUES (?,?,?,?,?)',
                   (DIGEST,'synthetic.pdf','fixture',0,'queued'))
        db.commit()
        row = db.execute('SELECT * FROM queue').fetchone()
        assert runner.process_candidate(row,False)
        state = db.execute('SELECT status,detail,attempts,retry_after FROM queue').fetchone()
        assert tuple(state[:3])==('web_wait','fixture existing dispatch',0)
        assert state['retry_after']>time()
        assert 'web_wait' not in runner.END_STATES


def test_native_browser_bridge_binds_once_after_restart(tmp_path,monkeypatch):
    import browser_bridge as bridge
    import runner
    monkeypatch.setenv('QUANT_DUAL_ROOT',str(tmp_path))
    save_json(tmp_path/'gemini-web-rotation.json',{'browser_fresh':True,'browser_account':'pilot@example.test'})
    created = []
    def make_doc(kind, identifier):
        created.append(kind)
        return identifier
    monkeypatch.setattr(web,'upload_input',lambda name,data:make_doc('input','input-id'))
    monkeypatch.setattr(web,'new_output',lambda name:make_doc('output','output-id'))
    monkeypatch.setattr(web,'send',lambda *args: pytest.fail('unexpected Gmail submission'))
    source = 'f'*64
    parent = tmp_path/'runner'/'jobs'/source/'r1' / DIGEST[:16]
    parent.mkdir(parents=True)
    route = web.route(parent,'r1')
    with pytest.raises(web.BrowserWaiting,match='等待浏览器绑定'):
        web.execute(parent,'r1',{},DIGEST,'sample',1200,route,defer_browser=True)
    req = 'qrw-'+DIGEST[:24]
    save_json(tmp_path/'browser-canary-source.json',{'source_sha256':'0'*64})
    assert bridge.command(tmp_path,{'action':'list'}) == []
    with pytest.raises(web.WebPending,match='仅放行'):
        bridge.command(tmp_path,dict(action='state',request_id=req,worker_id='a'*32))
    save_json(tmp_path/'browser-canary-source.json',{'source_sha256':source})
    assert bridge.command(tmp_path,{'action':'list'}) == [req]

    worker = 'a'*32
    def native(action, **kwargs):
        payload=json.dumps(dict(action=action,request_id=req,worker_id=worker,**kwargs)).encode()
        stream=io.BytesIO()
        bridge.serve(tmp_path,io.BytesIO(struct.pack('=I',len(payload))+payload),stream)
        raw=stream.getvalue()
        assert struct.unpack('=I',raw[:4])[0]==len(raw[4:])
        return json.loads(raw[4:])

    packet=native('claim')['result']
    assert packet['account']=='pilot@example.test' and native('claim')['result']==packet
    assert not bridge.command(tmp_path,{'action':'list'})
    with pytest.raises(web.WebPending,match='已领取'):
        bridge.command(tmp_path,dict(action='claim',request_id=req,worker_id='b'*32))
    assert not native('arm',initial_url=bridge.HOME,model_before_submit='Hydrogen',task_mode_before_submit=True)['ok']
    allowed=dict(initial_url=bridge.HOME,model_before_submit='Neon',task_mode_before_submit=True)
    assert native('arm',**allowed)['result']
    assert not native('arm',**allowed)['ok']
    assert native('state')['result']=='armed'
    assert not web.release_source(tmp_path,source)

    deadline = 1200
    elapsed = time()-deadline-1
    request = parent/'browser-request.json'
    permit = parent/'browser-click-intent.json'
    permit_bytes = permit.read_bytes()
    os.utime(request,(elapsed,elapsed))
    pointer = tmp_path/'browser-requests'/f'{req}.json'
    save_json(pointer,dict(web.read_json(pointer),expires_at=elapsed+deadline))
    with pytest.raises(web.WebPending,match='禁止重发') as expired:
        web.execute(parent,'r1',{},DIGEST,'sample',deadline,route,defer_browser=True)
    assert not isinstance(expired.value,web.BrowserWaiting)
    assert native('state')['result']=='armed'
    assert not native('claim')['ok'] and not native('arm',**allowed)['ok']
    assert not bridge.command(tmp_path,{'action':'list'})

    monkeypatch.setattr(runner,'JOBS',tmp_path/'runner'/'jobs')
    monkeypatch.setattr(runner,'STATE',tmp_path/'runner'/'queue.sqlite3')
    with closing(runner.open_queue()) as db:
        db.execute('INSERT INTO queue(sha,original,title,arrived,status) VALUES (?,?,?,?,?)',
                   (source,'fixture.pdf','fixture',0,'handoff_pending'))
        db.commit()
    with closing(runner.open_queue()) as db:
        assert runner.enqueue_resume(db,source)==parent.parents[1]
        assert tuple(db.execute('SELECT status,attempts FROM queue').fetchone())==('queued',0)

    url='https://gemini.google.com/u/0/app/0123456789abcdef'
    assert not native('bind',task_url=url,observed_request='qrw-'+'f'*24)['ok']
    assert native('bind',task_url=url,observed_request=req)['result']
    assert native('bind',task_url=url,observed_request=req)['result']
    assert native('state')['result']=='bound'

    version, output = '1', b''
    monkeypatch.setattr(web,'document',lambda doc,name:version)
    monkeypatch.setattr(web,'api',lambda method,url:output)
    with pytest.raises(web.BrowserWaiting,match='尚无合规交稿'):
        web.execute(parent,'r1',{},DIGEST,'sample',deadline,route,defer_browser=True)
    version, output = '2', ('{\nQRWEB_DONE='+req+'\n').encode()
    with pytest.raises(web.BrowserWaiting,match='正文尚未写成完整 JSON'):
        web.execute(parent,'r1',{},DIGEST,'sample',deadline,route,defer_browser=True)
    version, output = '3', result(req)
    session,answer,receipt = web.execute(parent,'r1',{},DIGEST,'sample',deadline,route,defer_browser=True)
    assert answer=={'valid':True} and session.endswith('/'+req)
    assert receipt['request_id']==req and receipt['task_url']==url and receipt['document_id']=='output-id'
    web.check_browser_receipt(parent,receipt)
    assert created==['input','output'] and permit.read_bytes()==permit_bytes
    assert not native('arm',**allowed)['ok']
    assert list((tmp_path/'browser-requests').glob('*.json'))==[pointer]

    proof = parent/'browser-start.json'
    os.utime(proof,(elapsed,elapsed))
    original_bind_time = proof.stat().st_mtime_ns
    assert native('bind',task_url=url,observed_request=req)['result']
    assert proof.stat().st_mtime_ns==original_bind_time
    version, output = '4', b''
    with pytest.raises(web.WebPending,match='尚无合规交稿') as expired_output:
        web.execute(parent,'r1',{},DIGEST,'sample',deadline,route,defer_browser=True)
    assert not isinstance(expired_output.value,web.BrowserWaiting)


def test_browser_pending_crosses_parallel_audit_boundary(tmp_path):
    def call(parent,phase,who,prompt,schema,binding,**kw):
        if who=='gemini':
            raise dual_pilot.BrowserWait('fixture paused browser')
        return {'a':'unchanged'}, parent/'codex-receipt.json'
    with pytest.raises(dual_pilot.BrowserWait,match='paused browser'):
        dual_pilot.pair(tmp_path,'r1','probe',{},[],call=call)


def test_send_is_exactly_once_and_ambiguous_is_held(tmp_path,monkeypatch):
    job=dict(request_id='qrw-test',request_sha256=DIGEST,phase='design-0',lane=ROUTE[0],
             input_id='input-file',output_id='output-file')
    monkeypatch.setattr(web,'google',lambda:(None,None,'test@example.com'))
    submitted=[]
    def api(*args):
        submitted.append(args)
        return b'{"id":"confirmed"}'
    monkeypatch.setattr(web,'api',api)
    assert web.send(tmp_path,job)==web.send(tmp_path,job)
    assert len(submitted)==1
    (tmp_path/'gmail.json').unlink()
    with pytest.raises(web.WebPending,match='禁止自动重发'):
        web.send(tmp_path,job)
    assert len(submitted)==1


def test_resume_polls_same_document_without_duplicate_mail(tmp_path,monkeypatch):
    monkeypatch.setattr(web,'google',lambda:(None,None,'test@example.com'))
    uploads=[]
    monkeypatch.setattr(web,'upload_input',lambda name,data:uploads.append((name,data)) or 'input-id')
    monkeypatch.setattr(web,'new_output',lambda name:'output-id')
    monkeypatch.setattr(web,'document',lambda doc,name:'1')
    posts=[]
    ready=False
    def api(method,url,payload=None):
        if method=='POST':
            posts.append(url)
            return b'{"id":"gmail-1"}'
        return result('qrw-'+DIGEST[:24]) if ready else b''
    monkeypatch.setattr(web,'api',api)
    with pytest.raises(web.WebPending,match='尚无合规交稿'):
        web.execute(tmp_path,'design-0',{},DIGEST,'sample',0,ROUTE)
    ready=True
    session,data,cloud=web.execute(tmp_path,'design-0',{},DIGEST,'sample',0,ROUTE)
    assert data=={'valid':True} and cloud['gmail_id']=='gmail-1' and session.startswith(ROUTE[0])
    assert len(uploads)==len(posts)==1
    assert b'[INPUT_END ' in uploads[0][1]


def test_result_can_recover_unconfirmed_post_without_resending(tmp_path,monkeypatch):
    monkeypatch.setattr(web,'google',lambda:(None,None,'test@example.com'))
    monkeypatch.setattr(web,'upload_input',lambda name,data:'input-id')
    monkeypatch.setattr(web,'new_output',lambda name:'output-id')
    monkeypatch.setattr(web,'document',lambda doc,name:'1')
    posted=[]
    ready=False
    def api(method,url,payload=None):
        if method=='POST':
            posted.append(url)
            raise web.ApiIncomplete('fixture did not receive POST reply')
        return result('qrw-'+DIGEST[:24]) if ready else b''
    monkeypatch.setattr(web,'api',api)
    with pytest.raises(web.MailUnconfirmed,match='禁止自动重发'):
        web.execute(tmp_path,'summary',{},DIGEST,'sample',0,ROUTE)
    ready=True
    _,answer,proof=web.execute(tmp_path,'summary',{},DIGEST,'sample',0,ROUTE)
    assert answer=={'valid':True}
    assert proof['gmail_id'] is None and proof['gmail_confirmation']=='bound-result-after-unconfirmed-mail'
    assert len(posted)==1


def test_formal_reclaims_only_owned_or_excluded_terminal_slots(tmp_path, monkeypatch):
    import runner
    monkeypatch.setenv('QUANT_DUAL_ROOT',str(tmp_path))
    monkeypatch.setenv('QUANT_DUAL_PILOT','1')
    monkeypatch.setenv('QUANT_PILOT_GEMINI_PROVIDER','local')
    monkeypatch.setattr(runner,'dual_pilot',dual_pilot,raising=False)
    formal = runpy.run_path(str(web.__file__).replace('gemini_web.py','run_dual_formal.py'))
    reclaim = formal['reclaim_web_slots']
    sources = dict(done='1'*64,active='2'*64,excluded='3'*64,unowned='4'*64)
    with closing(sqlite3.connect(':memory:')) as queue:
        queue.row_factory = sqlite3.Row
        queue.execute('CREATE TABLE queue(sha TEXT PRIMARY KEY,status TEXT)')
        with web.rotation_db(tmp_path) as pool:
            for slot, (name, sha) in enumerate(sources.items(),1):
                queue.execute('INSERT INTO queue VALUES (?,?)',
                              (sha,'web_wait' if name=='active' else 'handoff_pending'))
                pool.execute('INSERT INTO lease(id,source_sha,slot,routes) VALUES (?,?,?,?)',
                             (name,sha,str(slot),json.dumps({'design':dict(lane=f'slot{slot}',task_url=web.BROWSER_FRESH)})))
                pool.execute('INSERT INTO request(signature,lease_id,finished) VALUES (?,?,?)',
                             (sha,name,int(name=='done')))
        reclaim(queue,{sources['done'],sources['active']},{sources['excluded']},sources['active'])
        assert web.assigned_sources(tmp_path) == {sources['active'],sources['unowned']}
        job = tmp_path/'runner'/'jobs'/sources['done']/'dual-design'
        assert web.retired_routes(job,'design-1') == [('slot1',web.BROWSER_FRESH,'done')]
        with web.rotation_db(tmp_path) as pool:
            assert pool.execute('SELECT count(*) FROM request').fetchone() == (4,)
        with pytest.raises(web.WebPending,match='已回池'):
            web.track_request('done',sources['done'],finished=True)

def test_docs_import_only_adds_blank_paragraph_separators():
    wire = b'header\nfirst\n\nsecond\n'
    assert web.same_input(wire,b'header\r\nfirst\r\n\r\n\r\nsecond')
    assert not web.same_input(wire,b'header\n\nfirst\n\nsecond')
    assert not web.same_input(wire,b'header\nfirst\n\nchanged')
    assert not web.same_input(wire,b'header\nfirst\nsecond')

def test_native_command_logging_does_not_corrupt_framed_stdout(tmp_path,monkeypatch,capsys):
    import browser_bridge as bridge
    def fake(*args):
        print("OAuth refresh diagnostic")
        return True
    monkeypatch.setattr(bridge,'command',fake)
    body=b'{"action":"list"}'
    writer=io.BytesIO()
    bridge.serve(tmp_path,io.BytesIO(struct.pack('=I',len(body))+body),writer)
    frame=writer.getvalue()
    assert json.loads(frame[4:])=={'ok':True,'result':True}
    captured=capsys.readouterr()
    assert captured.out=='' and 'OAuth refresh diagnostic' in captured.err

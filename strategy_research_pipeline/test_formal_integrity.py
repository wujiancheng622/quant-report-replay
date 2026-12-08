"""Fault-injection acceptance for the first formal handoff hardening batch."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest

import audit_coverage
import browser_bridge
import dual_pilot as pilot
import formal_publication as publication
import gemini_web as web
import runner
from v1_handoff import digest, read_json, save_json
from test_dual_pilot import fake_worker


def create_job(base, row):
    job = base/(row['retest'] or '.')
    job.mkdir(parents=True,exist_ok=True)
    (job/'source.pdf').write_bytes(b'original')
    save_json(job/'run_state.json',dict(sha=row['sha'],status=row['status'],retest=row['retest']))
    return job


@pytest.fixture
def queue_and_runs(tmp_path):
    rows = dict(sha=sha256(b'original').hexdigest(),retest=None,pending_audit=None,candidate='fixture',
                status='audit_hold',v1='PASS',net_cagr=.1,mdd=.2,mail='not_required',updated='old')
    root = tmp_path/'pilot'
    old = create_job(root,rows)
    (old/'ledger.csv').write_bytes(b'date,nav\n2018-01-01,1\n2024-01-02,2\n')
    save_json(old/'official_submission.json',dict(strategy_id='fixture',ledger_path='ledger.csv'))
    save_json(old/'v1_result.json',dict(screening_status='PASS',cagr=.1,mdd=.2,
                                     inputs=dict(ledger_sha256=digest(old/'ledger.csv'))))
    with closing(sqlite3.connect(':memory:')) as db:
        db.row_factory = sqlite3.Row
        db.execute('CREATE TABLE queue ('+','.join(rows)+')')
        db.execute('INSERT INTO queue VALUES ('+','.join('?' for _ in rows)+')',tuple(rows.values()))
        db.commit()
        runtime = tmp_path/'formal'
        assert publication.reconcile(runtime,db,rows,old,verify=lambda *a:None)['status']=='published'
        new = dict(rows,retest='retest-abc',status='handoff_pending',v1=None,net_cagr=None,mdd=None,updated='new')
        current = create_job(root,new)
        db.execute('UPDATE queue SET '+','.join(key+'=?' for key in rows),tuple(new.values()))
        db.commit()
        yield db,runtime,rows,new,old,current


@pytest.mark.parametrize('fault',('copy','before_pointer','after_pointer'))
def test_publication_crash_retains_single_current_result(queue_and_runs, monkeypatch, fault):
    db,runtime,old,new,_,job = queue_and_runs
    root = publication.directory(runtime,new['sha'])
    before = publication.current_pointer(root)
    copy, commit = publication.copy_snapshot,publication.commit_pointer
    def cut_copy(source,dest,manifest):
        dest.mkdir()
        (dest/'partial.txt').write_bytes(b'incomplete')
        raise SystemExit('fixture power loss')
    def cut_pointer(*args):
        if fault=='after_pointer':
            commit(*args)
        raise SystemExit('fixture power loss')
    with monkeypatch.context() as cut:
        cut.setattr(publication,'copy_snapshot' if fault=='copy' else 'commit_pointer',
                    cut_copy if fault=='copy' else cut_pointer)
        with pytest.raises(SystemExit):
            publication.reconcile(runtime,db,new,job,verify=lambda *a:None)
    if fault=='after_pointer':
        assert not (publication.current_job(runtime,new)/'v1_result.json').exists()
    else:
        assert publication.current_pointer(root)==before
        with pytest.raises(publication.PublicationConflict):
            publication.current_job(runtime,new)
    with monkeypatch.context() as resume:
        if fault!='copy':
            resume.setattr(publication,'copy_snapshot',lambda *a:pytest.fail('valid immutable target already exists'))
        assert publication.reconcile(runtime,db,new,job,verify=lambda *a:None)['status']=='published'
    current = publication.current_job(runtime,new)
    assert not (current/'v1_result.json').exists()
    with pytest.raises(publication.PublicationConflict,match='旧快照'):
        stale = next(root.glob(before['publication']+'.intent.json'))
        publication.commit_pointer(db,root,read_json(stale),before,queue_and_runs[4])
    assert publication.current_job(runtime,new)==current
    previous = root/before['publication']/'snapshot'
    assert not (previous/new['retest']).exists() and read_json(previous/'v1_result.json')['screening_status']=='PASS'


def test_conflicting_publication_never_overwrites_snapshot(queue_and_runs, monkeypatch):
    db,runtime,_,row,_,job = queue_and_runs
    root = publication.directory(runtime,row['sha'])
    generation = publication.token(publication.snapshot_identity(row,job))
    with monkeypatch.context() as cut:
        def stop(*args):
            raise SystemExit('before update')
        cut.setattr(publication,'commit_pointer',stop)
        with pytest.raises(SystemExit):
            publication.reconcile(runtime,db,row,job,verify=lambda *a:None)
    broken = root/generation/'snapshot'/'source.pdf'
    broken.write_bytes(b'changed')
    status = publication.reconcile(runtime,db,row,job,verify=lambda *a:None)
    assert status['status']=='publication_hold' and broken.read_bytes()==b'changed'
    assert read_json(root/'current.json')['publication']!=generation


@pytest.fixture
def cloud_fixture(monkeypatch):
    with TemporaryDirectory(prefix="qrweb-") as folder:
        tmp_path = Path(folder)
        for key, value in (('QUANT_DUAL_ROOT',str(tmp_path)),('QUANT_PILOT_GEMINI_PROVIDER','web'),
                           ('QUANT_PILOT_DEFER_BROWSER','1')):
            monkeypatch.setenv(key,value)
        save_json(tmp_path/'gemini-web-rotation.json',dict(browser_fresh=True,browser_account='isolated@example.test'))
        created, contents, versions = [],{},{}
        def create(name, body=b''):
            doc = f'fixture-doc-{len(created)}'
            created.append(doc)
            versions[doc] = '1'
            contents[doc] = body
            return doc
        def export(method,url):
            assert method=='GET'
            return contents[url.split('/')[-2]]
        monkeypatch.setattr(web,'upload_input',create)
        monkeypatch.setattr(web,'new_output',create)
        monkeypatch.setattr(web,'document',lambda doc,name:versions[doc])
        monkeypatch.setattr(web,'docs_revision',lambda job:versions[job['input_id']])
        monkeypatch.setattr(web,'api',export)
        parent = tmp_path/'runner'/'jobs'/('c'*64)/'dual-design'
        parent.mkdir(parents=True)
        schema = pilot.obj(value=pilot.STRING)

        def start(folder=parent,instruction='frozen text',contract=schema):
            return pilot.dispatch(folder,'design-0','gemini',instruction,contract,['frozen source'])

        def prepare():
            with pytest.raises(pilot.BrowserWait):
                start()
            attempt = next(parent.glob('design-0-gemini-*/*/cloud.json')).parent
            cloud = read_json(attempt/'cloud.json')
            msg = dict(request_id=cloud['request_id'],worker_id='a'*32)
            browser_bridge.command(tmp_path,dict(msg,action='claim'))
            allowed = dict(msg,action='arm',initial_url=browser_bridge.HOME,
                           model_before_submit='Neon',task_mode_before_submit=True)
            browser_bridge.command(tmp_path,allowed)
            return attempt,cloud,msg
        yield SimpleNamespace(parent=parent,start=start,prepare=prepare,created=created,contents=contents,
                               versions=versions,root=tmp_path)


def bind_reply(fixture, cloud, msg, malformed=False):
    browser_bridge.command(fixture.root,dict(msg,action='bind',observed_request=msg['request_id'],
                          task_url='https://gemini.google.com/u/0/app/0123456789abcdef'))
    body = json.dumps(dict(task=cloud['request_id'],request_sha256=cloud['request_sha256'],answer=dict(value='done')))
    raw = ((body[:-1] if malformed else body)+'\nQRWEB_DONE='+cloud['request_id']+'\n').encode()
    fixture.contents[cloud['output_id']] = raw
    fixture.versions[cloud['output_id']] = '2'
    return raw


def test_armed_phase_never_implicit_redispatches(cloud_fixture,monkeypatch):
    fixture = cloud_fixture
    attempt,cloud,msg = fixture.prepare()
    permit = (attempt/'browser-click-intent.json').read_bytes()
    with pytest.raises(pilot.BrowserWait):
        fixture.start()
    with pytest.raises(pilot.RecoveryHold):
        fixture.start(instruction='edited')
    with pytest.raises(pilot.RecoveryHold):
        fixture.start(contract=pilot.obj(other=pilot.STRING))
    with monkeypatch.context() as changed:
        changed.setenv('QUANT_PILOT_GEMINI_PROVIDER','local')
        with pytest.raises(pilot.BrowserWait):
            fixture.start()
    monkeypatch.setenv('QUANT_PILOT_NO_NEW_WEB_DISPATCH','1')
    with pytest.raises(pilot.BrowserWait):
        fixture.start()
    assert len(fixture.created)==2 and (attempt/'browser-click-intent.json').read_bytes()==permit
    assert browser_bridge.command(fixture.root,dict(msg,action='state'))=='armed'


def test_remote_input_changed_after_arm_is_not_admitted(cloud_fixture):
    fixture = cloud_fixture
    attempt,cloud,msg = fixture.prepare()
    raw = bind_reply(fixture,cloud,msg)
    # Exact original bytes with a changed Google version still fail the freeze.
    fixture.versions[cloud['input_id']] = '2'
    with pytest.raises(pilot.RecoveryHold,match='已改版'):
        fixture.start()
    assert (attempt/'stdout-unverified.txt').read_bytes()==raw
    assert not (attempt.parent/'receipt.json').exists() and len(fixture.created)==2


def test_web_repair_can_be_verified_offline_after_restart(cloud_fixture,monkeypatch):
    fixture = cloud_fixture
    attempt,cloud,msg = fixture.prepare()
    raw = bind_reply(fixture,cloud,msg,malformed=True)
    save_json(attempt/'transport-repair.json',dict(kind='append_outer_closing_brace',
                                                raw_sha256=sha256(raw).hexdigest()))
    expected,receipt = fixture.start()
    assert expected=={'value':'done'}
    monkeypatch.setattr(web,'api',lambda *a:pytest.fail('accepted history is verified offline'))
    assert fixture.start()==(expected,receipt)
    assert (attempt/'stdout.txt').read_bytes()==raw
    (attempt/'transport-repaired-output.txt').write_bytes(b'tampered')
    with pytest.raises(pilot.RecoveryHold,match='受控转换'):
        fixture.start()


def test_valid_new_run_has_distinct_identity_without_advancing_old_result(cloud_fixture):
    fixture = cloud_fixture
    attempt,cloud,msg = fixture.prepare()
    newer = fixture.parent.parent/'retest-next'/'dual-design'
    newer.mkdir(parents=True)
    with pytest.raises(pilot.BrowserWait):
        fixture.start(folder=newer)
    known = [read_json(path)['request_id'] for path in newer.glob('*/**/cloud.json')]
    assert len(known)==1 and known[0]!=cloud['request_id']
    bind_reply(fixture,cloud,msg)
    assert fixture.start()[0]=={'value':'done'}
    assert not list(newer.glob('*/receipt.json'))


@pytest.fixture
def audit_fixture(tmp_path,monkeypatch):
    job = tmp_path/'audit-job'
    job.mkdir()
    output = job/'dual-audit'
    output.mkdir()
    (job/'source.pdf').write_bytes(b'synthetic')
    pages = {i:f'--- PDF 第 {i} 页 ---\n'+(f'page {i} '+('x'*60)+'\n')*22 for i in range(1,81)}
    (job/'source.txt').write_text(''.join(pages.values()),encoding='utf-8')
    rules = {field:dict(kind='paper' if field=='execution' else 'assumption',rule='fixture',basis='fixture')
             for field in pilot.RULE_FIELDS}
    save_json(job/'protocol.json',dict(rule_contract=rules,source_kind='original'))
    design = job/'dual-design'
    design.mkdir()
    save_json(design/'design_spec.json',dict(rule_contract=rules,source_kind='original',
              handoff=dict(original_pages={field:([17] if field=='execution' else []) for field in rules})))
    save_json(design/'approved.json',dict(source_sha256=digest(job/'source.pdf'),
                                         design_sha256=digest(design/'design_spec.json')))
    replay = job/'replay.py'
    replay.write_text(('# '+('x'*80)+'\n')*500+'def critical_execution():\n    return 1\n',encoding='utf-8')
    save_json(job/'replay_seal.json',dict(files={replay.name:digest(replay)}))
    save_json(job/'replay_inputs.json',dict(entrypoint=replay.name))
    save_json(job/'account_validation.json',dict(synthetic=True))
    ledger = job/'ledger.csv'
    ledger.write_bytes(b'date,nav\n2020-01-02,1\n2020-01-03,2\n')
    submission = job/'official_submission.json'
    save_json(submission,dict(ledger_path=ledger.name,equity_column='nav',date_column='date'))
    skills=tmp_path/'skills'
    for name in ('quant-overfit-gate/SKILL.md','quant-overfit-audit/references/rules-core.md','bayesian-quant-thinking/SKILL.md'):
        path = skills/name
        path.parent.mkdir(parents=True)
        path.write_text('fixture skill',encoding='utf-8')
    monkeypatch.setattr(runner,'SKILLS',skills)
    monkeypatch.setattr(runner,'assert_scored_book',lambda *args:None)
    return SimpleNamespace(job=job,output=output,pages=pages,ledger=ledger,submission=submission,
                           score=dict(screening_status='PASS',cagr=.1,mdd=.2,inputs={}))


def test_compact_audit_delivers_relevant_pages_and_complete_code(audit_fixture):
    f = audit_fixture
    packet = runner.extract_audit_packet(f.job,f.ledger,f.output,blind=True,compact=True)
    receipt = {i['artifact']:i for i in read_json(f.output/'audit_packet_receipt.json')}
    assert receipt['source.txt']['coverage']['pages']==[17] and 'def critical_execution()' in packet
    manifest = f.output/'audit-coverage.json'
    record = read_json(manifest)
    assert 'source.txt' in record['requirements'] and runner.check_audit_coverage(f.job,f.ledger,f.output)==digest(manifest)
    record['requirements']['source.txt']['pages'] = []
    save_json(manifest,record)
    with pytest.raises(audit_coverage.MissingCoverage):
        runner.check_audit_coverage(f.job,f.ledger,f.output)


def test_oversized_required_page_holds_before_any_model_call(audit_fixture,monkeypatch):
    f = audit_fixture
    f.pages[17] = '--- PDF 第 17 页 ---\n'+('x'*160000)+'\n'
    (f.job/'source.txt').write_text(''.join(f.pages.values()),encoding='utf-8')
    monkeypatch.setattr(runner,'DUAL_PILOT',True)
    monkeypatch.setattr(runner,'dual_pilot',pilot,raising=False)
    monkeypatch.setattr(pilot,'pair',lambda *a,**k:pytest.fail('missing coverage must not be submitted'))
    status,*_ = runner.run_independent_audit(f.job,f.submission,f.ledger,f.score,f.job)
    assert status=='audit_hold' and (f.output/'coverage-hold.json').is_file()
    assert not (f.output/'facts.json').exists()


@pytest.mark.parametrize('legacy', (False, True))
def test_r2_loss_blocks_reverification_and_recovers_exact_bytes(audit_fixture,monkeypatch,legacy):
    f = audit_fixture
    monkeypatch.setenv('QUANT_PILOT_GEMINI_PROVIDER','local')
    if legacy:
        save_json(f.job/'previous_dispatch.json', {})
    ref = dict(file='protocol.json',location='field:rule_contract')
    called = []
    def respond(who, phase, work, wire, stdout, stderr):
        called.append((who,phase))
        if phase=='r1':
            binding = read_json(work/'dispatch.json')['binding']
            value = dict(summary='fixture',key_evidence_complete=True,
                         evidence_tail=pilot.token(['evidence-tail',binding])[:20],
                         validation_timeline=dict(evaluation_use='no_selection',first_evaluation_signal=None,
                                                  last_selection_signal=None,target='none',
                                                  last_training_label_observation=None,references=[ref]),
                         numbers={key:dict(value=None,basis='fixture evidence') for key in runner.AUDIT_NUMBERS},
                         checks=[dict(id=key,status='pass',severity='none',actual_violation='no',
                                      evidence='fixture no violation',references=[ref])
                                 for key in sorted(runner.RULE_IDS)])
            if who=='gemini':
                next(item for item in value['checks'] if item['id']=='QG-04').update(
                    status='hit',severity='P0',actual_violation='yes')
        else:
            value = dict(verdicts=[dict(finding_id='QG-04',assessment='dismissed',
                                       evidence='fixture rebuttal',references=[ref])],late_p0=[])
        session = f'{who}-{phase}'
        if who=='gemini':
            events = [dict(event='result',result=dict(status='SUCCESS',conversation_id=session,
                                                     structured_output=value))]
            if not legacy:
                events.insert(0, dict(event='init', init=dict(model=pilot.NEON)))
        else:
            events = [dict(type='thread.started',thread_id=session),dict(type='item.completed',
                      item=dict(type='agent_message',text=json.dumps(value))),dict(type='turn.completed')]
        stdout.write(''.join(json.dumps(event)+'\n' for event in events).encode())
        return 0
    fake_worker(monkeypatch, respond)
    simulate = runner.simulation_from_evidence
    def with_note(*args):
        result = simulate(*args)
        return {**result, 'notes': [*result['notes'], ('风险备注', '保留在裁决中')]}

    monkeypatch.setattr(runner, 'simulation_from_evidence', with_note)
    facts = pilot.dual_audit(f.job,f.submission,f.ledger,f.score,f.output,compact=True)
    written = read_json(f.output/'facts.json')
    assert pilot.verify_facts(f.job,f.ledger,f.score,f.output,facts) == pilot.verify_facts(
        f.job,f.ledger,f.score,f.output,written)
    assert facts['status']=='passed' and len(called)==4
    assert pilot.verify_facts(f.job,f.ledger,f.score,f.output,facts)['status']=='passed'
    receipt = f.output/facts['r2']['gemini']['file']
    stdout = receipt.parent/read_json(receipt)['attempt']/'stdout.txt'
    original = stdout.read_bytes()
    stdout.unlink()
    with pytest.raises(pilot.RecoveryHold,match='原始派发或回执'):
        pilot.verify_facts(f.job,f.ledger,f.score,f.output,facts)
    stdout.write_bytes(original)
    assert pilot.verify_facts(f.job,f.ledger,f.score,f.output,facts)['status']=='passed' and len(called)==4
    if not legacy:
        for phase in ('r1', 'r2'):
            proof = facts[phase]['gemini']
            receipt = f.output/proof['file']
            record = read_json(receipt)
            dispatch = receipt.parent/record['attempt']/'dispatch.json'
            issued = read_json(dispatch)
            for edited, edited_dispatch in ((record, dict(issued, protocol_version=1)),
                                             ({k:v for k,v in record.items() if k != 'protocol_version'},
                                              {k:v for k,v in issued.items() if k != 'protocol_version'})):
                save_json(receipt, edited)
                save_json(dispatch, edited_dispatch)
                proof['sha256'] = digest(receipt)
                with pytest.raises(pilot.RecoveryHold, match='协议版本'):
                    pilot.verify_facts(f.job,f.ledger,f.score,f.output,facts)
            save_json(receipt, record)
            save_json(dispatch, issued)
            proof['sha256'] = digest(receipt)


def test_automatic_wait_stops_without_releasing_original_request(tmp_path,monkeypatch):
    monkeypatch.setattr(runner,'JOBS',tmp_path/'jobs')
    monkeypatch.setattr(runner,'STATE',tmp_path/'queue.sqlite3')
    monkeypatch.setattr(runner,'DUAL_PILOT',True)
    sha = 'f'*64
    with closing(runner.open_queue()) as db:
        db.execute('INSERT INTO queue(sha,original,title,arrived,status) VALUES (?,?,?,?,?)',
                   (sha,'fixture.pdf','fixture',0,'queued'))
        db.commit()
        row = db.execute('SELECT * FROM queue').fetchone()
        runner.bounded_wait(db,row,'stalled','web_wait',20,now=100)
        runner.bounded_wait(db,row,'still waiting','web_wait',20,now=105)
        assert read_json(runner.job_directory(row)/'recovery-wait.json')['first_wait']==100
        runner.bounded_wait(db,row,'unknown submission','web_wait',20,now=100+runner.HANDOFF_WAIT_SECONDS)
        assert db.execute('SELECT status FROM queue').fetchone()[0]=='recovery_hold'
        assert (runner.job_directory(row)/'recovery-hold.json').is_file()


def test_publication_detects_source_mutation_during_copy(queue_and_runs,monkeypatch):
    db,runtime,_,row,_,job = queue_and_runs
    root = publication.directory(runtime,row['sha'])
    previous = publication.current_pointer(root)
    (job/'protocol.json').write_bytes(b'first version')
    copy = publication.copy_snapshot
    def mutate(source,staging,manifest):
        (source/'protocol.json').write_bytes(b'changed during copy')
        copy(source,staging,manifest)
    monkeypatch.setattr(publication,'copy_snapshot',mutate)
    result = publication.reconcile(runtime,db,row,job,verify=lambda *a:None)
    assert result['status']=='publication_hold'
    assert publication.current_pointer(root)==previous


def test_old_armed_task_migrates_without_faking_input_proof(cloud_fixture):
    fixture = cloud_fixture
    phase = 'design-0'
    schema = pilot.obj(value=pilot.STRING)
    route = web.route(fixture.parent,phase)
    fields = [web.TRANSPORT,phase,'gemini',web.MODEL,None,'frozen text',schema,['frozen source'],[],route]
    signature = pilot.token(fields)
    attempt = fixture.parent/f'{phase}-gemini-{signature[:20]}'/signature[:16]
    attempt.mkdir(parents=True)
    save_json(attempt/'dispatch.json',dict(request_sha256=signature,model=web.MODEL,effort=None,
                                          binding=['frozen source'],skills={}))
    with pytest.raises(web.BrowserWaiting):
        web.execute(attempt,phase,schema,signature,'frozen text',1200,route,defer_browser=True)
    cloud = read_json(attempt/'cloud.json')
    msg = dict(request_id=cloud['request_id'],worker_id='a'*32)
    browser_bridge.command(fixture.root,dict(msg,action='claim'))
    browser_bridge.command(fixture.root,dict(msg,action='arm',initial_url=browser_bridge.HOME,
                                            model_before_submit='Neon',task_mode_before_submit=True))
    original = {name:digest(attempt/name) for name in
                ('wire.bin','cloud.json','browser-request.json','browser-click-intent.json')}
    with pytest.raises(pilot.BrowserWait):
        fixture.start()
    migrated = read_json(fixture.parent/'.design-0-gemini-current.json')
    assert migrated['signature']==signature and migrated['version']==0
    assert {name:digest(attempt/name) for name in original}==original
    raw = bind_reply(fixture,cloud,msg)
    with pytest.raises(pilot.RecoveryHold,match='没有派发时的远端输入版本'):
        fixture.start()
    assert len(fixture.created)==2 and (attempt/'stdout-unverified.txt').read_bytes()==raw
    assert not (attempt/'input-export.bin').exists()


def test_failed_terminal_export_does_not_stop_next_ready_candidate(tmp_path,monkeypatch):
    import runpy

    pilot_root = tmp_path/'workspace'
    pilot_root.mkdir()
    project = tmp_path/'project'
    runtime = project/'strategy_research_pipeline'/'runtime'
    runtime.mkdir(parents=True)
    jobs = pilot_root/'runner'/'jobs'
    first = sha256(b'original').hexdigest()
    second = '2'*64
    create_job(jobs/first,dict(sha=first,status='handoff_pending',retest=None))
    save_json(pilot_root/'formal-local-owned.json',dict(provider='local',sha256=[first,second]))
    for key, value in (('QUANT_DUAL_ROOT',str(pilot_root)),('QUANT_FORMAL_ROOT',str(project)),
                       ('QUANT_DUAL_PILOT','1'),('QUANT_PILOT_GEMINI_PROVIDER','local')):
        monkeypatch.setenv(key,value)
    monkeypatch.setattr(runner,'dual_pilot',pilot,raising=False)
    monkeypatch.setattr(runner,'STATE',runtime/'queue.sqlite3')
    monkeypatch.setattr(runner,'JOBS',jobs)
    monkeypatch.setattr(runner,'INBOX',project/'empty-inbox')
    monkeypatch.setattr(runner,'emit',lambda msg:None)
    calls = []

    def candidate(row, source_only):
        calls.append(row['sha'])
        (runtime/'STOP').touch()
    def fail_copy(*args):
        raise PermissionError('fixture denied')
    monkeypatch.setattr(runner,'process_candidate',candidate)
    monkeypatch.setattr(publication,'copy_snapshot',fail_copy)
    with closing(runner.open_queue()) as db:
        db.executemany('INSERT INTO queue(sha,original,title,arrived,status) VALUES (?,?,?,?,?)',
                       [(first,'first.pdf','A',0,'handoff_pending'),(second,'second.pdf','B',1,'queued')])
        db.commit()
    runpy.run_path(str(Path(runner.__file__).with_name('run_dual_formal.py')))['work']()
    assert calls==[second]
    state = read_json(pilot_root/'formal-local-state.json')
    assert state['publication'][first]['status']=='publication_wait'
    assert state['queue'][first]=='handoff_pending'

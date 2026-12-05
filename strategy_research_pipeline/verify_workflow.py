"""Read-only, cross-stage reconciliation of the inbox, current runs and their receipts."""

from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
import math
from pathlib import Path
import sqlite3

import formal_publication
import runner


AUDIT_STATES = {'passed':'approved', 'audit_hold':'pending', 'audit_rejected':'rejected'}
FAIL_STATES = {'v1_fail','v1_fail_review'}


def check_audit(job, row, score, counters, reviews):
    work = runner.current_audit_directory(job)
    output = work / 'dual-audit'
    if (output/'facts.json').is_file():
        import dual_pilot
        facts = runner.read_json(output/'facts.json')
        _, ledger, _ = dual_pilot.historical_inputs(job)
        if dual_pilot.verify_facts(job,ledger,score,output,facts)['status'] != row['status']:
            raise ValueError('双审准入与队列状态不符')
        counters['dual_audits_rechecked'] += 1
        return
    report = runner.inside(work,'audit.md')
    if not report.stat().st_size:
        raise ValueError('独审报告为空')
    if row['status']=='audit_uncertain':
        uncertain = runner.read_json(runner.inside(work,'audit_uncertain.json'))
        if uncertain.get('status')!='audit_uncertain' or not uncertain.get('reason'):
            raise ValueError('审计不确定缺结案依据')
        counters['audits_uncertain'] += 1
    elif work!=job and not (work/'simulation_decision.json').is_file():
        precheck = runner.read_json(runner.inside(work,'reaudit_outcome.json'))
        request = runner.read_json(runner.inside(work,'reaudit_request.json'))
        if (precheck.get('status')!=row['status'] or row['status'] not in ('audit_rejected','audit_hold')
                or request.get('score_sha256')!=runner.digest(runner.official_score_path(job))):
            raise ValueError('补审前的待核或账务错误结论与本次成绩不符')
        reviews.append('补审停在账务复核，本次尚无新的 22 项模型结论')
    else:
        decision = runner.read_json(runner.inside(work,'simulation_decision.json'))
        manifest = runner.read_json(runner.inside(job,'official_submission.json'))
        ledger = runner.inside(job,manifest['ledger_path'])
        if (decision.get('outcome')!=AUDIT_STATES.get(row['status'])
                or decision.get('v1_ledger_sha256')!=runner.digest(ledger)
                or decision['outcome']=='approved' and (decision.get('hard') or decision.get('pending'))):
            raise ValueError('模拟准入与本轮账本或队列结论不符')
        audit_file = next((f for f in work.glob('audit*decision.json')
                           if runner.digest(f)==decision.get('audit_sha256')),None)
        if audit_file is None or not runner.complete_audit_record(runner.read_json(audit_file)):
            raise ValueError('缺与本轮准入指纹一致的独审 22 项')
        phase = audit_file.name.removesuffix('_decision.json')
        dispatch = runner.read_json(runner.inside(work,f'{phase}_dispatch.json'))
        if not dispatch.get('sha256') or not runner.audit_response_matches(work,phase,dispatch,audit_file):
            raise ValueError('独审结论与独立会话的实际返回无法互证')
        packet = work/'audit_packet.txt'
        if packet.is_file():
            raw = packet.read_bytes()
            # Earlier Windows writers expanded LF once, including LF inside CSV CRLF.
            if not any(sha256(body).hexdigest()==dispatch['sha256'] for body in (raw,raw.replace(b'\r\n',b'\n'))):
                raise ValueError('保存的独审材料与实际派发的指纹不符')
        else:
            reviews.append('旧独审保留了派发及材料清单，未保存当次完整文本包')
        if decision.get('policy') in (runner.SIMULATION_POLICY,'paper-observation-v3'):
            receipt = runner.read_json(runner.inside(work,'audit_packet_receipt.json'))
            artifacts = {item['artifact']:item['coverage'] for item in receipt}
            recalculated = runner.simulation_from_evidence(job,ledger,score,work,runner.read_json(audit_file),artifacts)
            if decision['policy']==runner.SIMULATION_POLICY:
                for key in ('outcome','hard','pending','program_gaps'):
                    if decision.get(key)!=json.loads(json.dumps(recalculated.get(key))):
                        raise ValueError(f'本轮模拟准入的 {key} 与实际交接证据不符')
            elif recalculated['outcome']!=decision['outcome']:
                reviews.append('原版本准入与现行规则对相同材料的复核不同，保留两次口径')
            counters['gate_outcomes_rechecked'] += 1
        else:
            counters['earlier_gate_policy_retained'] += 1
        counters['audits_with_22_checks'] += 1
        counters['simulation_'+decision['outcome']] += 1

    notification = runner.notification_status(row)
    if notification=='SMTP_ACCEPTED':
        counters['smtp_accepted_for_this_report'] += 1
    elif notification=='not_required':
        raise ValueError('正式 PASS 已结案，缺本次报告的通知处置')
    else:
        counters['other_notification_states'] += 1
        reviews.append(f'本次报告通知为 {notification}')


def check_row(row, received, catalog, origins, counters, reviews):
    sha = row['sha']
    job = runner.job_directory(row)
    if not runner.DUAL_PILOT:
        try:
            job = formal_publication.current_job(runner.RUNTIME,row) or job
        except formal_publication.PublicationConflict:
            if row['status'] not in runner.END_STATES:
                reviews.append('当前运行尚未发布；历史结果仍属于原运行')
                return
            raise
    source = job/'source.pdf'
    if source.is_file():
        if runner.digest(source)!=sha:
            raise ValueError('研究目录原件与收件指纹不符')
    elif sha not in received:
        archive = Path(row['archived'] or row['original'])
        if not archive.is_file() or runner.digest(archive)!=sha:
            reviews.append('当前未定位到指纹一致的原件')
    if (job/'document'/'manifest.json').is_file():
        runner.verify_bundle(job/'document',sha)
        counters['verified_document_bundles'] += 1
    if (job/runner.managed_replay.BOOK).is_dir():
        runner.managed_replay.published(job)
        counters['verified_program_replays'] += 1
    record = catalog.get(row['candidate'])
    if row['candidate'] and (not record or record.get('pdf_sha256')!=sha):
        raise ValueError('队列候选与来源台账的文件指纹不一致')
    if record and sha not in origins:
        owner = record.get('derived_from') or record['id']
        with closing(sqlite3.connect(runner.DB_PATH.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            history = db.execute('select record_json from history where entry_id=?',(owner,))
            previous = any(json.loads(item[0]).get('pdf_sha256')==sha for item in history)
        if previous:
            counters['origin_verified_in_catalog_history'] += 1
        else:
            reviews.append('来源台账未找到此文件版本的原文记录')

    score_path = runner.official_score_path(job)
    if not row['v1']:
        if row['status'] in {*FAIL_STATES,*AUDIT_STATES,'audit_uncertain'}:
            raise ValueError('V1 结案状态缺正式成绩')
        if score_path.is_file():
            reviews.append('发现评分文件，本轮队列尚未确认正式成绩')
        return
    if row['v1'] not in ('PASS','FAIL'):
        raise ValueError('队列正式成绩字段无效')
    submission = runner.inside(job,'official_submission.json')
    manifest = runner.read_json(submission)
    ledger = runner.inside(job,manifest['ledger_path'])
    score = runner.read_json(runner.inside(job,score_path.name))
    if not score.get('inputs'):
        runner.verify_values(runner.BENCHMARK,manifest,ledger,score)
        counters['historical_score_without_input_hashes'] += 1
        reviews.append('旧成绩数值已按当时版本核对，缺当年输入指纹')
    else:
        runner.assert_scored_book(job,submission,ledger,score)
        counters['score_and_inputs_verified'] += 1
    if (score['screening_status']!=row['v1'] or manifest['strategy_id']!=row['candidate']
            or not math.isclose(score['cagr'],row['net_cagr'],rel_tol=1e-12,abs_tol=1e-12)
            or not math.isclose(score['mdd'],row['mdd'],rel_tol=1e-12,abs_tol=1e-12)):
        raise ValueError('队列候选、成绩或指标与正式文件不一致')
    _,dates = runner.ledger_rows(ledger,manifest)
    if not dates.equals(runner.mainland_sessions(runner.RUNTIME/'market_calendar.json',dates[0],dates[-1])):
        raise ValueError('正式净值缺交易日或包含非交易日')
    grade = row['v1']
    counters['numeric_'+grade.lower()] += 1
    if row['status'] not in runner.END_STATES:
        reviews.append('正式成绩已产生，任务仍在交接')
        return
    if row['status'] in ('run_failed','handoff_pending','recovery_hold','postprocess_hold'):
        reviews.append('成绩保留，后续流程停在执行或交接异常')
        return
    run_id = runner.research_run_id(row)
    run = next((item for item in record.get('research_runs',[]) if item.get('run_id')==run_id),{}) if record else {}
    checkpoints = run.get('checkpoints',{})
    if grade=='FAIL':
        pending = score.get('evidence_status')=='pending'
        if (row['status']!=('v1_fail_review' if pending else 'v1_fail')
                or checkpoints.get('screen',{}).get('outcome')!=('blocked' if pending else 'stop')):
            raise ValueError('正式 FAIL、证据状态与研究台账结案不一致')
    else:
        if row['status'] not in (*AUDIT_STATES,'audit_uncertain') or checkpoints.get('screen',{}).get('outcome')!='pass':
            raise ValueError('正式 PASS 已停在独审以外的状态，或台账缺送审记录')
        check_audit(job,row,score,counters,reviews)


def check_earlier_runs(row, counters, reviews):
    base = runner.JOBS/row['sha']
    current = runner.job_directory(row)
    for job in (base,*base.glob('retest-*')):
        if job==current or not job.is_dir() or job.is_symlink():
            continue
        score_file = runner.official_score_path(job)
        if not score_file.is_file():
            continue
        submission = runner.inside(job,'official_submission.json')
        manifest = runner.read_json(submission)
        ledger = runner.inside(job,manifest['ledger_path'])
        score = runner.read_json(score_file)
        if score.get('inputs'):
            runner.assert_scored_book(job,submission,ledger,score)
        else:
            runner.verify_values(runner.BENCHMARK,manifest,ledger,score)
            counters['earlier_scores_without_input_hashes'] += 1
        grade = score['screening_status']
        counters['earlier_run_'+grade.lower()] += 1
        if score_file.name=='v1_result_verified.json' and (job/'v1_result.json').is_file():
            counters['earlier_corrected_results_used'] += 1
        if grade=='PASS':
            state = runner.read_json(runner.inside(job,'run_state.json'))
            audit = runner.current_audit_directory(job)
            mail = runner.read_json(audit/'mail_state.json') if (audit/'mail_state.json').is_file() else {}
            saved = {**dict(row), 'candidate':manifest['strategy_id'], 'status':state['status'],
                     'retest':None if job==base else job.name, 'mail':mail.get('status','not_required')}
            if saved['status'] not in (*AUDIT_STATES,'audit_uncertain'):
                reviews.append(f'历史运行 {job.name} 的正式 PASS 缺已完成的独审处置')
            else:
                prior_counts = Counter()
                check_audit(job,saved,score,prior_counts,reviews)
                counters.update({'earlier_'+k:v for k,v in prior_counts.items()})


def reconcile():
    counters = Counter()
    errors, reviews = [], []
    catalog = {r['id']:r for r in runner.records()}
    origins = {r.get('pdf_sha256') for r in catalog.values() if not r.get('derived_from') and not r.get('same_as')}
    received = set()
    for file in runner.INBOX.glob('*.pdf'):
        ready = runner.received_pdf(file)
        if ready:
            received.add(ready[0])
            counters['complete_inbox_files'] += 1
        else:
            counters['inbox_files_not_ready'] += 1
    counters['distinct_inbox_pdfs'] = len(received)
    with closing(sqlite3.connect(runner.STATE.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute('select * from queue order by sha').fetchall()
        counters['queue_documents'] = len(rows)
        inspected = []
        for row in rows:
            counts = Counter()
            notes = []
            error = None
            try:
                check_row(row,received,catalog,origins,counts,notes)
                check_earlier_runs(row,counts,notes)
            except (OSError,ValueError,TypeError,KeyError,AttributeError,IndexError) as exc:
                error = f'{type(exc).__name__} {runner.safe_text(exc)}'
            inspected.append((row,counts,notes,error))
        latest = {r['sha']:r for r in db.execute('select * from queue')}
        for row,counts,notes,error in inspected:
            if latest.get(row['sha'])!=row:
                counters['changed_during_check'] += 1
                continue
            counters.update(counts)
            if error:
                errors.append(dict(sha=row['sha'],status=row['status'],detail=error))
            if notes:
                reviews.append(dict(sha=row['sha'],status=row['status'],items=notes))
        registered = set(latest)
        for sha in sorted(received-registered):
            reviews.append(dict(sha=sha,status='inbox',items=['完整原件仍待后台登记']))
        counters['inbox_fingerprints_in_queue'] = len(received & registered)
    return dict(checked_at=runner.local_now().isoformat(timespec='seconds'),counts=dict(counters),
                errors=errors,review=reviews)


if __name__=='__main__':
    result = reconcile()
    print(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False))
    raise SystemExit(1 if result['errors'] else 0)

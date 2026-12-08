"""Deterministic first-review evidence and gate regressions."""
from pathlib import Path
from datetime import date

import pandas as pd
import pytest

import dual_pilot
import review_preflight as p
from v1_handoff import digest, save_json


def test_rule_examples_and_one_sided_limit():
    assert p.rule_examples()['status']=='checked'
    assert p.limit_price('4.015','0.10','buy')=='4.417'
    assert p.trades('buy','4.416','4.417',None,'0.10')
    assert not p.trades('buy','4.417','4.417','4.500','0.10')


def test_first_review_only_blocks_different_material_outcomes():
    issue = dict(issue_id='F1', category='ambiguity', basis='rule_not_executable',
                 field='成交', evidence='规则含两种可成交写法', impact='改变成交', acceptance='统一方向',
                 effect='execution', inputs='收盘4.416元', outcome_a='买入', outcome_b='继续空仓')
    assert dual_pilot.resolve_review({'findings':[issue]},[],grounded=True)[0]==[issue]
    for item in ({**issue,'outcome_b':' 买入 '},{**issue,'effect':'none'},{**issue,'inputs':'不适用'}):
        blockers,advisories=dual_pilot.resolve_review({'findings':[item]},[],grounded=True)
        assert not blockers and advisories[0]['basis']=='implementation_check'
    caveat = {**issue,'basis':'caveat','effect':'none','outcome_a':'','outcome_b':''}
    assert dual_pilot.resolve_review({'findings':[caveat]},[],grounded=True)==([],[caveat])


def test_coverage_reports_only_contiguous_window_and_attaches_hashes(tmp_path,monkeypatch):
    job=tmp_path
    calendar=job/'calendar.json'
    days=['2020-01-02','2020-01-03','2020-01-06','2020-01-07','2020-01-08']
    save_json(calendar,dict(source='Tushare trade_cal SSE+SZSE',start=days[0],end=days[-1],sessions=days))
    def probe(job,path,request):
        api=request['api']
        target=job/path
        target.parent.mkdir(exist_ok=True)
        data=target.with_suffix('.parquet')
        use=days if api=='fund_daily' else [*days[:1],*days[2:]]
        fields=p.FIELDS[api].split(',')[2:]
        pd.DataFrame([dict(ts_code='510300.SH',trade_date=d.replace('-',''),**{f:1 for f in fields})
                      for d in use]).to_parquet(data,index=False)
        result=dict(provider='Tushare',request=request,receipt=path,status='ok',data=data.relative_to(job).as_posix(),
                    sha256=digest(data),rows=len(use))
        save_json(target,result)
        return result
    monkeypatch.setattr(p,'run_probe',probe)
    result,hashes=p.coverage(job,'510300.SH',calendar,date(2020,1,8),first=date(2020,1,2))
    assert (result['first'],result['last'],result['daily_dates'])==('2020-01-06','2020-01-08',3)
    assert all(digest(job/f)==sha for f,sha in hashes.items())
    file=job/'review-preflight/510300.SH-fund_daily-2020.parquet'
    file.write_bytes(b'changed')
    with pytest.raises(ValueError,match='指纹'):
        p.coverage(job,'510300.SH',calendar,date(2020,1,8),first=date(2020,1,2))


def test_market_queries_are_paginated_without_overlap():
    assert list(p.windows(date(2019,2,1),date(2026,1,2)))==[
        (date(2019,2,1),date(2022,12,31)),(date(2023,1,1),date(2026,1,2))]


def test_preflight_preserves_old_receipts_and_rejects_changed_input(tmp_path):
    job=tmp_path
    (job/'source.pdf').write_bytes(b'fixture')
    (job/'source.txt').write_text('原文没有列已上市ETF，保留待核',encoding='utf-8')
    cal=job/'market_calendar.json'
    save_json(cal,dict(source='Tushare trade_cal SSE+SZSE',start='2020-01-02',end='2020-01-03',
                      sessions=['2020-01-02','2020-01-03']))
    first=p.prepare(job,cal,date(2020,1,3))
    assert first['market']=={} and p.prepare(job,cal,date(2020,2,1))==first
    (job/'source.pdf').write_bytes(b'edited')
    with pytest.raises(ValueError,match='指纹'):
        p.prepare(job,cal,date(2020,2,1))

def test_completed_grounded_review_is_rechecked_without_respawn(tmp_path,monkeypatch):
    from contextlib import nullcontext
    import json
    d = dual_pilot
    phase, instruction, binding = 'review-1','fixed evidence',['source','design']
    schema = d.PREFLIGHT_REVIEW
    sig = d.token([d.TRANSPORT,phase,'codex',d.CODEX,'high',instruction,schema,binding,[]])
    root = tmp_path/f'{phase}-codex-{sig[:20]}'
    attempt = root/'feed1234feed1234'
    attempt.mkdir(parents=True)
    item = dict(issue_id='C1',category='scope',basis='caveat',field='execution',evidence='disclosed',
                acceptance='record in report',impact='document only',effect='none',inputs='',outcome_a='',outcome_b='')
    reply = dict(findings=[item])
    save_json(attempt/'dispatch.json',dict(request_sha256=sig,binding=binding,model=d.CODEX,effort='high',skills={}))
    save_json(attempt/'schema.json',schema)
    save_json(attempt/'failure.json',dict(reason='首审结论或问题编号无效',exit_code=0))
    (attempt/'input.txt').write_bytes(instruction.encode())
    (attempt/'wire.bin').write_bytes(instruction.encode())
    events=[dict(type='thread.started',thread_id='grounded-review-fixture'),
            dict(type='item.completed',item=dict(type='agent_message',text=json.dumps(reply))),
            dict(type='turn.completed')]
    (attempt/'stdout.txt').write_text('\n'.join(map(json.dumps,events)),encoding='utf-8')
    (attempt/'stderr.txt').touch()
    monkeypatch.setattr(d,'native_command',lambda *a:pytest.fail('existing terminal output was not checked'))
    monkeypatch.setattr(d,'local_worker',lambda *a:nullcontext())
    got,receipt=d.dispatch(tmp_path,phase,'codex',instruction,schema,binding,
                           validate=lambda value:d.resolve_review(value,[],grounded=True))
    assert got==reply and receipt==root/'receipt.json' and (attempt/'failure.json').exists()

"""v4.2 stage, evidence and isolation regressions using candidate-local fixtures."""

import argparse
import os
from time import monotonic

import pandas as pd
import pytest

import web_pulse_v42_smooth as smooth


SOURCE = '--- PDF 第 1 页 ---\n报告正文。用于测试。\n'
SYMBOL = '600000.SH'


def write(path, text):
    path.write_text(text, encoding='utf-8')


def save(path, value):
    smooth.handoff.save_json(path, value)


def initialize(tmp_path, fields):
    data = tmp_path/'data'
    data.mkdir()
    pd.DataFrame({'trade_date': ['20180102']}).to_parquet(data/'fixture.parquet')
    write(tmp_path/'source.pdf', '%PDF-1.7 test fixture')
    write(tmp_path/'source.txt', SOURCE)
    write(tmp_path/'codex.exe', '')
    save(tmp_path/'brief.json', {'required_fields': fields})
    job = smooth.job_path(tmp_path/'shadow', 'candidate')
    smooth.initialize(job, argparse.Namespace(
        source_pdf=tmp_path/'source.pdf', source_text=tmp_path/'source.txt',
        brief=tmp_path/'brief.json', data=data, codex=tmp_path/'codex.exe',
        model='test', wsl_runtime=None,
    ))
    return job


def implement_book(work, candidate, *, growth):
    plan = dict(planned_start='2018-01-02', planned_end='2025-05-23',
                calendar_path='calendar.json', ledger_path='ledger.csv',
                date_column='date', equity_column='equity',
                initial_capital=10000, cost_profile='test fee schedule', proxy_used=False,
                ledger_market='CN')
    save(work/'protocol.json', dict(strategy_id=candidate, strategy_version='fixture-v1',
         source_kind='reconstruction', screening_scope='official', strategy_type='stocks',
         execution_profile_id='cn_daily_standard_v1', smooth_contract_version=42,
         drawdown_scope='cn_stock_long_only', v1_preflight=plan,
         rule_contract={key: dict(kind='assumption', rule='test fixture rule', basis='fixture')
                        for key in smooth.handoff.RULE_FIELDS}))
    days = list(pd.bdate_range(plan['planned_start'], plan['planned_end']).strftime('%Y-%m-%d'))
    save(work/'calendar.json', days)
    smooth.handoff.seal_research(work, candidate, require_calendar=True)
    save(work/'data_columns_checked.json', {'fixture.parquet': {'trade_date': 'YYYYMMDD'}})
    write(work/'replay_strategy.py', '''
import argparse
import json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument('--micro-sample')
parser.add_argument('--sample-output')
args = parser.parse_args()
request = json.loads(Path(args.micro_sample).read_text(encoding='utf-8'))
Path(args.sample_output).write_text(json.dumps({
    row['id']: {'signal_date': row['signal_date'], 'signal': {'eligible': True}, 'weights': {'600000.SH': 1.0},
                'execution': [{'symbol': '600000.SH', 'side': 'buy', 'date': '2018-01-03', 'at': 'open'}]}
    for row in request
}), encoding='utf-8')
''')
    save(work/'replay_sample_plan.json', {'cases': [{
        'id': 'first', 'signal_date': days[0], 'execution_kind': 'fills',
        'source': dict(kind='independent_calculation', basis='test fixture', files=['data/fixture.parquet']),
        'expected': {'signal': {'eligible': True}, 'weights': {SYMBOL: 1.0}, 'execution': [
            {'symbol': SYMBOL, 'side': 'buy', 'date': days[1], 'at': 'open'}]},
    }]})
    closes = [10 + growth * index/(len(days)-1) for index in range(len(days))]
    if growth:
        closes[1] = 10
    pd.DataFrame(dict(date=days, symbol=SYMBOL, open=closes, high=closes, low=closes, close=closes,
                      volume=100_000, upper=[price*1.1 for price in closes],
                      lower=[price*0.9 for price in closes], suspended=0, buy_min=100,
                      buy_step=100, t_plus=1)).to_parquet(work/'quotes.parquet')
    write(work/'fee_schedule.csv', 'date,symbol,side,start,end,commission_rate,min_commission,'
          'tax_rate,other_rate,slippage_rate\n'
          f'{days[0]},{SYMBOL},buy,{days[0]},{days[-1]},0,0,0,0,0\n')
    save(work/'cash_actions.json', dict(coverage=[dict(symbol=SYMBOL, start=days[0], end=days[-1],
        source='data/fixture.parquet')], actions=[]))
    names = ['replay_strategy.py', 'quotes.parquet', 'fee_schedule.csv', 'cash_actions.json',
             'data/fixture.parquet', 'data_columns_checked.json']
    save(work/'replay_inputs.json', dict(entrypoint=names[0], execution=smooth.managed_replay.POLICY, files=names))
    smooth.handoff.freeze_sample(work, candidate)
    smooth.handoff.seal_replay(work, candidate)


def output_book(work, *, broken_account=False):
    quotes = pd.read_parquet(work/'quotes.parquet')
    first, buy = quotes['date'].iloc[:2]
    ledger = quotes[['date']].assign(equity=quotes['close'] * 1000, cash=0.0, receivable=0.0)
    ledger.loc[0, ['equity', 'cash']] = 10000
    ledger.to_csv(work/'ledger.csv', index=False)
    quotes.iloc[1:][['date', 'symbol', 'close']].rename(columns={'close': 'mark'}).assign(
        quantity=1000).to_csv(work/'positions.csv', index=False)
    write(work/'trades.csv', f'date,symbol,signal_date,seq,quantity,price,commission,tax,other_fee,slippage\n'
          f'{buy},{SYMBOL},{first},0,1000,10,0,0,0,0\n')
    write(work/'events.csv', 'date,symbol,kind,source,seq,cash_delta,receivable_delta,quantity\n')
    evidence = dict(quotes='quotes.parquet', fills='trades.csv', positions='positions.csv',
                    events='events.csv', fee_schedule='fee_schedule.csv')
    if not broken_account:
        evidence['cash_actions'] = 'cash_actions.json'
    save(work/'account_evidence.json', evidence)
    save(work/'submission_evidence_draft.json', dict(v1_readiness=dict(blockers=[], observations=[]),
         signal_timing=['replay_strategy.py'], execution_and_cost=['fee_schedule.csv'],
         ledger_reconciliation=['ledger.csv']))


def never(*args, **kwargs):
    pytest.fail('Unexpected model, replay or evaluator invocation')


def test_unsupported_stops_within_two_seconds(tmp_path, monkeypatch):
    job = initialize(tmp_path, ['calendar', 'opening_auction_ticks'])
    monkeypatch.setattr(smooth, 'model_turn', never)
    started = monotonic()
    result = smooth.tick(job)
    assert monotonic() - started < 2
    assert result['state'] == 'UNSUPPORTED_DATA'
    assert not (job/'workspace').exists()
    assert smooth.tick(job) == result


@pytest.mark.parametrize(('growth', 'screening', 'evidence', 'end_state'), [
    (0, 'FAIL', 'clear', 'STOPPED_V1_FAIL'),
    (40, 'PASS', 'clear', 'NEED_WEB_R1'),
    (40, 'PASS', 'pending', 'STOPPED_V1_FAIL'),
])
def test_v1_branches_run_shared_account_and_evaluator(tmp_path, monkeypatch, growth, screening, evidence, end_state):
    job = initialize(tmp_path, ['calendar'])
    monkeypatch.setattr(smooth, 'isolation_probe', lambda *args: None)

    def turn(job, work, config, effort, session):
        implement_book(work, job.name, growth=growth)
        return {'effort': effort, 'exit_code': 0, 'session': 'fixture', 'message': 'ready'}

    monkeypatch.setattr(smooth, 'model_turn', turn)
    def replay(job, work, config):
        output_book(work)
        if evidence == 'pending':
            (work/'submission_evidence_draft.json').unlink()

    monkeypatch.setattr(smooth, 'offline_replay', replay)
    assert smooth.tick(job)['state'] == smooth.S2
    ready = smooth.tick(job)
    assert ready['state'] == smooth.S3, ready
    result = smooth.tick(job)
    assert result['account_status'] == 'verified', result
    assert result['v1']['screening_status'] == screening
    assert result['v1']['evidence_status'] == evidence
    assert result['v1']['benchmark_revision'].startswith('V1-R6-')
    if end_state == 'NEED_WEB_R1':
        assert result['state'] == smooth.S4
        result = smooth.tick(job)
        assert (job/result['r1']['path']).is_file()
        assert 'screening_status' not in (job/result['r1']['path']).read_text(encoding='utf-8')
    assert result['state'] == end_state
    assert (job/'dual-audit').exists() == (end_state == 'NEED_WEB_R1')


def test_medium_early_exit_resumes_high(tmp_path, monkeypatch):
    job = initialize(tmp_path, ['calendar'])
    monkeypatch.setattr(smooth, 'isolation_probe', lambda *args: None)
    calls = []

    def turn(job, work, config, effort, session):
        calls.append((work, effort, session))
        if effort == 'high':
            implement_book(work, job.name, growth=0)
        return {'effort': effort, 'exit_code': 0, 'session': 'same-session', 'message': effort}

    monkeypatch.setattr(smooth, 'model_turn', turn)
    smooth.tick(job)
    result = smooth.tick(job)
    assert result['state'] == smooth.S3, result
    assert calls == [(job/'workspace', 'medium', None), (job/'workspace', 'high', 'same-session')]
    assert 'readiness_error' in result['attempts'][0]


def test_pending_account_blocks_v1(tmp_path, monkeypatch):
    job = initialize(tmp_path, ['calendar'])
    monkeypatch.setattr(smooth, 'isolation_probe', lambda *args: None)

    def turn(job, work, config, effort, session):
        implement_book(work, job.name, growth=0)
        return {'effort': effort, 'exit_code': 0, 'message': 'ready'}

    monkeypatch.setattr(smooth, 'model_turn', turn)
    monkeypatch.setattr(smooth, 'offline_replay', lambda job, work, config: output_book(work, broken_account=True))
    monkeypatch.setattr(smooth.runner, 'evaluate_verified', never)
    smooth.tick(job)
    smooth.tick(job)
    result = smooth.tick(job)
    assert result['state'] == 'BLOCKED_ACCOUNT', result
    assert result['account_status'] == 'pending'
    assert not (job/'official_submission.json').exists()


def test_production_paths_ports_and_links_are_rejected(tmp_path):
    for protected in smooth.FORBIDDEN:
        with pytest.raises(smooth.Hold, match='禁止访问'):
            smooth.local_path(protected/'candidate')
        with pytest.raises((smooth.Hold, ValueError)):
            smooth.job_path(protected.parent, 'candidate')
    with pytest.raises(smooth.Hold, match='禁止交易端口'):
        smooth.config_scan({'endpoint': 'http://127.0.0.1:8001'})
    original = tmp_path/'outside.txt'
    write(original, 'fixture')
    os.link(original, tmp_path/'hardlink.txt')
    with pytest.raises(ValueError, match='硬链接'):
        smooth.plain_file(tmp_path/'hardlink.txt')
    with pytest.raises(smooth.Hold, match='相对路径'):
        smooth.child(tmp_path, '../outside.txt')

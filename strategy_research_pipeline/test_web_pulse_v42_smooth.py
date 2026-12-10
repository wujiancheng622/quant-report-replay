"""v4.2 live execution, stage and evidence regressions."""

import argparse
import os
import subprocess
import sys
from time import monotonic

import pandas as pd
import pytest

import web_pulse_v42_smooth as smooth


SOURCE = '--- PDF 第 1 页 ---\n报告正文。用于测试。\n'
ENGLISH_SOURCE = 'Report introduction\n' + ''.join(
    f'{heading}\nOriginal evidence on page {number}.\n'
    for number in range(1, 34)
    for heading in [f'  ---  pAgE\t{number}  ---  ' if number % 2 else f'--- PAGE {number} ---']
)
SYMBOL = '600000.SH'


def write(path, text):
    path.write_text(text, encoding='utf-8')


def save(path, value):
    smooth.handoff.save_json(path, value)


def init_inputs(tmp_path, fields, source=SOURCE):
    write(tmp_path/'source.pdf', '%PDF-1.7 test fixture')
    write(tmp_path/'source.txt', source)
    write(tmp_path/'codex.exe', '')
    save(tmp_path/'brief.json', {'required_fields': fields})
    return ['--source-pdf', str(tmp_path/'source.pdf'), '--source-text', str(tmp_path/'source.txt'),
            '--brief', str(tmp_path/'brief.json'), '--codex', str(tmp_path/'codex.exe')]


def initialize(tmp_path, fields, source=SOURCE):
    data = tmp_path/'data'
    data.mkdir()
    pd.DataFrame({'trade_date': ['20180102']}).to_parquet(data/'fixture.parquet')
    init_inputs(tmp_path, fields, source)
    job = smooth.job_path(tmp_path/'shadow', 'candidate')
    smooth.initialize(job, argparse.Namespace(
        source_pdf=tmp_path/'source.pdf', source_text=tmp_path/'source.txt',
        brief=tmp_path/'brief.json', data=data, codex=tmp_path/'codex.exe',
        model='test',
    ))
    return job


def implement_book(work, candidate, *, growth, gap_capital=None, suspended=True, paper_execution=False,
                   extra_inputs=(), calendar_path='calendar.json'):
    plan = dict(planned_start='2018-01-02', planned_end='2025-05-23',
                calendar_path=calendar_path, ledger_path='ledger.csv',
                date_column='date', equity_column='equity',
                initial_capital=gap_capital or 10000, cost_profile='test fee schedule', proxy_used=False,
                ledger_market='CN')
    save(work/'protocol.json', dict(strategy_id=candidate, strategy_version='fixture-v1',
         source_kind='reconstruction', screening_scope='official', strategy_type='stocks',
         execution_profile_id='cn_daily_standard_v1', smooth_contract_version=42,
         drawdown_scope='cn_stock_long_only', v1_preflight=plan,
         rule_contract={key: dict(kind='paper' if paper_execution and key == 'execution' else 'assumption',
                                  rule='test fixture rule', basis='fixture')
                        for key in smooth.handoff.RULE_FIELDS}))
    days = list(pd.bdate_range(plan['planned_start'], plan['planned_end']).strftime('%Y-%m-%d'))
    save(work/calendar_path, days)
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
    quotes = pd.DataFrame(dict(date=days, symbol=SYMBOL, open=closes, high=closes, low=closes, close=closes,
                      volume=100_000, upper=[price*1.1 for price in closes],
                      lower=[price*0.9 for price in closes], suspended=0, buy_min=100,
                      buy_step=100, t_plus=1))
    actions = []
    if gap_capital is not None:
        quotes.loc[2, 'suspended'] = int(suspended)
        quotes.loc[2, 'close'] = float('nan')
        actions.append(dict(id='dividend', symbol=SYMBOL, record_date=days[1], ex_date=days[2],
                            pay_date='2025-06-01', cash_per_share=0.01, source='data/fixture.parquet'))
    quotes.to_parquet(work/'quotes.parquet', index=False)
    write(work/'fee_schedule.csv', 'date,symbol,side,start,end,commission_rate,min_commission,'
          'tax_rate,other_rate,slippage_rate\n'
          f'{days[0]},{SYMBOL},buy,{days[0]},{days[-1]},0,0,0,0,0\n')
    save(work/'cash_actions.json', dict(coverage=[dict(symbol=SYMBOL, start=days[0], end=days[-1],
        source='data/fixture.parquet')], actions=actions))
    names = ['replay_strategy.py', 'quotes.parquet', 'fee_schedule.csv', 'cash_actions.json',
             'data/fixture.parquet', 'data_columns_checked.json', *extra_inputs]
    save(work/'replay_inputs.json', dict(entrypoint=names[0], execution=smooth.managed_replay.POLICY, files=names))
    inputs = smooth.json_object(work/'replay_inputs.json')
    inputs.update(live_data_files=['quotes.parquet'], static_data_files=['data/fixture.parquet'])
    save(work/'replay_inputs.json', inputs)
    smooth.handoff.freeze_sample(work, candidate)
    smooth.handoff.seal_replay(work, candidate)


def output_book(work, *, broken_account=False, valuation_gap=False):
    quotes = pd.read_parquet(work/'quotes.parquet')
    first, buy = quotes['date'].iloc[:2]
    capital = smooth.json_object(work/'protocol.json')['v1_preflight']['initial_capital']
    closes = quotes['close'].copy()
    if valuation_gap:
        closes.iloc[2] = 9.999
    ledger = quotes[['date']].assign(cash=capital - 10000, receivable=0.0)
    if valuation_gap:
        ledger.loc[2:, 'receivable'] = 10.0
    ledger['equity'] = ledger['cash'] + ledger['receivable'] + closes * 1000
    ledger.loc[0, ['equity', 'cash']] = capital
    ledger.to_csv(work/'ledger.csv', index=False)
    quotes.iloc[1:][['date', 'symbol']].assign(mark=closes.iloc[1:], quantity=1000).to_csv(
        work/'positions.csv', index=False)
    write(work/'trades.csv', f'date,symbol,signal_date,seq,quantity,price,commission,tax,other_fee,slippage\n'
          f'{buy},{SYMBOL},{first},0,1000,10,0,0,0,0\n')
    events = 'date,symbol,kind,source,seq,cash_delta,receivable_delta,quantity,action_id\n'
    if valuation_gap:
        events += f"{quotes['date'].iloc[2]},{SYMBOL},distribution,data/fixture.parquet,0,0,10,0,dividend\n"
    write(work/'events.csv', events)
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


def replay_fixture(work, extra_env, monkeypatch, *, adjustment=0):
    """Run the fixture strategy against the normal book or a stubbed Tushare response."""
    if extra_env:
        import lake_adapter

        quotes = pd.read_parquet(work.parent.parent/'workspace'/'quotes.parquet')
        if adjustment:
            columns = ['open', 'high', 'low', 'close', 'upper', 'lower']
            quotes.loc[2:, columns] *= (1 + adjustment)
        raw = quotes.rename(columns={'date': 'trade_date', 'symbol': 'ts_code'})
        quote_columns = raw.columns.tolist()
        raw = raw.assign(vol=1000., amount=10000.)
        assert not (work/'quotes.parquet').exists()
        assert not (work/'submission_evidence.json').exists()
        assert not (work/'submission_evidence_draft.json').exists()
        assert not (work/'data'/'unsealed_cache.csv').exists()
        assert not (work/'old_market.csv').exists()
        with monkeypatch.context() as patch:
            for key, val in extra_env.items():
                patch.setenv(key, val)
            patch.setattr(lake_adapter.sources, 'tushare_query', lambda api, params, **kwargs: raw)
            patch.setattr(lake_adapter.sources, 'qmt_fetch_raw_ohlcv', lambda syms, s, e, **kwargs: raw)
            adapter = lake_adapter.LakeAdapter(work)
            frame = adapter.read_table('daily_raw', start_date=quotes['date'].iloc[0],
                                       end_date=quotes['date'].iloc[-1], symbols=[SYMBOL],
                                       fields=quote_columns)
            adapter.write_input('quotes.parquet', frame.rename(columns={'trade_date': 'date', 'ts_code': 'symbol'}),
                                date_column='date')
    output_book(work)


def test_unsupported_stops_within_two_seconds(tmp_path, monkeypatch):
    job = initialize(tmp_path, ['calendar', 'a_share_call_auction_history'])
    monkeypatch.setattr(smooth, 'model_turn', never)
    started = monotonic()
    result = smooth.tick(job)
    assert monotonic() - started < 2
    assert result['state'] == 'UNSUPPORTED_DATA'
    assert not (job/'workspace').exists()
    assert smooth.tick(job) == result


def test_declared_domain_aliases_are_recorded(tmp_path):
    aliases = {
        'trading_calendar': 'cn_trading_calendar',
        'pit_financials': 'a_share_pit_financial_statements',
        'a_share_daily_market_cap_turnover': 'a_share_daily_market_cap_turnover_valuation',
    }
    job = initialize(tmp_path, list(aliases))
    assert smooth.tick(job)['state'] == smooth.S2
    resolved = smooth.json_object(job/'capability.json')['domains']
    for alias, domain in aliases.items():
        assert resolved[alias]['status'] == 'supported'
        assert resolved[alias]['resolved_from'] == alias
        assert resolved[alias]['resolved_domain'] == domain


@pytest.mark.parametrize('unmapped', ['patent_data', 'PIT_FINANCIALS', 'opening_auction_ticks'])
def test_unlisted_domain_hard_blocks(tmp_path, monkeypatch, unmapped):
    job = initialize(tmp_path, ['trading_calendar', unmapped])
    monkeypatch.setattr(smooth, 'model_turn', never)
    assert smooth.tick(job)['state'] == 'BLOCKED_UNKNOWN_DATA'
    assert smooth.json_object(job/'capability.json')['domains'][unmapped] == {'status': 'unknown'}
    assert not (job/'workspace').exists()


def test_only_supported_domains_supply_aliases():
    domains = {
        'first': {'status': 'supported', 'aliases': ['short']},
        'blocked': {'status': 'unsupported', 'aliases': ['blocked_short']},
        'quota': {'status': 'partial_quota_limited', 'aliases': ['quota_short']},
    }
    assert smooth.resolve_domains(domains, ['blocked_short', 'quota_short']) == {
        'blocked_short': {'status': 'unknown'}, 'quota_short': {'status': 'unknown'}
    }
    domains['first']['aliases'].append('blocked')
    with pytest.raises(ValueError, match='冲突'):
        smooth.resolve_domains(domains, ['blocked'])


def test_partially_covered_domain_hard_blocks(tmp_path, monkeypatch):
    job = initialize(tmp_path, ['a_share_intraday_1m_5m_and_live_tick'])
    monkeypatch.setattr(smooth, 'model_turn', never)
    assert smooth.tick(job)['state'] == 'UNSUPPORTED_DATA'
    assert not (job/'workspace').exists()


def test_named_financial_fields_reach_live_fetch_stage(tmp_path):
    job = initialize(tmp_path, ['fina_indicator.profit_dedt', 'roe_waa'])
    assert smooth.tick(job)['state'] == smooth.S2


@pytest.mark.parametrize('supply_empty_data', [False, True])
def test_live_cli_cold_start_reaches_stage2_and_accepts_fetched_data(tmp_path, monkeypatch, supply_empty_data):
    root = tmp_path/'shadow'
    cli = ['--root', str(root)]
    inputs = init_inputs(tmp_path, ['calendar'])
    if supply_empty_data:
        data = tmp_path/'empty'
        data.mkdir()
        inputs += ['--data', str(data)]
    else:
        data = root/'candidate'/'initial-data'
    assert smooth.main([*cli, 'init', *inputs, 'candidate']) == 0
    job = root/'candidate'
    assert data.is_dir() and not list(data.iterdir())
    assert smooth.tick(job)['state'] == smooth.S2

    def fetch(job, work, config, effort, session):
        assert not list((work/'data').iterdir())
        prompt = smooth.session_prompt(job, work)
        assert prompt.index('127.0.0.1:8002') < prompt.index('5000-point') < prompt.index('FtShare')
        pd.DataFrame({'trade_date': ['20180102']}).to_parquet(work/'data/fixture.parquet')
        implement_book(work, job.name, growth=0)
        return dict(effort=effort, session='fixture')

    monkeypatch.setattr(smooth, 'model_turn', fetch)
    assert smooth.tick(job)['state'] == smooth.S3
    assert 'data/fixture.parquet' in smooth.json_object(job/'implementation.json')['files']
    assert 'data/fixture.parquet' not in smooth.json_object(job/'mounted_inputs.json')
    assert not list(data.iterdir())


@pytest.fixture
def stage2_workspace(tmp_path):
    job = initialize(tmp_path, ['calendar'])
    assert smooth.tick(job)['state'] == smooth.S2
    work, mounted = smooth.mount_inputs(job, smooth.json_object(job/'config.json'))
    return work, job.name, mounted


@pytest.mark.parametrize('directory', ['.deps', '.tmp', 'scratch/__pycache__', '.pytest_cache', '.pip-cache'])
def test_stage2_ignores_unlisted_cached_hardlinks(tmp_path, stage2_workspace, directory):
    work, candidate, mounted = stage2_workspace
    implement_book(work, candidate, growth=0)
    original = tmp_path/'dependency.whl'
    write(original, 'fixture wheel')
    cache = work/directory
    cache.mkdir(parents=True)
    os.link(original, cache/original.name)

    request = smooth.ready(work, candidate, mounted)
    assert request['argv'] == ['-B', 'replay_strategy.py']
    assert f'{directory}/{original.name}' not in request['files']


@pytest.mark.parametrize('name', ['notes.txt', 'replay_strategy.py', '.deps/dependency.whl'])
def test_stage2_rejects_hardlinks_in_workspace_or_sealed_inputs(tmp_path, stage2_workspace, name):
    work, candidate, mounted = stage2_workspace
    target = work/name
    target.parent.mkdir(exist_ok=True)
    extra_inputs = [name] if name.startswith('.deps/') else []
    if name != 'replay_strategy.py':
        write(target, 'fixture contents')
    implement_book(work, candidate, growth=0, extra_inputs=extra_inputs)
    original = tmp_path/target.name
    target.rename(original)
    os.link(original, target)

    # Replacing a file with a hard link to the same bytes preserves every digest.
    smooth.managed_replay.request_for(work, candidate)
    with pytest.raises(ValueError, match=f'硬链接：{target.name}'):
        smooth.ready(work, candidate, mounted)


@pytest.mark.parametrize('reference', ['manifest', 'protocol'])
def test_stage2_rejects_cache_paths_even_with_matching_seals(stage2_workspace, reference):
    work, candidate, mounted = stage2_workspace
    (work/'.tmp').mkdir()
    write(work/'.tmp/dependency.whl', 'fixture wheel')
    options = (dict(extra_inputs=['.tmp/dependency.whl']) if reference == 'manifest'
               else dict(calendar_path='.tmp/calendar.json'))
    implement_book(work, candidate, growth=0, **options)

    smooth.managed_replay.request_for(work, candidate)
    with pytest.raises(ValueError, match='交付清单不能引用缓存目录'):
        smooth.ready(work, candidate, mounted)


def test_non_live_still_requires_seed_parquet(tmp_path):
    job = initialize(tmp_path, ['calendar'])
    config = smooth.json_object(job/'config.json')
    config.update(data=str(tmp_path/'empty'), execution_mode='offline')
    (tmp_path/'empty').mkdir()
    assert smooth.tick(job)['state'] == smooth.S2
    with pytest.raises(ValueError, match='Parquet'):
        smooth.mount_inputs(job, config)


def test_model_routes_load_defaults_and_overlay_environment(tmp_path):
    defaults = smooth.model_routing.load(environ={})
    assert defaults['coding'] == dict(model='gpt-6.2-sol', effort='medium', escalation_effort='high')
    assert defaults['audit'] == dict(model='gpt-6.2-sol', effort='high')
    path = tmp_path/'routing.json'
    save(path, {'coding': {'model': 'from-file', 'effort': 'low'}, 'audit': {'model': 'file-audit'}})
    env = {'V42_MODEL_CONFIG': str(path), 'V42_CODING_MODEL': 'from-env',
           'V42_CODING_EFFORT': 'xhigh', 'V42_CODING_ESCALATION_EFFORT': 'max',
           'V42_AUDIT_MODEL': 'audit-env', 'V42_AUDIT_EFFORT': 'minimal'}
    routes = smooth.model_routing.load(environ=env)
    assert routes['coding'] == dict(model='from-env', effort='xhigh', escalation_effort='max')
    assert routes['audit'] == dict(model='audit-env', effort='minimal')
    assert smooth.model_routing.load(environ={'V42_MODEL_CONFIG': str(path)})['coding']['model'] == 'from-file'
    assert smooth.model_routing.load(environ={}, legacy_model='old-job')['coding']['model'] == 'old-job'
    with pytest.raises(ValueError, match=r'audit\.effort'):
        smooth.model_routing.load(environ={**env, 'V42_AUDIT_EFFORT': 'invalid'})


def test_cli_routing_reaches_coding_dispatch_with_configured_escalation(tmp_path, monkeypatch):
    root = tmp_path/'shadow'
    cli = ['--root', str(root)]
    path = tmp_path/'routing.json'
    save(path, {'coding': {'model': 'file-model', 'effort': 'low', 'escalation_effort': 'xhigh'}})
    monkeypatch.setenv('V42_MODEL_CONFIG', str(tmp_path/'overridden-missing.json'))
    monkeypatch.setenv('V42_CODING_MODEL', 'env-model')
    monkeypatch.setenv('V42_CODING_EFFORT', 'minimal')
    assert smooth.main([*cli, 'init', *init_inputs(tmp_path, ['calendar']), 'candidate',
                        '--model-config', str(path), '--model', 'legacy-cli-model',
                        '--coding-effort', 'low']) == 0
    job = root/'candidate'
    config = smooth.json_object(job/'config.json')
    assert smooth.model_routes(config)['coding'] == dict(model='legacy-cli-model', effort='low',
                                                             escalation_effort='xhigh')
    save(job/'config.json', {**config, 'execution_host': 'windows'})
    assert smooth.tick(job)['state'] == smooth.S2
    calls = []
    session = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'

    def capture(command, *args, **kwargs):
        calls.append(command)
        stdout = '{"type":"thread.started","thread_id":"' + session + '"}'
        return subprocess.CompletedProcess(command, 0, stdout, '')

    monkeypatch.setattr(smooth, 'capture', capture)
    assert smooth.main([*cli, 'tick', 'candidate', '--coding-model', 'tick-model']) == 1
    assert all(command[command.index('-m')+1] == 'tick-model' for command in calls)
    assert 'model_reasoning_effort="low"' in calls[0]
    assert 'model_reasoning_effort="xhigh"' in calls[1]
    assert len(calls) == 2 and calls[1][-3:] == ['resume', session, '-']
    assert smooth.json_object(job/smooth.STATE)['state'] == 'BLOCKED_IMPLEMENTATION'


@pytest.mark.parametrize(('growth', 'screening', 'evidence', 'end_state'), [
    (0, 'FAIL', 'clear', 'STOPPED_V1_FAIL'),
    (40, 'PASS', 'clear', 'NEED_WEB_R1'),
    (40, 'PASS', 'pending', 'STOPPED_V1_FAIL'),
])
def test_v1_branches_run_shared_account_and_evaluator(tmp_path, monkeypatch, growth, screening, evidence, end_state):
    audit_ready = end_state == 'NEED_WEB_R1'
    job = initialize(tmp_path, ['calendar'], ENGLISH_SOURCE if audit_ready else SOURCE)

    def turn(job, work, config, effort, session):
        implement_book(work, job.name, growth=growth, paper_execution=audit_ready)
        return {'effort': effort, 'exit_code': 0, 'session': 'fixture', 'message': 'ready'}

    monkeypatch.setattr(smooth, 'model_turn', turn)
    def replay(job, work, config, *, extra_env=None):
        replay_fixture(work, extra_env, monkeypatch)
        if evidence == 'pending':
            (work/'submission_evidence_draft.json').unlink()

    monkeypatch.setattr(smooth, 'live_replay', replay)
    assert smooth.tick(job)['state'] == smooth.S2
    ready = smooth.tick(job)
    assert ready['state'] == smooth.S3, ready
    result = smooth.tick(job)
    assert result['account_status'] == 'verified', result
    assert result['v1']['screening_status'] == screening
    assert result['v1']['evidence_status'] == evidence
    assert result['v1']['benchmark_revision'].startswith('V1-R6-')
    if audit_ready:
        assert result['state'] == smooth.S4
        monkeypatch.setenv('V42_AUDIT_MODEL', 'env-audit')
        monkeypatch.setenv('V42_AUDIT_EFFORT', 'low')
        assert smooth.main(['--root', str(job.parent), 'tick', 'candidate', '--audit-effort', 'xhigh']) == 0
        result = smooth.json_object(job/smooth.STATE)
        assert (result['r1']['model'], result['r1']['effort']) == ('env-audit', 'xhigh')
        packet = (job/result['r1']['path']).read_text(encoding='utf-8')
        assert 'screening_status' not in packet and ENGLISH_SOURCE in packet
        audit = job/'dual-audit'
        receipt = {item['artifact']: item for item in smooth.handoff.read_json(audit/'audit_packet_receipt.json')}
        assert receipt['source.txt']['coverage']['pages'] == list(range(1, 34))
        assert smooth.runner.check_audit_coverage(job, job/result['ledger']['path'], audit)
        for name in ('v1_result.json', 'v1_quality.json'):
            assert (job/'dual-audit'/name).read_bytes() == (job/name).read_bytes()
    assert result['state'] == end_state
    assert (job/'dual-audit').exists() == (end_state == 'NEED_WEB_R1')


def test_medium_early_exit_resumes_high(tmp_path, monkeypatch):
    job = initialize(tmp_path, ['calendar'])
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

    def turn(job, work, config, effort, session):
        implement_book(work, job.name, growth=0)
        return {'effort': effort, 'exit_code': 0, 'message': 'ready'}

    monkeypatch.setattr(smooth, 'model_turn', turn)
    monkeypatch.setattr(smooth, 'live_replay', lambda job, work, config: output_book(work, broken_account=True))
    monkeypatch.setattr(smooth.runner, 'evaluate_verified', never)
    smooth.tick(job)
    smooth.tick(job)
    result = smooth.tick(job)
    assert result['state'] == 'BLOCKED_ACCOUNT', result
    assert result['account_status'] == 'pending'
    assert not (job/'official_submission.json').exists()


@pytest.mark.parametrize(('capital', 'suspended', 'expected'), [
    (2_000_000, True, 'STOPPED_V1_FAIL'),
    (60_000, True, 'BLOCKED_ACCOUNT'),  # 9999 / 60000 > 15%
    (2_000_000, False, 'BLOCKED_ACCOUNT'),
])
def test_suspended_valuation_exception(tmp_path, monkeypatch, capital, suspended, expected):
    job = initialize(tmp_path, ['calendar'])

    def turn(job, work, config, effort, session):
        implement_book(work, job.name, growth=0, gap_capital=capital, suspended=suspended)
        return {'effort': effort, 'exit_code': 0, 'message': 'ready'}

    monkeypatch.setattr(smooth, 'model_turn', turn)
    monkeypatch.setattr(smooth, 'live_replay', lambda job, work, config: output_book(work, valuation_gap=True))
    assert smooth.tick(job)['state'] == smooth.S2
    assert smooth.tick(job)['state'] == smooth.S3
    result = smooth.tick(job)
    assert result['state'] == expected, result
    if expected == 'STOPPED_V1_FAIL':
        proof = smooth.json_object(job/'workspace'/'account_validation.json')
        quality = smooth.json_object(job/'v1_quality.json')
        assert proof['account_error'] is None
        assert proof['valuation_warning'] == quality['valuation_warning']
        assert proof['valuation_warning']['impact']['largest_day']['equity_fraction'] < 0.01
        assert result['v1']['evidence_status'] == 'clear'
    else:
        assert not (job/'v1_result.json').exists()


def test_native_codex_and_replay_commands(tmp_path, monkeypatch):
    job = initialize(tmp_path, ['calendar'])
    config = smooth.json_object(job/'config.json')
    config['execution_host'] = 'windows'
    work = job/'workspace'
    work.mkdir()
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, '', '')

    monkeypatch.setattr(smooth.subprocess, 'run', run)
    monkeypatch.setenv('TUSHARE_TOKEN', 'test-fixture-placeholder')
    smooth.model_turn(job, work, config, 'medium')
    smooth.live_replay(job, work, config)
    (command, options), (replay, replay_options) = calls
    assert '--dangerously-bypass-approvals-and-sandbox' in command
    assert '--skip-git-repo-check' in command
    assert 'versions="all"' in options['input']
    assert 'profit_dedt' in options['input'] and 'roe_waa' in options['input']
    assert options['env']['PATH'].split(os.pathsep)[0] == str(smooth.VENV)
    assert options['env']['PYTHONUTF8'] == '1'
    assert options['env']['TUSHARE_TOKEN'] == 'test-fixture-placeholder'
    assert config['execution_mode'] == 'live_env'
    assert replay == [sys.executable, '-X', 'utf8', '-B', 'replay_strategy.py']
    assert replay_options['cwd'] == work
    assert 'TUSHARE_TOKEN' not in replay_options['env']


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

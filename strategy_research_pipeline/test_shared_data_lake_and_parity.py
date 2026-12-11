"""Comprehensive unit & regression tests for Shared Data Lake (cn_daily_v1),
deterministic updater, Stage 4.5 Live Parity Gate, and WSL2 orphan cleanup.

Covers every single finding DL-001..DL-019 from the Codex strict audit.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic, sleep
import urllib.parse
from urllib.error import HTTPError

import numpy as np
import pandas as pd
import pytest

import data_lake_updater as updater
import data_source_router as router
import dual_audit_runner
from lake_adapter import LakeAdapter
import live_parity_gate as parity
import runtime_placement
import shared_data_lake as lake
import web_pulse_v42_smooth as smooth
from test_web_pulse_v42_smooth import ENGLISH_SOURCE, implement_book, initialize, never, replay_fixture


def _sample_daily(dates=('2024-12-30', '2024-12-31'), close_a=10.0, open_a=9.9) -> pd.DataFrame:
    rows = []
    for d in dates:
        rows.append(dict(
            ts_code='000001.SZ', trade_date=d,
            open=open_a, high=close_a + 0.5, low=min(open_a, close_a) - 0.5,
            close=close_a, vol=1000.0, amount=10000.0,
        ))
        rows.append(dict(
            ts_code='600519.SH', trade_date=d,
            open=1500.0, high=1510.0, low=1495.0,
            close=1505.0, vol=500.0, amount=750000.0,
        ))
    return pd.DataFrame(rows)


def _sample_adj(dates=('2024-12-30', '2024-12-31'), factor_a=1.5) -> pd.DataFrame:
    rows = []
    for d in dates:
        rows.append(dict(ts_code='000001.SZ', trade_date=d, adj_factor=factor_a))
        rows.append(dict(ts_code='600519.SH', trade_date=d, adj_factor=8.2))
    return pd.DataFrame(rows)


def _sample_stk_limit(dates=('2024-12-30', '2024-12-31'), include_bj_nolimit=False) -> pd.DataFrame:
    rows = []
    for d in dates:
        rows.append(dict(ts_code='000001.SZ', trade_date=d, up_limit=11.0, down_limit=9.0))
        rows.append(dict(ts_code='600519.SH', trade_date=d, up_limit=1661.0, down_limit=1359.0))
        if include_bj_nolimit:
            rows.append(dict(ts_code='920045.BJ', trade_date=d, up_limit=99999.99, down_limit=0.0))
    return pd.DataFrame(rows)


def _sample_daily_basic(dates=('2024-12-30', '2024-12-31')) -> pd.DataFrame:
    rows = []
    for d in dates:
        rows.append(dict(
            ts_code='000001.SZ', trade_date=d, close=10.0, total_mv=100000.0, circ_mv=90000.0, pe=None, pb=1.2,
        ))
        rows.append(dict(ts_code='600519.SH', trade_date=d, close=1505.0, total_mv=200000.0, circ_mv=190000.0))
    return pd.DataFrame(rows)


def _make_ledger(n=40, start='2024-01-02', drift=0.0, fmt='%Y-%m-%d') -> pd.DataFrame:
    dates = pd.bdate_range(start, periods=n)
    base = 300000.0 * np.cumprod(1.0 + np.linspace(0.0005, 0.002, n) + drift)
    return pd.DataFrame({'date': [d.strftime(fmt) for d in dates], 'equity': base})


def _universe(*codes):
    return pd.DataFrame({'ts_code': list(codes), 'list_date': '2000-01-01', 'list_status': 'L'})


def _live_adapter(tmp_path, monkeypatch):
    monkeypatch.setenv('QUANT_DATA_LAKE_BYPASS', '1')
    monkeypatch.setenv('QUANT_LIVE_PARITY_RUN_ID', 'schema-test')
    monkeypatch.delenv('QUANT_LIVE_PARITY_PROVENANCE_PATH', raising=False)
    return LakeAdapter(tmp_path / 'work')


def test_schema_historical_price_limits_and_zero_turnover():
    limits = _sample_stk_limit(('2014-01-09',)).iloc[[0]]
    for upper, lower in [(0, 0), (0, 5), (999999, 5), (10, 0)]:
        row = lake._normalize_df('stk_limit', limits.assign(up_limit=upper, down_limit=lower))
        assert row.has_price_limit.dtype == bool
        assert row.has_price_limit.tolist() == [False]
    assert lake._normalize_df('stk_limit', limits).has_price_limit.tolist() == [True]
    for upper, lower in [(-1, 0), (999999, -1), (8, 9)]:
        with pytest.raises(ValueError):
            lake._normalize_df('stk_limit', limits.assign(up_limit=upper, down_limit=lower))

    quote = _sample_daily(('2014-01-02',)).iloc[[0]].assign(
        ts_code='110009.SH', open=0, high=0, low=0, close=95.22, pre_close=95.22, vol=0, amount=0,
    )
    out = lake._normalize_df('etf_daily_raw', quote)
    assert out[['open', 'high', 'low', 'close']].iloc[0].tolist() == [95.22] * 4
    for invalid in (quote.assign(vol=1), quote.assign(amount=1), quote.assign(low=-1)):
        with pytest.raises(ValueError, match='非正值'):
            lake._normalize_df('etf_daily_raw', invalid)
    with pytest.raises(ValueError, match='非正值'):
        lake._normalize_df('daily_raw', quote)


def test_cb_daily_drops_close_only_and_zero_placeholders(tmp_path, caplog):
    valid = pd.DataFrame([dict(ts_code='113678.SH', trade_date='20250512', pre_close=100,
                               open=103.5, high=103.5, low=103.5, close=103.5, vol=0, amount=0)])
    close_only = valid.assign(open=0, high=0, low=0)
    placeholder = close_only.assign(trade_date='20250513', close=0)
    frame = pd.concat([
        valid,
        placeholder,
        close_only.assign(trade_date='20250514'),
        close_only.assign(ts_code='127001.SZ', trade_date='20261210', vol=8000, amount=1160),
        close_only.assign(ts_code='127002.SZ', trade_date='20261210', vol=8000),
        close_only.assign(ts_code='127003.SZ', trade_date='20261210', amount=1160),
    ], ignore_index=True)
    expected = lake._normalize_df('cb_daily_raw', valid)
    pd.testing.assert_frame_equal(lake._normalize_df('cb_daily_raw', frame), expected)
    assert lake._normalize_df('cb_daily_raw', placeholder).empty
    warning = next(record for record in caplog.records if '127001.SZ' in record.getMessage())
    assert '1 条全零无成交占位、4 条仅有收盘价的记录' in warning.getMessage()
    assert "('127001.SZ', '2026-12-10')" in warning.getMessage()
    assert "('113678.SH', '2025-05-13')" in warning.getMessage()

    lake.upsert_table(tmp_path, 'cb_daily_raw', frame)
    pd.testing.assert_frame_equal(lake.read_table(tmp_path, 'cb_daily_raw'), expected)


@pytest.mark.parametrize(('overrides', 'message'), [
    *[({col: -1}, f'{col} 存在非正值') for col in ('open', 'high', 'low', 'close')],
    *[({col: 0}, f'{col} 存在非正值') for col in ('open', 'high', 'low', 'close')],
    ({'high': 0, 'low': 0}, 'high 存在非正值'),
    ({'open': 103, 'high': 101, 'low': 102}, 'high < low'),
    ({'vol': -1}, 'vol 存在负值'),
    ({'amount': -1}, 'amount 存在负值'),
    ({'open': 0, 'high': 0, 'low': 0, 'vol': -1}, 'open 存在非正值'),
    ({'open': 0, 'high': 0, 'low': 0, 'amount': -1}, 'open 存在非正值'),
    ({'open': 0, 'high': 0, 'low': 0, 'close': -1}, 'open 存在非正值'),
    ({'open': 0, 'high': 0, 'low': 0, 'close': 0, 'vol': 1}, 'open 存在非正值'),
    ({'open': 0, 'high': 0, 'low': 0, 'close': 0, 'amount': 1}, 'open 存在非正值'),
])
def test_cb_daily_corrupt_quotes_still_fail(overrides, message):
    row = dict(ts_code='127001.SZ', trade_date='20261210', pre_close=103.50,
               open=103, high=105, low=102, close=104.67, vol=0, amount=0)
    row.update(overrides)
    with pytest.raises(ValueError, match=message):
        lake._normalize_df('cb_daily_raw', pd.DataFrame([row]))


def test_schema_historical_coverage_checks_remap_and_each_provider_table(caplog):
    day = '2014-01-02'
    current = '001914.SZ'
    prior = '000043.SZ'
    suspended = '555555.SZ'
    missing_master = '666666.SZ'
    codes = [current, *(f'{code:06}.SZ' for code in range(1, 304) if code not in (22, 43))]
    universe = _universe(*codes, suspended, missing_master)
    frames = {
        'daily_raw': _sample_daily((day,)),
        'adj_factor': _sample_adj((day,)),
        'stk_limit': _sample_stk_limit((day,)),
        'daily_basic': _sample_daily_basic((day,)),
    }
    for table, frame in frames.items():
        extras = [] if table == 'adj_factor' else [prior]
        if table in ('adj_factor', 'stk_limit'):
            extras.append(suspended)
        table_codes = codes + extras
        if table == 'stk_limit':
            table_codes = [code for code in table_codes if code != current]
        frame = frame.iloc[[0] * len(table_codes)].assign(ts_code=table_codes)
        frames[table] = updater._align_historical_codes(table, frame, {day})
    frames['suspend_d'] = pd.DataFrame([dict(
        ts_code=suspended, trade_date=day, suspend_type='S', suspend_timing='',
    )])
    warnings = updater._validate_daily_coverage(frames, [day], universe, set(), historical_dates={day})
    assert warnings[0]['missing'] == [missing_master]
    assert missing_master in caplog.text
    assert current in set(frames['stk_limit'].ts_code)
    assert not any(prior in set(frame.ts_code) for frame in frames.values())
    with pytest.raises(RuntimeError, match='全市场键覆盖不符'):
        updater._validate_daily_coverage(frames, [day], universe, set())
    for table in updater.REQUIRED_DAILY_TABLES:
        truncated = {**frames, table: frames[table][frames[table].ts_code.ne(current)]}
        with pytest.raises(RuntimeError, match='全市场键覆盖不符'):
            updater._validate_daily_coverage(truncated, [day], universe, set(), historical_dates={day})
    truncated = {table: frame[frame.ts_code.isin([current, suspended])] for table, frame in frames.items()}
    with pytest.raises(RuntimeError, match='历史主档差异'):
        updater._validate_daily_coverage(truncated, [day], universe, set(), historical_dates={day})
    conflicting = _sample_stk_limit((day,)).assign(ts_code=[current, prior])
    with pytest.raises(RuntimeError, match='历史代码映射字段冲突'):
        updater._align_historical_codes('stk_limit', conflicting, {day})


@pytest.mark.parametrize('day,code,tables', [
    ('2019-07-22', '688033.SH', ('stk_limit',)),
    ('2021-11-15', '920045.BJ', ('adj_factor', 'stk_limit', 'daily_basic')),
])
def test_historical_auxiliary_gaps_are_audited_only_during_bootstrap(day, code, tables, caplog):
    codes = [*(f'{number:06}.SZ' for number in range(1, 100)), code]
    universe = _universe(*codes)
    universe.loc[universe.ts_code.eq(code), 'list_date'] = day
    keys = pd.DataFrame({'ts_code': codes, 'trade_date': day})
    frames = {table: keys.iloc[:-1] if table in tables else keys for table in updater.REQUIRED_DAILY_TABLES}

    exceptions = updater._validate_daily_coverage(frames, [day], universe, set(), historical_dates={day})

    assert exceptions == [
        dict(table=table, trade_date=day, gap_ratio=0.01, missing=[code], extra=[])
        for table in tables
    ]
    for table in tables:
        assert f'历史辅表覆盖差异 {table} {day} 1.000% 缺' in caplog.text
        assert code not in set(frames[table].ts_code)
        recent = {**dict.fromkeys(updater.REQUIRED_DAILY_TABLES, keys), table: frames[table]}
        with pytest.raises(RuntimeError, match=rf'{table} .*缺 1'):
            updater._validate_daily_coverage(recent, [day], universe, set())


@pytest.mark.parametrize('day,listed_count,missing_count,extra', [
    ('2021-11-15', 100, 2, False),  # Two otherwise eligible BJ omissions exceed 1%.
    ('2021-11-15', 100, 100, False),  # Empty required table.
    ('2021-11-15', 6001, 1, False),  # Exactly 6000 rows and only one eligible omission.
    ('2021-11-15', 100, 1, True),  # An eligible omission never excuses an extra key.
    ('2022-01-04', 100, 1, False),  # Outside the launch-year archive window.
])
def test_historical_auxiliary_gaps_outside_exception_abort(day, listed_count, missing_count, extra):
    codes = [*(f'{number:06}.SZ' for number in range(1, listed_count - 1)), '920045.BJ', '920046.BJ']
    universe = _universe(*codes)
    keys = pd.DataFrame({'ts_code': codes, 'trade_date': day})
    aux = keys.iloc[:-missing_count]
    if extra:
        aux = pd.concat([aux, pd.DataFrame([dict(ts_code='689999.SH', trade_date=day)])], ignore_index=True)
    frames = {**dict.fromkeys(updater.REQUIRED_DAILY_TABLES, keys), 'adj_factor': aux}

    with pytest.raises(RuntimeError, match=rf'adj_factor .*缺 {missing_count} .*越界 {int(extra)}'):
        updater._validate_daily_coverage(frames, [day], universe, set(), historical_dates={day})


def test_historical_auxiliary_only_pit_active_keys_are_audited(caplog):
    day = '2022-01-24'
    code = '920239.BJ'
    codes = [f'{number:06}.SZ' for number in range(1, 201)]
    universe = _universe(*codes, code)
    universe.loc[universe.ts_code.eq(code), 'list_date'] = '2021-02-09'
    traded = pd.DataFrame({'ts_code': codes, 'trade_date': day})
    active = pd.DataFrame({'ts_code': [*codes, code], 'trade_date': day})
    frames = dict(daily_raw=traded, daily_basic=traded, adj_factor=active, stk_limit=active,
                  suspend_d=lake.empty_table('suspend_d'))

    assert updater._validate_daily_coverage(frames, [day], universe, set(), historical_dates={day}) == [
        dict(table=table, trade_date=day, gap_ratio=1 / 200, missing=[], extra=[code])
        for table in ('adj_factor', 'stk_limit')
    ] + [dict(trade_date=day, gap_ratio=1 / 201, missing=[code], extra=[])]
    for table in ('adj_factor', 'stk_limit'):
        assert f"历史辅表覆盖差异 {table} {day} 0.500% 缺 [] 额外键 ['{code}']" in caplog.text
    assert frames['suspend_d'].empty
    with pytest.raises(RuntimeError, match=rf"daily_raw .*缺 1 .*{code}"):
        updater._validate_daily_coverage(frames, [day], universe, set())


@pytest.mark.parametrize('table', updater.REQUIRED_DAILY_TABLES)
@pytest.mark.parametrize('historical', [True, False])
def test_daily_coverage_rejects_non_pit_active_key(table, historical):
    day = '2022-01-24'
    outside = '920239.BJ'
    codes = [f'{number:06}.SZ' for number in range(1, 201)]
    universe = _universe(*codes, outside)
    universe.loc[universe.ts_code.eq(outside), 'list_date'] = '2022-01-25'
    traded = pd.DataFrame({'ts_code': codes, 'trade_date': day})
    frames = dict.fromkeys(updater.REQUIRED_DAILY_TABLES, traded)
    frames[table] = pd.DataFrame({'ts_code': [*codes, outside], 'trade_date': day})
    if table == 'daily_raw' and historical:
        # Keep the same keys in the auxiliary feeds to exercise the master check.
        frames = dict.fromkeys(updater.REQUIRED_DAILY_TABLES, frames[table])

    with pytest.raises(RuntimeError, match=rf'{table} .*越界.*{outside}'):
        updater._validate_daily_coverage(frames, [day], universe, set(),
                                         historical_dates={day} if historical else ())


@pytest.mark.parametrize('untraded_count, failure_table', [(2, 'daily_raw'), (3, 'daily_basic')])
def test_historical_auxiliary_only_keys_keep_both_gap_limits(untraded_count, failure_table):
    day = '2022-01-24'
    codes = [f'{number:06}.SZ' for number in range(1, 201 + untraded_count)]
    active = pd.DataFrame({'ts_code': codes, 'trade_date': day})
    traded = active.iloc[:200]
    frames = dict(daily_raw=traded, daily_basic=active, adj_factor=traded, stk_limit=traded)
    with pytest.raises(RuntimeError, match=rf'{failure_table} 全市场键覆盖不符'):
        updater._validate_daily_coverage(frames, [day], _universe(*codes), set(), historical_dates={day})


def test_schema_bootstrap_first_batch_loads_prior_name_baseline(tmp_path, monkeypatch):
    calls, loaded = [], []
    prior_name = pd.DataFrame([dict(
        ts_code='000001.SZ', name='ST Sample', start_date='20130101', end_date='20140601',
    )])

    def fetch(api, params):
        calls.append((api, params))
        if api == 'stock_basic' and params['list_status'] == 'L':
            return _universe('000001.SZ')
        if api == 'trade_cal':
            return pd.DataFrame([dict(exchange=params['exchange'], cal_date=params['start_date'], is_open=1)])
        return prior_name if api == 'namechange' else pd.DataFrame()

    def update(root, **kwargs):
        loaded.append(kwargs)
        return {'snapshot_id': f'snapshot-{len(loaded)}'}

    monkeypatch.setattr(updater, 'run_incremental_update', update)
    updater.run_bootstrap(tmp_path, start_date='20140102', end_date='20150102',
                          index_codes=[], fetch_fn=fetch, qmt_reconcile_fn=None)
    assert [params for api, params in calls if api == 'namechange'] == [{}]
    assert loaded[0]['bootstrap_tables']['namechange'].equals(prior_name)
    assert 'namechange' not in loaded[1]['bootstrap_tables']
    assert loaded[0]['historical_dates'] == ('2014-01-02',)


@pytest.mark.parametrize('missing', [(), ('financial_pit', 'namechange'), ('industry_pit', 'dividend')])
def test_bootstrap_resume_skips_published_year_and_backfills_missing_tables(tmp_path, monkeypatch, missing):
    code = '000001.SZ'
    daily_start = '2014-01-02'
    daily_end = '2015-01-05'
    extensions = {
        'industry_pit': pd.DataFrame([dict(ts_code=code, l1_code='801780.SI', l1_name='银行',
                                           in_date='20130101', out_date=None, src='SW2021')]),
        'financial_pit': pd.DataFrame([dict(ts_code=code, end_date='20140331', ann_date='20140425',
                                            report_type='1', update_flag='0', statement_type='income')]),
        'dividend': pd.DataFrame([dict(ts_code=code, end_date='20131231', ann_date='20140425', div_proc='实施')]),
        'namechange': pd.DataFrame([dict(ts_code=code, name='ST Sample', start_date='20130101')]),
    }
    with lake.staged_transaction(tmp_path) as tx:
        tx.upsert('daily_raw', _sample_daily((daily_start,)).iloc[[0]])
        for table, frame in extensions.items():
            if table not in missing:
                tx.upsert(table, frame)
        tx.commit()

    manifest = json.loads((tmp_path / 'manifest.json').read_text(encoding='utf-8'))
    assert manifest['tables']['daily_raw']['files'][0]['rel_path'].endswith('/tables/daily_raw/year=2014.parquet')
    assert updater._completed_bootstrap_years(tmp_path) == {'2014'}
    calls = []

    def fetch(api, params, **kwargs):
        calls.append((api, params))
        if api == 'stock_basic' and params['list_status'] == 'L':
            return _universe(code)
        if api == 'trade_cal':
            assert params['start_date'] == '20150101'
            return pd.DataFrame([dict(exchange=params['exchange'], cal_date=daily_end, is_open=1)])
        daily = {'daily': _sample_daily, 'adj_factor': _sample_adj,
                 'stk_limit': _sample_stk_limit, 'daily_basic': _sample_daily_basic}
        if api in daily:
            assert params == {'trade_date': '20150105'}
            return daily[api]((daily_end,)).iloc[[0]]
        if api == 'income_vip' and params['period'] == '20140331':
            return extensions['financial_pit'].drop(columns='statement_type')
        table = {'index_member_all': 'industry_pit', 'dividend': 'dividend', 'namechange': 'namechange'}.get(api)
        return extensions[table] if table else pd.DataFrame()

    monkeypatch.setattr(updater, 'tushare_query', fetch)
    result = updater.run_bootstrap(tmp_path, start_date='20140102', end_date='20150105',
                                   index_codes=[], fetch_fn=fetch, qmt_reconcile_fn=None,
                                   resume=True, max_workers=1)
    assert [year['trade_dates'] for year in result['years']] == [[daily_end]]
    extension_apis = dict(industry_pit={'index_member_all'}, financial_pit={'income_vip', 'balancesheet_vip', 'cashflow_vip'},
                          dividend={'dividend'}, namechange={'namechange'})
    for table, apis in extension_apis.items():
        assert bool(apis.intersection(api for api, _ in calls)) == (table in missing)
        pd.testing.assert_frame_equal(
            lake.read_table(tmp_path, table), lake._normalize_df(table, extensions[table]), check_like=True,
        )
    assert lake.read_table(tmp_path, 'daily_raw').trade_date.tolist() == [daily_start, daily_end]
    assert updater._completed_bootstrap_years(tmp_path) == {'2014', '2015'}
    assert updater.run_bootstrap(
        tmp_path, start_date='20140102', end_date='20150105', index_codes=[],
        fetch_fn=never, qmt_reconcile_fn=None, resume=True,
    ) == dict(ok=True, years=[], snapshot_id=result['snapshot_id'])


def test_completed_bootstrap_years_accepts_legacy_partitions_and_ignores_empty_files(tmp_path):
    manifest = {'tables': {'daily_raw': {
        'partitions': {'2014': {'rows': 9}, '2015': {'rows': 0}},
        'files': [{'rel_path': 'tables/daily_raw/year=2016.parquet', 'rows': '1'},
                  {'rel_path': 'tables/daily_raw/year=2017.parquet', 'rows': 0},
                  {'rel_path': 'tables/daily_raw/fake-year=2018.parquet', 'rows': 9}],
    }}}
    assert updater._completed_bootstrap_years(tmp_path, manifest=manifest) == {'2014', '2016'}


def test_schema_out_of_scope_inputs_do_not_relax_recent_coverage():
    day = '2026-12-09'
    active, delisted, prelisted, b_share = '000001.SZ', '000016.SZ', '920014.BJ', '200011.SZ'
    universe = _universe(active, delisted, prelisted).assign(
        list_date=['2000-01-01', '2000-01-01', '2026-12-10'],
        delist_date=['', '2026-10-23', ''],
    )
    frames = {
        'daily_raw': _sample_daily((day,)).assign(ts_code=[active, prelisted]),
        'adj_factor': _sample_adj((day,)).assign(ts_code=[active, delisted]),
        'stk_limit': _sample_stk_limit((day,)).assign(ts_code=[active, b_share]),
        'daily_basic': _sample_daily_basic((day,)).iloc[[0]],
    }
    scoped, excluded = updater._scope_daily_tables(frames, universe)
    assert excluded == {'daily_raw': 1, 'adj_factor': 1, 'stk_limit': 1}
    assert updater._validate_daily_coverage(scoped, [day], universe, set()) == []
    scoped['adj_factor'] = scoped['adj_factor'].iloc[:0]
    with pytest.raises(RuntimeError, match='全市场键覆盖不符'):
        updater._validate_daily_coverage(scoped, [day], universe, set())


def test_schema_only_archived_full_day_halts_explain_historical_auxiliary_keys():
    day = '2014-12-31'
    active, halted = '000001.SZ', '601268.SH'
    universe = _universe(active, halted).assign(delist_date=['', '2015-05-21'])
    frames = {
        'daily_raw': _sample_daily((day,)).iloc[[0]],
        'adj_factor': _sample_adj((day,)).iloc[[0]],
        'stk_limit': _sample_stk_limit((day,)).assign(ts_code=[active, halted]),
        'daily_basic': _sample_daily_basic((day,)).iloc[[0]],
    }

    def archive(api, params):
        assert (api, params) == ('suspend', {'ts_code': halted})
        return pd.DataFrame([dict(ts_code=halted, suspend_date='20140429', resume_date='19000101')])

    assert updater._restore_archived_suspensions(dict(frames), (), universe, set(), never) == []
    previous_trade = {(halted, day)}
    assert updater._restore_archived_suspensions(dict(frames), {day}, universe, previous_trade, never) == []
    split = {**frames, 'daily_basic': _sample_daily_basic((day,)).assign(ts_code=[active, halted])}
    assert updater._restore_archived_suspensions(split, {day}, universe, set(), never) == []
    with pytest.raises(RuntimeError, match='全市场键覆盖不符'):
        updater._validate_daily_coverage(split, [day], universe, set(), historical_dates={day})
    recovered = updater._restore_archived_suspensions(frames, {day}, universe, set(), archive)
    assert [(row['ts_code'], row['trade_date']) for row in recovered] == [(halted, day)]
    assert updater._validate_daily_coverage(frames, [day], universe, set(), historical_dates={day}) == []


def test_schema_live_reads_original_limit_key_for_historical_successor(tmp_path, monkeypatch):
    live = _live_adapter(tmp_path, monkeypatch)
    calls = []

    def fetch(api, params, **kwargs):
        calls.append((api, params['ts_code']))
        if params['ts_code'] == '000043.SZ':
            return _sample_stk_limit(('20140102',)).iloc[[0]].assign(ts_code='000043.SZ')
        return pd.DataFrame()

    monkeypatch.setattr(updater, 'tushare_query', fetch)
    frame = live.read_table('stk_limit', symbols=['001914.SZ'], start_date='20140102', end_date='20140102')
    assert calls == [('stk_limit', '001914.SZ'), ('stk_limit', '000043.SZ')]
    assert frame[['ts_code', 'trade_date', 'has_price_limit']].values.tolist() == [['001914.SZ', '2014-01-02', True]]


def test_schema_report_types_and_dividend_plans_survive_snapshot_upserts(tmp_path):
    reports = pd.DataFrame([
        dict(ts_code='002961.SZ', statement_type='balancesheet', end_date='20131231',
             ann_date='20161209', report_type='1', update_flag='1', comp_type=kind, total_assets=assets)
        for kind, assets in [(2, 200), (7, 700), (None, 0)]
    ])
    lake.upsert_table(tmp_path, 'financial_pit', reports.iloc[:1])
    lake.upsert_table(tmp_path, 'financial_pit', reports.iloc[1:])
    result = lake.read_table(tmp_path, 'financial_pit')
    assert result[['comp_type', 'total_assets']].values.tolist() == [['', 0], ['2', 200], ['7', 700]]

    plans = pd.DataFrame([
        dict(ts_code='600519.SH', end_date='20241231', ann_date='20250403', div_proc='预案',
             cash_div_tax=amount, stk_div=0, record_date=record)
        for amount, record in [(27.673, ''), (27.624, ''), (27.673, '20250625')]
    ])
    forward = lake._normalize_df('dividend', plans)
    backward = lake._normalize_df('dividend', plans.iloc[::-1])
    pd.testing.assert_frame_equal(forward, backward)
    lake.upsert_table(tmp_path, 'dividend', forward)
    lake.upsert_table(tmp_path, 'dividend', plans.iloc[:1])
    result = lake.read_table(tmp_path, 'dividend')
    assert result[['cash_div_tax', 'record_date']].values.tolist() == [[27.624, ''], [27.673, '2025-06-25']]


def test_dividend_undated_proposal_removed_from_snapshot_and_live_read(tmp_path, monkeypatch, caplog):
    proposal = dict(ts_code='600009.SH', end_date='20260630', ann_date=None, div_proc='股东提议',
                    imp_ann_date=None, ex_date=None, record_date=None, pay_date=None,
                    div_listdate=None, cash_div_tax=np.nan)
    fallback = dict(proposal, div_proc='实施', imp_ann_date='20260820', ex_date='20260828',
                    cash_div_tax=0.15)
    raw = pd.DataFrame([proposal, fallback])
    root = tmp_path / 'lake'
    lake.upsert_table(root, 'dividend', raw)
    expected_by_date = {'20260827': [], '20260828': [['实施', '', '2026-08-28']]}
    columns = ['div_proc', 'ann_date', 'pit_date']
    for end_date, expected in expected_by_date.items():
        assert lake.read_table(root, 'dividend', end_date=end_date)[columns].values.tolist() == expected
    with pytest.raises(ValueError, match='表 dividend 写入数据为空'):
        lake.upsert_table(tmp_path / 'empty', 'dividend', raw.iloc[:1])

    live = _live_adapter(tmp_path, monkeypatch)
    monkeypatch.setattr(updater, 'tushare_query', lambda *args, **kwargs: raw)
    for end_date, expected in expected_by_date.items():
        remote = live.read_table('dividend', symbols=['600009.SH'], end_date=end_date, source='tushare')
        assert remote[columns].values.tolist() == expected
    assert '表 dividend 已剔除 1 条' in caplog.text
    monkeypatch.setattr(updater, 'tushare_query', lambda *args, **kwargs: raw.iloc[:1])
    with pytest.raises(ValueError, match='表 dividend 写入数据为空'):
        live.read_table('dividend', symbols=['600009.SH'], source='tushare')


@pytest.mark.parametrize('latest', lake.DIVIDEND_EVENT_DATES)
def test_dividend_no_announcement_uses_latest_event_date(latest):
    event_dates = dict.fromkeys(lake.DIVIDEND_EVENT_DATES, '20260828')
    event_dates[latest] = '20260831'
    raw = pd.DataFrame([dict(ts_code='600009.SH', end_date='20260630', ann_date=pd.NA,
                             div_proc='实施', **event_dates)])
    out = lake._normalize_df('dividend', raw)
    assert out[['ann_date', 'pit_date']].values.tolist() == [['', '2026-08-31']]


@pytest.mark.parametrize('status,imp,expected', [
    ('实施', '20260825', '2026-08-25'),
    ('实施', None, '2026-08-28'),
    ('预案', None, '2026-08-20'),
    ('实施', '20260810', '2026-08-20'),
])
def test_dividend_known_announcement_preserves_visibility(status, imp, expected):
    raw = pd.DataFrame([dict(ts_code='600519.SH', end_date='20260630', ann_date='20260820',
                             div_proc=status, imp_ann_date=imp, ex_date='20260828',
                             record_date='20260827', pay_date='20260831')])
    assert lake._normalize_df('dividend', raw).pit_date.tolist() == [expected]


def test_dividend_duplicate_without_announcement_keeps_later_visibility(tmp_path):
    early = pd.DataFrame([dict(ts_code='600009.SH', end_date='20260630', ann_date=None,
                               div_proc='实施', ex_date='20260828', record_date='20260827')])
    late = early.assign(ex_date='20260831', record_date=None)
    for frame in (late, early):
        lake.upsert_table(tmp_path, 'dividend', frame)
    assert lake.read_table(tmp_path, 'dividend', end_date='20260828').empty
    assert lake.read_table(tmp_path, 'dividend').pit_date.tolist() == ['2026-08-31']


@pytest.mark.parametrize('table,valid,invalid,date_col,expected', [
    ('financial_pit', dict(statement_type='income', end_date='20260630', ann_date=None,
                           f_ann_date='20260831', report_type='1', update_flag='1'),
     {'f_ann_date': None}, 'pit_date', '2026-08-31'),
    ('namechange', dict(name='ST Sample', start_date='20260831', ann_date=None, end_date=None),
     {'start_date': ''}, 'start_date', '2026-08-31'),
    ('industry_pit', dict(src='SW2021', l1_code='801010.SI', l1_name='Sample', in_date='20260831', out_date=None),
     {'in_date': pd.NA}, 'in_date', '2026-08-31'),
    ('stock_basic', dict(list_date='20260831', list_status='L', delist_date=None),
     {'list_date': None}, 'list_date', '2026-08-31'),
    ('stock_basic', dict(list_date='20260831', list_status='D', delist_date='20261201'),
     {'delist_date': ''}, 'delist_date', '2026-12-01'),
])
def test_historical_records_require_usable_visibility_dates(table, valid, invalid, date_col, expected):
    raw = pd.DataFrame([dict(valid, ts_code='600009.SH'), {**valid, **invalid, 'ts_code': '600519.SH'}])
    out = lake._normalize_df(table, raw)
    assert out[['ts_code', date_col]].values.tolist() == [['600009.SH', expected]]
    if table == 'financial_pit':
        assert out.ann_date.tolist() == [expected]
    with pytest.raises(ValueError, match=f'表 {table} 写入数据为空'):
        lake._normalize_df(table, raw.iloc[1:])


@pytest.mark.filterwarnings('error::FutureWarning')
def test_concat_tushare_frames_skips_empty_pages_and_preserves_null_columns():
    first = pd.DataFrame({'ts_code': ['600009.SH'], 'cash_div_tax': [None], 'ann_date': [None]})
    second = pd.DataFrame({'ts_code': ['600519.SH'], 'cash_div_tax': [0.8], 'ann_date': [None]})
    empty = pd.DataFrame(columns=['empty_page_only'])
    out = updater.concat_tushare_frames([first, empty, second])
    assert out.columns.tolist() == first.columns.tolist()
    assert out.ts_code.tolist() == ['600009.SH', '600519.SH']
    assert out.cash_div_tax.isna().tolist() == [True, False]
    assert out.cash_div_tax.iloc[1] == 0.8
    assert out.ann_date.isna().all()


def test_schema_live_qmt_fields_sort_amount_and_422(tmp_path, monkeypatch):
    monkeypatch.delenv('QUANT_DATA_LAKE_BYPASS', raising=False)
    root = tmp_path / 'lake'
    days = ['20241231', '20250102']
    raw = _sample_daily(tuple(days)).assign(open=11., high=12., low=10., close=11.,
                                            pre_close=10., change=1., pct_chg=10., vol=5., amount=12.34)
    lake.upsert_table(root, 'daily_raw', raw)
    cached = LakeAdapter(tmp_path / 'work', lake_root=root)
    args = dict(start_date=days[0], end_date=days[-1], symbols=['600519.SH', '000001.SZ'])
    expected = cached.read_table('daily_raw', **args)
    projected = cached.read_table('daily_raw', **args, fields=['amount', 'ts_code', 'pct_chg'])
    live = _live_adapter(tmp_path, monkeypatch)
    monkeypatch.setattr(updater, 'QMT_BASE_URL', 'http://127.0.0.1:8002')
    monkeypatch.setattr(updater, '_get_json', lambda url, **kwargs: {'bars': [
        dict(date=day, open=11., high=12., low=10., close=11., preClose=10., volume=5., amount=12340.)
        for day in reversed(days)
    ]})
    monkeypatch.setattr(updater, 'tushare_query', lambda api, params, **kwargs: raw.iloc[::-1])
    assert tuple(expected.columns) == lake.OHLCV_COLUMNS
    assert list(zip(expected.ts_code, expected.trade_date)) == sorted(zip(expected.ts_code, expected.trade_date))
    pd.testing.assert_frame_equal(live.read_table('daily_raw', **args), expected)
    pd.testing.assert_frame_equal(live.read_table('daily_raw', **args, source='tushare'), expected)
    pd.testing.assert_frame_equal(
        live.read_table('daily_raw', **args, fields=' amount,ts_code, pct_chg '),
        projected,
    )
    cb = updater.qmt_fetch_raw_ohlcv(['110009.SH'], *days, amount_divisor=10000)
    assert cb.amount.tolist() == [1.234, 1.234]

    def illegal(url, **kwargs):
        raise HTTPError(url, 422, 'invalid parameters', None, None)

    monkeypatch.setattr(updater, '_get_json', illegal)
    monkeypatch.setattr(updater, 'tushare_query', never)
    for source in ('auto', 'qmt_8002'):
        with pytest.raises(router.NonFallbackClientError) as error:
            live.read_table('daily_raw', **args, source=source)
        assert error.value.status_code == 422 and error.value.source == 'qmt_8002'


def test_schema_calendar_and_etf_no_symbols_use_the_correct_query(tmp_path, monkeypatch):
    live = _live_adapter(tmp_path, monkeypatch)
    monkeypatch.setattr(updater, 'QMT_BASE_URL', 'http://127.0.0.1:8002')
    calls, urls = [], []
    calendar = pd.DataFrame([
        dict(exchange='SSE', cal_date=day, is_open=opened, pretrade_date=previous)
        for day, opened, previous in [('20241231', 1, '20241230'), ('20250101', 0, '20241231'),
                                       ('20250102', 1, '20241231')]
    ])

    def fetch(api, params, **kwargs):
        calls.append((api, dict(params)))
        if api == 'trade_cal':
            return calendar
        assert api == 'fund_daily'
        return _sample_daily((params['trade_date'],))

    def qmt(url, **kwargs):
        urls.append(url)
        return {'calendar': ['20250102', '20241231']}

    monkeypatch.setattr(updater, 'tushare_query', fetch)
    monkeypatch.setattr(updater, '_get_json', qmt)
    dates = dict(start_date='20241231', end_date='20250102')
    opened = live.read_table('trade_cal', **dates, params={'exchange': 'SH', 'is_open': '1'})
    assert urllib.parse.parse_qs(urllib.parse.urlsplit(urls[0]).query) == {
        'market': ['SH'], 'start_time': ['20241231'], 'end_time': ['20250102'],
    }
    assert opened.cal_date.tolist() == ['2024-12-31', '2025-01-02']
    assert str(opened.is_open.dtype) == 'int8'
    complete = live.read_table('trade_cal', **dates, params={'exchange': 'SSE'})
    assert complete.is_open.tolist() == [1, 0, 1]
    prior = live.read_table('trade_cal', **dates, params={'exchange': 'SSE', 'is_open': 1},
                            fields='cal_date,pretrade_date')
    assert prior.pretrade_date.tolist() == ['2024-12-30', '2024-12-31']
    live.read_table('trade_cal', start_date='20991230', end_date='20991231',
                    params={'exchange': 'SSE', 'is_open': 1})
    assert len(urls) == 1
    result = live.read_table('etf_daily_raw', **dates)
    assert len(result) == 4
    assert [params for api, params in calls if api == 'fund_daily'] == [
        {'trade_date': '20241231'}, {'trade_date': '20250102'},
    ]


def test_schema_tushare_pit_and_special_tables_match_cache(tmp_path, monkeypatch):
    monkeypatch.delenv('QUANT_DATA_LAKE_BYPASS', raising=False)
    code, index = '000001.SZ', '000300.SH'
    dividend = pd.DataFrame([dict(ts_code=code, end_date='20231231', ann_date='20240401',
                                  imp_ann_date='20250102', div_proc='实施', cash_div_tax=0.5)])
    basic = _universe(code, '000002.SZ', '000003.SZ').assign(
        list_status=['L', 'D', 'P'], list_date='20000101', delist_date=[None, '20241231', None],
    )
    names = pd.DataFrame([dict(ts_code=code, name='ST Sample', start_date='20200101', end_date=None)])
    details = pd.DataFrame([dict(ts_code=code, end_date='20240930', ann_date='20241031',
                                 f_ann_date='20250102', report_type='1', update_flag='1')])
    industries = pd.DataFrame([
        dict(ts_code=code, l1_code='801010.SI', l1_name='Old', in_date='20200101', out_date='20250102', is_new='N'),
        dict(ts_code=code, l1_code='801020.SI', l1_name='New', in_date='20250102', out_date=None, is_new='Y'),
    ])
    weights = pd.DataFrame([dict(index_code=index, con_code=code, trade_date='20250102', weight=0.5)])
    fixtures = {
        'dividend': dividend, 'stock_basic': basic, 'namechange': names,
        'industry_pit': lake.prepare_industry_pit(industries), 'index_weight': weights,
        'financial_pit': pd.concat([details.assign(statement_type=api)
                                    for api in ('income', 'balancesheet', 'cashflow')]),
        'stk_limit': _sample_stk_limit(('20250102',)).iloc[[0]].assign(up_limit=0., down_limit=0.),
        'cb_daily_raw': _sample_daily(('20250102',)).iloc[[0]],
    }
    root = tmp_path / 'lake'
    with lake.staged_transaction(root) as tx:
        for table, frame in fixtures.items():
            tx.upsert(table, frame)
        manifest = tx.commit()
    assert manifest['tables']['stk_limit']['update_scope'] == 'daily'
    assert manifest['tables']['financial_pit']['update_scope'] == 'bootstrap_extension'
    cached = LakeAdapter(tmp_path / 'work', lake_root=root)
    dates = dict(start_date='20250102', end_date='20250103')
    args_by_table = {
        table: {**dates, 'symbols': [index] if table == 'index_weight' else None if table == 'stock_basic' else [code]}
        for table in (*fixtures, 'suspend_d')
    }
    expected = {table: cached.read_table(table, **args) for table, args in args_by_table.items()}
    live = _live_adapter(tmp_path, monkeypatch)
    calls = []

    def fetch(api, params, **kwargs):
        calls.append((api, params))
        if api == 'stock_basic':
            return basic[basic.list_status.eq(params['list_status'])]
        if api == 'index_member_all':
            return industries[industries.is_new.eq(params['is_new'])]
        if api in ('income', 'balancesheet', 'cashflow'):
            return details
        if api == 'fina_indicator':
            return details.drop(columns=['report_type', 'update_flag']).assign(roe=11.5)
        if api == 'suspend_d':
            return pd.DataFrame(columns=['suspend_type', 'trade_date', 'ts_code'])
        if api == 'cb_daily':
            return fixtures['cb_daily_raw']
        return fixtures[api]

    monkeypatch.setattr(updater, 'tushare_query', fetch)
    monkeypatch.setattr(updater, '_get_json', never)
    for table, args in args_by_table.items():
        pd.testing.assert_frame_equal(live.read_table(table, **args), expected[table])
    assert ('index_weight', {'index_code': index, 'start_date': '20250102', 'end_date': '20250103'}) in calls
    assert [params for api, params in calls if api == 'dividend'] == [{'ts_code': code}]
    assert [p['list_status'] for api, p in calls if api == 'stock_basic'] == ['L', 'D', 'P']
    assert [p['is_new'] for api, p in calls if api == 'index_member_all'] == ['Y', 'N']
    indicator = live.read_table('financial_pit', **dates, symbols=[code],
                                params={'statement_type': 'fina_indicator'})
    assert indicator[['statement_type', 'roe']].values.tolist() == [['fina_indicator', 11.5]]
    assert live.read_table('industry_pit', **dates, symbols=[code]).out_date.tolist() == ['']


def test_schema_cb_page_cap_and_fields_normalization(monkeypatch):
    calls = []

    def page(url, payload, **kwargs):
        limit, offset = (payload['params'][name] for name in ('limit', 'offset'))
        calls.append((limit, offset, payload['fields']))
        return {'code': 0, 'data': {'fields': ['ts_code', 'trade_date'],
                                   'items': [['110009.SH', str(i)] for i in range(offset, min(offset + limit, 2001))]}}

    monkeypatch.setattr(updater, '_tushare_token', lambda: 'test-token')
    monkeypatch.setattr(updater, '_post_json', page)
    assert len(updater.tushare_query('cb_daily', {}, fields=['ts_code', 'trade_date'], sleep_s=0)) == 2001
    assert calls == [(2000, 0, 'ts_code,trade_date'), (2000, 2000, 'ts_code,trade_date')]


# --- DL-001: QMT 8002 GET contract + list bars + ms epoch in Asia/Shanghai ---
def test_dl001_qmt_get_contract_and_ms_timestamp(monkeypatch):
    seen_urls = []

    def fake_get_json(url, *, timeout=30, max_retries=3):
        seen_urls.append(url)
        return {
            'stock_code': '000001.SZ',
            'bars': [
                {'time': 1735574400000, 'close': 11.7},   # 2024-12-31 00:00:00 +08:00
                {'time': 1735747200000, 'close': 11.43},  # 2025-01-02 00:00:00 +08:00
            ],
        }

    monkeypatch.setattr(updater, '_get_json', fake_get_json)
    df = updater.qmt_fetch_raw_close(['000001.SZ'], '2024-12-31', '2025-01-02')
    assert len(seen_urls) == 1
    parsed = urllib.parse.urlparse(seen_urls[0])
    qs = urllib.parse.parse_qs(parsed.query)
    assert parsed.path.endswith('/api/v1/market_data')
    assert qs['stock_code'] == ['000001.SZ']
    assert qs['dividend_type'] == ['none']
    assert df['trade_date'].tolist() == ['2024-12-31', '2025-01-02']
    assert df['close'].tolist() == [11.7, 11.43]


# --- DL-002: Transactional snapshot rollback on QMT reconcile failure ---
def test_dl002_failed_reconcile_preserves_old_snapshot(tmp_path):
    lake.upsert_table(tmp_path, 'daily_raw', _sample_daily(('2024-12-30',), close_a=10.0))
    before = lake.verify_manifest(tmp_path)
    assert before['ok'] is True

    def fetch_fn(api_name, params):
        d = params['trade_date']
        if api_name == 'daily':
            return _sample_daily((d,), close_a=10.5)
        if api_name == 'adj_factor':
            return _sample_adj((d,))
        if api_name == 'stk_limit':
            return _sample_stk_limit((d,))
        if api_name == 'daily_basic':
            return _sample_daily_basic((d,))
        return pd.DataFrame()

    def bad_qmt(syms, s, e):
        return pd.DataFrame([
            {'ts_code': '000001.SZ', 'trade_date': '2024-12-31', 'close': 12.0},  # mismatch vs 10.5
            {'ts_code': '600519.SH', 'trade_date': '2024-12-31', 'close': 1505.0},
        ])

    with pytest.raises(RuntimeError, match='跨源对账失败'):
        updater.run_incremental_update(
            tmp_path,
            trade_dates=['2024-12-31'],
            fetch_fn=fetch_fn,
            qmt_reconcile_fn=bad_qmt,
            reconcile_symbols=['000001.SZ', '600519.SH'],
            stock_universe=_universe('000001.SZ', '600519.SH'),
        )
    after = lake.verify_manifest(tmp_path)
    assert after['ok'] is True
    assert after['snapshot_id'] == before['snapshot_id']
    assert after['manifest_sha256'] == before['manifest_sha256']
    df = lake.read_table(tmp_path, 'daily_raw')
    assert df['trade_date'].unique().tolist() == ['2024-12-30']


# --- DL-003: Manifest pins exact files; untracked partitions ignored ---
def test_dl003_read_table_ignores_untracked_partition(tmp_path):
    res = lake.upsert_table(tmp_path, 'daily_raw', _sample_daily(('2024-12-30',)))
    snap_dir = tmp_path / 'snapshots' / res['snapshot_id'] / 'tables' / 'daily_raw'
    # Drop an untracked extra year partition in the snapshot directory
    _sample_daily(('2025-01-02',)).to_parquet(snap_dir / 'year=2025.parquet', index=False)
    assert lake.verify_manifest(tmp_path)['ok'] is True
    df = lake.read_table(tmp_path, 'daily_raw')
    assert df['trade_date'].unique().tolist() == ['2024-12-30']


# --- DL-004: OS-level cross-process writer lock blocks second live process ---
def test_dl004_os_writer_lock_blocks_second_process(tmp_path):
    with lake.writer_lock(tmp_path):
        code = (
            'import pathlib, shared_data_lake as lake\n'
            f'p = pathlib.Path(r"{tmp_path}")\n'
            'try:\n'
            '    with lake.writer_lock(p):\n'
            '        print("ACQUIRED_UNEXPECTEDLY")\n'
            'except RuntimeError:\n'
            '    print("LOCK_BLOCKED_OK")\n'
        )
        proc = subprocess.run(
            [sys.executable, '-B', '-c', code],
            cwd=Path(__file__).resolve().parent,
            capture_output=True, text=True, timeout=15,
        )
        assert proc.returncode == 0
        assert 'LOCK_BLOCKED_OK' in proc.stdout


# --- DL-005 & DL-006: Chunked full refetch, truncated/empty refetch aborts, preserves future rows ---
def test_dl005_dl006_drift_refetch_validation_and_chunking(tmp_path):
    lake.upsert_table(
        tmp_path, 'adj_factor',
        pd.DataFrame([
            {'ts_code': '000001.SZ', 'trade_date': '2023-06-01', 'adj_factor': 1.2},
            {'ts_code': '000001.SZ', 'trade_date': '2024-12-31', 'adj_factor': 1.5},
            {'ts_code': '000001.SZ', 'trade_date': '2025-02-05', 'adj_factor': 1.5},
            {'ts_code': '600519.SH', 'trade_date': '2024-12-31', 'adj_factor': 8.0},
        ]),
    )
    # Truncated refetch missing 2023-06-01 must abort and leave old snapshot untouched
    with pytest.raises(RuntimeError, match='疑似被截断'):
        lake.upsert_table(
            tmp_path, 'adj_factor',
            pd.DataFrame([{'ts_code': '000001.SZ', 'trade_date': '2024-12-31', 'adj_factor': 1.8}]),
            full_refetch_fn=lambda tbl, syms: pd.DataFrame([
                {'ts_code': '000001.SZ', 'trade_date': '2024-12-31', 'adj_factor': 1.8},
            ]),
        )
    # Backfilling up to 2024-12-31 must preserve existing 2025-02-05 row
    lake.upsert_table(
        tmp_path, 'adj_factor',
        pd.DataFrame([{'ts_code': '000001.SZ', 'trade_date': '2024-12-31', 'adj_factor': 1.8}]),
        full_refetch_fn=lambda tbl, syms: pd.DataFrame([
            {'ts_code': '000001.SZ', 'trade_date': '2023-06-01', 'adj_factor': 1.44},
            {'ts_code': '000001.SZ', 'trade_date': '2024-12-31', 'adj_factor': 1.8},
        ]),
    )
    df = lake.read_table(tmp_path, 'adj_factor', symbols=['000001.SZ'])
    assert df['trade_date'].tolist() == ['2023-06-01', '2024-12-31', '2025-02-05']
    assert df.loc[df['trade_date'] == '2023-06-01', 'adj_factor'].iloc[0] == pytest.approx(1.44)

    chunks = updater._chunked_date_ranges('2005-01-01', '2026-12-09', chunk_years=5)
    assert len(chunks) == 5
    assert chunks[0] == ('20050101', '20091231')
    assert chunks[-1] == ('20250101', '20261209')


# --- DL-007: 6th-day restatement & open-price drift & holiday trade_cal window ---
def test_dl007_full_overlap_ohlcv_drift_and_holiday_calendar(tmp_path):
    dates = ['2024-12-31', '2025-01-02', '2025-01-03', '2025-01-06', '2025-01-07', '2025-01-08', '2025-01-09']
    lake.upsert_table(tmp_path, 'daily_raw', _sample_daily(dates, close_a=10.0, open_a=9.90))
    # Change open on 2024-12-31 (7th day from tail -> would have been missed by tail-5 & close-only check)
    drifted = _sample_daily(('2024-12-31',), close_a=10.0, open_a=9.85)
    with pytest.raises(lake.DataDriftDetectedError):
        lake.upsert_table(tmp_path, 'daily_raw', drifted)

    # Holiday window: Oct 9, 2025 should still retrieve Sep 29/30 open trading days
    def fake_cal(api, params):
        return pd.DataFrame({'cal_date': ['20250925', '20250926', '20250929', '20250930', '20251009']})

    picked = updater.select_recent_open_trade_dates(date(2025, 10, 9), lookback_open_days=5, fetch_fn=fake_cal)
    assert picked == ['2025-09-25', '2025-09-26', '2025-09-29', '2025-09-30', '2025-10-09']


# --- DL-008 & DL-009: Required table empty fails, retry works, partial QMT coverage rejected ---
def test_dl008_dl009_required_empty_fails_and_partial_qmt_rejected(tmp_path):
    def missing_day_fetch(api_name, params):
        if api_name == 'daily' and params['trade_date'] == '20241231':
            return pd.DataFrame()
        d = params['trade_date']
        if api_name == 'daily':
            return _sample_daily((d,))
        if api_name == 'adj_factor':
            return _sample_adj((d,))
        if api_name == 'stk_limit':
            return _sample_stk_limit((d,))
        if api_name == 'daily_basic':
            return _sample_daily_basic((d,))
        return pd.DataFrame()

    with pytest.raises(RuntimeError, match='返回空数据，阻断发布'):
        updater.run_incremental_update(
            tmp_path, trade_dates=['2024-12-30', '2024-12-31'],
            fetch_fn=missing_day_fetch, qmt_reconcile_fn=None,
        )

    # Partial QMT coverage (1 of 4 expected keys) must fail
    qmt_1 = pd.DataFrame([{'ts_code': '000001.SZ', 'trade_date': '2024-12-30', 'close': 10.0}])
    ts_4 = _sample_daily(('2024-12-30', '2024-12-31'))
    rec = lake.reconcile_cross_source(qmt_1, ts_4, min_coverage_ratio=1.0)
    assert rec['ok'] is False
    assert rec['coverage_ratio'] == pytest.approx(0.25)


# --- DL-010, DL-011, DL-012, DL-013, DL-014, DL-015: Real Tushare schemas & PIT ---
def test_dl010_to_dl015_real_tushare_boundaries_and_pit(tmp_path):
    # DL-010: stk_limit with .BJ no-limit day (down_limit=0.0, up_limit=99999.99)
    lake.upsert_table(tmp_path, 'stk_limit', _sample_stk_limit(('2025-12-31',), include_bj_nolimit=True))
    lim = lake.read_table(tmp_path, 'stk_limit')
    assert len(lim) == 3
    assert bool(lim.loc[lim['ts_code'] == '920045.BJ', 'has_price_limit'].iloc[0]) is False
    assert bool(lim.loc[lim['ts_code'] == '000001.SZ', 'has_price_limit'].iloc[0]) is True

    # DL-011: suspend_d preserves both R and S on the same stock & day
    lake.upsert_table(
        tmp_path, 'suspend_d',
        pd.DataFrame([
            {'ts_code': '600225.SH', 'trade_date': '20250207', 'suspend_type': 'R', 'suspend_timing': None},
            {'ts_code': '600225.SH', 'trade_date': '20250207', 'suspend_type': 'S', 'suspend_timing': '09:30-09:40'},
        ]),
    )
    susp = lake.read_table(tmp_path, 'suspend_d')
    assert sorted(susp['suspend_type'].tolist()) == ['R', 'S']

    # DL-012: dividend PIT prevents lookahead from ann_date vs imp_ann_date
    lake.upsert_table(
        tmp_path, 'dividend',
        pd.DataFrame([
            {
                'ts_code': '600519.SH', 'end_date': '20251231', 'ann_date': '20260417',
                'imp_ann_date': None, 'div_proc': '预案', 'cash_div_tax': 27.993, 'ex_date': None,
            },
            {
                'ts_code': '600519.SH', 'end_date': '20251231', 'ann_date': '20260417',
                'imp_ann_date': '20260622', 'div_proc': '实施', 'cash_div_tax': 28.02423, 'ex_date': '20260626',
            },
        ]),
    )
    div_apr = lake.read_table(tmp_path, 'dividend', end_date='2026-04-17')
    assert div_apr['div_proc'].tolist() == ['预案']
    div_jun = lake.read_table(tmp_path, 'dividend', end_date='2026-06-22')
    assert len(div_jun) == 2

    # DL-013: financial_pit keeps statement_type distinct & partitions by f_ann_date PIT
    lake.upsert_table(
        tmp_path, 'financial_pit',
        pd.DataFrame([
            {
                'ts_code': '000001.SZ', 'statement_type': 'income', 'end_date': '20241231',
                'ann_date': '20250315', 'f_ann_date': '20250315', 'report_type': '1', 'update_flag': '0',
            },
            {
                'ts_code': '000001.SZ', 'statement_type': 'balancesheet', 'end_date': '2024-12-31',
                'ann_date': '20250315', 'f_ann_date': '20250315', 'report_type': '1', 'update_flag': '0',
            },
            {
                'ts_code': '600225.SH', 'statement_type': 'income', 'end_date': '20241231',
                'ann_date': '20250501', 'f_ann_date': '20260501', 'report_type': '1', 'update_flag': '1',
            },
        ]),
    )
    fin_2025 = lake.read_table(tmp_path, 'financial_pit', end_date='2025-05-01')
    assert sorted(fin_2025['statement_type'].tolist()) == ['balancesheet', 'income']
    assert '600225.SH' not in set(fin_2025['ts_code'])

    # DL-014: industry_pit requires out_date and respects PIT interval
    raw_ind = pd.DataFrame([
        {'ts_code': '000532.SZ', 'l1_code': '801010.SI', 'l1_name': '农林牧渔', 'in_date': '20140221', 'out_date': '20210729'},
        {'ts_code': '000001.SZ', 'l1_code': '801780.SI', 'l1_name': '银行', 'in_date': '20140221', 'out_date': None},
    ])
    lake.upsert_table(tmp_path, 'industry_pit', lake.prepare_industry_pit(raw_ind, src='SW2021'))
    ind_2022 = lake.read_table(tmp_path, 'industry_pit', end_date='2022-01-01')
    assert ind_2022['ts_code'].tolist() == ['000001.SZ']

    # DL-015: Reject impossible calendar date & bad daily_basic numbers; normalize string numerics
    with pytest.raises(ValueError, match='不存在的日历日期'):
        lake.upsert_table(tmp_path, 'daily_basic', pd.DataFrame([
            {'ts_code': '000001.SZ', 'trade_date': '2025-02-31', 'close': 10.0, 'total_mv': 100.0, 'circ_mv': 90.0}
        ]))
    with pytest.raises(ValueError, match='无法解析的非数值'):
        lake.upsert_table(tmp_path, 'daily_basic', pd.DataFrame([
            {'ts_code': '000001.SZ', 'trade_date': '2025-02-28', 'close': 10.0, 'total_mv': 100.0, 'circ_mv': 'bad'}
        ]))
    # String numeric adj_factor coerced to float64 cleanly
    lake.upsert_table(tmp_path, 'adj_factor', pd.DataFrame([
        {'ts_code': '000001.SZ', 'trade_date': '20250102', 'adj_factor': '1.55'}
    ]))
    adj_df = lake.read_table(tmp_path, 'adj_factor', symbols=['000001.SZ'])
    assert str(adj_df['adj_factor'].dtype) == 'float64'


# --- DL-017, DL-018, DL-019: Strict live parity gate ---
def test_dl017_dl018_dl019_live_parity_strict_boundaries():
    c_led = _make_ledger(40, fmt='%Y-%m-%d')
    l_led_compact = _make_ledger(40, fmt='%Y%m%d')

    # DL-019: Exact 50bp CAGR & 100bp MDD & mixed YYYYMMDD vs YYYY-MM-DD must PASS
    res_ok = parity.evaluate_live_parity(
        {'screening_status': 'PASS', 'evidence_status': 'clear', 'cagr': 0.180, 'mdd': 0.150},
        {'screening_status': 'PASS', 'evidence_status': 'clear', 'cagr': 0.185, 'mdd': 0.160},
        c_led, l_led_compact,
        cache_trade_count=200, live_trade_count=202,
        live_account_checks_ok=True,
    )
    assert res_ok['passed'] is True
    assert res_ok['status'] == 'PARITY_PASS'

    # DL2-007: Live evidence_status != 'clear' must FAIL
    res_bad_ev = parity.evaluate_live_parity(
        {'screening_status': 'PASS', 'evidence_status': 'clear', 'cagr': 0.180, 'mdd': 0.150},
        {'screening_status': 'PASS', 'evidence_status': 'blocked', 'cagr': 0.180, 'mdd': 0.150},
        c_led, l_led_compact,
        cache_trade_count=200, live_trade_count=200,
        live_account_checks_ok=True,
    )
    assert res_bad_ev['passed'] is False

    # DL-017: String 'false' for live_account_checks_ok must FAIL
    res_str_bool = parity.evaluate_live_parity(
        {'screening_status': 'PASS', 'cagr': 0.18, 'mdd': 0.15},
        {'screening_status': 'PASS', 'cagr': 0.18, 'mdd': 0.15},
        c_led, c_led,
        cache_trade_count=200, live_trade_count=200,
        live_account_checks_ok='false',  # type: ignore[arg-type]
    )
    assert res_str_bool['passed'] is False

    # DL-017: Missing last day on live ledger must FAIL even if overlap >= 99%
    c_200 = _make_ledger(200)
    l_199 = c_200.iloc[:-1].copy()
    c_200_mod = c_200.copy()
    c_200_mod.iloc[-1, c_200_mod.columns.get_loc('equity')] *= 2.0
    res_missing_end = parity.evaluate_live_parity(
        {'screening_status': 'PASS', 'cagr': 0.18, 'mdd': 0.15},
        {'screening_status': 'PASS', 'cagr': 0.18, 'mdd': 0.15},
        c_200_mod, l_199,
        cache_trade_count=200, live_trade_count=200,
        live_account_checks_ok=True,
    )
    assert res_missing_end['passed'] is False

    # DL-018: Zero/negative/inf equities & float trade count 199.5 must FAIL
    bad_inf = c_led.copy()
    bad_inf.iloc[10, bad_inf.columns.get_loc('equity')] = float('inf')
    res_inf = parity.evaluate_live_parity(
        {'screening_status': 'PASS', 'cagr': 0.18, 'mdd': 0.15},
        {'screening_status': 'PASS', 'cagr': 0.18, 'mdd': 0.15},
        bad_inf, bad_inf,
        cache_trade_count=199, live_trade_count=199.5,  # type: ignore[arg-type]
        live_account_checks_ok=True,
    )
    assert res_inf['passed'] is False


# --- DL-016 / DL2-009: Stage 5 dual_audit_runner enforces mandatory live_parity metadata & bindings ---
def test_dl016_dual_audit_blocks_without_live_parity_receipt(tmp_path):
    audit_dir = tmp_path / 'dual-audit'
    audit_dir.mkdir()
    pkt = audit_dir / 'r1_blind_packet.txt'
    pkt.write_text('blind packet', encoding='utf-8')
    v1 = tmp_path / 'v1_result.json'
    v1.write_text(json.dumps({'screening_status': 'PASS', 'evidence_status': 'clear', 'cagr': 0.2, 'mdd': 0.1}), encoding='utf-8')
    # Even if live_parity_report.json exists on disk, omitting state['live_parity'] must be rejected (DL2-009)
    (tmp_path / 'live_parity_report.json').write_text(
        json.dumps({'status': 'PARITY_PASS', 'passed': True}), encoding='utf-8'
    )
    state = {'r1': {'path': 'dual-audit/r1_blind_packet.txt'}, 'v1': {'path': 'v1_result.json'}}
    with pytest.raises(ValueError, match='Stage 4.5 实时数据复核'):
        dual_audit_runner.run_dual_audit_and_health(
            tmp_path, {'execution_host': 'windows'}, state,
            audit_route={'model': 'x', 'effort': 'high'},
            capture_fn=None, diagnostic_fn=str, plain_file_fn=Path,
        )


# --- DL2-001: Real WSL2 Ubuntu-24.04 exit code preservation + setsid orphan cleanup + force-kill watchdog ---
def test_dl2_001_wsl_exit_code_and_orphan_cleanup():
    import subprocess
    import time as _time

    cmd = runtime_placement.build_wsl_command(['echo', 'hi'], work_wsl='/tmp', timeout_seconds=60)
    assert '--exec' in cmd
    assert any(item.startswith('QUANT_WSL_RUN_TAG=qwl_') for item in cmd)

    # 1) Exit code 7 preserved + setsid child killed
    marker = f'qwl_probe_{_time.time_ns()}'
    pat = f'[q]{marker[1:]}'
    cmd7 = runtime_placement.build_wsl_command(
        ['bash', '-c', f'setsid bash -c "sleep 25; echo {marker}" </dev/null >/dev/null 2>&1 & sleep 0.2; exit 7'],
        work_wsl='/tmp',
        timeout_seconds=10,
    )
    res7 = subprocess.run(cmd7, capture_output=True, text=True, timeout=15)
    assert res7.returncode == 7
    chk7 = subprocess.run(
        ['wsl.exe', '-d', 'Ubuntu-24.04', '-u', 'wjc', '--exec', '/bin/bash', '-c', f'pgrep -f "{pat}" || true'],
        capture_output=True, text=True, timeout=10,
    )
    assert chk7.stdout.strip() == ''

    # 2) Timeout kills detached setsid child
    marker_to = f'qwl_to_{_time.time_ns()}'
    pat_to = f'[q]{marker_to[1:]}'
    cmd_to = runtime_placement.build_wsl_command(
        ['bash', '-c', f'setsid bash -c "sleep 25; echo {marker_to}" </dev/null >/dev/null 2>&1 & sleep 20'],
        work_wsl='/tmp',
        timeout_seconds=2,
    )
    res_to = subprocess.run(cmd_to, capture_output=True, text=True, timeout=15)
    assert res_to.returncode != 0
    chk_to = subprocess.run(
        ['wsl.exe', '-d', 'Ubuntu-24.04', '-u', 'wjc', '--exec', '/bin/bash', '-c', f'pgrep -f "{pat_to}" || true'],
        capture_output=True, text=True, timeout=10,
    )
    assert chk_to.stdout.strip() == ''


# --- DL2-004: Refetch prefix truncation & middle-day drop rejected ---
def test_dl2_004_refetch_rejects_prefix_truncation_and_middle_drop(tmp_path):
    base = pd.DataFrame([
        {'ts_code': '000001.SZ', 'trade_date': '2024-12-31', 'open': 11.5, 'high': 11.8, 'low': 11.4, 'close': 11.70, 'vol': 100.0, 'amount': 1170.0},
        {'ts_code': '000001.SZ', 'trade_date': '2025-01-02', 'open': 9.0, 'high': 9.2, 'low': 8.9, 'close': 9.00, 'vol': 100.0, 'amount': 900.0},
        {'ts_code': '000001.SZ', 'trade_date': '2025-01-03', 'open': 11.3, 'high': 11.5, 'low': 11.2, 'close': 11.40, 'vol': 100.0, 'amount': 1140.0},
    ])
    lake.upsert_table(tmp_path, 'daily_raw', base)
    incoming = pd.DataFrame([
        {'ts_code': '000001.SZ', 'trade_date': '2025-01-02', 'open': 11.4, 'high': 11.6, 'low': 11.3, 'close': 11.43, 'vol': 100.0, 'amount': 1143.0},
    ])
    # Prefix-only refetch (ends at 2024-12-31) must be rejected
    with pytest.raises(RuntimeError, match='缺失触发漂移或本次入参交易日'):
        lake.upsert_table(
            tmp_path, 'daily_raw', incoming,
            full_refetch_fn=lambda t, syms: base[base['trade_date'] == '2024-12-31'].copy(),
        )
    # Missing middle day (2025-01-02 dropped) must be rejected
    with pytest.raises(RuntimeError, match='缺失触发漂移或本次入参交易日'):
        lake.upsert_table(
            tmp_path, 'daily_raw', incoming,
            full_refetch_fn=lambda t, syms: base[base['trade_date'] != '2025-01-02'].copy(),
        )


# --- DL2-005: Single authoritative commit point current.json even if root manifest.json is locked ---
def test_dl2_005_single_commit_point_resists_locked_compat_manifest(tmp_path, monkeypatch):
    d1 = pd.DataFrame([
        {'ts_code': '000001.SZ', 'trade_date': '2024-12-31', 'open': 11.5, 'high': 11.8, 'low': 11.4, 'close': 11.70, 'vol': 100.0, 'amount': 1170.0},
    ])
    lake.upsert_table(tmp_path, 'daily_raw', d1)
    d2 = pd.DataFrame([
        {'ts_code': '000001.SZ', 'trade_date': '2025-01-02', 'open': 11.4, 'high': 11.6, 'low': 11.3, 'close': 11.43, 'vol': 100.0, 'amount': 1143.0},
    ])
    orig_write = lake._atomic_write_json

    def _fail_root_manifest(path, payload):
        if Path(path) == tmp_path / lake.MANIFEST_NAME:
            raise PermissionError('simulated Windows reader lock on root manifest.json')
        return orig_write(path, payload)

    monkeypatch.setattr(lake, '_atomic_write_json', _fail_root_manifest)
    with lake.staged_transaction(tmp_path) as tx:
        tx.upsert('daily_raw', d2)
        manifest = tx.commit()
    assert 'compat_manifest_warning' in manifest
    df = lake.read_table(tmp_path, 'daily_raw', symbols=['000001.SZ'])
    assert sorted(df['trade_date'].tolist()) == ['2024-12-31', '2025-01-02']


# --- DL2-006: Intraday suspension does NOT bypass QMT key coverage ---
def test_dl2_006_intraday_suspension_requires_reconciliation(tmp_path):
    def fake_fetch(api, params):
        d = params['trade_date']
        if api == 'daily':
            return pd.DataFrame([
                {'ts_code': '000001.SZ', 'trade_date': d, 'open': 11.5, 'high': 11.8, 'low': 11.4, 'close': 11.70, 'vol': 100.0, 'amount': 1170.0},
                {'ts_code': '301563.SZ', 'trade_date': d, 'open': 164.0, 'high': 166.0, 'low': 163.0, 'close': 164.56, 'vol': 50.0, 'amount': 8228.0},
            ])
        if api == 'adj_factor':
            return pd.DataFrame([
                {'ts_code': '000001.SZ', 'trade_date': d, 'adj_factor': 1.0},
                {'ts_code': '301563.SZ', 'trade_date': d, 'adj_factor': 1.0},
            ])
        if api == 'stk_limit':
            return pd.DataFrame([
                {'ts_code': '000001.SZ', 'trade_date': d, 'up_limit': 12.87, 'down_limit': 10.53},
                {'ts_code': '301563.SZ', 'trade_date': d, 'up_limit': 197.47, 'down_limit': 131.65},
            ])
        if api == 'suspend_d':
            return pd.DataFrame([
                {'ts_code': '301563.SZ', 'trade_date': d, 'suspend_type': 'S', 'suspend_timing': '11:21-13:01'},
            ])
        if api == 'daily_basic':
            return pd.DataFrame([
                {'ts_code': '000001.SZ', 'trade_date': d, 'close': 11.70, 'total_mv': 2000.0, 'circ_mv': 1800.0},
                {'ts_code': '301563.SZ', 'trade_date': d, 'close': 164.56, 'total_mv': 500.0, 'circ_mv': 300.0},
            ])
        return pd.DataFrame()

    # QMT omits 301563.SZ (which only had an intraday halt) -> MUST fail reconciliation!
    def qmt_missing_intraday(syms, s, e):
        return pd.DataFrame([{'ts_code': '000001.SZ', 'trade_date': '2025-10-09', 'close': 11.70}])

    with pytest.raises(RuntimeError, match='跨源对账失败'):
        updater.run_incremental_update(
            tmp_path,
            trade_dates=['2025-10-09'],
            fetch_fn=fake_fetch,
            qmt_reconcile_fn=qmt_missing_intraday,
            reconcile_symbols=['000001.SZ', '301563.SZ'],
            stock_universe=_universe('000001.SZ', '301563.SZ'),
        )


# --- DL2-010 & DL2-011: industry_pit exclusive out_date & trade_cal canonical is_open ---
def test_dl2_010_and_dl2_011_industry_out_date_exclusive_and_trade_cal_is_open(tmp_path):
    raw_ind = pd.DataFrame([
        {'ts_code': '000576.SZ', 'l1_code': '801010.SI', 'l1_name': '农林牧渔', 'in_date': '20140101', 'out_date': '20200619'},
    ])
    lake.upsert_table(tmp_path, 'industry_pit', lake.prepare_industry_pit(raw_ind, src='SW2021'))
    assert len(lake.read_table(tmp_path, 'industry_pit', end_date='2020-06-18')) == 1
    assert len(lake.read_table(tmp_path, 'industry_pit', end_date='2020-06-19')) == 0
    assert len(lake.read_table(tmp_path, 'industry_pit', start_date='2020-06-19', end_date='2020-06-19')) == 0

    cal_df = pd.DataFrame([
        {'exchange': 'SSE', 'cal_date': '20250101', 'is_open': '0'},
        {'exchange': 'SSE', 'cal_date': '20250102', 'is_open': '1'},
    ])
    lake.upsert_table(tmp_path, 'trade_cal', cal_df)
    read_cal = lake.read_table(tmp_path, 'trade_cal')
    assert str(read_cal['is_open'].dtype) == 'int8'
    open_only = read_cal[read_cal['is_open'].astype(bool)]
    assert open_only['cal_date'].tolist() == ['2025-01-02']

    with pytest.raises(ValueError, match='is_open'):
        lake.upsert_table(tmp_path, 'trade_cal', pd.DataFrame([
            {'exchange': 'SSE', 'cal_date': '20250103', 'is_open': '2'},
        ]))


# --- DL2-002 / DL2-003 / DL2-007 / DL2-008: Live data provenance & readonly rmtree ---
def test_dl2_002_and_dl2_008_provenance_validation_and_readonly_cleanup(tmp_path):
    import stat as _stat
    import web_pulse_v42_smooth as smooth

    # DL2-008: _safe_rmtree_under cleans read-only files cleanly
    job = tmp_path / 'cand'
    lp = job / 'live_parity' / 'workspace' / '.kernel'
    lp.mkdir(parents=True)
    ro_file = lp / 'account_checks.py'
    ro_file.write_text('# readonly', encoding='utf-8')
    ro_file.chmod(_stat.S_IREAD)
    smooth._safe_rmtree_under(job, job / 'live_parity')
    assert not (job / 'live_parity').exists()

    # DL2-002: validate_live_data_provenance rejects cache sources and missing consumed quotes
    pw = tmp_path / 'pw'
    pw.mkdir()
    qfile = pw / 'quotes.parquet'
    qfile.write_bytes(b'live-quotes-bytes')
    qsha = lake.sha256_file(qfile)
    prov = pw / 'live_data_provenance.json'
    started = datetime.now(timezone.utc)
    args = dict(required_consumed_rel='quotes.parquet', run_id='dl2-test', stage45_start_utc=started,
                planned_start='2020-01-02', planned_end='2026-12-09')
    doc = {
        'run_id': 'dl2-test', 'sources': ['shared_data_lake'],
        'fetched_at': started.isoformat(),
        'coverage': {'start_date': '2020-01-02', 'end_date': '2026-12-09', 'rows': 100},
        'input_hashes': {'quotes.parquet': qsha},
        'consumed_hashes': {'quotes.parquet': qsha},
    }
    prov.write_text(json.dumps(doc), encoding='utf-8')
    with pytest.raises(ValueError, match='禁止使用缓存/冻结数据源'):
        parity.validate_live_data_provenance(pw, prov, **args)

    doc['sources'] = ['qmt_8002', 'tushare']
    doc['fetches'] = [dict(source='qmt_8002', table='daily_raw', endpoint='/api/v1/market_data',
                           rows=100, fetched_at=started.isoformat(), sha256=qsha)]
    prov.write_text(json.dumps(doc), encoding='utf-8')
    ok_prov = parity.validate_live_data_provenance(pw, prov, **args)
    assert ok_prov['sources'] == ['qmt_8002', 'tushare']
    assert ok_prov['consumed_hashes']['quotes.parquet'] == qsha


def _candidate(tmp_path, monkeypatch, *, adjustment=0, corrupt=None):
    job = initialize(tmp_path, ['calendar'], ENGLISH_SOURCE)

    def turn(job, work, config, effort, session):
        implement_book(work, job.name, growth=40, paper_execution=True)
        (work/'data'/'unsealed_cache.csv').write_text('old prices\n', encoding='utf-8')
        (work/'old_market.csv').write_text('old prices\n', encoding='utf-8')
        return dict(effort=effort, exit_code=0, session='fixture', message='ready')

    def replay(job, work, config, *, extra_env=None):
        replay_fixture(work, extra_env, monkeypatch, adjustment=adjustment)
        if extra_env and corrupt:
            path = work / 'live_data_provenance.json'
            doc = smooth.json_object(path)
            corrupt(doc)
            smooth.handoff.save_json(path, doc)

    monkeypatch.setattr(smooth, 'model_turn', turn)
    monkeypatch.setattr(smooth, 'live_replay', replay)
    assert smooth.tick(job)['state'] == smooth.S2
    ready = smooth.tick(job)
    assert ready['state'] == smooth.S3, ready
    return job


@pytest.mark.parametrize('adjustment', [0.0001, 0], ids=['01-price-change', '03-identical-bytes'])
def test_final_parity_reseals_and_scores_with_real_account_checks(tmp_path, monkeypatch, adjustment):
    job = _candidate(tmp_path, monkeypatch, adjustment=adjustment)
    work = job/'workspace'
    originals = {name: (work/name).read_bytes() for name in (
        'replay_strategy.py', 'protocol.json', 'fee_schedule.csv', 'replay_inputs.json', 'replay_seal.json',
        'quotes.parquet',
    )}
    result = smooth.tick(job)
    assert result['state'] == smooth.S4, result
    assert result['live_parity']['status'] == 'PARITY_PASS'
    live = job/'live_parity'
    live_work = live/'workspace'
    assert all((work/name).read_bytes() == value for name, value in originals.items())
    assert ((live_work/'quotes.parquet').read_bytes() == originals['quotes.parquet']) == (not adjustment)
    protocol = smooth.json_object(live_work/'protocol.json')
    seal = smooth.handoff.check_replay_seal(live_work, protocol)
    base = json.loads(originals['replay_seal.json'])
    changed = {key for key, sha in seal['files'].items() if sha != base['files'][key]}
    assert changed == ({'quotes.parquet'} if adjustment else set())
    assert smooth.json_object(live/'v1_quality.json')['account_status'] == 'verified'
    score = smooth.json_object(live/'v1_result.json')
    assert (score['screening_status'], score['evidence_status']) == ('PASS', 'clear')
    assert smooth.json_object(live_work/'live_data_provenance.json')['run_id']
    assert smooth.tick(job)['state'] == 'NEED_WEB_R1'


@pytest.mark.parametrize(('corrupt', 'message'), [
    (lambda doc: doc.update(fetched_at='invalid'), 'UTC ISO-8601'),
    (lambda doc: doc.update(fetched_at=(datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()),
     '超出本轮'),
    (lambda doc: doc['coverage_by_file']['quotes.parquet'].update(start_date='2025-12-31'), '日期倒置'),
    (lambda doc: doc['coverage_by_file']['quotes.parquet'].update(rows=0), '必须为正整数'),
    (lambda doc: doc.update(run_id='old-run'), 'run_id 不匹配'),
    (lambda doc: doc.update(fetches=[]), '缺少实时源拉取记录'),
], ids=['invalid-utc', 'stale-utc', 'reverse-window', 'zero-rows', 'old-run', 'no-fetch'])
def test_final_02_forged_cache_provenance_blocks_stage45(tmp_path, monkeypatch, corrupt, message):
    job = _candidate(tmp_path, monkeypatch, corrupt=corrupt)
    result = smooth.tick(job)
    assert result['state'] == 'DATA_PARITY_MISMATCH', result
    assert message in result['error']
    assert not (job/'live_parity'/'v1_result.json').exists()
    assert smooth.main(['--root', str(job.parent), 'run-to-v1', job.name]) == 1
    assert smooth.main(['--root', str(job.parent), 'run-batch', job.name]) == 1


def _run_audit(job, state, codex=never, gemini=never):
    return dual_audit_runner.run_dual_audit_and_health(
        job, {'execution_host': 'windows'}, state, audit_route={'model': 'local-test', 'effort': 'high'},
        capture_fn=None, diagnostic_fn=str, plain_file_fn=Path, codex_runner=codex, gemini_runner=gemini,
    )


@pytest.mark.parametrize('damage', ['cache-v1', 'live-dir', 'r1-binding', 'during-audit'])
def test_final_04_audit_rechecks_current_entities(tmp_path, monkeypatch, damage):
    job = _candidate(tmp_path, monkeypatch)
    assert smooth.tick(job)['state'] == smooth.S4
    state = smooth.tick(job)
    assert state['state'] == 'NEED_WEB_R1'
    codex = gemini = never
    if damage == 'cache-v1':
        score = job/'v1_result.json'
        score.write_bytes(score.read_bytes() + b'\n')
    elif damage == 'live-dir':
        (job/'live_parity').rename(job/'removed-parity')
    elif damage == 'r1-binding':
        state['r1']['score_sha256'] = '0' * 64
    else:
        def tamper(*args):
            path = job/'live_parity'/'workspace'/'live_data_provenance.json'
            path.write_bytes(path.read_bytes() + b'\n')
            return {'verdict': 'FAIL'}

        codex = tamper
        gemini = lambda *args: {'verdict': 'FAIL'}
    with pytest.raises(ValueError, match='指纹失配|实体文件缺失|r1.score_sha256'):
        _run_audit(job, state, codex, gemini)
    assert not (job/'final_report.json').exists()


def test_final_retry_archives_old_live_parity_and_reuses_cache(tmp_path, monkeypatch):
    job = _candidate(tmp_path, monkeypatch, corrupt=lambda doc: doc.update(run_id='superseded'))
    assert smooth.tick(job)['state'] == 'DATA_PARITY_MISMATCH'
    original = (job/'workspace'/'replay_seal.json').read_bytes()

    def retry(job, work, config, *, extra_env=None):
        assert extra_env is not None
        replay_fixture(work, extra_env, monkeypatch)

    monkeypatch.setattr(smooth, 'live_replay', retry)
    result = smooth.tick(job, retry_blocked=True)
    assert result['state'] == smooth.S4, result
    archived, = job.glob('live_parity.previous-*')
    assert smooth.json_object(archived/'workspace'/'live_data_provenance.json')['run_id'] == 'superseded'
    assert (job/'workspace'/'replay_seal.json').read_bytes() == original


DAY = '2024-12-31'
OTHER = '600519.SH'


def _fixed_daily_fetch(api, params):
    make = {'daily': _sample_daily, 'adj_factor': _sample_adj, 'stk_limit': _sample_stk_limit,
            'daily_basic': _sample_daily_basic}
    if api == 'stock_basic':
        return _universe('000001.SZ', OTHER) if params['list_status'] == 'L' else pd.DataFrame()
    return make[api]((params['trade_date'],)) if api in make else pd.DataFrame()


def _update(root, fetch):
    return updater.run_incremental_update(root, trade_dates=[DAY], fetch_fn=fetch, qmt_reconcile_fn=None)


@pytest.mark.parametrize('missing_api', ['daily', 'adj_factor', 'stk_limit', 'daily_basic'])
def test_final_05_missing_non_sampled_key_aborts_publication(tmp_path, missing_api):
    previous = _update(tmp_path, _fixed_daily_fetch)

    def fetch(api, params):
        frame = _fixed_daily_fetch(api, params)
        return frame[frame.ts_code != OTHER] if api == missing_api else frame

    with pytest.raises(RuntimeError, match='全市场键覆盖不符'):
        _update(tmp_path, fetch)
    assert lake.verify_manifest(tmp_path)['snapshot_id'] == previous['snapshot_id']


def test_final_05_tushare_paging_and_repeated_first_page(tmp_path, monkeypatch):
    previous = _update(tmp_path, _fixed_daily_fetch)
    page_size = 6000
    codes = [f'{index:06}.SZ' for index in range(page_size + 1)]
    daily = _sample_daily((DAY,)).iloc[[0] * len(codes)].assign(ts_code=codes)
    requests = []
    repeated = False

    def respond(url, payload, **kwargs):
        params = payload['params']
        requests.append((params['limit'], params['offset']))
        start = 0 if repeated else params['offset']
        rows = daily.iloc[start:start + page_size]
        return {'code': 0, 'data': {'fields': list(rows.columns), 'items': rows.values.tolist()}}

    monkeypatch.setattr(updater, '_tushare_token', lambda: 'test-token')
    monkeypatch.setattr(updater, '_post_json', respond)
    frame = updater.tushare_query('daily', {'trade_date': '20241231'}, sleep_s=0)
    assert len(frame) == page_size + 1
    assert requests == [(6000, 0), (6000, 6000)]
    repeated = True

    def fetch(api, params):
        return updater.tushare_query(api, params, sleep_s=0) if api == 'daily' else _fixed_daily_fetch(api, params)

    with pytest.raises(RuntimeError, match='分页重叠'):
        _update(tmp_path, fetch)
    assert lake.verify_manifest(tmp_path)['snapshot_id'] == previous['snapshot_id']


def test_final_06_refetch_must_match_increment_at_triggering_key(tmp_path):
    def fetch(api, params):
        if api == 'adj_factor':
            return _sample_adj((DAY,), factor_a=2 if 'trade_date' in params else 1)
        return _fixed_daily_fetch(api, params)

    initial = lake.upsert_table(tmp_path, 'adj_factor', _sample_adj((DAY,), factor_a=1))
    with pytest.raises(RuntimeError, match='增量=2.0 重拉=1.0'):
        _update(tmp_path, fetch)
    assert lake.verify_manifest(tmp_path)['snapshot_id'] == initial['snapshot_id']
    assert lake.read_table(tmp_path, 'adj_factor', symbols=['000001.SZ']).adj_factor.item() == 1


@pytest.mark.parametrize('revision', ['intraday', 'empty', 'mixed', 'resumption'])
def test_final_07_suspend_revisions_cannot_mask_missing_quotes(tmp_path, revision):
    def events(*records):
        return pd.DataFrame([dict(ts_code=OTHER, trade_date=DAY, suspend_type=kind, suspend_timing=timing)
                             for kind, timing in records])

    def fetch(api, params):
        if api == 'suspend_d':
            return responses
        frame = _fixed_daily_fetch(api, params)
        return frame[frame.ts_code != OTHER] if api == 'daily' else frame

    responses = events(('S', ''))
    initial = _update(tmp_path, fetch)
    responses = {
        'intraday': events(('S', '09:30-10:30')),
        'empty': events(),
        'mixed': events(('S', ''), ('S', '09:30-10:30')),
        'resumption': events(('S', ''), ('R', '')),
    }[revision]
    with pytest.raises(RuntimeError, match='daily_raw 全市场键覆盖不符'):
        _update(tmp_path, fetch)
    assert lake.verify_manifest(tmp_path)['snapshot_id'] == initial['snapshot_id']
    assert lake.read_table(tmp_path, 'suspend_d').suspend_timing.tolist() == ['']

    def corrected(api, params):
        return responses if api == 'suspend_d' else _fixed_daily_fetch(api, params)

    assert _update(tmp_path, corrected)['ok']
    assert len(lake.read_table(tmp_path, 'suspend_d')) == len(responses)


@pytest.mark.parametrize('damage', ['partition-sha', 'missing-partition', 'missing-target', 'pointer-sha', 'traversal'])
def test_final_08_corrupt_parent_or_pointer_cannot_be_republished(tmp_path, damage):
    previous = _update(tmp_path, _fixed_daily_fetch)
    root = tmp_path/'snapshots'/previous['snapshot_id']
    pointer = tmp_path/'current.json'
    part = root/'tables'/'adj_factor'/'year=2024.parquet'
    if damage == 'partition-sha':
        part.write_bytes(part.read_bytes() + b'changed')
    elif damage == 'missing-partition':
        part.unlink()
    elif damage == 'missing-target':
        (root/'manifest.json').unlink()
    else:
        doc = json.loads(pointer.read_bytes())
        doc.update({'manifest_sha256': '0' * 64} if damage == 'pointer-sha' else {'snapshot_id': '../tables'})
        pointer.write_text(json.dumps(doc), encoding='utf-8')
    expected = pointer.read_bytes()
    with pytest.raises((ValueError, RuntimeError), match='快照|current.json|snapshot_id'):
        lake.upsert_table(tmp_path, 'daily_basic', _sample_daily_basic((DAY,)))
    assert pointer.read_bytes() == expected
    assert [path.name for path in (tmp_path/'snapshots').iterdir()] == [previous['snapshot_id']]


def test_final_09_read_session_fixes_generation_and_cow(tmp_path, monkeypatch):
    previous = _update(tmp_path, _fixed_daily_fetch)
    view = lake.open_snapshot(tmp_path)
    first = view.read_table('daily_raw', symbols=['000001.SZ'])
    partition = Path('tables/daily_raw/year=2024.parquet')
    with lake.staged_transaction(tmp_path) as tx:
        assert os.path.samefile(tmp_path/'snapshots'/view.snapshot_id/partition, tx.staging_dir/partition)
        tx.upsert('adj_factor', _sample_adj((DAY,), factor_a=2),
                  full_refetch_fn=lambda table, symbols: _sample_adj((DAY,), factor_a=2))
        latest = tx.commit()
    with monkeypatch.context() as patch:
        patch.setattr(lake, 'verify_manifest', never)
        factor = view.read_table('adj_factor', symbols=['000001.SZ'])
    assert view.snapshot_id == previous['snapshot_id'] != latest['snapshot_id']
    assert first.close.item() == 10 and factor.adj_factor.item() == 1.5
    assert lake.read_table(tmp_path, 'adj_factor', symbols=['000001.SZ']).adj_factor.item() == 2
    assert lake.gc_snapshots(tmp_path, keep_last=1) == []
    old_id = view.snapshot_id
    del view
    assert lake.gc_snapshots(tmp_path, keep_last=1, pinned_ids=[old_id]) == []
    assert lake.gc_snapshots(tmp_path, keep_last=1) == [old_id]


def _linux_states(pids):
    cfg = runtime_placement.load_placement()['wsl']
    result = subprocess.run(
        ['wsl.exe', '-d', cfg['distro'], '-u', cfg['user'], '--exec',
         '/usr/bin/ps', '-o', 'pid=,stat=', '-p', ','.join(str(pid) for pid in pids)],
        capture_output=True, text=True, timeout=5,
    )
    return {int(pid): status for pid, status in (line.split() for line in result.stdout.splitlines() if line.strip())
            if not status.startswith('Z')}


def test_final_10_near_timeout_preserves_exit_and_rejects_tag_override():
    with pytest.raises(ValueError, match='QUANT_WSL_RUN_TAG'):
        runtime_placement.build_wsl_command(['true'], work_wsl='/tmp',
                                             extra_env={'QUANT_WSL_RUN_TAG': 'other-worker'})
    for _ in range(3):
        command = runtime_placement.build_wsl_command(
            ['bash', '-c', 'sleep 1.75; exit 7'], work_wsl='/tmp', timeout_seconds=2,
        )
        result = subprocess.run(command, capture_output=True, text=True, timeout=15)
        assert result.returncode == 7, result.stderr


@pytest.mark.parametrize('systemd_scope', [True, False], ids=['systemd-preferred', 'session-fallback'])
def test_final_10_windows_force_kill_reaps_group_without_harming_peer(tmp_path, systemd_scope):
    placement = runtime_placement.load_placement()
    placement['wsl']['systemd_scope'] = systemd_scope
    script = tmp_path/'wsl_process_fixture.py'
    script.write_text(
        'import os, subprocess, sys, time\n'
        'from pathlib import Path\n'
        'same_group = subprocess.Popen(["/bin/sleep", "180"], env={})\n'
        'detached = subprocess.Popen(["/bin/sleep", "180"], env={}, start_new_session=True)\n'
        'receipt = Path(sys.argv[1])\n'
        'receipt.with_suffix(".cgroup").write_text(Path("/proc/self/cgroup").read_text())\n'
        'receipt.write_text(f"{os.getpid()} {same_group.pid} {detached.pid}")\n'
        'while not receipt.with_suffix(".stop").exists():\n'
        '    time.sleep(0.2)\n',
        encoding='utf-8',
    )

    def start(label):
        receipt = tmp_path/f'{label}.pids'
        command = runtime_placement.build_wsl_command([
            '/usr/bin/python3', '-B', runtime_placement.win_to_wsl_path(script),
            runtime_placement.win_to_wsl_path(receipt),
        ], work_wsl='/tmp', timeout_seconds=120, placement=placement)
        worker = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL)
        return worker, receipt

    first, first_receipt = start('first')
    peer, peer_receipt = start('peer')
    try:
        started = monotonic()
        while not (first_receipt.exists() and peer_receipt.exists()):
            assert first.poll() is None and peer.poll() is None
            assert monotonic() - started < 10, 'WSL fixtures did not start'
            sleep(0.1)
        first_pids = [int(value) for value in first_receipt.read_text().split()]
        peer_pids = [int(value) for value in peer_receipt.read_text().split()]
        first_cgroup = first_receipt.with_suffix('.cgroup').read_text()
        if systemd_scope:
            cfg = placement['wsl']
            probe = subprocess.run(['wsl.exe', '-d', cfg['distro'], '-u', cfg['user'], '--exec',
                                    'systemd-run', '--user', '--scope', '--quiet', '--', '/bin/true'],
                                   capture_output=True, timeout=5)
            assert ('qwl_' in first_cgroup) == (probe.returncode == 0)
        else:
            assert 'qwl_' not in first_cgroup
        assert len(first_pids) == len(peer_pids) == 3
        assert set(_linux_states(first_pids + peer_pids)) == set(first_pids + peer_pids)
        # Keep the process alive through a Windows lease renewal before force-killing it.
        sleep(5.2)
        killed = monotonic()
        first.kill()
        first.wait(timeout=5)
        while _linux_states(first_pids):
            assert monotonic() - killed < 25, 'WSL worker group survived the lease deadline'
            sleep(0.4)
        elapsed = monotonic() - killed
        print(f'WSL systemd_scope={systemd_scope} force-kill group recovery={elapsed:.2f}s')
        assert elapsed <= 25
        assert peer.poll() is None
        assert set(_linux_states(peer_pids)) == set(peer_pids)
    finally:
        if first.poll() is None:
            first.kill()
            first.wait(timeout=5)
        if peer.poll() is None:
            peer_receipt.with_suffix('.stop').touch()
            try:
                peer.wait(timeout=5)
            except subprocess.TimeoutExpired:
                peer.kill()
                peer.wait(timeout=5)
        if peer_receipt.is_file():
            pids = [int(value) for value in peer_receipt.read_text().split()]
            deadline = monotonic() + 25
            while _linux_states(pids):
                if monotonic() >= deadline:
                    pytest.fail('Concurrent fixture did not recover after its own force kill')
                sleep(0.4)

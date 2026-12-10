"""Candidate-local reader for fixed lake snapshots and Stage 4.5 fresh inputs."""

from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit

import pandas as pd

import data_lake_updater as sources
from data_source_router import (
    NonFallbackClientError, evaluate_qmt_quality_gate, normalize_fields, raise_if_nonfallback_http,
)
import shared_data_lake as lake


TUSHARE_APIS = {
    'daily_raw': 'daily', 'etf_daily_raw': 'fund_daily', 'cb_daily_raw': 'cb_daily',
    'trade_cal': 'trade_cal', 'stock_basic': 'stock_basic', 'namechange': 'namechange',
    'adj_factor': 'adj_factor', 'stk_limit': 'stk_limit', 'suspend_d': 'suspend_d',
    'daily_basic': 'daily_basic', 'dividend': 'dividend',
    'industry_pit': 'index_member_all', 'index_daily': 'index_daily', 'index_weight': 'index_weight',
}

QMT_OHLCV_TABLES = ('daily_raw', 'etf_daily_raw', 'index_daily')
CALENDAR_EXCHANGES = {'SSE': 'SH', 'SZSE': 'SZ'}
FINANCIAL_STATEMENTS = ('income', 'balancesheet', 'cashflow')
ALIASED_HISTORY_TABLES = (*sources.REQUIRED_DAILY_TABLES, *sources.SPARSE_EVENT_TABLES)


def _qmt_fetch_table(table, *, codes, start, end, params, fields=()):
    """Fetch a supported table from read-only QMT 8002 gateway.

    Returns (frame, endpoint) when QMT 8002 supports the table and returns schema-valid
    non-empty data; returns (None, reason) when QMT 8002 lacks the table, lacks required
    PIT columns, or has missing/unavailable data so callers can fall back to Tushare.
    """
    domain = {
        'trade_cal': 'cn_trading_calendar',
        'cb_daily_raw': 'cn_convertible_bond_daily_and_terms',
        'index_weight': 'cn_index_daily_and_constituent_weights',
    }.get(table)
    if domain:
        context = {**params, 'table': table, 'fields': fields, 'end_date': end}
        if table == 'trade_cal':
            context.setdefault('is_open', None)
        eligible, reason = evaluate_qmt_quality_gate(domain, context)
        if not eligible:
            return None, reason
    if table not in (*QMT_OHLCV_TABLES, 'trade_cal'):
        return None, 'qmt_unsupported_or_non_pit_table'
    if urlsplit(sources.QMT_BASE_URL).port != 8002:
        raise ValueError('实时 QMT 只允许 8002 只读行情端口')
    base = sources.QMT_BASE_URL.rstrip('/')
    if table in QMT_OHLCV_TABLES:
        if not (codes and start and end):
            return None, 'qmt_requires_symbols_and_date_range'
        frame = sources.qmt_fetch_raw_ohlcv(codes, start, end)
        if frame.empty:
            return None, 'qmt_empty_market_data'
        return frame, '/api/v1/market_data'
    if not (start and end):
        return None, 'qmt_requires_date_range'
    exchanges = [params['exchange']] if params.get('exchange') else list(CALENDAR_EXCHANGES)
    frames = []
    for exchange in exchanges:
        market = CALENDAR_EXCHANGES.get(exchange)
        if not market:
            return None, 'qmt_unsupported_calendar_exchange'
        qs = urlencode(dict(market=market, start_time=start.replace('-', ''), end_time=end.replace('-', '')))
        body = sources._get_json(f'{base}/api/v1/trading_calendar?{qs}')
        cal = body.get('calendar') if isinstance(body, dict) else None
        if not isinstance(cal, list) or not cal:
            return None, 'qmt_empty_trading_calendar'
        open_dates = [sources._parse_qmt_bar_date(d) for d in cal]
        open_dates = [d for d in open_dates if start <= d <= end]
        if not open_dates:
            return None, 'qmt_trading_calendar_out_of_range'
        frames.append(pd.DataFrame({'exchange': exchange, 'cal_date': open_dates, 'is_open': 1}))
    return pd.concat(frames, ignore_index=True), '/api/v1/trading_calendar'


def _tushare_fetch_table(table, *, codes, start, end, params):
    query = dict(params)
    symbol_col = lake.CORE_TABLES[table].get('symbol_col', 'ts_code')
    if start and table not in ('dividend', 'financial_pit', 'industry_pit', 'namechange', 'stock_basic'):
        query['start_date'] = start.replace('-', '')
    if end and table not in ('dividend', 'financial_pit', 'industry_pit', 'namechange', 'stock_basic'):
        query['end_date'] = end.replace('-', '')
    query_codes = list(codes or ())
    if table in ALIASED_HISTORY_TABLES:
        for old, (new, change) in sources.HISTORICAL_CODE_ALIASES.items():
            if new in query_codes and old not in query_codes and (not start or start < change):
                query_codes.append(old)
    batches = [{**query, symbol_col: code} for code in query_codes] or [query]
    if table == 'etf_daily_raw' and not codes and not query.get('ts_code') and start and end:
        cal_query = dict(exchange='SSE', start_date=query.pop('start_date'), end_date=query.pop('end_date'), is_open=1)
        calendar = sources.tushare_query('trade_cal', cal_query)
        days = set()
        if not calendar.empty:
            calendar = lake._normalize_df('trade_cal', calendar)
            days = set(calendar.loc[calendar['is_open'].eq(1), 'cal_date'])
        batches = [{**query, 'trade_date': day.replace('-', '')} for day in sorted(days) if start <= day <= end]
    elif table == 'stock_basic':
        batches = [{**batch, 'list_status': status}
                   for batch in batches for status in ('L', 'D', 'P')]
    elif table == 'industry_pit':
        batches = [{**batch, 'is_new': status}
                   for batch in batches for status in ('Y', 'N')]
        for batch in batches:
            batch.pop('src', None)
    elif table == 'trade_cal' and not query.get('exchange'):
        batches = [{**query, 'exchange': exchange} for exchange in CALENDAR_EXCHANGES]
    elif table == 'dividend' and not codes:
        date_selectors = ('ann_date', 'record_date', 'ex_date', 'imp_ann_date')
        if not any(query.get(key) for key in date_selectors):
            if not (start and end):
                raise ValueError('全市场 dividend 需要指定日期区间或公告/除权/登记日')
            first, last = date.fromisoformat(start), date.fromisoformat(end)
            batches = [
                {**query, key: (first + timedelta(days=offset)).strftime('%Y%m%d')}
                for offset in range((last - first).days + 1)
                for key in ('ann_date', 'imp_ann_date', 'ex_date')
            ]

    if table == 'financial_pit':
        statement = query.get('statement_type')
        statements = (statement,) if statement else FINANCIAL_STATEMENTS
        if any(api not in (*FINANCIAL_STATEMENTS, 'fina_indicator') for api in statements):
            raise ValueError('未知财务报表接口')
        if not codes and (statement == 'fina_indicator' or not query.get('period')):
            raise ValueError('financial_pit 需要 symbols，三大报表也可按 period 查询全市场 *_vip')
    else:
        statements = (TUSHARE_APIS[table],)
    frames = []
    endpoints = []
    for statement in statements:
        for batch in batches:
            request = {k: v for k, v in batch.items() if k != 'statement_type'}
            api = statement
            if table == 'financial_pit' and statement in FINANCIAL_STATEMENTS and not request.get('ts_code'):
                api += '_vip'
            if api not in endpoints:
                endpoints.append(api)
            frame = sources.tushare_query(api, request)
            if frame.empty:
                continue
            if table == 'financial_pit':
                frame = frame.assign(statement_type=statement)
                if statement == 'fina_indicator':
                    for col in ('report_type', 'update_flag'):
                        if col not in frame:
                            frame[col] = ''
            if table == 'stock_basic':
                frame = frame.assign(list_status=batch['list_status'])
            if table == 'industry_pit':
                frame = lake.prepare_industry_pit(frame)
            frames.append(frame)
    frame = sources.concat_tushare_frames(frames) if frames else lake.empty_table(table)
    return frame, '+'.join(endpoints or statements)


def _select_fields(table, frame, fields, params):
    if not fields:
        if table == 'trade_cal' and params.get('is_open') == 1:
            return frame.drop(columns=['pretrade_date'], errors='ignore')
        return frame
    if frame.empty:
        return frame.reindex(columns=list(fields))
    return frame.loc[:, list(fields)]


def _filter_params(table, frame, params):
    filters = {
        'trade_cal': ('exchange', 'is_open'), 'stock_basic': ('list_status',),
        'financial_pit': ('statement_type', 'period'), 'index_weight': ('index_code',),
        'industry_pit': ('src', 'is_new', 'l1_code', 'l2_code', 'l3_code'),
        'dividend': ('ann_date', 'imp_ann_date', 'record_date', 'ex_date'),
    }
    for field in (*filters.get(table, ()), 'trade_date'):
        if field in params:
            col = 'end_date' if field == 'period' else field
            if col in frame:
                is_date = field == 'period' or field.endswith('_date')
                value = lake.normalize_iso_date(params[field]) if is_date else params[field]
                frame = frame[frame[col].eq(value)]
    return frame


class LakeAdapter:
    def __init__(self, work=None, *, lake_root=None):
        self.work = Path(work or Path.cwd()).resolve()
        self.live = os.environ.get('QUANT_DATA_LAKE_BYPASS') == '1'
        self.fetches = []
        self.files = {}
        self.coverage = {}
        if self.live:
            self.run_id = os.environ['QUANT_LIVE_PARITY_RUN_ID']
            self.receipt = self.work / 'live_data_provenance.json'
            configured = os.environ.get('QUANT_LIVE_PARITY_PROVENANCE_PATH')
            if not self.run_id or (configured and Path(configured).resolve() != self.receipt):
                raise ValueError('实时溯源需要本轮 run_id 和候选目录内的标准回执路径')
        else:
            root = str(lake_root or os.environ.get('QUANT_DATA_LAKE_ROOT') or lake.DEFAULT_LAKE_ROOT)
            drive = re.fullmatch(r'/mnt/([a-zA-Z])/(.*)', root)
            windows = re.fullmatch(r'([a-zA-Z]):[\\/](.*)', root)
            if os.name == 'nt' and drive:
                root = f'{drive[1]}:/{drive[2]}'
            elif os.name != 'nt' and windows:
                root = '/mnt/' + windows[1].lower() + '/' + windows[2].replace('\\', '/')
            root_path = Path(root).resolve()
            if self.work.is_relative_to(root_path):
                raise ValueError('候选工作目录必须位于共享数据湖之外')
            self.snapshot = lake.open_snapshot(root_path)

    def read_table(self, table, *, start_date=None, end_date=None, symbols=None,
                   source='auto', params=None, fields=''):
        spec = lake.CORE_TABLES[table]
        params = dict(params or {})
        fields = normalize_fields(fields or params.pop('fields', None))
        params.pop('fields', None)
        start = start_date or params.pop('start_date', None)
        end = end_date or params.pop('end_date', None)
        params.pop('start_date', None)
        params.pop('end_date', None)
        start = lake.normalize_iso_date(start) if start else None
        end = lake.normalize_iso_date(end) if end else None
        if start and end and start > end:
            raise ValueError('数据请求日期倒置')
        if table == 'trade_cal':
            if 'exchange' in params:
                exchange = str(params['exchange']).upper()
                params['exchange'] = {'SH': 'SSE', 'SZ': 'SZSE'}.get(exchange, exchange)
            if params.get('is_open') is not None:
                flag = str(params['is_open']).strip().lower()
                if flag in ('1', '1.0', 'true'):
                    params['is_open'] = 1
                elif flag in ('0', '0.0', 'false'):
                    params['is_open'] = 0
                else:
                    raise ValueError('trade_cal is_open 只接受 0 或 1')
            else:
                params.pop('is_open', None)
        symbol_col = spec.get('symbol_col', 'ts_code')
        if table == 'index_weight' and 'ts_code' in params:
            params.setdefault('index_code', params.pop('ts_code'))
        requested_code = params.pop(symbol_col, None)
        codes = list(symbols) if symbols is not None else ([requested_code] if requested_code else None)
        if not self.live:
            frame = self.snapshot.read_table(table, start_date=start, end_date=end, symbols=codes)
            return _select_fields(table, _filter_params(table, frame, params), fields, params)
        if source not in ('auto', 'tushare', 'qmt_8002'):
            raise ValueError('实时读取只允许 auto、tushare 或 qmt_8002')
        actual_source = source
        fallback_reason = None
        frame = None
        endpoint = ''
        if source in ('auto', 'qmt_8002'):
            try:
                qmt_frame, qmt_info = _qmt_fetch_table(
                    table, codes=codes, start=start, end=end, params=params, fields=fields,
                )
                if qmt_frame is not None and not qmt_frame.empty:
                    frame = lake._normalize_df(table, qmt_frame)
                    endpoint = qmt_info
                    actual_source = 'qmt_8002'
                else:
                    fallback_reason = qmt_info
            except NonFallbackClientError:
                raise
            except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                if isinstance(exc, HTTPError):
                    raise_if_nonfallback_http(exc, 'qmt_8002')
                if source == 'qmt_8002':
                    raise
                fallback_reason = f'qmt_error:{type(exc).__name__}'
            if frame is None:
                if source == 'qmt_8002':
                    if fallback_reason != 'qmt_empty_market_data':
                        raise ValueError(f'QMT 8002 无可用结果：{fallback_reason}')
                    frame = lake.empty_table(table)
                    endpoint = '/api/v1/market_data'
                else:
                    actual_source = 'tushare'

        if actual_source == 'tushare':
            try:
                frame, endpoint = _tushare_fetch_table(table, codes=codes, start=start, end=end, params=params)
            except HTTPError as exc:
                raise_if_nonfallback_http(exc, 'tushare_5000')
                raise
            if not frame.empty:
                frame = lake._normalize_df(table, frame)
                if table in ALIASED_HISTORY_TABLES:
                    frame = sources._align_historical_codes(table, frame, set(frame['trade_date']))

        if not frame.empty:
            frame = lake.filter_table_window(table, frame, start, end, codes)
            frame = _filter_params(table, frame, params)
        frame = lake.empty_table(table) if table == 'suspend_d' and frame.empty else lake.sort_table(table, frame)
        frame = _select_fields(table, frame, fields, params)
        fetch_rec = dict(source=actual_source, endpoint=endpoint, table=table, rows=len(frame),
                         start_date=start, end_date=end,
                         fetched_at=datetime.now(timezone.utc).isoformat(),
                         sha256=sha256(frame.to_csv(index=False).encode('utf-8')).hexdigest())
        if fallback_reason:
            fetch_rec['fallback_reason'] = fallback_reason
        self.fetches.append(fetch_rec)
        return frame.reset_index(drop=True)

    def write_input(self, relative, frame, *, date_column=None):
        """Materialize a replay input and bind the exact bytes the replay will consume."""
        rel = Path(relative)
        path = (self.work / rel).resolve()
        if rel.is_absolute() or '..' in rel.parts or not path.is_relative_to(self.work):
            raise ValueError('回放输入必须位于候选目录内')
        if not self.live and path.is_relative_to(self.snapshot.lake_root):
            raise ValueError('共享数据湖禁止写入')
        if self.live and (not self.fetches or not any(fetch['rows'] for fetch in self.fetches)):
            raise ValueError('缺少本轮实时拉取结果')
        if path.suffix not in ('.csv', '.parquet'):
            raise ValueError('回放输入须为 CSV 或 Parquet')
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=path.suffix)
        os.close(fd)
        try:
            if path.suffix == '.parquet':
                frame.to_parquet(tmp, index=False)
            else:
                frame.to_csv(tmp, index=False)
            os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)
        if self.live:
            key = rel.as_posix()
            self.files[key] = lake.sha256_file(path)
            if date_column and not frame.empty:
                dates = frame[date_column].map(lake.normalize_iso_date)
                self.coverage[key] = dict(start_date=dates.min(), end_date=dates.max(), rows=len(frame))
            if self.coverage:
                lake._atomic_write_json(self.receipt, dict(
                    run_id=self.run_id,
                    sources=sorted({fetch['source'] for fetch in self.fetches}),
                    fetched_at=self.fetches[-1]['fetched_at'],
                    coverage_by_file=self.coverage,
                    fetches=self.fetches,
                    input_hashes=self.files,
                    consumed_hashes=self.files,
                ))
        return path

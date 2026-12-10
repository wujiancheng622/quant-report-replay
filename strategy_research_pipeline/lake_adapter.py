"""Candidate-local reader for fixed lake snapshots and Stage 4.5 fresh inputs."""

from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import urlsplit

import pandas as pd

import data_lake_updater as sources
import shared_data_lake as lake


TUSHARE_APIS = {
    'daily_raw': 'daily', 'etf_daily_raw': 'fund_daily', 'cb_daily_raw': 'cb_daily',
    'trade_cal': 'trade_cal', 'stock_basic': 'stock_basic', 'namechange': 'namechange',
    'adj_factor': 'adj_factor', 'stk_limit': 'stk_limit', 'suspend_d': 'suspend_d',
    'daily_basic': 'daily_basic', 'dividend': 'dividend', 'financial_pit': 'fina_indicator',
    'industry_pit': 'index_member_all', 'index_daily': 'index_daily', 'index_weight': 'index_weight',
}

QMT_OHLCV_TABLES = ('daily_raw', 'etf_daily_raw', 'cb_daily_raw', 'index_daily')


def _qmt_fetch_table(table, *, codes, start, end, params):
    """Fetch a supported table from read-only QMT 8002 gateway.

    Returns (frame, endpoint) when QMT 8002 supports the table and returns schema-valid
    non-empty data; returns (None, reason) when QMT 8002 lacks the table, lacks required
    PIT columns, or has missing/unavailable data so callers can fall back to Tushare.
    """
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
    if table == 'trade_cal':
        if not (start and end):
            return None, 'qmt_requires_date_range'
        exchange = str((params or {}).get('exchange') or 'SSE').upper()
        market = 'SZ' if exchange in ('SZ', 'SZSE') else 'SH'
        qs = f'market={market}&start_date={start.replace("-", "")}&end_date={end.replace("-", "")}'
        body = sources._get_json(f'{base}/api/v1/trading_calendar?{qs}')
        cal = body.get('calendar') if isinstance(body, dict) else None
        if not isinstance(cal, list) or not cal:
            return None, 'qmt_empty_trading_calendar'
        open_dates = [lake.normalize_iso_date(d) for d in cal]
        open_dates = [d for d in open_dates if start <= d <= end]
        if not open_dates:
            return None, 'qmt_trading_calendar_out_of_range'
        frame = pd.DataFrame({'exchange': exchange, 'cal_date': open_dates, 'is_open': 1})
        return frame, '/api/v1/trading_calendar'
    if table == 'index_weight':
        index_code = (params or {}).get('index_code') or (codes[0] if len(codes) == 1 else None)
        if not (index_code and start and end):
            return None, 'qmt_requires_index_code_and_range'
        qs = f'index_code={index_code}&start_date={start.replace("-", "")}&end_date={end.replace("-", "")}'
        body = sources._get_json(f'{base}/api/v1/history/index_weight?{qs}')
        items = body.get('weights') if isinstance(body, dict) else None
        if items is None and isinstance(body, dict):
            items = body.get('data')
        if not isinstance(items, list) or not items:
            return None, 'qmt_empty_index_weight'
        frame = pd.DataFrame(items)
        if not {'con_code', 'trade_date', 'weight'}.issubset(frame.columns):
            return None, 'qmt_index_weight_schema_mismatch'
        if 'index_code' not in frame.columns:
            frame['index_code'] = index_code
        return frame, '/api/v1/history/index_weight'
    return None, 'qmt_unsupported_or_non_pit_table'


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
        if not self.live:
            return self.snapshot.read_table(table, start_date=start_date, end_date=end_date, symbols=symbols)
        spec = lake.CORE_TABLES[table]
        start = lake.normalize_iso_date(start_date) if start_date else None
        end = lake.normalize_iso_date(end_date) if end_date else None
        if start and end and start > end:
            raise ValueError('实时数据请求日期倒置')
        codes = list(symbols or ())
        actual_source = source
        fallback_reason = None
        frame = None
        endpoint = ''
        if source == 'auto':
            try:
                qmt_frame, qmt_info = _qmt_fetch_table(
                    table, codes=codes, start=start, end=end, params=params,
                )
                if qmt_frame is not None and not qmt_frame.empty:
                    frame = qmt_frame
                    endpoint = qmt_info
                    actual_source = 'qmt_8002'
                else:
                    fallback_reason = str(qmt_info)
                    actual_source = 'tushare'
            except Exception as exc:
                fallback_reason = f'qmt_error:{type(exc).__name__}'
                actual_source = 'tushare'
        elif source == 'qmt_8002':
            if table not in QMT_OHLCV_TABLES or not (codes and start and end):
                raise ValueError('QMT 8002 仅支持指定标的及区间的原始日线')
            if urlsplit(sources.QMT_BASE_URL).port != 8002:
                raise ValueError('实时 QMT 只允许 8002 只读行情端口')
            frame = sources.qmt_fetch_raw_ohlcv(codes, start, end)
            endpoint = '/api/v1/market_data'
        elif source != 'tushare':
            raise ValueError('实时读取只允许 auto、tushare 或 qmt_8002')

        if actual_source == 'tushare':
            query = dict(params or {})
            if start and end:
                query.update(start_date=start.replace('-', ''), end_date=end.replace('-', ''))
            batches = [{**query, 'ts_code': code} for code in codes] or [query]
            api = TUSHARE_APIS[table]
            if table == 'financial_pit':
                api = query.pop('statement_type', 'fina_indicator')
                if api not in ('fina_indicator', 'income', 'balancesheet', 'cashflow'):
                    raise ValueError('未知财务报表接口')
                batches = [{key: val for key, val in batch.items() if key != 'statement_type'}
                           for batch in batches]
            frame = pd.concat([sources.tushare_query(api, batch, fields=fields) for batch in batches],
                              ignore_index=True)
            endpoint = api

        if codes and 'ts_code' in frame:
            frame = frame[frame['ts_code'].isin(codes)]
        date_col = spec.get('date_col')
        if date_col in frame and not frame.empty:
            frame[date_col] = frame[date_col].map(lake.normalize_iso_date)
            if start:
                frame = frame[frame[date_col] >= start]
            if end:
                frame = frame[frame[date_col] <= end]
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

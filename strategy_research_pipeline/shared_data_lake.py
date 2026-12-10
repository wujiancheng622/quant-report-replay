"""Lean, immutable-core local read-only Shared Data Lake (cn_daily_v1).

Design invariants:
1. NEVER store forward-adjusted (QFQ) prices or niche/intraday tables.
2. Store ONLY raw unadjusted daily OHLCV, backward-cumulative adj_factor, PIT financials/dividends,
   PIT industry/index membership, and calendar/universe metadata in year-partitioned Parquet.
3. Every published update uses generation-based immutable snapshots (`snapshots/<snapshot_id>/...`)
   staged in isolation, validated, reconciled, hashed into `manifest.json`, and published atomically
   via `current.json` + `manifest.json` under an OS-level cross-process writer lock.
4. Full-overlap historical drift detection catches ANY upstream historical restatement across all
   OHLCV/adj_factor columns and requires verified per-symbol full-history replacement before commit.
5. Readers read EXCLUSIVELY the files pinned in `manifest.json` (never scanning live directories).
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import time
from typing import Callable, Iterable
from weakref import WeakSet

import numpy as np
import pandas as pd

if os.name == 'nt':
    import msvcrt
else:
    import fcntl


SCHEMA_VERSION = 'cn_daily_v1'
DEFAULT_LAKE_ROOT = Path(os.environ.get('QUANT_DATA_LAKE_ROOT', r'D:\QuantDataLake\cn_daily_v1'))
MANIFEST_NAME = 'manifest.json'
CURRENT_POINTER_NAME = 'current.json'
LOCK_NAME = 'lake.lock'
SNAPSHOTS_DIR = 'snapshots'
STAGING_DIR = 'staging'

OHLCV_COLUMNS = ('ts_code', 'trade_date', 'open', 'high', 'low', 'close',
                 'pre_close', 'change', 'pct_chg', 'vol', 'amount')
OHLCV_TABLES = ('daily_raw', 'etf_daily_raw', 'cb_daily_raw', 'index_daily')
# Tushare reported trades for 124017.SZ with no open, high or low on these dates.
_CB_124017_MISSING_OHL_DATES = frozenset((
    '2022-11-15', '2022-11-16', '2022-11-17', '2022-11-18', '2022-11-21', '2022-11-22',
))
DIVIDEND_PLAN_COLUMNS = ('cash_div_tax', 'cash_div', 'stk_div', 'stk_bo_rate', 'stk_co_rate')
DIVIDEND_EVENT_DATES = ('imp_ann_date', 'ex_date', 'pay_date', 'record_date', 'div_listdate')
DAILY_UPDATE_TABLES = ('stock_basic', 'daily_raw', 'adj_factor', 'stk_limit', 'suspend_d', 'daily_basic')
LOGGER = logging.getLogger(__name__)

# Strictly allowlisted high-frequency core tables (2005..latest, ~2-2.5 GB total in Zstd Parquet)
CORE_TABLES: dict[str, dict] = {
    'trade_cal': {
        'partitioned': False,
        'pk': ('exchange', 'cal_date'),
        'date_col': 'cal_date',
        'date_cols': ('cal_date',),
        'optional_date_cols': ('pretrade_date',),
        'required_cols': ('exchange', 'cal_date', 'is_open'),
    },
    'stock_basic': {
        'partitioned': False,
        'pk': ('ts_code',),
        'date_col': None,
        'optional_date_cols': ('list_date', 'delist_date'),
        'required_cols': ('ts_code', 'list_date', 'list_status'),
    },
    'namechange': {
        'partitioned': False,
        'pk': ('ts_code', 'start_date', 'name'),
        'date_col': 'start_date',
        'optional_date_cols': ('start_date', 'end_date', 'ann_date'),
        'required_cols': ('ts_code', 'name', 'start_date'),
    },
    'daily_raw': {
        'partitioned': True,
        'pk': ('ts_code', 'trade_date'),
        'date_col': 'trade_date',
        'date_cols': ('trade_date',),
        'required_cols': ('ts_code', 'trade_date', 'open', 'high', 'low', 'close', 'vol', 'amount'),
        'positive_price_cols': ('open', 'high', 'low', 'close'),
        'non_negative_cols': ('vol', 'amount'),
        'drift_check_cols': ('open', 'high', 'low', 'close', 'vol', 'amount'),
    },
    'adj_factor': {
        'partitioned': True,
        'pk': ('ts_code', 'trade_date'),
        'date_col': 'trade_date',
        'date_cols': ('trade_date',),
        'required_cols': ('ts_code', 'trade_date', 'adj_factor'),
        'positive_price_cols': ('adj_factor',),
        'drift_check_cols': ('adj_factor',),
    },
    'stk_limit': {
        'partitioned': True,
        'pk': ('ts_code', 'trade_date'),
        'date_col': 'trade_date',
        'date_cols': ('trade_date',),
        'required_cols': ('ts_code', 'trade_date', 'up_limit', 'down_limit'),
        'non_negative_cols': ('up_limit', 'down_limit'),
    },
    'suspend_d': {
        'partitioned': True,
        'pk': ('ts_code', 'trade_date', 'suspend_type', 'suspend_timing'),
        'date_col': 'trade_date',
        'date_cols': ('trade_date',),
        'required_cols': ('ts_code', 'trade_date', 'suspend_type'),
    },
    'daily_basic': {
        'partitioned': True,
        'pk': ('ts_code', 'trade_date'),
        'date_col': 'trade_date',
        'date_cols': ('trade_date',),
        'required_cols': ('ts_code', 'trade_date', 'close', 'total_mv', 'circ_mv'),
        'positive_price_cols': ('close', 'total_mv', 'circ_mv'),
        'nullable_numeric_cols': (
            'pe', 'pe_ttm', 'pb', 'ps', 'ps_ttm', 'dv_ratio', 'dv_ttm',
            'turnover_rate', 'turnover_rate_f', 'volume_ratio',
            'total_share', 'float_share', 'free_share',
        ),
    },
    'dividend': {
        'partitioned': False,
        'pk': ('ts_code', 'end_date', 'ann_date', 'div_proc', 'imp_ann_date', *DIVIDEND_PLAN_COLUMNS),
        'date_col': 'pit_date',
        'date_cols': ('end_date',),
        'optional_date_cols': ('ann_date', *DIVIDEND_EVENT_DATES),
        'required_cols': ('ts_code', 'end_date', 'ann_date', 'div_proc'),
        'nullable_numeric_cols': ('stk_div', 'stk_bo_rate', 'stk_co_rate', 'cash_div', 'cash_div_tax', 'base_share'),
    },
    'financial_pit': {
        'partitioned': True,
        'pk': ('ts_code', 'statement_type', 'end_date', 'f_ann_date', 'ann_date',
               'report_type', 'comp_type', 'update_flag'),
        'date_col': 'pit_date',
        'date_cols': ('end_date',),
        'optional_date_cols': ('ann_date', 'f_ann_date'),
        'required_cols': ('ts_code', 'statement_type', 'end_date', 'ann_date', 'report_type', 'update_flag'),
    },
    'industry_pit': {
        'partitioned': False,
        'pk': ('src', 'ts_code', 'l1_code', 'in_date'),
        'date_col': 'in_date',
        'optional_date_cols': ('in_date', 'out_date'),
        'required_cols': ('src', 'ts_code', 'l1_code', 'l1_name', 'in_date', 'out_date'),
    },
    'index_daily': {
        'partitioned': False,
        'pk': ('ts_code', 'trade_date'),
        'date_col': 'trade_date',
        'date_cols': ('trade_date',),
        'required_cols': ('ts_code', 'trade_date', 'open', 'high', 'low', 'close', 'vol', 'amount'),
        'positive_price_cols': ('open', 'high', 'low', 'close'),
        'non_negative_cols': ('vol', 'amount'),
        'drift_check_cols': ('open', 'high', 'low', 'close', 'vol', 'amount'),
    },
    'index_weight': {
        'partitioned': True,
        'pk': ('index_code', 'con_code', 'trade_date'),
        'date_col': 'trade_date',
        'date_cols': ('trade_date',),
        'symbol_col': 'index_code',
        'required_cols': ('index_code', 'con_code', 'trade_date', 'weight'),
        'non_negative_cols': ('weight',),
    },
    'etf_daily_raw': {
        'partitioned': True,
        'pk': ('ts_code', 'trade_date'),
        'date_col': 'trade_date',
        'date_cols': ('trade_date',),
        'required_cols': ('ts_code', 'trade_date', 'open', 'high', 'low', 'close', 'vol', 'amount'),
        'positive_price_cols': ('open', 'high', 'low', 'close'),
        'non_negative_cols': ('vol', 'amount'),
        'drift_check_cols': ('open', 'high', 'low', 'close', 'vol', 'amount'),
    },
    'cb_daily_raw': {
        'partitioned': True,
        'pk': ('ts_code', 'trade_date'),
        'date_col': 'trade_date',
        'date_cols': ('trade_date',),
        'required_cols': ('ts_code', 'trade_date', 'open', 'high', 'low', 'close', 'vol', 'amount'),
        'positive_price_cols': ('open', 'high', 'low', 'close'),
        'non_negative_cols': ('vol', 'amount'),
        'drift_check_cols': ('open', 'high', 'low', 'close', 'vol', 'amount'),
    },
}

_FORBIDDEN_COL_RE = re.compile(r'(?:^|_)(?:qfq|forward_adj|pre_adj)(?:_|$)', re.I)


class DataDriftDetectedError(RuntimeError):
    """Raised when historical adj_factor/price values drifted and no full-refetch handler resolved them."""

    def __init__(self, table: str, drifted_symbols: list[str], details: list[dict]):
        self.table = table
        self.drifted_symbols = sorted(set(drifted_symbols))
        self.details = details
        super().__init__(
            f'表 {table} 检测到 {len(self.drifted_symbols)} 只标的的历史数据漂移，禁止静默拼接：'
            f'{", ".join(self.drifted_symbols[:10])}'
        )


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def normalize_iso_date(val) -> str:
    """Strictly parse and normalize a real calendar date to YYYY-MM-DD (rejects e.g. 2025-02-31)."""
    if val is None or (isinstance(val, float) and np.isnan(val)):
        raise ValueError(f'非法日期格式：{val!r}')
    s = str(val).strip()
    if len(s) == 8 and s.isdigit():
        candidate = f'{s[:4]}-{s[4:6]}-{s[6:8]}'
    elif len(s) == 10 and s[4] == '-' and s[7] == '-':
        candidate = s
    else:
        raise ValueError(f'非法日期格式：{val!r}')
    try:
        datetime.strptime(candidate, '%Y-%m-%d')
    except ValueError as exc:
        raise ValueError(f'不存在的日历日期：{val!r}') from exc
    return candidate


def normalize_optional_iso_date(val) -> str:
    if pd.isna(val):
        return ''
    s = str(val).strip()
    if not s or s.lower() in ('none', 'nan', 'nat'):
        return ''
    return normalize_iso_date(s)


def prepare_industry_pit(df: pd.DataFrame, *, src: str = 'SW2021') -> pd.DataFrame:
    """Adapter helper for Tushare index_member_all / industry_pit responses."""
    out = df.copy()
    if 'src' not in out.columns:
        out['src'] = str(src)
    if 'out_date' not in out.columns:
        raise ValueError('industry_pit 缺少 out_date 列（现役记录可为空，但禁止省略该列以免丢失历史剔除日）')
    return out


def _coerce_numeric_col(df: pd.DataFrame, col: str, *, allow_null: bool = False) -> pd.Series:
    raw = df[col]
    orig_null = raw.isna() | (raw.astype(str).str.strip().isin(('', 'None', 'none', 'NaN', 'nan', 'NaT')))
    vals = pd.to_numeric(raw, errors='coerce')
    bad_parse = vals.isna() & (~orig_null)
    if bad_parse.any():
        sample = raw.loc[bad_parse].head(3).tolist()
        raise ValueError(f'数值列 {col} 存在无法解析的非数值内容：{sample}')
    if not allow_null and vals.isna().any():
        raise ValueError(f'必填数值列 {col} 存在空值/NaN')
    finite_mask = vals.isna() | np.isfinite(vals)
    if not finite_mask.all():
        raise ValueError(f'数值列 {col} 存在无穷大（Inf）')
    return vals.astype('float64')


def _normalize_df(table: str, df: pd.DataFrame) -> pd.DataFrame:
    """Enforce table allowlist, forbid QFQ columns, canonicalize dates/types/PIT keys, and validate invariants."""
    if table not in CORE_TABLES:
        raise ValueError(f'表 {table} 不在精简核心数据湖白名单内（冷门/分钟线/前复权表禁止入湖）')
    if not isinstance(df, pd.DataFrame) or df.empty:
        raise ValueError(f'表 {table} 写入数据为空')
    for col in df.columns:
        if _FORBIDDEN_COL_RE.search(str(col)):
            raise ValueError(f'禁止将前复权(QFQ)列写入共享数据湖：{col}')

    spec = CORE_TABLES[table]
    missing = [c for c in spec['required_cols'] if c not in df.columns]
    if missing:
        raise ValueError(f'表 {table} 缺少必填列：{", ".join(missing)}')

    out = df.copy()

    # Table-specific structural preparation BEFORE PK & date checks
    if table == 'suspend_d':
        if 'suspend_timing' not in out.columns:
            out['suspend_timing'] = ''
        else:
            out['suspend_timing'] = out['suspend_timing'].fillna('').astype(str).str.strip()

    if table == 'dividend':
        if 'imp_ann_date' not in out.columns:
            out['imp_ann_date'] = ''
        for col in DIVIDEND_PLAN_COLUMNS:
            if col not in out:
                out[col] = np.nan

    if table == 'financial_pit':
        if 'f_ann_date' not in out.columns:
            out['f_ann_date'] = out['ann_date']
        comp_type = out.get('comp_type', pd.Series('', index=out.index))
        out['comp_type'] = comp_type.astype('string').fillna('').str.replace(r'^(\d+)\.0+$', r'\1', regex=True)

    if table in ('namechange', 'stock_basic'):
        for col in spec['optional_date_cols']:
            if col not in out:
                out[col] = ''

    # Normalize optional date columns
    for dcol in spec.get('optional_date_cols', ()):
        if dcol in out.columns:
            out[dcol] = out[dcol].map(normalize_optional_iso_date)

    # Compute strict PIT visibility timestamps, then remove records with no dated evidence.
    keep = None
    if table == 'dividend':
        ann = out['ann_date']
        implementation = out['imp_ann_date']
        if 'ex_date' in out:
            implementation = implementation.mask(
                implementation.eq('') & out['div_proc'].astype(str).str.strip().eq('实施'),
                out['ex_date'],
            )
        pit = ann.where(ann.ge(implementation), implementation)
        missing_ann = ann.eq('')
        if missing_ann.any():
            fallback = out.loc[missing_ann, 'imp_ann_date'].copy()
            for col in DIVIDEND_EVENT_DATES[1:]:
                if col in out:
                    candidate = out.loc[missing_ann, col]
                    fallback = fallback.where(fallback.ge(candidate), candidate)
            pit.loc[missing_ann] = fallback
        out['pit_date'] = pit
        keep = pit.ne('')

    if table == 'financial_pit':
        ann = out['ann_date'] = out['ann_date'].mask(out['ann_date'].eq(''), out['f_ann_date'])
        out['f_ann_date'] = out['f_ann_date'].mask(out['f_ann_date'].eq(''), ann)
        out['pit_date'] = ann.where(ann.ge(out['f_ann_date']), out['f_ann_date'])
        keep = out['pit_date'].ne('')

    if table == 'namechange':
        keep = out['start_date'].ne('')
    if table == 'industry_pit':
        keep = out['in_date'].ne('')
    if table == 'stock_basic':
        keep = out['list_date'].ne('') & ~(out['list_status'].eq('D') & out['delist_date'].eq(''))

    if keep is not None and not keep.all():
        LOGGER.warning('表 %s 已剔除 %d 条缺少有效可见日期或资格区间的记录', table, int((~keep).sum()))
        out = out.loc[keep].copy()
        if out.empty:
            raise ValueError(f'表 {table} 写入数据为空')

    # Strictly validate required dates on the remaining records.
    for dcol in spec.get('date_cols', ()):
        if dcol in out.columns:
            if out[dcol].isna().any():
                raise ValueError(f'表 {table} 必填日期列 {dcol} 存在空值')
            out[dcol] = out[dcol].map(normalize_iso_date)

    if table in ('cb_daily_raw', 'etf_daily_raw'):
        close = _coerce_numeric_col(out, 'close')
        vol = _coerce_numeric_col(out, 'vol')
        amount = _coerce_numeric_col(out, 'amount')
        zero_turnover = vol.eq(0) & amount.eq(0)
        for col in ('open', 'high', 'low'):
            price = _coerce_numeric_col(out, col)
            out[col] = price.mask(zero_turnover & close.gt(0) & price.eq(0), close)

        if table == 'cb_daily_raw':
            missing_ohl = out[['open', 'high', 'low']].eq(0).all(axis=1)
            placeholder = missing_ohl & close.eq(0) & zero_turnover & out['ts_code'].notna()
            # Preserve strict validation for unverified traded bars with missing prices.
            known_gap = (
                missing_ohl & close.gt(0) & vol.gt(0) & amount.gt(0)
                & out['ts_code'].eq('124017.SZ') & out['trade_date'].isin(_CB_124017_MISSING_OHL_DATES)
            )
            excluded = placeholder | known_gap
            if excluded.any():
                sample = list(out.loc[excluded, ['ts_code', 'trade_date']].head(10)
                              .itertuples(index=False, name=None))
                LOGGER.warning('表 %s 剔除 %d 条全零无成交占位、%d 条已核实开高低缺失的有成交记录，样例键 %s',
                               table, int(placeholder.sum()), int(known_gap.sum()), sample)
                out = out.loc[~excluded].copy()

    # Canonicalize & validate numeric columns (write coerced float64 back to DataFrame)
    for col in spec.get('positive_price_cols', ()):
        vals = _coerce_numeric_col(out, col, allow_null=False)
        if (vals <= 0).any():
            raise ValueError(f'表 {table} 价格/因子/市值列 {col} 存在非正值')
        out[col] = vals

    for col in spec.get('non_negative_cols', ()):
        vals = _coerce_numeric_col(out, col, allow_null=False)
        if (vals < 0).any():
            raise ValueError(f'表 {table} 非负列 {col} 存在负值')
        out[col] = vals

    for col in spec.get('nullable_numeric_cols', ()):
        if col in out.columns:
            out[col] = _coerce_numeric_col(out, col, allow_null=True)

    if {'high', 'low'}.issubset(out.columns):
        if (out['high'] < out['low']).any():
            raise ValueError(f'表 {table} 存在 high < low 异常行情')

    if table == 'stk_limit':
        # Tushare publishes both zero and a large upper cap on no-limit days.
        limited = out['up_limit'].gt(0) & out['up_limit'].lt(99999) & out['down_limit'].gt(0)
        if (limited & out['up_limit'].lt(out['down_limit'])).any():
            raise ValueError('表 stk_limit 存在 up_limit < down_limit 异常记录')
        out['has_price_limit'] = limited.astype(bool)

    if table in OHLCV_TABLES:
        for col in ('pre_close', 'change', 'pct_chg'):
            if col not in out:
                out[col] = np.nan
            out[col] = _coerce_numeric_col(out, col, allow_null=True)
        out = out.reindex(columns=[*OHLCV_COLUMNS, *out.columns.difference(OHLCV_COLUMNS, sort=False)])

    if table == 'trade_cal':
        def _canon_is_open(val) -> int:
            if val is None or (isinstance(val, float) and np.isnan(val)) or pd.isna(val):
                raise ValueError('表 trade_cal 的 is_open 存在空值')
            if isinstance(val, (bool, np.bool_)):
                return 1 if bool(val) else 0
            if isinstance(val, (int, np.integer)):
                iv = int(val)
                if iv in (0, 1):
                    return iv
                raise ValueError(f'表 trade_cal 的 is_open 取值非法：{val!r}')
            s = str(val).strip().lower()
            if s in ('0', '0.0', 'false'):
                return 0
            if s in ('1', '1.0', 'true'):
                return 1
            raise ValueError(f'表 trade_cal 的 is_open 取值非法：{val!r}')
        out['is_open'] = out['is_open'].map(_canon_is_open).astype('int8')

    # Validate PK non-null and canonicalize string PKs
    for pk_col in spec['pk']:
        if pk_col not in out.columns:
            raise ValueError(f'表 {table} 缺少主键列 {pk_col}')
        if table == 'dividend' and pk_col in DIVIDEND_PLAN_COLUMNS:
            continue
        if out[pk_col].isna().any():
            raise ValueError(f'表 {table} 主键列 {pk_col} 存在空值')
        if pk_col not in spec.get('positive_price_cols', ()) and pk_col not in spec.get('non_negative_cols', ()):
            out[pk_col] = out[pk_col].astype(str).str.strip()

    if table == 'dividend':
        out = _deduplicate_dividend(out)
    else:
        out = out.drop_duplicates(subset=list(spec['pk']), keep='last')
    out = out.sort_values(list(spec['pk'])).reset_index(drop=True)
    return out


def _deduplicate_dividend(frame):
    """Preserve distinct plans and rank duplicate metadata independently of source order."""
    pk = list(CORE_TABLES['dividend']['pk'])
    tied = frame.duplicated(pk, keep=False)
    if not tied.any():
        return frame
    candidates = frame.loc[tied].copy()
    values = candidates.reindex(sorted(candidates.columns), axis=1).fillna('').astype(str)
    candidates['_fallback_visibility'] = candidates['pit_date'].where(candidates['ann_date'].eq(''), '')
    candidates['_populated'] = values.ne('').sum(axis=1)
    candidates['_tie_break'] = values.apply(lambda row: json.dumps(row.tolist()), axis=1)
    winners = candidates.sort_values(
        ['_fallback_visibility', '_populated', '_tie_break'],
    ).drop_duplicates(pk, keep='last')
    return pd.concat([frame.loc[~tied], winners[frame.columns]], ignore_index=True)


def validate_table_and_columns(table: str, df: pd.DataFrame) -> dict:
    """Validate table allowlist, QFQ prohibition, and canonical schema invariants."""
    _normalize_df(table, df)
    return CORE_TABLES[table]


def _replace_with_retry(src: Path, dst: Path, *, retries: int = 20, base_delay: float = 0.05) -> None:
    last_exc: OSError | None = None
    for attempt in range(retries):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last_exc = exc
            time.sleep(min(0.25, base_delay * (attempt + 1)))
        except OSError as exc:
            if getattr(exc, 'winerror', None) in (5, 32):
                last_exc = exc
                time.sleep(min(0.25, base_delay * (attempt + 1)))
            else:
                raise
    raise last_exc if last_exc is not None else PermissionError(f'无法替换文件：{dst}')


def _atomic_write_parquet(path: Path, df: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.tmp.{os.getpid()}.{time.time_ns()}')
    try:
        df.to_parquet(tmp, index=False, compression='zstd')
        with tmp.open('r+b') as f:
            os.fsync(f.fileno())
        _replace_with_retry(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.tmp.{os.getpid()}.{time.time_ns()}')
    raw = json.dumps(payload, ensure_ascii=False, indent=2) + '\n'
    try:
        with tmp.open('w', encoding='utf-8') as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        _replace_with_retry(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


@contextmanager
def writer_lock(lake_root: Path):
    """OS-managed exclusive cross-process file lock (never evicts live writers by mtime)."""
    lake_root = Path(lake_root)
    lake_root.mkdir(parents=True, exist_ok=True)
    lock_path = lake_root / LOCK_NAME
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    locked = False
    try:
        if os.name == 'nt':
            # Ensure lock file has at least 1 byte before locking byte 0
            if os.fstat(fd).st_size == 0:
                os.write(fd, b' ')
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError as exc:
                raise RuntimeError(f'数据湖写入锁被其他活进程占用：{lock_path}') from exc
        else:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError as exc:
                raise RuntimeError(f'数据湖写入锁被其他活进程占用：{lock_path}') from exc
        # Record diagnostic owner metadata without touching lock byte 0
        owner_path = lake_root / f'{LOCK_NAME}.owner'
        try:
            _atomic_write_json(owner_path, {'pid': os.getpid(), 'at': datetime.now(timezone.utc).isoformat()})
        except OSError:
            pass
        yield lock_path
    finally:
        if locked:
            try:
                if os.name == 'nt':
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def detect_historical_drift(
    existing: pd.DataFrame,
    incoming: pd.DataFrame,
    *,
    table: str,
    rel_tol: float = 1e-6,
    lookback_dates: int | None = None,  # kept for signature compatibility; ALL overlapping keys are checked
) -> list[dict]:
    """Compare ALL overlapping primary keys on drift_check_cols (full OHLCV / adj_factor)."""
    del lookback_dates  # NEVER truncate overlap checks; every overlapping incoming key must be checked
    spec = CORE_TABLES[table]
    check_cols = spec.get('drift_check_cols', ())
    if not check_cols or existing.empty or incoming.empty:
        return []
    pk = list(spec['pk'])
    date_col = spec['date_col']
    merged = existing[pk + list(check_cols)].merge(
        incoming[pk + list(check_cols)], on=pk, suffixes=('_old', '_new'), how='inner',
    )
    if merged.empty:
        return []
    drifts: list[dict] = []
    for col in check_cols:
        old_v = pd.to_numeric(merged[f'{col}_old'], errors='coerce')
        new_v = pd.to_numeric(merged[f'{col}_new'], errors='coerce')
        denom = np.maximum(np.abs(old_v), 1e-12)
        rel_diff = np.abs(new_v - old_v) / denom
        bad = merged.loc[(rel_diff > rel_tol) | (~np.isfinite(rel_diff))]
        for _, row in bad.iterrows():
            ov = float(row[f'{col}_old'])
            nv = float(row[f'{col}_new'])
            drifts.append(dict(
                ts_code=str(row.get('ts_code', '')),
                date=str(row.get(date_col, '')),
                column=col,
                old_value=ov,
                new_value=nv,
                rel_diff=float(abs(nv - ov) / max(abs(ov), 1e-12)),
            ))
    return drifts


def _tables_partition_paths(tables_root: Path, table: str) -> list[Path]:
    spec = CORE_TABLES[table]
    if spec['partitioned']:
        tdir = tables_root / table
        if not tdir.exists():
            return []
        return sorted(tdir.glob('year=*.parquet'))
    single = tables_root / f'{table}.parquet'
    return [single] if single.exists() else []


def _snapshot_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', value):
        raise ValueError(f'非法 snapshot_id：{value!r}')
    return value


def _manifest_digest(manifest):
    body = {key: val for key, val in manifest.items() if key != 'manifest_sha256'}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def _read_snapshot_manifest(lake_root, snapshot_id):
    path = lake_root / SNAPSHOTS_DIR / _snapshot_id(snapshot_id) / MANIFEST_NAME
    if path.absolute() != path.resolve() or not path.is_file():
        raise ValueError(f'快照清单缺失或越界：{path}')
    manifest = json.loads(path.read_text(encoding='utf-8'))
    if (not isinstance(manifest, dict) or manifest.get('snapshot_id') != snapshot_id
            or manifest.get('manifest_sha256') != _manifest_digest(manifest)):
        raise ValueError(f'快照 ID 或 manifest_sha256 失配：{path}')
    return manifest


def _read_published_manifest_unlocked(lake_root: Path) -> dict | None:
    lake_root = lake_root.resolve()
    ptr_path = lake_root / CURRENT_POINTER_NAME
    if os.path.lexists(ptr_path):
        if ptr_path.is_symlink() or not ptr_path.is_file():
            raise ValueError(f'无效的权威快照指针：{ptr_path}')
        ptr = json.loads(ptr_path.read_text(encoding='utf-8'))
        if not isinstance(ptr, dict) or ptr.get('schema_version') != SCHEMA_VERSION:
            raise ValueError(f'无效的权威快照指针：{ptr_path}')
        snapshot_id = _snapshot_id(ptr.get('snapshot_id'))
        if ptr.get('manifest_rel_path') != f'{SNAPSHOTS_DIR}/{snapshot_id}/{MANIFEST_NAME}':
            raise ValueError(f'current.json 目标路径与 ID 失配：{ptr_path}')
        manifest = _read_snapshot_manifest(lake_root, snapshot_id)
        if ptr.get('manifest_sha256') != manifest['manifest_sha256']:
            raise ValueError(f'current.json manifest_sha256 失配：{ptr_path}')
        return manifest
    mpath = lake_root / MANIFEST_NAME
    if mpath.is_file():
        return json.loads(mpath.read_text(encoding='utf-8'))
    return None


def _clone_published_tables_to_staging(lake_root: Path, staging_tables_root: Path) -> None:
    """Seed staging/tables from the currently published manifest's pinned files (read-only copy/hardlink)."""
    if not any(os.path.lexists(lake_root / name) for name in (CURRENT_POINTER_NAME, MANIFEST_NAME)):
        return
    checked = verify_manifest(lake_root)
    if not checked['ok']:
        raise RuntimeError('禁止继承父快照：' + '；'.join(checked['reasons']))
    manifest = checked['manifest']
    for table, meta in (manifest.get('tables') or {}).items():
        if table not in CORE_TABLES:
            continue
        spec = CORE_TABLES[table]
        for item in meta.get('files', []):
            src = lake_root / item['rel_path']
            if spec['partitioned']:
                dst = staging_tables_root / table / src.name
            else:
                dst = staging_tables_root / f'{table}.parquet'
            dst.parent.mkdir(parents=True, exist_ok=True)
            # Every upsert replaces a partition atomically, so unchanged inodes can be shared.
            if src.relative_to(lake_root).parts[0] == SNAPSHOTS_DIR:
                os.link(src, dst)
            else:
                _atomic_write_parquet(dst, _normalize_df(table, pd.read_parquet(src)))


def _validate_drifted_refetch(
    table: str,
    drifted_syms: list[str],
    existing_all: pd.DataFrame,
    refetched: pd.DataFrame,
    date_col: str,
    *,
    incoming_dates_by_sym: dict[str, set[str]] | None = None,
    drifted_dates_by_sym: dict[str, set[str]] | None = None,
    drifts: list[dict],
    drift_rel_tol: float,
) -> dict[str, str]:
    """Ensure every drifted symbol covers all requested/drifted keys and all existing keys inside the window."""
    ref_max_by_sym: dict[str, str] = {}
    if 'ts_code' not in refetched.columns:
        raise RuntimeError(f'全历史重拉 {table} 缺少 ts_code 列')
    for sym in drifted_syms:
        ref_sym = refetched[refetched['ts_code'] == sym]
        if ref_sym.empty:
            raise RuntimeError(f'全历史重拉 {table} 缺失漂移标的 {sym} 的数据，中止写入')
        ref_dates = set(ref_sym[date_col])
        ref_min = str(ref_sym[date_col].min())
        ref_max = str(ref_sym[date_col].max())

        req_dates = set()
        if incoming_dates_by_sym:
            req_dates |= set(incoming_dates_by_sym.get(sym, ()))
        if drifted_dates_by_sym:
            req_dates |= set(drifted_dates_by_sym.get(sym, ()))
        if req_dates:
            missing_req = sorted(req_dates - ref_dates)
            if missing_req:
                raise RuntimeError(
                    f'全历史重拉 {table} 标的 {sym} 缺失触发漂移或本次入参交易日，中止替换：{missing_req[:10]}'
                )
            req_max = max(req_dates)
            if ref_max < req_max:
                raise RuntimeError(
                    f'全历史重拉 {table} 标的 {sym} 截断：重拉最晚日期 {ref_max} 早于请求区间上界 {req_max}'
                )
            window_end = max(ref_max, req_max)
        else:
            window_end = ref_max

        ref_max_by_sym[sym] = window_end
        if not existing_all.empty and 'ts_code' in existing_all.columns:
            ex_sym = existing_all[existing_all['ts_code'] == sym]
            if not ex_sym.empty:
                ex_in_window = ex_sym[ex_sym[date_col] <= window_end]
                if not ex_in_window.empty:
                    ex_min = str(ex_in_window[date_col].min())
                    if ref_min > ex_min:
                        raise RuntimeError(
                            f'全历史重拉 {table} 标的 {sym} 疑似被截断：'
                            f'重拉最早日期 {ref_min} 晚于库内已有最早日期 {ex_min}'
                        )
                    ex_dates = set(ex_in_window[date_col])
                    missing_dates = sorted(ex_dates - ref_dates)
                    if missing_dates:
                        raise RuntimeError(
                            f'全历史重拉 {table} 标的 {sym} 缺失 {len(missing_dates)} 个既有交易日，中止替换：{missing_dates[:10]}'
                        )
    checked = refetched.set_index(['ts_code', date_col])
    for drift in drifts:
        key = (drift['ts_code'], drift['date'])
        expected = drift['new_value']
        actual = float(checked.at[key, drift['column']])
        if not np.isfinite(actual) or abs(actual - expected) / max(abs(expected), 1e-12) > drift_rel_tol:
            raise RuntimeError(f'全历史重拉 {table} 触发键新值不一致：{key} {drift["column"]} '
                               f'增量={expected} 重拉={actual}')
    return ref_max_by_sym


def _upsert_into_tables_dir(
    tables_root: Path,
    table: str,
    incoming_df: pd.DataFrame,
    *,
    drift_rel_tol: float = 1e-6,
    full_refetch_fn: Callable[[str, list[str]], pd.DataFrame] | None = None,
) -> dict:
    clean = _normalize_df(table, incoming_df)
    spec = CORE_TABLES[table]
    pk = list(spec['pk'])
    date_col = spec.get('date_col')
    drifted_resolved: list[str] = []

    if spec['partitioned']:
        years = sorted(clean[date_col].str.slice(0, 4).unique())
        existing_parts: dict[str, pd.DataFrame] = {}
        for y in years:
            p = tables_root / table / f'year={y}.parquet'
            if p.exists():
                previous = pd.read_parquet(p)
                if table == 'financial_pit':
                    previous = _normalize_df(table, previous)
                existing_parts[y] = previous
        existing_overlap = pd.concat(existing_parts.values(), ignore_index=True) if existing_parts else pd.DataFrame()
        drifts = detect_historical_drift(existing_overlap, clean, table=table, rel_tol=drift_rel_tol)
        if drifts:
            drifted_syms = sorted({d['ts_code'] for d in drifts if d.get('ts_code')})
            if full_refetch_fn is None:
                raise DataDriftDetectedError(table, drifted_syms, drifts)
            raw_refetched = full_refetch_fn(table, drifted_syms)
            refetched = _normalize_df(table, raw_refetched)

            all_paths = _tables_partition_paths(tables_root, table)
            existing_all_frames = [pd.read_parquet(p) for p in all_paths]
            existing_all = pd.concat(existing_all_frames, ignore_index=True) if existing_all_frames else pd.DataFrame()
            inc_dates_by_sym = {
                s: set(clean.loc[clean['ts_code'] == s, date_col])
                for s in drifted_syms
            }
            drift_dates_by_sym: dict[str, set[str]] = {}
            for d in drifts:
                s = d.get('ts_code')
                dt = d.get('date')
                if s and dt:
                    drift_dates_by_sym.setdefault(s, set()).add(str(dt))
            ref_max_by_sym = _validate_drifted_refetch(
                table,
                drifted_syms,
                existing_all,
                refetched,
                date_col,
                incoming_dates_by_sym=inc_dates_by_sym,
                drifted_dates_by_sym=drift_dates_by_sym,
                drifts=drifts,
                drift_rel_tol=drift_rel_tol,
            )

            all_years = sorted(
                {p.stem.split('=')[1] for p in all_paths}
                | set(years)
                | set(refetched[date_col].str.slice(0, 4).unique())
            )
            for y in all_years:
                p = tables_root / table / f'year={y}.parquet'
                original = pd.read_parquet(p) if p.exists() else pd.DataFrame(columns=clean.columns)
                base = original
                if not base.empty and 'ts_code' in base.columns:
                    # Keep non-drifted symbols AND keep drifted-symbol rows strictly AFTER their refetch end date
                    keep_mask = ~base['ts_code'].isin(drifted_syms)
                    for sym, rmax in ref_max_by_sym.items():
                        keep_mask = keep_mask | ((base['ts_code'] == sym) & (base[date_col] > rmax))
                    base = base[keep_mask]
                inc_y = clean[(clean[date_col].str.slice(0, 4) == y) & (~clean['ts_code'].isin(drifted_syms))]
                ref_y = refetched[refetched[date_col].str.slice(0, 4) == y]
                parts = [x for x in (base, inc_y, ref_y) if not x.empty]
                if parts:
                    merged = pd.concat(parts, ignore_index=True).drop_duplicates(subset=pk, keep='last')
                    merged = merged.sort_values(pk).reset_index(drop=True)
                    if not p.exists() or not merged.equals(original):
                        _atomic_write_parquet(p, merged)
                elif p.exists():
                    # Remove partition that became empty after symbol replacement
                    p.unlink()
            drifted_resolved = drifted_syms
        else:
            for y in years:
                p = tables_root / table / f'year={y}.parquet'
                inc_y = clean[clean[date_col].str.slice(0, 4) == y]
                if y in existing_parts and not existing_parts[y].empty:
                    merged = pd.concat([existing_parts[y], inc_y], ignore_index=True)
                    merged = merged.drop_duplicates(subset=pk, keep='last').sort_values(pk).reset_index(drop=True)
                else:
                    merged = inc_y.reset_index(drop=True)
                if y not in existing_parts or not merged.equals(existing_parts[y]):
                    _atomic_write_parquet(p, merged)
    else:
        p = tables_root / f'{table}.parquet'
        if p.exists():
            existing = pd.read_parquet(p)
            if table == 'dividend':
                existing = _normalize_df(table, existing)
            drifts = detect_historical_drift(existing, clean, table=table, rel_tol=drift_rel_tol)
            if drifts:
                drifted_syms = sorted({d['ts_code'] for d in drifts if d.get('ts_code')})
                if full_refetch_fn is None:
                    raise DataDriftDetectedError(table, drifted_syms, drifts)
                refetched = _normalize_df(table, full_refetch_fn(table, drifted_syms))
                inc_dates_by_sym = {
                    s: set(clean.loc[clean['ts_code'] == s, date_col])
                    for s in drifted_syms
                }
                drift_dates_by_sym: dict[str, set[str]] = {}
                for d in drifts:
                    s = d.get('ts_code')
                    dt = d.get('date')
                    if s and dt:
                        drift_dates_by_sym.setdefault(s, set()).add(str(dt))
                ref_max_by_sym = _validate_drifted_refetch(
                    table,
                    drifted_syms,
                    existing,
                    refetched,
                    date_col,
                    incoming_dates_by_sym=inc_dates_by_sym,
                    drifted_dates_by_sym=drift_dates_by_sym,
                    drifts=drifts,
                    drift_rel_tol=drift_rel_tol,
                )
                keep_mask = ~existing['ts_code'].isin(drifted_syms)
                for sym, rmax in ref_max_by_sym.items():
                    keep_mask = keep_mask | ((existing['ts_code'] == sym) & (existing[date_col] > rmax))
                existing_kept = existing[keep_mask]
                clean_rest = clean[~clean['ts_code'].isin(drifted_syms)]
                merged = pd.concat([existing_kept, clean_rest, refetched], ignore_index=True)
                drifted_resolved = drifted_syms
            else:
                merged = pd.concat([existing, clean], ignore_index=True)
            if table == 'dividend':
                merged = _deduplicate_dividend(merged)
            merged = merged.drop_duplicates(subset=pk, keep='last').sort_values(pk).reset_index(drop=True)
        else:
            merged = clean
        _atomic_write_parquet(p, merged)

    return dict(
        table=table,
        incoming_rows=len(clean),
        drifted_symbols_resolved=drifted_resolved,
    )


def _build_manifest_for_snapshot(lake_root: Path, snapshot_dir: Path, snapshot_id: str) -> dict:
    tables_root = snapshot_dir / 'tables'
    tables_meta: dict[str, dict] = {}
    latest_dates: list[str] = []
    for table, spec in CORE_TABLES.items():
        files = _tables_partition_paths(tables_root, table)
        if not files:
            continue
        entries = []
        total_rows = 0
        date_col = spec.get('date_col')
        for fp in files:
            df = pd.read_parquet(fp)
            rows = int(len(df))
            total_rows += rows
            min_d = str(df[date_col].min()) if (date_col and rows > 0 and date_col in df.columns) else None
            max_d = str(df[date_col].max()) if (date_col and rows > 0 and date_col in df.columns) else None
            if table in ('daily_raw', 'etf_daily_raw', 'cb_daily_raw', 'index_daily') and max_d:
                latest_dates.append(max_d)
            rel_under_snapshot = fp.relative_to(snapshot_dir).as_posix()
            entries.append(dict(
                rel_path=f'{SNAPSHOTS_DIR}/{snapshot_id}/{rel_under_snapshot}',
                rows=rows,
                bytes=fp.stat().st_size,
                min_date=min_d,
                max_date=max_d,
                sha256=sha256_file(fp),
            ))
        tables_meta[table] = dict(
            total_rows=total_rows, files=entries,
            update_scope='daily' if table in DAILY_UPDATE_TABLES else 'bootstrap_extension',
        )

    if not tables_meta:
        raise RuntimeError('禁止发布空数据湖快照（没有任何有效核心表）')

    now_utc = datetime.now(timezone.utc)
    manifest = dict(
        schema_version=SCHEMA_VERSION,
        snapshot_id=snapshot_id,
        updated_at=now_utc.isoformat(),
        latest_trading_day=max(latest_dates) if latest_dates else None,
        tables=tables_meta,
    )
    manifest['manifest_sha256'] = _manifest_digest(manifest)
    return manifest


class StagedLakeTransaction:
    """Isolated generational snapshot builder; never mutates the live published snapshot on failure."""

    def __init__(self, lake_root: Path, snapshot_id: str | None = None):
        self.lake_root = Path(lake_root).resolve()
        now_utc = datetime.now(timezone.utc)
        self.snapshot_id = _snapshot_id(snapshot_id or
                                        f'snapshot_{now_utc.strftime("%Y%m%dT%H%M%SZ")}_{time.time_ns() % 1_000_000:06d}')
        self.staging_dir = self.lake_root / STAGING_DIR / self.snapshot_id
        self.tables_root = self.staging_dir / 'tables'
        self._committed = False
        self._lock_cm = None

    def __enter__(self) -> 'StagedLakeTransaction':
        self._lock_cm = writer_lock(self.lake_root)
        self._lock_cm.__enter__()
        try:
            if self.staging_dir.resolve() != self.staging_dir:
                raise ValueError(f'暂存路径使用链接或重解析点：{self.staging_dir}')
            if self.staging_dir.exists():
                shutil.rmtree(self.staging_dir, ignore_errors=True)
            self.tables_root.mkdir(parents=True, exist_ok=True)
            _clone_published_tables_to_staging(self.lake_root, self.tables_root)
        except Exception:
            if self.staging_dir.resolve() == self.staging_dir:
                shutil.rmtree(self.staging_dir, ignore_errors=True)
            self._lock_cm.__exit__(None, None, None)
            raise
        return self

    def upsert(
        self,
        table: str,
        incoming_df: pd.DataFrame,
        *,
        drift_rel_tol: float = 1e-6,
        full_refetch_fn: Callable[[str, list[str]], pd.DataFrame] | None = None,
    ) -> dict:
        if self._committed:
            raise RuntimeError('快照事务已提交，禁止继续写入')
        return _upsert_into_tables_dir(
            self.tables_root,
            table,
            incoming_df,
            drift_rel_tol=drift_rel_tol,
            full_refetch_fn=full_refetch_fn,
        )

    def read_staged_table(
        self,
        table: str,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        symbols: Iterable[str] | None = None,
    ) -> pd.DataFrame:
        """Read uncommitted staged table data inside this transaction for pre-commit reconciliation."""
        if table not in CORE_TABLES:
            raise ValueError(f'表 {table} 不在核心数据湖白名单内')
        spec = CORE_TABLES[table]
        paths = _tables_partition_paths(self.tables_root, table)
        if not paths:
            return pd.DataFrame(columns=list(spec['required_cols']))
        df = pd.concat([pd.read_parquet(fp) for fp in paths], ignore_index=True)
        date_col = spec.get('date_col')
        s_iso = normalize_iso_date(start_date) if start_date else None
        e_iso = normalize_iso_date(end_date) if end_date else None
        if date_col and s_iso:
            df = df[df[date_col] >= s_iso]
        if date_col and e_iso:
            df = df[df[date_col] <= e_iso]
        if symbols is not None and 'ts_code' in df.columns:
            df = df[df['ts_code'].isin(set(symbols))]
        return df.reset_index(drop=True)

    def replace_suspension_dates(self, dates, incoming):
        if self._committed:
            raise RuntimeError('快照事务已提交，禁止继续写入')
        dates = {normalize_iso_date(day) for day in dates}
        clean = _normalize_df('suspend_d', incoming) if not incoming.empty else incoming
        if not clean.empty and not set(clean['trade_date']) <= dates:
            raise ValueError('停牌事件包含未请求日期')
        pk = list(CORE_TABLES['suspend_d']['pk'])
        for year in sorted({day[:4] for day in dates}):
            path = self.tables_root / 'suspend_d' / f'year={year}.parquet'
            base = pd.read_parquet(path) if path.exists() else clean.iloc[:0]
            retained = base[~base['trade_date'].isin(dates)] if not base.empty else base
            added = clean[clean['trade_date'].str[:4] == year] if not clean.empty else clean
            frames = [frame for frame in (retained, added) if not frame.empty]
            if frames:
                merged = pd.concat(frames, ignore_index=True).sort_values(pk).reset_index(drop=True)
                if not merged.equals(base):
                    _atomic_write_parquet(path, merged)
            elif path.exists():
                path.unlink()
        return dict(table='suspend_d', incoming_rows=len(clean), replaced_dates=sorted(dates))

    def commit(self) -> dict:
        if self._committed:
            raise RuntimeError('快照事务已提交，禁止重复提交')
        manifest = _build_manifest_for_snapshot(self.lake_root, self.staging_dir, self.snapshot_id)
        _atomic_write_json(self.staging_dir / MANIFEST_NAME, manifest)
        final_dir = self.lake_root / SNAPSHOTS_DIR / self.snapshot_id
        if final_dir.resolve() != final_dir or os.path.lexists(final_dir):
            raise ValueError(f'快照发布路径越界或 ID 已存在：{final_dir}')
        final_dir.parent.mkdir(parents=True, exist_ok=True)
        os.replace(self.staging_dir, final_dir)
        pointer = dict(
            schema_version=SCHEMA_VERSION,
            snapshot_id=self.snapshot_id,
            manifest_rel_path=f'{SNAPSHOTS_DIR}/{self.snapshot_id}/{MANIFEST_NAME}',
            manifest_sha256=manifest['manifest_sha256'],
            published_at=manifest['updated_at'],
        )
        # SINGLE authoritative commit point: readers resolve exclusively via current.json
        _atomic_write_json(self.lake_root / CURRENT_POINTER_NAME, pointer)
        self._committed = True
        # Best-effort compatibility mirror for legacy root manifest.json; never fails an already-committed snapshot
        try:
            _atomic_write_json(self.lake_root / MANIFEST_NAME, manifest)
        except OSError as exc:
            manifest['compat_manifest_warning'] = f'兼容根 manifest.json 更新失败（权威指针 current.json 已生效）：{exc}'
        return manifest

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if not self._committed and self.staging_dir.exists():
                shutil.rmtree(self.staging_dir, ignore_errors=True)
        finally:
            if self._lock_cm is not None:
                self._lock_cm.__exit__(exc_type, exc, tb)


def staged_transaction(lake_root: Path, *, snapshot_id: str | None = None) -> StagedLakeTransaction:
    return StagedLakeTransaction(lake_root, snapshot_id=snapshot_id)


def upsert_table(
    lake_root: Path,
    table: str,
    incoming_df: pd.DataFrame,
    *,
    drift_rel_tol: float = 1e-6,
    lookback_dates: int = 5,
    full_refetch_fn: Callable[[str, list[str]], pd.DataFrame] | None = None,
) -> dict:
    """Atomically upsert a single table into a new immutable snapshot and publish its manifest."""
    del lookback_dates
    with staged_transaction(lake_root) as tx:
        res = tx.upsert(table, incoming_df, drift_rel_tol=drift_rel_tol, full_refetch_fn=full_refetch_fn)
        manifest = tx.commit()
    res['snapshot_id'] = manifest['snapshot_id']
    res['manifest_sha256'] = manifest['manifest_sha256']
    return res


def build_and_publish_manifest(lake_root: Path, *, snapshot_id: str | None = None) -> dict:
    """Re-verify and publish a clean immutable snapshot manifest under the writer lock."""
    lake_root = Path(lake_root)
    with staged_transaction(lake_root, snapshot_id=snapshot_id) as tx:
        # Also pick up any legacy tables/ directory files if no snapshot was published yet
        legacy_tables = lake_root / 'tables'
        if legacy_tables.exists() and not any(tx.tables_root.rglob('*.parquet')):
            for table in CORE_TABLES:
                for src in _tables_partition_paths(legacy_tables, table):
                    tx.upsert(table, pd.read_parquet(src))
        return tx.commit()


def verify_manifest(lake_root: Path, *, allow_empty: bool = False) -> dict:
    """Verify every pinned table file against the active immutable snapshot manifest."""
    lake_root = Path(lake_root).resolve()
    manifest = _read_published_manifest_unlocked(lake_root)
    if manifest is None:
        return dict(ok=False, reasons=[f'缺少数据湖清单：{lake_root / MANIFEST_NAME}'])
    return _verify_snapshot_files(lake_root, manifest, allow_empty=allow_empty)


def _verify_snapshot_files(lake_root, manifest, *, allow_empty=False):
    reasons = []
    if manifest.get('schema_version') != SCHEMA_VERSION:
        reasons.append(f'schema_version 不匹配：{manifest.get("schema_version")}')
    expected_sha = manifest.get('manifest_sha256')
    actual_sha = _manifest_digest(manifest)
    if expected_sha != actual_sha:
        reasons.append('manifest_sha256 校验失败（清单可能被篡改或损坏）')
    tables = manifest.get('tables') or {}
    if not allow_empty and not tables:
        reasons.append('数据湖清单不包含任何核心表（空快照无效）')
    for table, meta in tables.items():
        if table not in CORE_TABLES:
            reasons.append(f'清单包含未授权表：{table}')
            continue
        for item in meta.get('files', []):
            fp = lake_root / item['rel_path']
            generation = lake_root / SNAPSHOTS_DIR / _snapshot_id(manifest['snapshot_id']) / 'tables'
            roots = (generation,) if (generation.parent / MANIFEST_NAME).is_file() else (lake_root / 'tables',)
            if fp != fp.resolve() or not any(fp.is_relative_to(root) for root in roots):
                reasons.append(f'数据文件越界：{item["rel_path"]}')
                continue
            if not fp.is_file():
                reasons.append(f'缺失数据文件：{item["rel_path"]}')
                continue
            if sha256_file(fp) != item['sha256']:
                reasons.append(f'数据文件哈希不匹配：{item["rel_path"]}')
    return dict(
        ok=not reasons,
        snapshot_id=manifest.get('snapshot_id'),
        latest_trading_day=manifest.get('latest_trading_day'),
        manifest_sha256=expected_sha,
        reasons=reasons,
        manifest=manifest,
    )


_OPEN_SNAPSHOTS = WeakSet()


class LakeSnapshot:
    """A read-only session pinned to a single verified manifest."""

    def __init__(self, lake_root, manifest):
        self.lake_root = lake_root
        self.snapshot_id = manifest['snapshot_id']
        self._manifest = manifest
        _OPEN_SNAPSHOTS.add(self)

    def read_table(self, table, *, start_date=None, end_date=None, symbols=None):
        if os.environ.get('QUANT_DATA_LAKE_BYPASS') == '1':
            raise RuntimeError('当前处于实时数据复核模式，禁止读取共享缓存')
        return _read_manifest_table(self.lake_root, self._manifest, table, start_date, end_date, symbols)


def open_snapshot(lake_root: Path, snapshot_id: str | None = None) -> LakeSnapshot:
    if os.environ.get('QUANT_DATA_LAKE_BYPASS') == '1':
        raise RuntimeError('当前处于实时数据复核模式，禁止读取共享缓存')
    root = Path(lake_root).resolve()
    check = (verify_manifest(root) if snapshot_id is None
             else _verify_snapshot_files(root, _read_snapshot_manifest(root, snapshot_id)))
    if not check['ok']:
        raise RuntimeError('数据湖完整性校验失败：' + '；'.join(check['reasons']))
    return LakeSnapshot(root, check['manifest'])


def gc_snapshots(lake_root: Path, keep_last: int = 7, pinned_ids: Iterable[str] = ()) -> list[str]:
    """Remove old generations under the writer lock. Supply active IDs from other processes."""
    if isinstance(keep_last, bool) or not isinstance(keep_last, int) or keep_last < 0:
        raise ValueError('keep_last 须为非负整数')
    root = Path(lake_root).resolve()
    pinned = {_snapshot_id(value) for value in pinned_ids}
    with writer_lock(root):
        active = _read_published_manifest_unlocked(root)
        if active is None:
            return []
        pinned.add(active['snapshot_id'])
        pinned.update(view.snapshot_id for view in list(_OPEN_SNAPSHOTS) if view.lake_root == root)
        snapshots = root / SNAPSHOTS_DIR
        generations = []
        for folder in snapshots.iterdir() if snapshots.exists() else ():
            if folder.is_dir() and folder.resolve() == folder:
                doc = _read_snapshot_manifest(root, folder.name)
                generations.append((doc['updated_at'], folder))
        generations.sort(reverse=True)
        removed = []
        for _, folder in generations[keep_last:]:
            if folder.name not in pinned:
                shutil.rmtree(folder)
                removed.append(folder.name)
        return removed


def read_table(
    lake_root: Path,
    table: str,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    symbols: Iterable[str] | None = None,
    verify: bool = True,
) -> pd.DataFrame:
    """Read-only lake consumer that reads EXCLUSIVELY the files pinned in manifest.json."""
    if os.environ.get('QUANT_DATA_LAKE_BYPASS') == '1':
        raise RuntimeError('当前处于实时数据复核模式（QUANT_DATA_LAKE_BYPASS=1），禁止读取共享缓存')
    lake_root = Path(lake_root)
    if table not in CORE_TABLES:
        raise ValueError(f'表 {table} 不在核心数据湖白名单内')
    if verify:
        return open_snapshot(lake_root).read_table(table, start_date=start_date,
                                                  end_date=end_date, symbols=symbols)
    manifest = _read_published_manifest_unlocked(lake_root)
    if manifest is None:
        raise RuntimeError(f'缺少数据湖清单：{lake_root / MANIFEST_NAME}')
    return _read_manifest_table(lake_root, manifest, table, start_date, end_date, symbols)


def _read_manifest_table(lake_root, manifest, table, start_date, end_date, symbols):
    spec = CORE_TABLES[table]
    date_col = spec.get('date_col')
    s_iso = normalize_iso_date(start_date) if start_date else None
    e_iso = normalize_iso_date(end_date) if end_date else None
    if s_iso and e_iso and s_iso > e_iso:
        raise ValueError('数据请求日期倒置')

    table_meta = (manifest.get('tables') or {}).get(table)
    if not table_meta or not table_meta.get('files'):
        return empty_table(table)

    selected: list[Path] = []
    for item in table_meta['files']:
        fp = lake_root / item['rel_path']
        if spec['partitioned']:
            min_d = item.get('min_date')
            max_d = item.get('max_date')
            if s_iso and max_d and max_d < s_iso:
                continue
            if e_iso and min_d and min_d > e_iso:
                continue
        selected.append(fp)
    if not selected:
        return empty_table(table)

    df = pd.concat([pd.read_parquet(fp) for fp in selected], ignore_index=True)
    df = filter_table_window(table, df, s_iso, e_iso, symbols)
    if df.empty:
        empty = empty_table(table)
        if table == 'suspend_d':
            return empty
        df = empty.reindex(columns=list(dict.fromkeys([*empty.columns, *df.columns])))
    elif table in ('financial_pit', 'dividend', 'stk_limit', 'trade_cal', 'stock_basic', 'namechange', *OHLCV_TABLES):
        df = _normalize_df(table, df)
    return sort_table(table, df)

def empty_table(table):
    spec = CORE_TABLES[table]
    columns = list(dict.fromkeys((*spec['required_cols'], *spec['pk'])))
    if table in OHLCV_TABLES:
        columns = list(OHLCV_COLUMNS)
    extra = {
        'trade_cal': {'pretrade_date': 'object', 'is_open': 'int8'},
        'stk_limit': {'has_price_limit': 'bool'},
        'financial_pit': {'pit_date': 'object'},
        'dividend': {'pit_date': 'object'},
    }
    types = dict.fromkeys(columns, 'object')
    types.update(extra.get(table, {}))
    return pd.DataFrame({col: pd.Series(dtype=dtype) for col, dtype in types.items()})


def sort_table(table, df):
    pk = CORE_TABLES[table]['pk']
    if table in OHLCV_TABLES:
        lead = [col for col in OHLCV_COLUMNS if col in df]
    else:
        lead = list(dict.fromkeys((*CORE_TABLES[table]['required_cols'], *pk)))
        lead = [col for col in lead if col in df]
    columns = [*lead, *sorted(set(df.columns) - set(lead))]
    return df.loc[:, columns].sort_values(list(pk)).reset_index(drop=True)


def filter_table_window(table, df, s_iso, e_iso, symbols):
    spec = CORE_TABLES[table]
    date_col = spec.get('date_col')
    if table in ('industry_pit', 'namechange'):
        out_col = 'out_date' if table == 'industry_pit' else 'end_date'
        if e_iso:
            df = df[df[date_col] <= e_iso]
        lower = s_iso or e_iso
        if lower and out_col in df:
            stop = df[out_col].fillna('')
            still_active = stop.gt(lower) if table == 'industry_pit' else stop.ge(lower)
            df = df[stop.eq('') | still_active]
    else:
        if date_col and s_iso:
            df = df[df[date_col] >= s_iso]
        if date_col and e_iso:
            df = df[df[date_col] <= e_iso]

    symbol_col = spec.get('symbol_col', 'ts_code')
    if symbols is not None and symbol_col in df:
        df = df[df[symbol_col].isin(symbols)]
    return df


def reconcile_cross_source(
    qmt_df: pd.DataFrame,
    tushare_df: pd.DataFrame,
    *,
    max_close_rel_diff: float = 0.001,
    min_overlap_rows: int = 1,
    expected_keys: Iterable[tuple[str, str]] | None = None,
    min_coverage_ratio: float = 1.0,
) -> dict:
    """Cross-source consistency check between QMT 8002 and Tushare raw closes with strict key coverage."""
    q = qmt_df.copy() if qmt_df is not None else pd.DataFrame(columns=['ts_code', 'trade_date', 'close'])
    t = tushare_df.copy() if tushare_df is not None else pd.DataFrame(columns=['ts_code', 'trade_date', 'close'])
    if not q.empty:
        q['trade_date'] = q['trade_date'].map(normalize_iso_date)
        q['ts_code'] = q['ts_code'].astype(str).str.strip()
        q = q.drop_duplicates(subset=['ts_code', 'trade_date'], keep='last')
    if not t.empty:
        t['trade_date'] = t['trade_date'].map(normalize_iso_date)
        t['ts_code'] = t['ts_code'].astype(str).str.strip()
        t = t.drop_duplicates(subset=['ts_code', 'trade_date'], keep='last')

    if expected_keys is not None:
        exp_set = {(str(s).strip(), normalize_iso_date(d)) for s, d in expected_keys}
    else:
        exp_set = set(zip(t['ts_code'], t['trade_date'])) if not t.empty else set()

    if not exp_set:
        return dict(
            ok=False,
            expected_keys=0,
            overlap_rows=0,
            coverage_ratio=0.0,
            mismatch_count=0,
            reason='待对账预期键集合为空（抽样标的或目标交易日缺失）',
        )

    merged = q[['ts_code', 'trade_date', 'close']].merge(
        t[['ts_code', 'trade_date', 'close']], on=['ts_code', 'trade_date'], suffixes=('_qmt', '_ts'),
    )
    matched_keys = set(zip(merged['ts_code'], merged['trade_date'])) if not merged.empty else set()
    covered = matched_keys & exp_set
    coverage_ratio = len(covered) / len(exp_set)
    missing_keys = sorted(exp_set - covered)

    if len(merged) < min_overlap_rows or coverage_ratio < min_coverage_ratio - 1e-12:
        return dict(
            ok=False,
            expected_keys=len(exp_set),
            overlap_rows=int(len(merged)),
            coverage_ratio=float(coverage_ratio),
            missing_keys=[{'ts_code': s, 'trade_date': d} for s, d in missing_keys[:10]],
            mismatch_count=0,
            reason=(
                f'跨源键覆盖不足：matched={len(covered)}/{len(exp_set)} '
                f'({coverage_ratio:.2%} < {min_coverage_ratio:.2%})'
            ),
        )

    q_c = pd.to_numeric(merged['close_qmt'], errors='coerce')
    t_c = pd.to_numeric(merged['close_ts'], errors='coerce')
    rel_diff = np.abs(q_c - t_c) / np.maximum(np.abs(t_c), 1e-12)
    bad = merged.loc[(rel_diff > max_close_rel_diff) | (~np.isfinite(rel_diff))]
    samples = [
        dict(ts_code=str(r['ts_code']), trade_date=str(r['trade_date']),
             close_qmt=float(r['close_qmt']), close_ts=float(r['close_ts']))
        for _, r in bad.head(10).iterrows()
    ]
    return dict(
        ok=bad.empty,
        expected_keys=len(exp_set),
        overlap_rows=int(len(merged)),
        coverage_ratio=float(coverage_ratio),
        mismatch_count=int(len(bad)),
        max_observed_rel_diff=float(rel_diff.max()) if len(rel_diff) else 0.0,
        samples=samples,
    )

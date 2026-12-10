"""Deterministic pure-Python post-market updater for Shared Data Lake (cn_daily_v1).

Zero LLM calls, zero model quota consumption.
Supports:
- `--mode incremental`: daily post-market update (e.g. 17:30 via Windows Task Scheduler),
  fetches trailing `lookback_days` OPEN trading days via trade_cal (default 5 open days),
  stages all updates inside an isolated generational snapshot transaction, automatically
  performs chunked full-history per-symbol refetch on historical drift, verifies strict
  cross-source QMT 8002 (GET) vs Tushare reconciliation, and ONLY THEN atomically flips
  the published snapshot pointer and manifest.json.
- `--mode verify`: read-only SHA-256 integrity audit of the active data lake snapshot.
"""

from __future__ import annotations

import argparse
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import json
import logging
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Callable
import urllib.error
import urllib.parse
import urllib.request

import pandas as pd

from data_source_router import normalize_fields
import shared_data_lake as lake


TUSHARE_URL = 'https://api.tushare.pro'
QMT_BASE_URL = os.environ.get('QMT_MARKET_URL', 'http://127.0.0.1:8002')
SHANGHAI_TZ = timezone(timedelta(hours=8))
TUSHARE_TRUNCATION_THRESHOLD = 5000
TUSHARE_PAGE_SIZE = 6000
TUSHARE_PAGE_SIZES = {
    'cb_daily': 2000,
    'dividend': 2000,
    'fina_indicator': 100,
    'stk_limit': 5800,
    'suspend_d': 5000,
    'suspend': 1000,
    'index_member_all': 2000,
    'index_weight': 5000,
    'fund_daily': 5000,
}
DEFAULT_BOOTSTRAP_RATE_LIMIT = 380
DEFAULT_BOOTSTRAP_WORKERS = 4

REQUIRED_DAILY_TABLES = ('daily_raw', 'adj_factor', 'stk_limit', 'daily_basic')
SPARSE_EVENT_TABLES = ('suspend_d',)
HISTORICAL_MASTER_MAX_GAP = 0.005
HISTORICAL_AUX_MAX_GAP = 0.01
BEIJING_EXCHANGE_FIRST_SESSION = '2021-11-15'
BEIJING_ARCHIVE_GAP_END = '2021-12-31'
B_SHARE_CODE = r'(?:20\d{4}\.SZ|900\d{3}\.(?:SH|BJ))'
# Tushare backfills the successor codes into the current master and factor series.
HISTORICAL_CODE_ALIASES = {
    '000022.SZ': ('001872.SZ', '2018-12-26'),
    '000043.SZ': ('001914.SZ', '2019-12-16'),
    '300114.SZ': ('302132.SZ', '2025-02-17'),
    '834415.BJ': ('920415.BJ', '2025-10-09'),
    '836263.BJ': ('920263.BJ', '2025-10-09'),
}
LOGGER = logging.getLogger(__name__)


class _RateLimiter:
    """Thread-safe pacing limiter capped below Tushare's per-minute ceiling."""

    def __init__(self, calls_per_minute: int = DEFAULT_BOOTSTRAP_RATE_LIMIT):
        self._interval = 60.0 / max(1, int(calls_per_minute))
        self._lock = threading.Lock()
        self._next_ts = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            if now < self._next_ts:
                sleep_for = self._next_ts - now
                self._next_ts += self._interval
            else:
                sleep_for = 0.0
                self._next_ts = now + self._interval
        if sleep_for > 0:
            time.sleep(sleep_for)


def _http_json(
    url: str,
    *,
    method: str = 'GET',
    payload: dict | None = None,
    timeout: int = 60,
    max_retries: int = 3,
    retry_backoff_s: float = 0.5,
) -> dict:
    data = json.dumps(payload).encode('utf-8') if payload is not None else None
    headers = {'Content-Type': 'application/json'} if payload is not None else {}
    last_exc: Exception | None = None
    for attempt in range(max(1, int(max_retries))):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < max_retries:
                time.sleep(retry_backoff_s * (2 ** attempt))
                continue
            raise
        except (TimeoutError, urllib.error.URLError, OSError) as exc:
            last_exc = exc
            if attempt + 1 < max_retries:
                time.sleep(retry_backoff_s * (2 ** attempt))
                continue
            raise
    raise last_exc if last_exc is not None else RuntimeError(f'HTTP 请求失败：{url}')


def _post_json(url: str, payload: dict, *, timeout: int = 60, max_retries: int = 3) -> dict:
    return _http_json(url, method='POST', payload=payload, timeout=timeout, max_retries=max_retries)


def _get_json(url: str, *, timeout: int = 30, max_retries: int = 3) -> dict:
    return _http_json(url, method='GET', timeout=timeout, max_retries=max_retries)


def _tushare_token() -> str:
    tok = os.environ.get('TUSHARE_OFFICIAL_TOKEN') or os.environ.get('TUSHARE_TOKEN') or ''
    if not tok:
        raise RuntimeError('缺少环境变量 TUSHARE_OFFICIAL_TOKEN / TUSHARE_TOKEN')
    return tok


def tushare_query(
    api_name: str,
    params: dict,
    *,
    fields: str | list[str] = '',
    timeout: int = 60,
    sleep_s: float = 0.15,
    max_retries: int = 5,
    rate_limiter: _RateLimiter | None = None,
) -> pd.DataFrame:
    """Rate-limited deterministic Tushare Pro POST query with bounded transient retries."""
    token = _tushare_token()
    fields = ','.join(normalize_fields(fields))
    if api_name == 'stock_basic' and not fields:
        fields = 'ts_code,symbol,name,area,industry,market,exchange,list_status,list_date,delist_date'
    page_size = TUSHARE_PAGE_SIZES.get(api_name, TUSHARE_PAGE_SIZE)
    offset = int(params.get('offset', 0))
    rows = []
    columns = None
    seen = set()
    while True:
        page_params = {**params, 'limit': page_size, 'offset': offset}
        payload = {'api_name': api_name, 'token': token, 'params': page_params, 'fields': fields}
        body = None
        for attempt in range(max(1, int(max_retries))):
            if rate_limiter is not None:
                rate_limiter.wait()
            body = _post_json(TUSHARE_URL, payload, timeout=timeout, max_retries=max_retries)
            if body.get('code') == 0:
                break
            msg = str(body.get('msg') or '')
            rate_hit = any(k in msg for k in ('每分钟', '频率', '频次', '频繁', 'too many', 'rate'))
            if rate_hit and attempt + 1 < max_retries:
                time.sleep(min(20.0, 2.0 * (2 ** attempt)))
                continue
            raise RuntimeError(f'Tushare {api_name} 报错(code={body.get("code")}): {msg}')
        data = body.get('data') or {}
        cols, items = data.get('fields') or [], data.get('items') or []
        if rate_limiter is None and sleep_s > 0:
            time.sleep(sleep_s)
        if len(items) > page_size:
            raise RuntimeError(f'Tushare {api_name} 分页超出 limit')
        if api_name == 'fina_indicator' and not fields and items and 'update_flag' not in cols:
            # Default provider fields omit the version key. Request it before comparing pages.
            fields = ','.join([*cols, 'update_flag'])
            continue
        if items:
            page_keys = {tuple(row) for row in items}
            if rows and (seen & page_keys or cols != columns):
                raise RuntimeError(f'Tushare {api_name} 分页重叠或字段变化，疑似截断：offset={offset}')
            columns = cols
            seen.update(page_keys)
            rows.extend(items)
        if len(items) < page_size:
            return pd.DataFrame(rows, columns=columns or cols)
        offset += len(items)


def concat_tushare_frames(frames: list[pd.DataFrame]) -> pd.DataFrame:
    """Combine nonempty Tushare responses without all-null columns influencing dtype inference."""
    pages = [frame for frame in frames if not frame.empty]
    if not pages:
        return pd.DataFrame()
    if len(pages) == 1:
        return pages[0].reset_index(drop=True)
    columns = list(dict.fromkeys(col for page in pages for col in page.columns))
    populated = [page.dropna(axis='columns', how='all') for page in pages]
    return pd.concat(populated, ignore_index=True).reindex(columns=columns)


def _parse_qmt_bar_date(raw_time) -> str:
    """Parse QMT bar timestamp (ms epoch, s epoch, YYYYMMDD, or YYYY-MM-DD) in Asia/Shanghai."""
    if raw_time is None:
        raise ValueError('QMT 行情记录缺少时间字段')
    if isinstance(raw_time, (int, float)) and not isinstance(raw_time, bool):
        num = int(raw_time)
        if num >= 10_000_000_000:  # millisecond epoch (e.g. 1735574400000)
            return datetime.fromtimestamp(num / 1000.0, tz=SHANGHAI_TZ).strftime('%Y-%m-%d')
        if num >= 1_000_000_000:  # second epoch
            return datetime.fromtimestamp(num, tz=SHANGHAI_TZ).strftime('%Y-%m-%d')
        return lake.normalize_iso_date(str(num))
    s = str(raw_time).strip()
    if s.isdigit():
        num = int(s)
        if len(s) >= 12:
            return datetime.fromtimestamp(num / 1000.0, tz=SHANGHAI_TZ).strftime('%Y-%m-%d')
        if len(s) == 10:
            return datetime.fromtimestamp(num, tz=SHANGHAI_TZ).strftime('%Y-%m-%d')
        return lake.normalize_iso_date(s)
    return lake.normalize_iso_date(s[:10])


def qmt_fetch_raw_close(
    symbols: list[str],
    start_iso: str,
    end_iso: str,
    *,
    timeout: int = 30,
    max_retries: int = 3,
) -> pd.DataFrame:
    """Fetch unadjusted raw daily closes from read-only QMT 8002 gateway via GET /api/v1/market_data."""
    ohlcv = qmt_fetch_raw_ohlcv(symbols, start_iso, end_iso, timeout=timeout, max_retries=max_retries)
    if ohlcv.empty:
        return pd.DataFrame(columns=['ts_code', 'trade_date', 'close'])
    return ohlcv[['ts_code', 'trade_date', 'close']].copy()


def qmt_fetch_raw_ohlcv(
    symbols: list[str],
    start_iso: str,
    end_iso: str,
    *,
    amount_divisor: float = 1000.0,
    timeout: int = 30,
    max_retries: int = 3,
) -> pd.DataFrame:
    """Fetch unadjusted raw daily OHLCV from read-only QMT 8002 gateway via GET /api/v1/market_data.

    Volume stays in lots. Amount is converted from CNY to the target Tushare table's units.
    """
    if urllib.parse.urlsplit(QMT_BASE_URL).port != 8002:
        raise ValueError('QMT 行情只允许 8002 端口')
    if not math.isfinite(amount_divisor) or amount_divisor <= 0:
        raise ValueError('amount_divisor 必须为正有限值')
    rows = []
    s_compact = lake.normalize_iso_date(start_iso).replace('-', '')
    e_compact = lake.normalize_iso_date(end_iso).replace('-', '')
    for sym in symbols:
        qs = urllib.parse.urlencode({
            'stock_code': sym,
            'period': '1d',
            'start_time': s_compact,
            'end_time': e_compact,
            'dividend_type': 'none',
            'fill_data': 'false',
            'download': 'false',
        })
        url = f'{QMT_BASE_URL.rstrip("/")}/api/v1/market_data?{qs}'
        body = _get_json(url, timeout=timeout, max_retries=max_retries)
        if not isinstance(body, dict):
            raise RuntimeError(f'QMT 8002 返回非 JSON 对象：{type(body).__name__}')
        bars = body.get('bars')
        if bars is None:
            bars = body.get('data')
        if isinstance(bars, list):
            sym_bars = bars
        elif isinstance(bars, dict) and isinstance(bars.get(sym), list):
            sym_bars = bars[sym]
        else:
            raise RuntimeError(f'QMT 8002 响应形状异常（期望 bars 为列表）：sym={sym}, keys={list(body.keys())}')
        for b in sym_bars:
            if not isinstance(b, dict):
                continue
            raw_t = b.get('time') if b.get('time') is not None else (b.get('date') or b.get('trade_date'))
            close_val = b.get('close')
            if raw_t is None or close_val is None:
                continue
            c = float(close_val)
            if not math.isfinite(c) or c <= 0:
                continue
            td = _parse_qmt_bar_date(raw_t)
            o = float(b.get('open', c) if b.get('open') is not None else c)
            h = float(b.get('high', c) if b.get('high') is not None else c)
            l = float(b.get('low', c) if b.get('low') is not None else c)
            vol = float(b.get('volume', b.get('vol', 0.0)) or 0.0)
            amt_raw = float(b.get('amount', 0.0) or 0.0)
            prior = b.get('preClose', b.get('pre_close'))
            prior = float(prior) if prior is not None else None
            has_prior = prior is not None and math.isfinite(prior) and prior > 0
            rows.append({
                'ts_code': sym,
                'trade_date': td,
                'open': o,
                'high': h,
                'low': l,
                'close': c,
                'pre_close': prior,
                'change': round(c - prior, 4) if has_prior else None,
                'pct_chg': round((c / prior - 1) * 100, 4) if has_prior else None,
                'vol': vol,
                'amount': amt_raw / amount_divisor,
            })
    return pd.DataFrame(rows, columns=lake.OHLCV_COLUMNS)


def _chunked_date_ranges(start_iso: str, end_iso: str, *, chunk_years: int = 5) -> list[tuple[str, str]]:
    s = date.fromisoformat(lake.normalize_iso_date(start_iso))
    e = date.fromisoformat(lake.normalize_iso_date(end_iso))
    if s > e:
        return []
    ranges: list[tuple[str, str]] = []
    cur = s
    while cur <= e:
        end_year = min(cur.year + chunk_years - 1, e.year)
        chunk_end = min(date(end_year, 12, 31), e)
        ranges.append((cur.strftime('%Y%m%d'), chunk_end.strftime('%Y%m%d')))
        cur = chunk_end + timedelta(days=1)
    return ranges


def _fetch_symbol_range_recursive(
    fetch_fn: Callable[[str, dict], pd.DataFrame],
    api_name: str,
    sym: str,
    start_ymd: str,
    end_ymd: str,
) -> list[pd.DataFrame]:
    df = fetch_fn(api_name, {'ts_code': sym, 'start_date': start_ymd, 'end_date': end_ymd})
    if df is None or df.empty:
        return []
    if len(df) >= TUSHARE_TRUNCATION_THRESHOLD:
        s = date(int(start_ymd[:4]), int(start_ymd[4:6]), int(start_ymd[6:8]))
        e = date(int(end_ymd[:4]), int(end_ymd[4:6]), int(end_ymd[6:8]))
        if (e - s).days <= 1:
            raise RuntimeError(f'源接口在单日区间仍触及截断阈值({len(df)}行)：{api_name} {sym} {start_ymd}')
        mid = s + timedelta(days=(e - s).days // 2)
        left = _fetch_symbol_range_recursive(fetch_fn, api_name, sym, start_ymd, mid.strftime('%Y%m%d'))
        right = _fetch_symbol_range_recursive(fetch_fn, api_name, sym, (mid + timedelta(days=1)).strftime('%Y%m%d'), end_ymd)
        return left + right
    return [df]


def _fetch_stock_universe(fetch_fn):
    frames = []
    for status in ('L', 'D', 'P'):
        frame = fetch_fn('stock_basic', {'list_status': status})
        if frame is not None and not frame.empty:
            frames.append(frame.assign(list_status=status))
        elif status == 'L':
            raise RuntimeError('stock_basic 缺少在市名录，阻断发布')
    universe = lake._normalize_df('stock_basic', concat_tushare_frames(frames))
    if not universe['list_status'].eq('L').any():
        raise RuntimeError('stock_basic 缺少有效上市日的在市名录，阻断发布')
    return universe


def _daily_keys(frame):
    return set(zip(frame['ts_code'], frame['trade_date']))


def _full_day_suspensions(events, daily_keys):
    if events.empty:
        return set()
    keys = _daily_keys(events[events['suspend_type'] == 'S'])
    full = {'', 'none', 'nan', 'full', '全天'}
    partial = ~events['suspend_timing'].str.lower().isin(full)
    disqualified = _daily_keys(events[(events['suspend_type'] != 'S') | partial])
    return keys - disqualified - daily_keys


def _align_historical_codes(table, frame, historical_dates):
    cutovers = frame['ts_code'].map({old: change for old, (_, change) in HISTORICAL_CODE_ALIASES.items()})
    alias = cutovers.notna() & frame['trade_date'].lt(cutovers.fillna('')) & frame['trade_date'].isin(historical_dates)
    if not alias.any():
        return frame
    keys = ['ts_code', 'trade_date']
    original = frame.loc[~alias]
    successor = {old: new for old, (new, _) in HISTORICAL_CODE_ALIASES.items()}
    remapped = frame.loc[alias].assign(ts_code=lambda part: part.ts_code.map(successor))
    if table == 'suspend_d':
        return lake._normalize_df(table, pd.concat([original, remapped], ignore_index=True))
    check_columns = {
        'daily_raw': lake.CORE_TABLES['daily_raw']['drift_check_cols'],
        'daily_basic': ('close', 'total_mv', 'circ_mv'),
        'adj_factor': ('adj_factor',),
        'stk_limit': ('up_limit', 'down_limit'),
    }[table]
    overlap = remapped.merge(original, on=keys, suffixes=('_old', '_new'))
    for col in check_columns:
        if not overlap.empty and not all(
            math.isclose(old, new, rel_tol=1e-6)
            for old, new in zip(overlap[f'{col}_old'], overlap[f'{col}_new'])
        ):
            raise RuntimeError(f'{table} 历史代码映射字段冲突：{col} {overlap[keys].to_dict("records")}')
    LOGGER.info('%s 已对齐历史更码记录 %d 行；同日别名重叠 %d 行', table, len(remapped), len(overlap))
    return pd.concat([remapped, original], ignore_index=True).drop_duplicates(keys, keep='last')


def _scope_daily_tables(fetched, universe):
    """Keep the A-share session population after removing identifiable provider spillover."""
    master = universe.set_index('ts_code')
    has_trade = pd.MultiIndex.from_frame(fetched['daily_raw'][['ts_code', 'trade_date']])
    scoped, excluded = {}, {}
    for table, frame in fetched.items():
        codes, dates = frame['ts_code'], frame['trade_date']
        b_shares = codes.str.fullmatch(B_SHARE_CODE)
        listed = codes.map(master['list_date']).fillna('')
        pre_bse = codes.str.endswith('.BJ') & (
            dates.lt(BEIJING_EXCHANGE_FIRST_SESSION) | (listed.ne('') & dates.lt(listed))
        )
        outside = b_shares | pre_bse
        if table in ('adj_factor', 'stk_limit') and 'delist_date' in master:
            delisted = codes.map(master['delist_date']).fillna('')
            has_daily = pd.MultiIndex.from_frame(frame[['ts_code', 'trade_date']]).isin(has_trade)
            outside |= delisted.ne('') & dates.ge(delisted) & ~has_daily
        scoped[table] = frame.loc[~outside]
        if outside.any():
            excluded[table] = int(outside.sum())
    if excluded:
        LOGGER.info('已剔除跨市场及退市后无行情的辅助记录 %s', excluded)
    return scoped, excluded


def _restore_archived_suspensions(fetched, historical_dates, universe, existing_trades, fetch_fn):
    """Recover confirmed full-day halts missing from the daily feed using dated archive records."""
    if not historical_dates:
        return []
    events = fetched.get('suspend_d', lake.empty_table('suspend_d'))
    quoted = _daily_keys(fetched['daily_raw']) | _daily_keys(fetched['daily_basic']) | existing_trades
    auxiliary = _daily_keys(fetched['adj_factor']) | _daily_keys(fetched['stk_limit'])
    unexplained = auxiliary - quoted - _daily_keys(events)
    historical = set(historical_dates)
    master = universe.set_index('ts_code')
    gaps = {}
    for code, day in sorted(unexplained):
        if day not in historical or code not in master.index:
            continue
        info = master.loc[code]
        if info['list_date'] <= day and (not info['delist_date'] or day < info['delist_date']):
            gaps.setdefault(code, []).append(day)
    recovered = []
    for code, days in gaps.items():
        archive = fetch_fn('suspend', {'ts_code': code})
        if archive is None or archive.empty:
            continue
        archive = archive.loc[archive['ts_code'].eq(code), ['suspend_date', 'resume_date']].copy()
        archive['suspend_date'] = archive['suspend_date'].map(lake.normalize_iso_date)
        archive['resume_date'] = archive['resume_date'].map(lake.normalize_optional_iso_date).replace('1900-01-01', '')
        for day in days:
            earlier = archive[archive['suspend_date'].le(day)]
            latest = earlier.loc[earlier['suspend_date'].eq(earlier['suspend_date'].max()), 'resume_date']
            # Same-day/inconsistent resumptions cannot establish a complete halt.
            if not latest.empty and (latest.eq('') | latest.gt(day)).all():
                recovered.append(dict(ts_code=code, trade_date=day, suspend_type='S', suspend_timing=''))
    if recovered:
        LOGGER.warning('历史停牌档案补证 %d 行，来源 Tushare suspend', len(recovered))
        fetched['suspend_d'] = lake._normalize_df(
            'suspend_d', pd.concat([events, pd.DataFrame(recovered)], ignore_index=True),
        )
    return recovered


def _validate_daily_coverage(fetched, dates, universe, existing_trades, *, historical_dates=()):
    by_date = {
        table: {day: set(group['ts_code']) for day, group in fetched[table].groupby('trade_date')}
        for table in REQUIRED_DAILY_TABLES
    }
    historical_dates = set(historical_dates)
    daily = _daily_keys(fetched['daily_raw']) | existing_trades
    full_day = _full_day_suspensions(fetched.get('suspend_d', pd.DataFrame()), daily)
    suspended_by_date = {}
    for code, day in full_day:
        suspended_by_date.setdefault(day, set()).add(code)
    delist = universe.get('delist_date', pd.Series('', index=universe.index))
    b_share = universe['ts_code'].str.fullmatch(B_SHARE_CODE)
    beijing = universe['ts_code'].str.endswith('.BJ')
    exceptions = []
    for day in dates:
        historical = day in historical_dates
        mask = universe['list_date'].le(day) & (delist.eq('') | delist.gt(day)) & ~b_share
        if day < BEIJING_EXCHANGE_FIRST_SESSION:
            mask &= ~beijing
        active = set(universe.loc[mask, 'ts_code'])
        if not active:
            raise RuntimeError(f'stock_basic 无法证明 {day} PIT 在市范围')
        suspended = suspended_by_date.get(day, set()) & active
        expected = active - suspended
        traded = by_date['daily_raw'].get(day, set())
        archive_bj = (
            set(universe.loc[mask & beijing, 'ts_code'])
            if historical and BEIJING_EXCHANGE_FIRST_SESSION <= day <= BEIJING_ARCHIVE_GAP_END
            else set()
        )
        for table in REQUIRED_DAILY_TABLES:
            keys = by_date[table].get(day, set())
            # Auxiliary data can exist for a confirmed full-day suspension with no OHLCV.
            optional = suspended if table != 'daily_raw' else set()
            reference = traded if historical else expected
            missing = sorted(reference - keys)
            extra = sorted(keys - reference - optional)
            if missing or extra:
                # Confirmed omission on the first STAR Market session.
                eligible = archive_bj
                if table == 'stk_limit' and day == '2019-07-22':
                    eligible = eligible | {'688033.SH'}
                # PIT-active auxiliary-only keys may have no archived full-day halt.
                # The daily_raw check below still caps the unexplained master gap.
                gap_count = len(missing) + len(extra)
                if (historical and table != 'daily_raw' and active.issuperset(extra)
                        and gap_count <= HISTORICAL_AUX_MAX_GAP * len(traded)
                        and (not missing or (0 < len(keys) < TUSHARE_PAGE_SIZE
                                             and eligible.issuperset(missing)))):
                    gap_ratio = gap_count / len(traded)
                    LOGGER.warning('历史辅表覆盖差异 %s %s %.3f%% 缺 %s 额外键 %s',
                                   table, day, gap_ratio * 100, missing, extra)
                    exceptions.append(dict(table=table, trade_date=day, gap_ratio=gap_ratio,
                                           missing=missing, extra=extra))
                    continue
                raise RuntimeError(f'{table} 全市场键覆盖不符，阻断发布：{day} '
                                   f'缺 {len(missing)} {missing[:10]}，越界 {len(extra)} {extra[:10]}')
        if historical:
            missing = sorted(expected - traded)
            extra = sorted(traded - active)
            gap_ratio = (len(missing) + len(extra)) / max(1, len(expected))
            if not traded or extra or gap_ratio > HISTORICAL_MASTER_MAX_GAP:
                raise RuntimeError(f'daily_raw 全市场键覆盖不符，阻断发布：{day} '
                                   f'历史主档差异 {gap_ratio:.3%}，缺 {missing[:10]}，越界 {extra[:10]}')
            if missing or extra:
                LOGGER.warning('历史主档覆盖差异 %s %.3f%% 缺 %s 越界 %s',
                               day, gap_ratio * 100, missing, extra)
                exceptions.append(dict(trade_date=day, gap_ratio=gap_ratio, missing=missing, extra=extra))
    return exceptions


def run_incremental_update(
    lake_root: Path,
    *,
    trade_dates: list[str],
    fetch_fn: Callable[[str, dict], pd.DataFrame] = tushare_query,
    qmt_reconcile_fn: Callable[[list[str], str, str], pd.DataFrame] | None = qmt_fetch_raw_close,
    reconcile_symbols: list[str] | None = None,
    lookback_dates: int = 5,
    history_start_date: str = '2005-01-01',
    stock_universe: pd.DataFrame | None = None,
    bootstrap_tables: dict[str, pd.DataFrame] | None = None,
    max_workers: int = 1,
    rate_limiter: _RateLimiter | None = None,
    historical_dates: tuple[str, ...] = (),
) -> dict:
    """Run transactional incremental update for core daily tables inside an isolated snapshot."""
    del lookback_dates  # All overlapping incoming keys are checked automatically
    if not trade_dates:
        raise ValueError('trade_dates 不能为空')
    norm_dates = sorted({lake.normalize_iso_date(d) for d in trade_dates})
    summary: dict[str, dict] = {}

    def _call_fetch(api_name: str, params: dict) -> pd.DataFrame:
        if fetch_fn is tushare_query and rate_limiter is not None:
            return tushare_query(api_name, params, sleep_s=0.0, rate_limiter=rate_limiter)
        return fetch_fn(api_name, params)

    def _refetch_full_symbol_history(table: str, symbols: list[str]) -> pd.DataFrame:
        api_map = {'daily_raw': 'daily', 'adj_factor': 'adj_factor'}
        api_name = api_map.get(table)
        if not api_name:
            raise RuntimeError(f'表 {table} 不支持按单股全历史重拉')
        chunks = _chunked_date_ranges(history_start_date, norm_dates[-1], chunk_years=5)
        frames: list[pd.DataFrame] = []
        for sym in symbols:
            sym_frames: list[pd.DataFrame] = []
            for c_start, c_end in chunks:
                sym_frames.extend(_fetch_symbol_range_recursive(_call_fetch, api_name, sym, c_start, c_end))
            if not sym_frames:
                raise RuntimeError(f'全历史重拉 {table} 标的 {sym} 返回空数据，中止事务')
            frames.extend(sym_frames)
        return concat_tushare_frames(frames)

    table_apis = [
        ('daily_raw', 'daily', True),
        ('adj_factor', 'adj_factor', True),
        ('stk_limit', 'stk_limit', True),
        ('suspend_d', 'suspend_d', False),
        ('daily_basic', 'daily_basic', True),
    ]

    fetched_by_table: dict[str, pd.DataFrame] = {}
    use_pool = fetch_fn is tushare_query and max_workers > 1 and len(norm_dates) > 1
    for table, api_name, is_required in table_apis:
        def _fetch_one_day(d_iso: str, _api=api_name, _tbl=table):
            df = _call_fetch(_api, {'trade_date': d_iso.replace('-', '')})
            if df is not None and not df.empty:
                clean = lake._normalize_df(_tbl, df)
                if len(clean) != len(df) or set(clean['trade_date']) != {d_iso}:
                    raise RuntimeError(f'{_tbl} 返回重复键或未请求交易日，阻断发布：{d_iso}')
                return d_iso, clean
            return d_iso, None

        frames = []
        missing_dates = []
        if use_pool:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                day_results = list(pool.map(_fetch_one_day, norm_dates))
        else:
            day_results = [_fetch_one_day(d_iso) for d_iso in norm_dates]
        for d_iso, clean in day_results:
            if clean is not None:
                frames.append(clean)
            elif is_required:
                missing_dates.append(d_iso)
        if is_required and missing_dates:
            raise RuntimeError(
                f'必需表 {table}({api_name}) 在以下开市日返回空数据，阻断发布：{", ".join(missing_dates)}'
            )
        if frames:
            frame = concat_tushare_frames(frames)
            fetched_by_table[table] = _align_historical_codes(table, frame, historical_dates)
    universe = (_fetch_stock_universe(_call_fetch) if stock_universe is None
                else lake._normalize_df('stock_basic', stock_universe))
    fetched_by_table, excluded_rows = _scope_daily_tables(fetched_by_table, universe)

    # Stage ALL writes + QMT reconciliation inside one isolated generational snapshot transaction
    with lake.staged_transaction(lake_root) as tx:
        existing = tx.read_staged_table('daily_raw', start_date=norm_dates[0], end_date=norm_dates[-1])
        existing_trades = _daily_keys(existing)
        restored_suspensions = _restore_archived_suspensions(
            fetched_by_table, historical_dates, universe, existing_trades, _call_fetch,
        )
        coverage_exceptions = _validate_daily_coverage(
            fetched_by_table, norm_dates, universe, existing_trades, historical_dates=historical_dates,
        )
        summary['stock_basic'] = tx.upsert('stock_basic', universe)
        for table, frame in (bootstrap_tables or {}).items():
            if not frame.empty:
                summary[table] = tx.upsert(table, frame)
        summary['suspend_d'] = tx.replace_suspension_dates(norm_dates, fetched_by_table.get('suspend_d', pd.DataFrame()))
        for table, _, _ in table_apis:
            if table == 'suspend_d':
                continue
            res = tx.upsert(
                table,
                fetched_by_table[table],
                full_refetch_fn=_refetch_full_symbol_history if table in ('daily_raw', 'adj_factor') else None,
            )
            summary[table] = res

        reconcile_report = None
        if qmt_reconcile_fn is not None:
            syms = list(reconcile_symbols or ['000001.SZ', '600519.SH', '601318.SH'])
            staged_daily = tx.read_staged_table(
                'daily_raw',
                start_date=norm_dates[0],
                end_date=norm_dates[-1],
                symbols=syms,
            )
            staged_daily_keys = _daily_keys(staged_daily)

            expected_keys = sorted(key for key in _daily_keys(fetched_by_table['daily_raw']) if key[0] in syms)
            if not expected_keys:
                raise RuntimeError(f'跨源对账抽样标的在目标日期全部停牌或为空，无法验证数据一致性：{syms}')

            missing_in_staged = sorted(set(expected_keys) - staged_daily_keys)
            if missing_in_staged:
                raise RuntimeError(
                    f'暂存快照 daily_raw 缺失非全天停牌对账样本，阻断发布：{missing_in_staged[:10]}'
                )

            qmt_sub = qmt_reconcile_fn(syms, norm_dates[0], norm_dates[-1])
            reconcile_report = lake.reconcile_cross_source(
                qmt_sub,
                staged_daily,
                expected_keys=expected_keys,
                min_overlap_rows=len(expected_keys),
                min_coverage_ratio=1.0,
            )
            if not reconcile_report['ok']:
                raise RuntimeError(f'QMT vs Tushare 跨源对账失败，已回滚暂存快照：{reconcile_report}')

        manifest = tx.commit()

    return dict(
        ok=True,
        trade_dates=norm_dates,
        tables=summary,
        reconcile=reconcile_report,
        historical_coverage_exceptions=coverage_exceptions,
        archived_full_day_suspensions=restored_suspensions,
        out_of_scope_rows=excluded_rows,
        snapshot_id=manifest['snapshot_id'],
        manifest_sha256=manifest['manifest_sha256'],
    )


def select_recent_open_trade_dates(
    end_d: date,
    *,
    lookback_open_days: int = 5,
    calendar_window_days: int = 35,
    fetch_fn: Callable[[str, dict], pd.DataFrame] = tushare_query,
) -> list[str]:
    """Select the trailing N open trading days via trade_cal (safe across National Day / Spring Festival)."""
    start_d = end_d - timedelta(days=max(calendar_window_days, lookback_open_days * 4))
    cal = fetch_fn('trade_cal', {
        'exchange': 'SSE',
        'start_date': start_d.strftime('%Y%m%d'),
        'end_date': end_d.strftime('%Y%m%d'),
        'is_open': '1',
    })
    if cal is None or cal.empty or 'cal_date' not in cal.columns:
        raise RuntimeError(
            f'trade_cal 在 {start_d.isoformat()}..{end_d.isoformat()} 返回空交易日历，拒绝静默跳过'
        )
    open_dates = sorted({lake.normalize_iso_date(x) for x in cal['cal_date'].tolist()})
    if not open_dates:
        raise RuntimeError('trade_cal 解析后无有效开市日')
    return open_dates[-max(1, int(lookback_open_days)):]


def _quarter_periods(start_ymd: str, end_ymd: str) -> list[str]:
    """Generate quarterly report periods covering [start_year - 1 Q4 .. end_year Q4] for PIT alignment."""
    s_year = int(start_ymd[:4]) - 1
    e_year = int(end_ymd[:4])
    periods = [f'{s_year}1231']
    for y in range(s_year + 1, e_year + 1):
        for md in ('0331', '0630', '0930', '1231'):
            p = f'{y}{md}'
            if p <= f'{e_year}1231':
                periods.append(p)
    return periods


def _bootstrap_manifest(lake_root: Path) -> dict:
    root = Path(lake_root)
    if not (root / lake.CURRENT_POINTER_NAME).is_file():
        return {}
    verified = lake.verify_manifest(root)
    return verified['manifest'] if verified.get('ok') else {}


def _completed_bootstrap_years(lake_root: Path, *, manifest: dict | None = None) -> set[str]:
    """Return years already committed in an existing valid snapshot's daily_raw partitions."""
    if manifest is None:
        manifest = _bootstrap_manifest(lake_root)
    daily_entry = (manifest.get('tables') or {}).get('daily_raw') or {}
    parts = daily_entry.get('partitions') or {}
    done: set[str] = set()
    for year_key, meta in parts.items():
        if int(meta.get('rows', 0)) > 0:
            done.add(str(year_key))
    for item in daily_entry.get('files') or ():
        year = re.fullmatch(r'year=(\d{4})\.parquet', Path(item.get('rel_path', '')).name)
        if year and int(item.get('rows', 0)) > 0:
            done.add(year[1])
    return done


def run_bootstrap(lake_root, *, start_date, end_date, index_codes, fetch_fn=tushare_query,
                  qmt_reconcile_fn=qmt_fetch_raw_close, resume: bool = False,
                  rate_limit: int = DEFAULT_BOOTSTRAP_RATE_LIMIT,
                  max_workers: int = DEFAULT_BOOTSTRAP_WORKERS):
    is_live_ts = fetch_fn is tushare_query
    limiter = _RateLimiter(rate_limit) if is_live_ts else None
    workers = max(1, int(max_workers)) if is_live_ts else 1

    def _call(api: str, params: dict) -> pd.DataFrame:
        if is_live_ts and limiter is not None:
            return tushare_query(api, params, sleep_s=0.0, rate_limiter=limiter)
        return fetch_fn(api, params)

    year_ranges = _chunked_date_ranges(start_date, end_date, chunk_years=1)
    manifest = _bootstrap_manifest(lake_root) if resume else {}
    completed_years = _completed_bootstrap_years(lake_root, manifest=manifest)
    published_tables = manifest.get('tables', {})
    pending_full_tables = {'industry_pit', 'financial_pit', 'dividend', 'namechange'} - {
        table for table, meta in published_tables.items() if meta.get('total_rows', 0) > 0
    }
    final_year = year_ranges[-1][0][:4] if year_ranges else ''
    final_day = lake.normalize_iso_date(end_date)
    final_day_committed = any(
        item.get('max_date') == final_day and int(item.get('rows', 0)) > 0
        for item in published_tables.get('daily_raw', {}).get('files', ())
    )
    results = []
    universe = None
    t_total = time.perf_counter()
    for start, end in year_ranges:
        year_label = start[:4]
        # An existing final-year partition can stop before the requested end date.
        if year_label in completed_years and (
            year_label != final_year or (final_day_committed and not pending_full_tables)
        ):
            print(f'[bootstrap] {year_label} already committed in snapshot, skipping (resume=True)', flush=True)
            continue
        t_year = time.perf_counter()
        interval = {'start_date': start, 'end_date': end}
        calendars = [_call('trade_cal', {**interval, 'exchange': exchange})
                     for exchange in ('SSE', 'SZSE')]
        if any(calendar.empty for calendar in calendars):
            raise RuntimeError(f'bootstrap 缺少年度交易日历：{start}..{end}')
        calendar = lake._normalize_df('trade_cal', concat_tushare_frames(calendars))
        days = sorted(calendar.loc[calendar['is_open'] == 1, 'cal_date'].unique())
        if not days:
            continue
        if universe is None:
            universe = _fetch_stock_universe(_call)
        annual = {'trade_cal': [calendar]}

        def collect(table, api, params, **columns):
            frame = _call(api, params)
            if frame is not None and not frame.empty:
                annual.setdefault(table, []).append(frame.assign(**columns))

        def collect_batch(table, api, param_list, **columns):
            if not param_list:
                return
            if workers > 1 and len(param_list) > 1:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    frames = list(pool.map(lambda p: _call(api, p), param_list))
            else:
                frames = [_call(api, p) for p in param_list]
            for frame in frames:
                if frame is not None and not frame.empty:
                    annual.setdefault(table, []).append(frame.assign(**columns))

        if 'industry_pit' in pending_full_tables:
            for status in ('Y', 'N'):
                collect('industry_pit', 'index_member_all', {'is_new': status}, src='SW2021')
        if 'namechange' in pending_full_tables:
            collect('namechange', 'namechange', {})
        for code in index_codes:
            collect('index_daily', 'index_daily', {**interval, 'ts_code': code})
            month_params = []
            for month in range(int(start[4:6]), int(end[4:6]) + 1):
                prefix = f'{start[:4]}{month:02d}'
                last_day = monthrange(int(start[:4]), month)[1]
                month_params.append({
                    'index_code': code,
                    'start_date': max(start, prefix + '01'),
                    'end_date': min(end, prefix + str(last_day)),
                })
            collect_batch('index_weight', 'index_weight', month_params)
        day_params = [{'trade_date': day.replace('-', '')} for day in days]
        collect_batch('etf_daily_raw', 'fund_daily', day_params)
        collect_batch('cb_daily_raw', 'cb_daily', day_params)
        if is_live_ts:
            # Fast path for live Tushare 5000+: bulk *_vip financials
            # once across all quarterly periods, and one-shot full-history dividend per symbol.
            if 'financial_pit' in pending_full_tables:
                periods = _quarter_periods(year_ranges[0][0], year_ranges[-1][1])
                for base_api, vip_api in (('income', 'income_vip'),
                                          ('balancesheet', 'balancesheet_vip'),
                                          ('cashflow', 'cashflow_vip')):
                    collect_batch('financial_pit', vip_api, [{'period': p} for p in periods],
                                  statement_type=base_api)
            if 'dividend' in pending_full_tables:
                all_codes = sorted(universe['ts_code'].dropna().unique().tolist())
                collect_batch('dividend', 'dividend', [{'ts_code': c} for c in all_codes])
        elif pending_full_tables & {'financial_pit', 'dividend'}:
            # Match the live path's full-history baseline using the source's symbol APIs.
            for from_date, to_date in year_ranges:
                first_day = lake.normalize_iso_date(from_date)
                last_day = lake.normalize_iso_date(to_date)
                active = universe[universe['list_date'] <= last_day]
                if 'delist_date' in active:
                    active = active[(active['delist_date'] == '') | (active['delist_date'] >= first_day)]
                for code in active['ts_code']:
                    params = {'start_date': from_date, 'end_date': to_date, 'ts_code': code}
                    if 'dividend' in pending_full_tables:
                        collect('dividend', 'dividend', params)
                    if 'financial_pit' in pending_full_tables:
                        for api in ('income', 'balancesheet', 'cashflow'):
                            collect('financial_pit', api, params, statement_type=api)
        tables = {table: concat_tushare_frames(frames) for table, frames in annual.items()}
        today = datetime.now(SHANGHAI_TZ).date()
        recent_open = set()
        if date.fromisoformat(lake.normalize_iso_date(end)) >= today - timedelta(days=35):
            recent_open = set(select_recent_open_trade_dates(today, fetch_fn=_call))
        res = run_incremental_update(
            lake_root, trade_dates=days, fetch_fn=fetch_fn, qmt_reconcile_fn=qmt_reconcile_fn,
            history_start_date=start_date, stock_universe=universe, bootstrap_tables=tables,
            max_workers=workers, rate_limiter=limiter,
            historical_dates=tuple(day for day in days if day not in recent_open),
        )
        results.append(res)
        pending_full_tables.difference_update(res.get('tables', tables))
        print(
            f'[bootstrap] {year_label} committed snapshot={res["snapshot_id"]} '
            f'year_elapsed={time.perf_counter() - t_year:.1f}s '
            f'total_elapsed={time.perf_counter() - t_total:.1f}s',
            flush=True,
        )
    if not results and not completed_years:
        raise RuntimeError('bootstrap 区间内没有可装载的交易日')
    final_snap = results[-1]['snapshot_id'] if results else manifest['snapshot_id']
    return dict(ok=True, years=results, snapshot_id=final_snap)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Deterministic Shared Data Lake updater (0 LLM calls).')
    parser.add_argument('--lake-root', type=Path, default=lake.DEFAULT_LAKE_ROOT)
    parser.add_argument('--mode', choices=('verify', 'incremental', 'bootstrap'), required=True)
    parser.add_argument('--start-date', default='2018-01-01')
    parser.add_argument('--end-date', default=datetime.now(SHANGHAI_TZ).date().isoformat())
    parser.add_argument('--index-codes', nargs='+', default=['000300.SH', '000905.SH', '000852.SH'])
    parser.add_argument('--lookback-days', type=int, default=5, help='Number of trailing OPEN trading days to refresh.')
    parser.add_argument('--no-qmt-reconcile', action='store_true')
    parser.add_argument('--resume', action=argparse.BooleanOptionalAction, default=True,
                        help='Skip already committed years during bootstrap (default: True).')
    parser.add_argument('--rate-limit', type=int, default=DEFAULT_BOOTSTRAP_RATE_LIMIT,
                        help='Max Tushare calls per minute during bootstrap (default: 380).')
    parser.add_argument('--workers', type=int, default=DEFAULT_BOOTSTRAP_WORKERS,
                        help='Concurrent fetch workers during bootstrap (default: 4).')
    args = parser.parse_args(argv)

    if args.mode == 'verify':
        res = lake.verify_manifest(args.lake_root)
        printable = {k: v for k, v in res.items() if k != 'manifest'}
        print(json.dumps(printable, ensure_ascii=False, indent=2))
        return 0 if res['ok'] else 1

    reconcile = None if args.no_qmt_reconcile else qmt_fetch_raw_close
    if args.mode == 'bootstrap':
        res = run_bootstrap(args.lake_root, start_date=args.start_date, end_date=args.end_date,
                            index_codes=args.index_codes, qmt_reconcile_fn=reconcile,
                            resume=args.resume, rate_limit=args.rate_limit, max_workers=args.workers)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    open_dates = select_recent_open_trade_dates(date.fromisoformat(args.end_date),
                                                lookback_open_days=args.lookback_days)
    res = run_incremental_update(
        args.lake_root,
        trade_dates=open_dates,
        qmt_reconcile_fn=reconcile,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

"""Programmatic pre-coding history window gate (2020-01-02 -> latest trading day)
and 4-metric overlap validation for candidate proxy instruments.

No LLM black-box approval: every proxy must pass deterministic statistical
checks on real overlapping market data before Stage 3 coding is allowed.
"""

from __future__ import annotations

from datetime import date
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

MIN_START_DATE = '2020-01-02'
MIN_OVERLAP_DAYS = 250
MIN_CORRELATION = 0.90
BETA_MIN = 0.85
BETA_MAX = 1.15
MAX_TRACKING_ERROR = 0.07
MAX_CAGR_DIFF = 0.025
MAX_MDD_DIFF = 0.04
MAX_DRIFT_IR = 0.60
MIN_DRIFT_EXCESS = 0.01
DEFAULT_CAPITAL = 300_000.0
MAX_LIQUIDITY_PARTICIPATION = 0.10


def _to_frame(rows) -> pd.DataFrame:
    if isinstance(rows, pd.DataFrame):
        df = rows.copy()
    else:
        df = pd.DataFrame(rows)
    if 'date' not in df.columns or 'close' not in df.columns:
        raise ValueError('行情序列必须包含 date 与 close 列')
    df['date'] = pd.to_datetime(df['date']).dt.strftime('%Y-%m-%d')
    df['close'] = pd.to_numeric(df['close'], errors='coerce')
    if 'amount' in df.columns:
        df['amount'] = pd.to_numeric(df['amount'], errors='coerce')
    df = df.dropna(subset=['date', 'close']).drop_duplicates(subset=['date'], keep='last')
    return df.sort_values('date').reset_index(drop=True)


def _cagr_from_returns(returns: np.ndarray) -> float:
    if len(returns) == 0:
        return 0.0
    nav = np.cumprod(1.0 + returns)
    if nav[-1] <= 0:
        return -1.0
    return float(nav[-1] ** (252.0 / len(returns)) - 1.0)


def _mdd_from_returns(returns: np.ndarray) -> float:
    if len(returns) == 0:
        return 0.0
    nav = np.concatenate([[1.0], np.cumprod(1.0 + returns)])
    peak = np.maximum.accumulate(nav)
    dd = 1.0 - nav / np.where(peak > 0, peak, 1.0)
    return float(np.max(dd))


def validate_proxy_series(
    target_rows,
    proxy_rows,
    *,
    target_symbol: str = '',
    proxy_symbol: str = '',
    annual_fee_drag: float = 0.0,
    capital: float = DEFAULT_CAPITAL,
    max_participation: float = MAX_LIQUIDITY_PARTICIPATION,
    min_overlap_days: int = MIN_OVERLAP_DAYS,
    min_corr: float = MIN_CORRELATION,
    beta_min: float = BETA_MIN,
    beta_max: float = BETA_MAX,
    max_te: float = MAX_TRACKING_ERROR,
    max_cagr_diff: float = MAX_CAGR_DIFF,
    max_mdd_diff: float = MAX_MDD_DIFF,
    max_drift_ir: float = MAX_DRIFT_IR,
    min_drift_excess: float = MIN_DRIFT_EXCESS,
    min_start: str = MIN_START_DATE,
) -> dict:
    """Validate whether a proxy instrument accurately replicates a target over their overlap."""
    t_df = _to_frame(target_rows)
    p_df = _to_frame(proxy_rows)
    merged = pd.merge(
        t_df[['date', 'close']].rename(columns={'close': 'target_close'}),
        p_df[['date', 'close']].rename(columns={'close': 'proxy_close'}),
        on='date',
        how='inner',
    ).sort_values('date').reset_index(drop=True)

    overlap_days = int(len(merged))
    overlap_start = str(merged['date'].iloc[0]) if overlap_days else None
    overlap_end = str(merged['date'].iloc[-1]) if overlap_days else None
    reasons: list[str] = []

    if overlap_days < min_overlap_days:
        reasons.append(f'重叠交易日不足：{overlap_days} < {min_overlap_days}')
        return dict(
            status='rejected',
            target_symbol=target_symbol,
            proxy_symbol=proxy_symbol,
            overlap_days=overlap_days,
            overlap_start=overlap_start,
            overlap_end=overlap_end,
            metrics={},
            reasons=reasons,
        )

    r_t = merged['target_close'].pct_change().dropna().to_numpy(dtype=float)
    r_p_raw = merged['proxy_close'].pct_change().dropna().to_numpy(dtype=float)
    daily_drag = float(annual_fee_drag) / 252.0 if annual_fee_drag > 0 else 0.0
    r_p = r_p_raw - daily_drag

    if np.std(r_t) == 0 or np.std(r_p) == 0:
        corr = 0.0
        beta = 0.0
    else:
        corr = float(np.corrcoef(r_t, r_p)[0, 1])
        var_p = float(np.var(r_p, ddof=1))
        beta = float(np.cov(r_t, r_p, ddof=1)[0, 1] / var_p) if var_p > 0 else 0.0

    diff = r_p - r_t
    te = float(np.std(diff, ddof=1) * math.sqrt(252.0))
    annualized_excess_return = float(np.mean(diff) * 252.0) if len(diff) > 0 else 0.0
    if te > 1e-12:
        drift_ir = abs(annualized_excess_return) / te
    else:
        drift_ir = 0.0 if abs(annualized_excess_return) <= 1e-12 else float('inf')

    cagr_t = _cagr_from_returns(r_t)
    cagr_p = _cagr_from_returns(r_p)
    mdd_t = _mdd_from_returns(r_t)
    mdd_p = _mdd_from_returns(r_p)
    cagr_diff = abs(cagr_p - cagr_t)
    mdd_diff = abs(mdd_p - mdd_t)

    if corr < min_corr:
        reasons.append(f'日收益相关系数不达标：{corr:.4f} < {min_corr:.2f}')
    if not (beta_min <= beta <= beta_max):
        reasons.append(f'Beta 超出区间：{beta:.4f} 不在 [{beta_min:.2f}, {beta_max:.2f}]')
    if te > max_te:
        reasons.append(f'年化跟踪误差超限：{te:.4f} > {max_te:.4f}')
    if cagr_diff > max_cagr_diff:
        bias = '代理收益虚高' if cagr_p > cagr_t else '代理收益偏低'
        reasons.append(f'{bias}（重叠期年化差 {cagr_diff:.4f} > {max_cagr_diff:.4f}）')
    if mdd_diff > max_mdd_diff:
        bias = '代理回撤虚低' if mdd_p < mdd_t else '代理回撤偏深'
        reasons.append(f'{bias}（重叠期最大回撤差 {mdd_diff:.4f} > {max_mdd_diff:.4f}）')
    if abs(annualized_excess_return) > min_drift_excess and drift_ir > max_drift_ir:
        direction = '长期单边跑赢标的' if annualized_excess_return > 0 else '长期单边跑输标的'
        ir_str = 'inf' if math.isinf(drift_ir) else f'{drift_ir:.4f}'
        reasons.append(
            f'代理存在系统性单边漂移（{direction}，|IR|={ir_str} > {max_drift_ir:.2f}，'
            f'年化超额 {annualized_excess_return:+.2%}）'
        )

    liquidity_participation = None
    if 'amount' in p_df.columns:
        recent_amt = p_df.loc[p_df['date'] >= min_start, 'amount'].dropna()
        if len(recent_amt) > 0:
            median_amt = float(recent_amt.median())
            if median_amt <= 0:
                reasons.append('代理标的日均成交额为 0，无法满足流动性要求')
            else:
                liquidity_participation = float(capital) / median_amt
                if liquidity_participation > max_participation:
                    reasons.append(
                        f'代理流动性不足：{capital:.0f} 元占中位日成交额 '
                        f'{liquidity_participation:.2%} > {max_participation:.0%}'
                    )

    metrics = dict(
        correlation=round(corr, 6),
        beta=round(beta, 6),
        tracking_error=round(te, 6),
        annualized_excess_return=round(annualized_excess_return, 6),
        drift_ir=None if math.isinf(drift_ir) else round(drift_ir, 6),
        target_cagr=round(cagr_t, 6),
        proxy_cagr=round(cagr_p, 6),
        cagr_diff=round(cagr_diff, 6),
        target_mdd=round(mdd_t, 6),
        proxy_mdd=round(mdd_p, 6),
        mdd_diff=round(mdd_diff, 6),
        annual_fee_drag=float(annual_fee_drag),
        liquidity_participation=round(liquidity_participation, 6) if liquidity_participation is not None else None,
    )
    thresholds = dict(
        min_overlap_days=min_overlap_days,
        min_corr=min_corr,
        beta_min=beta_min,
        beta_max=beta_max,
        max_te=max_te,
        max_cagr_diff=max_cagr_diff,
        max_mdd_diff=max_mdd_diff,
        max_drift_ir=max_drift_ir,
        max_participation=max_participation,
    )
    return dict(
        status='approved' if not reasons else 'rejected',
        target_symbol=target_symbol,
        proxy_symbol=proxy_symbol,
        overlap_days=overlap_days,
        overlap_start=overlap_start,
        overlap_end=overlap_end,
        metrics=metrics,
        thresholds=thresholds,
        reasons=reasons,
    )


def evaluate_window_gate(
    symbol_ranges: dict,
    *,
    latest_trading_day: str,
    min_start: str = MIN_START_DATE,
    proxy_validations: list[dict] | None = None,
) -> dict:
    """Pre-coding hard gate: every required symbol must cover min_start..latest_trading_day."""
    latest = date.fromisoformat(latest_trading_day).isoformat()
    req_start = date.fromisoformat(min_start).isoformat()
    approved_proxies = {
        (item.get('target_symbol'), item.get('proxy_symbol'))
        for item in (proxy_validations or [])
        if item.get('status') == 'approved'
    }

    short_symbols = []
    stale_symbols = []
    unapproved_proxies = []

    for symbol, spec in symbol_ranges.items():
        if isinstance(spec, (tuple, list)):
            start_s, end_s = str(spec[0]), str(spec[1])
            proxy_sym = None
        else:
            start_s, end_s = str(spec['start']), str(spec['end'])
            proxy_sym = spec.get('proxy_symbol')

        if proxy_sym and (symbol, proxy_sym) not in approved_proxies:
            unapproved_proxies.append(f'{symbol}->{proxy_sym}')
        if date.fromisoformat(start_s).isoformat() > req_start:
            short_symbols.append(f'{symbol}(start={start_s})')
        if date.fromisoformat(end_s).isoformat() < latest:
            stale_symbols.append(f'{symbol}(end={end_s}<{latest})')

    reasons = []
    if unapproved_proxies:
        reasons.append('未通过程序化4项验收的代理：' + ', '.join(unapproved_proxies))
    if short_symbols:
        reasons.append(f'历史起点晚于 {req_start}：' + ', '.join(short_symbols))
    if stale_symbols:
        reasons.append(f'未覆盖至最近交易日 {latest}：' + ', '.join(stale_symbols))

    if unapproved_proxies or short_symbols:
        status = 'history_short'
    elif stale_symbols:
        status = 'window_not_latest'
    else:
        status = 'ok'

    return dict(
        status=status,
        allow_coding=(status == 'ok'),
        min_start=req_start,
        latest_trading_day=latest,
        reasons=reasons,
    )


def resolve_target_start_date(
    report_start: str | None = None,
    earliest_available_start: str | None = None,
    *,
    max_start_valve: str = MIN_START_DATE,
) -> dict:
    """Resolve the preferred backtest start date: follow the report as early as data allows,
    using `2020-01-02` strictly as the latest-allowed fallback valve (NOT a forced start date).
    """
    valve = date.fromisoformat(max_start_valve).isoformat()
    rep = date.fromisoformat(report_start).isoformat() if report_start else None
    avail = date.fromisoformat(earliest_available_start).isoformat() if earliest_available_start else None
    if rep and avail:
        preferred = max(rep, avail)
        if preferred > valve:
            return dict(
                ok=False, target_start=None, max_start_valve=valve,
                reason=f'可用数据最早起点 {avail} 晚于底线阀门 {valve}，判定 history_short',
            )
        return dict(
            ok=True, target_start=preferred, max_start_valve=valve,
            reason=f'按研报起点 {rep} 与可用数据最早起点 {avail} 对齐为 {preferred}（早于阀门 {valve} 优先尽量往前拉长）',
        )
    if rep:
        target = min(rep, valve)
        return dict(
            ok=True, target_start=target, max_start_valve=valve,
            reason=f'优先对齐研报起点 {target}（最晚不超过底线阀门 {valve}）',
        )
    if avail:
        if avail > valve:
            return dict(
                ok=False, target_start=None, max_start_valve=valve,
                reason=f'可用数据最早起点 {avail} 晚于底线阀门 {valve}，判定 history_short',
            )
        return dict(
            ok=True, target_start=avail, max_start_valve=valve,
            reason=f'无明确研报起点，优先从可用数据最早起点 {avail} 起跑（早于阀门 {valve}）',
        )
    return dict(
        ok=True, target_start=valve, max_start_valve=valve,
        reason=f'未提供更早研报/数据起点，使用底线阀门 {valve}',
    )


def verify_protocol_window(
    planned_start: str,
    planned_end: str,
    *,
    latest_trading_day: str | None = None,
    min_start: str = MIN_START_DATE,
    report_start: str | None = None,
    earliest_available_start: str | None = None,
    max_truncation_days: int = 35,
    frozen_at: str | None = None,
    cross_day_grace_days: int = 3,
) -> dict:
    """Verify frozen protocol window:
    1) Never later than the `2020-01-02` valve;
    2) Must not artificially truncate to 2020-01-02 when both the report and verified data
       support an earlier start date;
    3) Runs all the way through the latest trading day (with cross-day resume grace when
       a protocol was frozen before a newer trading day closed).
    """
    reasons = []
    cross_day_grace_applied = False
    start_d = date.fromisoformat(planned_start)
    start_iso = start_d.isoformat()
    end_d = date.fromisoformat(planned_end)
    end_iso = end_d.isoformat()
    req_start = date.fromisoformat(min_start).isoformat()
    if start_iso > req_start:
        reasons.append(f'回测起点 {start_iso} 晚于底线阀门 {req_start}（最晚不能晚于2020年首个交易日）')
    if report_start and earliest_available_start:
        target = resolve_target_start_date(report_start, earliest_available_start, max_start_valve=req_start)
        if target['ok'] and target['target_start']:
            target_d = date.fromisoformat(target['target_start'])
            if (start_d - target_d).days > max_truncation_days:
                reasons.append(
                    f'研报与可用数据支持从 {target["target_start"]} 起跑，禁止人为截短到 {start_iso}（2020-01-02 仅作最晚底线阀门，能往前应尽量往前）'
                )
    if latest_trading_day is not None:
        latest_d = date.fromisoformat(latest_trading_day)
        latest_iso = latest_d.isoformat()
        if end_iso < latest_iso:
            grace_ok = False
            if frozen_at:
                frozen_d = date.fromisoformat(str(frozen_at)[:10])
                if frozen_d < latest_d and 0 < (latest_d - end_d).days <= max(0, int(cross_day_grace_days)):
                    grace_ok = True
                    cross_day_grace_applied = True
            if not grace_ok:
                reasons.append(f'回测终点 {end_iso} 早于最近交易日 {latest_iso}，禁止提前截断')
    return dict(
        ok=not reasons,
        planned_start=start_iso,
        planned_end=end_iso,
        cross_day_grace_applied=cross_day_grace_applied,
        reasons=reasons,
    )


def save_validation(path: Path, report: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return path

"""Stage 4.5 Live-Data Parity Re-Verification Gate (post-V1 PASS, pre-Stage 5 Audit).

When a strategy passes V1-R6 (`PASS`) using the shared read-only data lake, this gate
verifies that re-running the exact same frozen strategy on freshly fetched live data
(with QUANT_DATA_LAKE_BYPASS=1) reproduces the V1 PASS outcome within strict tolerances
before allowing the strategy into Stage 5 dual blind audit.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

import shared_data_lake as lake


BOUNDARY_EPS = 1e-12


@dataclass(frozen=True)
class ParityTolerance:
    max_cagr_diff: float = 0.005              # 50 bps annualized (inclusive)
    max_mdd_diff: float = 0.010               # 100 bps max drawdown (inclusive)
    min_nav_corr: float = 0.999               # daily NAV return correlation (inclusive)
    max_final_equity_rel_diff: float = 0.020  # 2.0% terminal equity diff (inclusive)
    max_trade_count_rel_diff: float = 0.010   # 1.0% trade count drift (inclusive)
    min_date_overlap_ratio: float = 0.990     # >=99% trading-day overlap (inclusive)
    require_live_v1_pass: bool = True
    require_live_evidence_clear: bool = True
    require_live_account_checks_pass: bool = True


DEFAULT_TOLERANCE = ParityTolerance()


def _finite_float(val, label: str) -> float:
    if isinstance(val, bool) or val is None:
        raise ValueError(f'无法解析数值指标 {label}: {val!r}')
    try:
        x = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'无法解析数值指标 {label}: {val!r}') from exc
    if not math.isfinite(x):
        raise ValueError(f'指标 {label} 非有限数值: {val!r}')
    return x


def _validate_non_negative_int(val, label: str) -> tuple[int | None, str | None]:
    if isinstance(val, bool) or not isinstance(val, (int, np.integer)):
        return None, f'非法成交笔数类型（必须为非负整数）：{label}={val!r}'
    iv = int(val)
    if iv < 0:
        return None, f'非法成交笔数（不能为负）：{label}={iv}'
    return iv, None


def _prepare_strict_ledger(
    df: pd.DataFrame,
    *,
    label: str,
    date_col: str,
    equity_col: str,
) -> tuple[pd.DataFrame | None, list[str]]:
    errs: list[str] = []
    if not isinstance(df, pd.DataFrame) or df.empty:
        return None, [f'{label}净值账本为空']
    if date_col not in df.columns or equity_col not in df.columns:
        return None, [f'{label}净值账本缺少列 {date_col} 或 {equity_col}']
    sub = df[[date_col, equity_col]].copy()
    if sub[date_col].isna().any():
        errs.append(f'{label}净值账本存在空日期')
        return None, errs
    try:
        sub[date_col] = sub[date_col].map(lake.normalize_iso_date)
    except ValueError as exc:
        errs.append(f'{label}净值账本存在非法日期：{exc}')
        return None, errs

    if sub[date_col].duplicated().any():
        dup_dates = sorted(sub.loc[sub[date_col].duplicated(), date_col].unique().tolist())[:5]
        errs.append(f'{label}净值账本存在重复交易日记录：{dup_dates}')
        return None, errs

    raw_eq = sub[equity_col]
    eq = pd.to_numeric(raw_eq, errors='coerce')
    if eq.isna().any() or not np.isfinite(eq).all() or (eq <= 0).any():
        errs.append(f'{label}净值账本存在 NaN、非数值、无穷大或非正权益')
        return None, errs
    sub[equity_col] = eq.astype('float64')
    sub = sub.sort_values(date_col).reset_index(drop=True)
    return sub, errs


def evaluate_live_parity(
    cache_v1: dict,
    live_v1: dict,
    cache_ledger: pd.DataFrame,
    live_ledger: pd.DataFrame,
    *,
    cache_trade_count: int,
    live_trade_count: int,
    live_account_checks_ok: bool,
    date_col: str = 'date',
    equity_col: str = 'equity',
    expected_start_date: str | None = None,
    expected_end_date: str | None = None,
    tolerance: ParityTolerance = DEFAULT_TOLERANCE,
) -> dict:
    """Compare cached-lake V1 replay against fresh live-data V1 replay (fail-closed)."""
    violations: list[str] = []

    # Strict boolean enforcement for account_checks evidence (rejects missing, string 'false', int, None)
    if type(live_account_checks_ok) is not bool:
        violations.append(f'实时账户核账状态必须为明确布尔值（当前 {live_account_checks_ok!r}）')
        acct_ok_bool = False
    else:
        acct_ok_bool = live_account_checks_ok
        if tolerance.require_live_account_checks_pass and not acct_ok_bool:
            violations.append('实时数据重跑未通过账户核账（account_checks）')

    cache_status = str(cache_v1.get('screening_status') or '')
    live_status = str(live_v1.get('screening_status') or '')
    live_evidence_status = str(live_v1.get('evidence_status') or '')
    if cache_status != 'PASS':
        violations.append(f'缓存版 V1 状态非 PASS（{cache_status}），不应进入 Stage 4.5')
    if tolerance.require_live_v1_pass and live_status != 'PASS':
        violations.append(f'实时数据重跑未通过 V1-R6（screening_status={live_status}）')
    if tolerance.require_live_evidence_clear and live_evidence_status != 'clear':
        violations.append(f'实时数据重跑证据状态非 clear（evidence_status={live_evidence_status or "missing"}）')

    cache_cagr = _finite_float(cache_v1.get('cagr'), 'cache.cagr')
    live_cagr = _finite_float(live_v1.get('cagr'), 'live.cagr')
    cagr_diff = abs(live_cagr - cache_cagr)
    if cagr_diff > tolerance.max_cagr_diff + BOUNDARY_EPS:
        violations.append(f'年化收益偏差超限：|ΔCAGR|={cagr_diff:.4%} > {tolerance.max_cagr_diff:.2%}')

    cache_mdd = _finite_float(cache_v1.get('mdd'), 'cache.mdd')
    live_mdd = _finite_float(live_v1.get('mdd'), 'live.mdd')
    mdd_diff = abs(live_mdd - cache_mdd)
    if mdd_diff > tolerance.max_mdd_diff + BOUNDARY_EPS:
        violations.append(f'最大回撤偏差超限：|ΔMDD|={mdd_diff:.4%} > {tolerance.max_mdd_diff:.2%}')

    c_df, c_errs = _prepare_strict_ledger(cache_ledger, label='缓存版', date_col=date_col, equity_col=equity_col)
    l_df, l_errs = _prepare_strict_ledger(live_ledger, label='实时版', date_col=date_col, equity_col=equity_col)
    violations.extend(c_errs)
    violations.extend(l_errs)

    overlap_ratio = 0.0
    nav_corr = float('nan')
    final_eq_rel_diff = float('nan')

    if c_df is not None and l_df is not None:
        c_start, c_end_date = str(c_df[date_col].iloc[0]), str(c_df[date_col].iloc[-1])
        l_start, l_end_date = str(l_df[date_col].iloc[0]), str(l_df[date_col].iloc[-1])

        if c_start != l_start or c_end_date != l_end_date:
            violations.append(
                f'两份账本覆盖起止日不一致：cache=[{c_start}, {c_end_date}] vs live=[{l_start}, {l_end_date}]'
            )
        if expected_start_date is not None:
            exp_s = lake.normalize_iso_date(expected_start_date)
            if c_start != exp_s or l_start != exp_s:
                violations.append(f'账本起始日偏离冻结起日 {exp_s}：cache={c_start}, live={l_start}')
        if expected_end_date is not None:
            exp_e = lake.normalize_iso_date(expected_end_date)
            if c_end_date != exp_e or l_end_date != exp_e:
                violations.append(f'账本截止日偏离冻结止日 {exp_e}：cache={c_end_date}, live={l_end_date}')

        merged = c_df.merge(l_df, on=date_col, suffixes=('_cache', '_live'), how='inner')
        union_n = max(len(set(c_df[date_col]) | set(l_df[date_col])), 1)
        overlap_ratio = len(merged) / union_n
        if overlap_ratio < tolerance.min_date_overlap_ratio - BOUNDARY_EPS:
            violations.append(
                f'账本交易日重合度不足：{overlap_ratio:.4%} < {tolerance.min_date_overlap_ratio:.2%}'
            )

        if len(merged) < 3:
            violations.append(f'账本共同交易日样本不足（{len(merged)} < 3），无法计算日度收益相关性')
            nav_corr = float('nan')
        else:
            c_ret = merged[f'{equity_col}_cache'].pct_change().iloc[1:]
            l_ret = merged[f'{equity_col}_live'].pct_change().iloc[1:]
            if c_ret.isna().any() or l_ret.isna().any() or not np.isfinite(c_ret).all() or not np.isfinite(l_ret).all():
                violations.append('账本日度收益序列存在 NaN 或无穷大')
                nav_corr = float('nan')
            elif len(c_ret) < 2:
                violations.append('账本有效日度收益样本不足（< 2）')
                nav_corr = float('nan')
            elif c_ret.std() > 0 and l_ret.std() > 0:
                nav_corr = float(c_ret.corr(l_ret))
            else:
                nav_corr = 1.0 if np.allclose(c_ret.to_numpy(), l_ret.to_numpy(), atol=1e-12, rtol=1e-9) else 0.0

            if not math.isfinite(nav_corr) or nav_corr < tolerance.min_nav_corr - BOUNDARY_EPS:
                violations.append(f'日度收益相关性不足：corr={nav_corr:.6f} < {tolerance.min_nav_corr:.4f}')

        # Compare actual terminal equities of each full ledger (never hide unaligned end days)
        c_end_eq = float(c_df[equity_col].iloc[-1])
        l_end_eq = float(l_df[equity_col].iloc[-1])
        final_eq_rel_diff = abs(l_end_eq - c_end_eq) / max(abs(c_end_eq), 1e-12)
        if not math.isfinite(final_eq_rel_diff) or final_eq_rel_diff > tolerance.max_final_equity_rel_diff + BOUNDARY_EPS:
            violations.append(
                f'期末权益相对偏差超限：{final_eq_rel_diff:.4%} > {tolerance.max_final_equity_rel_diff:.2%}'
            )

    c_cnt, c_cnt_err = _validate_non_negative_int(cache_trade_count, 'cache_trade_count')
    l_cnt, l_cnt_err = _validate_non_negative_int(live_trade_count, 'live_trade_count')
    if c_cnt_err:
        violations.append(c_cnt_err)
    if l_cnt_err:
        violations.append(l_cnt_err)

    if c_cnt is None or l_cnt is None:
        trade_rel_diff = float('nan')
    elif c_cnt == 0 and l_cnt == 0:
        trade_rel_diff = 0.0
    else:
        trade_rel_diff = abs(l_cnt - c_cnt) / max(c_cnt, 1)
        if trade_rel_diff > tolerance.max_trade_count_rel_diff + BOUNDARY_EPS:
            violations.append(
                f'成交笔数偏差超限：cache={c_cnt}, live={l_cnt} '
                f'({trade_rel_diff:.4%} > {tolerance.max_trade_count_rel_diff:.2%})'
            )

    passed = not violations
    return dict(
        passed=passed,
        status='PARITY_PASS' if passed else 'DATA_PARITY_MISMATCH',
        metrics=dict(
            cache_cagr=cache_cagr,
            live_cagr=live_cagr,
            cagr_diff=cagr_diff,
            cache_mdd=cache_mdd,
            live_mdd=live_mdd,
            mdd_diff=mdd_diff,
            date_overlap_ratio=overlap_ratio,
            nav_corr=nav_corr if math.isfinite(nav_corr) else None,
            final_equity_rel_diff=final_eq_rel_diff if math.isfinite(final_eq_rel_diff) else None,
            cache_trade_count=c_cnt,
            live_trade_count=l_cnt,
            trade_count_rel_diff=trade_rel_diff if math.isfinite(trade_rel_diff) else None,
            live_v1_status=live_status,
            live_evidence_status=live_evidence_status,
            live_account_checks_ok=acct_ok_bool,
        ),
        tolerance=asdict(tolerance),
        violations=violations,
    )


FORBIDDEN_CACHE_SOURCES = frozenset({
    'shared_data_lake', 'data_lake', 'lake', 'cache', 'local_cache', 'frozen', 'frozen_cache',
})
LIVE_SOURCES = frozenset({'qmt_8002', 'tushare'})


def _check_live_timestamp(value, started, now):
    try:
        timestamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if 'T' not in value or timestamp.utcoffset() != timedelta(0):
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        raise ValueError('Stage 4.5 fetched_at 必须为 UTC ISO-8601 时间戳') from None
    if not started - timedelta(seconds=5) <= timestamp <= now + timedelta(seconds=60):
        raise ValueError('Stage 4.5 fetched_at 超出本轮实时拉取时限')


def validate_live_data_provenance(
    parity_work: Path,
    provenance_path: Path,
    *,
    required_consumed_rel: str,
    run_id: str,
    stage45_start_utc: datetime,
    planned_start: str,
    planned_end: str,
    required_inputs: tuple[str, ...] = (),
) -> dict:
    """Verify that Stage 4.5 actually fetched fresh read-only live data and consumed it."""
    if not provenance_path.is_file():
        raise ValueError(f'Stage 4.5 缺少实时取数溯源回执：{provenance_path.name}（禁止复用冻结缓存行情）')
    try:
        doc = json.loads(provenance_path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f'Stage 4.5 实时取数溯源回执解析失败：{exc}') from exc
    if not isinstance(doc, dict):
        raise ValueError('Stage 4.5 实时取数溯源回执必须为 JSON 对象')

    sources = doc.get('sources')
    if not isinstance(sources, list) or not sources or not all(isinstance(s, str) and s.strip() for s in sources):
        raise ValueError('Stage 4.5 实时取数溯源缺少有效的非空 sources 列表')
    for src in sources:
        if src.strip().lower() in FORBIDDEN_CACHE_SOURCES:
            raise ValueError(f'Stage 4.5 禁止使用缓存/冻结数据源：{src}')
        if src not in LIVE_SOURCES:
            raise ValueError(f'Stage 4.5 实时取数源不在只读白名单：{src}')

    if not run_id or doc.get('run_id') != run_id:
        raise ValueError('Stage 4.5 实时取数溯源 run_id 不匹配')
    fetched_at = doc.get('fetched_at')
    now = datetime.now(timezone.utc)
    _check_live_timestamp(fetched_at, stage45_start_utc, now)

    coverage_by_file = doc.get('coverage_by_file')
    coverage = (coverage_by_file.get(required_consumed_rel) if isinstance(coverage_by_file, dict)
                else doc.get('coverage'))
    if not isinstance(coverage, dict):
        raise ValueError('Stage 4.5 实时取数溯源缺少 coverage 覆盖说明')
    if not coverage.get('start_date') or not coverage.get('end_date'):
        raise ValueError('Stage 4.5 实时取数溯源 coverage 缺少 start_date/end_date')
    start = lake.normalize_iso_date(coverage['start_date'])
    end = lake.normalize_iso_date(coverage['end_date'])
    if not start <= lake.normalize_iso_date(planned_start) <= lake.normalize_iso_date(planned_end) <= end:
        raise ValueError('Stage 4.5 coverage 日期倒置或未覆盖冻结窗口')
    rows = coverage.get('rows')
    if isinstance(rows, bool) or not isinstance(rows, (int, np.integer)) or int(rows) <= 0:
        raise ValueError(f'Stage 4.5 实时取数溯源 coverage.rows 必须为正整数：{rows!r}')
    fetches = doc.get('fetches')
    if not isinstance(fetches, list) or not fetches:
        raise ValueError('Stage 4.5 缺少实时源拉取记录')
    for fetch in fetches:
        if (not isinstance(fetch, dict) or fetch.get('source') not in sources
                or fetch.get('table') not in lake.CORE_TABLES or not fetch.get('endpoint')
                or type(fetch.get('rows')) is not int or fetch['rows'] < 0
                or not re.fullmatch(r'[0-9a-f]{64}', str(fetch.get('sha256')))):
            raise ValueError('Stage 4.5 实时源拉取记录无效')
        _check_live_timestamp(fetch.get('fetched_at'), stage45_start_utc, now)
    if not any(fetch['rows'] > 0 for fetch in fetches):
        raise ValueError('Stage 4.5 实时源拉取记录没有数据')

    input_hashes = doc.get('input_hashes')
    consumed_hashes = doc.get('consumed_hashes')
    if not isinstance(input_hashes, dict) or not input_hashes:
        raise ValueError('Stage 4.5 实时取数溯源缺少 input_hashes')
    if not isinstance(consumed_hashes, dict) or not consumed_hashes:
        raise ValueError('Stage 4.5 实时取数溯源缺少 consumed_hashes')

    work_resolved = parity_work.resolve()

    def _verify_hash_map(mapping: dict, label: str) -> dict[str, str]:
        verified: dict[str, str] = {}
        for rel, expected_sha in mapping.items():
            if not isinstance(rel, str) or not rel.strip() or not isinstance(expected_sha, str) or len(expected_sha) != 64:
                raise ValueError(f'Stage 4.5 {label} 包含非法路径或哈希：{rel!r}')
            norm_rel = Path(rel).as_posix()
            fp = (parity_work / norm_rel).resolve()
            if not fp.is_relative_to(work_resolved) or not fp.is_file():
                raise ValueError(f'Stage 4.5 {label} 声明的文件不存在或越界：{norm_rel}')
            actual_sha = lake.sha256_file(fp)
            if actual_sha != expected_sha:
                raise ValueError(f'Stage 4.5 {label} 文件哈希不匹配：{norm_rel}')
            verified[norm_rel] = actual_sha
        return verified

    ver_inputs = _verify_hash_map(input_hashes, 'input_hashes')
    ver_consumed = _verify_hash_map(consumed_hashes, 'consumed_hashes')

    for rel in (required_consumed_rel, *required_inputs):
        if rel not in ver_inputs or ver_consumed.get(rel) != ver_inputs[rel]:
            raise ValueError(f'Stage 4.5 实时取数溯源未绑定实际拉取和消费的文件：{rel}')
    if any(ver_inputs.get(rel) != sha for rel, sha in ver_consumed.items()):
        raise ValueError('Stage 4.5 存在未绑定实时拉取的消费文件')

    return dict(
        run_id=run_id,
        sources=[s.strip() for s in sources],
        fetched_at=fetched_at.strip(),
        coverage=dict(
            start_date=lake.normalize_iso_date(coverage['start_date']),
            end_date=lake.normalize_iso_date(coverage['end_date']),
            rows=int(rows),
        ),
        input_hashes=ver_inputs,
        consumed_hashes=ver_consumed,
        fetches=fetches,
        provenance_sha256=lake.sha256_file(provenance_path),
    )


def validate_live_parity_receipt(job: Path, state: dict, *, require_r1: bool = True) -> dict:
    """Strict, single shared validator for Stage 4.5 receipt used by both build_audit and Stage 5."""
    job = Path(job)
    job_resolved = job.resolve()
    parity_meta = state.get('live_parity')
    if not isinstance(parity_meta, dict) or not parity_meta:
        raise ValueError('状态缺少 Stage 4.5 实时数据复核元数据（live_parity），禁止进入盲审/Stage 5')
    if parity_meta.get('status') != 'PARITY_PASS' or parity_meta.get('passed') is not True:
        raise ValueError(
            f'Stage 4.5 实时数据复核状态未通过（status={parity_meta.get("status")}），禁止进入盲审/Stage 5'
        )
    rel_path = parity_meta.get('path')
    expected_sha = parity_meta.get('sha256')
    if not isinstance(rel_path, str) or not rel_path.strip() or not isinstance(expected_sha, str) or len(expected_sha) != 64:
        raise ValueError('Stage 4.5 实时数据复核元数据缺少有效的 path 或 sha256，禁止进入盲审/Stage 5')

    parity_path = (job / rel_path).resolve()
    if not parity_path.is_relative_to(job_resolved) or not parity_path.is_file():
        raise ValueError(f'缺少 Stage 4.5 实时数据复核回执文件：{rel_path}，禁止进入盲审/Stage 5')
    if lake.sha256_file(parity_path) != expected_sha:
        raise ValueError('Stage 4.5 实时数据复核回执指纹变动，禁止进入盲审/Stage 5')

    parity_doc = json.loads(parity_path.read_text(encoding='utf-8'))
    if parity_doc.get('status') != 'PARITY_PASS' or parity_doc.get('passed') is not True:
        raise ValueError(
            f'Stage 4.5 实时数据复核报告未通过（status={parity_doc.get("status")}），禁止进入盲审/Stage 5'
        )
    metrics = parity_doc.get('metrics') or {}
    if metrics.get('live_v1_status') != 'PASS' or metrics.get('live_account_checks_ok') is not True:
        raise ValueError('Stage 4.5 实时数据复核报告缺少实时 V1 PASS 或账户核账通过证据')
    if metrics.get('live_evidence_status') != 'clear':
        raise ValueError(
            f'Stage 4.5 实时数据复核证据状态非 clear（{metrics.get("live_evidence_status")!r}），禁止进入盲审/Stage 5'
        )

    bindings = parity_doc.get('bindings')
    if not isinstance(bindings, dict):
        raise ValueError('Stage 4.5 实时数据复核回执缺少 bindings 绑定字段')

    # Verify implementation.json binding
    impl_path = (job / 'implementation.json').resolve()
    if not impl_path.is_relative_to(job_resolved) or not impl_path.is_file():
        raise ValueError('缺少 implementation.json，无法核验 Stage 4.5 实现绑定')
    actual_req_sha = lake.sha256_file(impl_path)
    if bindings.get('request_sha256') != actual_req_sha or parity_meta.get('request_sha256') != actual_req_sha:
        raise ValueError('Stage 4.5 回执与当前 implementation.json 指纹不匹配')

    # Verify cache ledger & V1 bindings
    ledger_meta = state.get('ledger') or {}
    v1_meta = state.get('v1') or {}
    cache_ledger_sha = ledger_meta.get('sha256')
    cache_v1_sha = v1_meta.get('sha256')
    if not cache_ledger_sha or bindings.get('cache_ledger_sha256') != cache_ledger_sha:
        raise ValueError('Stage 4.5 回执与当前缓存版账本指纹不匹配')
    if not cache_v1_sha or bindings.get('cache_v1_sha256') != cache_v1_sha:
        raise ValueError('Stage 4.5 回执与当前缓存版 V1 结果指纹不匹配')

    # Verify live ledger & live V1 bindings
    live_ledger_sha = bindings.get('live_ledger_sha256')
    live_v1_sha = bindings.get('live_v1_sha256')
    if not live_ledger_sha or live_ledger_sha != parity_meta.get('live_ledger_sha256'):
        raise ValueError('Stage 4.5 回执缺少或失配实时账本指纹（live_ledger_sha256）')
    if not live_v1_sha or live_v1_sha != parity_meta.get('live_v1_sha256'):
        raise ValueError('Stage 4.5 回执缺少或失配实时 V1 指纹（live_v1_sha256）')

    # Verify live data provenance binding
    prov = bindings.get('live_data_provenance')
    if (not isinstance(prov, dict)
            or not prov.get('sources')
            or not prov.get('input_hashes')
            or not prov.get('consumed_hashes')):
        raise ValueError('Stage 4.5 回执缺少实时取数溯源绑定（live_data_provenance）')

    def verify_file(relative, expected):
        if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
            raise ValueError(f'Stage 4.5 实体文件路径无效：{relative!r}')
        file = job_resolved / relative
        if file.resolve() != file or not file.is_relative_to(job_resolved) or not file.is_file():
            raise ValueError(f'Stage 4.5 实体文件缺失或越界：{relative}')
        if lake.sha256_file(file) != expected:
            raise ValueError(f'Stage 4.5 实体文件指纹失配：{relative}')
        return file

    verify_file(ledger_meta.get('path'), cache_ledger_sha)
    if v1_meta.get('path') != 'v1_result.json':
        raise ValueError('Stage 4.5 缓存 V1 路径无效')
    cache_score = verify_file('v1_result.json', cache_v1_sha)
    verify_file('live_parity/workspace/ledger.csv', live_ledger_sha)
    live_score = verify_file('live_parity/v1_result.json', live_v1_sha)
    verify_file('live_parity/workspace/live_data_provenance.json', prov.get('provenance_sha256'))
    for score in (cache_score, live_score):
        result = json.loads(score.read_text(encoding='utf-8-sig'))
        if (result.get('screening_status'), result.get('evidence_status')) != ('PASS', 'clear'):
            raise ValueError(f'Stage 4.5 V1 实体结果缺少 PASS/clear：{score}')
    if require_r1 or 'r1' in state:
        if (state.get('r1') or {}).get('score_sha256') != cache_v1_sha:
            raise ValueError('Stage 5 r1.score_sha256 与当前 V1 指纹不符')

    return parity_doc


def save_parity_report(path: Path, report: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return path

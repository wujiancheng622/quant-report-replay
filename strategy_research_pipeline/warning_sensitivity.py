"""Stage 4B worst-case sensitivity gate for non-fatal edge warnings.

Instead of relying on an arbitrary warning-count threshold across heterogeneous
strategies, this module evaluates the worst-case NAV impact and maximum affected
single-position weight from `non_fatal_edge_warnings.json`.
"""

from __future__ import annotations

import json
from pathlib import Path


DEFAULT_MAX_SINGLE_POSITION_WEIGHT = 0.20  # 20% single-position red-flag threshold
DEFAULT_MAX_WORST_CASE_NAV_IMPACT = 0.05   # 500 bps (5.0%) cumulative worst-case NAV impact


def _to_float(value, default=0.0) -> float:
    try:
        num = float(value)
        return num if num == num else default
    except (TypeError, ValueError):
        return default


def _extract_warnings(payload) -> list[dict]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ('warnings', 'items', 'events', 'records'):
            if isinstance(payload.get(key), list):
                return [item for item in payload[key] if isinstance(item, dict)]
    return []


def evaluate_warnings(
    payload,
    *,
    max_single_position_weight: float = DEFAULT_MAX_SINGLE_POSITION_WEIGHT,
    max_worst_case_nav_impact: float = DEFAULT_MAX_WORST_CASE_NAV_IMPACT,
) -> dict:
    """Compute worst-case NAV impact and single-position weight red-flag status."""
    warnings = _extract_warnings(payload)
    max_weight = 0.0
    worst_nav_impact = 0.0
    flagged_symbols = []

    for item in warnings:
        weight = abs(_to_float(
            item.get('position_weight', item.get('weight', item.get('portfolio_weight', 0.0))),
            0.0,
        ))
        nav_impact = abs(_to_float(
            item.get('worst_case_nav_impact', item.get('estimated_nav_impact', item.get('nav_impact', 0.0))),
            0.0,
        ))
        # Conservative fallback: if a warning provides position weight and price shock/gap
        # without explicit nav_impact, bound worst-case impact by weight * shock (default 10% limit move).
        if nav_impact == 0.0 and weight > 0.0:
            shock = abs(_to_float(item.get('price_shock', item.get('max_move', 0.10)), 0.10))
            nav_impact = weight * shock

        if weight > max_weight:
            max_weight = weight
        worst_nav_impact += nav_impact
        if weight > max_single_position_weight:
            flagged_symbols.append(dict(
                symbol=str(item.get('symbol') or 'unknown'),
                date=str(item.get('date') or ''),
                position_weight=round(weight, 6),
                kind=str(item.get('kind') or item.get('type') or 'edge_warning'),
            ))

    reasons = []
    if max_weight > max_single_position_weight:
        reasons.append(
            f'单票异常持仓权重 {max_weight:.2%} 超过红线 {max_single_position_weight:.2%}'
        )
    if worst_nav_impact > max_worst_case_nav_impact:
        reasons.append(
            f'边缘告警最坏情况累计净值影响 {worst_nav_impact:.2%} 超过红线 {max_worst_case_nav_impact:.2%}'
        )

    return dict(
        status='red_flag' if reasons else 'pass',
        warning_count=len(warnings),
        max_single_position_weight=round(max_weight, 6),
        worst_case_nav_impact=round(worst_nav_impact, 6),
        thresholds=dict(
            max_single_position_weight=max_single_position_weight,
            max_worst_case_nav_impact=max_worst_case_nav_impact,
        ),
        flagged_positions=flagged_symbols,
        reasons=reasons,
    )


def evaluate_file(
    path: Path,
    *,
    max_single_position_weight: float = DEFAULT_MAX_SINGLE_POSITION_WEIGHT,
    max_worst_case_nav_impact: float = DEFAULT_MAX_WORST_CASE_NAV_IMPACT,
) -> dict:
    if not path.is_file():
        return evaluate_warnings(
            [],
            max_single_position_weight=max_single_position_weight,
            max_worst_case_nav_impact=max_worst_case_nav_impact,
        )
    payload = json.loads(path.read_text(encoding='utf-8'))
    return evaluate_warnings(
        payload,
        max_single_position_weight=max_single_position_weight,
        max_worst_case_nav_impact=max_worst_case_nav_impact,
    )

"""Programmatic deterministic data-source router: qmt_8002 -> tushare_5000 -> ftshare_free.

Enforces source priority and QMT quality/coverage gates in Python code so LLMs
never improvise source selection or silently fall back on HTTP 422 caller errors.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.error import HTTPError

SOURCE_ORDER: tuple[str, ...] = ("qmt_8002", "tushare_5000", "ftshare_free")
NEVER_FALLBACK_HTTP_STATUSES: frozenset[int] = frozenset({422})
DEFAULT_PROFILE_PATH = Path(__file__).with_name("data_source_capability_profile.json")


class NonFallbackClientError(ValueError):
    """Raised when a caller error (e.g. HTTP 422) must fail loud without fallback."""

    def __init__(self, message: str, *, status_code: int = 422, source: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.source = source


def raise_if_nonfallback_http(exc: HTTPError, source: str) -> None:
    if exc.code in NEVER_FALLBACK_HTTP_STATUSES:
        raise NonFallbackClientError(
            f"{source} rejected request with HTTP {exc.code}",
            status_code=exc.code,
            source=source,
        ) from exc


def normalize_fields(fields) -> tuple[str, ...]:
    if isinstance(fields, str):
        fields = fields.split(",")
    return tuple(dict.fromkeys(str(field).strip() for field in (fields or ()) if str(field).strip()))


def load_profile(profile: Mapping[str, Any] | Path | None = None) -> dict[str, Any]:
    if isinstance(profile, Mapping):
        return dict(profile)
    path = Path(profile) if profile is not None else DEFAULT_PROFILE_PATH
    return json.loads(path.read_text(encoding="utf-8"))


def resolve_domain_name(profile: Mapping[str, Any], domain_or_alias: str) -> tuple[str | None, dict[str, Any]]:
    domains = profile.get("domains") or {}
    if domain_or_alias in domains:
        return domain_or_alias, dict(domains[domain_or_alias])
    for canonical, spec in domains.items():
        if domain_or_alias in (spec.get("aliases") or ()):
            return canonical, dict(spec)
    return None, {"status": "unknown"}


def _extract_sources_from_spec(spec: Mapping[str, Any]) -> list[str]:
    found: list[str] = []
    texts = [str(spec.get("primary") or "")] + [str(item) for item in (spec.get("backup") or ())]
    for source in SOURCE_ORDER:
        if any(source in text for text in texts):
            found.append(source)
    return found


def _beijing_today_yyyymmdd() -> str:
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d")


def evaluate_qmt_quality_gate(
    canonical_domain: str,
    query_context: Mapping[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """Return (eligible_for_qmt, skip_reason_if_ineligible)."""
    ctx = dict(query_context or {})
    fields = {f.lower() for f in normalize_fields(ctx.get("fields"))}
    start_date = str(ctx.get("start_date") or "").replace("-", "").strip()
    end_date = str(ctx.get("end_date") or "").replace("-", "").strip()
    today = str(ctx.get("today") or _beijing_today_yyyymmdd()).replace("-", "").strip()
    historical = ctx.get("historical")

    if canonical_domain == "cn_trading_calendar":
        if end_date and len(end_date) == 8 and end_date > today:
            return False, "qmt_no_future_calendar"
        if "pretrade_date" in fields:
            return False, "qmt_no_pretrade_date"
        if str(ctx.get("is_open")).lower() not in ("1", "1.0", "true"):
            return False, "qmt_open_dates_only"
        return True, None

    if canonical_domain == "cn_index_daily_and_constituent_weights":
        if (ctx.get("table") == "index_weight" or ctx.get("index_code")
                or fields & {"index_code", "con_code", "weight"}):
            return False, "qmt_historical_index_weight_sample_empty"

    if canonical_domain == "a_share_universe_with_delisted":
        return False, "qmt_survivorship_bias_no_delisted_universe"

    if canonical_domain == "a_share_daily_market_cap_turnover_valuation":
        # QMT /turnover_rate only covers total-share turnover and has 0.0 values before 2013-04-01.
        turnover_only = bool(fields) and fields <= {"turnover_rate", "total_share_turnover_rate"}
        if not turnover_only:
            return False, "qmt_lacks_valuation_market_cap_and_float_turnover"
        if not start_date or start_date < "20130401":
            return False, "qmt_turnover_pre_20130401_zero_quality_boundary"
        return True, None

    if canonical_domain in ("a_share_industry_sw2021_history", "a_share_industry_citic_history"):
        if historical is False and canonical_domain == "a_share_industry_sw2021_history":
            return True, None
        return False, "qmt_current_industry_snapshot_only"

    if canonical_domain == "a_share_suspension_and_price_limits":
        if historical is False:
            return True, None
        return False, "qmt_current_price_limit_snapshot_only"

    if canonical_domain == "cn_convertible_bond_daily_and_terms":
        return False, "qmt_cb_daily_coverage_empty"

    if canonical_domain == "a_share_margin_moneyflow_toplist_holders":
        holder_fields = {"top10_holders", "holders_top10", "holders_count", "holder_name", "hold_num", "hold_ratio"}
        if fields and fields <= holder_fields:
            return True, None
        return False, "qmt_only_covers_holders_not_margin_moneyflow_toplist"

    if canonical_domain == "cn_etf_and_fund_daily_nav_adj":
        nav_fields = {"unit_nav", "adj_nav", "accum_nav", "fund_nav"}
        if fields and (fields & nav_fields):
            return False, "qmt_no_fund_nav_history"
        return True, None

    return True, None


def build_routing_plan(
    domain_or_alias: str,
    *,
    query_context: Mapping[str, Any] | None = None,
    profile: Mapping[str, Any] | Path | None = None,
) -> dict[str, Any]:
    """Compute a deterministic source-routing plan strictly ordered qmt_8002 -> tushare_5000 -> ftshare_free."""
    loaded = load_profile(profile)
    canonical, spec = resolve_domain_name(loaded, domain_or_alias)
    context = dict(query_context or {})
    if domain_or_alias == "index_weight":
        context["table"] = "index_weight"
    status = str(spec.get("status") or "unknown")
    if canonical is None or status not in ("supported", "partial_coverage", "partial_quota_limited"):
        return {
            "requested": domain_or_alias,
            "resolved_domain": canonical,
            "status": status,
            "ordered_sources": [],
            "skipped_sources": [],
            "never_fallback_http_statuses": sorted(NEVER_FALLBACK_HTTP_STATUSES),
            "enforced_order": list(SOURCE_ORDER),
        }

    available = _extract_sources_from_spec(spec)
    ordered: list[str] = []
    skipped: list[dict[str, str]] = []

    for source in SOURCE_ORDER:
        if source not in available:
            skipped.append({"source": source, "reason": "domain_not_covered_by_source"})
            continue
        if source == "qmt_8002":
            ok, reason = evaluate_qmt_quality_gate(canonical, context)
            if not ok:
                skipped.append({"source": "qmt_8002", "reason": reason or "qmt_quality_boundary"})
                continue
        ordered.append(source)

    return {
        "requested": domain_or_alias,
        "resolved_domain": canonical,
        "status": status,
        "ordered_sources": ordered,
        "skipped_sources": skipped,
        "never_fallback_http_statuses": sorted(NEVER_FALLBACK_HTTP_STATUSES),
        "enforced_order": list(SOURCE_ORDER),
    }


def plan_for_domains(
    profile: Mapping[str, Any],
    fields: list[str] | tuple[str, ...],
    *,
    query_contexts: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    contexts = query_contexts or {}
    return {
        field: build_routing_plan(field, query_context=contexts.get(field), profile=profile)
        for field in fields
    }


def _is_empty_result(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, (list, tuple, dict, set, str)) and len(value) == 0:
        return True
    if hasattr(value, "empty"):
        try:
            return bool(value.empty)
        except Exception:
            return False
    return False


def execute_with_fallback(
    domain_or_alias: str,
    handlers: Mapping[str, Callable[[], Any]],
    *,
    query_context: Mapping[str, Any] | None = None,
    profile: Mapping[str, Any] | Path | None = None,
    validator: Callable[[Any], bool] | None = None,
) -> dict[str, Any]:
    """Execute fetch handlers strictly in deterministic qmt_8002 -> tushare_5000 -> ftshare_free order.

    HTTP 422 / NonFallbackClientError fails immediately without falling back.
    """
    plan = build_routing_plan(domain_or_alias, query_context=query_context, profile=profile)
    attempts: list[dict[str, Any]] = []
    for source in plan["ordered_sources"]:
        fn = handlers.get(source)
        if fn is None:
            attempts.append({"source": source, "status": "skipped", "reason": "no_handler_registered"})
            continue
        try:
            data = fn()
        except NonFallbackClientError:
            raise
        except HTTPError as exc:
            raise_if_nonfallback_http(exc, source)
            attempts.append({"source": source, "status": "error", "http_status": exc.code, "error": type(exc).__name__})
            continue
        except (OSError, TimeoutError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            attempts.append({"source": source, "status": "error", "error": f"{type(exc).__name__}: {exc}"})
            continue

        if _is_empty_result(data):
            attempts.append({"source": source, "status": "empty"})
            continue
        if validator is not None and not validator(data):
            attempts.append({"source": source, "status": "quality_rejected"})
            continue

        attempts.append({"source": source, "status": "ok"})
        return {
            "status": "ok",
            "selected_source": source,
            "fallback_triggered": len(attempts) > 1 or bool(plan["skipped_sources"]),
            "plan": plan,
            "attempts": attempts,
            "data": data,
        }

    return {
        "status": "unavailable",
        "selected_source": None,
        "fallback_triggered": True,
        "plan": plan,
        "attempts": attempts,
        "data": None,
    }

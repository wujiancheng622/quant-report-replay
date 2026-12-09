from io import BytesIO
from urllib.error import HTTPError

import pytest

import data_source_router as router


def test_qmt_first_for_supported_domains_and_aliases():
    plan = router.build_routing_plan("a_share_daily_ohlcv")
    assert plan["resolved_domain"] == "a_share_daily_ohlcv_and_adj"
    assert plan["ordered_sources"] == ["qmt_8002", "tushare_5000", "ftshare_free"]
    assert plan["never_fallback_http_statuses"] == [422]

    idx_plan = router.build_routing_plan("cn_index_daily_and_constituent_weights")
    assert idx_plan["ordered_sources"] == ["qmt_8002", "tushare_5000", "ftshare_free"]

    opt_plan = router.build_routing_plan("options_bsm")
    assert opt_plan["resolved_domain"] == "cn_options_chain_detail_and_bsm"
    assert opt_plan["ordered_sources"] == ["qmt_8002"]


def test_qmt_quality_gates_route_to_tushare_deterministically():
    # Valuation / market cap / pre-2013-04-01 turnover skips QMT -> Tushare
    val_plan = router.build_routing_plan(
        "a_share_daily_market_cap_turnover_valuation",
        query_context={"fields": ["total_mv", "pe_ttm"]},
    )
    assert val_plan["ordered_sources"] == ["tushare_5000"]
    assert any(s["source"] == "qmt_8002" for s in val_plan["skipped_sources"])

    pre2013_turn = router.build_routing_plan(
        "a_share_daily_market_cap_turnover_valuation",
        query_context={"fields": ["turnover_rate"], "start_date": "20120101"},
    )
    assert pre2013_turn["ordered_sources"] == ["tushare_5000"]

    post2013_turn = router.build_routing_plan(
        "a_share_daily_market_cap_turnover_valuation",
        query_context={"fields": ["turnover_rate"], "start_date": "20150101"},
    )
    assert post2013_turn["ordered_sources"] == ["qmt_8002", "tushare_5000"]

    # Future trading calendar skips QMT -> Tushare -> FtShare
    fut_cal = router.build_routing_plan(
        "cn_trading_calendar",
        query_context={"end_date": "20261231", "today": "20261209"},
    )
    assert fut_cal["ordered_sources"] == ["tushare_5000", "ftshare_free"]

    # Top10 holders uses QMT first; margin/moneyflow skips QMT -> Tushare
    top10 = router.build_routing_plan(
        "a_share_margin_moneyflow_toplist_holders",
        query_context={"fields": ["holders_top10"]},
    )
    assert top10["ordered_sources"] == ["qmt_8002", "tushare_5000"]
    margin = router.build_routing_plan(
        "a_share_margin_moneyflow_toplist_holders",
        query_context={"fields": ["rzye"]},
    )
    assert margin["ordered_sources"] == ["tushare_5000"]

    # Convertible bonds skip QMT -> Tushare -> FtShare
    cb = router.build_routing_plan("cn_convertible_bond_daily_and_terms")
    assert cb["ordered_sources"] == ["tushare_5000", "ftshare_free"]


def test_execute_with_fallback_order_and_quality_rejection():
    calls = []

    def qmt():
        calls.append("qmt_8002")
        return []  # empty triggers fallback

    def tushare():
        calls.append("tushare_5000")
        return {"rows": [{"close": 0.0}]}  # rejected by validator

    def ftshare():
        calls.append("ftshare_free")
        return {"rows": [{"close": 12.34}]}

    res = router.execute_with_fallback(
        "a_share_daily_ohlcv_and_adj",
        {"qmt_8002": qmt, "tushare_5000": tushare, "ftshare_free": ftshare},
        validator=lambda payload: payload["rows"][0]["close"] > 0,
    )
    assert calls == ["qmt_8002", "tushare_5000", "ftshare_free"]
    assert res["status"] == "ok"
    assert res["selected_source"] == "ftshare_free"
    assert res["fallback_triggered"] is True


def test_execute_with_fallback_never_swallows_http_422():
    calls = []

    def qmt_422():
        calls.append("qmt_8002")
        raise HTTPError("http://127.0.0.1:8002/api/v1/options/bsm", 422, "Unprocessable", {}, BytesIO(b"{}"))

    def tushare():
        calls.append("tushare_5000")
        return {"ok": True}

    with pytest.raises(router.NonFallbackClientError) as exc_info:
        router.execute_with_fallback(
            "a_share_daily_ohlcv_and_adj",
            {"qmt_8002": qmt_422, "tushare_5000": tushare},
        )
    assert exc_info.value.status_code == 422
    assert calls == ["qmt_8002"]


def test_unknown_and_unsupported_domains_have_empty_plan():
    assert router.build_routing_plan("patent_data")["ordered_sources"] == []
    assert router.build_routing_plan("a_share_call_auction_history")["ordered_sources"] == []

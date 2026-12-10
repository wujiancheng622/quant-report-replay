# 数据源能力画像

## 大模型 10 秒速查总表

**QMT 8002 → Tushare 5000 → FtShare Free** 按字段排序。默认实时取数，只有已收盘且严格不可变的大体量原始历史可用冷缓存。前复权、公司行动、财报、行业与主档优先实时核验。

> **程序化强约束（`strategy_research_pipeline/data_source_router.py`）**：三源优先级与 QMT 质量/覆盖边界已固化为确定性 Python 路由代码，并接入 `web_pulse_v42_smooth.py` 的 `capability()` 准入输出（`routing_plans`），禁止大模型临时拍脑袋选源。HTTP `422` 参数错误严禁静默降级。

Stage 4.5 与快照读取都按完整主键升序输出，`fields` 接受列表或逗号分隔字符串。日历缺省返回完整日历，显式指定 `is_open=1` 时缺省输出开市日期；需要上一交易日时在 `fields` 中指定 `pretrade_date`。财报按 `symbols` 或报告期 `period` 读取。缺省合并 `income`、`balancesheet`、`cashflow`，并以 `pit_date` 筛选。显式指定 `statement_type=fina_indicator` 时按标的独立查询指标。

数据湖 manifest 的逐表 `update_scope` 来自更新入口。六张日更表为 `stock_basic`、`daily_raw`、`adj_factor`、`stk_limit`、`suspend_d`、`daily_basic`。九张扩展表为 `trade_cal`、`namechange`、`etf_daily_raw`、`cb_daily_raw`、`index_daily`、`index_weight`、`financial_pit`、`dividend`、`industry_pit`，由 bootstrap 装载。各文件的 `min_date`、`max_date` 记录该表实际装载范围，快照的 `updated_at` 记录快照发布时间。

历史 A 股覆盖核验先按所属市场与交易日期确定范围。北交所上市前的新三板行情、B 股限价和退市后的辅助占位数据按明确规则剔除。历史 `suspend_d` 缺档时，只有旧版 `suspend` 记录覆盖完整交易日，且 `daily_raw`、`daily_basic` 与已有快照均无该键，才补证全天停牌。可交易键四表互缺会阻断发布。历史主档小缺口上限为当日预期键的 0.5%，逐日记录差异。近期五个开市日沿用零容忍主档核验。

| 标准数据域 | 状态 | 主接口 | 备接口 | 关键字段 | 使用边界 |
| --- | --- | --- | --- | --- | --- |
| 沪深交易日历 `cn_trading_calendar` | supported | `qmt_8002:trading_calendar/trading_dates` | `tushare_5000:trade_cal`、`ftshare_free:交易日历` | `calendar`、`exchange`、`cal_date`、`is_open`、`pretrade_date` | QMT 只返回历史开市日。完整自然日日历、休市日、`pretrade_date` 和未来日历直读 Tushare。 |
| A 股历史股票池及退市 `a_share_universe_with_delisted` | supported | `tushare_5000:stock_basic(L/D/P)+namechange` | — | `ts_code`、`list_status`、`list_date`、`delist_date`、`start_date`、`end_date`、`ann_date` | L/D/P 分取。600687.SH 退市主档可查，600849.SH 样本为空；QMT 只提供当前板块成员。 |
| A 股日线与复权 `a_share_daily_ohlcv_and_adj` | supported | `qmt_8002:market_data/market_data_batch` | `tushare_5000:daily+adj_factor`、`ftshare_free:股票K线+股票复权因子` | `time`、`open`、`high`、`low`、`close`、`volume`、`amount`、`preClose`、`suspendFlag`、`adj_factor` | QMT 读取到 600849.SH 的 2008 日线，instrument 404。Tushare 退市行情按标的查，前复权会回算。 |
| 市值、换手与估值 `a_share_daily_market_cap_turnover_valuation` | supported | `tushare_5000:daily_basic+daily` | — | `trade_date`、`total_mv`、`circ_mv`、`turnover_rate`、`pe_ttm`、`pb`、`amount` | 市值单位万元，换手率为百分比；成交额取 daily.amount（千元）。 |
| 停复牌与涨跌停 `a_share_suspension_and_price_limits` | supported | `tushare_5000:suspend_d+stk_limit` | `qmt_8002:market_data/instrument（限当前快照）` | `trade_date`、`suspend_type`、`up_limit`、`down_limit`、`pre_close` | 历史全市场以 Tushare 为主；QMT instrument 限价为当前终端快照。 |
| 分红、送转与除权 `a_share_corporate_actions_dividends` | supported | `qmt_8002:dividends` | `tushare_5000:dividend+adj_factor` | `columns`、`rows`、`index`、`ann_date`、`imp_ann_date`、`ex_date`、`record_date`、`pay_date`、`cash_div_tax` | QMT 为除权送转因子；方案公告、实施和资金到账日期分别处理。 |
| 财报 PIT `a_share_pit_financial_statements` | supported | `qmt_8002:financial_query (8 tables)` | `tushare_5000:income+balancesheet+cashflow+fina_indicator；横截面可用 *_vip` | `period`、`announce`、`version`、`n_versions`、`first_announce`、`ann_date`、`f_ann_date`、`end_date`、`update_flag`、`profit_dedt`、`roe_waa` | QMT 显式传 versions=all；as_of 按报告期和公告日过滤。三大表 DAT 在 2026-11-17 更新；缺标的或最新期核对 Tushare 和公告。 |
| 申万行业历史 `a_share_industry_sw2021_history` | supported | `tushare_5000:index_classify(SW2021)+index_member_all+sw_daily` | — | `l1_code`、`l2_code`、`l3_code`、`ts_code`、`in_date`、`out_date`、`is_new` | 按 in_date/out_date 生效区间；历史需查 is_new=N 并核验覆盖；公告日另证。 |
| 中信行业历史 `a_share_industry_citic_history` | supported | `tushare_5000:ci_index_member+ci_daily` | — | `l1_code`、`l2_code`、`l3_code`、`ts_code`、`in_date`、`out_date`、`is_new` | 按 in_date/out_date 生效区间；历史需查 is_new=N 并核验覆盖；公告日另证。 |
| 指数行情与权重 `cn_index_daily_and_constituent_weights` | supported | `qmt_8002:market_data(日线) + tushare_5000:index_weight` | `tushare_5000:index_daily`、`ftshare_free:指数K线` | `time`、`open`、`close`、`index_code`、`con_code`、`trade_date`、`weight` | QMT `history/index_weight` 样本 HTTP 200、零行。历史月度权重直读 Tushare，以 `index_code` 查询并按发布日期使用。 |
| 期权链、详情与 BSM `cn_options_chain_detail_and_bsm` | supported | `qmt_8002:options/chain+options/detail+options/bsm` | — | `contracts`、`code`、`undl_code`、`iv`、`mode`、`value` | QMT v5 实测通过；按月查期权链不支持 `is_his=true`（422），BSM 为年有效利率折现 `(1+r)^(-days/365)`。 |
| 期货主力与历史合约 `cn_futures_main_and_history_contracts` | supported | `qmt_8002:futures/main+history/contracts` | — | `code`、`main_contract`、`market`、`contracts` | QMT v5 提供主力合约映射与历史过期合约列表。 |
| IPO、历史 ST 与历史板块成分 `a_share_ipo_and_st_history` | supported | `qmt_8002:ipo+history/st+history/sector_stocks+sectors/tree+quote/extended` | `tushare_5000:new_share+namechange` | `code`、`st_history`、`sector`、`stocks`、`open_date`、`float_caps`、`total_share` | QMT v5 已将 `quote/extended` 中 `open_date<=0` 与非股基股本占位零转 `null`。 |
| ETF 与公募基金 `cn_etf_and_fund_daily_nav_adj` | supported | `qmt_8002:market_data(ETF日线) + tushare_5000:fund_nav/fund_adj` | `tushare_5000:etf_basic+fund_daily`、`ftshare_free:ETFK线` | `open`、`close`、`ts_code`、`ann_date`、`nav_date`、`unit_nav`、`adj_nav`、`adj_factor` | 行情、单位净值和累计净值分别取数；净值 PIT 用 ann_date。 |
| 可转债日线与条款 `cn_convertible_bond_daily_and_terms` | supported | `tushare_5000:cb_daily+cb_basic+cb_call+cb_rate+cb_share` | `ftshare_free:可转债历史K线（用途见既有验收）` | `open`、`close`、`ts_code`、`bond_short_name`、`conv_start_date`、`conv_price`、`call_type` | QMT 该日期窗五只转债均空。Stage 4.5 直读 Tushare `cb_daily`，单页 2000 行，成交额单位万元。 |
| 1/5 分钟与五档 `a_share_intraday_1m_5m_and_live_tick` | partial_coverage | `qmt_8002:market_data+tick` | `tushare_5000:stk_mins (1min)` | `time`、`open`、`high`、`low`、`close`、`volume`、`lastPrice`、`askPrice`、`bidPrice`、`askVol`、`bidVol` | QMT 1m 和最新五档有结构；原生 5m 在样本窗口为空。Tushare 1min 非空、5min 返回 40203。 |
| 北向、两融、资金流和股东 `a_share_margin_moneyflow_toplist_holders` | supported | `tushare_5000:margin+margin_detail+moneyflow+moneyflow_hsgt+hk_hold+top_list+top_inst+top10_holders` | — | `trade_date`、`ts_code`、`rzye`、`net_mf_amount`、`north_money`、`ann_date`、`holder_name` | 2026-11 北向单股样本为空；历史与披露口径分段核验。 |
| 宏观利率 `cn_macro_rates` | supported | `tushare_5000:shibor+shibor_lpr` | `ftshare_free:LPR/SHIBOR` | `date`、`on`、`1w`、`lpr1y`、`lpr5y` | 利率按发布日期使用。yc_cb 返回 40203。 |
| 宏观经济与社融 `cn_macro_activity` | supported | `tushare_5000:cn_gdp+cn_cpi+cn_ppi+cn_pmi+cn_m+sf_month` | `ftshare_free:中国GDP/CPI/PPI/PMI` | `month`、`quarter`、`m2` | 统计期对应的发布日期和修订版本要另取。sf_month 实测成功，cn_sf 返回 40101。 |
| 历史集合竞价 `a_share_call_auction_history` | unsupported | — | — | — | stk_auction、stk_auction_o、stk_auction_c 均返回 40203。 |
| 转股价变更历史 `cb_conversion_price_change_history` | unsupported | — | — | — | cb_price_chg 返回 40203。 |
| 国债收益率曲线 `cn_gov_bond_yield_curve_yc_cb` | unsupported | — | — | — | yc_cb 返回 40203。 |
| 全市场一致预期 `sellside_consensus_analyst_estimates_bulk` | partial_quota_limited | `tushare_5000:report_rc+broker_recommend` | — | `report_date`、`quarter`、`org_name`、`eps` | 小样本非空；全市场批量权限与历史覆盖尚未验收。 |
| 公告与全文库 `news_announcements_pdf_nlp_corpus` | unsupported | — | — | — | Tushare anns_d 40203；FtShare 公告列表 200、定期报告列表 403。 |
| 历史 Level 2 `level2_orderbook_tick_history` | unsupported | — | — | — | 当前五档快照可读；历史逐笔委托/成交未接入。 |
| 1 分钟与五档 `a_share_intraday_1m_and_live_tick` | supported | `qmt_8002:market_data+tick` | `tushare_5000:stk_mins (1min)` | `time`、`open`、`high`、`low`、`close`、`volume`、`lastPrice`、`askPrice`、`bidPrice`、`askVol`、`bidVol` | QMT 1m、最新五档，Tushare 1min；按标的、日期和快照时效验收。 |
| 专利数据 `patent_data` | unknown，硬拦 | — | — | — | 当前画像未接入专利数据。 |

Stage 1 精确匹配 JSON 中已支持数据域的白名单别名，命中时记录 `resolved_from` 与 `resolved_domain`。

## 本次核验统计

| 来源 | 实测条目 | 结果 |
| --- | ---: | --- |
| `qmt_8002` | 32 | ok_with_data=31 / ok_empty=1（历史权重样本） |
| `tushare_5000` | 110 | denied_40203=7 / error=2 / ok_empty=1 / ok_with_data=100 |
| `ftshare_free` | 168 | blocked_403=1 / known_issue=13 / limited=135 / ok=19 |

实测 UTC 截至 `2026-12-08T15:33:11.980597+00:00`。带响应哈希的本机回执在 `D:\CodexTasks\web-pulse-v42-shadow\_data_profile_audit_receipt.json`。

QMT 共 13 个应用只读路由，加 OpenAPI 自描述。财务查询另逐表验证 8 张表。历史下载会触发本地数据准备，验证请求仅触及缺参校验并返回 422。

Tushare 状态按查询条目计数，股票 L/D/P 和未来日历分别保留。官方上限与账户样本结果分别记录。FtShare 评级额外考虑既有用途验收，HTTP 200 可以是空结果或待验收质量。

样本 0 行与接口权限拒绝含义不同。字段清单使用业务行实际列或响应路径上的键。空名单、拒绝与缺样本均保留实际证据。

## qmt_8002 接口规格

### openapi

`GET /openapi.json` · **ok_with_data** · HTTP 200 · 样本 14 行
- 入参 —。样本 `{}`。
- 出参 `components`、`info`、`openapi`、`paths`。
- 分页与上限 `{"mode":"no_page_parameter","max_rows":null}`。
- 时点与边界 HTTP 合同自描述。14 条应用路由中历史下载会触发本地准备；缺参验证已返回 422。

### health

`GET /health` · **ok_with_data** · HTTP 200 · 样本 1 行
- 入参 —。样本 `{}`。
- 出参 `status`、`backend`、`role`、`connected`、`last_ping_at`、`stale_seconds`、`client_bridge_version`、`client_bridge_source_commit`、`client_manifest_id`、`client_redis_version`、`server_bridge_version`、`server_bridge_source_commit`、`server_manifest_id`、`server_package_dir`、`server_rpc_revision`、`client_sdk_version`、`server_sdk_version`、`client_pipe_transport_version`、`server_pipe_transport_version`、`pipe_transport_version_match`、`client_version_label`、`server_version_label`、`bridge_version_match`、`write_ready`、`write_block_reason`、`broker_account_status`。
- 分页与上限 `{"mode":"no_page_parameter","max_rows":null}`。
- 时点与边界 状态是周期更新的心跳快照；同时看 connected、stale_seconds、write_ready。

### market_data

`GET /api/v1/market_data` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `stock_code` string 必填（{"pattern":"([0-9]{6}\\.(SH&#124;SZ&#124;BJ)&#124;[0-9]{5}\\.HK)"}）；`count` integer 可选（{"default":-1,"accepted":"-1 或 1–5000；-1 必须传起止日"}）；`start_time` string 可选（{"format":"YYYYMMDD 或 YYYYMMDDhhmmss"}）；`end_time` string 可选（{"format":"YYYYMMDD 或 YYYYMMDDhhmmss"}）；`download` boolean 可选（{"default":false,"read_only_value":false}）；`period` string 可选（{"default":"1d","enum":["1m","5m","15m","30m","60m","1d","2d","1w"],"disabled":["1mon"]}）；`dividend_type` string 可选（{"default":"front","enum":["none","front","back","front_ratio","back_ratio"]}）；`fill_data` boolean 可选（{"default":true}）；`subscribe` boolean/null 可选（{"read_only_value":false}）。样本 `{"stock_code":"000001.SZ","count":-1,"download":false,"subscribe":false,"fill_data":false,"dividend_type":"none","start_time":"20261123","end_time":"20261127"}`。
- 出参 `time`、`open`、`high`、`low`、`close`、`volume`、`amount`、`preClose`、`suspendFlag`、`settle`、`open_interest`。
- 响应路径 `$` `stock_code`、`dividend_type`、`fill_data`、`bars`。
- 分页与上限 `{"max_symbols":20,"max_count":5000,"native_unbounded_symbols":4,"native_daily_weekly_days":3660,"native_other_days":7,"logical_max_requests":128,"logical_max_rows":100000,"evidence":"20/21 只、count 5000/5001 实测；原生和逻辑窗口预算来自本地 BarReadLimits。"}`。
- 时点与边界 time 为原生 K 线毫秒时间标签；只使用已完成 bar。回测固定 download=false、subscribe=false、fill_data=false，前复权可能随公司行动回算。 实测 HK 00700.HK 5 行；退市样本 600849.SH 的 2008 日线 4 行，但 instrument 404。 5m/15m/30m/60m/2d 窗口为空，1m/1w 非空，1mon 422；4 个补充转债样本为空。

### market_data_batch

`POST /api/v1/market_data/batch` · **ok_with_data** · HTTP 200 · 样本 10 行
- 入参 `stock_list` array 必填（{"maxItems":20}）；`field_list` array/null 可选；`period` string 可选（{"default":"1d","enum":["1m","5m","15m","30m","60m","1d","2d","1w"],"disabled":["1mon"]}）；`start_time` string 可选（{"default":"","format":"YYYYMMDD 或 YYYYMMDDhhmmss"}）；`end_time` string 可选（{"default":"","format":"YYYYMMDD 或 YYYYMMDDhhmmss"}）；`count` integer 可选（{"default":-1,"accepted":"-1 或 1–5000；-1 必须传起止日"}）；`dividend_type` string 可选（{"default":"front","enum":["none","front","back","front_ratio","back_ratio"]}）；`fill_data` boolean 可选（{"default":true}）；`download` boolean 可选（{"default":false,"read_only_value":false}）；`subscribe` boolean/null 可选（{"read_only_value":false}）。样本 `{"stock_list":["000001.SZ","510300.SH"],"count":-1,"download":false,"subscribe":false,"fill_data":false,"dividend_type":"none","start_time":"20261123","end_time":"20261127"}`。
- 出参 `time`、`open`、`high`、`low`、`close`、`volume`、`amount`。
- 响应路径 `$` `<stock_code>`。
- 分页与上限 `{"max_symbols":20,"max_count":5000,"native_unbounded_symbols":4,"native_daily_weekly_days":3660,"native_other_days":7,"logical_max_requests":128,"logical_max_rows":100000,"evidence":"20/21 只、count 5000/5001 实测；原生和逻辑窗口预算来自本地 BarReadLimits。"}`。
- 时点与边界 逐证券覆盖核验；默认批量字段少于单标的。20 只首次超时，重试成功；21 只返回 422。 实测 HK 00700.HK 5 行；退市样本 600849.SH 的 2008 日线 4 行，但 instrument 404。 5m/15m/30m/60m/2d 窗口为空，1m/1w 非空，1mon 422；4 个补充转债样本为空。

### tick

`GET /api/v1/tick` · **ok_with_data** · HTTP 200 · 样本 1 行
- 入参 `stock_code` string 必填（{"pattern":"([0-9]{6}\\.(SH&#124;SZ&#124;BJ)&#124;[0-9]{5}\\.HK)"}）。样本 `{"stock_code":"000001.SZ"}`。
- 出参 `time`、`timetag`、`lastPrice`、`open`、`high`、`low`、`lastClose`、`amount`、`volume`、`pvolume`、`stockStatus`、`openInt`、`settlementPrice`、`lastSettlementPrice`、`askPrice`、`bidPrice`、`askVol`、`bidVol`。
- 分页与上限 `{"mode":"no_page_parameter","max_rows":null}`。
- 时点与边界 最新五档快照，time/timetag 用于检查时效，无法提供历史逐笔。

### sectors

`GET /api/v1/sectors` · **ok_with_data** · HTTP 200 · 样本 33 行
- 入参 —。样本 `{}`。
- 出参 `sectors`。
- 响应路径 `$.sectors[]` `<string>`。
- 分页与上限 `{"mode":"no_page_parameter","max_rows":null}`。
- 时点与边界 终端当前板块列表。

### sector_stocks

`GET /api/v1/sector_stocks` · **ok_with_data** · HTTP 200 · 样本 5225 行
- 入参 `sector_name` string 必填。样本 `{"sector_name":"沪深A股"}`。
- 出参 `sector`、`stocks`。
- 响应路径 `$.stocks[]` `<string>`。
- 分页与上限 `{"mode":"no_page_parameter","max_rows":null}`。
- 时点与边界 当前板块成分；单用作历史股票池会引入幸存者偏差。

### instrument

`GET /api/v1/instrument` · **ok_with_data** · HTTP 200 · 样本 1 行
- 入参 `stock_code` string 必填（{"pattern":"([0-9]{6}\\.(SH&#124;SZ&#124;BJ)&#124;[0-9]{5}\\.HK)"}）。样本 `{"stock_code":"000001.SZ"}`。
- 出参 `ExchangeID`、`InstrumentID`、`InstrumentName`、`ProductID`、`ProductName`、`ExchangeCode`、`RzrkCode`、`UniCode`、`CreateDate`、`OpenDate`、`ExpireDate`、`TradingDay`、`PreClose`、`SettlementPrice`、`UpStopPrice`、`DownStopPrice`、`FloatVolumn`、`TotalVolumn`、`FloatVolume`、`TotalVolume`、`LongMarginRatio`、`ShortMarginRatio`、`PriceTick`、`VolumeMultiple`、`MainContract`、`LastVolume`、`InstrumentStatus`、`IsTrading`、`IsRecent`、`HSGTFlag`。
- 分页与上限 `{"mode":"no_page_parameter","max_rows":null}`。
- 时点与边界 PreClose/UpStopPrice/DownStopPrice 属当前快照；历史每日限价用 Tushare stk_limit。

### trading_calendar

`GET /api/v1/trading_calendar` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `market` string 可选（{"default":"SH","enum":["SH","SZ"]}）；`start_time` string 可选（{"default":"","format":"YYYYMMDD"}）；`end_time` string 可选（{"default":"","format":"YYYYMMDD"}）。样本 `{"market":"SH","start_time":"20261123","end_time":"20261127"}`。
- 出参 `calendar`。
- 响应路径 `$.calendar[]` `<string>`。
- 分页与上限 `{"mode":"no_page_parameter","max_rows":null}`。
- 时点与边界 仅返回开市日。SH/SZ 所测未来日期窗口均为空；缺失日期不应标为休市。
- 样本日期 `["20261123","20261127"]`。

### trading_dates

`GET /api/v1/trading_dates` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `market` string 必填（{"enum":["SH","SZ"]}）；`start_time` string 必填（{"format":"YYYYMMDD"}）；`end_time` string 必填（{"format":"YYYYMMDD"}）。样本 `{"market":"SH","start_time":"20261123","end_time":"20261127"}`。
- 出参 `calendar`、`source`、`historical_only`。
- 响应路径 `$.calendar[]` `<string>`。
- 分页与上限 `{"mode":"no_page_parameter","max_rows":null}`。
- 时点与边界 仅历史会话；SH 1990 起请求首行 20030224、末行 20261208。HK 日历不开放。
- 样本日期 `["20261123","20261127"]`。

### dividends

`GET /api/v1/dividends` · **ok_with_data** · HTTP 200 · 样本 30 行
- 入参 `stock_code` string 必填（{"pattern":"([0-9]{6}\\.(SH&#124;SZ&#124;BJ)&#124;[0-9]{5}\\.HK)"}）。样本 `{"stock_code":"000001.SZ"}`。
- 出参 `time`、`interest`、`stockBonus`、`stockGift`、`allotNum`、`allotPrice`、`gugai`、`dr`。
- 响应路径 `$` `columns`、`rows`、`index`、`count`。
- 分页与上限 `{"mode":"no_page_parameter","max_rows":null}`。
- 时点与边界 当前能查到的除权送转因子；历史公告可见性另查 Tushare dividend。
- 样本日期 `["19910502","20260924"]`。

### financial/tables

`GET /api/v1/financial/tables` · **ok_with_data** · HTTP 200 · 样本 8 行
- 入参 —。样本 `{}`。
- 出参 `source`、`byte_order`、`coverage`、`units`、`columns`、`field_status`、`tables`。
- 响应路径 `$.tables.<table>` `label`、`file`、`kind`、`note`、`fields`；`$.tables.<table>.fields[]` `name`、`label`、`status`、`alias`、`note`、`evidence`。
- 分页与上限 `{"mode":"no_page_parameter","max_rows":null}`。
- 时点与边界 字段目录，verified/order/constant/no_data 含义见响应。constant/no_data 不作有效财务观测。

### financial/status

`GET /api/v1/financial/status` · **ok_with_data** · HTTP 200 · 样本 8 行
- 入参 —。样本 `{}`。
- 出参 `root_configured`、`newest_file_mtime`、`possibly_downloading`、`tables`、`checked_at`。
- 响应路径 `$.tables.<table>` `files`、`newest_file_mtime`、`oldest_file_mtime`。
- 分页与上限 `{"mode":"no_page_parameter","max_rows":null}`。
- 时点与边界 mtime 表示本地文件更新时间。三张财务表各 5230 文件，2026-11-17 更新；报告期和公告覆盖需另查。

### financial_query

`POST /api/v1/financial/query` · **ok_with_data** · HTTP 200 · 样本 213 行
- 入参 `codes` array/string 必填（{"accepted":"证券代码、代码数组或 all"}）；`tables` array/string 必填（{"allowed":["ASHAREBALANCESHEET","ASHAREINCOME","ASHARECASHFLOW","PERSHAREINDEX","CAPITALSTRUCTURE","SHAREHOLDER","TOP10HOLDER","TOP10FLOWHOLDER","all"]}）；`fields` array/null 可选；`start_period` string 可选（{"default":"","format":"YYYYMMDD"}）；`end_period` string 可选（{"default":"","format":"YYYYMMDD"}）；`as_of` string 可选（{"default":"","format":"YYYYMMDD"}）；`versions` string 可选（{"default":"latest","enum":["all","latest"],"pit_value":"all"}）。样本 `{"tables":["ASHAREBALANCESHEET","ASHAREINCOME","ASHARECASHFLOW","PERSHAREINDEX","CAPITALSTRUCTURE","SHAREHOLDER","TOP10HOLDER","TOP10FLOWHOLDER"],"codes":["000001.SZ"],"start_period":"20230101","end_period":"20241231","versions":"all"}`。
- 出参 `source`、`as_of`、`versions`、`warnings`、`tables`。
- 响应路径 `$.tables.<table>` `columns`、`rows`、`files`；`$.tables.<table>.files.<symbol>` `mtime`、`records`、`latest_announce`。
- 分页与上限 `{"max_cells":5000000,"source":"本地网关源码；可按证券、报告期或字段切批。"}`。
- 时点与边界 显式 versions=all 保留 DAT 内公告版本；as_of 同时按 period 与 announce 截断（含当日），盘中可见性需公告时分秒。latest 会折叠报告期版本。 各表 columns 见 qmt_financial_tables；按列顺序解码 rows。现金流 as_of=20251231 为 10 行，as_of=20261208 为 11 行；退市样本 600687.SH 财务 DAT 缺文件。

## QMT 八张财务表

### ASHAREBALANCESHEET

`POST /api/v1/financial/query` · **ok_with_data** · HTTP 200 · 样本 8 行
- 入参 `codes` array/string 必填（{"accepted":"证券代码、代码数组或 all"}）；`tables` array/string 必填（{"allowed":["ASHAREBALANCESHEET","ASHAREINCOME","ASHARECASHFLOW","PERSHAREINDEX","CAPITALSTRUCTURE","SHAREHOLDER","TOP10HOLDER","TOP10FLOWHOLDER","all"]}）；`fields` array/null 可选；`start_period` string 可选（{"default":"","format":"YYYYMMDD"}）；`end_period` string 可选（{"default":"","format":"YYYYMMDD"}）；`as_of` string 可选（{"default":"","format":"YYYYMMDD"}）；`versions` string 可选（{"default":"latest","enum":["all","latest"],"pit_value":"all"}）。样本 `{"tables":["ASHAREBALANCESHEET"],"codes":["000001.SZ"],"start_period":"20230101","end_period":"20241231","versions":"all"}`。
- 出参 `code`、`period`、`announce`、`version`、`n_versions`、`first_announce`、`fixed_capital_clearance`、`should_pay_money`、`settlement_payment`、`receivable_premium`、`accounts_receivable_reinsurance`、`reinsurance_contract_reserve`、`dividends_payable`、`apportioned_cost`、`current_assets_one_year`、`long_term_receivables`、`productive_biological_assets`、`public_welfare_biological_assets`、`oil_and_gas_assets`、`development_expenditure`、`other_non_mobile_assets`、`handling_fee_and_commission`、`advance_cost`、`insurance_contract_reserve`、`broker_buying_and_selling_securities`、`acting_underwriting_securities`、`deferred_income`、`provisions_not`、`cust_bank_dep`、`less_tsy_stk`、`cash_equivalents`、`loans_to_oth_banks`、`tradable_fin_assets`、`derivative_fin_assets`、`bill_receivable`、`account_receivable`、`advance_payment`、`int_rcv`、`other_receivable`、`red_monetary_cap_for_sale`、`agency_bus_assets`、`inventories`、`other_current_assets`、`total_current_assets`、`loans_and_adv_granted`、`fin_assets_avail_for_sale`、`held_to_mty_invest`、`long_term_eqy_invest`、`invest_real_estate`、`fix_assets`、`constru_in_process`、`construction_materials`、`long_term_liabilities`、`intang_assets`、`goodwill`、`long_deferred_expense`、`deferred_tax_assets`、`total_non_current_assets`、`tot_assets`、`shortterm_loan`、`borrow_central_bank`、`loans_oth_banks`、`tradable_fin_liab`、`derivative_fin_liab`、`notes_payable`、`accounts_payable`、`advance_peceipts`、`fund_sales_fin_assets_rp`、`empl_ben_payable`、`taxes_surcharges_payable`、`int_payable`、`dividend_payable`、`other_payable`、`non_current_liability_in_one_year`、`other_current_liability`、`total_current_liability`、`long_term_loans`、`bonds_payable`、`longterm_account_payable`、`grants_received`、`deferred_tax_liab`、`other_non_current_liabilities`、`non_current_liabilities`、`tot_liab`、`cap_stk`、`cap_rsrv`、`specific_reserves`、`surplus_rsrv`、`prov_nom_risks`、`undistributed_profit`、`cnvd_diff_foreign_curr_stat`、`tot_shrhldr_eqy_excl_min_int`、`minority_int`、`total_equity`、`tot_liab_shrhldr_eqy`。
- 分页与上限 `{"max_cells":5000000,"source":"本地网关源码；可按证券、报告期或字段切批。"}`。
- 时点与边界 显式 versions=all 保留 DAT 内公告版本；as_of 同时按 period 与 announce 截断（含当日），盘中可见性需公告时分秒。latest 会折叠报告期版本。 以 columns 的顺序解码 rows。
- 样本日期 `{"period":[20230331,20241231],"announce":[20230425,20250315],"first_announce":[20230425,20250315]}`。

### ASHAREINCOME

`POST /api/v1/financial/query` · **ok_with_data** · HTTP 200 · 样本 8 行
- 入参 `codes` array/string 必填（{"accepted":"证券代码、代码数组或 all"}）；`tables` array/string 必填（{"allowed":["ASHAREBALANCESHEET","ASHAREINCOME","ASHARECASHFLOW","PERSHAREINDEX","CAPITALSTRUCTURE","SHAREHOLDER","TOP10HOLDER","TOP10FLOWHOLDER","all"]}）；`fields` array/null 可选；`start_period` string 可选（{"default":"","format":"YYYYMMDD"}）；`end_period` string 可选（{"default":"","format":"YYYYMMDD"}）；`as_of` string 可选（{"default":"","format":"YYYYMMDD"}）；`versions` string 可选（{"default":"latest","enum":["all","latest"],"pit_value":"all"}）。样本 `{"tables":["ASHAREINCOME"],"codes":["000001.SZ"],"start_period":"20230101","end_period":"20241231","versions":"all"}`。
- 出参 `code`、`period`、`announce`、`version`、`n_versions`、`first_announce`、`revenue_inc`、`earned_premium`、`total_operating_cost`、`research_expenses`、`surrender_value`、`net_payments`、`net_withdrawal_ins_con_res`、`policy_dividend_expenses`、`reinsurance_cost`、`change_income_fair_value`、`net_profit_excl_merged_int_inc`、`int_inc`、`handling_chrg_comm_inc`、`less_handling_chrg_comm_exp`、`other_bus_cost`、`plus_net_gain_fx_trans`、`il_net_loss_disp_noncur_asset`、`inc_tax`、`net_profit_excl_min_int_inc`、`less_int_exp`、`other_bus_inc`、`revenue`、`total_expense`、`less_taxes_surcharges_ops`、`sale_expense`、`less_gerl_admin_exp`、`financial_expense`、`less_impair_loss_assets`、`plus_net_invest_inc`、`incl_inc_invest_assoc_jv_entp`、`oper_profit`、`plus_non_oper_rev`、`less_non_oper_exp`、`tot_profit`、`net_profit_incl_min_int_inc`、`net_profit_incl_min_int_inc_after`、`minority_int_inc`、`s_fa_eps_basic`、`s_fa_eps_diluted`、`total_income`、`total_income_minority`、`other_compreh_inc`。
- 分页与上限 `{"max_cells":5000000,"source":"本地网关源码；可按证券、报告期或字段切批。"}`。
- 时点与边界 显式 versions=all 保留 DAT 内公告版本；as_of 同时按 period 与 announce 截断（含当日），盘中可见性需公告时分秒。latest 会折叠报告期版本。 以 columns 的顺序解码 rows。
- 样本日期 `{"period":[20230331,20241231],"announce":[20230425,20250315],"first_announce":[20230425,20250315]}`。

### ASHARECASHFLOW

`POST /api/v1/financial/query` · **ok_with_data** · HTTP 200 · 样本 11 行
- 入参 `codes` array/string 必填（{"accepted":"证券代码、代码数组或 all"}）；`tables` array/string 必填（{"allowed":["ASHAREBALANCESHEET","ASHAREINCOME","ASHARECASHFLOW","PERSHAREINDEX","CAPITALSTRUCTURE","SHAREHOLDER","TOP10HOLDER","TOP10FLOWHOLDER","all"]}）；`fields` array/null 可选；`start_period` string 可选（{"default":"","format":"YYYYMMDD"}）；`end_period` string 可选（{"default":"","format":"YYYYMMDD"}）；`as_of` string 可选（{"default":"","format":"YYYYMMDD"}）；`versions` string 可选（{"default":"latest","enum":["all","latest"],"pit_value":"all"}）。样本 `{"tables":["ASHARECASHFLOW"],"codes":["000001.SZ"],"start_period":"20230101","end_period":"20241231","versions":"all"}`。
- 出参 `code`、`period`、`announce`、`version`、`n_versions`、`first_announce`、`cash_received_ori_ins_contract_pre`、`net_cash_received_rei_ope`、`net_increase_insured_funds`、`net_increase_in_disposal`、`cash_for_interest`、`net_increase_in_repurchase_funds`、`cash_for_payment_original_insurance`、`cash_payment_policy_dividends`、`disposal_other_business_units`、`cash_paid_for_investments`、`net_increase_in_pledged_loans`、`cash_paid_by_subsidiaries`、`cass_received_sub_abs`、`cass_received_sub_investments`、`goods_sale_and_service_render_cash`、`net_incr_dep_cob`、`net_incr_loans_central_bank`、`net_incr_fund_borr_ofi`、`tax_levy_refund`、`other_cash_recp_ral_oper_act`、`stot_cash_inflows_oper_act`、`goods_and_services_cash_paid`、`net_incr_clients_loan_adv`、`net_incr_dep_cbob`、`handling_chrg_paid`、`cash_pay_beh_empl`、`pay_all_typ_tax`、`other_cash_pay_ral_oper_act`、`stot_cash_outflows_oper_act`、`net_cash_flows_oper_act`、`cash_recp_disp_withdrwl_invest`、`cash_recp_return_invest`、`net_cash_recp_disp_fiolta`、`other_cash_recp_ral_inv_act`、`stot_cash_inflows_inv_act`、`cash_pay_acq_const_fiolta`、`stot_cash_outflows_inv_act`、`net_cash_flows_inv_act`、`cash_recp_cap_contrib`、`cash_recp_borrow`、`proc_issue_bonds`、`other_cash_recp_ral_fnc_act`、`stot_cash_inflows_fnc_act`、`cash_prepay_amt_borr`、`cash_pay_dist_dpcp_int_exp`、`other_cash_pay_ral_fnc_act`、`stot_cash_outflows_fnc_act`、`net_cash_flows_fnc_act`、`eff_fx_flu_cash`、`net_incr_cash_cash_equ`、`cash_cash_equ_beg_period`、`cash_cash_equ_end_period`。
- 分页与上限 `{"max_cells":5000000,"source":"本地网关源码；可按证券、报告期或字段切批。"}`。
- 时点与边界 显式 versions=all 保留 DAT 内公告版本；as_of 同时按 period 与 announce 截断（含当日），盘中可见性需公告时分秒。latest 会折叠报告期版本。 以 columns 的顺序解码 rows。
- 样本日期 `{"period":[20230331,20241231],"announce":[20230425,20260321],"first_announce":[20230425,20250315]}`。

### PERSHAREINDEX

`POST /api/v1/financial/query` · **ok_with_data** · HTTP 200 · 样本 8 行
- 入参 `codes` array/string 必填（{"accepted":"证券代码、代码数组或 all"}）；`tables` array/string 必填（{"allowed":["ASHAREBALANCESHEET","ASHAREINCOME","ASHARECASHFLOW","PERSHAREINDEX","CAPITALSTRUCTURE","SHAREHOLDER","TOP10HOLDER","TOP10FLOWHOLDER","all"]}）；`fields` array/null 可选；`start_period` string 可选（{"default":"","format":"YYYYMMDD"}）；`end_period` string 可选（{"default":"","format":"YYYYMMDD"}）；`as_of` string 可选（{"default":"","format":"YYYYMMDD"}）；`versions` string 可选（{"default":"latest","enum":["all","latest"],"pit_value":"all"}）。样本 `{"tables":["PERSHAREINDEX"],"codes":["000001.SZ"],"start_period":"20230101","end_period":"20241231","versions":"all"}`。
- 出参 `code`、`period`、`announce`、`version`、`n_versions`、`first_announce`、`s_fa_ocfps`、`s_fa_bps`、`s_fa_eps_basic`、`s_fa_eps_diluted`、`s_fa_undistributedps`、`s_fa_surpluscapitalps`、`adjusted_earnings_per_share`、`du_return_on_equity`、`sales_gross_profit`、`inc_revenue_rate`、`du_profit_rate`、`inc_net_profit_rate`、`adjusted_net_profit_rate`、`equity_roe`、`net_roe`、`gross_profit`、`net_profit`、`pre_pay_operate_income`、`sales_cash_flow`、`gear_ratio`、`inventory_turnover`。
- 分页与上限 `{"max_cells":5000000,"source":"本地网关源码；可按证券、报告期或字段切批。"}`。
- 时点与边界 显式 versions=all 保留 DAT 内公告版本；as_of 同时按 period 与 announce 截断（含当日），盘中可见性需公告时分秒。latest 会折叠报告期版本。 以 columns 的顺序解码 rows。
- 样本日期 `{"period":[20230331,20241231],"announce":[20230425,20250315],"first_announce":[20230425,20250315]}`。

### CAPITALSTRUCTURE

`POST /api/v1/financial/query` · **ok_with_data** · HTTP 200 · 样本 8 行
- 入参 `codes` array/string 必填（{"accepted":"证券代码、代码数组或 all"}）；`tables` array/string 必填（{"allowed":["ASHAREBALANCESHEET","ASHAREINCOME","ASHARECASHFLOW","PERSHAREINDEX","CAPITALSTRUCTURE","SHAREHOLDER","TOP10HOLDER","TOP10FLOWHOLDER","all"]}）；`fields` array/null 可选；`start_period` string 可选（{"default":"","format":"YYYYMMDD"}）；`end_period` string 可选（{"default":"","format":"YYYYMMDD"}）；`as_of` string 可选（{"default":"","format":"YYYYMMDD"}）；`versions` string 可选（{"default":"latest","enum":["all","latest"],"pit_value":"all"}）。样本 `{"tables":["CAPITALSTRUCTURE"],"codes":["000001.SZ"],"start_period":"20230101","end_period":"20241231","versions":"all"}`。
- 出参 `code`、`period`、`announce`、`version`、`n_versions`、`first_announce`、`total_capital`、`circulating_capital`、`restrict_circulating_capital`、`free_float_capital`。
- 分页与上限 `{"max_cells":5000000,"source":"本地网关源码；可按证券、报告期或字段切批。"}`。
- 时点与边界 显式 versions=all 保留 DAT 内公告版本；as_of 同时按 period 与 announce 截断（含当日），盘中可见性需公告时分秒。latest 会折叠报告期版本。 以 columns 的顺序解码 rows。
- 样本日期 `{"period":[20230331,20241231],"announce":[20230331,20250315],"first_announce":[20230331,20250315]}`。

### SHAREHOLDER

`POST /api/v1/financial/query` · **ok_with_data** · HTTP 200 · 样本 10 行
- 入参 `codes` array/string 必填（{"accepted":"证券代码、代码数组或 all"}）；`tables` array/string 必填（{"allowed":["ASHAREBALANCESHEET","ASHAREINCOME","ASHARECASHFLOW","PERSHAREINDEX","CAPITALSTRUCTURE","SHAREHOLDER","TOP10HOLDER","TOP10FLOWHOLDER","all"]}）；`fields` array/null 可选；`start_period` string 可选（{"default":"","format":"YYYYMMDD"}）；`end_period` string 可选（{"default":"","format":"YYYYMMDD"}）；`as_of` string 可选（{"default":"","format":"YYYYMMDD"}）；`versions` string 可选（{"default":"latest","enum":["all","latest"],"pit_value":"all"}）。样本 `{"tables":["SHAREHOLDER"],"codes":["000001.SZ"],"start_period":"20230101","end_period":"20241231","versions":"all"}`。
- 出参 `code`、`period`、`announce`、`version`、`n_versions`、`first_announce`、`shareholder`、`shareholderA`、`shareholderB`、`shareholderH`。
- 分页与上限 `{"max_cells":5000000,"source":"本地网关源码；可按证券、报告期或字段切批。"}`。
- 时点与边界 显式 versions=all 保留 DAT 内公告版本；as_of 同时按 period 与 announce 截断（含当日），盘中可见性需公告时分秒。latest 会折叠报告期版本。 以 columns 的顺序解码 rows。
- 样本日期 `{"period":[20230228,20241231],"announce":[20230309,20250315],"first_announce":[20230309,20250315]}`。

### TOP10HOLDER

`POST /api/v1/financial/query` · **ok_with_data** · HTTP 200 · 样本 80 行
- 入参 `codes` array/string 必填（{"accepted":"证券代码、代码数组或 all"}）；`tables` array/string 必填（{"allowed":["ASHAREBALANCESHEET","ASHAREINCOME","ASHARECASHFLOW","PERSHAREINDEX","CAPITALSTRUCTURE","SHAREHOLDER","TOP10HOLDER","TOP10FLOWHOLDER","all"]}）；`fields` array/null 可选；`start_period` string 可选（{"default":"","format":"YYYYMMDD"}）；`end_period` string 可选（{"default":"","format":"YYYYMMDD"}）；`as_of` string 可选（{"default":"","format":"YYYYMMDD"}）；`versions` string 可选（{"default":"latest","enum":["all","latest"],"pit_value":"all"}）。样本 `{"tables":["TOP10HOLDER"],"codes":["000001.SZ"],"start_period":"20230101","end_period":"20241231","versions":"all"}`。
- 出参 `code`、`period`、`announce`、`version`、`n_versions`、`first_announce`、`name`、`quantity`、`ratio`、`nature`、`rank`。
- 分页与上限 `{"max_cells":5000000,"source":"本地网关源码；可按证券、报告期或字段切批。"}`。
- 时点与边界 显式 versions=all 保留 DAT 内公告版本；as_of 同时按 period 与 announce 截断（含当日），盘中可见性需公告时分秒。latest 会折叠报告期版本。 以 columns 的顺序解码 rows。
- 样本日期 `{"period":[20230331,20241231],"announce":[20230425,20250315],"first_announce":[20230425,20250315]}`。

### TOP10FLOWHOLDER

`POST /api/v1/financial/query` · **ok_with_data** · HTTP 200 · 样本 80 行
- 入参 `codes` array/string 必填（{"accepted":"证券代码、代码数组或 all"}）；`tables` array/string 必填（{"allowed":["ASHAREBALANCESHEET","ASHAREINCOME","ASHARECASHFLOW","PERSHAREINDEX","CAPITALSTRUCTURE","SHAREHOLDER","TOP10HOLDER","TOP10FLOWHOLDER","all"]}）；`fields` array/null 可选；`start_period` string 可选（{"default":"","format":"YYYYMMDD"}）；`end_period` string 可选（{"default":"","format":"YYYYMMDD"}）；`as_of` string 可选（{"default":"","format":"YYYYMMDD"}）；`versions` string 可选（{"default":"latest","enum":["all","latest"],"pit_value":"all"}）。样本 `{"tables":["TOP10FLOWHOLDER"],"codes":["000001.SZ"],"start_period":"20230101","end_period":"20241231","versions":"all"}`。
- 出参 `code`、`period`、`announce`、`version`、`n_versions`、`first_announce`、`name`、`quantity`、`ratio`、`nature`、`rank`。
- 分页与上限 `{"max_cells":5000000,"source":"本地网关源码；可按证券、报告期或字段切批。"}`。
- 时点与边界 显式 versions=all 保留 DAT 内公告版本；as_of 同时按 period 与 announce 截断（含当日），盘中可见性需公告时分秒。latest 会折叠报告期版本。 以 columns 的顺序解码 rows。
- 样本日期 `{"period":[20230331,20241231],"announce":[20230425,20250315],"first_announce":[20230425,20250315]}`。

## tushare_5000 接口规格

### trade_cal

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `exchange` str 可选（交易所 SSE上交所,SZSE深交所,CFFEX 中金所,SHFE 上期所,CZCE 郑商所,DCE 大商所,INE 上能源）；`start_date` str 可选（开始日期 （格式：YYYYMMDD 下同））；`end_date` str 可选（结束日期）；`is_open` str 可选（是否交易 '0'休市 '1'交易）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"exchange":"SSE","start_date":"20261123","end_date":"20261127"}`。
- 出参 `exchange`、`cal_date`、`is_open`、`pretrade_date`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"cal_date":["20261123","20261127"],"pretrade_date":["20261120","20261126"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=26)

### stock_basic_L

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（TS股票代码( 格式说明 )）；`name` str 可选（名称）；`market` str 可选（市场类别 （主板/创业板/科创板/CDR/北交所））；`list_status` str 可选（上市状态 L上市 D退市 P暂停上市 G 未交易 UN未上市，默认是L）；`exchange` str 可选（交易所 SSE上交所 SZSE深交所 BSE北交所）；`is_hs` str 可选（是否沪深港通标的，N否 H沪股通 S深股通）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"list_status":"L"}`。
- 出参 `ts_code`、`symbol`、`name`、`area`、`industry`、`cnspell`、`market`、`list_date`、`act_name`、`act_ent_type`。
- 显式字段投影 `{"limit":5,"list_status":"L"} fields=ts_code,symbol,name,market,list_status,list_date,delist_date,exchange` → `ts_code`、`symbol`、`name`、`market`、`list_status`、`list_date`、`delist_date`、`exchange`。
- 分页与上限 `{"documented_max_rows":[6000],"limit":"confirmed_at_1","offset":"first_row_not_reproduced","boundary_probes":[]}`。
- 时点与边界 基于主档快照及有效期重建。股票历史池须分 L/D/P 收集并结合 list_date、delist_date 与更名区间。 L/D/P 分取；D 实测非空，P 为空。600687.SH 可查退市主档，600849.SH 样本为空。
- 样本日期 `{"list_date":["20261117","20261208"]}`。
- 官方覆盖与限制 限量：每次最多返回6000行数据（覆盖全市场A股，会随股票总数增长而增加）。
- [官网规格](https://tushare.pro/document/2?doc_id=25)

### stock_basic_D

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（TS股票代码( 格式说明 )）；`name` str 可选（名称）；`market` str 可选（市场类别 （主板/创业板/科创板/CDR/北交所））；`list_status` str 可选（上市状态 L上市 D退市 P暂停上市 G 未交易 UN未上市，默认是L）；`exchange` str 可选（交易所 SSE上交所 SZSE深交所 BSE北交所）；`is_hs` str 可选（是否沪深港通标的，N否 H沪股通 S深股通）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"list_status":"D"}`。
- 出参 `ts_code`、`symbol`、`name`、`area`、`industry`、`cnspell`、`market`、`list_date`、`act_name`、`act_ent_type`。
- 显式字段投影 `{"limit":5,"list_status":"D"} fields=ts_code,symbol,name,market,list_status,list_date,delist_date,exchange` → `ts_code`、`symbol`、`name`、`market`、`list_status`、`list_date`、`delist_date`、`exchange`。
- 分页与上限 `{"documented_max_rows":[6000],"limit":"confirmed_at_1","offset":"first_row_not_reproduced","boundary_probes":[]}`。
- 时点与边界 基于主档快照及有效期重建。股票历史池须分 L/D/P 收集并结合 list_date、delist_date 与更名区间。 L/D/P 分取；D 实测非空，P 为空。600687.SH 可查退市主档，600849.SH 样本为空。
- 样本日期 `{"list_date":["20000719","20211115"]}`。
- 官方覆盖与限制 限量：每次最多返回6000行数据（覆盖全市场A股，会随股票总数增长而增加）。
- [官网规格](https://tushare.pro/document/2?doc_id=25)

### stock_basic_P

`POST https://api.tushare.pro/` · **ok_empty** · HTTP 200 · 样本 0 行
- 入参 `ts_code` str 可选（TS股票代码( 格式说明 )）；`name` str 可选（名称）；`market` str 可选（市场类别 （主板/创业板/科创板/CDR/北交所））；`list_status` str 可选（上市状态 L上市 D退市 P暂停上市 G 未交易 UN未上市，默认是L）；`exchange` str 可选（交易所 SSE上交所 SZSE深交所 BSE北交所）；`is_hs` str 可选（是否沪深港通标的，N否 H沪股通 S深股通）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"list_status":"P"}`。
- 出参 `ts_code`、`symbol`、`name`、`area`、`industry`、`cnspell`、`market`、`list_date`、`act_name`、`act_ent_type`。
- 分页与上限 `{"documented_max_rows":[6000],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 基于主档快照及有效期重建。股票历史池须分 L/D/P 收集并结合 list_date、delist_date 与更名区间。 所测参数返回零行，不能外推接口历史覆盖或停牌。 L/D/P 分取；D 实测非空，P 为空。600687.SH 可查退市主档，600849.SH 样本为空。
- 官方覆盖与限制 限量：每次最多返回6000行数据（覆盖全市场A股，会随股票总数增长而增加）。
- [官网规格](https://tushare.pro/document/2?doc_id=25)

### namechange

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 4 行
- 入参 `ts_code` str 可选（TS代码）；`start_date` str 可选（公告开始日期）；`end_date` str 可选（公告结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ"}`。
- 出参 `ts_code`、`name`、`start_date`、`end_date`、`ann_date`、`change_reason`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 基于主档快照及有效期重建。股票历史池须分 L/D/P 收集并结合 list_date、delist_date 与更名区间。
- 样本日期 `{"start_date":["19910403","20120802"],"end_date":["20061008","20120801"],"ann_date":["19910403","20120120"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=100)

### stock_company

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 1 行
- 入参 `ts_code` str 可选（股票代码）；`exchange` str 可选（SSE、SZSE、BSE；SSE 已单独实测。）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ"}`。
- 出参 `ts_code`、`com_name`、`com_id`、`chairman`、`manager`、`secretary`、`reg_capital`、`setup_date`、`province`、`city`、`introduction`、`website`、`email`、`office`、`business_scope`、`employees`、`main_business`、`exchange`。
- 分页与上限 `{"documented_max_rows":[4500],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 基于主档快照及有效期重建。股票历史池须分 L/D/P 收集并结合 list_date、delist_date 与更名区间。
- 样本日期 `{"setup_date":["19871222","19871222"]}`。
- 官方覆盖与限制 描述：获取上市公司基础信息，单次提取4500条，可以根据交易所分批提取。
- [官网规格](https://tushare.pro/document/2?doc_id=112)

### new_share

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 3 行
- 入参 `start_date` str 可选（上网发行开始日期）；`end_date` str 可选（上网发行结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`sub_code`、`name`、`ipo_date`、`issue_date`、`amount`、`market_amount`、`price`、`pe`、`limit_amount`、`funds`、`ballot`。
- 分页与上限 `{"documented_max_rows":[2000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"ipo_date":["20261123","20261126"],"issue_date":["20261202","20261208"]}`。
- 官方覆盖与限制 限量：单次最大2000条，总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=123)

### daily

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（股票代码）；`trade_date` str 可选（交易日期（YYYYMMDD））；`start_date` str 可选（开始日期(YYYYMMDD)）；`end_date` str 可选（结束日期(YYYYMMDD)）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`open`、`high`、`low`、`close`、`pre_close`、`change`、`pct_chg`、`vol`、`amount`。
- 分页与上限 `{"documented_max_rows":[6000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[{"params":{"ts_code":"000001.SZ","start_date":"19910403","end_date":"20261127","limit":6001},"rows":6000,"code":0}]}`。
- 时点与边界 trade_date 是市场统计日期，周期特征在该周期完成后才可使用。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=27)

### adj_factor

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（股票代码）；`trade_date` str 可选（交易日期(YYYYMMDD，下同)）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`ts_code` str 必填（股票代码）；`trade_date` str 必填（交易日期）；`adj_factor` float 必填（复权因子）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`adj_factor`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[{"params":{"ts_code":"000001.SZ","start_date":"19910403","end_date":"20261127","limit":6001},"rows":6000,"code":0}]}`。
- 时点与边界 因子可随公司行动或口径变化；跨源先统一归一化日期，禁止直接混用累计值。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=28)

### daily_basic

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 必填（股票代码（二选一））；`trade_date` str 可选（交易日期 （二选一））；`start_date` str 可选（开始日期(YYYYMMDD)）；`end_date` str 可选（结束日期(YYYYMMDD)）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`close`、`turnover_rate`、`turnover_rate_f`、`volume_ratio`、`pe`、`pe_ttm`、`pb`、`ps`、`ps_ttm`、`dv_ratio`、`dv_ttm`、`total_share`、`float_share`、`free_share`、`total_mv`、`circ_mv`。
- 分页与上限 `{"documented_max_rows":[6000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[{"params":{"ts_code":"000001.SZ","start_date":"19910403","end_date":"20261127","limit":6001},"rows":6000,"code":0}]}`。
- 时点与边界 trade_date 是市场统计日期，周期特征在该周期完成后才可使用。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- 官方覆盖与限制 单次请求最大返回6000条数据，可按日线循环提取全部历史。
- [官网规格](https://tushare.pro/document/2?doc_id=32)

### stk_limit

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（股票代码）；`trade_date` str 可选（交易日期）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","start_date":"20261123","end_date":"20261127"}`。
- 出参 `trade_date`、`ts_code`、`up_limit`、`down_limit`。
- 分页与上限 `{"documented_max_rows":[5800],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[{"params":{"start_date":"20261125","end_date":"20261127","limit":6001},"rows":6001,"code":0},{"params":{"start_date":"20261125","end_date":"20261127"},"rows":7800,"code":0},{"params":{"start_date":"20261125","end_date":"20261127","limit":8000},"rows":7800,"code":0}]}`。
- 时点与边界 前收与涨跌停对应当日交易约束；当日盘前发布时间和交易日覆盖需核对。 文档列 5800；三日样本不传 limit 或传 8000 都返回 7800。实际封顶尚未用更宽窗口证实。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- 官方覆盖与限制 描述：数据开始于2007-01-04，获取全市场（包含A/B股和基金）每日涨跌停价格，包括涨停价格，跌停价格等，每个交易日9点左右更新当日股票涨跌停价格；限量：单次最多提取5800条记录，可循环调取，总量不限制。
- 补充实测 `[{"params":{"trade_date":"20261127","limit":8000},"code":0,"rows":5658}]`。
- [官网规格](https://tushare.pro/document/2?doc_id=183)

### suspend_d

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（股票代码(可输入多值)）；`trade_date` str 可选（交易日日期）；`start_date` str 可选（停复牌查询开始日期）；`end_date` str 可选（停复牌查询结束日期）；`suspend_type` str 可选（停复牌类型：S-停牌,R-复牌）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"trade_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`suspend_timing`、`suspend_type`。
- 分页与上限 `{"documented_max_rows":[5000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"trade_date":["20261127","20261127"]}`。
- 官方覆盖与限制 描述：开始时间2000-01-03，单次查询返回5000行。
- [官网规格](https://tushare.pro/document/2?doc_id=214)

### bak_daily

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（股票代码）；`trade_date` str 可选（交易日期）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`offset` str 可选（开始行数）；`limit` str 可选（最大行数）。样本 `{"limit":5,"ts_code":"000001.SZ","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`name`、`pct_change`、`close`、`change`、`open`、`high`、`low`、`pre_close`、`vol_ratio`、`turn_over`、`swing`、`vol`、`amount`、`selling`、`buying`、`total_share`、`float_share`、`pe`、`industry`、`area`、`float_mv`、`total_mv`、`avg_price`、`strength`、`activity`、`avg_turnover`、`attack`、`interval_3`、`interval_6`。
- 分页与上限 `{"documented_max_rows":[7000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- 官方覆盖与限制 限量：单次最大7000行数据，可以根据日期参数循环获取，正式权限需要5000积分。
- [官网规格](https://tushare.pro/document/2?doc_id=255)

### stk_factor

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（股票代码）；`trade_date` str 可选（交易日期 （yyyymmdd，下同））；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`close`、`open`、`high`、`low`、`pre_close`、`change`、`pct_change`、`vol`、`amount`、`adj_factor`、`open_hfq`、`open_qfq`、`close_hfq`、`close_qfq`、`high_hfq`、`high_qfq`、`low_hfq`、`low_qfq`、`pre_close_hfq`、`pre_close_qfq`、`macd_dif`、`macd_dea`、`macd`、`kdj_k`、`kdj_d`、`kdj_j`、`rsi_6`、`rsi_12`、`rsi_24`、`boll_upper`、`boll_mid`、`boll_lower`、`cci`。
- 分页与上限 `{"documented_max_rows":[10000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 trade_date 是市场统计日期，周期特征在该周期完成后才可使用。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- 官方覆盖与限制 描述：获取股票每日技术面因子数据，用于跟踪股票当前走势情况，数据由Tushare社区自产，覆盖全历史；限量：单次最大10000条，可以循环或者分页提取。
- [官网规格](https://tushare.pro/document/2?doc_id=296)

### stk_factor_pro

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（股票代码ts_code,trade_date至少输入一个参数）；`trade_date` str 可选（交易日期(格式：yyyymmdd，下同)）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`open`、`open_hfq`、`open_qfq`、`high`、`high_hfq`、`high_qfq`、`low`、`low_hfq`、`low_qfq`、`close`、`close_hfq`、`close_qfq`、`pre_close`、`change`、`pct_chg`、`vol`、`amount`、`turnover_rate`、`turnover_rate_f`、`volume_ratio`、`pe`、`pe_ttm`、`pb`、`ps`、`ps_ttm`、`dv_ratio`、`dv_ttm`、`total_share`、`float_share`、`free_share`、`total_mv`、`circ_mv`、`adj_factor`、`asi_bfq`、`asi_hfq`、`asi_qfq`、`asit_bfq`、`asit_hfq`、`asit_qfq`、`atr_bfq`、`atr_hfq`、`atr_qfq`、`bbi_bfq`、`bbi_hfq`、`bbi_qfq`、`bias1_bfq`、`bias1_hfq`、`bias1_qfq`、`bias2_bfq`、`bias2_hfq`、`bias2_qfq`、`bias3_bfq`、`bias3_hfq`、`bias3_qfq`、`boll_lower_bfq`、`boll_lower_hfq`、`boll_lower_qfq`、`boll_mid_bfq`、`boll_mid_hfq`、`boll_mid_qfq`、`boll_upper_bfq`、`boll_upper_hfq`、`boll_upper_qfq`、`brar_ar_bfq`、`brar_ar_hfq`、`brar_ar_qfq`、`brar_br_bfq`、`brar_br_hfq`、`brar_br_qfq`、`cci_bfq`、`cci_hfq`、`cci_qfq`、`cr_bfq`、`cr_hfq`、`cr_qfq`、`dfma_dif_bfq`、`dfma_dif_hfq`、`dfma_dif_qfq`、`dfma_difma_bfq`、`dfma_difma_hfq`、`dfma_difma_qfq`、`dmi_adx_bfq`、`dmi_adx_hfq`、`dmi_adx_qfq`、`dmi_adxr_bfq`、`dmi_adxr_hfq`、`dmi_adxr_qfq`、`dmi_mdi_bfq`、`dmi_mdi_hfq`、`dmi_mdi_qfq`、`dmi_pdi_bfq`、`dmi_pdi_hfq`、`dmi_pdi_qfq`、`downdays`、`updays`、`dpo_bfq`、`dpo_hfq`、`dpo_qfq`、`madpo_bfq`、`madpo_hfq`、`madpo_qfq`、`ema_bfq_10`、`ema_bfq_20`、`ema_bfq_250`、`ema_bfq_30`、`ema_bfq_5`、`ema_bfq_60`、`ema_bfq_90`、`ema_hfq_10`、`ema_hfq_20`、`ema_hfq_250`、`ema_hfq_30`、`ema_hfq_5`、`ema_hfq_60`、`ema_hfq_90`、`ema_qfq_10`、`ema_qfq_20`、`ema_qfq_250`、`ema_qfq_30`、`ema_qfq_5`、`ema_qfq_60`、`ema_qfq_90`、`emv_bfq`、`emv_hfq`、`emv_qfq`、`maemv_bfq`、`maemv_hfq`、`maemv_qfq`、`expma_12_bfq`、`expma_12_hfq`、`expma_12_qfq`、`expma_50_bfq`、`expma_50_hfq`、`expma_50_qfq`、`kdj_bfq`、`kdj_hfq`、`kdj_qfq`、`kdj_d_bfq`、`kdj_d_hfq`、`kdj_d_qfq`、`kdj_k_bfq`、`kdj_k_hfq`、`kdj_k_qfq`、`ktn_down_bfq`、`ktn_down_hfq`、`ktn_down_qfq`、`ktn_mid_bfq`、`ktn_mid_hfq`、`ktn_mid_qfq`、`ktn_upper_bfq`、`ktn_upper_hfq`、`ktn_upper_qfq`、`lowdays`、`topdays`、`ma_bfq_10`、`ma_bfq_20`、`ma_bfq_250`、`ma_bfq_30`、`ma_bfq_5`、`ma_bfq_60`、`ma_bfq_90`、`ma_hfq_10`、`ma_hfq_20`、`ma_hfq_250`、`ma_hfq_30`、`ma_hfq_5`、`ma_hfq_60`、`ma_hfq_90`、`ma_qfq_10`、`ma_qfq_20`、`ma_qfq_250`、`ma_qfq_30`、`ma_qfq_5`、`ma_qfq_60`、`ma_qfq_90`、`macd_bfq`、`macd_hfq`、`macd_qfq`、`macd_dea_bfq`、`macd_dea_hfq`、`macd_dea_qfq`、`macd_dif_bfq`、`macd_dif_hfq`、`macd_dif_qfq`、`mass_bfq`、`mass_hfq`、`mass_qfq`、`ma_mass_bfq`、`ma_mass_hfq`、`ma_mass_qfq`、`mfi_bfq`、`mfi_hfq`、`mfi_qfq`、`mtm_bfq`、`mtm_hfq`、`mtm_qfq`、`mtmma_bfq`、`mtmma_hfq`、`mtmma_qfq`、`obv_bfq`、`obv_hfq`、`obv_qfq`、`psy_bfq`、`psy_hfq`、`psy_qfq`、`psyma_bfq`、`psyma_hfq`、`psyma_qfq`、`roc_bfq`、`roc_hfq`、`roc_qfq`、`maroc_bfq`、`maroc_hfq`、`maroc_qfq`、`rsi_bfq_12`、`rsi_bfq_24`、`rsi_bfq_6`、`rsi_hfq_12`、`rsi_hfq_24`、`rsi_hfq_6`、`rsi_qfq_12`、`rsi_qfq_24`、`rsi_qfq_6`、`taq_down_bfq`、`taq_down_hfq`、`taq_down_qfq`、`taq_mid_bfq`、`taq_mid_hfq`、`taq_mid_qfq`、`taq_up_bfq`、`taq_up_hfq`、`taq_up_qfq`、`trix_bfq`、`trix_hfq`、`trix_qfq`、`trma_bfq`、`trma_hfq`、`trma_qfq`、`vr_bfq`、`vr_hfq`、`vr_qfq`、`wr_bfq`、`wr_hfq`、`wr_qfq`、`wr1_bfq`、`wr1_hfq`、`wr1_qfq`、`xsii_td1_bfq`、`xsii_td1_hfq`、`xsii_td1_qfq`、`xsii_td2_bfq`、`xsii_td2_hfq`、`xsii_td2_qfq`、`xsii_td3_bfq`、`xsii_td3_hfq`、`xsii_td3_qfq`、`xsii_td4_bfq`、`xsii_td4_hfq`、`xsii_td4_qfq`。
- 分页与上限 `{"documented_max_rows":[10000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 trade_date 是市场统计日期，周期特征在该周期完成后才可使用。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- 官方覆盖与限制 描述：获取股票每日技术面因子数据，用于跟踪股票当前走势情况，数据由Tushare社区自产，覆盖全历史；输出参数_bfq表示不复权，_qfq表示前复权 _hfq表示后复权，描述中说明了因子的默认传参，如需要特殊参数或者更多因子可以联系管理员评估；限量：单次调取最多返回10000条数据，可以通过日期参数循环。
- [官网规格](https://tushare.pro/document/2?doc_id=328)

### moneyflow

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（股票代码 （股票和时间参数至少输入一个））；`trade_date` str 可选（交易日期）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`buy_sm_vol`、`buy_sm_amount`、`sell_sm_vol`、`sell_sm_amount`、`buy_md_vol`、`buy_md_amount`、`sell_md_vol`、`sell_md_amount`、`buy_lg_vol`、`buy_lg_amount`、`sell_lg_vol`、`sell_lg_amount`、`buy_elg_vol`、`buy_elg_amount`、`sell_elg_vol`、`sell_elg_amount`、`net_mf_vol`、`net_mf_amount`。
- 分页与上限 `{"documented_max_rows":[6000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 trade_date 为统计日；样本未确认盘中可见性，北向历史需分披露制度核对。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- 官方覆盖与限制 描述：获取沪深A股票资金流向数据，分析大单小单成交情况，用于判别资金动向，数据开始于2010年；限量：单次最大提取6000行记录，总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=170)

### cyq_perf

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 必填（股票代码）；`trade_date` str 可选（交易日期（YYYYMMDD））；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`his_low`、`his_high`、`cost_5pct`、`cost_15pct`、`cost_50pct`、`cost_85pct`、`cost_95pct`、`weight_avg`、`winner_rate`。
- 分页与上限 `{"documented_max_rows":[6000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- 官方覆盖与限制 限量：单次最大6000条，可以分页或者循环提取。
- [官网规格](https://tushare.pro/document/2?doc_id=293)

### cyq_chips

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 必填（股票代码）；`trade_date` str 可选（交易日期（YYYYMMDD））；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`price`、`percent`。
- 分页与上限 `{"documented_max_rows":[6000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"trade_date":["20261127","20261127"]}`。
- 官方覆盖与限制 限量：单次最大6000条，可以按股票代码和日期循环提取。
- [官网规格](https://tushare.pro/document/2?doc_id=294)

### weekly

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（TS代码 （ts_code,trade_date两个参数任选一））；`trade_date` str 可选（交易日期 （每周最后一个交易日期，YYYYMMDD格式））；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","start_date":"20261001","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`close`、`open`、`high`、`low`、`pre_close`、`change`、`pct_chg`、`vol`、`amount`。
- 分页与上限 `{"documented_max_rows":[6000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 trade_date 是市场统计日期，周期特征在该周期完成后才可使用。
- 样本日期 `{"trade_date":["20261030","20261127"]}`。
- 官方覆盖与限制 限量：单次最大6000行，可使用交易日期循环提取，总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=144)

### monthly

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 1 行
- 入参 `ts_code` str 可选（TS代码 （ts_code,trade_date两个参数任选一））；`trade_date` str 可选（交易日期 （每月最后一个交易日日期，YYYYMMDD格式））；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","start_date":"20261001","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`close`、`open`、`high`、`low`、`pre_close`、`change`、`pct_chg`、`vol`、`amount`。
- 分页与上限 `{"documented_max_rows":[4500],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 trade_date 是市场统计日期，周期特征在该周期完成后才可使用。
- 样本日期 `{"trade_date":["20261030","20261030"]}`。
- 官方覆盖与限制 限量：单次最大4500行，总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=145)

### income

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 1 行
- 入参 `ts_code` str 必填（股票代码）；`ann_date` str 可选（公告日期（YYYYMMDD格式，下同））；`f_ann_date` str 可选（实际公告日期）；`start_date` str 可选（公告日开始日期）；`end_date` str 可选（公告日结束日期）；`period` str 可选（报告期(每个季度最后一天的日期，比如20171231表示年报，20170630半年报，20170930三季报)）；`report_type` str 可选（报告类型，参考文档最下方说明）；`comp_type` str 可选（公司类型（1一般工商业2银行3保险4证券7多元金融））；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","period":"20251231"}`。
- 出参 `ts_code`、`ann_date`、`f_ann_date`、`end_date`、`report_type`、`comp_type`、`end_type`、`basic_eps`、`diluted_eps`、`total_revenue`、`revenue`、`int_income`、`prem_earned`、`comm_income`、`n_commis_income`、`n_oth_income`、`n_oth_b_income`、`prem_income`、`out_prem`、`une_prem_reser`、`reins_income`、`n_sec_tb_income`、`n_sec_uw_income`、`n_asset_mg_income`、`oth_b_income`、`fv_value_chg_gain`、`invest_income`、`ass_invest_income`、`forex_gain`、`total_cogs`、`oper_cost`、`int_exp`、`comm_exp`、`biz_tax_surchg`、`sell_exp`、`admin_exp`、`fin_exp`、`assets_impair_loss`、`prem_refund`、`compens_payout`、`reser_insur_liab`、`div_payt`、`reins_exp`、`oper_exp`、`compens_payout_refu`、`insur_reser_refu`、`reins_cost_refund`、`other_bus_cost`、`operate_profit`、`non_oper_income`、`non_oper_exp`、`nca_disploss`、`total_profit`、`income_tax`、`n_income`、`n_income_attr_p`、`minority_gain`、`oth_compr_income`、`t_compr_income`、`compr_inc_attr_p`、`compr_inc_attr_m_s`、`ebit`、`ebitda`、`insurance_exp`、`undist_profit`、`distable_profit`、`rd_exp`、`fin_exp_int_exp`、`fin_exp_int_inc`、`transfer_surplus_rese`、`transfer_housing_imprest`、`transfer_oth`、`adj_lossgain`、`withdra_legal_surplus`、`withdra_legal_pubfund`、`withdra_biz_devfund`、`withdra_rese_fund`、`withdra_oth_ersu`、`workers_welfare`、`distr_profit_shrhder`、`prfshare_payable_dvd`、`comshare_payable_dvd`、`capit_comstock_div`、`continued_net_profit`、`update_flag`。
- 显式字段投影 `{"ts_code":"000001.SZ","period":"20251231","limit":5} fields=ts_code,ann_date,f_ann_date,end_date,update_flag` → `ts_code`、`ann_date`、`f_ann_date`、`end_date`、`update_flag`。
- 分页与上限 `{"documented_max_rows":[],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 采用实际披露 f_ann_date，结合 ann_date、report_type、update_flag 保留版本。end_date 为报告期；完整历史更正与盘中发布时点需独立证据。
- 样本日期 `{"ann_date":["20260321","20260321"],"f_ann_date":["20260321","20260321"],"end_date":["20251231","20251231"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=33)

### balancesheet

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 2 行
- 入参 `ts_code` str 必填（股票代码）；`ann_date` str 可选（公告日期(YYYYMMDD格式，下同)）；`start_date` str 可选（公告日开始日期）；`end_date` str 可选（公告日结束日期）；`period` str 可选（报告期(每个季度最后一天的日期，比如20171231表示年报，20170630半年报，20170930三季报)）；`report_type` str 可选（报告类型：见下方详细说明）；`comp_type` str 可选（公司类型：1一般工商业 2银行 3保险 4证券 7多元金融）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","period":"20251231"}`。
- 出参 `ts_code`、`ann_date`、`f_ann_date`、`end_date`、`report_type`、`comp_type`、`end_type`、`total_share`、`cap_rese`、`undistr_porfit`、`surplus_rese`、`special_rese`、`money_cap`、`trad_asset`、`notes_receiv`、`accounts_receiv`、`oth_receiv`、`prepayment`、`div_receiv`、`int_receiv`、`inventories`、`amor_exp`、`nca_within_1y`、`sett_rsrv`、`loanto_oth_bank_fi`、`premium_receiv`、`reinsur_receiv`、`reinsur_res_receiv`、`pur_resale_fa`、`oth_cur_assets`、`total_cur_assets`、`fa_avail_for_sale`、`htm_invest`、`lt_eqt_invest`、`invest_real_estate`、`time_deposits`、`oth_assets`、`lt_rec`、`fix_assets`、`cip`、`const_materials`、`fixed_assets_disp`、`produc_bio_assets`、`oil_and_gas_assets`、`intan_assets`、`r_and_d`、`goodwill`、`lt_amor_exp`、`defer_tax_assets`、`decr_in_disbur`、`oth_nca`、`total_nca`、`cash_reser_cb`、`depos_in_oth_bfi`、`prec_metals`、`deriv_assets`、`rr_reins_une_prem`、`rr_reins_outstd_cla`、`rr_reins_lins_liab`、`rr_reins_lthins_liab`、`refund_depos`、`ph_pledge_loans`、`refund_cap_depos`、`indep_acct_assets`、`client_depos`、`client_prov`、`transac_seat_fee`、`invest_as_receiv`、`total_assets`、`lt_borr`、`st_borr`、`cb_borr`、`depos_ib_deposits`、`loan_oth_bank`、`trading_fl`、`notes_payable`、`acct_payable`、`adv_receipts`、`sold_for_repur_fa`、`comm_payable`、`payroll_payable`、`taxes_payable`、`int_payable`、`div_payable`、`oth_payable`、`acc_exp`、`deferred_inc`、`st_bonds_payable`、`payable_to_reinsurer`、`rsrv_insur_cont`、`acting_trading_sec`、`acting_uw_sec`、`non_cur_liab_due_1y`、`oth_cur_liab`、`total_cur_liab`、`bond_payable`、`lt_payable`、`specific_payables`、`estimated_liab`、`defer_tax_liab`、`defer_inc_non_cur_liab`、`oth_ncl`、`total_ncl`、`depos_oth_bfi`、`deriv_liab`、`depos`、`agency_bus_liab`、`oth_liab`、`prem_receiv_adva`、`depos_received`、`ph_invest`、`reser_une_prem`、`reser_outstd_claims`、`reser_lins_liab`、`reser_lthins_liab`、`indept_acc_liab`、`pledge_borr`、`indem_payable`、`policy_div_payable`、`total_liab`、`treasury_share`、`ordin_risk_reser`、`forex_differ`、`invest_loss_unconf`、`minority_int`、`total_hldr_eqy_exc_min_int`、`total_hldr_eqy_inc_min_int`、`total_liab_hldr_eqy`、`lt_payroll_payable`、`oth_comp_income`、`oth_eqt_tools`、`oth_eqt_tools_p_shr`、`lending_funds`、`acc_receivable`、`st_fin_payable`、`payables`、`hfs_assets`、`hfs_sales`、`cost_fin_assets`、`fair_value_fin_assets`、`contract_assets`、`contract_liab`、`accounts_receiv_bill`、`accounts_pay`、`oth_rcv_total`、`fix_assets_total`、`cip_total`、`oth_pay_total`、`long_pay_total`、`debt_invest`、`oth_debt_invest`、`update_flag`。
- 显式字段投影 `{"ts_code":"000001.SZ","period":"20251231","limit":5} fields=ts_code,ann_date,f_ann_date,end_date,update_flag` → `ts_code`、`ann_date`、`f_ann_date`、`end_date`、`update_flag`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 采用实际披露 f_ann_date，结合 ann_date、report_type、update_flag 保留版本。end_date 为报告期；完整历史更正与盘中发布时点需独立证据。
- 样本日期 `{"ann_date":["20260321","20260321"],"f_ann_date":["20260321","20260321"],"end_date":["20251231","20251231"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=36)

### cashflow

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 1 行
- 入参 `ts_code` str 必填（股票代码）；`ann_date` str 可选（公告日期（YYYYMMDD格式，下同））；`f_ann_date` str 可选（实际公告日期）；`start_date` str 可选（公告日开始日期）；`end_date` str 可选（公告日结束日期）；`period` str 可选（报告期(每个季度最后一天的日期，比如20171231表示年报，20170630半年报，20170930三季报)）；`report_type` str 可选（报告类型：见下方详细说明）；`comp_type` str 可选（公司类型：1一般工商业 2银行 3保险 4证券 7多元金融）；`is_calc` int 可选（是否计算报表）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","period":"20251231"}`。
- 出参 `ts_code`、`ann_date`、`f_ann_date`、`end_date`、`comp_type`、`report_type`、`end_type`、`net_profit`、`finan_exp`、`c_fr_sale_sg`、`recp_tax_rends`、`n_depos_incr_fi`、`n_incr_loans_cb`、`n_inc_borr_oth_fi`、`prem_fr_orig_contr`、`n_incr_insured_dep`、`n_reinsur_prem`、`n_incr_disp_tfa`、`ifc_cash_incr`、`n_incr_disp_faas`、`n_incr_loans_oth_bank`、`n_cap_incr_repur`、`c_fr_oth_operate_a`、`c_inf_fr_operate_a`、`c_paid_goods_s`、`c_paid_to_for_empl`、`c_paid_for_taxes`、`n_incr_clt_loan_adv`、`n_incr_dep_cbob`、`c_pay_claims_orig_inco`、`pay_handling_chrg`、`pay_comm_insur_plcy`、`oth_cash_pay_oper_act`、`st_cash_out_act`、`n_cashflow_act`、`oth_recp_ral_inv_act`、`c_disp_withdrwl_invest`、`c_recp_return_invest`、`n_recp_disp_fiolta`、`n_recp_disp_sobu`、`stot_inflows_inv_act`、`c_pay_acq_const_fiolta`、`c_paid_invest`、`n_disp_subs_oth_biz`、`oth_pay_ral_inv_act`、`n_incr_pledge_loan`、`stot_out_inv_act`、`n_cashflow_inv_act`、`c_recp_borrow`、`proc_issue_bonds`、`oth_cash_recp_ral_fnc_act`、`stot_cash_in_fnc_act`、`free_cashflow`、`c_prepay_amt_borr`、`c_pay_dist_dpcp_int_exp`、`incl_dvd_profit_paid_sc_ms`、`oth_cashpay_ral_fnc_act`、`stot_cashout_fnc_act`、`n_cash_flows_fnc_act`、`eff_fx_flu_cash`、`n_incr_cash_cash_equ`、`c_cash_equ_beg_period`、`c_cash_equ_end_period`、`c_recp_cap_contrib`、`incl_cash_rec_saims`、`uncon_invest_loss`、`prov_depr_assets`、`depr_fa_coga_dpba`、`amort_intang_assets`、`lt_amort_deferred_exp`、`decr_deferred_exp`、`incr_acc_exp`、`loss_disp_fiolta`、`loss_scr_fa`、`loss_fv_chg`、`invest_loss`、`decr_def_inc_tax_assets`、`incr_def_inc_tax_liab`、`decr_inventories`、`decr_oper_payable`、`incr_oper_payable`、`others`、`im_net_cashflow_oper_act`、`conv_debt_into_cap`、`conv_copbonds_due_within_1y`、`fa_fnc_leases`、`im_n_incr_cash_equ`、`net_dism_capital_add`、`net_cash_rece_sec`、`credit_impa_loss`、`use_right_asset_dep`、`oth_loss_asset`、`end_bal_cash`、`beg_bal_cash`、`end_bal_cash_equ`、`beg_bal_cash_equ`、`update_flag`。
- 显式字段投影 `{"ts_code":"000001.SZ","period":"20251231","limit":5} fields=ts_code,ann_date,f_ann_date,end_date,update_flag` → `ts_code`、`ann_date`、`f_ann_date`、`end_date`、`update_flag`。
- 分页与上限 `{"documented_max_rows":[],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 采用实际披露 f_ann_date，结合 ann_date、report_type、update_flag 保留版本。end_date 为报告期；完整历史更正与盘中发布时点需独立证据。
- 样本日期 `{"ann_date":["20260321","20260321"],"f_ann_date":["20260321","20260321"],"end_date":["20251231","20251231"],"c_cash_equ_beg_period":["256946000000.0","256946000000.0"],"c_cash_equ_end_period":["342635000000.0","342635000000.0"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=44)

### fina_indicator

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 1 行
- 入参 `ts_code` str 必填（TS股票代码,e.g. 600001.SH/000001.SZ）；`ann_date` str 可选（公告日期）；`start_date` str 可选（报告期开始日期）；`end_date` str 可选（报告期结束日期）；`period` str 可选（报告期(每个季度最后一天的日期,比如20171231表示年报)）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","period":"20251231"}`。
- 出参 `ts_code`、`ann_date`、`end_date`、`eps`、`dt_eps`、`total_revenue_ps`、`revenue_ps`、`capital_rese_ps`、`surplus_rese_ps`、`undist_profit_ps`、`extra_item`、`profit_dedt`、`gross_margin`、`current_ratio`、`quick_ratio`、`cash_ratio`、`ar_turn`、`ca_turn`、`fa_turn`、`assets_turn`、`op_income`、`ebit`、`ebitda`、`fcff`、`fcfe`、`current_exint`、`noncurrent_exint`、`interestdebt`、`netdebt`、`tangible_asset`、`working_capital`、`networking_capital`、`invest_capital`、`retained_earnings`、`diluted2_eps`、`bps`、`ocfps`、`retainedps`、`cfps`、`ebit_ps`、`fcff_ps`、`fcfe_ps`、`netprofit_margin`、`grossprofit_margin`、`cogs_of_sales`、`expense_of_sales`、`profit_to_gr`、`saleexp_to_gr`、`adminexp_of_gr`、`finaexp_of_gr`、`impai_ttm`、`gc_of_gr`、`op_of_gr`、`ebit_of_gr`、`roe`、`roe_waa`、`roe_dt`、`roa`、`npta`、`roic`、`roe_yearly`、`roa2_yearly`、`debt_to_assets`、`assets_to_eqt`、`dp_assets_to_eqt`、`ca_to_assets`、`nca_to_assets`、`tbassets_to_totalassets`、`int_to_talcap`、`eqt_to_talcapital`、`currentdebt_to_debt`、`longdeb_to_debt`、`ocf_to_shortdebt`、`debt_to_eqt`、`eqt_to_debt`、`eqt_to_interestdebt`、`tangibleasset_to_debt`、`tangasset_to_intdebt`、`tangibleasset_to_netdebt`、`ocf_to_debt`、`turn_days`、`roa_yearly`、`roa_dp`、`fixed_assets`、`profit_to_op`、`q_saleexp_to_gr`、`q_gc_to_gr`、`q_roe`、`q_dt_roe`、`q_npta`、`q_ocf_to_sales`、`basic_eps_yoy`、`dt_eps_yoy`、`cfps_yoy`、`op_yoy`、`ebt_yoy`、`netprofit_yoy`、`dt_netprofit_yoy`、`ocf_yoy`、`roe_yoy`、`bps_yoy`、`assets_yoy`、`eqt_yoy`、`tr_yoy`、`or_yoy`、`q_sales_yoy`、`q_op_qoq`、`equity_yoy`。
- 显式字段投影 `{"ts_code":"000001.SZ","period":"20251231","limit":5} fields=ts_code,ann_date,end_date,profit_dedt,roe_waa,update_flag` → `ts_code`、`ann_date`、`end_date`、`profit_dedt`、`roe_waa`、`update_flag`。
- 分页与上限 `{"documented_max_rows":[100],"limit":"unverified","offset":"unverified","boundary_probes":[{"params":{"ts_code":"000001.SZ","start_date":"19910101","end_date":"20261208","limit":101},"rows":100,"code":0}]}`。
- 时点与边界 以 ann_date 核验可见性，end_date 为报告期；需要的指标可用 fields 明确指定。
- 样本日期 `{"ann_date":["20260321","20260321"],"end_date":["20251231","20251231"]}`。
- 补充实测 `[{"params":{"ts_code":"000001.SZ","start_date":"19910101","end_date":"20261208","limit":101},"code":0,"rows":100}]`。
- [官网规格](https://tushare.pro/document/2?doc_id=79)

### disclosure_date

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（TS股票代码）；`end_date` str 可选（财报周期（每个季度最后一天的日期，比如20181231表示2018年年报，20180630表示中报)）；`pre_date` str 可选（计划披露日期）；`ann_date` str 可选（最新披露公告日）；`actual_date` str 可选（实际披露日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）；`period` str 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","period":"20251231"}`。
- 出参 `ts_code`、`ann_date`、`end_date`、`pre_date`、`actual_date`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 actual_date 是实际披露日，pre_date 是计划日，ann_date 是记录公告日；计划日不能替代实际可见性。
- 样本日期 `{"ann_date":["19910210","19930804"],"end_date":["19901231","19930630"],"pre_date":["19910430","19930805"],"actual_date":["19910210","19930805"]}`。
- 官方覆盖与限制 限量：单次最大6000，总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=162)

### fina_audit

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 1 行
- 入参 `ts_code` str 必填（股票代码）；`ann_date` str 可选（公告日期）；`start_date` str 可选（公告开始日期）；`end_date` str 可选（公告结束日期）；`period` str 可选（报告期(每个季度最后一天的日期,比如20171231表示年报)）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","period":"20251231"}`。
- 出参 `ts_code`、`ann_date`、`end_date`、`audit_result`、`audit_fees`、`audit_agency`、`audit_sign`。
- 分页与上限 `{"documented_max_rows":[],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按已核实的公告日 ann_date 使用，end_date 为报告期；缺公告日时另取发布证据。
- 样本日期 `{"ann_date":["20260321","20260321"],"end_date":["20251231","20251231"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=80)

### fina_mainbz

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 必填（股票代码）；`period` str 可选（报告期(每个季度最后一天的日期,比如20171231表示年报)）；`type` str 可选（类型：P-按产品 D-按地区 I-按行业 S-销售模式（请输入大写字母））；`start_date` str 可选（报告期开始日期）；`end_date` str 可选（报告期结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","period":"20251231"}`。
- 出参 `ts_code`、`end_date`、`bz_item`、`bz_code`、`bz_sales`、`bz_profit`、`bz_cost`、`curr_type`。
- 分页与上限 `{"documented_max_rows":[100],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按已核实的公告日 ann_date 使用，end_date 为报告期；缺公告日时另取发布证据。
- 样本日期 `{"end_date":["20251231","20251231"]}`。
- 官方覆盖与限制 权限：用户需要至少2000积分才可以调取，具体请参阅 积分获取办法 ，单次最大提取100行，总量不限制，可循环获取。
- [官网规格](https://tushare.pro/document/2?doc_id=81)

### forecast

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（股票代码(二选一)）；`ann_date` str 可选（公告日期 (二选一)）；`start_date` str 可选（公告开始日期）；`end_date` str 可选（公告结束日期）；`period` str 可选（报告期(每个季度最后一天的日期，比如20171231表示年报，20170630半年报，20170930三季报)）；`type` str 可选（预告类型(预增/预减/扭亏/首亏/续亏/续盈/略增/略减)）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"ts_code":"600519.SH","start_date":"20200101","end_date":"20261127","limit":5}`。
- 出参 `ts_code`、`ann_date`、`end_date`、`type`、`p_change_min`、`p_change_max`、`net_profit_min`、`net_profit_max`、`last_parent_net`、`first_ann_date`、`summary`、`change_reason`、`update_flag`。
- 分页与上限 `{"documented_max_rows":[3500],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按已核实的公告日 ann_date 使用，end_date 为报告期；缺公告日时另取发布证据。
- 样本日期 `{"ann_date":["20230417","20250113"],"end_date":["20230331","20241231"],"first_ann_date":["20230417","20250113"]}`。
- 官方覆盖与限制 权限：用户需要至少2000积分才可以调取，每日20点~21点更新，单次3500行，具体请参阅 积分获取办法。
- [官网规格](https://tushare.pro/document/2?doc_id=45)

### express

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 1 行
- 入参 `ts_code` str 必填（股票代码）；`ann_date` str 可选（公告日期）；`start_date` str 可选（公告开始日期）；`end_date` str 可选（公告结束日期）；`period` str 可选（报告期(每个季度最后一天的日期,比如20171231表示年报，20170630半年报，20170930三季报)）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"ts_code":"300750.SZ","start_date":"20200101","end_date":"20261127","limit":5}`。
- 出参 `ts_code`、`ann_date`、`end_date`、`revenue`、`operate_profit`、`total_profit`、`n_income`、`total_assets`、`total_hldr_eqy_exc_min_int`、`diluted_eps`、`diluted_roe`、`yoy_net_profit`、`bps`、`perf_summary`、`update_flag`。
- 分页与上限 `{"documented_max_rows":[],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按已核实的公告日 ann_date 使用，end_date 为报告期；缺公告日时另取发布证据。
- 样本日期 `{"ann_date":["20200228","20200228"],"end_date":["20191231","20191231"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=46)

### dividend

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（TS代码）；`ann_date` str 可选（公告日）；`record_date` str 可选（股权登记日期）；`ex_date` str 可选（除权除息日）；`imp_ann_date` str 可选（实施公告日）；`div_proc` str 可选（实施进度）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ"}`。
- 出参 `ts_code`、`end_date`、`ann_date`、`div_proc`、`stk_div`、`stk_bo_rate`、`stk_co_rate`、`cash_div`、`cash_div_tax`、`record_date`、`ex_date`、`pay_date`、`div_listdate`、`imp_ann_date`。
- 分页与上限 `{"documented_max_rows":[2000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[{"params":{"ex_date":"20250708","limit":2001},"rows":54,"code":0},{"params":{"limit":2001},"rows":null,"code":50101}]}`。
- 时点与边界 公告与实施进度按 ann_date/imp_ann_date，权益、除权和现金到账分别核对 record_date/ex_date/pay_date。
- 样本日期 `{"end_date":["20251231","20260630"],"ann_date":["20260321","20260815"],"record_date":["20260923","20260923"],"ex_date":["20260924","20260924"],"pay_date":["20260924","20260924"],"imp_ann_date":["20260917","20260917"]}`。
- 官方覆盖与限制 权限：起始时间2000-01-01，单次查询返回2000行，每日20点~21点更新，用户需要至少2000积分才可以调取，具体请参阅 积分获取办法。
- [官网规格](https://tushare.pro/document/2?doc_id=103)

### stk_holdernumber

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（TS股票代码）；`ann_date` str 可选（公告日期）；`enddate` str 可选（截止日期）；`start_date` str 可选（公告开始日期）；`end_date` str 可选（公告结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ"}`。
- 出参 `ts_code`、`ann_date`、`end_date`、`holder_num`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"ann_date":["20260327","20261024"],"end_date":["20260327","20260930"]}`。
- 官方覆盖与限制 限量：单次最大3000,总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=166)

### top10_holders

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 必填（TS代码）；`period` str 可选（报告期（YYYYMMDD格式，一般为每个季度最后一天））；`ann_date` str 可选（公告日期）；`start_date` str 可选（报告期开始日期）；`end_date` str 可选（报告期结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ"}`。
- 出参 `ts_code`、`ann_date`、`end_date`、`holder_name`、`hold_amount`、`hold_ratio`、`hold_float_ratio`、`hold_change`、`holder_type`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按已核实的公告日 ann_date 使用，end_date 为报告期；缺公告日时另取发布证据。
- 样本日期 `{"ann_date":["20261024","20261024"],"end_date":["20260930","20260930"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=61)

### top10_floatholders

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 必填（TS代码）；`period` str 可选（报告期（YYYYMMDD格式，一般为每个季度最后一天））；`ann_date` str 可选（公告日期）；`start_date` str 可选（报告期开始日期）；`end_date` str 可选（报告期结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ"}`。
- 出参 `ts_code`、`ann_date`、`end_date`、`holder_name`、`hold_amount`、`hold_ratio`、`hold_float_ratio`、`hold_change`、`holder_type`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按已核实的公告日 ann_date 使用，end_date 为报告期；缺公告日时另取发布证据。
- 样本日期 `{"ann_date":["20261024","20261024"],"end_date":["20260930","20260930"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=62)

### repurchase

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ann_date` str 可选（公告日期（任意填参数，如果都不填，单次默认返回2000条））；`start_date` str 可选（公告开始日期）；`end_date` str 可选（公告结束日期）；`ts_code` str 待核（样本传入；独立生效看分页或筛选回执。）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"ts_code":"600519.SH","start_date":"20200101","end_date":"20261127","limit":5}`。
- 出参 `ts_code`、`ann_date`、`end_date`、`proc`、`exp_date`、`vol`、`amount`、`high_limit`、`low_limit`。
- 分页与上限 `{"documented_max_rows":[],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"ann_date":["20260204","20260528"],"end_date":["20260131","20260527"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=124)

### share_float

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 必填（TS股票代码(ts_code和ann_date必填一项)）；`ann_date` str 可选（公告日期（日期格式：YYYYMMDD，下同））；`float_date` str 可选（解禁日期）；`start_date` str 可选（解禁开始日期）；`end_date` str 可选（解禁结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ"}`。
- 出参 `ts_code`、`ann_date`、`float_date`、`float_share`、`float_ratio`、`holder_name`、`share_type`。
- 分页与上限 `{"documented_max_rows":[6000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"ann_date":["20140108","20150520"],"float_date":["20160523","20180521"]}`。
- 官方覆盖与限制 限量：单次最大6000条，总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=160)

### pledge_stat

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（股票代码）；`end_date` str 可选（截止日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ"}`。
- 出参 `ts_code`、`end_date`、`pledge_count`、`unrest_pledge`、`rest_pledge`、`total_share`、`pledge_ratio`。
- 分页与上限 `{"documented_max_rows":[1000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"end_date":["20261106","20261204"]}`。
- 官方覆盖与限制 限量：单次最大1000。
- [官网规格](https://tushare.pro/document/2?doc_id=110)

### stk_holdertrade

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（TS股票代码）；`ann_date` str 可选（公告日期）；`start_date` str 可选（公告开始日期）；`end_date` str 可选（公告结束日期）；`trade_type` str 可选（交易类型IN增持DE减持）；`holder_type` str 可选（股东类型C公司P个人G高管）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ"}`。
- 出参 `ts_code`、`ann_date`、`holder_name`、`holder_type`、`in_de`、`change_vol`、`change_ratio`、`after_share`、`after_ratio`、`avg_price`、`total_share`。
- 分页与上限 `{"documented_max_rows":[3000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"ann_date":["20240123","20260709"]}`。
- 官方覆盖与限制 限量：单次最大提取3000行记录，总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=175)

### index_classify_SW2021

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `index_code` str 可选（指数代码）；`level` str 可选（行业分级（L1/L2/L3））；`parent_code` str 可选（父级代码（一级为0））；`src` str 可选（指数来源（SW2014：申万2014年版本，SW2021：申万2021年版本））；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"level":"L1","src":"SW2021"}`。
- 出参 `index_code`、`industry_name`、`level`、`industry_code`、`is_pub`、`parent_code`、`src`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- [官网规格](https://tushare.pro/document/2?doc_id=181)

### index_member_all

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 1 行
- 入参 `l1_code` str 可选（一级行业代码）；`l2_code` str 可选（二级行业代码）；`l3_code` str 可选（三级行业代码）；`ts_code` str 可选（股票代码）；`is_new` str 可选（是否最新（默认为“Y是”））；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ"}`。
- 出参 `l1_code`、`l1_name`、`l2_code`、`l2_name`、`l3_code`、`l3_name`、`ts_code`、`name`、`in_date`、`out_date`、`is_new`。
- 分页与上限 `{"documented_max_rows":[2000],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 in_date <= signal_date < out_date，空 out_date 仍有效。分别取历史与当前组然后按区间拼接；生效日不是公告日。 000001.SZ 当前组 1 行，is_new=N 为 0 行；历史需扩大样本。
- 样本日期 `{"in_date":["19910403","19910403"]}`。
- 官方覆盖与限制 限量：单次最大2000行，总量不限制。
- 补充实测 `[{"params":{"l1_code":"801780.SI","is_new":"N","limit":5},"code":0,"rows":0}]`。
- [官网规格](https://tushare.pro/document/2?doc_id=335)

### ci_index_member

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 1 行
- 入参 `l1_code` str 可选（一级行业代码）；`l2_code` str 可选（二级行业代码）；`l3_code` str 可选（三级行业代码）；`ts_code` str 可选（股票代码）；`is_new` str 可选（是否最新（默认为“Y是”））；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ"}`。
- 出参 `l1_code`、`l1_name`、`l2_code`、`l2_name`、`l3_code`、`l3_name`、`ts_code`、`name`、`in_date`、`out_date`、`is_new`。
- 分页与上限 `{"documented_max_rows":[5000],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 in_date <= signal_date < out_date，空 out_date 仍有效。分别取历史与当前组然后按区间拼接；生效日不是公告日。 000001.SZ 当前组 1 行，is_new=N 为 0 行；历史需扩大样本。
- 样本日期 `{"in_date":["20191202","20191202"]}`。
- 官方覆盖与限制 限量：单次最大5000行，总量不限制。
- 补充实测 `[{"params":{"l1_code":"CI005021.CI","is_new":"N","limit":5},"code":0,"rows":0}]`。
- [官网规格](https://tushare.pro/document/2?doc_id=373)

### sw_daily

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（行业代码）；`trade_date` str 可选（交易日期）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"801780.SI","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`name`、`open`、`low`、`high`、`close`、`change`、`pct_change`、`vol`、`amount`、`pe`、`pb`、`float_mv`、`total_mv`。
- 分页与上限 `{"documented_max_rows":[4000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 trade_date 是市场统计日期，周期特征在该周期完成后才可使用。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- 官方覆盖与限制 限量：单次最大4000行数据，可通过指数代码和日期参数循环提取，5000积分可调取，交易日18:30 更新。
- [官网规格](https://tushare.pro/document/2?doc_id=327)

### ci_daily

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（行业代码）；`trade_date` str 可选（交易日期（YYYYMMDD格式，下同））；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"CI005021.CI","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`open`、`low`、`high`、`close`、`pre_close`、`change`、`pct_change`、`vol`、`amount`。
- 分页与上限 `{"documented_max_rows":[4000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 trade_date 是市场统计日期，周期特征在该周期完成后才可使用。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- 官方覆盖与限制 限量：单次最大4000条，可循环提取。
- [官网规格](https://tushare.pro/document/2?doc_id=308)

### index_basic

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（TS指数代码）；`symbol` str 可选（指数代码，支持多值输入，如000300,000001）；`name` str 可选（指数简称）；`market` str 可选（交易所或服务商(默认SSE，详见下方说明)）；`publisher` str 可选（发布商）；`category` str 可选（指数类别）；`ts_code` str 必填（TS代码）；`name` str 必填（简称）；`fullname` str 可选（指数全称）；`market` str 必填（市场）；`publisher` str 必填（发布方）；`index_type` str 可选（指数风格）；`category` str 必填（指数类别）；`base_date` str 必填（基期）；`base_point` float 必填（基点）；`list_date` str 必填（发布日期）；`weight_rule` str 可选（加权方式）；`desc` str 可选（描述）；`exp_date` str 可选（终止日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"market":"SSE"}`。
- 出参 `ts_code`、`name`、`market`、`publisher`、`category`、`base_date`、`base_point`、`list_date`。
- 分页与上限 `{"documented_max_rows":[8000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 基于主档快照及有效期重建。股票历史池须分 L/D/P 收集并结合 list_date、delist_date 与更名区间。
- 样本日期 `{"base_date":["19901219","19930430"],"list_date":["19910715","19930503"]}`。
- 官方覆盖与限制 描述：获取指数基础信息，数据起始时间1990-01-01，每天18点更新，2000积分起，单次返回8000行。
- [官网规格](https://tushare.pro/document/2?doc_id=94)

### index_daily

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 必填（指数代码，来源 指数基础信息接口）；`trade_date` str 可选（交易日期 （日期格式：YYYYMMDD，下同））；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`ts_code` str 必填（TS指数代码）；`trade_date` str 必填（交易日）；`close` float 必填（收盘点位）；`open` float 必填（开盘点位）；`high` float 必填（最高点位）；`low` float 必填（最低点位）；`pre_close` float 必填（昨日收盘点）；`change` float 必填（涨跌点）；`pct_chg` float 必填（涨跌幅（%））；`vol` float 必填（成交量（手））；`amount` float 必填（成交额（千元））；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000300.SH","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`close`、`open`、`high`、`low`、`pre_close`、`change`、`pct_chg`、`vol`、`amount`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 trade_date 是市场统计日期，周期特征在该周期完成后才可使用。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=95)

### index_dailybasic

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `trade_date` str 可选（交易日期 （格式：YYYYMMDD，比如20181018，下同））；`ts_code` str 可选（TS代码）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000300.SH","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`total_mv`、`float_mv`、`total_share`、`float_share`、`free_share`、`turnover_rate`、`turnover_rate_f`、`pe`、`pe_ttm`、`pb`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[{"params":{"ts_code":"000001.SH","start_date":"20040101","end_date":"20261127","limit":3001},"rows":3000,"code":0}]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- 官方覆盖与限制 数据历史：从2004年1月开始提供。
- [官网规格](https://tushare.pro/document/2?doc_id=128)

### index_weight

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `index_code` str 必填（指数代码，来源 指数基础信息接口）；`trade_date` str 可选（交易日期（格式YYYYMMDD，下同））；`start_date` str 可选（开始交易日期（格式YYYYMMDD，下同））；`end_date` str 可选（结束交易日期（格式YYYYMMDD，下同））；`index_code` str 必填（指数代码）；`con_code` str 必填（成分代码）；`trade_date` str 必填（交易日期）；`weight` float 必填（权重）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"index_code":"399300.SZ","start_date":"20260801","end_date":"20260831","limit":5}`。
- 出参 `index_code`、`con_code`、`trade_date`、`weight`。
- 分页与上限 `{"documented_max_rows":[],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 月度成分权重快照；务必绑定发布时间，禁止向前填充。
- 样本日期 `{"trade_date":["20260831","20260831"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=96)

### fund_basic_E

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（基金代码）；`market` str 可选（交易市场: E场内 O场外（默认E））；`status` str 可选（存续状态 D摘牌/已到期 I发行 L已上市/存续中）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"market":"E","status":"L"}`。
- 出参 `ts_code`、`name`、`management`、`custodian`、`fund_type`、`found_date`、`due_date`、`list_date`、`issue_date`、`delist_date`、`issue_amount`、`m_fee`、`c_fee`、`duration_year`、`p_value`、`min_amount`、`exp_return`、`benchmark`、`status`、`invest_type`、`type`、`trustee`、`purc_startdate`、`redm_startdate`、`market`。
- 分页与上限 `{"documented_max_rows":[15000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 基于主档快照及有效期重建。股票历史池须分 L/D/P 收集并结合 list_date、delist_date 与更名区间。
- 样本日期 `{"found_date":["20261124","20261204"],"list_date":["20261203","20261204"],"issue_date":["20260824","20261012"]}`。
- 官方覆盖与限制 积分：用户需要2000积分才可以调取，单次最大可以提取15000条数据，5000积分以上权限更高，具体请参阅 积分获取办法。
- [官网规格](https://tushare.pro/document/2?doc_id=19)

### etf_basic

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 1 行
- 入参 `ts_code` str 可选（ETF代码（带.SZ/.SH后缀的6位数字，如：159526.SZ））；`index_code` str 可选（跟踪指数代码）；`list_date` str 可选（上市日期（格式：YYYYMMDD））；`list_status` str 可选（上市状态（L上市 D退市 P待上市））；`exchange` str 可选（交易所（SH上交所 SZ深交所））；`mgr` str 可选（管理人（简称，e.g.华夏基金)）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"510300.SH"}`。
- 出参 `ts_code`、`csname`、`extname`、`cname`、`index_code`、`index_name`、`setup_date`、`list_date`、`list_status`、`exchange`、`mgr_name`、`custod_name`、`mgt_fee`、`etf_type`。
- 分页与上限 `{"documented_max_rows":[5000],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 基于主档快照及有效期重建。股票历史池须分 L/D/P 收集并结合 list_date、delist_date 与更名区间。
- 样本日期 `{"setup_date":["20120504","20120504"],"list_date":["20120528","20120528"]}`。
- 官方覆盖与限制 限量：单次请求最大放回5000条数据（当前ETF总数未超过2000）。
- [官网规格](https://tushare.pro/document/2?doc_id=385)

### fund_daily

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（基金代码）；`trade_date` str 可选（交易日期(YYYYMMDD格式，下同)）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"510300.SH","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`pre_close`、`open`、`high`、`low`、`close`、`change`、`pct_chg`、`vol`、`amount`。
- 分页与上限 `{"documented_max_rows":[5000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 trade_date 是市场统计日期，周期特征在该周期完成后才可使用。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- 官方覆盖与限制 描述：开始于2000-01-03，获取ETF行情每日收盘后成交数据，历史超过10年；限量：单次最大5000行记录，可以根据ETF代码和日期循环获取历史，总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=127)

### fund_adj

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（TS基金代码（支持多只基金输入））；`trade_date` str 可选（交易日期（格式：yyyymmdd，下同））；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`offset` str 可选（开始行数）；`limit` str 可选（最大行数）。样本 `{"limit":5,"ts_code":"510300.SH","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`adj_factor`。
- 分页与上限 `{"documented_max_rows":[2000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 因子可随公司行动或口径变化；跨源先统一归一化日期，禁止直接混用累计值。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- 官方覆盖与限制 限量：单次最大提取2000行记录，可循环提取，数据总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=199)

### fund_nav

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（TS基金代码 （二选一））；`nav_date` str 可选（净值日期 （二选一））；`market` str 可选（E场内 O场外）；`start_date` str 可选（净值开始日期）；`end_date` str 可选（净值结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"510300.SH","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`ann_date`、`nav_date`、`unit_nav`、`accum_nav`、`accum_div`、`net_asset`、`adj_nav`、`update_flag`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 ann_date 是可见性依据，nav_date 是净值所属日。
- 样本日期 `{"ann_date":["20261123","20261127"],"nav_date":["20261123","20261127"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=119)

### fund_div

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ann_date` str 可选（公告日（以下参数四选一））；`ex_date` str 可选（除息日）；`pay_date` str 可选（派息日）；`ts_code` str 可选（基金代码）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"510300.SH"}`。
- 出参 `ts_code`、`ann_date`、`imp_anndate`、`base_date`、`div_proc`、`record_date`、`ex_date`、`pay_date`、`earpay_date`、`net_ex_date`、`div_cash`、`base_unit`、`ear_distr`、`ear_amount`、`account_date`、`base_year`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 公告与实施进度按 ann_date/imp_ann_date，权益、除权和现金到账分别核对 record_date/ex_date/pay_date。
- 样本日期 `{"ann_date":["20121212","20170117"],"base_date":["20121203","20161231"],"record_date":["20121217","20170120"],"ex_date":["20121218","20170123"],"pay_date":["20121224","20170126"],"net_ex_date":["20121218","20170123"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=120)

### fund_share

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（TS基金代码）；`trade_date` str 可选（交易日期）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`market` str 可选（市场代码（SH上交所 ，SZ深交所，O场外））；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"510300.SH","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`fd_share`、`fund_type`、`market`。
- 分页与上限 `{"documented_max_rows":[2000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- 官方覆盖与限制 限量：单次最大提取2000行数据。
- [官网规格](https://tushare.pro/document/2?doc_id=207)

### fund_portfolio

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（基金代码 (ts_code,ann_date,period至少输入一个参数)）；`symbol` str 可选（股票代码）；`ann_date` str 可选（公告日期（YYYYMMDD格式））；`period` str 可选（季度（每个季度最后一天的日期，比如20131231表示2013年年报））；`start_date` str 可选（报告期开始日期（YYYYMMDD格式））；`end_date` str 可选（报告期结束日期（YYYYMMDD格式））；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"510300.SH","period":"20260630"}`。
- 出参 `ts_code`、`ann_date`、`end_date`、`symbol`、`mkv`、`amount`、`stk_mkv_ratio`、`stk_float_ratio`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按已核实的公告日 ann_date 使用，end_date 为报告期；缺公告日时另取发布证据。
- 样本日期 `{"ann_date":["20260721","20260721"],"end_date":["20260630","20260630"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=121)

### cb_basic

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 1 行
- 入参 `ts_code` str 可选（转债代码）；`list_date` str 可选（上市日期）；`exchange` str 可选（上市交易所）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"110077.SH"}`。
- 出参 `ts_code`、`bond_full_name`、`bond_short_name`、`cb_type`、`cb_code`、`stk_code`、`stk_short_name`、`maturity`、`par`、`issue_price`、`issue_size`、`remain_size`、`value_date`、`maturity_date`、`rate_type`、`coupon_rate`、`add_rate`、`pay_per_year`、`list_date`、`delist_date`、`exchange`、`conv_start_date`、`conv_end_date`、`conv_stop_date`、`first_conv_price`、`conv_price`、`rate_clause`。
- 分页与上限 `{"documented_max_rows":[],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 基于主档快照及有效期重建。股票历史池须分 L/D/P 收集并结合 list_date、delist_date 与更名区间。
- 样本日期 `{"value_date":["20201120","20201120"],"maturity_date":["20261120","20261120"],"list_date":["20201217","20201217"],"delist_date":["20261120","20261120"],"conv_start_date":["20210526","20210526"],"conv_end_date":["20261119","20261119"],"conv_stop_date":["20261120","20261120"]}`。
- 官方覆盖与限制 限量：单次最大2000，总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=185)

### cb_issue

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 1 行
- 入参 `ts_code` str 可选（TS代码）；`ann_date` str 可选（发行公告日）；`start_date` str 可选（公告开始日期）；`end_date` str 可选（公告结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"110077.SH"}`。
- 出参 `ts_code`、`ann_date`、`res_ann_date`、`plan_issue_size`、`issue_size`、`issue_price`、`issue_type`、`onl_code`、`onl_name`、`onl_date`、`onl_size`、`onl_pch_vol`、`onl_pch_num`、`onl_pch_excess`、`shd_ration_code`、`shd_ration_name`、`shd_ration_date`、`shd_ration_record_date`、`shd_ration_pay_date`、`shd_ration_price`、`shd_ration_ratio`、`shd_ration_size`、`offl_size`。
- 分页与上限 `{"documented_max_rows":[],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"ann_date":["20201118","20201118"],"res_ann_date":["20201126","20201126"],"onl_date":["20201120","20201120"],"shd_ration_date":["20201120","20201120"],"shd_ration_record_date":["20201119","20201119"],"shd_ration_pay_date":["20201120","20201120"]}`。
- 官方覆盖与限制 限量：单次最大2000，可多次提取，总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=186)

### cb_call

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（转债代码，支持多值输入）；`ann_date` str 可选（公告日期(YYYYMMDD格式，下同)）；`start_date` str 可选（公告开始日期）；`end_date` str 可选（公告结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"110077.SH"}`。
- 出参 `ts_code`、`call_type`、`is_call`、`ann_date`、`call_date`、`call_price`、`call_price_tax`、`call_vol`、`call_amount`、`payment_date`、`call_reg_date`。
- 分页与上限 `{"documented_max_rows":[2000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"ann_date":["20240622","20261020"],"call_date":["20261120","20261120"],"payment_date":["20261120","20261120"],"call_reg_date":["20261119","20261119"]}`。
- 官方覆盖与限制 限量：单次最大2000条数据，可以根据日期循环提取，本接口需5000积分。
- [官网规格](https://tushare.pro/document/2?doc_id=269)

### cb_rate

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 必填（转债代码，支持多值输入）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"110077.SH"}`。
- 出参 `ts_code`。
- 显式字段投影 `{"ts_code":"110077.SH","limit":5} fields=ts_code,rating_date,rating,comp_name,org_name` → `ts_code`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"same_first_row","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。 默认字段仅 ts_code；评级字段单独通过 fields 探测。
- 官方覆盖与限制 限量：单次最大2000，总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=305)

### cb_price_chg

`POST https://api.tushare.pro/` · **denied_40203** · HTTP 200 · 样本 — 行
- 入参 `ts_code` str 必填（转债代码，支持多值输入）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"110077.SH"}`。
- 出参 —。
- 分页与上限 `{"documented_max_rows":[],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。 抱歉，您没有接口(cb_price_chg)访问权限，权限的具体详情访问：[redacted]
- 官方覆盖与限制 限量：单次最大2000，总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=246)

### cb_share

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 必填（转债代码，支持多值输入）；`ann_date` str 必填（公告日期（YYYYMMDD格式，下同））；`start_date` str 可选（公告开始日期）；`end_date` str 可选（公告结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"110077.SH"}`。
- 出参 `ts_code`、`bond_short_name`、`publish_date`、`end_date`、`issue_size`、`convert_price_initial`、`convert_price`、`convert_val`、`convert_vol`、`convert_ratio`、`acc_convert_val`、`acc_convert_vol`、`acc_convert_ratio`、`remain_size`、`total_shares`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"publish_date":["20261113","20261121"],"end_date":["20261113","20261119"]}`。
- 官方覆盖与限制 限量：单次最大2000，总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=247)

### cb_daily

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（TS代码）；`trade_date` str 可选（交易日期(YYYYMMDD格式，下同)）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"ts_code":"110077.SH","start_date":"20230101","end_date":"20230131","limit":5}`。
- 出参 `ts_code`、`trade_date`、`pre_close`、`open`、`high`、`low`、`close`、`change`、`pct_chg`、`vol`、`amount`。
- 分页与上限 `{"documented_max_rows":[2000],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 trade_date 是市场统计日期，周期特征在该周期完成后才可使用。 110077.SH 在 2026-11 窗口无行，2023-01 或 20261127 全市场单日查询有数据。
- 样本日期 `{"trade_date":["20230118","20230131"]}`。
- 官方覆盖与限制 限量：单次最大2000条，可多次提取，总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=187)

### margin

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `trade_date` str 可选（交易日期（格式：YYYYMMDD，下同））；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`exchange_id` str 可选（交易所代码（SSE上交所SZSE深交所BSE北交所））；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"start_date":"20261123","end_date":"20261127"}`。
- 出参 `trade_date`、`exchange_id`、`rzye`、`rzmre`、`rzche`、`rqye`、`rqmcl`、`rzrqye`、`rqyl`。
- 分页与上限 `{"documented_max_rows":[4000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 trade_date 为统计日；样本未确认盘中可见性，北向历史需分披露制度核对。
- 样本日期 `{"trade_date":["20261126","20261127"]}`。
- 官方覆盖与限制 限量：单次请求最大返回4000行数据，可根据日期循环。
- [官网规格](https://tushare.pro/document/2?doc_id=58)

### moneyflow_hsgt

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `trade_date` str 待核（YYYYMMDD；单日筛选）；`start_date` str 待核（YYYYMMDD；区间起点）；`end_date` str 待核（YYYYMMDD；区间终点）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"start_date":"20261123","end_date":"20261127"}`。
- 出参 `trade_date`、`ggt_ss`、`ggt_sz`、`hgt`、`sgt`、`north_money`、`south_money`。
- 分页与上限 `{"documented_max_rows":[300],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[{"params":{"start_date":"20200101","end_date":"20261127","limit":301},"rows":300,"code":0}]}`。
- 时点与边界 trade_date 为统计日；样本未确认盘中可见性，北向历史需分披露制度核对。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- [官网规格](https://github.com/waditu-tushare/skills/blob/master/tushare-data/references/%E6%95%B0%E6%8D%AE%E6%8E%A5%E5%8F%A3.md)

### margin_detail

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `trade_date` str 可选（交易日期（格式：YYYYMMDD，下同））；`ts_code` str 可选（TS代码）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","start_date":"20261123","end_date":"20261127"}`。
- 出参 `trade_date`、`ts_code`、`rzye`、`rqye`、`rzmre`、`rqyl`、`rzche`、`rqchl`、`rqmcl`、`rzrqye`。
- 分页与上限 `{"documented_max_rows":[6000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 trade_date 为统计日；样本未确认盘中可见性，北向历史需分披露制度核对。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- 官方覆盖与限制 限量：单次请求最大返回6000行数据，可根据日期循环。
- [官网规格](https://tushare.pro/document/2?doc_id=59)

### hk_hold

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 4 行
- 入参 `ts_code` str 待核（股票代码）；`trade_date` str 待核（交易日 YYYYMMDD）；`start_date` str 待核（区间起点 YYYYMMDD）；`end_date` str 待核（区间终点 YYYYMMDD）；`exchange` str 待核（SH/SZ/HK；SH 样本返回 0 行。）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"ts_code":"000001.SZ","start_date":"20240701","end_date":"20240705","limit":5}`。
- 出参 `code`、`trade_date`、`ts_code`、`name`、`vol`、`ratio`、`exchange`。
- 分页与上限 `{"documented_max_rows":[],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 trade_date 为统计日；样本未确认盘中可见性，北向历史需分披露制度核对。 000001.SZ 2026-11 窗口无行，2024-07 单票及 2026-07 全市场截面有数据。
- 样本日期 `{"trade_date":["20240702","20240705"]}`。
- [官网规格](https://github.com/waditu-tushare/skills/blob/master/tushare-data/references/%E6%95%B0%E6%8D%AE%E6%8E%A5%E5%8F%A3.md)

### top_list

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `trade_date` str 必填（交易日期）；`ts_code` str 可选（股票代码）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"trade_date":"20261127"}`。
- 出参 `trade_date`、`ts_code`、`name`、`close`、`pct_change`、`turnover_rate`、`amount`、`l_sell`、`l_buy`、`l_amount`、`net_amount`、`net_rate`、`amount_rate`、`float_values`、`reason`。
- 分页与上限 `{"documented_max_rows":[10000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 trade_date 为统计日；样本未确认盘中可见性，北向历史需分披露制度核对。
- 样本日期 `{"trade_date":["20261127","20261127"]}`。
- 官方覆盖与限制 数据历史： 2005年至今；限量：单次请求返回最大10000行数据，可通过参数循环获取全部历史。
- [官网规格](https://tushare.pro/document/2?doc_id=106)

### top_inst

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `trade_date` str 必填（交易日期）；`ts_code` str 可选（TS代码）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"trade_date":"20261127"}`。
- 出参 `trade_date`、`ts_code`、`exalter`、`buy`、`buy_rate`、`sell`、`sell_rate`、`net_buy`、`side`、`reason`。
- 分页与上限 `{"documented_max_rows":[10000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 trade_date 为统计日；样本未确认盘中可见性，北向历史需分披露制度核对。
- 样本日期 `{"trade_date":["20261127","20261127"]}`。
- 官方覆盖与限制 限量：单次请求最大返回10000行数据，可根据参数循环获取全部历史。
- [官网规格](https://tushare.pro/document/2?doc_id=107)

### stk_auction

`POST https://api.tushare.pro/` · **denied_40203** · HTTP 200 · 样本 — 行
- 入参 `ts_code` str 可选（股票代码）；`trade_date` str 可选（交易日期（YYYYMMDD格式，下同)）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"trade_date":"20261127"}`。
- 出参 —。
- 分页与上限 `{"documented_max_rows":[8000],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。 抱歉，您没有接口(stk_auction)访问权限，权限的具体详情访问：[redacted]
- 官方覆盖与限制 本接口历史数据开始于2025年1月16日；限量：单次最大返回8000行数据，可根据日期或代码循环获取历史。
- [官网规格](https://tushare.pro/document/2?doc_id=369)

### stk_mins

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 必填（股票代码，e.g. 600000.SH）；`freq` str 必填（分钟频度（1min/5min/15min/30min/60min））；`start_date` datetime 可选（开始日期 格式：2023-08-25 09:00:00）；`end_date` datetime 可选（结束时间 格式：2023-08-25 19:00:00）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","freq":"1min","start_date":"2026-11-27 09:30:00","end_date":"2026-11-27 09:35:00"}`。
- 出参 `ts_code`、`trade_time`、`close`、`open`、`high`、`low`、`vol`、`amount`。
- 分页与上限 `{"documented_max_rows":[8000],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。 本账号 1min 样本非空，5min 返回 40203；其他周期与覆盖按需验证。
- 官方覆盖与限制 描述：获取A股分钟数据，起始时间2010-01-01，支持1min/5min/15min/30min/60min行情，提供Python SDK和 http Restful API两种方式；限量：单次最大8000行数据，每分钟500频次，每天的总量是30万频次，窗口24小时滚动刷新。
- 补充实测 `[{"params":{"ts_code":"000001.SZ","freq":"5min","start_date":"2026-11-27 09:30:00","end_date":"2026-11-27 10:00:00","limit":5},"code":40203,"rows":null}]`。
- [官网规格](https://tushare.pro/document/2?doc_id=370)

### broker_recommend

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `month` str 必填（月度（YYYYMM））；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"month":"202611"}`。
- 出参 `month`、`broker`、`ts_code`、`name`。
- 分页与上限 `{"documented_max_rows":[1000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。 有样本权限；全市场历史覆盖和上限未验收。
- 样本日期 `{"month":["202611","202611"]}`。
- 官方覆盖与限制 限量：单次最大1000行数据，可循环提取。
- [官网规格](https://tushare.pro/document/2?doc_id=267)

### report_rc

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（股票代码）；`report_date` str 可选（报告日期）；`start_date` str 可选（报告开始日期）；`end_date` str 可选（报告结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"000001.SZ","start_date":"20241101","end_date":"20251231"}`。
- 出参 `ts_code`、`name`、`report_date`、`report_title`、`report_type`、`classify`、`org_name`、`author_name`、`quarter`、`op_rt`、`op_pr`、`tp`、`np`、`eps`、`pe`、`rd`、`roe`、`ev_ebitda`、`rating`、`max_price`、`min_price`。
- 分页与上限 `{"documented_max_rows":[3000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。 有样本权限；全市场历史覆盖和上限未验收。
- 样本日期 `{"report_date":["20251028","20251215"],"quarter":["2025Q4","2027Q4"]}`。
- 官方覆盖与限制 限量：单次最大3000条，可分页和循环提取所有数据。
- [官网规格](https://tushare.pro/document/2?doc_id=292)

### fut_basic

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `exchange` str 必填（交易所代码 CFFEX-中金所 DCE-大商所 CZCE-郑商所 SHFE-上期所 INE-上海国际能源交易中心 GFEX-广州期货交易所）；`fut_type` str 可选（合约类型 (1 普通合约 2主力与连续合约 默认取全部)）；`fut_code` str 可选（标准合约代码，如白银AG、AP鲜苹果等）；`list_date` str 可选（上市开始日期(格式YYYYMMDD，从某日开始以来所有合约））；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"exchange":"CFFEX","fut_type":"1"}`。
- 出参 `ts_code`、`symbol`、`exchange`、`name`、`fut_code`、`multiplier`、`trade_unit`、`per_unit`、`quote_unit`、`quote_unit_desc`、`d_mode_desc`、`list_date`、`delist_date`、`d_month`、`last_ddate`。
- 分页与上限 `{"documented_max_rows":[10000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"list_date":["20150518","20250324"],"delist_date":["20150717","20250516"]}`。
- 官方覆盖与限制 限量：单次最大10000。
- [官网规格](https://tushare.pro/document/2?doc_id=135)

### fut_daily

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `trade_date` str 可选（交易日期(YYYYMMDD格式，下同)）；`ts_code` str 可选（合约代码）；`exchange` str 可选（交易所代码）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"IF2612.CFX","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`pre_close`、`pre_settle`、`open`、`high`、`low`、`close`、`settle`、`change1`、`change2`、`vol`、`amount`、`oi`、`oi_chg`。
- 分页与上限 `{"documented_max_rows":[2000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- 官方覆盖与限制 描述：期货日线行情数据，数据起始时间：1995-04-17；限量：单次最大2000条，总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=138)

### opt_basic

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（TS期权代码）；`exchange` str 可选（交易所代码 （包括上交所SSE等 交易所 ））；`list_date` str 可选（上市交易日）；`opt_code` str 可选（标准合约代码，OP+期货合约TS_CODE，如棕榈油2207合约，输入OPP2207.DCE）；`call_put` str 可选（期权类型）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"exchange":"SSE"}`。
- 出参 `ts_code`、`symbol`、`exchange`、`name`、`per_unit`、`opt_code`、`opt_type`、`call_put`、`exercise_type`、`exercise_price`、`opt_multiplier`、`s_month`、`maturity_date`、`list_price`、`list_date`、`delist_date`、`last_edate`、`last_ddate`、`quote_unit`、`min_price_chg`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"maturity_date":["20270623","20270623"],"list_date":["20261202","20261202"],"delist_date":["20270623","20270623"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=158)

### shibor

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `date` str 可选（日期 (日期输入格式：YYYYMMDD，下同)）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"start_date":"20261123","end_date":"20261127"}`。
- 出参 `date`、`on`、`1w`、`2w`、`1m`、`3m`、`6m`、`9m`、`1y`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 官方覆盖与限制 限量：单次最大2000，总量不限制，可通过设置开始和结束日期分段获取。
- [官网规格](https://tushare.pro/document/2?doc_id=149)

### yc_cb

`POST https://api.tushare.pro/` · **denied_40203** · HTTP 200 · 样本 — 行
- 入参 `ts_code` str 可选（收益率曲线编码：1001.CB-国债收益率曲线）；`curve_type` str 可选（曲线类型：0-到期，1-即期）；`trade_date` str 可选（交易日期）；`start_date` str 可选（查询起始日期）；`end_date` str 可选（查询结束日期）；`curve_term` float 可选（期限）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"1001.CB","start_date":"20261123","end_date":"20261127"}`。
- 出参 —。
- 分页与上限 `{"documented_max_rows":[],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。 抱歉，您没有接口(yc_cb)访问权限，权限的具体详情访问：[redacted]
- 官方覆盖与限制 限量：单次最大2000，总量不限制，可循环提取。
- [官网规格](https://tushare.pro/document/2?doc_id=201)

### hk_daily

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（股票代码）；`trade_date` str 可选（交易日期）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"00700.HK","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`open`、`high`、`low`、`close`、`pre_close`、`change`、`pct_chg`、`vol`、`amount`。
- 分页与上限 `{"documented_max_rows":[5000],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 trade_date 是市场统计日期，周期特征在该周期完成后才可使用。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- 官方覆盖与限制 限量：单次最大提取5000行记录，可多次提取，总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=192)

### us_daily

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 4 行
- 入参 `ts_code` str 可选（股票代码（e.g. AAPL））；`trade_date` str 可选（交易日期（YYYYMMDD））；`start_date` str 可选（开始日期（YYYYMMDD））；`end_date` str 可选（结束日期（YYYYMMDD））；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"AAPL","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`close`、`open`、`high`、`low`、`pre_close`、`pct_change`、`vol`、`amount`、`vwap`。
- 分页与上限 `{"documented_max_rows":[6000],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 trade_date 是市场统计日期，周期特征在该周期完成后才可使用。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- 官方覆盖与限制 限量：单次最大6000行数据，可根据日期参数循环提取，开通正式权限后也可支持分页提取全部历史。
- [官网规格](https://tushare.pro/document/2?doc_id=254)

### block_trade

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（TS代码（股票代码和日期至少输入一个参数））；`trade_date` str 可选（交易日期（格式：YYYYMMDD，下同））；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"trade_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`price`、`vol`、`amount`、`buyer`、`seller`。
- 分页与上限 `{"documented_max_rows":[1000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"trade_date":["20261127","20261127"]}`。
- 官方覆盖与限制 限量：单次最大1000条，总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=161)

### stock_st

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（股票代码）；`trade_date` str 可选（交易日期（格式：YYYYMMDD下同））；`start_date` str 可选（开始时间）；`end_date` str 可选（结束时间）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"trade_date":"20261127"}`。
- 出参 `ts_code`、`name`、`trade_date`、`type`、`type_name`。
- 分页与上限 `{"documented_max_rows":[1000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"trade_date":["20261127","20261127"]}`。
- 官方覆盖与限制 提示：每天上午9:20更新，单次请求最大返回1000行数据，可循环提取,本接口数据从20000101开始,太早历史无法补齐。
- [官网规格](https://tushare.pro/document/2?doc_id=397)

### stock_hsgt

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（股票代码）；`trade_date` str 可选（交易日期（格式：YYYYMMDD））；`type` str 必填（类型（参考下表））；`start_date` str 可选（开始时间）；`end_date` str 可选（结束时间）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"trade_date":"20261127","type":"HK_SZ"}`。
- 出参 `ts_code`、`trade_date`、`type`、`name`、`type_name`。
- 分页与上限 `{"documented_max_rows":[2000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"trade_date":["20261127","20261127"]}`。
- 官方覆盖与限制 提示：每天上午9:20更新，单次请求最大返回2000行数据，可根据类型循环提取,本接口数据从20250812开始。
- [官网规格](https://tushare.pro/document/2?doc_id=398)

### index_global

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 4 行
- 入参 `ts_code` str 可选（TS指数代码，见下表）；`trade_date` str 可选（交易日期，YYYYMMDD格式，下同）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"SPX","start_date":"20261123","end_date":"20261127"}`。
- 出参 `ts_code`、`trade_date`、`open`、`close`、`high`、`low`、`pre_close`、`change`、`pct_chg`、`swing`、`vol`。
- 分页与上限 `{"documented_max_rows":[4000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- 官方覆盖与限制 限量：单次最大提取4000行情数据，可循环获取，总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=211)

### etf_share_size

`POST https://api.tushare.pro/` · **denied_40203** · HTTP 200 · 样本 — 行
- 入参 `ts_code` str 可选（基金代码 （可从ETF基础信息接口提取））；`trade_date` str 可选（交易日期（YYYYMMDD格式，下同））；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`exchange` str 可选（交易所（SSE上交所 SZSE深交所））；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"ts_code":"510300.SH","start_date":"20261123","end_date":"20261127"}`。
- 出参 —。
- 分页与上限 `{"documented_max_rows":[5000],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。 抱歉，您没有接口(etf_share_size)访问权限，权限的具体详情访问：[redacted]
- 官方覆盖与限制 限量：单次最大5000条，可根据代码或日期循环提取。
- [官网规格](https://tushare.pro/document/2?doc_id=408)

### fund_manager

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 2 行
- 入参 `ts_code` str 可选（基金代码，支持多只基金，逗号分隔）；`ann_date` str 可选（公告日期，格式：YYYYMMDD）；`name` str 可选（基金经理姓名）；`offset` intint 可选（开始行数）；`limit` int 可选（每页行数）。样本 `{"limit":5,"ts_code":"510300.SH"}`。
- 出参 `ts_code`、`ann_date`、`name`、`gender`、`birth_year`、`edu`、`nationality`、`begin_date`、`end_date`、`resume`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"ann_date":["20120328","20120328"],"begin_date":["20120504","20120504"],"end_date":[" ","20150612"]}`。
- 官方覆盖与限制 限量：单次最大5000，支持分页提取数据。
- [官网规格](https://tushare.pro/document/2?doc_id=208)

### fund_company

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5}`。
- 出参 `name`、`shortname`、`province`、`city`、`address`、`phone`、`office`、`website`、`chairman`、`manager`、`reg_capital`、`setup_date`、`end_date`、`employees`、`main_business`、`org_code`、`credit_code`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"setup_date":["19950731","20060508"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=118)

### cn_cpi

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `m` str 可选（月份（YYYYMM，下同），支持多个月份同时输入，逗号分隔）；`start_m` str 可选（开始月份）；`end_m` str 可选（结束月份）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"start_m":"202601","end_m":"202610"}`。
- 出参 `month`、`nt_val`、`nt_yoy`、`nt_mom`、`nt_accu`、`town_val`、`town_yoy`、`town_mom`、`town_accu`、`cnt_val`、`cnt_yoy`、`cnt_mom`、`cnt_accu`。
- 分页与上限 `{"documented_max_rows":[5000],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 月/季为统计期；研究需额外取公布日和历史修订版本。
- 样本日期 `{"month":["202606","202610"]}`。
- 官方覆盖与限制 限量：单次最大5000行，一次可以提取全部数据。
- [官网规格](https://tushare.pro/document/2?doc_id=228)

### cn_ppi

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `m` str 可选（月份（YYYYMM，下同），支持多个月份同时输入，逗号分隔）；`start_m` str 可选（开始月份）；`end_m` str 可选（结束月份）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"start_m":"202601","end_m":"202610"}`。
- 出参 `month`、`ppi_yoy`、`ppi_mp_yoy`、`ppi_mp_qm_yoy`、`ppi_mp_rm_yoy`、`ppi_mp_p_yoy`、`ppi_cg_yoy`、`ppi_cg_f_yoy`、`ppi_cg_c_yoy`、`ppi_cg_adu_yoy`、`ppi_cg_dcg_yoy`、`ppi_mom`、`ppi_mp_mom`、`ppi_mp_qm_mom`、`ppi_mp_rm_mom`、`ppi_mp_p_mom`、`ppi_cg_mom`、`ppi_cg_f_mom`、`ppi_cg_c_mom`、`ppi_cg_adu_mom`、`ppi_cg_dcg_mom`、`ppi_accu`、`ppi_mp_accu`、`ppi_mp_qm_accu`、`ppi_mp_rm_accu`、`ppi_mp_p_accu`、`ppi_cg_accu`、`ppi_cg_f_accu`、`ppi_cg_c_accu`、`ppi_cg_adu_accu`、`ppi_cg_dcg_accu`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 月/季为统计期；研究需额外取公布日和历史修订版本。
- 样本日期 `{"month":["202606","202610"]}`。
- 官方覆盖与限制 限量：单次最大5000，一次可以提取全部数据。
- [官网规格](https://tushare.pro/document/2?doc_id=245)

### cn_pmi

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `m` str 可选（月度（202401表示，2024年1月））；`start_m` str 可选（开始月度）；`end_m` str 可选（结束月度（e.g. fields='month,pmi010000,pmi010400'））；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"start_m":"202601","end_m":"202610"}`。
- 出参 `month`、`pmi010000`、`pmi010100`、`pmi010200`、`pmi010300`、`pmi010400`、`pmi010401`、`pmi010402`、`pmi010403`、`pmi010500`、`pmi010501`、`pmi010502`、`pmi010503`、`pmi010600`、`pmi010601`、`pmi010602`、`pmi010603`、`pmi010700`、`pmi010701`、`pmi010702`、`pmi010703`、`pmi010800`、`pmi010801`、`pmi010802`、`pmi010803`、`pmi010900`、`pmi011000`、`pmi011100`、`pmi011200`、`pmi011300`、`pmi011400`、`pmi011500`、`pmi011600`、`pmi011700`、`pmi011800`、`pmi011900`、`pmi020100`、`pmi020101`、`pmi020102`、`pmi020200`、`pmi020201`、`pmi020202`、`pmi020300`、`pmi020301`、`pmi020302`、`pmi020400`、`pmi020401`、`pmi020402`、`pmi020500`、`pmi020501`、`pmi020502`、`pmi020600`、`pmi020601`、`pmi020602`、`pmi020700`、`pmi020800`、`pmi020900`、`pmi021000`、`pmi030000`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 月/季为统计期；研究需额外取公布日和历史修订版本。
- 样本日期 `{"month":["202606","202610"]}`。
- 官方覆盖与限制 限量：单次最大2000，一次可以提取全部数据。
- [官网规格](https://tushare.pro/document/2?doc_id=325)

### cn_m

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `m` str 可选（月度（202001表示，2020年1月））；`start_m` str 可选（开始月度）；`end_m` str 可选（结束月度）；`fields` str 可选（指定输出字段（e.g. fields='month,m0,m1,m2'））；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"start_m":"202601","end_m":"202610"}`。
- 出参 `month`、`m0`、`m0_yoy`、`m0_mom`、`m1`、`m1_yoy`、`m1_mom`、`m2`、`m2_yoy`、`m2_mom`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 月/季为统计期；研究需额外取公布日和历史修订版本。
- 样本日期 `{"month":["202606","202610"]}`。
- 官方覆盖与限制 限量：单次最大5000，一次可以提取全部数据。
- [官网规格](https://tushare.pro/document/2?doc_id=242)

### cn_sf

`POST https://api.tushare.pro/` · **error** · HTTP 200 · 样本 — 行
- 入参 `limit` int 待核（样本传入；独立生效看分页或筛选回执。）；`start_m` str 待核（样本传入；独立生效看分页或筛选回执。）；`end_m` str 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"start_m":"202601","end_m":"202610"}`。
- 出参 —。
- 分页与上限 `{"documented_max_rows":[],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。 请指定正确的接口名

### cn_gdp

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `q` str 可选（季度（2019Q1表示，2019年第一季度））；`start_q` str 可选（开始季度）；`end_q` str 可选（结束季度）；`fields` str 可选（指定输出字段（e.g. fields='quarter,gdp,gdp_yoy'））；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"start_q":"2025Q1","end_q":"2026Q3"}`。
- 出参 `quarter`、`gdp`、`gdp_yoy`、`pi`、`pi_yoy`、`si`、`si_yoy`、`ti`、`ti_yoy`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 月/季为统计期；研究需额外取公布日和历史修订版本。
- 样本日期 `{"quarter":["2025Q3","2026Q3"]}`。
- 官方覆盖与限制 限量：单次最大10000，一次可以提取全部数据。
- [官网规格](https://tushare.pro/document/2?doc_id=227)

### shibor_lpr

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `date` str 可选（日期 (日期输入格式：YYYYMMDD，下同)）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"start_date":"20260101","end_date":"20261130","limit":5}`。
- 出参 `date`、`1y`、`5y`。
- 分页与上限 `{"documented_max_rows":[4000],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 官方覆盖与限制 限量：月度更新，起始时间2013-10-25，单次最大4000行，总量不限制，可通过设置开始和结束日期分段获取。
- [官网规格](https://tushare.pro/document/2?doc_id=151)

### anns_d

`POST https://api.tushare.pro/` · **denied_40203** · HTTP 200 · 样本 — 行
- 入参 `ts_code` str 可选（股票代码）；`ann_date` str 可选（公告日期（yyyymmdd格式，下同））；`start_date` str 可选（公告开始日期）；`end_date` str 可选（公告结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）；`trade_date` str 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"trade_date":"20261127"}`。
- 出参 —。
- 分页与上限 `{"documented_max_rows":[2000],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。 抱歉，您没有接口(anns_d)访问权限，权限的具体详情访问：[redacted]
- 官方覆盖与限制 描述：获取全量公告数据，开始于1999-01-01, 每2个小时更新一次 ，提供pdf下载URL；限量：单次最大2000条数，可以跟进日期循环获取全量。
- [官网规格](https://tushare.pro/document/2?doc_id=176)

### fina_indicator_vip

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（TS股票代码,e.g. 600001.SH/000001.SZ）；`ann_date` str 可选（公告日期）；`start_date` str 可选（报告期开始日期）；`end_date` str 可选（报告期结束日期）；`period` str 必填（报告期(每个季度最后一天的日期,比如20171231表示年报)）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"period":"20251231"}`。
- 出参 `ts_code`、`ann_date`、`end_date`、`eps`、`dt_eps`、`total_revenue_ps`、`revenue_ps`、`capital_rese_ps`、`surplus_rese_ps`、`undist_profit_ps`、`extra_item`、`profit_dedt`、`gross_margin`、`current_ratio`、`quick_ratio`、`cash_ratio`、`ar_turn`、`ca_turn`、`fa_turn`、`assets_turn`、`op_income`、`ebit`、`ebitda`、`fcff`、`fcfe`、`current_exint`、`noncurrent_exint`、`interestdebt`、`netdebt`、`tangible_asset`、`working_capital`、`networking_capital`、`invest_capital`、`retained_earnings`、`diluted2_eps`、`bps`、`ocfps`、`retainedps`、`cfps`、`ebit_ps`、`fcff_ps`、`fcfe_ps`、`netprofit_margin`、`grossprofit_margin`、`cogs_of_sales`、`expense_of_sales`、`profit_to_gr`、`saleexp_to_gr`、`adminexp_of_gr`、`finaexp_of_gr`、`impai_ttm`、`gc_of_gr`、`op_of_gr`、`ebit_of_gr`、`roe`、`roe_waa`、`roe_dt`、`roa`、`npta`、`roic`、`roe_yearly`、`roa2_yearly`、`debt_to_assets`、`assets_to_eqt`、`dp_assets_to_eqt`、`ca_to_assets`、`nca_to_assets`、`tbassets_to_totalassets`、`int_to_talcap`、`eqt_to_talcapital`、`currentdebt_to_debt`、`longdeb_to_debt`、`ocf_to_shortdebt`、`debt_to_eqt`、`eqt_to_debt`、`eqt_to_interestdebt`、`tangibleasset_to_debt`、`tangasset_to_intdebt`、`tangibleasset_to_netdebt`、`ocf_to_debt`、`turn_days`、`roa_yearly`、`roa_dp`、`fixed_assets`、`profit_to_op`、`q_saleexp_to_gr`、`q_gc_to_gr`、`q_roe`、`q_dt_roe`、`q_npta`、`q_ocf_to_sales`、`basic_eps_yoy`、`dt_eps_yoy`、`cfps_yoy`、`op_yoy`、`ebt_yoy`、`netprofit_yoy`、`dt_netprofit_yoy`、`ocf_yoy`、`roe_yoy`、`bps_yoy`、`assets_yoy`、`eqt_yoy`、`tr_yoy`、`or_yoy`、`q_sales_yoy`、`q_op_qoq`、`equity_yoy`、`update_flag`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 以 ann_date 核验可见性，end_date 为报告期；需要的指标可用 fields 明确指定。
- 样本日期 `{"ann_date":["20260117","20260415"],"end_date":["20251231","20251231"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=79)

### income_vip

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（股票代码）；`ann_date` str 可选（公告日期（YYYYMMDD格式，下同））；`f_ann_date` str 可选（实际公告日期）；`start_date` str 可选（公告日开始日期）；`end_date` str 可选（公告日结束日期）；`period` str 必填（报告期(每个季度最后一天的日期，比如20171231表示年报，20170630半年报，20170930三季报)）；`report_type` str 可选（报告类型，参考文档最下方说明）；`comp_type` str 可选（公司类型（1一般工商业2银行3保险4证券7多元金融））；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"period":"20251231"}`。
- 出参 `ts_code`、`ann_date`、`f_ann_date`、`end_date`、`report_type`、`comp_type`、`end_type`、`basic_eps`、`diluted_eps`、`total_revenue`、`revenue`、`int_income`、`prem_earned`、`comm_income`、`n_commis_income`、`n_oth_income`、`n_oth_b_income`、`prem_income`、`out_prem`、`une_prem_reser`、`reins_income`、`n_sec_tb_income`、`n_sec_uw_income`、`n_asset_mg_income`、`oth_b_income`、`fv_value_chg_gain`、`invest_income`、`ass_invest_income`、`forex_gain`、`total_cogs`、`oper_cost`、`int_exp`、`comm_exp`、`biz_tax_surchg`、`sell_exp`、`admin_exp`、`fin_exp`、`assets_impair_loss`、`prem_refund`、`compens_payout`、`reser_insur_liab`、`div_payt`、`reins_exp`、`oper_exp`、`compens_payout_refu`、`insur_reser_refu`、`reins_cost_refund`、`other_bus_cost`、`operate_profit`、`non_oper_income`、`non_oper_exp`、`nca_disploss`、`total_profit`、`income_tax`、`n_income`、`n_income_attr_p`、`minority_gain`、`oth_compr_income`、`t_compr_income`、`compr_inc_attr_p`、`compr_inc_attr_m_s`、`ebit`、`ebitda`、`insurance_exp`、`undist_profit`、`distable_profit`、`rd_exp`、`fin_exp_int_exp`、`fin_exp_int_inc`、`transfer_surplus_rese`、`transfer_housing_imprest`、`transfer_oth`、`adj_lossgain`、`withdra_legal_surplus`、`withdra_legal_pubfund`、`withdra_biz_devfund`、`withdra_rese_fund`、`withdra_oth_ersu`、`workers_welfare`、`distr_profit_shrhder`、`prfshare_payable_dvd`、`comshare_payable_dvd`、`capit_comstock_div`、`update_flag`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 采用实际披露 f_ann_date，结合 ann_date、report_type、update_flag 保留版本。end_date 为报告期；完整历史更正与盘中发布时点需独立证据。
- 样本日期 `{"ann_date":["20260108","20260122"],"f_ann_date":["20260108","20260122"],"end_date":["20251231","20251231"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=33)

### balancesheet_vip

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（股票代码）；`ann_date` str 可选（公告日期(YYYYMMDD格式，下同)）；`start_date` str 可选（公告日开始日期）；`end_date` str 可选（公告日结束日期）；`period` str 必填（报告期(每个季度最后一天的日期，比如20171231表示年报，20170630半年报，20170930三季报)）；`report_type` str 可选（报告类型：见下方详细说明）；`comp_type` str 可选（公司类型：1一般工商业 2银行 3保险 4证券 7多元金融）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"period":"20251231"}`。
- 出参 `ts_code`、`ann_date`、`f_ann_date`、`end_date`、`report_type`、`comp_type`、`end_type`、`total_share`、`cap_rese`、`undistr_porfit`、`surplus_rese`、`special_rese`、`money_cap`、`trad_asset`、`notes_receiv`、`accounts_receiv`、`oth_receiv`、`prepayment`、`div_receiv`、`int_receiv`、`inventories`、`amor_exp`、`nca_within_1y`、`sett_rsrv`、`loanto_oth_bank_fi`、`premium_receiv`、`reinsur_receiv`、`reinsur_res_receiv`、`pur_resale_fa`、`oth_cur_assets`、`total_cur_assets`、`fa_avail_for_sale`、`htm_invest`、`lt_eqt_invest`、`invest_real_estate`、`time_deposits`、`oth_assets`、`lt_rec`、`fix_assets`、`cip`、`const_materials`、`fixed_assets_disp`、`produc_bio_assets`、`oil_and_gas_assets`、`intan_assets`、`r_and_d`、`goodwill`、`lt_amor_exp`、`defer_tax_assets`、`decr_in_disbur`、`oth_nca`、`total_nca`、`cash_reser_cb`、`depos_in_oth_bfi`、`prec_metals`、`deriv_assets`、`rr_reins_une_prem`、`rr_reins_outstd_cla`、`rr_reins_lins_liab`、`rr_reins_lthins_liab`、`refund_depos`、`ph_pledge_loans`、`refund_cap_depos`、`indep_acct_assets`、`client_depos`、`client_prov`、`transac_seat_fee`、`invest_as_receiv`、`total_assets`、`lt_borr`、`st_borr`、`cb_borr`、`depos_ib_deposits`、`loan_oth_bank`、`trading_fl`、`notes_payable`、`acct_payable`、`adv_receipts`、`sold_for_repur_fa`、`comm_payable`、`payroll_payable`、`taxes_payable`、`int_payable`、`div_payable`、`oth_payable`、`acc_exp`、`deferred_inc`、`st_bonds_payable`、`payable_to_reinsurer`、`rsrv_insur_cont`、`acting_trading_sec`、`acting_uw_sec`、`non_cur_liab_due_1y`、`oth_cur_liab`、`total_cur_liab`、`bond_payable`、`lt_payable`、`specific_payables`、`estimated_liab`、`defer_tax_liab`、`defer_inc_non_cur_liab`、`oth_ncl`、`total_ncl`、`depos_oth_bfi`、`deriv_liab`、`depos`、`agency_bus_liab`、`oth_liab`、`prem_receiv_adva`、`depos_received`、`ph_invest`、`reser_une_prem`、`reser_outstd_claims`、`reser_lins_liab`、`reser_lthins_liab`、`indept_acc_liab`、`pledge_borr`、`indem_payable`、`policy_div_payable`、`total_liab`、`treasury_share`、`ordin_risk_reser`、`forex_differ`、`invest_loss_unconf`、`minority_int`、`total_hldr_eqy_exc_min_int`、`total_hldr_eqy_inc_min_int`、`total_liab_hldr_eqy`、`lt_payroll_payable`、`oth_comp_income`、`oth_eqt_tools`、`oth_eqt_tools_p_shr`、`lending_funds`、`acc_receivable`、`st_fin_payable`、`payables`、`hfs_assets`、`hfs_sales`、`cost_fin_assets`、`fair_value_fin_assets`、`contract_assets`、`contract_liab`、`accounts_receiv_bill`、`accounts_pay`、`oth_rcv_total`、`fix_assets_total`、`cip_total`、`oth_pay_total`、`long_pay_total`、`debt_invest`、`oth_debt_invest`、`update_flag`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 采用实际披露 f_ann_date，结合 ann_date、report_type、update_flag 保留版本。end_date 为报告期；完整历史更正与盘中发布时点需独立证据。
- 样本日期 `{"ann_date":["20260117","20260122"],"f_ann_date":["20260117","20260122"],"end_date":["20251231","20251231"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=36)

### cashflow_vip

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（股票代码）；`ann_date` str 可选（公告日期（YYYYMMDD格式，下同））；`f_ann_date` str 可选（实际公告日期）；`start_date` str 可选（公告日开始日期）；`end_date` str 可选（公告日结束日期）；`period` str 必填（报告期(每个季度最后一天的日期，比如20171231表示年报，20170630半年报，20170930三季报)）；`report_type` str 可选（报告类型：见下方详细说明）；`comp_type` str 可选（公司类型：1一般工商业 2银行 3保险 4证券 7多元金融）；`is_calc` int 可选（是否计算报表）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"period":"20251231"}`。
- 出参 `ts_code`、`ann_date`、`f_ann_date`、`end_date`、`comp_type`、`report_type`、`end_type`、`net_profit`、`finan_exp`、`c_fr_sale_sg`、`recp_tax_rends`、`n_depos_incr_fi`、`n_incr_loans_cb`、`n_inc_borr_oth_fi`、`prem_fr_orig_contr`、`n_incr_insured_dep`、`n_reinsur_prem`、`n_incr_disp_tfa`、`ifc_cash_incr`、`n_incr_disp_faas`、`n_incr_loans_oth_bank`、`n_cap_incr_repur`、`c_fr_oth_operate_a`、`c_inf_fr_operate_a`、`c_paid_goods_s`、`c_paid_to_for_empl`、`c_paid_for_taxes`、`n_incr_clt_loan_adv`、`n_incr_dep_cbob`、`c_pay_claims_orig_inco`、`pay_handling_chrg`、`pay_comm_insur_plcy`、`oth_cash_pay_oper_act`、`st_cash_out_act`、`n_cashflow_act`、`oth_recp_ral_inv_act`、`c_disp_withdrwl_invest`、`c_recp_return_invest`、`n_recp_disp_fiolta`、`n_recp_disp_sobu`、`stot_inflows_inv_act`、`c_pay_acq_const_fiolta`、`c_paid_invest`、`n_disp_subs_oth_biz`、`oth_pay_ral_inv_act`、`n_incr_pledge_loan`、`stot_out_inv_act`、`n_cashflow_inv_act`、`c_recp_borrow`、`proc_issue_bonds`、`oth_cash_recp_ral_fnc_act`、`stot_cash_in_fnc_act`、`free_cashflow`、`c_prepay_amt_borr`、`c_pay_dist_dpcp_int_exp`、`incl_dvd_profit_paid_sc_ms`、`oth_cashpay_ral_fnc_act`、`stot_cashout_fnc_act`、`n_cash_flows_fnc_act`、`eff_fx_flu_cash`、`n_incr_cash_cash_equ`、`c_cash_equ_beg_period`、`c_cash_equ_end_period`、`c_recp_cap_contrib`、`incl_cash_rec_saims`、`uncon_invest_loss`、`prov_depr_assets`、`depr_fa_coga_dpba`、`amort_intang_assets`、`lt_amort_deferred_exp`、`decr_deferred_exp`、`incr_acc_exp`、`loss_disp_fiolta`、`loss_scr_fa`、`loss_fv_chg`、`invest_loss`、`decr_def_inc_tax_assets`、`incr_def_inc_tax_liab`、`decr_inventories`、`decr_oper_payable`、`incr_oper_payable`、`others`、`im_net_cashflow_oper_act`、`conv_debt_into_cap`、`conv_copbonds_due_within_1y`、`fa_fnc_leases`、`im_n_incr_cash_equ`、`net_dism_capital_add`、`net_cash_rece_sec`、`credit_impa_loss`、`use_right_asset_dep`、`oth_loss_asset`、`end_bal_cash`、`beg_bal_cash`、`end_bal_cash_equ`、`beg_bal_cash_equ`、`update_flag`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 采用实际披露 f_ann_date，结合 ann_date、report_type、update_flag 保留版本。end_date 为报告期；完整历史更正与盘中发布时点需独立证据。
- 样本日期 `{"ann_date":["20260108","20260122"],"f_ann_date":["20260108","20260122"],"end_date":["20251231","20251231"],"c_cash_equ_beg_period":["111438112.64","69315225.81"],"c_cash_equ_end_period":["129497673.72","81224576.54"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=44)

### index_member

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `limit` int 待核（样本传入；独立生效看分页或筛选回执。）；`index_code` str 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"index_code":"801780.SI"}`。
- 出参 `index_code`、`con_code`、`in_date`、`out_date`、`is_new`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 in_date <= signal_date < out_date，空 out_date 仍有效。分别取历史与当前组然后按区间拼接；生效日不是公告日。
- 样本日期 `{"in_date":["20140221","20220124"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=93)

### stk_ah_comparison

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `hk_code` str 可选（港股股票代码（xxxxx.HK)）；`ts_code` str 可选（A股票代码(xxxxxx.SH/SZ/BJ)）；`trade_date` str 可选（交易日期（格式：YYYYMMDD下同））；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"trade_date":"20261127"}`。
- 出参 `hk_code`、`ts_code`、`trade_date`、`hk_name`、`hk_pct_chg`、`hk_close`、`name`、`close`、`pct_chg`、`ah_comparison`、`ah_premium`。
- 分页与上限 `{"documented_max_rows":[1000],"limit":"confirmed_at_1","offset":"first_row_not_reproduced","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"trade_date":["20261127","20261127"]}`。
- 官方覆盖与限制 提示：每天盘后17:00更新，单次请求最大返回1000行数据，可循环提取,本接口数据从20250812开始，由于历史不好补充，只能累积（20261118日的数据缺失，暂时无法补）。
- [官网规格](https://tushare.pro/document/2?doc_id=399)

### trade_cal.future

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `exchange` str 可选（交易所 SSE上交所,SZSE深交所,CFFEX 中金所,SHFE 上期所,CZCE 郑商所,DCE 大商所,INE 上能源）；`start_date` str 可选（开始日期 （格式：YYYYMMDD 下同））；`end_date` str 可选（结束日期）；`is_open` str 可选（是否交易 '0'休市 '1'交易）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"limit":5,"exchange":"SSE","start_date":"20261209","end_date":"20261231"}`。
- 出参 `exchange`、`cal_date`、`is_open`、`pretrade_date`。
- 分页与上限 `{"documented_max_rows":[],"limit":"confirmed_at_1","offset":"confirmed_at_0_1","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"cal_date":["20261227","20261231"],"pretrade_date":["20261225","20261230"]}`。
- [官网规格](https://tushare.pro/document/2?doc_id=26)

### sf_month

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `m` str 可选（月份（YYYYMM，下同），支持多个月份同时输入，逗号分隔）；`start_m` str 可选（开始月份）；`end_m` str 可选（结束月份）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"start_m":"202601","end_m":"202610","limit":5}`。
- 出参 `month`、`inc_month`、`inc_cumval`、`stk_endval`。
- 分页与上限 `{"documented_max_rows":[2000],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 月/季为统计期；研究需额外取公布日和历史修订版本。
- 样本日期 `{"month":["202606","202610"]}`。
- 官方覆盖与限制 限量：单次最大2000条数据，可循环提取。
- [官网规格](https://tushare.pro/document/2?doc_id=310)

### index_weekly

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（TS代码）；`trade_date` str 可选（交易日期）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"ts_code":"000300.SH","start_date":"20261001","end_date":"20261127","limit":5}`。
- 出参 `ts_code`、`trade_date`、`close`、`open`、`high`、`low`、`pre_close`、`change`、`pct_chg`、`vol`、`amount`。
- 分页与上限 `{"documented_max_rows":[1000],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"trade_date":["20261030","20261127"]}`。
- 官方覆盖与限制 限量：单次最大1000行记录，可分批获取，总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=171)

### index_monthly

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（TS代码）；`trade_date` str 可选（交易日期）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"ts_code":"000300.SH","start_date":"20260101","end_date":"20261127","limit":5}`。
- 出参 `ts_code`、`trade_date`、`close`、`open`、`high`、`low`、`pre_close`、`change`、`pct_chg`、`vol`、`amount`。
- 分页与上限 `{"documented_max_rows":[1000],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"trade_date":["20260630","20261030"]}`。
- 官方覆盖与限制 限量：单次最大1000行记录,可多次获取,总量不限制。
- [官网规格](https://tushare.pro/document/2?doc_id=172)

### margin_secs

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（标的代码）；`trade_date` str 可选（交易日）；`exchange` str 可选（交易所（SSE上交所 SZSE深交所 BSE北交所））；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"trade_date":"20261127","limit":5}`。
- 出参 `trade_date`、`ts_code`、`name`、`exchange`。
- 分页与上限 `{"documented_max_rows":[6000],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"trade_date":["20261127","20261127"]}`。
- 官方覆盖与限制 限量：单次最大6000行数据，可根据股票代码、交易日期、交易所代码循环提取。
- [官网规格](https://tushare.pro/document/2?doc_id=326)

### fund_factor_pro

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（基金代码）；`start_date` str 可选（开始日期）；`end_date` str 可选（结束日期）；`trade_date` str 可选（交易日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"ts_code":"510300.SH","start_date":"20261123","end_date":"20261127","limit":5}`。
- 出参 `ts_code`、`trade_date`、`trade_date_doris`、`open`、`high`、`low`、`close`、`pre_close`、`change`、`pct_change`、`vol`、`amount`、`asi_bfq`、`asit_bfq`、`atr_bfq`、`bbi_bfq`、`bias1_bfq`、`bias2_bfq`、`bias3_bfq`、`boll_lower_bfq`、`boll_mid_bfq`、`boll_upper_bfq`、`brar_ar_bfq`、`brar_br_bfq`、`cci_bfq`、`cr_bfq`、`dfma_dif_bfq`、`dfma_difma_bfq`、`dmi_adx_bfq`、`dmi_adxr_bfq`、`dmi_mdi_bfq`、`dmi_pdi_bfq`、`downdays`、`updays`、`dpo_bfq`、`madpo_bfq`、`ema_bfq_10`、`ema_bfq_20`、`ema_bfq_250`、`ema_bfq_30`、`ema_bfq_5`、`ema_bfq_60`、`ema_bfq_90`、`emv_bfq`、`maemv_bfq`、`expma_12_bfq`、`expma_50_bfq`、`kdj_bfq`、`kdj_d_bfq`、`kdj_k_bfq`、`ktn_down_bfq`、`ktn_mid_bfq`、`ktn_upper_bfq`、`lowdays`、`topdays`、`ma_bfq_10`、`ma_bfq_20`、`ma_bfq_250`、`ma_bfq_30`、`ma_bfq_5`、`ma_bfq_60`、`ma_bfq_90`、`macd_bfq`、`macd_dea_bfq`、`macd_dif_bfq`、`mass_bfq`、`ma_mass_bfq`、`mfi_bfq`、`mtm_bfq`、`mtmma_bfq`、`obv_bfq`、`psy_bfq`、`psyma_bfq`、`roc_bfq`、`maroc_bfq`、`rsi_bfq_12`、`rsi_bfq_24`、`rsi_bfq_6`、`taq_down_bfq`、`taq_mid_bfq`、`taq_up_bfq`、`trix_bfq`、`trma_bfq`、`vr_bfq`、`wr_bfq`、`wr1_bfq`、`xsii_td1_bfq`、`xsii_td2_bfq`、`xsii_td3_bfq`、`xsii_td4_bfq`。
- 分页与上限 `{"documented_max_rows":[8000],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。
- 官方覆盖与限制 描述：获取场内基金每日技术面因子数据，用于跟踪场内基金当前走势情况，数据由Tushare社区自产，覆盖全历史；输出参数_bfq表示不复权，描述中说明了因子的默认传参，如需要特殊参数或者更多因子可以联系管理员评估；限量：单次最大8000。
- [官网规格](https://tushare.pro/document/2?doc_id=359)

### stk_auction_o

`POST https://api.tushare.pro/` · **denied_40203** · HTTP 200 · 样本 — 行
- 入参 `ts_code` str 可选（股票代码）；`trade_date` str 可选（交易日期(YYYYMMDD)）；`start_date` str 可选（开始日期(YYYYMMDD)）；`end_date` str 可选（结束日期(YYYYMMDD)）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"trade_date":"20261127","limit":5}`。
- 出参 —。
- 分页与上限 `{"documented_max_rows":[10000],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。 抱歉，您没有接口(stk_auction_o)访问权限，权限的具体详情访问：[redacted]
- 官方覆盖与限制 限量：单次请求最大返回10000行数据，数据从2010-01-01开始，每个交易日20点更新，可根据日期循环。
- [官网规格](https://tushare.pro/document/2?doc_id=353)

### stk_auction_c

`POST https://api.tushare.pro/` · **denied_40203** · HTTP 200 · 样本 — 行
- 入参 `ts_code` str 可选（股票代码）；`trade_date` str 可选（交易日期(YYYYMMDD)）；`start_date` str 可选（开始日期(YYYYMMDD)）；`end_date` str 可选（结束日期(YYYYMMDD)）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"trade_date":"20261127","limit":5}`。
- 出参 —。
- 分页与上限 `{"documented_max_rows":[10000],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。 抱歉，您没有接口(stk_auction_c)访问权限，权限的具体详情访问：[redacted]
- 官方覆盖与限制 限量：单次请求最大返回10000行数据，，数据从2010-01-01开始，每个交易日20点更新，可根据日期循环。
- [官网规格](https://tushare.pro/document/2?doc_id=354)

### fina_mainbz_vip

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `ts_code` str 可选（股票代码）；`period` str 必填（报告期(每个季度最后一天的日期,比如20171231表示年报)）；`type` str 可选（类型：P-按产品 D-按地区 I-按行业 S-销售模式（请输入大写字母））；`start_date` str 可选（报告期开始日期）；`end_date` str 可选（报告期结束日期）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"period":"20251231","limit":5}`。
- 出参 `ts_code`、`end_date`、`bz_item`、`bz_code`、`bz_sales`、`bz_profit`、`bz_cost`、`curr_type`。
- 分页与上限 `{"documented_max_rows":[],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"end_date":["20251231","20251231"]}`。
- 官方覆盖与限制 权限：用户需要至少2000积分才可以调取，具体请参阅 积分获取办法 ，单次最大提取100行，总量不限制，可循环获取。
- [官网规格](https://tushare.pro/document/2?doc_id=81)

### ggt_daily

`POST https://api.tushare.pro/` · **ok_with_data** · HTTP 200 · 样本 5 行
- 入参 `start_date` str 待核（样本传入；独立生效看分页或筛选回执。）；`end_date` str 待核（样本传入；独立生效看分页或筛选回执。）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"start_date":"20261123","end_date":"20261127","limit":5}`。
- 出参 `trade_date`、`buy_amount`、`buy_volume`、`sell_amount`、`sell_volume`。
- 分页与上限 `{"documented_max_rows":[],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。
- 样本日期 `{"trade_date":["20261123","20261127"]}`。

### ggt_monthly

`POST https://api.tushare.pro/` · **error** · HTTP 200 · 样本 — 行
- 入参 `start_month` str 待核（样本传入；独立生效看分页或筛选回执。）；`end_month` str 待核（样本传入；独立生效看分页或筛选回执。）；`limit` int 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"start_month":"202610","end_month":"202611","limit":5}`。
- 出参 —。
- 分页与上限 `{"documented_max_rows":[],"limit":"unverified","offset":"unverified","boundary_probes":[]}`。
- 时点与边界 按响应业务日期解释；公告可见性与修订版本需独立证据。 请指定正确的接口名

## ftshare_free 接口规格

### 股票复权因子

`GET /gateway/api/v1/market/data/stock-adjust-factor` · **ok** · HTTP 200 · 样本 1 行
- 入参 `symbol` string 可选（股票代码，支持纯数字或带后缀格式；区间扫描必填）；`trade_date` string 可选（交易日期 YYYYMMDD；空则默认当天，非交易日回退前一交易日）；`start_date` string 可选（区间起始日期 YYYYMMDD；区间扫描需配合 `symbol）；`end_date` string 可选（区间结束日期 YYYYMMDD；区间扫描需配合 `symbol）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 2000）。样本 `{"symbol":"600000.SH","trade_date":"20260617","page_size":"5"}`。
- 出参 `symbol`、`trade_date`、`adj_factor`、`ex_adj_factor`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[2000],"page_probe":"unverified","observed_row_path":"data.records","documented_limits":["数据范围：支持单日快照和交易日区间查询","单次限量：分页返回，默认 'page=1'、'page_size=50'，'page_size' 最大 2000"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 限按共同末日归一的 ex_adj_factor。
- [官网规格](https://market.ft.tech/gateway/doc/p/1eu6rgc8)

### 大宗交易

`GET /gateway/api/v1/market/data/block-trades` · **limited** · HTTP 200 · 样本 5 行
- 入参 `date` string 可选（查询日期 YYYYMMDD；不传则使用最新快照）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 200）。样本 `{"date":"20260512","page":"1","page_size":"5"}`。
- 出参 `buyer_name`、`close`、`date`、`name`、`premium_rate`、`price`、`seller_name`、`symbol`、`volume`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按交易日查询","单次限量：分页返回，默认 'page=1'、'page_size=50'，'page_size' 最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 23 笔同价同买卖方成交量一致；匹配键与覆盖尚需扩样。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/h7eun4xp)

### 北交所映射

`GET /gateway/api/v1/market/data/bse-mapping` · **limited** · HTTP 200 · 样本 1 行
- 入参 `old_code` string 可选（旧代码，支持裸码或带交易所后缀；兼容别名 `o_code）；`new_code` string 可选（新代码，支持裸码或带交易所后缀；兼容别名 `n_code）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 200，最大 500）。样本 `{"old_code":"838163","page":"1","page_size":"5"}`。
- 出参 `stock_name`、`old_code`、`new_code`、`listing_date`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"unverified","observed_row_path":"data.records","documented_limits":["数据范围：最新映射快照（北交所新旧代码对照表，无时间维度）","单次限量：分页返回，默认 'page=1'、'page_size=200'，'page_size' 最大 500"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/dk0d6dqi)

### 股票K线

`GET /gateway/api/v1/market/data/stock-candlesticks` · **ok** · HTTP 200 · 样本 2 行
- 入参 `symbol` string 必填（标的代码，如 `000001.SZ`、`600519.XSHG`；长短市场后缀均支持）；`interval_unit` string 必填（day` \ `week` \ `month` \ `year`，大小写不敏感）；`adjust_kind` string 可选（none`（默认）\ `forward`（前复权）\ `backward`（后复权））；`since_ts_millis` string 可选（开始时间戳，单位毫秒；与 `limit` 至少填一个，都不传时返回参数错误）；`until_ts_millis` string 必填（结束时间戳，单位毫秒）；`limit` integer 可选（返回条数上限；不传时返回请求时间范围内的全部数据）。样本 `{"symbol":"000001.SZ","interval_unit":"day","since_ts_millis":"1756431000000","until_ts_millis":"1756710000000","limit":"5"}`。
- 出参 `close`、`high`、`low`、`open`、`ts_millis`、`ts_millis_open`、`turnover`、`volume`、`turnover_rate`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：按请求时间范围查询；实际起始日期以行情数据源覆盖为准","单次限量：无分页，由 'limit' 控制；单次时间范围最多查询 12 个自然月"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 不复权四价，可作研究第三通道。
- [官网规格](https://market.ft.tech/gateway/doc/p/owq0364i)

### 融资融券明细

`GET /gateway/api/v1/market/data/margin-trading-details` · **known_issue** · HTTP 200 · 样本 5 行
- 入参 `date` string 可选（查询日期 YYYYMMDD，必须为交易日；不传则使用前一交易日快照）；`start_date` string 可选（区间查询开始日期 YYYYMMDD；须与 `end_date`、`stock` 同时提供）；`end_date` string 可选（区间查询结束日期 YYYYMMDD；须与 `start_date`、`stock` 同时提供）；`stock` string 可选（股票代码过滤条件）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 1000，最大 1000）。样本 `{"date":"20260910","page":"1","page_size":"5"}`。
- 出参 `date`、`margin_trading_balance`、`margin_trading_buying_amount`、`margin_trading_repayment_amount`、`securities_lending_balance_volume`、`securities_lending_repayment_volume`、`securities_lending_selling_volume`、`symbol`、`symbol_name`、`total_balance`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[1000],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按交易日提供融资融券明细快照","单次限量：分页返回，默认 'page=1'、'page_size=1000'，'page_size' 最大为 1000"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 融资余额、买入额等可人工核验；偿还额未通过。
- [官网规格](https://market.ft.tech/gateway/doc/p/sx26v1nk)

### 交易所融资融券汇总日度

`GET /gateway/api/v1/market/data/exchange-margin-summaries` · **known_issue** · HTTP 200 · 样本 5 行
- 入参 `start_date` string 必填（开始日期，格式 YYYYMMDD）；`end_date` string 必填（结束日期，格式 YYYYMMDD，不能早于 start_date）；`exchange` string 可选（交易所代码，精确匹配，不能是空白字符串）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 100，范围 1–1000）。样本 `{"start_date":"20260701","end_date":"20260731","exchange":"SSE","page":"1","page_size":"5"}`。
- 出参 `exchange`、`trade_date`、`rzye`、`rzmre`、`rzche`、`rqyl`、`rqylje`、`rqmcl`、`rzrqjyzl`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[1000],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按交易所披露节奏更新；沪深历史自 2010 年起，北交所自 2023 年起。不同交易所的最新披露日期可存在短暂差异。","单次限量：分页返回，默认 'page=1'、'page_size=100'，'page_size' 最大 1000。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 六个已核对字段可人工对照；融资偿还额禁作替换。
- [官网规格](https://market.ft.tech/gateway/doc/p/1gb9y7b9)

### 股票IPO

`GET /gateway/api/v1/market/data/stock-ipos` · **known_issue** · HTTP 200 · 样本 5 行
- 入参 `page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 50）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `industry_pe`、`listing_date`、`max_subscription_shares`、`online_shares`、`pe`、`price`、`shares`、`subscription_date`、`subscription_symbol_id`、`symbol`、`symbol_name`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：全量 IPO 发行信息快照","单次限量：分页返回，默认 'page=1'、'page_size=50'"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 29 个可比发行价一致；PE 13/27、发行量 25/30 不同，分别检查 PE 与发行量字段口径。
- [官网规格](https://market.ft.tech/gateway/doc/p/zrq7obzx)

### 股权质押明细

`GET /gateway/api/v1/market/data/pledge/pledge-detail` · **limited** · HTTP 200 · 样本 5 行
- 入参 `stock_code` string 可选（股票代码（symbol.suffix 格式或纯代码）；不传时需配合 `is_last=true）；`is_last` string 可选（是否仅获取最新一期（无 `stock_code` 时必填为 true））；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50）。样本 `{"stock_code":"000001","page":"1","page_size":"5"}`。
- 出参 `trade_code`、`stock_name`、`report_date`、`pledge_ratio`、`pledge_n`、`pledge_market_value`、`pledge_unlimitn`、`pledge_limitn`、`last_year_fluctuation`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：按报告期查询","单次限量：分页返回，默认 'page=1'、'page_size=50'"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 平安银行一个报告期的质押笔数、比例一致；金额及其他报告期待验。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/atshpwbu)

### 股权质押汇总

`GET /gateway/api/v1/market/data/pledge/pledge-summary` · **known_issue** · HTTP 200 · 样本 5 行
- 入参 `page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `trade_date`、`pledge_total_ratio`、`pledge_company_count`、`pledge_deal_count`、`pledge_total_shares`、`pledge_total_market_value`、`hs300_index`、`hs300_week_change_ratio`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data.records","documented_limits":["数据范围：全市场历史汇总记录，按 'trade_date' 倒序","单次限量：分页默认 'page=1'、'page_size=50'"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 对异常字段保留原值作诊断，暂不导入。
- [官网规格](https://market.ft.tech/gateway/doc/p/ovns66g1)

### 限售解禁

`GET /gateway/api/v1/market/data/unlock/stock_unlock` · **limited** · HTTP 200 · 样本 5 行
- 入参 `stock_code` string 可选（证券代码；与日期范围互斥）；`start_date` string 可选（解禁日期起始值；需与 `end_date` 同时传入）；`end_date` string 可选（解禁日期结束值；需与 `start_date` 同时传入）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 200）。样本 `{"stock_code":"000001","page":"1","page_size":"5"}`。
- 出参 `stock_code`、`stock_name`、`unlock_date`、`holder_count`、`able_free_shares`、`current_free_shares`、`non_free_shares`、`lift_market_cap`、`total_ratio`、`free_ratio`、`new_price`、`free_shares_type`、`b20_adjchrate`、`a20_adjchrate`、`crawl_date`、`source`、`holders`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`；`data.records[].holders[]` `holder_name`、`add_listing_shares`、`actual_listed_shares`、`add_listing_cap`、`lock_month`、`residual_limited_shares`、`free_shares_type`、`plan_feature`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按证券代码查询全部批次，或按解禁日期范围查询全市场","单次限量：分页返回，默认 'page=1'、'page_size=50'，'page_size' 最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 平安银行 6 个日期汇总解禁股数一致；持有人明细待验。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/a3qlyxpp)

### 股东人数

`GET /gateway/api/v1/market/data/holder/stock-holder-nums` · **limited** · HTTP 200 · 样本 5 行
- 入参 `stock_code` string 可选（股票代码，指定时返回该标的全部历史）；`is_last` string 可选（是否取所有标的最新一期，true 时按 page/page_size 分页）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50）。样本 `{"is_last":"true","page":"1","page_size":"5"}`。
- 出参 `stock_code`、`stock_name`、`publish_date`、`report_date`、`holder_num`、`holder_num_change_ratio`、`per_capita_circ_share`、`per_capita_share_change_ratio`、`chip_concentration`、`close_price`、`per_capita_hold_amount`、`ten_holder_ratio`、`ften_holder_ratio`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：按报告期查询","单次限量：默认 page=1/page_size=50；按 stock_code 查询时不分页，一次返回全量历史"]}`。
- 时点与边界 可见性候选列 publish_date；完整历史公告版本和盘中可见性未验收。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/oecit8qn)

### 股东增减持

`GET /gateway/api/v1/market/data/holder/stock-share-chg` · **limited** · HTTP 200 · 样本 5 行
- 入参 `stock_code` string 可选（股票代码，指定时返回该标的分页历史变更事件；与 `is_last=true` 同时传入时优先生效）；`is_last` string 可选（未指定 `stock_code` 时，是否分页查询全市场每只股票的最新变更事件）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页变更事件数或股票数，默认 50）。样本 `{"is_last":"true","page":"1","page_size":"5"}`。
- 出参 `trade_code`、`stock_name`、`holder_name`、`shareholding_change_info`、`change_quantity`、`pre_change_quantity`、`pre_change_total_capital_ratio`、`post_change_quantity`、`post_change_total_capital_ratio`、`transfer_method`、`latest_price`、`price_change_rate`、`transaction_price`、`transaction_amount`、`progress_description`、`change_start_date`、`change_end_date`、`announcement_date`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：单只股票全历史变更事件，或全市场每只股票的最新变更事件","单次限量：默认 'page=1'、'page_size=50'；两种查询模式都分页"]}`。
- 时点与边界 可见性候选列 announcement_date；完整历史公告版本和盘中可见性未验收。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/8n24xrdq)

### 股票基础信息

`GET /gateway/api/v1/market/data/stock-description` · **limited** · HTTP 200 · 样本 1 行
- 入参 `symbol_id` string 可选（股票代码。支持标准交易所后缀、兼容后缀或不带后缀的数字代码。）；`page` integer 可选（页码，从 `1` 开始，默认 `1`。）；`page_size` integer 可选（每页返回的记录数，默认 `50`，最大 `200`。）。样本 `{"symbol_id":"600000.SH","page":"1","page_size":"5"}`。
- 出参 `base_name`、`board`、`bvps`、`company_name_en`、`company_name_zh`、`cum_adjust_factor`、`eps_ttm`、`float_a_shares`、`introduction`、`issue_price`、`listing_date`、`marginable`、`name`、`net_inflow_main`、`net_inflow_small`、`non_float_a_shares`、`pe_ttm`、`pinyin`、`revenue_ttm`、`roe_ttm`、`sectors`、`shares`、`st`、`status`、`symbol`、`unprofitable`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`；`data.records[].sectors` `concept`、`industry`、`region`；`data.records[].sectors.industry` `name_en`、`name_zh`；`data.records[].sectors.region` `name_en`、`name_zh`；`data.records[].sectors.concept[]` —。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"unverified","observed_row_path":"data.records","documented_limits":["数据范围：最新股票基础信息快照，无时间维度","单次限量：'page' 默认 '1'，'page_size' 默认 '50'，最大 '200'"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 目前只支持浦发银行样本人工复核。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/sw2o1vsr)

### 公司列表

`GET /gateway/api/v1/market/data/company-list` · **limited** · HTTP 200 · 样本 1 行
- 入参 `stock_name` string 可选（股票名称，精确匹配）；`stock_code` string 可选（股票代码，精确匹配）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 200）。样本 `{"stock_code":"000001","page":"1","page_size":"5"}`。
- 出参 `id`、`company_code`、`stock_code`、`stock_name`、`change_percent`、`close`、`pe`、`pb`、`total_market_value`、`circulation_value`、`circulation_capital`、`total_capital`、`listing_date`、`listing_type`、`bk`、`main_business`、`business_products`、`business_scope`、`company_profile`、`source`、`crawl_date`、`created_at`、`updated_at`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"unverified","observed_row_path":"data.records","documented_limits":["数据范围：最新公司信息快照（含来源与抓取/创建/更新时间，无时间维度）","单次限量：分页默认 'page=1'、'page_size=50'、最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/92awt2dx)

### 互联互通成份

`GET /gateway/api/v1/market/data/stock-connect-members` · **limited** · HTTP 200 · 样本 5 行
- 入参 `direction` string 必填（互联互通方向：`north` 北向或 `south` 南向，大小写不敏感）；`channel` string 必填（交易通道：`SH` 上交所通道或 `SZ` 深交所通道，大小写不敏感）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 200）。样本 `{"direction":"north","channel":"SH","page":"1","page_size":"5"}`。
- 出参 `symbol`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：最新成份名单，无历史时间维度","单次限量：分页返回，默认 'page=1'、'page_size=50'，'page_size' 最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/vu1fxtpg)

### 风险警示股

`GET /gateway/api/v1/market/data/risk-warning-stocks` · **limited** · HTTP 200 · 样本 5 行
- 入参 `date` string 必填（交易日，格式 YYYYMMDD）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 200，最大 500；超过上限时按 500 返回）。样本 `{"date":"20260909","page":"1","page_size":"5"}`。
- 出参 `stock_code`、`stock_name`、`risk_type`、`st_start_date`、`st_end_date`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按日期查询；非交易日使用该日期之前最近交易日的数据计算名单","单次限量：分页返回，默认 'page=1'、'page_size=200'，'page_size' 最大 500；超过上限时按 500 返回"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/3o4clccl)

### 停牌列表

`GET /gateway/api/v1/market/data/suspension-list` · **limited** · HTTP 200 · 样本 5 行
- 入参 `trade_date` string 可选（交易日，格式 YYYYMMDD，默认当天）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 50，最大 200）。样本 `{"trade_date":"20260909","page":"1","page_size":"5"}`。
- 出参 `symbol`、`suspension_type`、`suspend_time`、`resume_time`、`reason`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：指定交易日的停牌股票","单次限量：分页，'page' 默认 1，'page_size' 默认 50、最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 已验单日代码集合；仍需更多日期和停牌类型。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/e42u4fqk)

### A股行情列表

`GET /gateway/api/v1/market/data/daec/stocks/all` · **limited** · HTTP 200 · 样本 1 行
- 入参 `page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 20）；`filter` string 可选（筛选表达式，与该板块内置筛选自动 AND 合并，如 `close > 10`、`name.contains("银行")）；`order_by` string 可选（排序，如 `change_rate desc`（支持 `field` / `field asc` / `field desc`））；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 200）。样本 `{"filter":"symkey IN [\"600519.XSHG\",\"000001.XSHE\",\"300750.XSHE\"] AND change_rate > 0","order_by":"change_rate desc","page":"1","page_size":"5"}`。
- 出参 `amplitude`、`avg`、`bid_ask_ratio`、`board`、`change`、`change_rate`、`change_rate_day5`、`change_rate_day10`、`change_rate_day20`、`change_rate_day60`、`change_rate_day120`、`change_rate_ytd`、`close`、`float_a_shares`、`high`、`listing_date`、`low`、`market_cap`、`name`、`open`、`pe_ttm`、`prev_close`、`shares`、`st`、`status`、`symbol`、`symbol_id`、`tradable_a_market_cap`、`ts_millis`、`turnover`、`turnover_rate`、`volume`。
- 响应路径 `$` `code`、`message`、`data`；`data` `page`、`page_size`、`total_pages`、`total_items`、`items`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：实时行情快照（无历史时间维度）","单次限量：分页返回。'daec/stocks/*' 族默认 'page=1'、'page_size=20'；'stock-list/*' 族默认 'page=1'、'page_size=50'、最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/mdsj0xyo)

### 标的昨收价

`GET /gateway/api/v1/market/data/daec/history/prev-closes` · **ok** · HTTP 200 · 样本 20 行
- 入参 `symbol` string 必填（标的代码，如 `600000.XSHG）；`since` string 必填（起始日期 `YYYYMMDD`，如 `20240501）；`until` string 必填（结束日期 `YYYYMMDD`，如 `20240531）。样本 `{"symbol":"600000.XSHG","since":"20240501","until":"20240531"}`。
- 出参 `date`、`prev_close`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：按交易日","单次限量：由 'since' / 'until' 区间决定，无分页"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 限按原口径交叉核验昨收。
- [官网规格](https://market.ft.tech/gateway/doc/p/0tati78l)

### 市场行情快照

`GET /gateway/api/v1/market/data/daec/market/snapshot` · **known_issue** · HTTP 200 · 样本 1 行
- 入参 `scope` string 可选（市场范围：`ChinaStock`（默认）/ `Xshg` / `Xshe` / `Bjse）。样本 `{}`。
- 出参 `change_rate`、`distribution`、`prev_turnover`、`status`、`turnover`、`volume`。
- 响应路径 `$` `code`、`message`、`data`；`data.distribution` `flat`、`down_0pct_to_1pct`、`down_1pct_to_5pct`、`down_5pct_to_limited`、`down_limited`、`up_0pct_to_1pct`、`up_1pct_to_5pct`、`up_5pct_to_limited`、`up_limited`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":null,"documented_limits":["数据范围：最新实时快照","单次限量：单次返回一个快照对象，无分页"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 对异常字段保留原值作诊断，暂不导入。
- [官网规格](https://market.ft.tech/gateway/doc/p/6fn39pnw)

### 十大流通股东

`GET /gateway/api/v1/market/data/holder/stock-holder-ften` · **limited** · HTTP 200 · 样本 5 行
- 入参 `stock_code` string 可选（股票代码，指定时返回该标的全部历史）；`is_last` string 可选（是否取所有标的最新一期，true 时按 page/page_size 分页）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50）。样本 `{"is_last":"true","page":"1","page_size":"5"}`。
- 出参 `stock_code`、`stock_name`、`publish_date`、`share_holding`、`fen_holders`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`；`data.items[].fen_holders[]` `rank`、`shareholder_name`、`shareholder_type`、`share_type`、`shareholding`、`share_ratio`、`limit_num`、`unlimit_num`、`change_shares`、`change_type`、`change_percentage`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：按报告期查询","单次限量：默认 page=1/page_size=50；按 stock_code 查询时不分页，一次返回全量历史"]}`。
- 时点与边界 可见性候选列 publish_date；完整历史公告版本和盘中可见性未验收。 平安银行一个报告期，10 个持有人持股数一致；流通与限售细分待验。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/era9uwoi)

### 十大股东

`GET /gateway/api/v1/market/data/holder/stock-holder-ten` · **limited** · HTTP 200 · 样本 5 行
- 入参 `stock_code` string 可选（股票代码，指定时返回该标的全部历史）；`is_last` string 可选（是否取所有标的最新一期，true 时按 page/page_size 分页）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50）。样本 `{"is_last":"true","page":"1","page_size":"5"}`。
- 出参 `stock_code`、`stock_name`、`publish_date`、`share_holding`、`fen_holders`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`；`data.items[].fen_holders[]` `rank`、`shareholder_name`、`shareholder_type`、`share_type`、`shareholding`、`share_ratio`、`limit_num`、`unlimit_num`、`change_shares`、`change_type`、`change_percentage`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：按报告期查询","单次限量：默认 page=1/page_size=50；按 stock_code 查询时不分页，一次返回全量历史"]}`。
- 时点与边界 可见性候选列 publish_date；完整历史公告版本和盘中可见性未验收。 平安银行一个报告期，10 个持有人持股数一致；披露时点待核对。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/t6m1ygo3)

### 龙虎榜明细

`GET /gateway/api/v1/market/data/abnormal-trading-details` · **limited** · HTTP 200 · 样本 5 行
- 入参 `date` string 可选（查询日期 YYYYMMDD；不传则使用最新快照）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 200，最大 500）。样本 `{"date":"20260512","page":"1","page_size":"5"}`。
- 出参 `change_rate`、`close`、`reason`、`symbol`、`top_buyers`、`top_sellers`、`turnover`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`；`data.records[].top_buyers[]` `buy`、`name`、`net`、`sell`；`data.records[].top_sellers[]` `buy`、`name`、`net`、`sell`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按交易日查询","单次限量：分页返回，默认 'page=1'、'page_size=200'，'page_size' 最大 500"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/yxmc9f7y)

### 龙虎榜总览

`GET /gateway/api/v1/market/data/abnormal-trading-overview` · **limited** · HTTP 200 · 样本 5 行
- 入参 `date` string 可选（查询日期 YYYYMMDD；不传则使用最新快照）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 200，最大 500）。样本 `{"date":"20260512","page":"1","page_size":"5"}`。
- 出参 `change_rate`、`close`、`reason`、`symbol`、`symbol_name`、`turnover`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按交易日查询","单次限量：分页返回，默认 'page=1'、'page_size=200'，'page_size' 最大 500"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 只验收共同代码的收盘价和涨跌幅；原因、榜单覆盖待验。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/9swt9vv8)

### 交易日历

`GET /gateway/api/v1/market/data/time/trading-calendar` · **ok** · HTTP 200 · 样本 5 行
- 入参 `market` string 必填（市场，仅支持 `cn` 或 `hk）；`start_date` integer 必填（起始日期（含），`YYYYMMDD）；`end_date` integer 必填（截止日期（含），`YYYYMMDD）。样本 `{"market":"cn","start_date":"20261123","end_date":"20261127"}`。
- 出参 `market`、`start_date`、`end_date`、`trade_dates`。
- 响应路径 `$` `code`、`message`、`data`；`data.trade_dates[]` `<int>`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data.trade_dates","documented_limits":["数据范围：'cn' 为 2000-01-04 至 2026-12-31；'hk' 为 2010-01-04 至 2026-12-31","单次限量：单次查询一个市场和一个日期区间"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 内地日历可作交叉校验；香港分支待验收。
- [官网规格](https://market.ft.tech/gateway/doc/p/uqsqvzyv)

### 百度财经日历

`GET /gateway/api/v1/market/data/finance/financial-calendar/baidu` · **limited** · HTTP 200 · 样本 5 行
- 入参 `start_date` string 必填（起始日期，格式为 `YYYYMMDD）；`end_date` string 必填（结束日期，格式为 `YYYYMMDD`，与 `start_date` 之差不超过 3 天）；`category` string 可选（筛选大类：`economic` / `ipo` / `report_time` / `trade_reminder`；不传返回全部）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 200）。样本 `{"start_date":"20260617","end_date":"20260619","category":"economic","page":"1","page_size":"5"}`。
- 出参 `category`、`stat_date`、`region`、`time`、`title`、`former_val`、`market_value`、`pub_val`、`indicate_val`、`star`、`negative`、`positive`、`capitalization`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按日期范围查询，起止日期之差不超过 3 天","单次限量：分页返回，'page_size' 默认 50、最大 200；'page' 默认 1"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/vlqbh6t9)

### 华尔街见闻财经日历

`GET /gateway/api/v1/market/data/finance/financial-calendar/wallstreetcn` · **limited** · HTTP 200 · 样本 5 行
- 入参 `start_date` string 必填（起始日期，格式为 `YYYYMMDD）；`end_date` string 必填（结束日期，格式为 `YYYYMMDD`（与 start_date 间隔 ≤ 3 天））；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 200）。样本 `{"start_date":"20260617","end_date":"20260619","page":"1","page_size":"5"}`。
- 出参 `stat_date`、`tab_type`、`event_time`、`region`、`event`、`importance`、`actual_value`、`forecast_value`、`previous_value`、`link`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按日期范围，单次请求窗 ≤ 3 天","单次限量：分页返回，'page_size' 默认 50、最大 200；'page' 默认 1。'page' 小于 1 时按 1 处理；'page_size' 小于 1 时按 1 处理、大于 200 时按 200 处理"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/jvg7kkmv)

### 涨跌停池

`GET /gateway/api/v1/market/data/limit-list` · **limited** · HTTP 200 · 样本 137 行
- 入参 `limit_type` string 必填（股票池类型：`up` 涨停池、`down` 跌停池、`up_break` 炸板池。）；`trade_date` string 可选（交易日期，格式 `YYYYMMDD`；不传或传入当日时查询实时数据。）。样本 `{"limit_type":"up"}`。
- 出参 `symbol`、`trade_date`、`ready`、`status`、`limit_up_price`、`limit_down_price`、`limit_up_enter`、`limit_up_break`、`limit_down_enter`、`limit_down_break`、`first_limit_up_time`、`limit_up_break_count`、`last_limit_down_time`、`limit_down_break_count`、`limit_up_seal_value`、`limit_down_seal_value`。
- 响应路径 `$` `code`、`message`、`data`；`data[].limit_down_break[]` —；`data[].limit_down_enter[]` —；`data[].limit_up_break[]` `<str>`；`data[].limit_up_enter[]` `<str>`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：当日为实时股池；历史查询返回指定交易日的最终快照。暂不支持北交所信息。","单次限量：无分页，全量返回所选交易日和类型的股票池。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/qt0y1loe)

### 股票资金流向

`GET /gateway/api/v1/market/data/stock-capital-flows` · **limited** · HTTP 200 · 样本 5 行
- 入参 `date` string 可选（查询日期，格式 `YYYYMMDD`。不传时查询当前交易日的最新快照。）；`time` string 可选（15 分钟切片，格式 `HHMM`；必须与 `date` 同时使用，默认 `1530`。小时范围 `00` 至 `23`，分钟仅允许 `00`、`15`、`30`、`45`。）；`symbol` string 可选（精确股票代码，例如 `600000.SH`、`000001.SZ`、`830001.BJ`。）；`page` integer 可选（页码，从 `1` 开始，默认 `1`；小于 `1` 时按 `1` 处理。）；`page_size` integer 可选（每页条数，默认 `50`；小于 `1` 时按 `1`、超过 `200` 时按 `200` 处理。响应中的 `pageSize` 为接口采用的值。）。样本 `{"date":"20260828","time":"1530","page":"1","page_size":"5"}`。
- 出参 `net_inflow_extra_large`、`net_inflow_large`、`net_inflow_main`、`net_inflow_medium`、`net_inflow_small`、`symbol`、`symbol_name`、`ts_nanos`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：不传 'date' 时查询当前交易日的最新资金流快照；传入 'date' 时查询指定 15 分钟切片。","单次限量：分页，'page' 默认 '1'，'page_size' 默认 '50'；传入小于 '1' 的值按 '1' 处理，超过 '200' 的值按 '200' 处理。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/rt2hibwf)

### 北向资金交易

`GET /gateway/api/v1/market/data/northbound` · **limited** · HTTP 200 · 样本 1 行
- 入参 `date` string 必填（交易日，格式 YYYYMMDD）。样本 `{"date":"20260828"}`。
- 出参 `date`、`currency`、`total_amount`、`channels`。
- 响应路径 `$` `code`、`message`、`data`；`data.channels` `SH`、`SZ`；`data.channels.SH` `amount`、`trade_count`；`data.channels.SZ` `amount`、`trade_count`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":null,"documented_limits":["数据范围：按交易日查询","单次限量：单个交易日一条聚合数据"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/q89f0uwz)

### 南向资金交易

`GET /gateway/api/v1/market/data/southbound` · **limited** · HTTP 200 · 样本 1 行
- 入参 `date` string 必填（交易日，格式 YYYYMMDD）。样本 `{"date":"20260828"}`。
- 出参 `date`、`currency`、`total`、`channels`。
- 响应路径 `$` `code`、`message`、`data`；`data.total` `buy_amount`、`sell_amount`、`net_buy_amount`、`trade_count`；`data.channels` `SH_HK`、`SZ_HK`；`data.channels.SH_HK` `buy_amount`、`sell_amount`、`net_buy_amount`、`trade_count`；`data.channels.SZ_HK` `buy_amount`、`sell_amount`、`net_buy_amount`、`trade_count`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":null,"documented_limits":["数据范围：按交易日查询","单次限量：单个交易日一条聚合数据"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/ujoa8eup)

### 涨跌停价

`GET /gateway/api/v1/market/data/stk-limit` · **limited** · HTTP 200 · 样本 5 行
- 入参 `instrument_type` string 可选（标的类型过滤：stock / etf / cb）；`symbol` string 可选（证券代码，支持 000001.SZ / 000001.XSHE / 600519.SH 等格式；不传标的参数时按交易日返回全市场结果。区间查询时需提供该字段，或改用 symbol_id + market_id）；`symbol_id` integer 可选（内部标的 ID；需与 market_id 同时提供，可替代 symbol 指定标的）；`market_id` integer 可选（内部市场 ID；需与 symbol_id 同时提供，可替代 symbol 指定标的）；`trade_date` integer 可选（单日交易日 YYYYMMDD；不传时默认使用上一交易日。不传标的参数时查询该日全市场结果）；`start_date` integer 可选（历史区间起始日 YYYYMMDD；需与 end_date 同时提供，且区间查询必须指定标的）；`end_date` integer 可选（历史区间结束日 YYYYMMDD；需与 start_date 同时提供，且不能与 trade_date 混用）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 500）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `down_limit`、`instrument_type`、`pre_close`、`symbol`、`trade_date`、`up_limit`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：不传标的参数时按交易日查询全市场结果；传入标的参数时可查询单标的单日或历史区间","单次限量：分页返回，默认 'page=1'、'page_size=50'、最大 500"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 两只单日的涨跌停价可人工复核。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/vh0xsf7t)

### A股资产负债表

`GET /gateway/api/v1/market/data/finance/balance` · **limited** · HTTP 200 · 样本 80 行
- 入参 `stock_code` string 可选（A 股代码，6 位数字 + 后缀，例如 600519.SH；存在则进入模式A 单票查询）；`year` integer 可选（年份，模式B 必填，例如 2024）；`report_type` string 可选（报告期类型，模式B 必填：q1 / q2 / q3 / annual，h1 映射为 q2）；`page` integer 可选（页码，模式B 必填，从 1 开始）；`page_size` integer 可选（每页条数，模式B 必填，默认 50，最大 500）。样本 `{"stock_code":"600519.SH","page_size":"5"}`。
- 出参 `stock_code`、`stock_name`、`publish_date`、`year`、`report_type`、`report_type_cn`、`report_form_type`、`t_assets`、`total_assets_yoy`、`t_fixed_assets`、`cash_equivalents`、`monetary_funds_yoy`、`account_receivable`、`accounts_receivable_yoy`、`inventory`、`inventory_yoy`、`t_liability`、`total_liabilities_yoy`、`accounts_payable`、`accounts_payable_yoy`、`advance_receipts`、`advance_receipts_yoy`、`t_equity`、`total_equity_yoy`、`asset_liability_ratio`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：按报告期查询","单次限量：模式B 接收 'page/page_size'；分页元数据随响应返回。"]}`。
- 时点与边界 可见性候选列 publish_date；完整历史公告版本和盘中可见性未验收。 限同版本总资产人工复核。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/qf2a0ocw)

### A股现金流量表

`GET /gateway/api/v1/market/data/finance/cashflow` · **known_issue** · HTTP 200 · 样本 82 行
- 入参 `stock_code` string 可选（A 股代码，6 位数字 + 后缀，例如 000001.SZ；存在则进入模式A 单票查询）；`year` integer 可选（年份，模式B 必填，例如 2024）；`report_type` string 可选（报告期类型，模式B 必填：q1 / q2 / q3 / annual）；`page` integer 可选（页码，模式B 必填，从 1 开始）；`page_size` integer 可选（每页条数，模式B 必填，默认 50，最大 500）。样本 `{"stock_code":"000001.SZ","page_size":"5"}`。
- 出参 `stock_code`、`stock_name`、`year`、`report_type`、`report_type_cn`、`publish_date`、`detail_report_type`、`cash_equ_inc`、`cash_equ_inc_yoy`、`net_oper_cash_flow`、`net_oper_cash_flow_ratio`、`goods_sale_render_service_cash`、`goods_sale_render_service_cash_ratio`、`net_invest_cash_flow`、`net_invest_cash_flow_ratio`、`invest_proceeds`、`invest_proceeds_ratio`、`fix_intan_long_pay_cash`、`fix_intan_long_pay_cash_ratio`、`net_fin_cash_flow`、`net_fin_cash_flow_ratio`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：按报告期查询","单次限量：模式B 接收 'page/page_size'；分页元数据随响应返回。"]}`。
- 时点与边界 可见性候选列 publish_date；完整历史公告版本和盘中可见性未验收。 不作为历史时点财务主源；经营现金流可人工复核。
- [官网规格](https://market.ft.tech/gateway/doc/p/6ch0qd83)

### 股票分红记录

`GET /gateway/api/v1/market/data/stock-dividends` · **ok** · HTTP 200 · 样本 5 行
- 入参 `symbol` string 可选（标的代码，支持带交易所后缀的股票代码）；`since_date` string 可选（开始公告日期，格式 `YYYY-MM-DD`；与 `until_date` 成对传入）；`until_date` string 可选（结束公告日期，格式 `YYYY-MM-DD`；与 `since_date` 成对传入且不得早于开始日期）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 50，最大 200）。样本 `{"symbol":"600519.XSHG","page":"1","page_size":"5"}`。
- 出参 `symbol`、`ann_date`、`reporting_period`、`cash_dividend_ratio`、`bonus_issue_ratio`、`bonus_issue_from_capital_reserves_ratio`、`ex_dividend_date`、`ann_url`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：股票分红基础资料缓存。","单次限量：分页 'page' 默认 '1'、'page_size' 默认 '50'、最大 '200'。"]}`。
- 时点与边界 可见性候选列 ann_date；完整历史公告版本和盘中可见性未验收。 限已实施、无版本冲突的现金分红复核。
- [官网规格](https://market.ft.tech/gateway/doc/p/0fxhla7v)

### 一致行动人明细

`GET /gateway/api/v1/market/data/yzxdr-detail` · **limited** · HTTP 200 · 样本 5 行
- 入参 `year` integer 必填（年份（如 2026））；`quarter` integer 必填（季度，1-4）；`stock_code` string 可选（股票代码，6 位数字）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 200）。样本 `{"year":"2026","quarter":"1","page":"1","page_size":"5"}`。
- 出参 `id`、`data_date`、`stock_code`、`stock_name`、`group_ratio`、`group_shares`、`row_no`、`holder_name`、`holder_rank`、`hold_shares`、`hold_value`、`tradable_shares`、`hold_ratio`、`shares_change`、`ratio_change`、`holder_type`、`share_type`、`is_controlling`、`notice_date`、`created_at`、`updated_at`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按年份+季度报告期（覆盖所查年度各季度的披露数据）","单次限量：分页默认 'page=1'、'page_size=50'、最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/zpyi79up)

### 业绩快报

`GET /gateway/api/v1/market/data/finance/stock-performance-express` · **limited** · HTTP 200 · 样本 4 行
- 入参 `stock_code` string 可选（A 股代码（如 000001.SZ）；传则查单票全部业绩快报）；`year` integer 可选（年份（按报告期查询时必填），如 2024）；`report_type` string 可选（报告类型枚举（按报告期查询时必填）：q1 / q2 / q3 / annual）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 500）。样本 `{"stock_code":"000001.SZ","page_size":"5"}`。
- 出参 `stock_code`、`stock_name`、`year`、`report_type`、`report_type_cn`、`eps`、`total_revenue`、`total_revenue_prev`、`total_revenue_yoy`、`net_profit`、`net_profit_prev`、`net_profit_yoy`、`sh_netassets_ps`、`roe`、`publish_date`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：按报告期查询","单次限量：默认 'page=1'、'page_size=50'，最大 500"]}`。
- 时点与边界 可见性候选列 publish_date；完整历史公告版本和盘中可见性未验收。 平安银行四个同披露日的收入、净利润一致；单标的样本。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/ny95bwo1)

### 业绩预告

`GET /gateway/api/v1/market/data/finance/stock-performance-forecast` · **limited** · HTTP 200 · 样本 16 行
- 入参 `stock_code` string 可选（A 股代码，6 位数字 + 后缀（如 000001.SZ）；存在则进入模式A 单票查询）；`year` integer 可选（年份（模式B 必填），如 2024）；`report_type` string 可选（报告期类型（模式B 必填）：q1 / q2 / q3 / annual）；`page` integer 可选（页码（模式B 必填），从 1 开始，默认 1）；`page_size` integer 可选（每页条数（模式B 必填），默认 50，最大 500）。样本 `{"stock_code":"000001.SZ","page_size":"5"}`。
- 出参 `stock_code`、`stock_name`、`year`、`report_type`、`report_type_cn`、`forecast_subject`、`forecast_type`、`forecast_value_min`、`forecast_value_max`、`unit`、`yoy_change_min`、`yoy_change_max`、`last_year_value`、`publish_date`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：按报告期查询","单次限量：模式B 分页默认 'page=1'、'page_size=50'，最大 500；模式A 单票查询不分页，返回该票全部记录（'total_pages=1'）"]}`。
- 时点与边界 可见性候选列 publish_date；完整历史公告版本和盘中可见性未验收。 平安银行可比下限 16 个、上限 15 个均一致；单标的样本。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/zl1f9z4u)

### A股利润表

`GET /gateway/api/v1/market/data/finance/income` · **limited** · HTTP 200 · 样本 84 行
- 入参 `stock_code` string 可选（A 股代码，6 位数字 + 后缀（如 000001.SZ）；存在则进入模式A 单票查询）；`year` integer 可选（年份（模式B 必填），如 2024）；`report_type` string 可选（报告期类型（模式B 必填）：q1 / q2 / q3 / annual（兼容 h1））；`page` integer 可选（页码（模式B 必填），从 1 开始）；`page_size` integer 可选（每页条数（模式B 必填），默认 50，最大 500）。样本 `{"stock_code":"000001.SZ","page_size":"5"}`。
- 出参 `stock_code`、`stock_name`、`year`、`report_type`、`report_type_cn`、`publish_date`、`report_form_type`、`t_revenue`、`t_revenue_yoy`、`cost`、`cost_yoy`、`t_cost`、`t_cost_yoy`、`sale_expense`、`sale_expense_yoy`、`manag_expense`、`manag_expense_yoy`、`financial_cost`、`financial_cost_yoy`、`profit`、`profit_yoy`、`t_profit`、`t_profit_yoy`、`n_profit`、`n_profit_yoy`、`parcomp_n_profit`、`parcomp_n_profit_yoy`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：按报告期查询","单次限量：模式B 分页默认 'page=1'、'page_size=50'，最大 500"]}`。
- 时点与边界 可见性候选列 publish_date；完整历史公告版本和盘中可见性未验收。 限同一期同披露日的收入、利润和归母净利润人工复核。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/dv3kxyb2)

### 重大合同

`GET /gateway/api/v1/market/data/corporate/contract` · **limited** · HTTP 200 · 样本 7 行
- 入参 `start_date` string 必填（起始日期（YYYYMMDD），区间跨度 ≤ 3 天）；`end_date` string 必填（结束日期（YYYYMMDD），区间跨度 ≤ 3 天）。样本 `{"start_date":"20260614","end_date":"20260617"}`。
- 出参 `seq`、`security_code`、`security_short_name`、`signatory`、`signatory_rel_name`、`counter_party`、`counter_party_rel_name`、`contract_type_name`、`contract_name`、`amounts`、`snd_yysr`、`zsnd_yysr_bl`、`operate_reve`、`sign_date`、`dim_rdate`。
- 响应路径 `$` `code`、`message`、`data`；`data` `total`、`items`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：按披露日期区间查询","单次限量：查询区间最大跨度 3 天（超出返回 400）"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/2kakg1xc)

### 重大合同按标的

`GET /gateway/api/v1/market/data/corporate/contract/by-symbol` · **limited** · HTTP 200 · 样本 5 行
- 入参 `symbol` string 必填（证券代码（标的））；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50、最大 200）。样本 `{"symbol":"601668","page":"1","page_size":"5"}`。
- 出参 `seq`、`security_code`、`security_short_name`、`signatory`、`signatory_rel_name`、`counter_party`、`counter_party_rel_name`、`contract_type_name`、`contract_name`、`amounts`、`snd_yysr`、`zsnd_yysr_bl`、`operate_reve`、`sign_date`、`dim_rdate`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按报告期查询","单次限量：分页默认 'page=1'、'page_size=50'、最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/bv3yxxhz)

### 重大合同汇总

`GET /gateway/api/v1/market/data/corporate/contract/summary` · **limited** · HTTP 200 · 样本 5 行
- 入参 `page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50、最大 200）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `seq`、`security_code`、`security_short_name`、`contract_count`、`total_amount`、`prev_year_total`、`last_year_revenue`、`revenue_ratio`、`latest_revenue`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：最新快照（近一年汇总）","单次限量：分页默认 'page=1'、'page_size=50'、最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/5sahxrk6)

### 股东大会

`GET /gateway/api/v1/market/data/corporate/meeting` · **limited** · HTTP 200 · 样本 5 行
- 入参 `page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `security_code`、`security_name_abbr`、`meeting_title`、`start_adjust_date`、`equity_record_date`、`onsite_record_date`、`web_start_date`、`web_end_date`、`decision_notice_date`、`notice_date`、`serial_num`、`proposal`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按报告期查询","单次限量：分页返回，默认 'page=1'，'page_size' 由后端定"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/df11taap)

### 商誉行业

`GET /gateway/api/v1/market/data/goodwill/industry` · **limited** · HTTP 200 · 样本 128 行
- 入参 `date` string 必填（报告期，如 20250331）。样本 `{"date":"20241231"}`。
- 出参 `industry_name`、`company_count`、`goodwill_scale`、`net_assets`、`goodwill_to_net_assets_ratio`、`net_profit_scale`。
- 响应路径 `$` `code`、`message`、`data`；`data` `date`、`total`、`items`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：按报告期查询（'date' 必填，如 '20250331'）","单次限量：无分页，一次返回全部行业"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/v4l12equ)

### 商誉市场总览

`GET /gateway/api/v1/market/data/goodwill/market-overview` · **limited** · HTTP 200 · 样本 19 行
- 入参 —。样本 `{}`。
- 出参 `report_date`、`goodwill_scale`、`goodwill_impairment`、`net_assets`、`goodwill_to_net_assets_ratio`、`impairment_to_net_assets_ratio`、`net_profit_scale`、`impairment_to_net_profit_ratio`。
- 响应路径 `$` `code`、`message`、`data`；`data` `total`、`items`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：最新快照（按报告期序列）","单次限量：无"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/20nmy527)

### 商誉预测

`GET /gateway/api/v1/market/data/goodwill/predict` · **limited** · HTTP 200 · 样本 3 行
- 入参 `date` string 必填（报告期，如 20250331）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50、最大 200）。样本 `{"date":"20250331","page":"1","page_size":"5"}`。
- 出参 `seq`、`security_code`、`security_name`、`perform_change_explain`、`predict_period`、`newest_goodwill`、`goodwill_previous`、`predict_netprofit_lower`、`predict_netprofit_upper`、`perform_change_lower`、`perform_change_upper`、`pe_samereport_netprofit`、`notice_date`、`trade_market`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按报告期查询（'date' 必填，如 '20250331'）","单次限量：分页默认 'page=1'、'page_size=50'、最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/p5g2tkdk)

### 商誉个股明细

`GET /gateway/api/v1/market/data/goodwill/stock-detail` · **limited** · HTTP 200 · 样本 5 行
- 入参 `date` string 必填（报告期，如 20250331）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50、最大 200）。样本 `{"date":"20241231","page":"1","page_size":"5"}`。
- 出参 `seq`、`security_code`、`security_name`、`goodwill_scale`、`goodwill_to_net_assets_ratio`、`net_profit_scale`、`net_profit_yoy_ratio`、`goodwill_previous`、`notice_date`、`trade_board`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"unverified","observed_row_path":"data.records","documented_limits":["数据范围：按报告期查询（'date' 必填，如 '20250331'）","单次限量：分页默认 'page=1'、'page_size=50'、最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/qtl1iak0)

### 商誉减值

`GET /gateway/api/v1/market/data/goodwill/stock-impairment` · **limited** · HTTP 200 · 样本 5 行
- 入参 `date` string 必填（报告期，如 20250331）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50、最大 200）。样本 `{"date":"20241231","page":"1","page_size":"5"}`。
- 出参 `seq`、`security_code`、`security_name`、`goodwill_scale`、`goodwill_change`、`goodwill_to_net_assets_ratio`、`net_profit_scale`、`goodwill_impairment_to_net_profit`、`notice_date`、`trade_board`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按报告期查询（'date' 必填，如 '20250331'）","单次限量：分页默认 'page=1'、'page_size=50'、最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/p7iit8mt)

### 千股千评意愿度

`GET /gateway/api/v1/market/data/stock-comment/desire` · **limited** · HTTP 200 · 样本 134 行
- 入参 `symbol` string 必填（证券代码）。样本 `{"symbol":"600000"}`。
- 出参 `trade_date`、`security_code`、`participation_wish`、`participation_wish_5days`、`participation_wish_change`、`participation_wish_5days_change`。
- 响应路径 `$` `code`、`message`、`data`；`data` `symbol`、`total`、`items`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：单标的历史日序列（最近约 3 个月 / 58 个交易日，按 'trade_date' 倒序，最新一期以最近交易日为基准）","单次限量：单标的历史全量返回，无分页参数"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/6olp75vh)

### 千股千评

`GET /gateway/api/v1/market/data/stock-comment/index` · **limited** · HTTP 200 · 样本 5 行
- 入参 `page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50、最大 200）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `seq`、`security_code`、`security_name_abbr`、`trade_date`、`close_price`、`change_rate`、`turnover_rate`、`pe_dynamic`、`prime_cost`、`org_participate`、`total_score`、`rank`、`focus`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：最新一期快照（无时间维度参数，仅返回当前内存中的全市场快照，'trade_date' 以最近已更新的交易日为基准，通常为 T-1）","单次限量：分页返回，'page' 默认 1，'page_size' 默认 50、最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/t6k24jo7)

### 千股千评关注度

`GET /gateway/api/v1/market/data/stock-comment/focus` · **limited** · HTTP 200 · 样本 134 行
- 入参 `symbol` string 必填（证券代码）。样本 `{"symbol":"600000"}`。
- 出参 `trade_date`、`market_focus`、`market_focus_rank`、`total_market`、`market_focus_change`、`close_price`。
- 响应路径 `$` `code`、`message`、`data`；`data` `symbol`、`total`、`items`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：单标的历史日序列（最近约 3 个月 / 58 个交易日，按 'trade_date' 倒序，最新一期以最近交易日为基准）","单次限量：单标的历史全量返回，无分页参数"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/fu7619ln)

### 机构参与度

`GET /gateway/api/v1/market/data/stock-comment/org-participate` · **limited** · HTTP 200 · 样本 133 行
- 入参 `symbol` string 必填（证券代码）。样本 `{"symbol":"600000"}`。
- 出参 `trade_date`、`org_participate`。
- 响应路径 `$` `code`、`message`、`data`；`data` `symbol`、`total`、`items`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：单标的历史日序列（最近约 3 个月 / 约 58 个交易日，个别交易日可能缺失，最新一期以最近交易日为基准）","单次限量：单标的历史全量返回，无分页参数"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/2p8ebvd0)

### 千股千评评分

`GET /gateway/api/v1/market/data/stock-comment/score` · **limited** · HTTP 200 · 样本 134 行
- 入参 `symbol` string 必填（证券代码）。样本 `{"symbol":"600000"}`。
- 出参 `diagnose_date`、`total_score`。
- 响应路径 `$` `code`、`message`、`data`；`data` `symbol`、`total`、`items`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：单标的历史日序列（最近约 3 个月 / 58 个交易日，按 'diagnose_date' 倒序，最新一期以最近交易日为基准）","单次限量：单标的历史全量返回，无分页参数"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/yrx27y0e)

### 股票历史列表

`GET /gateway/api/v1/market/data/stock-history-list` · **limited** · HTTP 200 · 样本 5 行
- 入参 `trade_date` integer 必填（查询交易日，格式 YYYYMMDD）；`code` string 可选（股票代码，支持 600000.SH、600000.XSHG 或纯 6 位数字；不传返回当日全部股票）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 200）。样本 `{"trade_date":"20260826","page":"1","page_size":"5"}`。
- 出参 `amplitude`、`average_price`、`board`、`change`、`change_rate`、`change_rate_day10`、`change_rate_day120`、`change_rate_day20`、`change_rate_day5`、`change_rate_day60`、`change_rate_ytd`、`close`、`company_name_en`、`company_name_zh`、`concept_sectors`、`cum_adjust_factor`、`delisting_date`、`high`、`industry_sector`、`issue_price`、`limit_down`、`limit_up`、`limited_down`、`limited_up`、`listing_date`、`low`、`marginable`、`market_cap`、`name`、`net_inflow_main`、`net_inflow_small`、`non_tradable_a_shares`、`open`、`pe_ttm`、`prev_close`、`region_sector`、`shares`、`st`、`status`、`symbol`、`tradable_a_market_cap`、`tradable_a_shares`、`trade_date`、`turnover`、`turnover_rate`、`volume`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`；`data.records[].concept_sectors[]` `<str>`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：2017 年至今，按交易日提供历史日截面数据","单次限量：'page' 默认 1；'page_size' 默认 50、最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 可人工复核行情样本，暂不准入历史可交易池。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/jmcwf10j)

### 股票曾用名

`GET /gateway/api/v1/market/data/namechange` · **limited** · HTTP 200 · 样本 6 行
- 入参 `trade_code` string 必填（股票代码（带 .SZ/.SH 后缀），如 `600848.SH）；`start_date` string 可选（过滤区间起始日期，`YYYYMMDD` 格式）；`end_date` string 可选（过滤区间结束日期，`YYYYMMDD` 格式；与 `start_date` 同时提供时须 `start_date` ≤ `end_date）。样本 `{"trade_code":"600848.SH"}`。
- 出参 `trade_code`、`name`、`start_date`、`end_date`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：按名称变更日期查询（覆盖 1992 年以来 A 股曾用名变更记录）","单次限量：无分页，按 'trade_code' 返回该股票全部历史名称记录；"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 名称区间仅部分吻合。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/hcone123)

### 上市公司管理层薪酬

`GET /gateway/api/v1/market/data/stk-manager-pay` · **limited** · HTTP 200 · 样本 362 行
- 入参 `trade_code` string 必填（股票代码（带 .SZ/.SH 后缀），支持逗号分隔多个，如 `600848.SH,000001.SZ）；`end_date` string 可选（截止日期，精确匹配，`YYYYMMDD` 格式）。样本 `{"trade_code":"600848.SH"}`。
- 出参 `trade_code`、`end_date`、`name`、`pay`、`currency`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：按截止日期查询","单次限量：无分页，按 'trade_code' 返回该股票全部薪酬记录；多 'trade_code'（逗号分隔）时合并返回"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/szjpqfmh)

### 上市公司管理层持股

`GET /gateway/api/v1/market/data/stk-manager-hold` · **limited** · HTTP 200 · 样本 343 行
- 入参 `trade_code` string 必填（股票代码（带 .SZ/.SH 后缀），支持逗号分隔多个，如 `600848.SH,000001.SZ）；`end_date` string 可选（截止日期，精确匹配，`YYYYMMDD` 格式）。样本 `{"trade_code":"600848.SH"}`。
- 出参 `trade_code`、`end_date`、`name`、`shares_num`、`change_reason`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：按截止日期查询","单次限量：无分页，按 'trade_code' 返回该股票全部持股记录；多 'trade_code'（逗号分隔）时合并返回"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/vik756y6)

### 上市公司管理层

`GET /gateway/api/v1/market/data/stk-managers` · **limited** · HTTP 200 · 样本 230 行
- 入参 `trade_code` string 必填（股票代码（带 .SZ/.SH 后缀），支持逗号分隔多个，如 `600848.SH,000001.SZ）；`candi_date` string 可选（候选日期，精确匹配 `candi_date` 字段，`YYYYMMDD` 格式）；`begin_date` string 可选（任职起始日过滤，`YYYYMMDD` 格式）；`end_date` string 可选（任职截止日过滤，`YYYYMMDD` 格式；与 `begin_date` 同时提供时须 `begin_date` ≤ `end_date）。样本 `{"trade_code":"600848.SH"}`。
- 出参 `trade_code`、`security_name`、`name`、`s_type`、`position`、`birth`、`candi_date`、`begin_date`、`end_date`、`is_job`、`change_reason`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：按任职日期查询（覆盖 2001 年以来 A 股上市公司管理层记录）","单次限量：无分页，按 'trade_code' 返回该股票全部管理层记录；多 'trade_code'（逗号分隔）时合并返回"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/moz0yjm6)

### 股票列表

`GET /gateway/api/v1/market/data/stock-list` · **ok** · HTTP 200 · 样本 5 行
- 入参 `page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 200）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `stock_code`、`stock_name`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：严格前一交易日的全量股票代码与名称快照","单次限量：分页返回，默认 'page=1'、'page_size=50'，'page_size' 最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 限抽样范围内的当前代码、名称复核。
- [官网规格](https://market.ft.tech/gateway/doc/p/3ot2m3sk)

### AH股对比

`GET /gateway/api/v1/market/data/hk/stk-ah-comparison` · **limited** · HTTP 200 · 样本 1 行
- 入参 `hk_code` string 可选（港股股票代码，支持 `168` 或 `00168.HK）；`stock_code` string 可选（A 股股票代码，格式 `xxxxxx.SH/SZ/BJ）；`trade_date` integer 可选（交易日期 YYYYMMDD；传入时优先于日期区间）；`start_date` integer 可选（起始日期 YYYYMMDD；未传 `trade_date` 时需与 `end_date` 同时传入，与结束日间隔不超过 30 个自然日）；`end_date` integer 可选（结束日期 YYYYMMDD；未传 `trade_date` 时需与 `start_date` 同时传入，与起始日间隔不超过 30 个自然日）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，上限 1000）。样本 `{"hk_code":"00168.HK","trade_date":"20260623","page":"1","page_size":"5"}`。
- 出参 `ah_comparison`、`ah_premium`、`close`、`exchange_rate`、`hk_close`、`hk_close_cny`、`hk_code`、`hk_name`、`hk_pct_chg`、`pct_chg`、`stock_code`、`stock_name`、`trade_date`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`pages`、`records`、`total`。
- 分页与上限 `{"documented_max_rows":[1000],"page_probe":"unverified","observed_row_path":"data.records","documented_limits":["数据范围：按交易日查询","单次限量：分页，默认 'page=1' / 'page_size=50'，'page_size' 上限 1000"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/8fr77co1)

### 董监高持股变动

`GET /gateway/api/v1/market/data/holder/stock-ggmx` · **limited** · HTTP 200 · 样本 5 行
- 入参 `stock_code` string 可选（股票代码（如 603098），别名 stockCode）；`change_direction` string 可选（变动方向：增持 / 减持，别名 changeDirection）；`start_date` string 可选（变动日期起始 YYYYMMDD，兼容 YYYY-MM-DD，别名 startDate）；`end_date` string 可选（变动日期截止 YYYYMMDD，兼容 YYYY-MM-DD，别名 endDate）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 200，别名 pageSize）。样本 `{"stock_code":"603098","change_direction":"增持","start_date":"20260101","end_date":"20260601","page":"1","page_size":"5"}`。
- 出参 `stock_code`、`stock_name`、`change_date`、`notice_date`、`register_date`、`changer`、`executive_name`、`relation`、`position`、`change_direction`、`change_shares`、`change_quantity`、`avg_price`、`change_amount`、`change_reason`、`shares_after`、`change_ratio`、`close_price`、`price_change`、`total_share`、`data_time`、`quote_price`、`quote_change`、`crawl_date`、`source`、`crawl_batch_ts`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按变动日期","单次限量：分页返回，默认 'page=1'、'page_size=50'，'page_size' 最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/iuma9fkg)

### 报告公告列表

`GET /gateway/api/v1/market/data/report-announcements/list` · **limited** · HTTP 200 · 样本 5 行
- 入参 `date` string 必填（公告日期，支持 `YYYYMMDD` 或 `YYYY-MM-DD）；`stock_code` string 可选（证券代码；不传返回当天全部证券公告）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 50）；`sec_code` str 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"date":"20260828","sec_code":"600000","page":"1","page_size":"5"}`。
- 出参 `id`、`announcement_id`、`url_hash`、`stock_code`、`stock_name`、`announcement_title`、`announcement_time`、`adjunct_type`、`adjunct_size`、`column_type`、`plate`、`status`、`retry_count`、`created_at`、`updated_at`、`processed_at`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：报告公告数据库中已采集的数据","单次限量：默认 'page=1'、'page_size=50'，最大 '200'"]}`。
- 时点与边界 可见性候选列 announcement_id、announcement_title、announcement_time；完整历史公告版本和盘中可见性未验收。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/4qspcoqt)

### 单标的连续竞价成交量

`GET /gateway/api/v1/market/data/intraday-auction-volume/symbol` · **limited** · HTTP 200 · 样本 5 行
- 入参 `symbol` string 必填（标的代码，格式 code.suffix（XSHG/SH、XSHE/SZ、BJSE/BJ））；`trade_date` string 可选（交易日期 YYYYMMDD；不传返回当日实时数据）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 50，最大 200）。样本 `{"symbol":"600000.SH","page":"1","page_size":"5"}`。
- 出参 `ts_millis`、`volume`、`volume_ratio`、`turnover`、`turnover_ratio`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按交易日查询","单次限量：分页返回，默认 'page=1'、'page_size=50'，'page_size' 最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/bskofshl)

### ETF复权因子

`GET /gateway/api/v1/market/data/etf-adjust-factor` · **ok** · HTTP 200 · 样本 1 行
- 入参 `symbol` string 可选（ETF 代码，支持纯数字或带后缀格式；区间扫描必填）；`trade_date` string 可选（交易日期 YYYYMMDD；空则默认当天，非交易日回退前一交易日）；`start_date` string 可选（区间起始日期 YYYYMMDD；区间扫描必填且需配 symbol）；`end_date` string 可选（区间结束日期 YYYYMMDD；区间扫描必填且需配 symbol）；`page` integer 可选（页码，从 1 开始；默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 2000）。样本 `{"symbol":"510300.SH","page":"1","page_size":"5"}`。
- 出参 `symbol`、`trade_date`、`adj_factor`、`ex_adj_factor`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[2000],"page_probe":"unverified","observed_row_path":"data.records","documented_limits":["数据范围：按交易日或日期区间查询当前可用的历史复权因子；未指定日期时取当天，非交易日回退到前一交易日","单次限量：分页返回，默认 'page=1'、'page_size=50'，最大 'page_size=2000'"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 限按共同末日归一的 ex_adj_factor。
- [官网规格](https://market.ft.tech/gateway/doc/p/wj8y3my9)

### 基金列表

`GET /gateway/api/v1/market/data/fund/fund-list` · **limited** · HTTP 200 · 样本 5 行
- 入参 `fund_code` string 可选（基金代码）；`fund_type` string 可选（基金类型，精确匹配（股票型/混合型/债券型/货币型/保本型/其他型/REITs））；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，上限 200）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `fund_code`、`fund_name`、`trade_code`、`fund_company`、`fund_manager`、`custodian`、`operation_mode`、`fund_type`、`established_date`、`established_size`、`listed_date`、`start_date`、`end_date`、`benchmark`、`min_purchase_amount`、`min_subscription_amount`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：最新快照，无时间维度","单次限量：默认 'page=1'/'page_size=50'；'page_size' 上限 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/vct97ek2)

### 基金基础信息

`GET /gateway/api/v1/market/data/fund/fund-basicinfo` · **limited** · HTTP 200 · 样本 5 行
- 入参 `fund_code` string 可选（基金代码；不传时查询全市场数据的默认分页）；`page` integer 可选（当前页）；`page_size` integer 可选（每页条数）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `fund_code`、`fund_name`、`fund_company`、`fund_companyid`、`fund_manager`、`fund_custodian`、`fund_custodianid`、`operat_mode`、`fund_type`、`brief_fund`、`invest_concept`、`invest_directn`、`invest_target`、`invest_field`、`bench_mark`、`riskrtn_charct`、`establmt_date`、`establmt_size`、`listed_date`、`start_date`、`end_date`、`duration`、`lastopn_date`、`st_date_clr`、`end_date_clr`、`profdistrn_rl`、`in_profdistrn`、`off_profdistrn`、`in_applmkt`、`in_applcode`、`in_applabbr`、`minsubscr_amt_info`、`minsubscr_amt_lw`、`minpurch_amt_lw`、`min_redempshares`、`min_redemp_info`、`rndapconf_date`、`deliv_days`、`reg_agency`、`if_fof`、`if_initifund`、`if_pensntarget`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：最新快照（静态档案，无时间序列）","单次限量：支持 'page' 和 'page_size'，默认每页 200 条，单页最多 500 条。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/givmend6)

### 基金总览

`GET /gateway/api/v1/market/data/fund/fund-overview` · **limited** · HTTP 200 · 样本 5 行
- 入参 `page` integer 必填（当前页）；`page_size` integer 必填（每页条数）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `fund_code`、`fund_name`、`last_trade_day_unitnv`、`last_trade_day_accum_unitnv`、`second_last_trade_day_unitnv`、`second_last_trade_day_accum_unitnv`、`daily_growth_value`、`daily_growth_ratio`、`fund_type`、`subscription_status`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：最新快照（概览为最近两个交易日净值聚合，无历史时间序列）","单次限量：分页返回，由 'page' / 'page_size' 控制"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/gt3vpuzr)

### 基金支持标的

`GET /gateway/api/v1/market/data/fund/fund-support-symbols` · **limited** · HTTP 200 · 样本 5 行
- 入参 `page` integer 必填（当前页）；`page_size` integer 必填（每页条数）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `fund_code`、`fund_name`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：最新快照（支持的基金标的清单，无时间序列）","单次限量：分页返回，由 'page' / 'page_size' 控制"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/87xbi3pr)

### 基金分类

`GET /gateway/api/v1/market/data/fund/fund-classification` · **limited** · HTTP 200 · 样本 1 行
- 入参 `fund_code` string 必填（基金代码）；`classify_std` string 可选（分类标准：证监会基金分类/晨星基金分类/银河证券分类2017版，缺省全部）。样本 `{"fund_code":"000001"}`。
- 出参 `fund_code`、`fund_name`、`classifications`。
- 响应路径 `$` `code`、`message`、`data`；`data.classifications` `Gangtise基金分类`、`Gangtise基金概念分类`、`晨星基金分类`、`证监会基金分类`、`银河证券分类2017版`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":null,"documented_limits":["数据范围：最新快照，无时间维度","单次限量：单只基金，单对象返回"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/j00607zo)

### 基金新发

`GET /gateway/api/v1/market/data/fund/fund-new-found` · **known_issue** · HTTP 200 · 样本 5 行
- 入参 `start_date` integer 可选（成立日起始日期 YYYYMMDD（不传默认近 1 年））；`end_date` integer 可选（成立日截止日期 YYYYMMDD（不传默认今天））；`fund_type` string 可选（基金类型过滤：混合型/债券型/股票型/货币型/其他型/保本型/REITs）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，上限 200）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `fund_code`、`fund_name`、`fund_company`、`custodian`、`operation_mode`、`fund_type`、`established_date`、`established_size`、`start_date`、`end_date`、`benchmark`、`min_purchase_amount`、`min_subscription_amount`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按成立日查询","单次限量：默认 'page=1'/'page_size=50'；上限 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。
- [官网规格](https://market.ft.tech/gateway/doc/p/nfbnt3tz)

### 基金公司

`GET /gateway/api/v1/market/data/fund/fund-company` · **limited** · HTTP 200 · 样本 5 行
- 入参 `fund_company` string 可选（基金公司名称，精确匹配）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，上限 200）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `fund_company`、`fund_count`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：最新快照，无时间维度","单次限量：默认 'page=1'/'page_size=50'；上限 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/iuy3vkyw)

### ETFK线

`GET /gateway/api/v1/market/data/etf-candlesticks` · **ok** · HTTP 200 · 样本 5 行
- 入参 `symbol` string 必填（ETF 代码，如 `510300.SH`、`159915.SZ`；也接受不带后缀的纯数字代码）；`interval_unit` string 必填（周期单位：Day/Week/Month/Year）；`adjust_kind` string 可选（复权：None（默认，不复权）/Forward（前复权）/Backward（后复权））；`since_ts_millis` integer 必填（开始时间戳，单位毫秒；与 until 的跨度不超过 12 个自然月）；`until_ts_millis` integer 必填（结束时间戳，单位毫秒）；`limit` integer 可选（返回条数上限）。样本 `{"symbol":"510300.SH","interval_unit":"Day","since_ts_millis":"1754199000000","until_ts_millis":"1756791000000","limit":"5"}`。
- 出参 `close`、`high`、`low`、`open`、`ts_millis`、`ts_millis_open`、`turnover`、`volume`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：2004 年首只 ETF（华夏上证 50）上市至今","单次限量：无分页，由 'limit' 控制返回条数；'since_ts_millis'/'until_ts_millis' 时间跨度不超过 12 个自然月"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 限已核实覆盖的不复权四价。
- [官网规格](https://market.ft.tech/gateway/doc/p/c3s30whl)

### 基金经理任职关系

`GET /gateway/api/v1/market/data/fund/fund-manager` · **limited** · HTTP 200 · 样本 5 行
- 入参 `fund_code` string 可选（基金代码（与 fund_manager 二选一））；`fund_manager` string 可选（基金经理姓名（与 fund_code 二选一））；`is_inoffice` string 可选（1 在任 / 0 离任）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，上限 200）。样本 `{"fund_code":"000001","page":"1","page_size":"5"}`。
- 出参 `fund_code`、`fund_name`、`trade_code`、`fund_manager`、`position`、`accession_date`、`departure_date`、`is_in_office`、`publish_date`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_pages`、`total_items`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"same_first_row","observed_row_path":"data.items","documented_limits":["数据范围：按基金代码或基金经理查询","单次限量：默认 'page=1'/'page_size=50'；上限 200"]}`。
- 时点与边界 可见性候选列 publish_date；完整历史公告版本和盘中可见性未验收。 18 对姓名+起任日可匹配；终止日期和历史覆盖未验。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/xju0x2mx)

### 基金净值明细

`GET /gateway/api/v1/market/data/fund/fund-net-value` · **ok** · HTTP 200 · 样本 5 行
- 入参 `fund_code` string 必填（基金代码）；`nav_date` integer 可选（净值日期 YYYYMMDD（与 start/end 互斥））；`start_date` integer 可选（净值开始日期 YYYYMMDD（需与 end_date 同传））；`end_date` integer 可选（净值结束日期 YYYYMMDD）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，上限 200）。样本 `{"fund_code":"000001","start_date":"20260710","end_date":"20260717","page":"1","page_size":"5"}`。
- 出参 `fund_code`、`fund_name`、`trade_code`、`publish_date`、`nav_date`、`net_asset`、`unit_nav`、`unit_nav_growth`、`accumulated_nav`、`adjustment_factor`、`adjusted_unit_nav`、`adjusted_unit_nav_growth`、`daily_profit`、`seven_day_annualized_return`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_pages`、`total_items`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：按交易日查询","单次限量：默认 'page=1'/'page_size=50'；上限 200"]}`。
- 时点与边界 可见性候选列 publish_date；完整历史公告版本和盘中可见性未验收。 限单位、累计净值；按日期翻页。
- [官网规格](https://market.ft.tech/gateway/doc/p/6b5i2aid)

### 基金持仓明细

`GET /gateway/api/v1/market/data/fund/fund-portfolio` · **limited** · HTTP 200 · 样本 5 行
- 入参 `fund_code` string 必填（基金代码）；`report_date` integer 可选（报告期 YYYYMMDD（与 start/end 互斥））；`publish_date` integer 可选（发布日期 YYYYMMDD）；`start_date` integer 可选（报告期起始日期（需与 end_date 同传））；`end_date` integer 可选（报告期结束日期）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，上限 200）。样本 `{"fund_code":"000001","page":"1","page_size":"5"}`。
- 出参 `fund_code`、`fund_name`、`trade_code`、`publish_date`、`report_date`、`report_type`、`asset_type`、`asset_type_group`、`holding_code`、`holding_name`、`holding_order`、`holding_shares`、`market_value`、`net_value_ratio`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_pages`、`total_items`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：按报告期查询","单次限量：默认 'page=1'/'page_size=50'；上限 200"]}`。
- 时点与边界 可见性候选列 publish_date；完整历史公告版本和盘中可见性未验收。 两个共同证券在同报告期与公告日的股数及市值一致；覆盖待验。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/u3ixazhq)

### 基金份额

`GET /gateway/api/v1/market/data/fund/fund-share` · **limited** · HTTP 200 · 样本 1 行
- 入参 `fund_code` string 必填（基金代码）；`stati_perd` string 可选（统计周期：日/季度/年度/截止时点/半年/全部，默认全部）；`start_date` integer 可选（开始日期 YYYYMMDD（按 trade_date 过滤））；`end_date` integer 可选（结束日期 YYYYMMDD）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，上限 200）。样本 `{"fund_code":"000001","stati_perd":"年度","page":"1","page_size":"5"}`。
- 出参 `fund_code`、`fund_name`、`trade_code`、`statistics_period`、`trade_date`、`fund_share`、`begin_shares`、`purchase_shares`、`redemption_shares`、`shares_change`、`shares_change_ratio`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_pages`、`total_items`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：按基金代码与统计周期查询","单次限量：默认 'page=1'/'page_size=50'；上限 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/0vi7kat2)

### 基金资产配置

`GET /gateway/api/v1/market/data/fund/fund-asset-allocation` · **limited** · HTTP 200 · 样本 1 行
- 入参 `fund_code` string 必填（基金代码）；`report_date` integer 可选（报告期 YYYYMMDD（与 start/end 互斥））；`publish_date` integer 可选（发布日期 YYYYMMDD）；`start_date` integer 可选（报告期起始日期（需与 end_date 同传））；`end_date` integer 可选（报告期结束日期）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，上限 200）。样本 `{"fund_code":"000001","page":"1","page_size":"5"}`。
- 出参 `fund_code`、`fund_name`、`publish_date`、`report_date`、`report_type`、`currency`、`total_asset`、`net_asset`、`equity_market_value`、`equity_asset_ratio`、`equity_net_value_ratio`、`stock_market_value`、`stock_asset_ratio`、`stock_net_value_ratio`、`fund_market_value`、`fund_asset_ratio`、`fund_net_value_ratio`、`bond_market_value`、`bond_asset_ratio`、`bond_net_value_ratio`、`money_market_value`、`money_asset_ratio`、`money_net_value_ratio`、`other_market_value`、`other_asset_ratio`、`other_net_value_ratio`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_pages`、`total_items`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：按报告期查询","单次限量：默认 'page=1'/'page_size=50'；上限 200"]}`。
- 时点与边界 可见性候选列 publish_date；完整历史公告版本和盘中可见性未验收。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/b5wgtw9m)

### 基金收益

`GET /gateway/api/v1/market/data/fund/fund-cal-return` · **limited** · HTTP 200 · 样本 23 行
- 入参 `fund_code` string 必填（基金代码（6位数字））；`cal-type` str 待核（样本传入；独立生效看分页或筛选回执。）。样本 `{"fund_code":"110011","cal-type":"1M"}`。
- 出参 `date`、`return`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：按交易日查询","单次限量：数组返回，条数由区间类型决定（1M≈20+ 交易日，YTD≈当年交易日数）"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/y8y3hv34)

### 基金费率

`GET /gateway/api/v1/market/data/fund/fund-fee` · **limited** · HTTP 200 · 样本 5 行
- 入参 `fund_code` string 必填（基金代码）；`charge_type` string 可选（费率类型：日常申购费/日常赎回费/认购费/管理费/托管费/销售服务费）；`client_type` string 可选（客户类型：一般/机构/养老金/REITs）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，上限 200）。样本 `{"fund_code":"000001","page":"1","page_size":"5"}`。
- 出参 `fund_code`、`charge_type`、`charge_pattern`、`client_type`、`apply_market`、`channel`、`tier_no`、`tier_desc`、`tier_from`、`tier_to`、`rate_min`、`rate_max`、`rate_desc`、`currency`、`unit`、`execute_date`、`cancel_date`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：最新快照，无时间维度","单次限量：默认 'page=1'/'page_size=50'；上限 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/gnzc5tcq)

### 基金持有人结构

`GET /gateway/api/v1/market/data/fund/fund-holder-structure` · **limited** · HTTP 200 · 样本 45 行
- 入参 `fund_code` string 必填（基金代码）；`report_type` string 可选（报告类型：年度报告/中期报告/上市公告书/基金合同生效公告，缺省全部）；`start_date` integer 可选（报告期起始日期 YYYYMMDD）；`end_date` integer 可选（报告期截止日期 YYYYMMDD）。样本 `{"fund_code":"000001"}`。
- 出参 `fund_code`、`report_type`、`publish_date`、`report_date`、`holder_accounts`、`avg_hold_shares`、`insti_hold_shares`、`insti_hold_rt`、`indiv_hold_shares`、`indiv_hold_rt`、`undef_hold_shares`、`undef_hold_rt`、`prof_hold_shares`、`prof_hold_rt`、`etf_connect_shares`、`etf_connect_rt`、`top10_hold_shares`、`top10_hold_rt`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：按报告期查询","单次限量：非分页，返回该基金全部报告期持有人结构"]}`。
- 时点与边界 可见性候选列 publish_date；完整历史公告版本和盘中可见性未验收。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/c8538o8n)

### 基金净值收益表现

`GET /gateway/api/v1/market/data/fund/fund-net-value-performance` · **limited** · HTTP 200 · 样本 5 行
- 入参 `fund_code` string 必填（基金代码）；`stat_date` integer 可选（统计日期 YYYYMMDD（与 start/end 互斥））；`start_date` integer 可选（统计开始日期（需与 end_date 同传））；`end_date` integer 可选（统计结束日期）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，上限 200）。样本 `{"fund_code":"000001","start_date":"20260710","end_date":"20260717","page":"1","page_size":"5"}`。
- 出参 `fund_code`、`fund_name`、`trade_code`、`stat_date`、`daily_return`、`this_week_return`、`one_week_return`、`this_month_return`、`one_month_return`、`three_month_return`、`six_month_return`、`this_year_return`、`one_year_return`、`two_year_return`、`annualized_two_year_return`、`three_year_return`、`annualized_three_year_return`、`five_year_return`、`annualized_five_year_return`、`ten_year_return`、`annualized_ten_year_return`、`since_inception_return`、`annualized_since_inception_return`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_pages`、`total_items`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：按统计日查询","单次限量：默认 'page=1'/'page_size=50'；上限 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/u3nr8qes)

### 基金风险等级

`GET /gateway/api/v1/market/data/fund/fund-risk-level` · **limited** · HTTP 200 · 样本 1 行
- 入参 `fund_code` string 必填（基金代码）；`history` string 可选（true 返回全部变更历史，缺省/false 仅当前有效）。样本 `{"fund_code":"000001"}`。
- 出参 `fund_code`、`risk_level`、`data_source`、`begin_date`、`end_date`、`is_valid`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：按变更日查询","单次限量：非分页，返回风险等级变更序列"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/ws3whvws)

### 指数基础信息

`GET /gateway/api/v1/market/data/index-description-all` · **limited** · HTTP 200 · 样本 5 行
- 入参 `page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 200）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `full_name`、`name`、`pb`、`pe_ttm`、`ps_ttm`、`symbol`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：无请求时间维度，返回最新可用数据快照","单次限量：默认 'page=1'、'page_size=50'；'page_size' 最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/ekyhuwqu)

### 中证指数描述列表

`GET /gateway/api/v1/market/data/index/index_description` · **limited** · HTTP 200 · 样本 5 行
- 入参 `page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 20，最大 100）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `index_code`、`index_intro`、`index_name`、`index_orig`、`url_hash`。
- 响应路径 `$` `code`、`message`、`data`；`data` `index_descriptions`、`page`、`page_size`、`total`。
- 分页与上限 `{"documented_max_rows":[100],"page_probe":"unverified","observed_row_path":"data.index_descriptions","documented_limits":["数据范围：最新快照，无时间维度","单次限量：分页，'page_size' 默认 20、最大 100"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/y648z1s3)

### 申万行业总览

`GET /gateway/api/v1/market/data/sw-industry/overview` · **limited** · HTTP 200 · 样本 5 行
- 入参 `date` string 必填（交易日，格式 YYYYMMDD）；`level` integer 可选（行业层级：1/2/3，不传返回全部）；`page` integer 可选（页码，默认 1，从 1 开始）；`page_size` integer 可选（每页数量，默认 50，上限 200）。样本 `{"date":"20260616","page":"1","page_size":"5"}`。
- 出参 `industry_code`、`industry_name`、`level`、`parent_industry_name`、`constituent_count`、`trade_date`、`lyr_pe`、`lyr_pe_percentile`、`ttm_pe`、`ttm_pe_percentile`、`pb`、`pb_percentile`、`dv_ratio`、`dv_ratio_percentile`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按交易日查询","单次限量：默认 'page=1'、'page_size=50'；'page_size' 上限为 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 30 个一级行业代码和名称吻合；行业估值和历史口径待验。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/x1q1shn7)

### 指数K线

`GET /gateway/api/v1/market/data/index-candlesticks` · **ok** · HTTP 200 · 样本 2 行
- 入参 `symbol` string 必填（指数代码，如 `000300.XSHG`、`399001.XSHE`、`000300.CSI`；也接受 `.SH`、`.SZ`、`.CSI` 短后缀）；`interval_unit` string 必填（周期单位：Day/Week/Month/Year）；`adjust_kind` string 可选（复权：None（默认，不复权）/Forward（前复权）/Backward（后复权））；`since_ts_millis` integer 必填（开始时间戳，单位毫秒；与 until 的跨度 ≤12 个自然月）；`until_ts_millis` integer 必填（结束时间戳，单位毫秒）；`limit` integer 可选（返回条数上限；未传 limit 时按接口默认规则返回）。样本 `{"symbol":"000300.XSHG","interval_unit":"Day","since_ts_millis":"1756431000000","until_ts_millis":"1756791000000","limit":"5"}`。
- 出参 `close`、`high`、`low`、`open`、`ts_millis`、`ts_millis_open`、`turnover`、`volume`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：1991 年至今，不同指数的起始日期可能不同","单次限量：无分页，由 'limit' 控制返回条数；since/until 时间跨度 ≤12 个自然月"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 限固定代码后缀、已核实窗口的指数四价。
- [官网规格](https://market.ft.tech/gateway/doc/p/gr2q0bjx)

### 申万行业成份股历史

`GET /gateway/api/v1/market/data/sw-industry/constituent-history` · **limited** · HTTP 200 · 样本 312 行
- 入参 `industry_code` string 必填（行业代码，带 .SI 后缀，如 801010.SI）。样本 `{"industry_code":"801010.SI"}`。
- 出参 `stock_code`、`stock_name`、`in_date`、`out_date`、`sw_level1_code`、`sw_level1_name`、`sw_level2_code`、`sw_level2_name`、`sw_level3_code`、`sw_level3_name`。
- 响应路径 `$` `code`、`message`、`data`；`data` `total`、`items`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：当前有效的申万行业成份股","单次限量：无分页，一次返回符合条件的全部有效成份股"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 104 个共同股票×三级行业×纳入日期记录；退出日期、历史分类版本待验。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/os0w8opk)

### 指数权重列表

`GET /gateway/api/v1/market/data/index/index_weight` · **limited** · HTTP 200 · 样本 5 行
- 入参 `index_code` string 必填（指数代码，如 000300（沪深300），为空会被拒）；`date` string 可选（权重采集日期 YYYYMMDD（如 20260529），不传取最新期）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 20，最大 100）。样本 `{"index_code":"000300","page":"1","page_size":"5"}`。
- 出参 `component_code`、`component_name`、`date`、`index_code`、`url_hash`、`weight`。
- 响应路径 `$` `code`、`message`、`data`；`data` `index_weights`、`page`、`page_size`、`total`。
- 分页与上限 `{"documented_max_rows":[100],"page_probe":"unverified","observed_row_path":"data.index_weights","documented_limits":["数据范围：按查询条件返回可用数据","单次限量：分页，'page_size' 默认 20、最大 100"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/xym4pwjo)

### 指数权重汇总

`GET /gateway/api/v1/market/data/index/index_weight_summary` · **limited** · HTTP 200 · 样本 1 行
- 入参 `index_code` string 必填（指数代码，如 000300）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数（指数数），默认 20，最大 100）。样本 `{"index_code":"000300","page":"1","page_size":"5"}`。
- 出参 `index_code`、`periods`。
- 响应路径 `$` `code`、`message`、`data`；`data` `index_weights`、`page`、`page_size`、`total`；`data.index_weights[].periods[]` `components`、`date`、`url_hash`；`data.index_weights[].periods[].components[]` `component_code`、`component_name`、`weight`。
- 分页与上限 `{"documented_max_rows":[100],"page_probe":"unverified","observed_row_path":"data.index_weights","documented_limits":["数据范围：按查询条件返回可用数据","单次限量：分页，'page_size' 默认 20、最大 100"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 一个同日沪深 300 截面的 300 个权重全部吻合；多期权重仍需扩样。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/vezscfb4)

### 申万行业日度指标

`GET /gateway/api/v1/market/data/sw-industry/daily-metrics` · **known_issue** · HTTP 200 · 样本 5 行
- 入参 `level` integer 可选（行业层级：1/2/3；不传按 industry_code 自动匹配层级）；`start_date` string 必填（起始日期，YYYYMMDD）；`end_date` string 必填（截止日期，YYYYMMDD）；`industry_code` string 必填（行业代码，带 .SI 后缀，如 801010.SI）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 50，最大 200）。样本 `{"level":"1","start_date":"20260801","end_date":"20260831","industry_code":"801010.SI","page":"1","page_size":"5"}`。
- 出参 `industry_code`、`industry_name`、`trade_date`、`lyr_pe`、`lyr_pe_quantile`、`ttm_pe`、`ttm_pe_quantile`、`pb`、`pb_quantile`、`dv_ratio`、`dv_ratio_quantile`、`dv_ttm`、`dv_ttm_quantile`、`add_lyr_pe`、`add_lyr_pe_quantile`、`add_ttm_pe`、`add_ttm_pe_quantile`、`add_pb`、`add_pb_quantile`、`add_dv_ratio`、`add_dv_ttm`、`turnover_rate`、`turnover_rate_f`、`add_turnover_rate`、`add_turnover_rate_f`、`turnover_rate_f_quantile`、`total_mv`、`close_price`、`add_close`、`middle_lyr_pe`、`middle_lyr_pe_quantile`、`middle_ttm_pe`、`middle_ttm_pe_quantile`、`middle_pb`、`middle_pb_quantile`、`below_net_asset_percent`、`below_net_asset_count`、`total_count`、`index_close`、`amount`、`amount_congestion`、`amount_congestion_quantile`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：历史日频序列，按行业代码和日期区间返回交易日记录。","单次限量：无跨度限制，由 page/page_size 分页"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 801010.SI 同一天估值对照有显著差异，PE 和 PB 可能不是同一加权法，暂缓。
- [官网规格](https://market.ft.tech/gateway/doc/p/9p19gdz0)

### 温州民间融资综合利率指数日度

`GET /gateway/api/v1/market/data/wz-index-daily` · **limited** · HTTP 200 · 样本 5 行
- 入参 `start_date` string 必填（开始日期，格式 YYYYMMDD）；`end_date` string 必填（结束日期，格式 YYYYMMDD，不能早于 start_date）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 100，范围 1–1000）。样本 `{"start_date":"20260701","end_date":"20260731","page":"1","page_size":"5"}`。
- 出参 `date`、`comp_rate`、`center_rate`、`micro_rate`、`sdb_rate`、`m1_rate`、`m3_rate`、`m6_rate`、`m12_rate`、`long_rate`、`market`、`pawnshop`、`farmer`、`folk`、`finance`、`finance_lease`、`commercial_factoring`、`one_day`、`one_week`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[1000],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：跟随温州民间融资指数官方/源站发布时间；周末、节假日或未发布日无记录。综合指数 'comp_rate' 覆盖较完整，部分分项和期限字段仅在部分日期披露。","单次限量：分页返回，默认 'page=1'、'page_size=100'，'page_size' 最大 1000。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/e4w9tgm2)

### 通达信板块指数最新快照

`GET /gateway/api/v1/market/data/tdx-board-index` · **limited** · HTTP 200 · 样本 5 行
- 入参 `index_code` string 可选（TDX 板块代码，精确匹配）；`board_name` string 可选（板块名称，精确匹配）；`board_type` string 可选（板块类型，精确匹配，常见值：`HY`、`HY2`、`GN`、`FG`、`DQ）；`board_type_code` integer 可选（板块类型枚举原始值，精确匹配，范围 0–255）；`market` integer 可选（TDX 市场代码原始值，精确匹配，范围 0–255）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 100，范围 1–1000）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `trade_date`、`index_code`、`board_name`、`board_type`、`board_type_code`、`market`、`price`、`rise_speed`、`pre_close`、`lead_market`、`lead_code`、`lead_name`、`lead_price`、`lead_rise_speed`、`lead_pre_close`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[1000],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：最新快照，无时间维度。","单次限量：分页返回，默认 'page=1'、'page_size=100'，'page_size' 最大 1000。调用方可根据返回的 'pages' 逐页获取最新快照的全部记录。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/tuzgkfun)

### 全球指数日K线

`GET /gateway/api/v1/market/data/global-index/daily-kline` · **limited** · HTTP 200 · 样本 5 行
- 入参 `secid` string 必填（东方财富全球指数编码，如 100.NDX、100.DJIA、100.SPX、100.HSI、100.N225）；`start_date` string 可选（开始日期 YYYYMMDD（含））；`end_date` string 可选（结束日期 YYYYMMDD（含））；`limit` integer 可选（返回根数上限，1~5000；不传时无日期区间返回最近 100 根，带日期区间最多返回 5000 根）。样本 `{"secid":"100.DJIA","start_date":"20240101","end_date":"20240110","limit":"5"}`。
- 出参 `secid`、`code`、`name`、`trade_date`、`open`、`close`、`high`、`low`、`volume`、`amount`、`amplitude`、`change_pct`、`change_amount`、`turnover`。
- 响应路径 `$` `code`、`message`、`data`；`data` `total`、`items`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：标普500和道琼斯指数可查询 1990-01-01 至今的数据；纳斯达克、恒生指数和日经225可查询 2000 年至今的数据","单次限量：无分页，按 start_date/end_date 时间区间返回全部日K；建议区间控制在合理范围避免单次返回过大"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 共同 7 个道琼斯交易日四价在 0.011 以内；其他指数和量额待验。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/j0twmp6x)

### 恒生指数每日权重

`GET /gateway/api/v1/market/data/hk/hsi-daily-weight` · **limited** · HTTP 200 · 样本 5 行
- 入参 `trade_date` integer 可选（精确交易日，`YYYYMMDD`；与 `start_date`/`end_date` 互斥）；`start_date` integer 可选（起始交易日，`YYYYMMDD`；需与 `end_date` 同时提供）；`end_date` integer 可选（结束交易日，`YYYYMMDD`；需与 `start_date` 同时提供）；`index_slug` string 可选（指数代码，如 `HSI`、`HSCEI）；`stock_code` string 可选（成分股代码）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 200）。样本 `{"trade_date":"20260721","index_slug":"HSI","page":"1","page_size":"5"}`。
- 出参 `trade_date`、`index_slug`、`index_name`、`stock_code`、`stock_name`、`weight_pct`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：已采集的恒生指数权重文件","单次限量：默认 'page=1'、'page_size=50'，'page_size' 最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/99ty9ak0)

### 申万指数历史分钟K线

`GET /gateway/api/v1/market/data/sw-index/history-minutes` · **limited** · HTTP 200 · 样本 5 行
- 入参 `index_code` string 必填（申万指数代码，如 `801001`；也可带 `.SI` 后缀，如 `801001.SI）；`start_date` string 必填（起始日期，格式 `YYYYMMDD`，包含当天）；`end_date` string 必填（截止日期，格式 `YYYYMMDD`，包含当天）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 50，最大 200）。样本 `{"index_code":"801001","start_date":"20260811","end_date":"20260811","page":"1","page_size":"5"}`。
- 出参 `index_code`、`index_name`、`trade_time`、`open`、`high`、`low`、`close`、`amount`、`volume`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：申万指数历史分钟数据，按传入日期区间查询；起止日期均包含在查询范围内。","单次限量：分页返回，'page' 默认 1，'page_size' 默认 50，最大 200。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/vltgbxfw)

### 东方财富个股估值

`GET /gateway/api/v1/market/data/eastmoney-stock-valuation` · **ok** · HTTP 200 · 样本 5 行
- 入参 `symbol` string 可选（股票代码，如 000001；不传返回全部）；`trade_date` string 可选（精确交易日 YYYY-MM-DD）；`start_date` string 可选（交易日起始下界 YYYY-MM-DD）；`end_date` string 可选（交易日结束上界 YYYY-MM-DD）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 200）。样本 `{"symbol":"000001","page":"1","page_size":"5"}`。
- 出参 `stock_code`、`stock_name`、`trade_date`、`pe_ttm`、`pe_lar`、`pb_mrq`、`pcf_ocf_ttm`、`pcf_ocf_lar`、`ps_ttm`、`peg_car`、`total_market_cap`、`notlimited_marketcap_a`、`close_price`、`change_rate`、`total_shares`、`free_shares_a`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按股票代码、单日及日期上下界查询历史日估值","单次限量：分页返回，默认 'page=1'、'page_size=50'、最大 'page_size=200'"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 限已抽样的收盘价和 PE TTM 核验。
- [官网规格](https://market.ft.tech/gateway/doc/p/z885d6r1)

### 东方财富市场估值

`GET /gateway/api/v1/market/data/eastmoney-market-valuation` · **limited** · HTTP 200 · 样本 5 行
- 入参 `market_code` string 可选（市场代码，如 000001=上证指数、000300=沪深300；不传返回全部）；`trade_date` string 可选（交易日，格式为 `YYYY-MM-DD）；`start_date` string 可选（区间起始日，格式为 `YYYY-MM-DD`；可单独使用）；`end_date` string 可选（区间结束日，格式为 `YYYY-MM-DD`；可单独使用）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 500）。样本 `{"market_code":"000300","page":"1","page_size":"5"}`。
- 出参 `market_code`、`market_name`、`trade_date`、`pe_ttm`、`total_shares`、`free_shares`、`trade_market_value`、`free_market_cap`、`listing_org_num`、`close_price`、`change_rate`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按交易日或日期范围查询当前可用的历史数据","单次限量：分页返回，默认 'page=1'、'page_size=50'、最大 'page_size=500'"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/t4ewt2c8)

### 东方财富个股资金流

`GET /gateway/api/v1/market/data/eastmoney-stock-flow` · **limited** · HTTP 200 · 样本 5 行
- 入参 `symbol` string 可选（股票代码，如 600522）；`trade_date` string 可选（交易日，格式 `YYYYMMDD`；可与日期区间条件组合使用）；`start_date` string 可选（区间起始日，格式 `YYYYMMDD`；需与 `end_date` 同时提供）；`end_date` string 可选（区间结束日，格式 `YYYYMMDD`；需与 `start_date` 同时提供）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 500）。样本 `{"trade_date":"20260818","page":"1","page_size":"5"}`。
- 出参 `code`、`name`、`market`、`trade_date`、`close_price`、`change_pct`、`main_net`、`main_pct`、`super_large_net`、`super_large_pct`、`large_net`、`large_pct`、`medium_net`、`medium_pct`、`small_net`、`small_pct`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：东方财富个股日资金流；传入 'trade_date' 查询指定交易日，传入日期区间查询区间记录，不传日期条件时返回接口可用的全部记录。","单次限量：分页返回，默认 'page=1'、'page_size=50'，最大 'page_size=500'。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/x9fhxzl5)

### 东方财富美股日OHLC

`GET /gateway/api/v1/market/data/eastmoney-us-stock-daily-ohlc` · **limited** · HTTP 200 · 样本 1 行
- 入参 `stock_code` string 可选（股票代码，如 AAPL；不传则查询全市场，是否传日期决定返回历史切片或每股最新一条）；`start_date` string 可选（起始日期（含），YYYY-MM-DD 或 YYYYMMDD）；`end_date` string 可选（截止日期（含），YYYY-MM-DD 或 YYYYMMDD）；`page` integer 可选（页码，从 1 开始，默认 1；传 0 时按 1 处理）；`page_size` integer 可选（每页数量，默认 200；传 0 时按 1 处理，超过 500 时按 500 处理）。样本 `{"stock_code":"AAPL","page_size":"5"}`。
- 出参 `secid`、`code`、`name`、`market`、`date`、`open`、`close`、`high`、`low`、`volume`、`amount`、`amplitude`、`klt`、`fqt`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"unverified","observed_row_path":"data.records","documented_limits":["数据范围：K 线时间序列（按形态可为历史区间或全市场最新快照）","单次限量：分页返回，默认 'page=1'、'page_size=200'、最大 '500'；区间跨度上限 3 天"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/q4fuvuxi)

### 通达信板块日线

`GET /gateway/api/v1/market/data/tdx-board-daily` · **known_issue** · HTTP 200 · 样本 5 行
- 入参 `start_date` string 必填（开始日期，格式 YYYYMMDD）；`end_date` string 必填（结束日期，格式 YYYYMMDD，不能早于 start_date）；`board_code` string 可选（TDX 板块代码，精确匹配）；`board_name` string 可选（板块名称，精确匹配）；`board_type` string 可选（板块类型，精确匹配，常见值：`HY`、`HY2`、`GN`、`FG`、`DQ）；`board_type_code` integer 可选（板块类型枚举原始值，精确匹配，范围 0–255）；`market` integer 可选（TDX K 线市场代码原始值，精确匹配，范围 0–255；板块日线当前通常为 1）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 100，范围 1–1000）。样本 `{"start_date":"20260801","end_date":"20260810","page":"1","page_size":"5"}`。
- 出参 `trade_date`、`board_code`、`board_name`、`board_type`、`board_type_code`、`market`、`open`、`high`、`low`、`close`、`vol`、`amount`、`float_shares`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[1000],"page_probe":"unverified","observed_row_path":"data.records","documented_limits":["数据范围：按交易日期范围查询。","单次限量：分页返回，默认 'page=1'、'page_size=100'，'page_size' 最大 1000。调用方可根据返回的 'pages' 逐页获取查询范围内的全部记录。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 对异常字段保留原值作诊断，暂不导入。
- [官网规格](https://market.ft.tech/gateway/doc/p/otlferf5)

### 东方财富概念板块

`GET /gateway/api/v1/market/data/eastmoney-concept-boards` · **limited** · HTTP 200 · 样本 477 行
- 入参 —。样本 `{}`。
- 出参 `code`、`name`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：无时间维度，实时/最新快照","单次限量：无入参、无分页，一次返回全部板块"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/i21jsfx7)

### 东方财富板块成分股

`GET /gateway/api/v1/market/data/eastmoney-board-constituents` · **limited** · HTTP 200 · 样本 5 行
- 入参 `board_code` string 必填（板块代码，精确匹配，如 `BK0475`（行业）、`BK0490`（概念）、`BK0153`（地域））；`date` string 可选（查询日期，格式 `YYYYMMDD`；不传返回当前仍在板块内的成分股）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 200，范围 1–500）。样本 `{"board_code":"BK0475","page_size":"5"}`。
- 出参 `board_code`、`board_name`、`board_type`、`level`、`stock_code`、`stock_name`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"unverified","observed_row_path":"data.records","documented_limits":["数据范围：成分股进出记录自 **20260929** 起采集，**无历史回填**。查询日早于该板块**首次采集日**时，按该板块首次采集日的名单返回，不会返回空。","单次限量：分页返回，默认 'page=1'、'page_size=200'，'page_size' 最大 500。调用方可根据返回的 'pages' 逐页获取全部成分股。最大板块（如「融资融券」3876 只、「深股通」1886 只、「沪股通」1645 只）需翻页取全。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/xojk0kx8)

### 东方财富板块日线OHLC

`GET /gateway/api/v1/market/data/eastmoney-board-daily-ohlc` · **limited** · HTTP 200 · 样本 2 行
- 入参 `board_code` string 必填（板块代码，如 BK1024）；`start_date` string 可选（起始日期（含），仅支持 `YYYYMMDD）；`end_date` string 可选（截止日期（含），仅支持 `YYYYMMDD）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 50，最大 200）。样本 `{"board_code":"BK1024","start_date":"20260615","end_date":"20260616","page":"1","page_size":"5"}`。
- 出参 `board_code`、`board_name`、`market`、`date`、`open`、`close`、`high`、`low`、`volume`、`turnover`、`amplitude`、`change_rate`、`change`、`turnover_rate`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：历史日线，不同板块的起始日期可能不同","单次限量：'start_date' 与 'end_date' 同时给出时，结束日期与开始日期相差不得超过 3 个自然日；每页默认 50 条，最多 200 条"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/h203ey6u)

### 东方财富板块资金流

`GET /gateway/api/v1/market/data/eastmoney-sector-flow` · **limited** · HTTP 200 · 样本 5 行
- 入参 `board_code` string 可选（板块代码，如 BK0488）；`board_type` string 可选（板块类型：industry / concept / regional）；`board_level` integer 可选（行业层级：1=一级、2=二级、3=三级；不传返回全部层级，仅匹配 industry）；`trade_date` string 可选（交易日 YYYYMMDD）；`start_date` string 可选（区间起始日 YYYYMMDD）；`end_date` string 可选（区间结束日 YYYYMMDD）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 500）。样本 `{"board_type":"industry","board_level":"2","page":"1","page_size":"5"}`。
- 出参 `board_code`、`board_name`、`board_type`、`board_level`、`trade_date`、`main_net`、`main_pct`、`super_large_net`、`super_large_pct`、`large_net`、`large_pct`、`medium_net`、`medium_pct`、`small_net`、`small_pct`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：资金流类，最新一期或当日快照","单次限量：分页返回，默认 'page=1'、'page_size=50'、最大 'page_size=500'"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/upr04twl)

### 同花顺板块K线

`GET /gateway/api/v1/market/data/ths-board-kline` · **limited** · HTTP 200 · 样本 5 行
- 入参 `board_code` string 必填（板块代码，如 886056）；`page` integer 可选（页码，从 1 开始）；`page_size` integer 可选（每页数量）。样本 `{"board_code":"886056","page":"1","page_size":"5"}`。
- 出参 `board_code`、`board_name`、`module`、`date`、`open`、`high`、`low`、`close`、`volume`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：20070801 至今，不同板块类型的起始日期可能不同","单次限量：由 page/page_size 分页，默认 'page=1'、'page_size=50'，最大 'page_size=200'"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/ck1zehfw)

### 东方财富大盘资金流

`GET /gateway/api/v1/market/data/eastmoney-dapan-flow` · **limited** · HTTP 200 · 样本 5 行
- 入参 `trade_date` string 可选（交易日 YYYYMMDD）；`start_date` string 可选（区间起始日 YYYYMMDD）；`end_date` string 可选（区间结束日 YYYYMMDD）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 500）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `trade_date`、`sh_close`、`sh_change_pct`、`sz_close`、`sz_change_pct`、`main_net`、`main_pct`、`xlarge_net`、`xlarge_pct`、`large_net`、`large_pct`、`mid_net`、`mid_pct`、`small_net`、`small_pct`、`name`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：20260109 至今","单次限量：分页返回，默认 'page=1'、'page_size=50'、最大 'page_size=500'"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/v32o6wwz)

### 东方财富股票排名

`GET /gateway/api/v1/market/data/eastmoney-rank` · **limited** · HTTP 200 · 样本 100 行
- 入参 `rank_group` string 可选（榜单组：`hot`（人气榜）/ `up`（飙升榜））；`market` string 可选（市场：`A`（A股）/ `HK`（港股）/ `US`（美股））；`trade_date` string 可选（交易日期，格式 `YYYY-MM-DD`，不传默认取最新）。样本 `{"rank_group":"hot","market":"A"}`。
- 出参 `rank_no`、`rank_change`、`normalized_symbol`、`stock_name`、`hot_score`、`latest_price`、`change_amount`、`change_pct`、`raw_symbol`。
- 响应路径 `$` `code`、`message`、`data`；`data` `trade_date`、`display_name`、`metric_name`、`total`、`items`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：东方财富排名最新一期快照（无时间序列）","单次限量：东财榜单不分页，单次返回当前榜单全部条目"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/178klizp)

### 同花顺概念板块资金流日度

`GET /gateway/api/v1/market/data/ths-concept-daily-flow` · **limited** · HTTP 200 · 样本 5 行
- 入参 `start_date` string 必填（开始日期，格式 YYYYMMDD）；`end_date` string 必填（结束日期，格式 YYYYMMDD，不能早于 start_date）；`board_name` string 可选（概念板块名称，精确匹配，不能是空白字符串）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 100，范围 1–1000）。样本 `{"start_date":"20260805","end_date":"20260805","page":"1","page_size":"5"}`。
- 出参 `board_name`、`trade_date`、`board_index`、`change_pct`、`company_count`、`inflow`、`outflow`、`net_amount`、`leader_name`、`leader_change_pct`、`leader_price`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[1000],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按日期范围查询","单次限量：分页返回，默认 'page=1'、'page_size=100'，'page_size' 最大 1000。调用方可根据返回的 'pages' 逐页获取查询范围内的全部记录。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/hgcm2rnm)

### 同花顺行业板块资金流日度

`GET /gateway/api/v1/market/data/ths-industry-daily-flow` · **limited** · HTTP 200 · 样本 5 行
- 入参 `start_date` string 必填（开始日期，格式 YYYYMMDD）；`end_date` string 必填（结束日期，格式 YYYYMMDD，不能早于 start_date）；`board_name` string 可选（行业板块名称，精确匹配，不能是空白字符串）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 100，范围 1–1000）。样本 `{"start_date":"20260805","end_date":"20260805","page":"1","page_size":"5"}`。
- 出参 `board_name`、`trade_date`、`board_index`、`change_pct`、`company_count`、`inflow`、`outflow`、`net_amount`、`leader_name`、`leader_change_pct`、`leader_price`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[1000],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按日期范围查询","单次限量：分页返回，默认 'page=1'、'page_size=100'，'page_size' 最大 1000。调用方可根据返回的 'pages' 逐页获取查询范围内的全部记录。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/n7u0assf)

### 同花顺热榜

`GET /gateway/api/v1/market/data/ths-hot-list` · **limited** · HTTP 200 · 样本 5 行
- 入参 `list_type` string 必填（榜单类型，可选值见下表。）；`trade_date` string 可选（交易日期，格式为 `YYYYMMDD`；不传时使用最新有数据的交易日。）；`page` integer 可选（页码，从 `1` 开始，默认 `1`。）；`page_size` integer 可选（每页条数，默认 `100`，取值范围为 `1` 到 `200`。）。样本 `{"list_type":"stock_day","page":"1","page_size":"5"}`。
- 出参 `rank`、`code`、`name`、`hot_value`、`rise_and_fall`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：指定交易日的榜单数据；不传 'trade_date' 时使用最新有数据的交易日，并取该榜单最新快照。","单次限量：分页，默认每页 100 条，'page_size' 取值范围为 1 到 200 条。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/fbvl8umv)

### 同花顺个股资金流日度

`GET /gateway/api/v1/market/data/ths-stock-daily-flow` · **limited** · HTTP 200 · 样本 5 行
- 入参 `start_date` string 必填（开始日期，格式 YYYYMMDD）；`end_date` string 必填（结束日期，格式 YYYYMMDD，不能早于 start_date）；`code` string 可选（股票代码，精确匹配，不能是空白字符串）；`name` string 可选（股票名称，精确匹配，不能是空白字符串）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 100，范围 1–1000）。样本 `{"start_date":"20260805","end_date":"20260805","page":"1","page_size":"5"}`。
- 出参 `code`、`name`、`trade_date`、`close_price`、`change_pct`、`turnover_pct`、`inflow`、`outflow`、`net_amount`、`turnover_amount`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[1000],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按日期范围查询","单次限量：分页返回，默认 'page=1'、'page_size=100'，'page_size' 最大 1000。调用方可根据返回的 'pages' 逐页获取查询范围内的全部记录。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/rxbypzx4)

### 雪球股票排名

`GET /gateway/api/v1/market/data/xueqiu-rank` · **limited** · HTTP 200 · 样本 5 行
- 入参 `rank_group` string 可选（榜单组：`follow`（关注）/ `tweet`（讨论）/ `deal`（交易））；`period` string 可选（周期：`7d`（本周新增）/ `total`（最热门））；`trade_date` string 可选（交易日期，格式 `YYYY-MM-DD`，不传默认取最新）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 20，最大 100）。样本 `{"rank_group":"follow","period":"7d","page":"1","page_size":"5"}`。
- 出参 `rank_no`、`normalized_symbol`、`stock_name`、`metric_value`、`latest_price`、`raw_symbol`。
- 响应路径 `$` `code`、`message`、`data`；`data` `trade_date`、`display_name`、`metric_name`、`total`、`items`。
- 分页与上限 `{"documented_max_rows":[100],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：雪球排名最新一期快照（无时间序列）","单次限量：分页返回，默认 'page=1'、'page_size=20'，上限 100"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/kwt0flpu)

### 通达信板块成分股最新快照

`GET /gateway/api/v1/market/data/tdx-board-members` · **limited** · HTTP 200 · 样本 5 行
- 入参 `board_code` string 可选（TDX 板块代码，精确匹配）；`board_name` string 可选（板块名称，精确匹配）；`board_type` string 可选（板块类型，精确匹配，常见值：`HY`、`HY2`、`GN`、`FG`、`DQ）；`board_type_code` integer 可选（板块类型枚举原始值，精确匹配，范围 0–255）；`stock_code` string 可选（成分证券代码，精确匹配）；`stock_name` string 可选（成分证券名称，精确匹配）；`market` integer 可选（成分证券市场，精确匹配：0=深交所、1=上交所、2=北交所）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 100，范围 1–1000）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `trade_date`、`board_code`、`board_name`、`board_type`、`board_type_code`、`stock_code`、`stock_name`、`market`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[1000],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：最新快照，无时间维度。","单次限量：分页返回，默认 'page=1'、'page_size=100'，'page_size' 最大 1000。调用方可根据返回的 'pages' 逐页获取最新快照的全部板块成分关系。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/ek1t8pco)

### 同花顺板块列表

`GET /gateway/api/v1/market/data/ths-board-list` · **limited** · HTTP 200 · 样本 844 行
- 入参 —。样本 `{}`。
- 出参 `module`、`code`、`name`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：无时间维度，实时/最新快照","单次限量：无入参、无分页，一次返回全部板块"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/o11ndmcf)

### 同花顺行业成分股列表

`GET /gateway/api/v1/market/data/ths-industry-constituents` · **limited** · HTTP 200 · 样本 5 行
- 入参 `industry_code` string 可选（同花顺行业代码，精确匹配；与 `industry_name` 至少传一个可查询指定行业；不能是空白字符串）；`industry_name` string 可选（同花顺行业名称，精确匹配；与 `industry_code` 至少传一个可查询指定行业；不能是空白字符串）；`stock_code` string 可选（股票代码，精确匹配，不能是空白字符串）；`stock_name` string 可选（股票名称，精确匹配，不能是空白字符串）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 100，范围 1–1000）。样本 `{"industry_name":"证券","page":"1","page_size":"5"}`。
- 出参 `industry_code`、`industry_name`、`stock_code`、`stock_name`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[1000],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：接口始终返回数据源中的当前最新一期快照，更新频率以数据源为准。","单次限量：分页返回，默认 'page=1'、'page_size=100'，'page_size' 最大 1000。调用方可根据返回的 'pages' 逐页获取查询范围内的全部记录。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/b54yn3wh)

### 东方财富全板块日线OHLC

`GET /gateway/api/v1/market/data/eastmoney-all-board-daily-ohlc` · **limited** · HTTP 200 · 样本 5 行
- 入参 `start_date` string 可选（起始日期（含），`YYYY-MM-DD` 或 `YYYYMMDD）；`end_date` string 可选（截止日期（含），`YYYY-MM-DD` 或 `YYYYMMDD）；`page` integer 可选（页码，从 1 开始，默认 1；传 0 时按 1 处理）；`page_size` integer 可选（每页数量，默认 200；传 0 时按 1 处理，超过 500 时按 500 处理）。样本 `{"start_date":"20260901","end_date":"20260901","page":"1","page_size":"5"}`。
- 出参 `board_code`、`board_name`、`market`、`date`、`open`、`close`、`high`、`low`、`volume`、`turnover`、`amplitude`、`change_rate`、`change`、`turnover_rate`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：2013-04-09 至今，不同板块的起始日期可能不同","单次限量：'start_date' 与 'end_date' 同时给出时，结束日期与开始日期相差不得超过 3 个自然日；每页默认 200 条，最多 500 条"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/7eeaj9ic)

### 同花顺全板块K线

`GET /gateway/api/v1/market/data/ths-all-board-kline` · **limited** · HTTP 200 · 样本 5 行
- 入参 `start_date` string 可选（起始日期（含），YYYY-MM-DD 或 YYYYMMDD；按日期过滤时须同时传入 `end_date）；`end_date` string 可选（截止日期（含），YYYY-MM-DD 或 YYYYMMDD；按日期过滤时须同时传入 `start_date）；`page` integer 可选（页码，从 1 开始，默认 1；传 0 时按 1 处理）；`page_size` integer 可选（每页数量，默认 200；传 0 时按 1 处理，超过 500 时按 500 处理）。样本 `{"start_date":"20260901","end_date":"20260901","page":"1","page_size":"5"}`。
- 出参 `board_code`、`board_name`、`module`、`date`、`open`、`high`、`low`、`close`、`volume`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：2007-08 至今（行业类最早 2007-08-01）","单次限量：'start_date' 与 'end_date' 同时给出时，结束日期不得早于开始日期，两者相差不得超过 3 个自然日；默认 'page=1'、'page_size=200'，每页最多 500 条"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/6ujul8nk)

### 中国期货基础数据

`GET /gateway/api/v1/market/data/futures/futures-base-data` · **limited** · HTTP 200 · 样本 1 行
- 入参 `trade_date` integer 可选（交易日，格式 YYYYMMDD；不传则使用按 CST 计算的前一交易日）；`symbol` string 可选（不带交易所后缀的合约代码，例如 `CU2609`；不区分大小写；不传或为空表示该日全部）。样本 `{"trade_date":"20260821","symbol":"CU2609.SHF"}`。
- 出参 `de_list_tdate`、`delivery_date`、`delivery_mean`、`delivery_site`、`exchange`、`future_type`、`last_trade_date`、`last_trade_date_hour`、`list_date`、`margin_info`、`mean_cal_value`、`min_put_price_info`、`multiplier`、`position_limit_info`、`price_fluctuation_info`、`price_unit`、`product`、`put_price`、`spot_symbol`、`sub_type_code`、`symbol`、`symbol_cn_name`、`trade_date`、`trade_hours_info`、`trade_months_info`、`trade_unit`、`type_code`、`value_info`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`trade_date`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：按交易日的合约要素快照，可按裸合约代码筛选。","单次限量：单交易日全量或单合约要素，无分页"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/qd32szq6)

### 中国期货列表

`GET /gateway/api/v1/market/data/futures/futures-lists` · **limited** · HTTP 200 · 样本 902 行
- 入参 `trade_date` integer 可选（交易日，格式 YYYYMMDD；不传则使用按 CST 计算的前一交易日）。样本 `{"trade_date":"20260821"}`。
- 出参 `exchange`、`future_type`、`product`、`symbol`、`symbol_cn_name`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`trade_date`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：按交易日的合约清单快照。","单次限量：单交易日全量合约列表，无分页"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/rffbd7ih)

### 东方财富期货持仓

`GET /gateway/api/v1/market/data/eastmoney-futures-position` · **limited** · HTTP 200 · 样本 5 行
- 入参 `exchange` string 可选（交易所代码：shfe / dce / czce / cffex / ine / gfe；请求大小写不敏感。）；`variety_code` string 可选（品种代码，如 cu / au / al / IF）；`contract_code` string 可选（合约代码；请求大小写不敏感，CZCE 真实合约使用四位年份代码。）；`trade_date` string 可选（交易日 YYYY-MM-DD 或 YYYYMMDD；与其他日期条件组合时按 AND 过滤）；`start_date` string 可选（起始日期 YYYY-MM-DD 或 YYYYMMDD；过滤大于等于该日期的记录）；`end_date` string 可选（结束日期 YYYY-MM-DD 或 YYYYMMDD；过滤小于等于该日期的记录）；`member_name_abbr` string 可选（会员简称）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 500）。样本 `{"contract_code":"CU2607","page":"1","page_size":"5"}`。
- 出参 `exchange`、`variety_code`、`contract_code`、`trade_date`、`org_code`、`member_name_abbr`、`volume_rank`、`volume`、`volume_change`、`lp_rank`、`long_position`、`lp_change`、`sp_rank`、`short_position`、`sp_change`、`nlp_rank`、`net_long_position`、`nlp_change`、`nsp_rank`、`net_short_position`、`nsp_change`、`lp_up_rank`、`lp_down_rank`、`sp_up_rank`、`sp_down_rank`、`settle_price`、`lp_avg_price`、`sp_avg_price`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：东方财富期货每日成交/持仓快照。","单次限量：分页返回，默认 'page=1'、'page_size=50'、最大 'page_size=500'"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 共同会员中可比的成交、持多、持空记录均一致；剩余记录及字段待验。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/7al9wvew)

### 期货合约涨跌停价

`GET /gateway/api/v1/market/data/futures/ft-limit` · **limited** · HTTP 200 · 样本 5 行
- 入参 `futures_code` string 可选（合约代码，例如 `A2609`、`CU2608`；请求不区分大小写。CZCE 真实合约必须使用四位年份代码，例如 `AP2612`，三位代码按非法代码处理。传入时可省略 `exchange`。）；`trade_date` integer 可选（单个交易日，格式 `YYYYMMDD`；不能与日期区间同时使用。`trade_date` 与 `start_date`+`end_date` 至少提供一组。）；`start_date` integer 可选（开始交易日，格式 `YYYYMMDD`；须与 `end_date` 同时提供。）；`end_date` integer 可选（结束交易日，格式 `YYYYMMDD`；须与 `start_date` 同时提供。）；`cont` string 可选（品种代码，例如 `CU`、`A`。）；`exchange` string 可选（交易所代码：`SHFE`、`INE`、`CZCE`、`CFFEX`、`DCE`、`GFEX`。不传 `futures_code` 时必填；传入 `futures_code` 时用于范围限制和交易所一致性校验。）；`page` integer 可选（页码，从 `1` 开始，默认 `1`。）；`page_size` integer 可选（每页条数，默认 `50`，最大 `200`。）。样本 `{"trade_date":"20260721","exchange":"DCE","page":"1","page_size":"5"}`。
- 出参 `trade_date`、`futures_code`、`futures_name`、`up_limit`、`down_limit`、`cont`、`exchange`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"unverified","observed_row_path":"data.records","documented_limits":["数据范围：六家期货交易所的历史合约涨跌停数据。","单次限量：分页；默认每页 50 条，最大 200 条。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 旧样例传 ts_code 得到 400；移除后得到 200。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/5nbz5zdb)

### 南华期货指数日K线

`GET /gateway/api/v1/market/data/futures/nanhua-index-kline` · **limited** · HTTP 200 · 样本 5 行
- 入参 `code` string 可选（指数代码，如 AD_NH、AG_NH；与 trade_date 至少传一个）；`trade_date` string 可选（交易日期（YYYYMMDD）；传入时为单日截面模式，忽略 start_date/end_date）；`start_date` string 可选（起始日期（YYYYMMDD），区间模式下界）；`end_date` string 可选（结束日期（YYYYMMDD），区间模式上界；不得早于 start_date）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 200）。样本 `{"trade_date":"20260821","page":"1","page_size":"5"}`。
- 出参 `code`、`trade_date`、`open`、`high`、`low`、`close`、`pre_close`、`change`、`pct_chg`、`vol`、`amount`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：20211115 至今（'AG_NH'/'CU_NH' 最早 20211115；新品种指数如 'AD_NH' 自 20250702 起）","单次限量：'page' 默认 1；'page_size' 默认 50、最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/45cmhmre)

### 期货每日结算参数

`GET /gateway/api/v1/market/data/futures/fut-settle` · **limited** · HTTP 200 · 样本 5 行
- 入参 `futures_code` string 可选（合约代码，例如 `A2609`；请求不区分大小写。CZCE 真实合约必须使用四位年份代码，例如 `AP2612`。传入时可省略 `exchange`。）；`trade_date` integer 可选（单个交易日，格式 `YYYYMMDD`；不能与日期区间同时使用。）；`start_date` integer 可选（开始交易日，格式 `YYYYMMDD`；必须与 `end_date` 同时传入，且日期区间跨度不超过 31 天。）；`end_date` integer 可选（结束交易日，格式 `YYYYMMDD`；必须与 `start_date` 同时传入。）；`exchange` string 可选（交易所代码：`SHFE`、`INE`、`CZCE`、`CFFEX`、`DCE`、`GFEX`。不传 `futures_code` 时必填；传入 `futures_code` 时用于范围限制和交易所一致性校验。）；`page` integer 可选（页码，从 `1` 开始，默认 `1`。）；`page_size` integer 可选（每页条数，默认 `50`，最大 `4000`。）。样本 `{"exchange":"DCE","trade_date":"20260721","page":"1","page_size":"5"}`。
- 出参 `futures_code`、`trade_date`、`settle`、`trading_fee_rate`、`trading_fee`、`delivery_fee`、`b_hedging_margin_rate`、`s_hedging_margin_rate`、`long_margin_rate`、`short_margin_rate`、`offset_today_fee`、`exchange`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[4000],"page_probe":"unverified","observed_row_path":"data.records","documented_limits":["数据范围：六家期货交易所的历史每日结算参数。","单次限量：分页；默认每页 50 条，最大 4000 条。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 一个合约交易日的结算价、交易费相同；其他日期与保证金待验。 旧样例传 ts_code 得到 400；移除后得到 200。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/hvux2jh0)

### 期货主要品种交易周报

`GET /gateway/api/v1/market/data/futures/fut-weekly-detail` · **limited** · HTTP 200 · 样本 2 行
- 入参 `week` string 可选（单个统计周期，格式 `YYYYWW`，例如 `202601`。）；`prd` string 可选（期货品种代码；支持逗号分隔，例如 `CU,AL`。）；`start_week` string 可选（开始统计周期，格式 `YYYYWW`。）；`end_week` string 可选（结束统计周期，格式 `YYYYWW`。）；`exchange` string 可选（交易所代码：`SHFE`、`INE`、`CZCE`、`CFFEX`、`DCE`、`GFEX`。）；`page` integer 可选（页码，从 `1` 开始，默认 `1`。）；`page_size` integer 可选（每页条数，默认 `50`，最大 `200`。）。样本 `{"week":"202628","prd":"CU,AL","page":"1","page_size":"5"}`。
- 出参 `exchange`、`prd`、`name`、`vol`、`vol_yoy`、`amount`、`amout_yoy`、`cumvol`、`cumvol_yoy`、`cumamt`、`cumamt_yoy`、`open_interest`、`interest_wow`、`mc_close`、`close_wow`、`week`、`week_date`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：六家期货交易所的历史主要品种交易周报。","单次限量：分页；默认每页 50 条，最大 200 条。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/wao8q91z)

### 期货仓单日报

`GET /gateway/api/v1/market/data/futures/fut-wsr` · **limited** · HTTP 200 · 样本 5 行
- 入参 `trade_date` integer 可选（单个交易日，格式 `YYYYMMDD`；不能与日期区间同时使用。）；`start_date` integer 可选（开始交易日，格式 `YYYYMMDD`。）；`end_date` integer 可选（结束交易日，格式 `YYYYMMDD`。）；`symbol` string 可选（品种代码，例如 `CU`、`A`、`SR`。）；`exchange` string 可选（交易所代码：`SHFE`、`INE`、`CZCE`、`DCE`、`GFEX`。）；`page` integer 可选（页码，从 `1` 开始，默认 `1`。）；`page_size` integer 可选（每页条数，默认 `50`，最大 `200`。）。样本 `{"trade_date":"20260721","symbol":"CU","page":"1","page_size":"5"}`。
- 出参 `trade_date`、`symbol`、`fut_name`、`warehouse`、`wh_id`、`pre_vol`、`vol`、`vol_chg`、`area`、`year`、`grade`、`brand`、`place`、`pd`、`is_ct`、`unit`、`exchange`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：商品期货交易所的历史仓单日报。","单次限量：分页；默认每页 50 条，最大 200 条。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/btn0gr4b)

### 东方财富期货龙虎榜

`GET /gateway/api/v1/market/data/eastmoney-futures-strange` · **limited** · HTTP 200 · 样本 12 行
- 入参 `exchange` string 必填（交易所代码：`shfe`/`dce`/`czce`/`ine`/`gfex`/`cffex`（大小写不敏感）。中金所为 `cffex`；广期所为 `gfex`，不是 `gfe）；`variety` string 必填（品种名称，如 `多晶硅`。须填该品种所在交易所，例如多晶硅属 `gfex）；`contract` string 必填（合约代码，如 `ps2609`；请求大小写不敏感，CZCE 真实合约使用四位年份代码。）；`trade_date` string 必填（交易日，`YYYYMMDD）。样本 `{"exchange":"gfex","variety":"多晶硅","contract":"ps2609","trade_date":"20260721"}`。
- 出参 `key`、`title`、`slices`、`rows`、`summary`。
- 响应路径 `$` `code`、`message`、`data`；`data[].rows[]` `<NoneType>`、`<list>`；`data[].slices[]` `<NoneType>`、`<list>`；`data[].summary[]` `today_total`、`previous_total`、`total_change`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：按交易日查询已采集的期货龙虎榜快照","单次限量：返回该合约对应的完整面板数组，不分页"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/h5s1a7oc)

### CPI

`GET /gateway/api/v1/market/data/economic/china-cpi` · **ok** · HTTP 200 · 样本 5 行
- 入参 `page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 200）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `month`、`national_cpi`、`national_yoy`、`national_mom`、`cumulative`、`city_cpi`、`city_yoy`、`city_mom`、`rural_cpi`、`rural_yoy`、`rural_mom`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：宏观经济月度数据","单次限量：默认 'page=1'、'page_size=200'；'page_size' 不设上限，超过总记录数时返回全部"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 限全国 CPI 指数、同比、环比。
- [官网规格](https://market.ft.tech/gateway/doc/p/0v982m8z)

### GDP

`GET /gateway/api/v1/market/data/economic/china-gdp` · **known_issue** · HTTP 200 · 样本 107 行
- 入参 —。样本 `{}`。
- 出参 `period`、`gdp`、`gdp_yoy`、`primary`、`primary_cumulative_yoy`、`secondary`、`secondary_cumulative_yoy`、`tertiary`、`tertiary_cumulative_yoy`、`unit`、`currency`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：宏观经济季度数据","单次限量：全量季度序列一次返回，无分页上限"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 限同比人工核验；绝对量及产业分项待版本核实。
- [官网规格](https://market.ft.tech/gateway/doc/p/egodfcdg)

### 货币供应

`GET /gateway/api/v1/market/data/economic/china-money-supply` · **known_issue** · HTTP 200 · 样本 5 行
- 入参 `page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 200）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `month`、`m2_current`、`m2_yoy`、`m2_mom`、`m1_current`、`m1_yoy`、`m1_mom`、`m0_current`、`m0_yoy`、`m0_mom`、`unit`、`currency`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：宏观经济月度数据","单次限量：默认 'page=1'、'page_size=50'；'page_size' 最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 先冻结跨口径合并；可用央行表核验新口径 M1。
- [官网规格](https://market.ft.tech/gateway/doc/p/twl6t7h1)

### PMI

`GET /gateway/api/v1/market/data/economic/china-pmi` · **ok** · HTTP 200 · 样本 5 行
- 入参 `page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 200）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `month`、`manufacturing_pmi`、`manufacturing_yoy`、`manufacturing_mom`、`non_manufacturing_pmi`、`non_manufacturing_yoy`、`non_manufacturing_mom`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：宏观经济月度数据","单次限量：默认 'page=1'、'page_size=200'；'page_size' 不设上限，超过总记录数时返回全部"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 限制造业 PMI 水平值。
- [官网规格](https://market.ft.tech/gateway/doc/p/s4xvqnu0)

### PPI

`GET /gateway/api/v1/market/data/economic/china-ppi` · **ok** · HTTP 200 · 样本 5 行
- 入参 `page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 200）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `month`、`ppi`、`yoy`、`mom`、`cumulative_avg`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：宏观经济月度数据","单次限量：默认 'page=1'、'page_size=200'；'page_size' 不设上限，超过总记录数时返回全部"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 限同比和实际有值的环比。
- [官网规格](https://market.ft.tech/gateway/doc/p/n6lijleg)

### 社融信贷

`GET /gateway/api/v1/market/data/economic/china-credit-loans` · **limited** · HTTP 200 · 样本 5 行
- 入参 `page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 200）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `month`、`new_loans`、`yoy`、`mom`、`cumulative`、`cumulative_yoy`、`unit`、`currency`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total_items`、`total_pages`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.items","documented_limits":["数据范围：宏观经济月度数据","单次限量：默认 'page=1'、'page_size=50'；'page_size' 最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/89eo4u6b)

### 贵金属价格

`GET /gateway/api/v1/market/data/bullion/price` · **limited** · HTTP 200 · 样本 3 行
- 入参 `symbol` string 必填（标的代码，如 XAUUSD、AU9999）；`start_date` integer 必填（查询起始日期 YYYYMMDD）；`end_date` integer 必填（查询结束日期 YYYYMMDD，不得早于 start_date）；`page` integer 必填（当前页，从 1 开始；小于 1 时按 1 处理）；`page_size` integer 必填（每页条数，范围 1～1000；超出范围时自动截断）。样本 `{"symbol":"XAUUSD","start_date":"20260615","end_date":"20260617","page":"1","page_size":"5"}`。
- 出参 `date`、`value`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[1000],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按日期范围查询","单次限量：分页返回，由 'page'/'page_size' 控制；'page_size' 最大 1000"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/sl79u72x)

### LPR

`GET /gateway/api/v1/market/data/economic/china-lpr` · **ok** · HTTP 200 · 样本 2663 行
- 入参 —。样本 `{}`。
- 出参 `date`、`lpr_1y`、`lpr_5y`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：宏观经济利率数据；历史区间包含按自然日填充的记录，后续区间主要为月度报价日记录","单次限量：全量序列一次返回，无分页上限"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 限可比的报价日序列；持平填充日和最晚发布日另验。
- [官网规格](https://market.ft.tech/gateway/doc/p/wg95club)

### 进出口

`GET /gateway/api/v1/market/data/economic/china-customs-trade` · **limited** · HTTP 200 · 样本 322 行
- 入参 —。样本 `{}`。
- 出参 `month`、`export_current`、`export_yoy`、`export_mom`、`import_current`、`import_yoy`、`import_mom`、`cumulative_export`、`cumulative_export_yoy`、`cumulative_import`、`cumulative_import_yoy`、`unit`、`currency`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：宏观经济月度数据","单次限量：全量月度序列一次返回，无分页上限"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/n6bu5izh)

### 财政收入

`GET /gateway/api/v1/market/data/economic/china-fiscal-revenue` · **limited** · HTTP 200 · 样本 306 行
- 入参 —。样本 `{}`。
- 出参 `month`、`revenue_current`、`yoy`、`mom`、`cumulative`、`cumulative_yoy`、`unit`、`currency`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：宏观经济月度数据","单次限量：全量月度序列一次返回，无分页上限"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/w515ivba)

### 固定资产投资

`GET /gateway/api/v1/market/data/economic/china-fixed-asset-investment` · **limited** · HTTP 200 · 样本 295 行
- 入参 —。样本 `{}`。
- 出参 `month`、`investment`、`yoy`、`mom`、`cumulative`、`unit`、`currency`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：宏观经济月度数据","单次限量：全量月度序列一次返回，无分页上限"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/vp2bmxs5)

### 工业增加值

`GET /gateway/api/v1/market/data/economic/china-industrial-added-value` · **limited** · HTTP 200 · 样本 312 行
- 入参 —。样本 `{}`。
- 出参 `month`、`yoy`、`cumulative_yoy`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：宏观经济月度数据","单次限量：全量月度序列一次返回，无分页上限"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/2tsc1z6m)

### 社零

`GET /gateway/api/v1/market/data/economic/china-retail-sales` · **limited** · HTTP 200 · 样本 307 行
- 入参 —。样本 `{}`。
- 出参 `month`、`current`、`yoy`、`cumulative`、`cumulative_yoy`、`unit`、`currency`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：宏观经济月度数据","单次限量：全量月度序列一次返回，无分页上限"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/hped3tpp)

### 存款准备金率

`GET /gateway/api/v1/market/data/economic/china-reserve-ratio` · **limited** · HTTP 200 · 样本 323 行
- 入参 —。样本 `{}`。
- 出参 `date`、`reserve_ratio_small_medium`、`reserve_ratio_large`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：宏观经济月度数据","单次限量：全量序列一次返回，无分页上限"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/cl9tjf4p)

### 税收

`GET /gateway/api/v1/market/data/economic/china-tax-revenue` · **limited** · HTTP 200 · 样本 193 行
- 入参 —。样本 `{}`。
- 出参 `month`、`monthly_revenue`、`cumulative_revenue`、`yoy_growth`、`mom_growth`、`monthly_yoy_growth`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：宏观经济月度数据","单次限量：全量月度序列一次返回，无分页上限"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/ht6ox0mg)

### 美国经济指标

`GET /gateway/api/v1/market/data/economic/us-economic` · **limited** · HTTP 200 · 样本 323 行
- 入参 `type` string 必填（指标类型，枚举值见下表）。样本 `{"type":"ism-manufacturing"}`。
- 出参 `month`、`prev_value`、`current_value`、`release_date`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：美国宏观经济月度/季度数据","单次限量：全量序列一次返回，无分页上限"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/vatd7paf)

### 中债收益率曲线日度

`GET /gateway/api/v1/market/data/chinabond-yield-daily` · **limited** · HTTP 200 · 样本 5 行
- 入参 `start_date` string 必填（开始日期，格式 YYYYMMDD）；`end_date` string 必填（结束日期，格式 YYYYMMDD，不能早于 start_date）；`curve_name` string 可选（收益率曲线名称，精确匹配，不能是空白字符串）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 100，范围 1–1000）。样本 `{"start_date":"20260701","end_date":"20260731","page":"1","page_size":"5"}`。
- 出参 `curve_name`、`trade_date`、`y_3m`、`y_6m`、`y_1y`、`y_3y`、`y_5y`、`y_7y`、`y_10y`、`y_30y`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[1000],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按中债发布节奏更新。不同 'curve_name' 的起始时间、发布日期和期限点不同；例如部分曲线没有 30 年期限，其 'y_30y' 为 'null'。","单次限量：分页返回，默认 'page=1'、'page_size=100'，'page_size' 最大 1000。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/fubopatp)

### HIBOR日度利率

`GET /gateway/api/v1/market/data/hibor-daily` · **known_issue** · HTTP 200 · 样本 5 行
- 入参 `start_date` string 必填（开始日期，格式 YYYYMMDD）；`end_date` string 必填（结束日期，格式 YYYYMMDD，不能早于 start_date）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 100，范围 1–1000）。样本 `{"start_date":"20260701","end_date":"20260731","page":"1","page_size":"5"}`。
- 出参 `trade_date`、`on_rate`、`w1`、`w2`、`m1`、`m2`、`m3`、`m4`、`m5`、`m6`、`m7`、`m8`、`m9`、`m10`、`m11`、`m12`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[1000],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：跟随香港银行公会发布节奏；香港市场假日、周末和未发布日无记录。个别历史日期或期限可为空，接口不插值、补算或前值填充。","单次限量：分页返回，默认 'page=1'、'page_size=100'，'page_size' 最大 1000。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 22 日的七个期限完全一致；12 月期 22/22 不同，Tushare 12m 在这批样本与其 2m 相同，香港金管局公网接口未取回，12 月期暂缓。
- [官网规格](https://market.ft.tech/gateway/doc/p/wcjgmvoj)

### 国际基准利率日度

`GET /gateway/api/v1/market/data/libor-daily` · **limited** · HTTP 200 · 样本 5 行
- 入参 `start_date` string 必填（开始日期，格式 YYYYMMDD）；`end_date` string 必填（结束日期，格式 YYYYMMDD，不能早于 start_date）；`currency` string 可选（币种代码，精确匹配、大小写不敏感，例如 USD，不能是空白字符串）；`tenor` string 可选（期限，精确匹配、大小写不敏感，例如 3M（等价 3m），不能是空白字符串）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 100，范围 1–1000）。样本 `{"start_date":"20260701","end_date":"20260731","currency":"USD","tenor":"3M","page":"1","page_size":"5"}`。
- 出参 `trade_date`、`currency`、`tenor`、`rate`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[1000],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：仅在源站有值时返回。各品种起始日期不同：GBP/JPY 隔夜约自 1997/1998 年起，EURIBOR 自 1999 年起，SOFR 自 2018 年起，€STR 自 2019 年起，CME Term SOFR 自 2020/2021 年起。","单次限量：分页返回，默认 'page=1'、'page_size=100'，'page_size' 最大 1000。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/pyj0csm9)

### SHIBOR日度利率

`GET /gateway/api/v1/market/data/shibor-daily` · **ok** · HTTP 200 · 样本 5 行
- 入参 `start_date` string 必填（开始日期，格式 YYYYMMDD）；`end_date` string 必填（结束日期，格式 YYYYMMDD，不能早于 start_date）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 100，范围 1–1000）。样本 `{"start_date":"20260701","end_date":"20260731","page":"1","page_size":"5"}`。
- 出参 `trade_date`、`on_rate`、`w1`、`w2`、`m1`、`m3`、`m6`、`m9`、`y1`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[1000],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：跟随 Shibor 官方交易日发布；周末、节假日及未发布日无记录。空值表示对应期限源数据未发布，不做插值、补算或前值填充。","单次限量：分页返回，默认 'page=1'、'page_size=100'，'page_size' 最大 1000。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 限已对照的 8 个期限。
- [官网规格](https://market.ft.tech/gateway/doc/p/3jnxyzmy)

### SHIBOR报价日度

`GET /gateway/api/v1/market/data/shibor-quote-daily` · **ok** · HTTP 200 · 样本 5 行
- 入参 `start_date` string 必填（开始日期，格式 YYYYMMDD）；`end_date` string 必填（结束日期，格式 YYYYMMDD，不能早于 start_date）；`bank` string 可选（报价行名称，精确匹配，不能是空白字符串）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 100，范围 1–1000）。样本 `{"start_date":"20260701","end_date":"20260731","bank":"中国银行","page_size":"5"}`。
- 出参 `trade_date`、`bank`、`bank_en`、`on_rate`、`w1`、`w2`、`m1`、`m3`、`m6`、`m9`、`y1`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[1000],"page_probe":"unverified","observed_row_path":"data.records","documented_limits":["数据范围：多家报价行按官方发布节奏更新；不同报价行和期限可存在缺报或空值，接口不做跨行补齐、插值或前值填充。","单次限量：分页返回，默认 'page=1'、'page_size=100'，'page_size' 最大 1000。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 中国银行 23 个日样本全部 8 个期限与 Tushare 买价列完全一致；限该银行和该字段口径。
- [官网规格](https://market.ft.tech/gateway/doc/p/optr82sd)

### 可转债历史K线

`GET /gateway/api/v1/market/data/convertible-bond-candlesticks` · **ok** · HTTP 200 · 样本 5 行
- 入参 `symbol` string 必填（单只可转债代码，如 113042.SH）；`interval_unit` string 必填（Day / Week / Month / Year，大小写不敏感）；`adjust_kind` string 可选（None（默认）/Forward/Backward；原始行情核对使用 None）；`since_ts_millis` integer 必填（起始时间；不得晚于结束时间，不能仅用 until + limit 替代）；`until_ts_millis` integer 必填（结束时间，与开始时间相差不超过 12 个自然月）；`limit` integer 可选（结果最新 K 线条数上限；建议传正整数；省略返回窗口内全部记录）。样本 `{"since_ts_millis":"1786291200000","until_ts_millis":"1786895999999","limit":"5","symbol":"113042.SH","interval_unit":"day"}`。
- 出参 `close`、`high`、`low`、`open`、`ts_millis`、`ts_millis_open`、`turnover`、`volume`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：以各标的实际历史行情覆盖为准，不保证从发行日起逐日有记录。","单次限量：无分页；所有周期单次时间跨度均不超过 12 个自然月。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 限已验证覆盖的不复权四价。
- [官网规格](https://market.ft.tech/gateway/doc/p/g1c884ww)

### 深交所可转债匹配成交

`GET /gateway/api/v1/market/data/convertible-bond/szse/matching-trades` · **limited** · HTTP 200 · 样本 1 行
- 入参 `security_code` string 可选（六位可转债证券代码，例如 `123001`。）；`trade_date` integer 可选（单个交易日，格式 `YYYYMMDD`；不能与 `start_date`、`end_date` 同时使用。）；`start_date` integer 可选（查询开始日期，格式 `YYYYMMDD`。）；`end_date` integer 可选（查询结束日期，格式 `YYYYMMDD`。）；`page` integer 可选（页码，从 `1` 开始，默认 `1`。）；`page_size` integer 可选（每页条数，默认 `50`，最大 `200`。）。样本 `{"security_code":"123112","trade_date":"20260825","page":"1","page_size":"5"}`。
- 出参 `announcement_date`、`security_code`、`security_name`、`turnover_100m_yuan`、`face_value_million_yuan`、`disclosure_reason`、`detail_api`、`created_at`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"unverified","observed_row_path":"data.records","documented_limits":["数据范围：按公告日或查询日期范围筛选的历史公开信息。","单次限量：分页；默认每页 50 条，最大 200 条。"]}`。
- 时点与边界 可见性候选列 announcement_date、disclosure_reason；完整历史公告版本和盘中可见性未验收。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/yww4hh2l)

### 深交所可转债协议成交

`GET /gateway/api/v1/market/data/convertible-bond/szse/negotiated-trades` · **limited** · HTTP 200 · 样本 1 行
- 入参 `security_code` string 可选（六位可转债证券代码，例如 `123001`。）；`trade_date` integer 可选（单个交易日，格式 `YYYYMMDD`；不能与 `start_date`、`end_date` 同时使用。）；`start_date` integer 可选（查询开始日期，格式 `YYYYMMDD`。）；`end_date` integer 可选（查询结束日期，格式 `YYYYMMDD`。）；`page` integer 可选（页码，从 `1` 开始，默认 `1`。）；`page_size` integer 可选（每页条数，默认 `50`，最大 `200`。）。样本 `{"security_code":"123247","trade_date":"20260831","page":"1","page_size":"5"}`。
- 出参 `trade_date`、`security_code`、`security_name`、`turnover_10k_yuan`、`face_value_million_yuan`、`negotiated_detail_api`、`after_hours_detail_api`、`summary_detail_api`、`created_at`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"unverified","observed_row_path":"data.records","documented_limits":["数据范围：按交易日或查询日期范围筛选的历史公开信息。","单次限量：分页；默认每页 50 条，最大 200 条。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/s3qatfk2)

### 深交所可转债定向成交

`GET /gateway/api/v1/market/data/convertible-bond/szse/directed-trades` · **limited** · HTTP 200 · 样本 1 行
- 入参 `security_code` string 可选（六位可转债证券代码，例如 `123001`。）；`trade_date` integer 可选（单个交易日，格式 `YYYYMMDD`；不能与 `start_date`、`end_date` 同时使用。）；`start_date` integer 可选（查询开始日期，格式 `YYYYMMDD`。）；`end_date` integer 可选（查询结束日期，格式 `YYYYMMDD`。）；`page` integer 可选（页码，从 `1` 开始，默认 `1`。）；`page_size` integer 可选（每页条数，默认 `50`，最大 `200`。）。样本 `{"security_code":"124024","trade_date":"20250912","page":"1","page_size":"5"}`。
- 出参 `trade_date`、`security_code`、`security_name`、`trade_price_yuan`、`face_value_million_yuan`、`turnover_10k_yuan`、`created_at`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"unverified","observed_row_path":"data.records","documented_limits":["数据范围：按交易日或查询日期范围筛选的历史公开信息。","单次限量：分页；默认每页 50 条，最大 200 条。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/axi47i8h)

### 可转债列表

`GET /gateway/api/v1/market/data/cb/cb-lists` · **ok** · HTTP 200 · 样本 1075 行
- 入参 —。样本 `{}`。
- 出参 `cb_id`、`exchange`、`full_name`、`stock_id`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：上一交易日最新快照，无历史日期入参","单次限量：全量列表返回，无分页"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 限转债代码到正股映射的交叉校验。
- [官网规格](https://market.ft.tech/gateway/doc/p/fpj2vwor)

### 东方财富美股列表

`GET /gateway/api/v1/market/data/eastmoney-us-stock-list` · **limited** · HTTP 200 · 样本 5 行
- 入参 `refresh` bool 可选（为 true 时刷新列表数据）；`page` integer 可选（页码，从 1 开始）；`page_size` integer 可选（每页数量）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `secid`、`market`、`code`、`name`、`market_value_usd`、`latest_price`、`change_pct`、`volume`、`amount`、`pe_ttm`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：列表类，最新快照（无时间维度）","单次限量：分页返回，默认 'page=1'、'page_size' 由后端定"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/h5azbbob)

### 东方财富股东增减持

`GET /gateway/api/v1/market/data/holder/stock-ggcg-em` · **limited** · HTTP 200 · 样本 5 行
- 入参 `symbol` string 可选（数据类型：全部 / 股东增持 / 股东减持，默认全部）；`page` integer 可选（页码，默认 1）；`page_size` integer 可选（每页条数，默认 50，最大 200）。样本 `{"symbol":"全部","page":"1","page_size":"5"}`。
- 出参 `stock_code`、`stock_name`、`latest_price`、`price_change_rate`、`holder_name`、`change_num_symbol`、`change_num`、`change_total_ratio`、`change_free_ratio`、`after_holder_num`、`hold_ratio`、`free_shares`、`free_shares_ratio`、`start_date`、`end_date`、`notice_date`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[200],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：按股东增持/减持类型筛选","单次限量：分页返回，默认 'page=1'、'page_size=50'，'page_size' 最大 200"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/t9hrpidk)

### A股代码变更

`GET /gateway/api/v1/market/data/stk-code-change` · **limited** · HTTP 200 · 样本 2 行
- 入参 `trade_code` string 必填（股票代码（带 .SZ/.SH 后缀），支持逗号分隔多个，如 `600848.SH` 或 `600848.SH,000001.SZ）；`start_date` string 可选（过滤区间起始日期，`YYYYMMDD` 格式）；`end_date` string 可选（过滤区间结束日期，`YYYYMMDD` 格式；与 `start_date` 同时提供时须 `start_date` ≤ `end_date）。样本 `{"trade_code":"001872.SZ"}`。
- 出参 `trade_code`、`code`、`name`、`start_date`、`end_date`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：按代码变更日期查询（覆盖 1993 年以来 A 股代码变更记录，含沪深主板代码迁移及新三板→北交所代码升板）","单次限量：无分页，按 'trade_code' 返回该股票全部代码变更记录；多 'trade_code'（逗号分隔）时合并返回"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/yuzopjw5)

### A股状态变更

`GET /gateway/api/v1/market/data/stk-status-change` · **limited** · HTTP 200 · 样本 1 行
- 入参 `trade_code` string 可选（股票代码（带 .SZ/.SH 后缀），支持逗号分隔多个，如 `600848.SH` 或 `600848.SH,000001.SZ`；不填表示不按代码过滤）；`change_date` string 可选（变更日期，精确过滤，`YYYYMMDD` 格式）；`change_type` string 可选（变更类型，精确过滤，常见值如 `上市`、`退市`、`暂停上市）。样本 `{"trade_code":"600848.SH","change_type":"上市"}`。
- 出参 `trade_code`、`name`、`change_date`、`change_type`、`change_details`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：按变更日期查询（覆盖 1990 年以来 A 股状态变更记录，含上市、暂停上市、终止上市、退市整理期等类型）","单次限量：无分页；'trade_code' 未填时可能返回全表结果，调用方需注意响应大小"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/2zhtv2q3)

### 第N个交易日

`GET /gateway/api/v1/market/data/time/get-nth-trade-date` · **limited** · HTTP 200 · 样本 1 行
- 入参 `n` integer 必填（需要获取的前 N 个交易日，N >= 1）。样本 `{"n":"5"}`。
- 出参 `current_date`、`n`、`nth_trade_date`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":null,"documented_limits":["数据范围：实时计算（基于交易日历，无固定数据范围）","单次限量：单次一个 N 值"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 样本的前 5 个交易日与 QMT 计数一致；单样本。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/ocqw0qc8)

### 期货合约历史K线

`GET /gateway/api/v1/market/data/futures/kline` · **known_issue** · HTTP 200 · 样本 2 行
- 入参 `symbol` string 必填（期货合约代码，例如 `A2611`、`CU2612`；不区分大小写。）；`interval` string 可选（K 线周期，默认 `daily`；可选 `daily`、`weekly`、`monthly`、`quarterly`、`yearly`。）；`start` integer 可选（起始时间戳，单位毫秒，闭区间。）；`end` integer 可选（结束时间戳，单位毫秒，闭区间；不能单独传入。）；`limit` integer 可选（返回的最新 K 线条数，默认 500。）。样本 `{"symbol":"A2611.DCE","interval":"daily","start":"1790784000000","end":"1791647999000","limit":"5"}`。
- 出参 `symbol`、`datetime`、`trade_date`、`open`、`high`、`low`、`close`、`volume`、`amount`、`vwap`、`open_interest`、`dominant_contract`、`forward_factor`、`backward_factor`。
- 响应路径 `$` `code`、`message`、`data`；`data` `items`、`total`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data.items","documented_limits":["数据范围：支持日、周、月、季、年 K 线；周、月、季、年 K 线由历史日 K 线聚合生成。","单次限量：'limit' 默认 500；时间范围不超过 12 个自然月。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 两天两源开收一致，高低价、量和持仓量有偏差，需对齐交易日与夜盘划分。
- [官网规格](https://market.ft.tech/gateway/doc/p/j3w50zz7)

### 股票历史ST状态

`GET /gateway/api/v1/market/data/stock-st-history` · **limited** · HTTP 200 · 样本 4 行
- 入参 `symbol` string 必填（股票代码（带 .SH/.SZ 后缀），逗号分隔支持批量，去重后最多 50 只，如 `600735.SH,000004.SZ）；`st_type` string 可选（阶段类型过滤，取值：`ST`、`*ST`、`PT`、`退市整理期）。样本 `{"symbol":"600735.SH"}`。
- 出参 `symbol`、`st_type`、`st_name`、`start_date`、`end_date`、`delist_end`、`reason`、`publish_date`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：19980428 至今（按事件 st_date）","单次限量：'symbol' 逗号分隔批量最多 50 只；不设分页，一次返回全部阶段区间"]}`。
- 时点与边界 可见性候选列 publish_date；完整历史公告版本和盘中可见性未验收。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/hs1q3li4)

### 招股书列表

`GET /gateway/api/v2/market/data/announcements/stock-prospectuses` · **limited** · HTTP 200 · 样本 5 行
- 入参 `stock_code` string 可选（股票代码；按标的查询时必填，支持裸代码、短后缀和长后缀）；`start_date` string 可选（披露日期 YYYYMMDD；未提供 stock_code 时必填）；`end_date` string 可选（披露日期 YYYYMMDD；不填默认等于 start_date，传入时必须等于 start_date）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 20，最大 500）。样本 `{"start_date":"20260901","end_date":"20260901","page":"1","page_size":"5"}`。
- 出参 `stock_code`、`stock_name`、`announcement_title`、`announcement_time`、`column_type`、`url_hash`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：上海证券交易所、深圳证券交易所和北京证券交易所公开披露的招股书及相关发行文件","单次限量：默认 'page=1'、'page_size=20'，'page_size' 最大 500；按日期查询时只支持单日，'start_date' 必须等于 'end_date'"]}`。
- 时点与边界 可见性候选列 announcement_title、announcement_time；完整历史公告版本和盘中可见性未验收。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/xppnfsz6)

### 东方财富ETF资金流

`GET /gateway/api/v1/market/data/eastmoney-etf-flow` · **limited** · HTTP 200 · 样本 1 行
- 入参 `symbol` string 可选（ETF 代码，如 `159231`；也支持带交易所后缀的代码，如 `159231.SZ）；`trade_date` string 可选（交易日，格式 `YYYYMMDD）；`start_date` string 可选（区间起始日，格式 `YYYYMMDD`；需与 `end_date` 同时提供）；`end_date` string 可选（区间结束日，格式 `YYYYMMDD`；需与 `start_date` 同时提供）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 100，范围 1–1000）。样本 `{"symbol":"159231.SZ","start_date":"20260920","end_date":"20260921","page":"1","page_size":"5"}`。
- 出参 `code`、`trade_date`、`close`、`change_pct`、`main_net`、`main_pct`、`xl_net`、`xl_pct`、`l_net`、`l_pct`、`m_net`、`m_pct`、`s_net`、`s_pct`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data.records","documented_limits":["数据范围：ETF 日资金流；传入 'trade_date' 查询指定交易日，传入日期区间查询区间记录，不传日期条件时返回接口可用的全部记录。数据从20260316起始至今。","单次限量：分页返回，默认 'page=1'、'page_size=100'，最大 'page_size=1000'。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/nh3wc690)

### 同花顺板块成分股

`GET /gateway/api/v1/market/data/ths-board-constituents` · **limited** · HTTP 200 · 样本 5 行
- 入参 `board_code` string 可选（板块代码，精确匹配，如 `300082`（概念）、`881101`（行业）、`882001`（地域）、`A`（csrc）；与 `board_name` 至少传一个）；`board_name` string 可选（板块名称，精确匹配，如 `军工`；与 `board_code` 至少传一个；概念板块建议用此参数）；`board_type` string 可选（板块类型：`industry` / `concept` / `region` / `csrc`；用于同名板块消歧）；`date` string 可选（查询日期，格式 `YYYYMMDD`；不传返回当前成分股）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页数量，默认 100，范围 1–1000）。样本 `{"board_code":"300082","page":"1","page_size":"5"}`。
- 出参 `board_code`、`board_name`、`stock_code`、`stock_name`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[1000],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：成分股进出记录自 **20260907** 起采集，**无历史回填**，且各类板块起始日不同（行业 20260907 / 概念 20260908 / 地域、csrc 20260909）。查询日早于该板块**首次采集日**时，按该板块首次采集日的名单返回，不会返回空。","单次限量：分页返回，默认 'page=1'、'page_size=100'，'page_size' 最大 1000。调用方可根据返回的 'pages' 逐页获取全部成分股。最大板块（如「融资融券」3872 只、「制造业」3844 只）需翻页取全。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/sbu6tt44)

### 股票日K快照

`GET /gateway/api/v1/market/data/stock-candlesticks-daily` · **limited** · HTTP 200 · 样本 5 行
- 入参 `trade_date` string 必填（交易日，格式 `YYYYMMDD）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页返回条数，默认 200，取值范围 1～500；兼容别名 `pageSize）。样本 `{"trade_date":"20261008","page":"1","page_size":"5"}`。
- 出参 `trade_code`、`close`、`high`、`low`、`open`、`ts_millis`、`ts_millis_open`、`turnover`、`volume`、`turnover_rate`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：指定交易日的普通 A 股日 K，不包含 ETF、可转债、指数等其他标的类型","单次限量：分页返回，默认 'page=1'、'page_size=200'，单页最多 500 条"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 只验证平安银行一日四价。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/6b24gsjc)

### A股代码变更时间线

`GET /gateway/api/v1/market/data/stk_code_change_timeline` · **limited** · HTTP 200 · 样本 251 行
- 入参 —。样本 `{}`。
- 出参 `stock_name`、`new_code`、`new_code_start`、`old_code`、`old_code_start`、`old_code_end`、`old_last_trade_dt`、`new_first_trade_dt`、`market`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：覆盖 1993 年以来 A 股代码变更记录。","单次限量：无分页，一次性返回全部代码变更记录。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/0a0mfc8k)

### 上金所现货品种

`GET /gateway/api/v1/market/data/sge-spot-description-all` · **limited** · HTTP 200 · 样本 19 行
- 入参 `category` string 可选（品种分类筛选：`spot_full` 现货实盘 / `spot_forward` 现货即期 / `spot_deferred` 现货延期交收；不传返回全部分类）；`active_only` boolean 可选（true` 仅返回活跃品种（17 只）；不传、`false` 或空串返回全部（含 2 只已下架品种））。样本 `{}`。
- 出参 `symbol`、`exchange`、`type`、`symbol_cn_name`、`listed_date`、`de_listed_date`、`market_tplus`、`trading_hours`、`contract_multiplier`、`margin_rate`、`round_lot`、`category`、`official_code`、`limit_pct`、`min_move`、`quote_unit`、`settle_rule`。
- 响应路径 `$` `code`、`message`、`data`。
- 分页与上限 `{"documented_max_rows":[19],"page_probe":"unverified","observed_row_path":"data","documented_limits":["数据范围：品种主档快照，随官网更新，每天 17:30 更新；","单次限量：无分页，一次返回满足过滤条件的全部品种，最多 19 只。"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/jzxudwbp)

### 股指期货与指数深度行情

`GET /gateway/api/v1/market/data/index-fut/depth` · **limited** · HTTP 200 · 样本 15 行
- 入参 `trade_date` string 可选（单日查询日期，格式必须为 `YYYYMMDD`；不传日期参数时查询最新交易日。与 `start_date`、`end_date` 互斥，不能传空值。）；`start_date` string 可选（历史区间起始交易日，格式必须为 `YYYYMMDD`；必须与 `end_date` 同时传入，不能传空值。）；`end_date` string 可选（历史区间结束交易日，格式必须为 `YYYYMMDD`；必须与 `start_date` 同时传入，不能传空值，不能早于 `start_date`，且与起始日期间隔不能超过 3 年。）；`code_prefix` string 可选（品种筛选，支持 `IF`、`IC`、`IM`、`IH`，不区分大小写；不传返回全部品种，传空值返回 HTTP `400`。）。样本 `{"trade_date":"20261030","code_prefix":"IF"}`。
- 出参 `trade_date`、`code_prefix`、`delivery_code`、`expire_date`、`days_left`、`price`、`volume`、`open_interest`、`dividend_config`、`index_price`、`basis`、`div_basis`、`div_basis_ratio_pct`、`basis_daily_pct`、`basis_ann_pct`、`basis_ann_nodiv_pct`、`timestamp`、`symbol_id`、`name`、`price_full`、`price_quick`、`ex_id`、`index_symbol_id`、`fut_symbol_id`、`multiplier`、`symbol_name`。
- 响应路径 `$` `code`、`message`、`data`；`data` `count`、`futures`、`index`、`instrument_map`；`data.instrument_map` `fut_info`、`index_info`；`data.futures[]` `trade_date`、`code_prefix`、`delivery_code`、`expire_date`、`days_left`、`price`、`volume`、`open_interest`、`dividend_config`、`index_price`、`basis`、`div_basis`、`div_basis_ratio_pct`、`basis_daily_pct`、`basis_ann_pct`、`basis_ann_nodiv_pct`、`timestamp`；`data.index[]` `trade_date`、`symbol_id`、`name`、`price_full`、`price_quick`；`data.instrument_map.fut_info[]` `code_prefix`、`ex_id`、`symbol_id`、`index_symbol_id`、`fut_symbol_id`、`multiplier`、`symbol_name`；`data.instrument_map.index_info[]` `code_prefix`、`ex_id`、`symbol_id`、`index_symbol_id`、`fut_symbol_id`、`multiplier`、`symbol_name`。
- 分页与上限 `{"documented_max_rows":[],"page_probe":"unverified","observed_row_path":null,"documented_limits":["数据范围：按交易日查询；历史数据自 '20261030' 起","单次限量：全量返回，无分页。历史区间内 'futures' 与 'index' 按闭区间返回每日数据；'instrument_map' 只返回一份。单次最长 3 年"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。 样本行数合计顶层数组，分数组行数见 sample_rows_by_path。
- [官网规格](https://market.ft.tech/gateway/doc/p/7am2phuz)

### 全市场公告列表

`GET /gateway/api/v2/market/data/announcements/market-announcements` · **limited** · HTTP 200 · 样本 5 行
- 入参 `keyword` string 可选（公告标题关键字，子串匹配；去首尾空格后最长 60 字符）；`category` string 可选（公告分类，22 个允许值逗号分隔多选，任一命中即返回）；`stock_code` string 可选（股票代码；支持裸代码、短后缀、长后缀与冒号格式）；`start_date` string 可选（起始日期 YYYYMMDD；单独提供时查询该单日）；`end_date` string 可选（结束日期 YYYYMMDD；不能单独提供，须与 start_date 成对使用）；`plate` string 可选（板块，取值 sh / sz / sz_chi_next / sh_star / bj，逗号分隔多选）；`column_type` string 可选（栏目，取值 stock / hke / fund / bond，逗号分隔多选）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 20，最大 500）。样本 `{"page":"1","page_size":"5"}`。
- 出参 `stock_code`、`stock_name`、`announcement_title`、`announcement_time`、`categories`、`plate`、`column_type`、`url_hash`。
- 响应路径 `$` `code`、`message`、`data`；`data` `pageNum`、`pageSize`、`total`、`pages`、`records`；`data.records[].categories[]` `<str>`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"confirmed_at_1_2","observed_row_path":"data.records","documented_limits":["数据范围：公告披露时间 2026-01-01 起至今；更早年份暂未收录","单次限量：默认 'page=1'、'page_size=20'，'page_size' 最大 500"]}`。
- 时点与边界 可见性候选列 announcement_title、announcement_time；完整历史公告版本和盘中可见性未验收。 暂不准入可信数据源。 通过样本结构核验，历史质量与正式用途见既有验收评级。
- [官网规格](https://market.ft.tech/gateway/doc/p/3eyc3hn0)

### 定期报告列表

`GET /gateway/api/v2/market/data/announcements/periodic-reports` · **blocked_403** · HTTP 403 · 样本 — 行
- 入参 `stock_code` string 可选（股票代码；支持裸代码、短后缀与长后缀（不支持冒号格式））；`report_type` string 可选（报告类型：annual / semi_annual / q1 / q3）；`report_year` integer 可选（报告年份，如 2025）；`document_variant` string 可选（文件版本类型：full / summary / english）；`page` integer 可选（页码，从 1 开始，默认 1）；`page_size` integer 可选（每页条数，默认 20，最大 500）。样本 `{"stock_code":"000637.SZ","page":"1","page_size":"5"}`。
- 出参 —。
- 响应路径 `$` `code`、`data`、`msg`；`data` `reason`。
- 分页与上限 `{"documented_max_rows":[500],"page_probe":"unverified","observed_row_path":null,"documented_limits":["数据范围：报告年份 1999 年起至今；披露日期最早 2000-01-18","单次限量：默认 'page=1'、'page_size=20'，'page_size' 最大 500"]}`。
- 时点与边界 业务日期是观测标签；未核验对应历史发布时间或修订版本。 免费 Key 不可用。 当前本机免费权限拒绝访问。
- [官网规格](https://market.ft.tech/gateway/doc/p/6ktm9ygz)

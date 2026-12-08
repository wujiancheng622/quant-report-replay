# 量化数据源能力画像（QMT 8002 / Tushare 5000积分 / FtShare 免费版）

> **核验日期**：2026-12-08  
> **机器可读文件**：`strategy_research_pipeline/data_source_capability_profile.json`  

> **数据优先级硬规则**：**QMT 8002 第一优先级**（凡 QMT 有数据且无已知缺陷/质量瑕疵的字段一律以 QMT 为准）→ **Tushare 5000 积分第二优先级**（补齐 QMT 缺失或有缺陷的字段，如退市股全宇宙、每日市值/换手/PE-PB、历史停复牌/涨跌停、中信/申万历史行业、指数权重、两融资金流等）→ **FtShare 免费版第三优先级**（交叉校验与宏观补充）。


> **缓存与实时拉取硬规则**：**默认实时现拉，不盲目走缓存。**凡拉取速度快（秒级/分钟级）或存在回溯重算/修订可能的接口（前复权价格、复权因子、分红除权、财务报表、行业成分、股票列表/更名/退市状态），一律实时现拉；仅历史已收盘且严格不可变的大体量原始表（历史不复权日线、历史每日涨跌停价、历史停复牌）在必要时才考虑只读冷缓存。完整逐接口清单（QMT 14 + Tushare 77 + FtShare 168）见同目录 `data_source_capability_profile.json` 的 `interface_catalog` 字段。

> **安全边界**：本画像仅使用只读接口（QMT 仅连 `127.0.0.1:8002`，绝不触碰交易端口 `8001/8003`；不落盘任何 API Key/Token）。

---

## 一、三大数据源定位与实测结论

### 1. Tushare Pro（付费 5000 积分套餐）—— 研究与 PIT 基本面主源
- **官方权限与频次**：500 次/分钟，常规数据无每日总量上限（参考 `https://tushare.pro/document/1?doc_id=290`）。
- **本次实测（77 个核心量化接口）**：**73 个返回有效数据**，1 个正常空表（`stock_basic` 暂停上市 `P`），仅 **3 个明确无权限（40203）**。
- **已验证可用核心能力**：
  - **全市场股票池（无幸存者偏差）**：`stock_basic`（在市 `L` + 退市 `D` + 暂停 `P`）、`namechange`、`stock_company`、`new_share`、`trade_cal`。
  - **行情/复权/估值/交易约束**：`daily`、`weekly`、`monthly`、`adj_factor`、`daily_basic`（18 字段含 `total_mv`/`circ_mv`/`turnover_rate`/`pe_ttm`/`pb`）、`stk_limit`（每日涨跌停价）、`suspend_d`（每日停复牌）、`bak_daily`、`stk_factor`/`stk_factor_pro`（261 字段）。
  - **PIT 财务与分红**：`income`（85 字段）、`balancesheet`（152 字段）、`cashflow`（97 字段）、`fina_indicator`（108 字段）、`dividend`（14 字段）、`forecast`、`express`、`fina_audit`、`fina_mainbz`、`disclosure_date`（均含公告日期 `ann_date`/`f_ann_date`）。
  - **行业历史归属（申万 + 中信双全！）**：`index_classify (SW2021)`、`index_member_all`、`sw_daily`、`ci_index_member`（**中信历史成分实测可用**）、`ci_daily`。
  - **指数/ETF/公募/转债**：`index_basic`/`index_daily`/`index_weight`/`index_dailybasic`；`etf_basic`/`fund_basic`/`fund_daily`/`fund_adj`/`fund_nav`/`fund_div`/`fund_share`/`fund_portfolio`；`cb_basic`/`cb_daily`/`cb_issue`/`cb_call`/`cb_rate`/`cb_share`。
  - **两融/资金流/股东/衍生品**：`margin`/`margin_detail`/`moneyflow`/`moneyflow_hsgt`/`hk_hold`/`top_list`/`top_inst`/`stk_holdernumber`/`top10_holders`/`top10_floatholders`/`repurchase`/`share_float`/`pledge_stat`/`fut_basic`/`fut_daily`/`opt_basic`/`shibor`。
- **实测明确无权限（40203）**：
  - `cb_price_chg`（可转债转股价变动，独立付费 500 元/年）
  - `stk_auction`（当日集合竞价，独立付费 500 元/年）
  - `yc_cb`（中债国债收益率曲线）
- **试用限额提醒（不可当无限制主源）**：`stk_mins`、`cyq_perf`/`cyq_chips`、`broker_recommend`/`report_rc`、`hk_daily`/`us_daily` 本次单次抽测返回了数据，但按官方 5000 积分政策属于独立付费或 10000 积分特色数据，有每日试用上限；**分钟线批量拉取必须走 QMT 8002**。

### 2. QMT `127.0.0.1:8002`（券商版 QMT 本地只读网关）—— 分钟线/实时盘口与本地财务备源
- **本次实测（全部 14 个 OpenAPI 接口）**：全部 `200 OK` 可用（`role=market`, `connected=true`, `write_ready=false`）。
- **已验证能力**：
  - **行情与分钟线**：`GET /api/v1/market_data`、`POST /api/v1/market_data/batch` 支持股票/ETF/指数/转债的 `1d` / `1m` / `5m` 及不复权/前复权/后复权（含 `suspendFlag`）。
  - **实时 5 档盘口**：`GET /api/v1/tick?stock_code=...`（含 `askPrice/bidPrice/askVol/bidVol`）。
  - **板块与合约**：`GET /api/v1/sectors`（33 个板块）、`GET /api/v1/sector_stocks?sector_name=...`（如沪深A股 5225 只）、`GET /api/v1/instrument`（含当日 `UpStopPrice`/`DownStopPrice`/`PreClose`/`OpenDate`）、`trading_calendar`/`trading_dates`、`dividends`。
  - **本地 PIT 财务 8 表**：`GET /api/v1/financial/tables`、`GET /api/v1/financial/status`、`POST /api/v1/financial/query` 已落盘 **5,230 只 A 股本地 DAT**（最新 mtime `2026-11-17`，涵盖 `ASHAREBALANCESHEET`/`ASHAREINCOME`/`ASHARECASHFLOW`/`PERSHAREINDEX`/`CAPITALSTRUCTURE`/`SHAREHOLDER`/`TOP10HOLDER`/`TOP10FLOWHOLDER`，支持 `as_of` PIT 查询）。
- **券商版 QMT 边界**：板块仅含当前存续标的（无完整退市股，不可单作历史全市场股票池）；不提供历史每日市值/换手/PE-PB 面板、中信/申万历史行业变动、两融/龙虎榜/资金流。

### 3. FtShare 免费版（`market.ft.tech`）—— 第三方交叉校验与宏观补充源
- **全量目录验收（结合本地 2026-11-16 168 项三源核验矩阵 + 2026-12-08 在线复核）**：
  - 免费版共 **168 个接口**，其中 **167 项 HTTP 200 返回内容**，仅 **1 项返回 403**（`定期报告列表` `/api/v2/market/data/announcements/periodic-reports`）。
  - 严格三源验收分级：**19 项限定用途通过**、25 项局部对照暂缓准入、110 项待准确性验收、13 项存在已知问题暂缓准入、1 项 403 不可用。
- **准入的 19 项限定用途**：股票K线（不复权）、股票复权因子（共同末日归一）、标的昨收价、内地交易日历、股票分红记录（已实施现金分红复核）、股票列表、ETFK线（已核实覆盖）、ETF复权因子、基金净值明细、指数K线（固定后缀已核实窗口）、东方财富个股估值（收盘价/PE_TTM）、CPI/PMI/PPI/LPR/SHIBOR日度/SHIBOR报价、可转债历史K线、可转债列表。
- **严禁作为主源的已知坑**：A股现金流量表（不作历史 PIT 财务主源）、申万行业日度指标（PE/PB 加权口径差异）、两融偿还额、股票IPO（PE/发行量口径差异）、期货K线（夜盘交易日偏差）、2016-12 部分 ETF 缺口、`000300.SH` 与 `000300.CSI` 早期窗口差异。

---

## 二、研报复现准入速查表（支持 vs 不支持）

| 数据域 | 状态 | 首选数据源 | 备用 / 交叉源 | 关键限制说明 |
|---|---|---|---|---|
| 交易日历 | **支持** | Tushare `trade_cal` | QMT 8002 / FtShare | 三源齐备 |
| A股历史股票池（含退市/改名） | **支持** | Tushare `stock_basic(L/D/P)` + `namechange` | 无 | 严禁用 QMT 板块代替历史全样本 |
| A股日线 + 复权因子 | **支持** | Tushare `daily` + `adj_factor` | QMT 8002 / FtShare | 三源齐备 |
| A股每日总市值/流通市值/换手/PE/PB | **支持** | Tushare `daily_basic` | FtShare(仅抽样核验) | 主用 Tushare |
| A股每日停复牌 + 涨跌停价 | **支持** | Tushare `suspend_d` + `stk_limit` | QMT 8002(当日/辅助) | 主用 Tushare |
| A股分红送转拆并 | **支持** | Tushare `dividend` + `adj_factor` | QMT 8002 / FtShare | 三源齐备 |
| A股 PIT 三大财务报表 & 财务指标 | **支持** | Tushare `income`/`balancesheet`/`cashflow`/`fina_indicator` | QMT 8002 `/api/v1/financial/query` | 均含 PIT 公告日；禁把 FtShare 作主源 |
| 申万 2021 历史行业分类与指数 | **支持** | Tushare `index_classify` + `index_member_all` + `sw_daily` | FtShare(待验收) | 主用 Tushare |
| 中信历史行业分类与指数 | **支持** | Tushare `ci_index_member` + `ci_daily` | 无 | **已实测通过** |
| 宽基指数行情与历史成分权重 | **支持** | Tushare `index_daily` + `index_weight` + `index_dailybasic` | QMT 8002 / FtShare | 主用 Tushare |
| ETF / 公募基金日线、复权、净值 | **支持** | Tushare `etf_basic`/`fund_daily`/`fund_adj`/`fund_nav` | QMT 8002 / FtShare | FtShare 需防 2016-12 缺口 |
| 可转债日线、条款、强赎、余额 | **支持** | Tushare `cb_basic`/`cb_daily`/`cb_call`/`cb_rate`/`cb_share` | QMT 8002 / FtShare | 缺转股价变动历史 `cb_price_chg` |
| 1m / 5m 分钟线 & 实时 5 档盘口 | **支持** | QMT 8002 `market_data(1m/5m)` + `tick` | 无 | Tushare 分钟线为独立付费，走 QMT |
| 两融 / 资金流 / 北向 / 龙虎榜 / 股东 | **支持** | Tushare `margin`/`moneyflow`/`hk_hold`/`top_list` 等 | 无 | 主用 Tushare |
| 国内宏观（CPI/PMI/PPI/LPR/Shibor） | **支持** | Tushare `shibor` + FtShare 宏观 | 无 | 缺中债国债曲线 `yc_cb` |
| **历史集合竞价明细** | **不支持** | — | — | Tushare `stk_auction` 返回 `40203`（独立付费） |
| **可转债历史转股价变动** | **不支持** | — | — | Tushare `cb_price_chg` 返回 `40203`（独立付费） |
| **中债国债收益率曲线** | **不支持** | — | — | Tushare `yc_cb` 返回 `40203` |
| **全市场历史一致预期 / 卖方盈利预测** | **受限（不支持批量）** | — | — | 5000 积分无 10000 积分全量特色权限 |
| **新闻 / 公告 PDF / 研报全文 NLP 语料** | **不支持** | — | — | Tushare 独立付费；FtShare 定期报告 `403` |
| **全市场历史 Level-2 逐笔委托/成交** | **不支持** | — | — | 仅 QMT 8002 有盘中实时 5 档快照 |

---

## 三、当前研报（西部证券《现金流指数的复现和增强》）11 项字段核验结论

**结论：11/11 全部满足，无需任何行业或指标代理！**
- `calendar/CN` → Tushare `trade_cal`
- `a_share_universe` → Tushare `stock_basic (L/D/P)` + `namechange`
- `a_share_daily_ohlcv` → Tushare `daily`
- `a_share_turnover` → Tushare `daily_basic`
- `a_share_suspension` → Tushare `suspend_d`
- `a_share_price_limits` → Tushare `stk_limit`
- `a_share_corporate_actions` → Tushare `adj_factor` + `dividend`
- `a_share_daily_market_cap` → Tushare `daily_basic (total_mv/circ_mv)`
- `pit_financial_cashflow_balance_sheet_income` → Tushare `cashflow` + `balancesheet` + `income` + `fina_indicator`（QMT 8002 本地 5230 只 DAT 可交叉校验）
- `pit_dividend_4y_history` → Tushare `dividend`
- `industry_classification_history` → Tushare `ci_index_member`（中信历史行业直接支持！）+ `index_member_all`（申万 2021 历史行业）

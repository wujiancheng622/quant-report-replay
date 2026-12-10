# 共享基础数据湖（`cn_daily_v1`）与 Stage 4.5 实时数据复核门禁设计及代码映射

## 1. 核心架构与设计原则

本方案在量化策略研究流水线（`strategy_research_pipeline`）中引入四层协同保障，解决 Stage 3 反复全量拉数超时问题，同时从机制上消除“缓存复权漂移 / 数据污染导致策略虚高”的风险：

1. **只存不可变/低漂移高频底座（禁止存前复权 QFQ 与小众/分钟数据）**
   - `CORE_TABLES` 包含 15 张核心基础表。大表以 Zstd Parquet 按年分区。
     - 日历与股票名录：`trade_cal`（`is_open` 规范为 `int8`）、`stock_basic`、`namechange`
     - 原始未复权行情与后复权因子：`daily_raw`、`adj_factor`、`stk_limit`（显式编码北交所/首日无涨跌停 `has_price_limit`）、`suspend_d`、`daily_basic`
     - 严格 PIT 公司行为与财务：`dividend`（实施记录按 `max(ann_date, imp_ann_date)` 可见）、`financial_pit`（按 `max(ann_date, f_ann_date)` 可见）
     - PIT 行业与指数：`industry_pit`（严格左闭右开 `in_date <= signal_date < out_date`）、`index_daily`、`index_weight`、`etf_daily_raw`、`cb_daily_raw`
   - 策略代码如需复权，仅在内存中由 `daily_raw × adj_factor` 按回测截止日动态计算，绝不落盘任何前复权价格。

2. **世代不可变快照 + 单一权威提交点 + 跨源对账**
   - 每次更新在独立暂存目录 `staging/<snapshot_id>/tables/` 内完成，受 OS 级文件锁（Windows `msvcrt.locking` / Linux `fcntl.flock`）保护。
   - **全重叠历史漂移检测**：对 `daily_raw` 的 6 个 OHLCV/成交额列与 `adj_factor` 做全重叠主键比对；一旦发现上游历史修数，强制触发按单股分段（每段 5 年）全历史重拉，且严格校验重拉结果必须覆盖所有既有交易日、触发漂移日和本次入参日（缺行或前缀截断直接中止事务）。
   - **暂存快照跨源对账**：提交前直接读取 `tx.read_staged_table('daily_raw')` 与 QMT 8002 只读原始收盘价逐键对账；仅剔除可证实的**全天停牌**（`suspend_type=='S'` 且无盘中时段、无同日 `R` 复牌、且 `daily_raw` 无成交记录），盘中临停必须参与对账。
   - **单一权威提交点**：先原子写入不可变 `snapshots/<snapshot_id>/manifest.json`，再原子替换 `current.json` 作为唯一生效指针（所有读者只认 `current.json`）；兼容根 `manifest.json` 仅作尽力同步，即使被读进程占用也不撕裂已提交事务。
   - 继承父快照前校验全量清单与分区哈希。暂存区为未改分区建立硬链接，更新时原子替换对应文件。单次回放用 `open_snapshot()` 固定清单并复用校验。运维调用 `gc_snapshots(root, keep_last=7, pinned_ids=...)` 时须提供其他进程当前使用的快照 ID。
   - 日更检查最近 5 个开市日的 PIT 在市键、四张日频表覆盖和停牌修订。周度巡检负责历史行情与因子检查。初始化入口为 `data_lake_updater.py --mode bootstrap --start-date 2018-01-01`，按年分别发布。

3. **Stage 4.5 实时数据复核门禁（V1 PASS 后、Stage 5 双盲审前强制拦截）**
   - Stage 3 回测可走只读共享数据湖；一旦 V1-R6 通过（`PASS` + `evidence_status=='clear'`），主流程自动进入 Stage 4.5：
     - **隔离缓存行情与旧证据**：复制工作区时排除声明的实时输入、旧送检证据及底稿，并从 `data/` 仅保留声明的静态附表和冻结代码。
     - **零污染子进程透传**：通过子进程 `extra_env` 传入 `QUANT_DATA_LAKE_BYPASS=1`、`QUANT_LIVE_PARITY_MODE=1`、`QUANT_LIVE_PARITY_PROVENANCE_PATH`，严禁修改父进程 `os.environ`。
     - **冻结策略规则 + 独立封存实时输入**：`.kernel/lake_adapter.py` 从只读实时源重新取数，按本轮 `run_id`、UTC 时间、覆盖区间和消费文件 SHA-256 出具回执。控制器核验策略与费率规则字节后，在 `live_parity/workspace/` 内重写 `replay_inputs.json` 和 `replay_seal.json`，核账与实时 V1 使用这套封存。
     - **严格容差与双入口共享校验**：实时版必须重新通过 `account_checks`、`V1-R6 PASS`、`evidence_status=='clear'`，且满足 `|ΔCAGR| <= 50bp`、`|ΔMDD| <= 100bp`、日度收益相关性 `>= 0.999`、期末权益相对偏差 `<= 2%`、成交笔数偏差 `<= 1%`、起止日完全一致。`build_audit` 与 Stage 5 `dual_audit_runner` 共用唯一校验器 `validate_live_parity_receipt`，缺回执或元数据/指纹失配一律阻断。

4. **WSL2 孤儿进程清理（Stage 3 超时/强杀防泄露）**
   - Windows 启动器通过 `wsl.exe --exec` 启动 Linux 监护进程，每 5 秒续租，租约 20 秒失效。监护进程优先使用 systemd 用户 scope，回退时按独立进程组、进程亲缘和唯一运行标签清理。总时限采用单调时钟并在命令超时后留出 15 秒。

## 2. 本地代码实现路径总览

- 仓库根目录：`D:\src\quant-report-replay\strategy_research_pipeline\`（分支：`feat/local-neon-v4`）
- 数据湖默认根目录：`D:\QuantDataLake\cn_daily_v1\`（可通过环境变量 `QUANT_DATA_LAKE_ROOT` 覆盖）

| 模块 | 本地绝对路径 | 职责与核心函数 |
| :--- | :--- | :--- |
| 共享数据湖核心引擎 | `D:\src\quant-report-replay\strategy_research_pipeline\shared_data_lake.py` | 15 张核心表白名单、`CORE_TABLES` 规范化、OS 写锁、漂移检测、分区写时复制、`current.json` 原子发布、固定读会话 `open_snapshot`、回收 `gc_snapshots` |
| 每日盘后更新与对账脚本 | `D:\src\quant-report-replay\strategy_research_pipeline\data_lake_updater.py` | 零 LLM 确定性更新器：`select_recent_open_trade_dates`（按 `trade_cal` 取近 N 个开市日，跨长假安全）、Tushare 退避重试与 5 年分段全历史补拉、读取暂存快照 `tx.read_staged_table` 与 QMT 8002 只读接口逐键对账、严格全天停牌过滤 |
| Stage 4.5 实时复核门禁 | `D:\src\quant-report-replay\strategy_research_pipeline\live_parity_gate.py` | `ParityTolerance` 容差配置、`evaluate_live_parity`（强类型布尔/非负整数/有限权益/起止日/evidence_status 校验）、`validate_live_data_provenance`（实时取数溯源与消费哈希校验）、`validate_live_parity_receipt`（`build_audit` 与 Stage 5 共用的唯一强制校验器） |
| 流水线主编排（Stage 4.5 接入） | `D:\src\quant-report-replay\strategy_research_pipeline\web_pulse_v42_smooth.py` | `run_live_parity_reverification` 隔离旧证据、校验冻结规则、重封存实时输入，失败重试时归档旧目录，`build_audit` 验证实体回执 |
| Stage 5 双盲审入口门禁 | `D:\src\quant-report-replay\strategy_research_pipeline\dual_audit_runner.py` | `run_dual_audit_and_health` 调用 `live_parity_gate.validate_live_parity_receipt(job, state)`，强制校验 `live_parity` 元数据、文件指纹及全链路绑定 |
| WSL2 进程隔离与孤儿清理 | `runtime_placement.py`、`wsl_run_guard.py` | Windows 心跳续租、Linux 单调时钟看门狗、systemd scope 和独立进程组 |
| 自动化回归测试集 | `D:\src\quant-report-replay\strategy_research_pipeline\test_shared_data_lake_and_parity.py` | 覆盖全部 19 条第一轮 + 11 条第二轮修复的 16 组行为测试（含真实 WSL2 Ubuntu-24.04 退出码/超时/强杀孤儿清理实测） |
| 设计与路径文档 | `D:\src\quant-report-replay\strategy_research_pipeline\SHARED_DATA_LAKE_DESIGN_AND_CODE_MAP.md` | 本文档 |

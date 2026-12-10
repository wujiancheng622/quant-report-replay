# 共享数据湖（`cn_daily_v1`）、Stage 4.5 与 WSL2 清理——终版修改方案

> **定位**：本方案综合本地 Codex（第 1–2 轮实测；第 3 轮因模型管理器超时未出报告，不再重复空跑）与网页端模型深度评审（`cn_daily_v1_deep_review_20261210.md`，10 P1 + 4 P2），收敛为**一次性收口修改蓝图**。按本文档改完并通过末尾 10 项端到端验收后，冻结基础设施架构，直接投入正式 Batch 跑批，不再反复来回评审。

---

## 一、总体判断与取舍原则

- **完全采纳（必改）**：网页端评审抓出的 10 组 P1 全部击中真实工程缝隙（尤其是 `P1-01` 旧 `replay_seal` 拦截实时新行情、`P1-03` Stage 5 未验实体文件、`P1-07` 损坏父快照可被重签、`P1-08` 多表读取跨快照混用），全部纳入本轮一次性修复。
- **务实收口（避免过度设计）**：
  - 不把数据湖做成重型服务，保持本地零依赖 Parquet + 单一受控适配器 `lake_adapter.py`。
  - 历史修数明确 SLA：**盘后日更校验近 5 个开市日 + 每周一次历史因子/行情巡检 + Stage 4.5 实时兜底**（不追求每日全量重拉 20 年）。
  - WSL2 强杀回收：优先用 `systemd-run --user --scope`（若本机 Ubuntu-24.04 已开 systemd）；若未开，则用 **Windows 心跳租约文件（5s 刷新 / 20s 失效）+ 进程组/标签双杀**，把强杀回收上限从 90 分钟压到 25 秒内。

---

## 二、分模块最终修改清单（按执行顺序）

### 模块 A：Stage 4.5 实时复核与 Stage 5 门禁闭环（解决 `P1-01`、`P1-02`、`P1-03`、`P2-04`）

1. **分离“冻结规则”与“本轮实时输入封存”**（`web_pulse_v42_smooth.py`）
   - 复制 `work -> parity_work` 时：
     - 保留并校验所有冻结规则（`replay_strategy.py`、其他 `.py`、`protocol.json`、`freeze_receipt.json`、`source.txt`、`execution_profile.json`、`non_fatal_edge_policies.json`、`fee_schedule` 及策略参数 JSON/CSV）。
     - 显式排除旧行情文件、旧 `submission_evidence.json`、旧 `submission_evidence_draft.json`、以及候选 `data/` 下未声明为静态附表的缓存数据。
   - 实时回放完成后、进入 `runner.prepare_v1` / `account_checks.reconcile_account` 前：
     - 控制器确认冻结规则字节零变化。
     - 控制器在 `parity_work` 内生成**受控新封存**（重写 `parity_work/replay_inputs.json` 与 `parity_work/replay_seal.json`，仅允许本次实时拉取的数据文件哈希变更，其余冻结规则必须与原缓存 `request['files']` 逐字节一致），原 `work/` 缓存封存只读保留。
     - 这样 `account_checks.reconcile_account`、`runner.prepare_v1`、`runner.evaluate_verified` 全链路自然消费新封存，实时行情哪怕变动 0.01% 也能真正跑完核账与实时 V1 并进入容差裁决，不再被旧 seal 误杀。

2. **统一双模式受控适配器 `lake_adapter.py` + 严格溯源校验**（新增 `lake_adapter.py`，修改 `live_parity_gate.py`、`web_pulse_v42_smooth.py`、`model_backends.py`）
   - 新增 `lake_adapter.py` 并由 `mount_kernel` 挂载到 `.kernel/lake_adapter.py`：
     - **默认模式**：通过 `LakeSnapshot` 锁定单一 `snapshot_id` 只读消费共享数据湖，禁止写入。
     - **实时模式（`QUANT_DATA_LAKE_BYPASS=1`）**：直接从只读源（QMT 8002 / Tushare）拉取策略声明的全部行情与因子依赖，由适配器自动签发 `live_data_provenance.json`（含 `run_id`、源接口、UTC ISO 时间戳、起止日/实际行数、输入与消费 SHA-256）。
   - `validate_live_data_provenance` 强化：
     - `fetched_at` 必须是合法 ISO-8601 时间戳且落在 `[stage45_start_utc - 5s, now + 60s]`。
     - `coverage` 必须满足 `start_date <= end_date`、覆盖冻结窗口 `[planned_start, planned_end]`、`rows > 0`。
     - 允许实时重拉与缓存字节完全一致（不以“字节不同”作为刷新判据，而是以受控适配器签发的 `run_id` + 时间戳 + 消费哈希绑定为准）。
   - `filtered_env` 与 `model_backends.py` 显式透传 `QUANT_DATA_LAKE_ROOT`（含 Windows 路径与 WSL `/mnt/d/...` 路径映射）。

3. **Stage 5 与 `build_audit` 实体文件 + 字节哈希强校验**（`live_parity_gate.py`、`dual_audit_runner.py`）
   - `validate_live_parity_receipt(job, state)` 升级为实体验证：
     - 逐一检查以下文件**真实存在、位于 `job` 内、且当前字节 SHA-256 与绑定记录完全一致**：
       - 缓存版账本（`state['ledger']['path']`）与缓存版 `v1_result.json`（并实读确认 `screening_status=='PASS'`、`evidence_status=='clear'`）
       - 实时版账本（`live_parity/workspace/ledger.csv`）、实时版 `live_parity/v1_result.json`、实时版 `live_parity/workspace/live_data_provenance.json`
       - `r1.score_sha256` 与实际 `v1_result.json` 哈希一致（进入审计前与写入 `final_report.json` 前各校一次）。

4. **机器退出码与 Stage 4.5 重试入口**（`web_pulse_v42_smooth.py`）
   - 单任务 CLI 与 `run-batch` 将 `DATA_PARITY_MISMATCH` 视为非零失败退出码。
   - `--retry-blocked` 支持对 `DATA_PARITY_MISMATCH` 归档旧 `live_parity/` 后安全重跑。

---

### 模块 B：共享数据湖完整性、快照隔离与运维（解决 `P1-04`、`P1-05`、`P1-06`、`P1-07`、`P1-08`、`P2-02`、`P2-03`）

5. **父快照继承前强校验 + `current.json` 严禁回退旧镜像**（`shared_data_lake.py`）
   - `_clone_published_tables_to_staging` 在写锁内先调用 `verify_manifest(lake_root)`；父快照缺任何文件或任一哈希不匹配直接抛错中止，绝不跳过缺失文件重新签名。
   - `_read_published_manifest_unlocked`：只要 `current.json` 存在，必须严格校验其 `snapshot_id`、`manifest_sha256` 与 `snapshots/<id>/manifest.json` 完全一致且不越界；任何缺失或失配直接 fail-closed 报错，绝不静默回退根 `manifest.json`。

6. **固定读会话 `LakeSnapshot` + 写时复制/快照 GC**（`shared_data_lake.py`）
   - 新增 `open_snapshot(lake_root, snapshot_id=None) -> LakeSnapshot`：打开时验证并固定单一 `snapshot_id`，会话内连续读取 `daily_raw`、`adj_factor`、`daily_basic` 等全部锁定在同一世代，彻底杜绝跨代混读，且会话内复用校验结果避免重复全湖哈希 I/O。
   - 暂存区对未修改分区采用写时复制（只重写本轮变更分区），新增 `gc_snapshots(lake_root, keep_last=7, pinned_ids=...)` 控制磁盘增长。
   - `build_and_publish_manifest` 导入旧格式 `tables/` 时强制经过 `_normalize_df` 校验。

7. **每日更新全量分页、键覆盖核验、重拉值一致性与停牌整日替换**（`data_lake_updater.py`、`shared_data_lake.py`）
   - **分页防截断**：拉取 `daily`、`adj_factor`、`stk_limit`、`daily_basic` 时支持 `limit/offset` 分页直到返回条数 `< limit`，防止 Tushare 6000 条上限静默截断。
   - **全市场键覆盖互验**：每日提交前核对 `daily_raw` 与 `adj_factor`、`stk_limit`、`daily_basic` 的主键覆盖一致性（结合 PIT 在市名录与全天停牌集合），非抽样股漏行同样阻断发布。
   - **重拉值一致性**：`_validate_drifted_refetch` 除校验日期全覆盖外，强制校验重拉结果在触发漂移键上的值与本轮增量新值一致（相对误差 `<= drift_rel_tol`），源内自相矛盾直接中止，绝不标 `drifted_symbols_resolved`。
   - **停牌表整日替换 + 聚合判定**：`suspend_d` 按请求日期集合整日替换旧事件；按 `(ts_code, trade_date)` 聚合，只要存在任一条盘中时段 `S`、或同日 `R`、或 `daily_raw` 有成交，一律否决全天停牌豁免。
   - **Bootstrap 装载器**：`data_lake_updater.py` 增加 `--mode bootstrap --start-date 2018-01-01`（按年分段落盘核心表），并修正文档中 `CORE_TABLES` 表数量说明（15 张）。

---

### 模块 C：WSL2 进程隔离与强杀回收（解决 `P1-09`、`P1-10`、`P2-01`）

8. **消除看门狗与 `timeout` 竞争 + 强杀租约/cgroup 清理**（`runtime_placement.py`）
   - 禁止 `extra_env` 覆盖 `QUANT_WSL_RUN_TAG`。
   - **消除退出码竞争（`P2-01`）**：看门狗总宽限设为 `timeout_seconds + 15`（主时限 + `-k 10s` + 5s 余量），使用单调时间戳，绝不与主 `timeout` 抢杀。
   - **全进程组 + 租约回收（`P1-09`、`P1-10`）**：
     - 检测 WSL2 是否启用 systemd user scope（`systemd-run --user --scope`）：若可用，直接以独立 scope/cgroup 运行并在结束/失效时整组回收（天然覆盖 `env -i` 清空环境的子进程）。
     - 若未启用 systemd，使用独立会话 + Windows 侧心跳文件（`/tmp/qwl_hb_<tag>`，每 5s 刷新），Linux 看门狗检测心跳超 20s 未更新即按进程组 + `QUANT_WSL_RUN_TAG` 双重强杀，将强杀窗口从 90 分钟压至 ≤25 秒。

---

### 模块 D：Batch 跑批前收尾配置（解决 Batch 6 阻断项）

9. **清理 `model_routing_glm54_temp.json` 中的非法 `design_review` 键**，恢复 `b6_pbroe_surprise` 与 `b6_turnaround_fund` 的 Stage 2 路由通过。
10. **更新 `web_pulse_v42_smooth.py` 的 `session_prompt`**：明确告知 Stage 3 模型通过 `.kernel/lake_adapter.py` 读取共享数据湖，在 `QUANT_DATA_LAKE_BYPASS=1` 实时模式下自动切只读实时源并产出 `live_data_provenance.json`。

---

## 三、终版验收矩阵（全部通过即冻结，直接开跑 Batch）

| # | 验收场景 | 预期结果 |
|---|---|---|
| 1 | 实时行情价格微调 +0.01%（策略/参数/费率不变） | 通过受控新 seal 核账与实时 V1，按容差裁决 `PARITY_PASS` |
| 2 | 保留旧缓存并伪造 `live_data_provenance.json`（非法时间/倒置日期/未拉数） | Stage 4.5 阻断 |
| 3 | 合法重新抓取但字节完全相同 | 通过 `run_id` + 时间戳 + 消费哈希绑定，`PARITY_PASS` |
| 4 | 改写 `v1_result.json` 或删除 `live_parity/` 实体但保留旧 state/report | Stage 5 在任何模型调用前阻断 |
| 5 | 每日更新非抽样股或因子表缺 1 行、或触发 6000 条截断 | 阻断发布，原快照不变 |
| 6 | 因子旧值 1 -> 增量 2 -> 重拉仍返回 1 | 阻断发布，不得标 `drifted_symbols_resolved` |
| 7 | 旧全天 `S` 修订为盘中 `S`（或空集合）且行情缺行 | 不得豁免缺行，阻断发布 |
| 8 | 损坏父快照分区后更新无关表；或 `current.json` 目标缺失 | 明确失败，绝不重签洗白或回退根 `manifest.json` |
| 9 | `LakeSnapshot` 连续读 `daily_raw` 与 `adj_factor` 期间提交新代 | 两次读取锁定同一世代，绝不跨代混用 |
| 10 | `sleep 1.75; exit 7`（2s 时限）+ 早期 Windows 强杀（长时限）+ 并发 worker | `exit 7` 稳定保留；强杀 ≤25s 回收全组；并发 worker 存活 |

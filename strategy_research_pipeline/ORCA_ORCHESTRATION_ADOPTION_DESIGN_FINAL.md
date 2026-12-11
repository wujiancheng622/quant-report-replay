# 量化研报流水线多 Agent 调度引擎升级设计方案（终版定稿 · FINAL）

> **编制日期**：2026-12-10  
> **评审基线**：经本地 Codex `gpt-6.2-sol / max`（R1 `20261210_232514_3767a6b9_orca_orch_design_review_r1` + R2 `20261211_040654_c9cd1bce_orca_orch_design_review_r2`）与网页端 Gemini 两轮深度交叉评审收敛定稿。  
> **目标仓库**：`D:\src\quant-report-replay\strategy_research_pipeline`（分支 `feat/local-neon-v4`，HEAD `babc3e8`）  
> **执行模型**：交由本地 Codex `gpt-6.2-sol / high` 落地施工与全套回归验收。  
> **安全红线**：绝不访问模拟/实盘端口 `8001` / `8003`，绝不下单/撤单/动资金/改台账，绝不触碰 `D:\src\new_policy_test`、正式邮箱、正式 `inbox`、`strategies.sqlite3`、`queue.sqlite3`，绝不 `git commit` 或 `git push`，绝不削弱 `account_checks` / `V1-R6` / `live_parity_gate` / `adjudicate_audit`。

---

## 一、核心架构定调（去重求简、单一真相源）

1. **只取高 ROI 的 Orca 调度内核**：Stage 5 严格断点续审、按实际模型调用的配额冷却与共因熔断、按回合进程归属登记与销毁确认、保留 `medium -> high` 后的终轮单次 `600s` 短补交、Windows 无死锁流式静默观测、无库只读 `batch-status` 收敛报告。
2. **坚决剔除的重型组件**：取消 `batch_ledger.sqlite3`（避免双真相源与写锁冲突），不引入 Git Worktree 分支合并、常驻守护进程、跨机联邦与自由聊天邮箱。
3. **单一真相源**：每个候选以 `pipeline_state.json` 为唯一权威状态文件；状态迁移守卫直接放在现有候选互斥锁（`.pulse.mutex`）内；批次级队列/熔断/冷却汇总仅输出只读 `batch_summary.json`，**绝不改写未派发候选的 `pipeline_state.json` 原阶段**。

---

## 二、五大模块终版施工规格（已闭合 R1 + R2 全部 P0/P1/P2）

### 模块 1：Stage 5 双盲物理隔离 + 严格校验 + 单提交者子步骤 Checkpoint
**涉及文件**：`dual_audit_runner.py`、`v1_handoff.py`、`model_backends.py`、`gemini_web.py`

1. **入口与副本一致性核验**：
   - 每次进入或续跑 Stage 5，先调用 `live_parity_gate.validate_live_parity_receipt()` 核验 Stage 4.5 主回执与实体文件；若审稿工作目录存在 `live_parity_report.json`、`v1_quality.json` 等副本，必须校验其内容哈希与主文件一致，杜绝改副本绕过 `PARITY_PASS`。
2. **完备输入指纹 `input_sha256` 与路由统一**：
   - 六个子步骤（`r1_codex`、`r1_gemini`、`r2_gemini`、`r2_codex`、`health_codex`、`health_gemini`）各自的 `input_sha256` 严格覆盖：冻结盲审包 SHA、coverage 回执 SHA、当前 V1 评分 SHA、`live_parity_report` SHA、该步骤全部上游输出 SHA、**实际发送提示词 SHA**、`schema_version`、解析后的生效路由 `(backend, model, effort)`、以及工作目录允许读取的额外文件清单内容 SHA。
   - 回执与最终审计报告统一使用同一份解析后的生效路由。
3. **R2 复合唯一分歧键 + 写前/读后共用严格校验**：
   - **R1 校验**：必须包含合法 `verdict`、非空证据完整性字段、合法结构的 `findings` 列表，彻底拦住空对象 `{}` 落入黄档。
   - **R2 唯一分歧键（闭合 R2 P0-3）**：`dual_audit_runner.py:126,162` 的分歧清单与裁决索引改为复合唯一键 `(source_reviewer, finding_id)`（如 `codex:F1` / `gemini:F1`），要求每条分歧均有独立质证记录后再裁决，彻底消除双方同号 `F1` 碰撞放行 P0；R2 确认 P0 时直接落 `STOPPED_AUDIT_FAIL` 且体检调用数 `0`。
   - **体检校验**：校验全部 16 项的名称、合法状态、非空证据字段与有效分数范围（禁止 `score=None` 放行发布）。
   - 未通过严格校验的结果绝不落盘 checkpoint，直接阻断在当前步骤。
4. **R1 真实权限隔离 + 私有回执目录 + 单提交者原子写（闭合 R2 P0-1 & R1 P1-1）**：
   - `r1_codex` 与 `r1_gemini` 分别运行在仅包含冻结盲审材料视图的独立隔离目录（如临时/独立沙盒目录 `_r1_codex_work` / `_r1_gemini_work`），**不把控制器暂存回执放在审稿目录的父/子可见路径内**（存放在独立控制器目录，仅在两份 R1 均通过校验后才由控制器发布 `audit_dir/r1_codex.json`、`audit_dir/r1_gemini.json` 给 R2）。
   - **收紧 R1 审稿 CLI 读取权限**：R1 审稿回合禁用越界目录读取（Codex 审稿使用 `--sandbox read-only` 而不传 `--dangerously-bypass-approvals-and-sandbox`；OpenCode 审稿设置 `external_directory=deny`；Agy 审稿移除跳过权限标志或仅用纯文本证据输入），确保补跑方无法经 `..` 或绝对路径读到对侧产物与暂存回执。
   - 升级 `v1_handoff.save_json()` 使用带 `pid + uuid` 的唯一临时文件名执行原子替换；Stage 5 并行步骤由主协调线程作为**唯一提交者**逐份接收、严格校验、写入独立 `step_receipt_<step_key>.json` 后再汇总异常。
5. **`gemini_web` 阶段键与完整输入绑定（闭合 R2 P0-2 & P1-4）**：
   - `gemini_web` 请求身份绑定 `(stage_key, input_sha256)`（`stage_key` 区分 `r1`/`r2`/`health`），发送冻结证据正文（不仅传本地路径）；修复 `model_backends.py:774` 适配器，正确提取已绑定回执中的 `answer` 文本/JSON 供 Stage 5 解析校验，不再把三元组序列化为 JSON 数组导致解析报错。
6. **Stage 5 配额暂停与三入口统一恢复（闭合 R1 P1-2）**：
   - 单侧命中配额时保留已校验的另一侧回执，抛出 `AuditQuotaPausedError`，候选状态落 `QUOTA_PAUSED_AUDIT`。
   - `run-audit --retry-blocked`、`run-full --retry-blocked`、`run-batch --auto-audit --retry-blocked` 共用 Stage 5 恢复分支（候选锁内重验 Stage 4.5 后复用合法回执续跑）；Stage 5 永不传 `--resume` / `-s`；`DATA_PARITY_MISMATCH --retry-blocked -> S3` 既有路径保持不变。

### 模块 2：按实际模型调用准入的批次协调器与共因熔断
**涉及文件**：新增 `batch_orchestrator.py`，改造 `web_pulse_v42_smooth.py`、`model_backends.py`、`model_routing.py`

1. **精准配额解析与全链路透传**：
   - 仅从失败退出、异常响应或结构化错误事件中解析配额（识别纯 `code=1308`、HTTP `429`、限流错误事件），**绝不扫描正常完成的正文文本**。
   - 提取 `{quota_limited, backend, account_profile, limit_scope, resets_at}` 贯穿 Windows 编码、Stage 5 审稿与 Agy 返回；缺 `resets_at` 时默认有界冷却 `900s`。
   - 在 `model_routing.py:58` 允许可选的 `account_profile`、`limit_scope` 字段（缺省按 `(backend, model)` 自动推导默认桶，兼容全部现有路由 JSON）。
2. **按需补位 + 实际调用前限流 + 共因熔断（默认阈值 `3`）**：
   - `run_parallel` 保留 `ThreadPoolExecutor`，由调度线程控制在途 future 数 `<= workers`，先消费完成结果更新冷却/熔断状态，再决定是否提交下一个候选。
   - 线程安全的 `BatchDispatchController` 在**每次实际模型回合启动前**按 `(backend, account_profile, limit_scope)` 检查冷却许可；命中冷却则拒绝启动该回合，候选落 `QUOTA_PAUSED` / `QUOTA_PAUSED_AUDIT`，批次内依赖同冷却桶的未派发候选不再启动，**原候选 `pipeline_state.json` 保持原阶段不改写**，仅在 `batch_summary.json` 中标记 `QUEUED_QUOTA_WAIT` / `QUEUED_CIRCUIT_OPEN`。
   - 业务终态及候选自身简报/格式错误永不推进熔断；仅已确认的共享基础设施故障（WSL 启动/通道故障、QMT 8002 不可达、CLI 启动崩溃等）按依赖推进连续失败计数，达 `3` 熔断，仅同依赖成功才归零。
   - **退出码契约**：单候选（`run-audit` / `run-full`）最终停在 `QUOTA_PAUSED*` / `BLOCKED*` / `OUTCOME_UNKNOWN` 时，以及批次（`run-batch`）存在暂停、熔断或未派发候选时，CLI 均返回非零退出码。

### 模块 3：按回合进程归属登记、销毁确认与受限短补交
**涉及文件**：`web_pulse_v42_smooth.py`、`web_pulse_orchestrator.py`、`runtime_placement.py`、`wsl_run_guard.py`、`model_backends.py`

1. **支持并发的 `active_attempts` 登记与销毁确认（闭合 R2 P0-4）**：
   - 派发前在候选锁内向 `pipeline_state.json` 的 `active_attempts` 字典按 `attempt_id` 登记 `{step_key, pid, creation_time, host, wsl_run_tag, started_ts, cleanup_state}`（支持 R1/体检双侧并行同时在途），`wsl_run_tag` 由调用方提前生成并传入 `runtime_placement`。
   - `wsl_run_guard.py` 增加显式 `cleanup` 子命令；`_cleanup()` 发终止信号后轮询核验归属进程树全部退出并返回 `confirmed_exited: bool`；Windows 端使用进程树强杀（`taskkill /T /F` 或 Job Object）并在确认无存活后代后再结束调用。
   - 未确认退出前保持 `OUTCOME_UNKNOWN`（`cleanup_state: "pending"`），禁止自动补交、重派与人工覆盖；与旧 `web_pulse_orchestrator.py` 共用锁和清理原语，不破坏旧 `Pulse` 入口。
2. **保留 `medium -> high` 升级 + 终轮单次 `600s` 短补交 + 跨后端清会话（闭合 R1 P1-5 & R2 P1-5）**：
   - 修复 `model_backends.py:208`：OpenCode `reason == "length"` 明确返回 `completed = False`，不得误入完成分支。
   - 保留现有 `medium -> high` 升级序列；仅在升级循环最后一轮**已确认正常退出**（`exit_code == 0 and completed is True`）、`ready()` 抛出显式白名单普通交付件缺失异常（与硬链接/非法文件严格区分）、冻结输入哈希未被篡改、且持久化 `repair_turns_used < 1` 时，消费 1 次预算（先落盘 `repair_turns_used = 1`），用独立短提示词 + 显式 `deadline=600s` 按一致绑定的 `(backend, account_profile, exec_host, workspace_dir)` 发起单次续聊补交（Codex `exec resume` / OpenCode `-s` / Agy `--resume`）。
   - 补交后仍缺件落终态 `FINISHED_UNVERIFIED`（`repair_budget_exhausted: true`）；`--retry-blocked` 切换后端/账号/宿主/目录时强制清空不匹配的旧 `session`。

### 模块 4：Windows 无死锁流式管道与默认观测器
**涉及文件**：`web_pulse_v42_smooth.py`、`model_backends.py`

1. 仅对显式启用监控的长时模型回合生效：启动 `Popen` 后并行 3 线程——独立线程写入并立即 `close()` stdin，两个线程分别用 `read1(4096)` 持续排空 stdout/stderr，收到任意字节即更新单调时钟 `last_activity_ts`，结束后重组完整字节流再做 UTF-8 解码与 JSONL 解析。
2. 默认模式仅记录 `{stall_observed, max_silence_sec, first_byte_sec, silence_threshold_sec}`（默认阈值 `V42_MODEL_STALL_TIMEOUT_SEC=900`）并保留硬超时，不因单纯静默误杀；仅显式开启 `V42_ENABLE_STALL_ABORT=1` 且静默超阈值或收到明确失活信号时，才触发模块 3 归属清理并标记 `stalled=True`。

### 模块 5：锁内合法迁移守卫与独立 `batch-status` 收敛报告
**涉及文件**：`web_pulse_v42_smooth.py`、`batch_orchestrator.py`

1. 在现有候选互斥锁内执行轻量 `assert_legal_transition(from_stage, to_stage)`，守护 `pipeline_state.json` 单一真相源。
2. 在 `web_pulse_v42_smooth.py:1246` 为 `batch-status` 增加独立 CLI 分发分支（不读取 `args.candidate`，沿用全局 `--root` 位置：`--root <dir> batch-status [--auto-audit]`），只读扫描各候选 `pipeline_state.json` 与可选 `batch_summary.json`，覆盖全部状态分类：
   - **自然终态**：`COMPLETED_PUBLISHED`、`STOPPED_V1_FAIL`、`STOPPED_AUDIT_FAIL`、`STOPPED_HISTORY_SHORT`、`UNSUPPORTED_DATA`（非 `--auto-audit` 模式下 `NEED_WEB_R1` 归入 V1 正常交接完成）
   - **可自动续跑**：`QUOTA_PAUSED`、`QUOTA_PAUSED_AUDIT`、`QUEUED_QUOTA_WAIT`、`QUEUED_CIRCUIT_OPEN`（来自摘要）、尚有补交预算的 `FINISHED_UNVERIFIED`
   - **需人工/阻断卡点**：预算耗尽的 `FINISHED_UNVERIFIED`、`BLOCKED_S1` ~ `BLOCKED_S4`、`BLOCKED_UNKNOWN_DATA`、`BLOCKED_IMPLEMENTATION`、`BLOCKED_AUDIT`、`BLOCKED_ACCOUNT`、`DATA_PARITY_MISMATCH`、`BLOCKED_WARNING_SENSITIVITY`、`OUTCOME_UNKNOWN`，以及 `--auto-audit` 模式下的 `NEED_WEB_R1`
   - 收敛判定沿用 Orca `active` / `all_done` / `stuck` 口径。

---

## 三、施工验收清单（必须全部新增/修复自动化测试并全绿通过）

1. **Stage 5 盲审隔离、唯一分歧键与严格 Checkpoint**：
   - `health_gemini` 失败重跑复用前 4 步与 `health_codex`（调用数 `0`）；篡改 `live_parity_report`（含工作目录副本）、V1 评分、提示词或路由后强制重算；报告与回执路由一致。
   - 空 R1 `{}`、缺字段 16 项体检阻断不落盘；双方各报 `F1` 时仅驳回一条不可放行 `PUBLISHABLE`；R2 确认 P0 落 `STOPPED_AUDIT_FAIL` 且体检调用数 `0`。
   - R1 补跑侧隔离验证（含权限参数断言及经相对路径/同目录不可见对侧产物）；并行写回执无 `.tmp` 竞态。
   - `gemini_web` 同阶段换提示词/换包内容不撞键且不复用旧结果，适配器正确解包 `answer` 供 Stage 5 解析。
2. **配额冷却、按需派发与共因熔断**：
   - `workers=2`、6 候选：连续 3 次 `STOPPED_V1_FAIL`/简报错误不熔断；3 次共因基建故障或 1 次纯 `code=1308` 限流立即停止派发剩余候选（剩余调用数 `0`、原候选 `pipeline_state.json` 不被改写、CLI 返回非零码）。
   - 正常文本含 `"rate limit"` 不误报；单候选内编码成功但审稿后端冷却时被调用前拦截落 `QUOTA_PAUSED_AUDIT`；三入口 `--retry-blocked` 均可恢复 `QUOTA_PAUSED_AUDIT` 且未完成时返回非零码；`DATA_PARITY_MISMATCH --retry-blocked -> S3` 无回归。
3. **并发进程登记、销毁确认、短补交与跨后端隔离**：
   - R1/体检并行双回合均正确登记在 `active_attempts` 中互不覆盖；`wsl_run_guard.py cleanup` 返回明确退出确认；未确认退出保持 `OUTCOME_UNKNOWN` 拒绝重派与覆盖。
   - 保留 `medium -> high` 升级通过；OpenCode `reason=length` 判 `completed=False`；终轮正常退出仅缺白名单普通文件触发 1 次 `600s` 短补交后进 `S3`，补交仍缺件落 `FINISHED_UNVERIFIED` 且不再消耗预算；硬链接不触发补交；`opencode_cli -> codex_cli` 重试传 `session=None`。
4. **Windows 安全流式管道与观测器**：
   - 真实子进程同时收发 `256 KiB` stdin/stderr 不死锁且退出前收到首字节；默认模式仅记录静默指标不误杀；`V42_ENABLE_STALL_ABORT=1` 触发静默识别并拆分“发现静默”与“清理已确认”断言。
5. **收敛分类与全套回归基线**：
   - `batch-status` 独立 CLI 分发正常、覆盖 `BLOCKED_S1..S4` / `BLOCKED_UNKNOWN_DATA` 等全量状态并在 `--auto-audit` 下正确区分 `NEED_WEB_R1`。
   - 修复 `test_pipeline_v43_upgrades.py:599,638` 的 Stage 4.5 fixture 后，使用 `D:\src\qmt_gate\.venv\Scripts\python.exe -m pytest` 运行全部测试文件（`test_shared_data_lake_and_parity.py`、`test_web_pulse_v42_smooth.py`、`test_pipeline_v43_upgrades.py`、`test_b4_b5_hardening.py` + 本次新增调度测试）全部通过、零回归。

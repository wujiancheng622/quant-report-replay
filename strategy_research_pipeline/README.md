# Windows 量化研究流水线操作说明

## 用 Gemini 跑正式队列

正式双模型入口使用 `run_dual_formal.py`。每次选择一条 Gemini 路径，Codex 负责方案评审及实现，代码实现和修复使用 GPT-6.2 Sol Medium。两条路径使用同一个正式队列和候选台账，并通过同一把独占锁交接。结案邮件存入本地离线发件箱。

| `QUANT_PILOT_GEMINI_PROVIDER` | 方案和 Gemini 独审 | 运行依赖 |
| --- | --- | --- |
| `local` | WSL 中的 Antigravity `agy` CLI | 已登录的本地 `agy`，可设 `QUANT_AGY_WSL_PATH` |
| `web` | 专用 Chrome 窗口里的 Gemini Task Neon | Chrome 扩展、Native Messaging 宿主，以及已授权的 Google Drive 本机客户端 |

在运行前停止旧进程并等待它释放正式队列锁。每条路径使用自己独立的 `QUANT_DUAL_ROOT`，目录内的 `isolation.json` 必须绑定当前代码目录。已有候选留在原执行路径，选择新方式时只把新收件交给新入口。若正式数据目录与代码分开放置，可用 `QUANT_FORMAL_ROOT` 指向包含 `strategy_research_pipeline`、`strategy_catalog`、`strategy_benchmark_v1` 的项目根。

```powershell
# 选择 local 或 web，并使用该方式已初始化的工作区。
$env:QUANT_PILOT_GEMINI_PROVIDER = 'local'
$env:QUANT_DUAL_ROOT = 'D:\research-workspaces\antigravity-local'
python -B -X utf8 .\strategy_research_pipeline\run_dual_formal.py
```

使用 `web` 时另设 `QUANT_WEB_GOOGLE_CLIENT_ROOT`，并保持专用 Chrome 窗口打开、Gemini 登录有效。网页提交不确定时，续接只确认已登记的会话和输出文档。配置格式和网页宿主安装见 [双模型配置说明](./DUAL_PILOT.md)。

收件目录是 `D:/src/new_policy_test/strategy_catalog/research_materials/inbox`。原始 PDF 下载完成后放入即可。台账按 PDF 指纹关联原文，默认最多并行处理 5 份。可用物理内存和提交余量取较小值，低于 2 GiB 时最多并行 2 份，低于 1 GiB 时暂缓派发，回到 4 GiB 时恢复上限。在跑的任务继续处理。

当前结果见[实时汇总](../strategy_catalog/workflow_batches/windows_research_latest.md)。正式 V1 通过后的独立审计结果通过专用的 163 邮箱通知，附审计报告供人工复查。当天的模拟观察清单记录正式 V1 和模拟准入都通过的候选，由人工安排模拟。

## 日常使用

1. 把下载完成的原始 PDF 放进[收件目录](../strategy_catalog/research_materials/inbox)。Windows 后台运行时会自己接件，不用在 Codex 窗口逐篇下发。日常范围是境内 ETF、A 股等可用日线复现的日、周、月频策略。
2. 到[实时汇总](../strategy_catalog/workflow_batches/windows_research_latest.md)看每篇结论。V1 的 PASS/FAIL 是净年化与最大回撤的数值成绩，证据待核、独审结论另行展示。原文里的其他独立做法登记为待评，默认先跑一个事前选定的主方案。
3. 正式 V1 PASS 后会独立审计，报告随结果发往 163。能进入模拟观察的候选列于当日清单，由人工决定怎么安排。

当前后台随 Windows 运行，重启后需在同一 Windows 用户下重新启动一次。确认原先的后台已退出、`runtime/STOP` 已移走，再在 PowerShell 运行下列命令。运行状态以[实时汇总](../strategy_catalog/workflow_batches/windows_research_latest.md)的更新时间和 `runtime` 内最新日志为准。

```powershell
$researchRoot = 'D:\src\new_policy_test\strategy_research_pipeline'
$researchLog = Join-Path $researchRoot ('runtime\watch_' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
Start-Process -FilePath 'D:\src\qmt_gate\.venv\Scripts\python.exe' `
    -ArgumentList @('-B', '-X', 'utf8', (Join-Path $researchRoot 'runner.py'), 'watch') `
    -WorkingDirectory $researchRoot -WindowStyle Hidden `
    -RedirectStandardOutput "$researchLog.stdout.log" -RedirectStandardError "$researchLog.stderr.log"
```

日常按这套规则收口。应修复的流程故障包括漏入队或重复跑、可核实的错误账本或送检结果、正式 PASS 后漏审、报告和通知状态未登记、单篇异常导致后续队列停住。某篇真实缺数据、有效历史不足或成绩偏弱，按现有规则记结论。有新证据时重开该篇即可。

### 全队列核对

在项目目录执行 `D:/src/qmt_gate/.venv/Scripts/python.exe -B -X utf8 strategy_research_pipeline/verify_workflow.py`。程序只读核对收件指纹、候选身份、已有文档包、冻结证据、交易日历和正式成绩，并检查每份正式 PASS 的独立会话输出、22 项、模拟准入和本次报告的通知回执。旧运行按自己的版本单列。JSON 中的 `errors` 列出证据互相矛盾的任务，`review` 列出证据不全、仍在交接或需人工确认的记录。检查期间状态变化的任务单独计数。

同一原件改名后按文件指纹接续。同名材料的不同内容各自登记。暂时取不到原件时等待对应文件恢复。已有正式成绩在恢复、补审和全队列核对时使用当时版本的评分器从原账本复核。R5 评分器和规则保存在 `strategy_benchmark_v1/history/V1-R5-20261119/`，指纹可与现行配置中的历史记录核对。

独审先交接必需材料，再使用剩余容量交接可选材料。针对评价期复用或训练标签跨期的“不适用”判断需要有效的时间线证据。当前报告与 SMTP 事件和报告正文相符时显示 `SMTP_ACCEPTED`。只有旧回执且无法定位所发报告时，汇总会注明当前报告的通知仍待核。

已受理的补审在队列中登记补审编号。补审期间或通知写回时中断，恢复后台后按该编号继续。研究规则、回测和正式评分使用原有成果。补审核账要能对应当时的账务表和补证材料，才会清除原来的账务待核项。

2026-11-23 验收使用上证 50 Luna Ridge 的真实冻结账本，重做核账、正式 V1、全新会话独审、报告回写和通知去重。新独审实际返回 22 项，隔离副本按所交接材料结案为待补证。验收的邮件使用测试接收器，真实到件见此前的 163 回执。操作系统重启后仍需手工启动后台。 [验收结果](runtime/release-acceptance-20261123-221233-211829/result.json) · [163 回执](runtime/163_test_receipt.json)

## 现行处理规则

Windows 处理收件、队列、V1 评估、独审派发和通知。完整模式 `watch` 对每篇新研究在 WSL 用 GPT‑6.2 Sol High 核对原文、数据时点和覆盖，冻结唯一复现方案。冻结回执通过核验后，在该篇的同一 Codex 会话内用 Medium 准备数据、代码、小样本和送检材料。已经开始的旧版研究沿原会话、原流程续办。V1 PASS 后使用另一独立的 GPT‑6.2 Sol Max 会话审计。

`--workers` 设置同时处理的材料数。只读原文模式 `watch-source` 默认处理一份。每篇的全部阶段占用同一个工位。研究产物保存在共享目录，清单路径相对研究目录。WSL 使用本机的 `/home/wjc/.local/share/codex-research-venv`。

### 回测派发与中断恢复

1. 初始会话 ID 在 `research.jsonl`。派发回执绑定有效模型、推理等级、请求、冻结版本和实际会话输出。`research_plan_dispatch.json`、`research_implementation_dispatch.json` 记录两个正常阶段。调度器中断后先接续其尚在处理的阶段，已经完成的回执直接复用。每篇 WSL 会话有独立进程锁。
2. 回放入口能用工作目录内的封存快照直接复算时，`replay_inputs.json` 登记 `execution="pipeline-python-v1"`。程序用同一 WSL Python 运行已封存的入口，只传入固定的 `-B` 和入口脚本。先校验原文、冻结方案、小样本、代码和数据指纹。在工作副本生成完整结果，退出成功并核对指纹、冻结日历及权益后，才发布 `managed_replay_book/`。`replay_execution.json` 绑定程序请求与实际账本。
3. 回测过程和失败产物保存于 `.managed-replay/`。上一进程在运行时等待该任务接续。进程退出后有已校验的完成回执则直接发布或复用。残缺账本留在工作副本。自动回放最长四小时，收到确定的失败回执后可用原会话补一次实现或交接。需要特殊运行入口的任务可由同一会话直接执行。遇到 Medium 明确报告规则与数据齐备但实现卡住时，允许 High 在原会话接续一次。
4. 程序发布后沿用正式交易日历、独立核账及 V1 核验。`submission_evidence_draft.json` 可记录事前证据路径和待核事项。程序只把实际账本指纹补至正式证据清单。账务争议、信号证据缺口和数值成绩按既有口径处置。

新收件的 `source_extract.json` 记录每页在正文文本里的行号范围。研究会话可用 `research_tools.py table` 统计 CSV 和 Parquet 的行数、日期范围与指定字段的缺失数，需要时按字段和值筛选并查看带原表记录序号的样例。日期范围表示观测首末日，连续性仍由原有日历和核账程序检查。`account` 对沪深人民币账本运行现有核账程序并只回显核验摘要，正式回执由后台核验后写入。`run` 保留完整命令日志，`text` 按行和字符位置读取日志或证据。已成功返回的研究结论保存请求和输出指纹，调度中断后可接续写回。

Tushare 点查用 `tushare_probe.py` 将接口、参数、字段、响应状态及数据指纹写入回执。`--reuse` 核验同一研究目录下的同一成功请求及数据指纹，复用原始回包和取数时间；需要刷新时使用新回执路径。`history_coverage.json` 引用可重放的临时故障回执后，调度器按接口共用退避时间。取得非空回包后沿原研究会话继续，权限不足或空回包保留待取数及原始回执。旧回执缺少完整请求字段时按原会话定点复查。

连续补取不同日期或字段时，每个精确请求各自保存研究回执，下一次请求可独立接续。取数进程暂时启动失败时保留重试时间。同一请求已经交回研究会话后直接复用。使用者主动跳过的历史任务继续保留原处置。

## 研报原文提取

本机技能入口为 [quant-document-evidence](C:/Users/Administrator/.codex/skills/quant-document-evidence/SKILL.md)，用于 PDF 和 Word 的转换、原页核验与证据交付。

PDF 入库后，Windows 提取程序在研究目录生成 `document/`。从 `index.md` 选页，`document.md` 是逐页正文汇编。每页都有原页 PNG、原生文本和带坐标的 JSON。JSON 记录字形、公式线索、表格候选及单元格坐标，也保留图形位置、链接和批注。用原页核对关键公式、表头、图例、日期和脚注。定位候选允许漏检和误报，因此不能以候选数量判断视觉证据是否齐全。若报告触发 OCR，会保留单独的识别结果和状态。公式与图表仍需看图。

可以用本机安装了 PyMuPDF 的 Python 独立提取 PDF、DOCX 和 DOC。输出目录须是一个新目录。Windows 扫描页使用已安装语言的本地 OCR，默认中文简体。Word 页图由 LibreOffice 在独立配置目录渲染，安装位置可以通过 PATH 或 Windows 默认安装目录找到。DOCX 同时保留原生 XML、公式、表格的合并单元格、脚注、媒体和关系文件。复杂公式保留源结构并标记待核。旧 DOC 依赖 LibreOffice，页码和版式应与使用的原件查看器对照。

```powershell
python -B -X utf8 strategy_research_pipeline/document_extract.py extract "D:/reports/report.pdf" "D:/reports/report-evidence"
python -B -X utf8 strategy_research_pipeline/document_extract.py verify "D:/reports/report-evidence" --source "D:/reports/report.pdf"
python -B -X utf8 strategy_research_pipeline/document_extract.py extract "D:/reports/report.docx" "D:/reports/word-evidence"
python -B -X utf8 strategy_research_pipeline/document_extract.py crop "D:/reports/report.pdf" 11 "D:/reports/formula.png" --rect 303 291 465 707 --dpi 300
```

`--ocr-page 11` 可指定补识别的页，`--ocr-language` 选择 Windows 已安装的语言。`crop --rect` 使用该页坐标 JSON 的未旋转 PDF 点坐标。给模型的默认输入是相关页正文及关键局部图。原 PDF 和完整提取包应与报告一同保留。既有账本若绑定了旧版 `source.txt`，继续保留它。压测和回归可运行 `python -B -X utf8 strategy_research_pipeline/smoke_document.py`。

`verify` 核对原件指纹、PDF 的物理页数和全部提取文件的指纹。它的输出是文件完整性状态，关键公式、数据单位或图表的含义由原页核验确认。只读原文模式只记录文字预检，含糊处交完整研究会话核对原页。

研报只披露框架时，主动补齐可解释的参数与设计，事前冻结一套本地重构规则。作者原版和本地重构版同等进入后续环节，模拟盘由人工选定。回测优先十年以上，使用 Tushare、qmt_gate 和可核验的同口径代理。正式主账本最晚从 2020 年首个交易日开始，沿用至少六年要求。

冻结前核对首个可模拟下单的截面、费用和可用资金，以及跨历史规则变化的执行段。确认必要数据和合格代理都无法覆盖正式历史时，标记「有效历史不足」，跳过详细回测。历史够长而个别公告、权益或成交证据待补时，当前会话先核对受影响的标的、日期与实际持仓，再补证续算。已有可解释的长区间诊断账本单列；无法完成时标记「回测或送检证据不足」并记录可重开证据。

完整研究会话启动前检查券商预测依赖。已有分支清单时，程序交叉核对每个独立策略的原文页和取数回执。新研报在原文明示全部方案使用券商预测，或目录只能定位到一个实做方案且其硬性配权约束可追到明确含预测字段的编号附录或表格时，才把依赖用于限频分流。交叉引用时保留约束页、引用页和定义页。发现其他独立组合或证据含糊时沿用原流程。到期用现有只读探针重试，限频期间无需启动模型。已有原文和分支清单支持的日线或财报方案可继续核对。预检结果写入 `forecast_preflight.json`，探针成功只代表接口有回包，研究会话仍需核验历史覆盖及可用时点。

研究会话在产生主账本前调用 `v1_handoff.py --source-id <原文 ID>`。程序在首次冻结时检查标的池、信号、调仓、权重、执行、数据可用性六项是否有可执行定义和各自依据，原文规则和有依据的本地补法沿用同一检查。回执锁定协议、计划区间、账本名和代理证据。后台检查冻结合同、日历、净值、封存输入和可证实的错账，通过基础检查便由后台生成唯一评分清单。独立核账结果及原始证据缺口写入 `v1_quality.json`。修正版用 `v1_handoff.py --source-id <原文 ID> --select-correction <相对账本路径>` 明确登记，程序核对同一原文、冻结协议、封存和账本指纹。已登记的修正版优先，验签失败时暂停评分。

后台用已有只读 Tushare 客户端缓存沪深交易日历到 `runtime/market_calendar.json`，逐日比对研究账本。新任务先锁规则，再封存小样本预期并核验真实回放入口，最后锁回放程序和输入。正式成绩绑定账本、清单、核账和评分规则的指纹。历史分数保留，输入不一致的旧分数不用于新审计。

小样本优先使用原文例子。原文没有例子时，用冻结规则和原始输入独立计算信号、目标权重及委托或成交时点。按 `prompts.py` 的样本字段写 `replay_sample_plan.json`，用 `v1_handoff.py --source-id <原文 ID> --freeze-sample` 封存预期。`--seal-replay` 调用正式回放入口的 `--micro-sample <请求> --sample-output <输出>` 模式，向入口提供日期与核对项目。小样本模式只运行所需日期和预热，使用正式回放的同一实现。可比较的结果不一致时先按冻结规则修实现。可用输入不足时记录具体待核项，并继续现有流程。结果和首轮明确差异分别写入 `replay_sample_result.json` 和 `replay_sample_first_mismatch.json`。已封存的历史账本可用原产物点验，历史成绩继续绑定原来的输入和回执。

`account_evidence.json` 指向独立行情、费用、成交、持仓和权益事件表，字段定义见 `account_checks.py`。后台按这些输入复算现金、可卖数量、应收和逐日净值，并核对费率与成交约束。资料缺失时记为待核，明确矛盾时保留错账记录并暂停评分。

### 从复现到结案

| 情况 | 调度器执行 |
| --- | --- |
| 原文有可解释的补法 | 研究会话事前选择一套原版或独立重建规则，写明假设并冻结。选择依据是原文机制和可用数据。`strategy_branches.json` 登记各独立方案及页码，其余可研究分支在汇总中列为待评。主方案超范围且尚未冻结时，已登记的其他独立分支须在原会话核一次范围和可行性。 |
| 范围、规则或历史覆盖需要确认 | 模型报告进入对应的待核状态，保留原文、分支和取数回执。原文人工范围表仍作为范围依据。`rule_gap.json` 和 `history_coverage.json` 分别记录规则、试过的补法和实际覆盖，信息不全时可接续补查。 |
| 原文解析或共用服务异常 | 默认 PDF 提取失败后尝试本机可用的备用读取器。共用执行服务异常时保留任务，在恢复后单份试跑。只有一次实际模型调用完成后恢复并发。 |
| 实际长账本已完成 | 逐日校验冻结的交易日历、净值和账本首末日。即使模型返回普通「待补证」，只要长账本完整，仍进入 V1。发现已确认的重大回放错误时保留证据并停止评分。 |
| 首次研究报告缺证且没有长账本 | 程序先查已记录的历史覆盖和可重放的临时取数故障。普通缺证在原研究会话触发一次补核，核对是否影响实际信号或成交，并尝试一次有依据的本地重建。连续取数恢复时沿同一会话执行同样的检查。仍缺核心数据则留下具体缺口。 |
| 账本交接不完整 | 同一协议下有多个不同的封存账本时，按通过校验的指定版本评分。版本未明确时标记交接待核，可继续原轮次。 |
| 长账本合格，关键证据仍有缺口 | 照常产生唯一 V1 数值成绩。PASS 带缺口进入独审，FAIL 留待复核。普通观察项随报告保留。历史参考结果作为原轮次记录保留。 |
| 原市场需用海外交易日历或币种 | 保留原市场账本，登记「等待适配」。正式 V1 的自动核账当前使用沪深口径。 |
| V1 PASS | 新开独立审计会话，交付评分使用的账本、冻结代码、可用核账凭据和缺口记录。程序根据证据结论决定能否列入模拟观察清单，按既有规则通知人工。 |

### 模拟观察准入

独审完成 22 项。`simulation_decision.json` 记录程序待核项和独审需要人工确认的线索，`audit.md` 保留原始意见。研究者报告的疑点放在 `v1_quality.json` 的 `reported_gaps`，程序查到的证据缺项放在 `key_gaps`。数值评分按冻结账本计算。未单独登记修正版时，后台可采用送检材料明确指向、且原文、协议、输入封存和账本指纹均通过核验的修正版。

与本次账本对应、带现有证据文件且可能改变选股、权重或信号时点的线索，另记入 `input_review`。正式 V1 对这些账本照常评分。FAIL 在队列中保留待复核标记，PASS 照常把取证线索交给独立审计。

- 程序从冻结数据验证出错账、成交引用未来信号等矛盾时，按已证实问题处理。独审给出的严重等级和时间线线索供人工或程序进一步验证。
- 关键证据不足时保留候选待核。有实际持仓估值缺证时汇总全期受影响的持仓行和值占比，评估缺口覆盖的范围。账面敞口用于定位复核，实际净值差需要用可核估值和交易记录重算。
- 日线撮合精度、收益集中度、扩展统计缺项等日常观察项随报告保留。开发期内选型后重拟合、测试时回看已知行情，按实际日期和标签检查。关键证据齐全且无已证实硬伤的候选可由人工安排模拟观察。

用 `research.jsonl` 核对每篇的会话 ID。`freeze_receipt.json`、`replay.md`、`v1_diagnostic.json` 和 `v1_result.json` 分别保存冻结、回放、参考分和正式评分。在已配置的 Windows/WSL 环境运行 `python -B smoke_workflow.py` 和 `python -B smoke_staged.py`。后者会在临时目录验证程序回放、执行者接续及 10 工位并发。

单篇 WSL 实际验收入口为 `pilot_yuanda_growth.py`。它持有原有单任务锁，固定源达净利润增速的独立重建方案，再启动 WSL 实际取数与逐日扣费。Windows 验证来源、冻结协议和账本指纹后，由既有流程判断能否正式送 V1。单篇验收不自动解锁其余队列。

- 状态查询使用 `python runner.py status`。状态数据库为 `runtime/queue.sqlite3`。
- 当前研究范围为仅用日线建模的日、周、月频。可转债及必须用分钟、盘口或逐笔数据的主方案直接记录为范围外。`runtime/scope_exclusions.json` 按原文指纹列出已确认的排除项，保留原始队列状态和历史证据。
- 启动时可使用 `--priority-sha <完整原文 SHA-256>` 优先派发指定待处理材料，其余材料按原入队顺序接续。
- 在 `runtime` 中新建空文件 `STOP`，调度器完成手头任务后停下。启动前移走这个标记。两次启动由文件锁互斥。
- 明确获准重开缺证、诊断或审计不确定的任务时，先让调度器停在批次边界，再运行 `python runner.py retest --sha <原文完整指纹> --reason <重开原因> [--brief <研究范围说明>]`，然后恢复 `watch`。重开沿用原文，证据写入新的子目录，旧运行仍可查阅。
- 执行异常或补齐了版本交接时，可在批次边界用 `python runner.py resume --sha <原文完整指纹>` 恢复原轮次。已有评分先核对原清单与账本指纹，续办剩余阶段。
- 只补审使用 `python runner.py reaudit --sha <原文完整指纹> --reason <补审原因> [--cash-evidence <现金权益清单>]`。先停在批次边界。功能核对原正式 PASS 的全部身份与封存原料，将本轮账务核验和独审写入 `audits/<编号>/`。同一原因和证据在中断后可续接，并保留原账本、原评分和原核账回执。新证据的来源仍须在原回放封存范围内。
- 背景进程随当前 Windows 运行持续工作。首版没有注册开机自动启动。
- 独审另开 WSL 会话，单独设置 872,000 token 的上下文窗口，关闭记忆、插件、MCP、联网检索和命令工具，完整核对 22 项。进程仍在运行就继续等待，无固定超时。进程已退出但无有效结果，以「审计不确定」结案并通知。原始 V1、日志和证据保留，随后继续下一篇。
- 审计材料正文总量上限为 62 万字符。大表保留在本机，移交全表统计、时点核验、有行号的样例及原表指纹。超限的可选材料在 `audit_inputs_excluded.json` 留痕。必需材料仍超限时记录审计不确定，原件可按待核条目提取关键页、代码段或相关日期证据供补核。
- `audit_dispatch.json`、`audit.jsonl` 和 `audit.stderr.log` 记录派发设置、输出和进程异常。163 配置位于当前 Windows 账户的 `%LOCALAPPDATA%/QuantResearchPipeline/mail.json`，授权码由 Windows DPAPI 加密保存。
- 现金权益核账使用已封存的 `cash_actions` 清单，逐事件复核登记日持仓、金额、确认与结算，并反查漏记。持仓日需要有效行情。停牌沿用历史价须有当日停牌记录，跨权益变更须保留已封存的参考估值依据。
- 行情中的空值按实际使用核对。成交对应的报价字段必须齐全。持仓缺收盘价时检查当日停牌依据和可用历史估值。其余标的的空值不影响核账。
- 清算或摘牌冲销通过 `account_evidence.json` 的 `liquidation_terms` 与封存公告核对现金回收和换股。现金差额或按登记持仓可确定的后继股份漏记属于已确认错账。缺条款、无法定位对应过渡期估值或入账时保留待核。
- 审计包保存实际交接范围。回放的本地静态依赖和冻结清单里声明的 `audit_required` 随包交接。缺必要文件或错误引用留待核。
- 审计包的净值视图保留原账本日期列名。日期从索引读取时标明投影列名。对日线成交分开核对已验证边界和无法由日线证明的竞价细节。
- 邮件按事件保留回执。确认提交前失败的通知由后台从 `runtime/mail_outbox/` 有限重试，即使策略已结案也能恢复。提交后状态不明时保持待确认。同版本结论更新自动登记本次状态，是否另发邮件仍由用户约定。历史批次按原运行和已绑定输入的成绩统计。

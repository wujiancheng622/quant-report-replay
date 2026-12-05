# 双模型试点

试点通过 QUANT_DUAL_PILOT=1 启用，必须同时将 QUANT_DUAL_ROOT 指到独立数据根。数据根的 isolation.json 含 purpose 双模型测试标识 dual-model-test，checkout 保存当前 strategy_research_pipeline 的解析后绝对路径。正式 watcher 的默认路径和模型配置沿用原有代码。试点报告只写本地离线发件箱。

## 入口

- runner.py drain --workers 1 启动一次隔离收件，已有队列依其状态推进。
- dual_pilot.py historical --label sse50 --job JOB 只读历史候选的正式 V1 与账本，在试点当前标签下重新派发真实双审。改版会有新的证据或派发指纹。
- dual_pilot.py preflight --label cli-check 验证两套 WSL CLI 的结构化回执。
- manual_pilot.py mcp 暴露项目级 stdio MCP 四项工具。只接受试点已经登记的候选。手动任务编号、仅读核证、安全隔离试验与结果存于数据根的 manual 目录。

按现有项目 Windows Python 运行。双模型真实调度需要 WSL Ubuntu-24.04、真实模型订阅、bubblewrap、已登录 Codex，以及 /home/wjc/.local/quant-dual-cli/agy。各次尝试记录版本绑定、终态、原始事件和结果指纹。传输失败后保留诊断，以原标签重启可复用仍有效的回执。未达到双审通过的候选不会启动正常体检。没有两份有效体检的通过候选不会生成结案邮件。

## Gemini 执行方式

正式队列使用 `run_dual_formal.py`。`QUANT_DUAL_ROOT` 下的 `isolation.json` 示例为
`{"purpose":"dual-model-test","checkout":"D:\\repo\\strategy_research_pipeline"}`，其中 `checkout` 必须是本机代码目录的绝对路径。已有任务由工作区的归属表继续处理。可选的 `formal-routing.json` 接受 `exclude` 与 `adopt` 两个 SHA-256 列表。`exclude` 用来保护不应派发的历史任务，`adopt` 只用于首次明确接管已有原件和任务证据。工作区、正式队列及本机配置均保存在代码仓库外。

设置 `QUANT_PILOT_GEMINI_PROVIDER=local` 使用原 WSL CLI。这是缺省方式。设置
`QUANT_PILOT_GEMINI_PROVIDER=web` 使用已配置为 Neon 的网页 Task。两种方式沿用同一个
Windows runner、方案审核、冻结、Codex 实现、程序回放及 V1。网页方式不记录无法验证的推理级别。

方案评审只因为实际时点冲突、必要数据不可得或历史不足六年、核心规则不可执行、超出批准频率这四类硬伤退回。
程序从结构化依据推导是否批准，并在每轮 `review-resolution-*.json` 留下硬伤与非阻断项。
覆盖统计或账例等可在现有小样本、数据覆盖或核账环节完成的验证项随方案交给实现阶段，普通限制附在方案正文。
第三轮仍有硬伤时，队列原因列出问题号。回执完整性、冻结、小样本和 V1 门禁仍按现有规则执行。

关键行情缺口以 `market_data_requirement.json` 登记字段、交易日和标的。程序按 QMT 8002、Tushare、FtShare 顺序核验，已覆盖的证券从后续请求移除。只有三源都返回明确缺口才记录本机当前接入不可用，超时、抽样不足或尚无适配均保留待核。自动取数目前接通开盘集合竞价核验，其他字段显式留待核验。逐源和综合回执保存在 `market_source_checks/` 和 `market_data_sources.json`。

开盘竞价这一项先做要求溯源，再查三源。`execution_data_policy.json` 保留原件指纹、候选原页摘录和是否允许把竞价设为硬门槛。程序只接受发生在组合执行语境中的原页条款，或在试点数据根 `approved-execution-data.json` 中按原件指纹登记的外部批准。因子中的价格定义、风险描述和已披露的日线成交近似均不产生竞价数据依赖。当方案或取数报告误加竞价门槛时，退回修正规格；程序保留既定数据门禁，不把这类请求当成真实缺数。

网页方式可以在隔离数据根用 `gemini-web-routes.json` 按原件 SHA-256 固定候选通道。
每个候选的 `design` 和 `audit` 各指向一个独立的 Gmail 监控和 Task 会话。配置值为
`lane`（只匹配该标识的自发自收邮件标题）和 `task_url`。必须先验证监控已启用及界面显示 Neon。
测试时按已授权账户设置 `QUANT_WEB_GOOGLE_CLIENT_ROOT`，从同一 DPAPI 客户端获取短期访问令牌。
该路径指向本机 OAuth 适配器。`refresh_trial.py` 提供 `RefreshingGoogle`，`cli_handoff.py` 提供限制重定向的 `NoRedirect` 和绑定账号 `ACCOUNT`。凭据及其 DPAPI 存储不随代码分发。

程序把当前阶段的证据和 JSON 合同写入私有输入文档，并为当前请求绑定独立的私有输出文档。
本机只在内容版本变化或定期复查时导出正文。接收条件包括任务号、绑定指纹、完成行、
JSON 合同及读取前后的版本一致。确认过的 Gmail 发送可续接。发送结果不明时继续等待原来
绑定的结果文档。合规结果可独立验收；无结果时保留任务号等待核对收件记录。此处不会自动
重发。独审投影由原 runner 生成，网页审计通道使用单独会话并只读取投影。
试点不向真实 SMTP 发件，也不进入模拟盘。

也可以在隔离数据根放 `gemini-web-pool.json` 代替逐篇配置。文件的键是库存槽名称，
每槽含一对预先在网页创建并核验的 `design`、`audit` Task 通道，字段仍为
`lane` 和 `task_url`。网页模式在收件扫描时自动分配，原件 SHA-256、槽位和两条
通道身份落在 `gemini-web-allocations.sqlite3`。SQLite 事务同时登记两条通道，
保证重复收件、重启续接和并发申请均保留各自身份。用尽时保留排队材料。空槽补充
新 Task 会话使用新槽名。默认情况下，已经分配的会话不会被拿去处理另一篇研报。

要在新隔离数据根测试轮换，可放入 `gemini-web-rotation.json`（内容为 `{}`），配置一至五组试点通道。
每次分配生成新批次，绑定当次任务与文档。已结案、工作线程已退出且没有未验收网页请求才回池。
通过或审计驳回的候选还需要有隔离测试邮件产物。发信状态不明、等待超时和未完成回执继续保留原绑定。
复用已有独审会话的正式 R1 暂停派发，等新的 Neon 会话可以核实后再接入。

新会话试点在同一配置设置 `browser_fresh: true` 和 `slots: 5`，并在 `browser_account` 填写专用 Chrome 登录的 Gemini 账号。这个模式由浏览器领取本地任务，无需逐组预设 Gmail 监控。
每轮交给浏览器的派发单只含本轮输入与输出文档，须在新的 Task 页面明确选择 Neon。
浏览器领取和新会话证明分别写入同一尝试目录。同一个网页会话只可绑定一次。
调度器在等待浏览器或 Drive 交稿时记录 `web_wait`，随后自动复用本轮派发、已提交的模型回执及经程序复核的 V1 结果。
重启沿用原任务号和授权文档。超时会保留现场供核对。双审事实已核验且全部网页回执已结束时，证据待核的候选也释放网页工位。候选保留 `audit_hold`，按原规则等待补证。

试点 Chrome 执行器位于 `neon_chrome/`，本机消息宿主为 `browser_bridge.py`。在专用 Chrome 配置加载扩展、登录指定 Gemini 账号并启用扩展的工作开关。Chrome 需保持运行，网页领单由扩展后台执行。

执行器提交前核对账号、Task 模式和 Neon，再持久化一次性许可。后台标签迟迟未返回新会话时，执行器轮流在专用窗口内短暂激活原标签，以便继续观察会话。它只检查原来的提交。任务写回的私有文档由调度器独立读取并验收。回执接收后，扩展回收仍停留在对应 Task 页的未激活且未固定标签。任务链接和派发证明保留在本地。

提交许可已写但没有新会话证明时，确认原任务后才能续接。看到 `browser-click-intent.json` 时保留原任务号和原标签，避免再次点击发送。网页显示已完成时仍以绑定文档中的合规回执为准。

用于缩短首轮故障排查时，可使用 historical 的 --compact 参数并给一个新的标签。这个投影略去超大的可选证据，回执保留具体缺项。证据以原始 UTF-8 字节读取和传输，运行回执采用 binary-wsl-v1。早期文本传输回执只保留用于诊断。

## 验证

- Python 首先运行 pytest -q -p no:cacheprovider test_dual_pilot.py。
- 只读历史样本中，上证 50 旧 V1-R5 PASS 可作后半段实测。AdaBoost 历史 hold 可作证据门禁的固定反例。运行记录请区分确定性回放夹具与新模型判断。
- 体检使用测试配置 dual-pilot-v1。只对四条预设阈值认定证据，剩余项目按原评分规则留未知。全套合成评分同时验证四维满分与分数区间。
- 测试邮件只写本地 test_outbox。同一结案事件保留一份 JSON 回执及一份可打开的 EML 样稿。合格的双体检齐备后开始简报计时，窗口到期可用程序短版。
- 受控目录证据、真实登录回执、投影读取、复现链路、双审通过和邮件各自验收。单个 CLI 退出码不能充当独审通过证明。

隔离模型运行时只挂载系统运行依赖、最小账户凭据和当前任务快照。技能的运行级副本来自同一权威技能目录。全局 Antigravity 设置与生产技能目录不需要因试点而更改。

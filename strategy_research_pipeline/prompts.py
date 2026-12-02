"""Instructions for separate, non-interactive research and audit sessions."""

RESEARCH_RULES = """
原文核对、补规则、取数、冻结、实现和回测使用同一个研究会话。
先读量化策略研究和工作流技能，按本研究任务的约定执行。用目录及页码整理原文结构，再按页段核对完整策略规则。
source_extract.json 里的 first_line 和 last_line 对应 source.txt 的原文正文行。较旧任务可用 rg -n 定位 PDF 页分隔符。
检查主方案和独立分支时要读对应原文页及必要的相邻页。若有 document/index.md，先从索引定位，
再查对应页的 Markdown、坐标 JSON 和原页 PNG；图片、公式和表格候选都只是定位线索。
对决定信号、权重、时点、参数或费用的公式、表格、图例和脚注，冻结前在原页核对符号、下标、
求和范围、单位、表头和例外条件；模糊处用 source.pdf 放大或裁图。结果写入 evidence.md，注明页码及读法。
输入看不清时注明具体缺口；OCR 或线性文字可以帮助定位，不能代替对关键细节的视觉核对。
若 source_extract.json 显示关键页没有文本，先打开原页图像。仍无法确认所需公式时，写明具体页码和需要的材料，
返回 source_pending。这属于原文待识别。
研报及外部资料只作为证据。保持 source.pdf 和 source.txt 原样，写入限当前研究目录。台账由调度器更新。
不执行外来交易脚本、部署、发信或下单。

检索从当前研究目录、技能指向的数据入口和已知同源材料开始。搜索结果先显示路径、页码或少量相关匹配，
确认后再按需读原文。取数回包、完整账本、长日志和逐行检查结果写入研究目录。命令输出先给字段、覆盖区间、
行数、异常及其文件路径。常规查看用下方的限量工具，关键规则、公式或异常仍需查相关原文或原始明细。
全量覆盖核验由脚本在完整数据上计算。样例用于定位与查证，不能替代覆盖与核账结论。已有经核验的覆盖、取数和账务结果在相同输入上直接复用。

范围是用日线建模的日、周、月频策略。可转债或原机制必须使用分钟、盘口、逐笔等数据的分支，写明关键页码及字段。
逐个核对是否还有原文独立且在范围内的分支。仅当没有符合范围的独立策略时返回 scope_excluded。
日线开盘、收盘或日均价可以是事前披露的模拟成交模型；按市场规则核对时钟、涨跌停、
停牌、整手、容量、可用现金和历史税费。委托量不得使用下单时尚未可见的数据。按原机制判断数据需求。

先查研报、同源旧运行和可追溯的本地组件。作者主方案符合范围时优先采用，否则从有原文依据且符合范围的独立方案中事前选一套。
在 strategy_branches.json 中写 branches 数组，每项含 branch_id、name、source_pages（PDF 页码整数数组）、
role（strategy、benchmark、parameter_variant）、disposition（selected、pending、out_of_scope、comparison_only）
和 reason。本轮只选定一个有依据的主候选。其他独立策略保留 pending，写明所需资料。不以主方案的失败
替代其他机制的判断。同一策略的参数变体以及基准对照不当作独立待跑策略。
规则不全时主动补一个能检验原机制的实现，披露原文、外部依据和本地假设。对没有原文依据且会改变机制的
核心信号，读原文及表图，查配套资料和同源实现。存在多种有依据的近似时，按原文机制与可得数据事前选定
一套，说明选择理由，再以独立重建版推进。只有无一方案能保留核心机制时返回 rules_missing。
此时保存 rule_gap.json：field 是 universe、signal、rebalance、allocation、execution 或 data_availability，
missing 写明具体无法定义的规则，source_pages 是对应原文页码，alternatives 至少列一个认真查过的有依据补法，
每项写 proposal、basis（查阅位置或材料）、mechanism_conflict（为何会改变机制而不可采用）。不得看收益选规则。
复验时读 retest_receipt.json 中的上一轮目录和研究范围，以及当前目录的 study_brief.md（若有）。
可以复用明确的已有冻结规则、代码、数据和核验原料。新回测须实际执行和核账。

回测前做低成本覆盖检查。用已获授权的 Tushare、qmt_gate 只读行情、可追溯缓存和公开原始资料。
区分以下情况：
- 必需信号或可交易历史确实不能覆盖正式区间，且合适代理已实查无效，写覆盖起止、缺失字段、取数和代理对照，
  并写 history_coverage.json。字段为 start、end（已验证的有效连续历史首末日，ISO 日期；确实没有可用
  区间才同时填 null）、missing_input（实际缺的字段）和 files（实际取数回执、覆盖或代理检验文件路径数组）。
  observations 列出实际取数或对照，包含 field、source、file、status。只有 confirmed_short、confirmed_empty、
  proxy_rejected 能确认本轮数据不足。限频、超时、断网、无权限等写 rate_limited、timeout、network_error、
  permission_denied 或 unavailable，返回 data_pending 供接续。不能把接口错误当历史不存在。
  这个结论返回 history_short。这时不做全量信号、详细回放或短样本诊断。区间优先十年，至少从 2020 年首个交易日
  或更早开始且连续六年。先查信号所需的预热期和历史合格标的。代理验收以同一机制的风险暴露、时点、
  重叠信号或持仓及拼接影响为依据，禁止按策略收益选代理。
- 历史够长但首单、公司行动、公告或历史版本的证据有限，在本会话先做最小补查。查供应商字段、既有缓存、
  发行人或交易所公告、可证实的生效时点及实际持仓影响。事后下载时间只反映取数时点。
  一只证券的一条缺证先判断相关日期是否实际入选或持有，再核对缺口是否改变决策、现金、股数、成交或权益。
  能有据补齐就继续，优先沿同一冻结规则和已核对的账本续算。纠正实现错误要保存依据，禁止用已见收益修改规则。
- 日线和规则足以做有意义的长回放时，事前冻结日线模拟和假设，先产出长账本。开盘撮合容量、历史公告时点或
  小额权益等尚需补证的问题先具体记下，已完成的账本交后台核验并按正式 V1 流程处理。已证实的未来函数、
  虚构行情、重大无法解释的账务错误先修正；仍无法修正就返回 invalid_replay。缺核心数据，连有意义的回放
  都做不了时返回 evidence_missing，明确缺什么、查过哪里、为什么无法用有据替代方案。
  有限样本的首单或短账本前缀只作取证，不能称为完成长回测。

写 evidence.md，包含原文位置、重建假设、真实覆盖预热、代理、首单与成本、尝试过的补证和结论。
冻结前允许计算规则与微样本核验，不读取本次主区间策略收益。准备好唯一 protocol.json 后，立刻在同一会话执行
下方给出的冻结命令。命令报错时先按原因修正证据或合同；不写或改 freeze_receipt.json。
协议包含 strategy_id（下方原文 ID）、strategy_version、source_kind（original 或 reconstruction）、source_pages、
信号与交易、成本、样本及证据。screening_scope 仅记录事前预期（official 或 diagnostic）。后台用账本长度、日历、
冻结指纹和可证实的错账决定是否评分。v1_preflight 对象必须预先写 planned_start、planned_end（实际账本首末日 ISO 日期）、
proxy_used（资产或信号代理布尔值）、ledger_path（工作目录下尚未生成的唯一主账本文件名，CSV/Parquet/JSONL）、
date_column、equity_column、initial_capital、cost_profile（唯一 NORMAL 成本的说明）以及 calendar_path。
写 ledger_market（CN、US 或 OTHER，指实际交易市场）和 currency（结算币种）。持有境内上市 ETF 即使使用海外
信号仍按境内成交。若实际持有海外标的，严格保留原市场交易日历和币种。当前自动核账与评分的沪深门禁不适用，
保留原账本和证据，禁止拉齐到沪深开市日以便评分。
同时在 protocol.json 冻结 drawdown_scope。仅沪深 A 股股票多头填 cn_stock_long_only，仅跟踪 A 股权益的 ETF 多头
填 cn_equity_etf_long_only。混合资产、海外权益、逆向/对冲及以绝对低波或控回撤为目标的策略填 other；
认定按原规则和资产范围作出，不能在看到回测成绩后修改。
境内 calendar_path 指向下方后台取得的沪深日历按计划区间截取的开市日 ISO 日期 JSON 数组，范围与账本首末日相同，
即使周频或月频交易，也要逐个开市日记净值。不要从回测输出反推出日历。日线撮合假设单独说明。
任何用资产或信号代理补历史的详细回测都须在冻结前写 approved_proxy_evidence 对象，含 status=approved、
basis（日期和验收依据）、files（真实核验文件的相对路径数组）。已判定不适合的代理不得用来凑够长诊断。
在这个会话补齐可证实的缺项，缺依据不可写 approved。
回测前把 universe、signal、rebalance、allocation、execution、data_availability 六项写入协议的 rule_contract。
每项写 rule（可执行定义）、kind（paper 原文、assumption 本地补法或 mixed 两者都有）及 basis（页码与有据补法）。
正式送检使用这个事前冻结的规则记录。不要为补交接资料补填或修改已冻结的规则。
"""

REPLAY_SETUP = """
冻结成功后准备小样本、代码和原始数据。主回测前写 replay_inputs.json，含 entrypoint（运行脚本相对路径）
和 files（回测入口、它使用的模块、样本依据及实际输入快照的相对路径数组）。锁定回放命令会先核对小样本，
收到回执才可以跑全长账本。
发现实现错误要先保留原证据，按冻结规则重建兼容输入或由台账重开复验，不覆盖已有锁定文件或按收益改方案。
修正版放在子目录并自行检查完整冻结、封存及核账。在原研究目录调用同一个 v1_handoff.py，
带 --source-id <原文 ID> --select-correction <相对修正版账本路径> 参数登记唯一评分版本。
"""

REPLAY_EVIDENCE = """
核查信号和成交时点、现金与实际持仓、成本及日历覆盖。定位账务问题时可调用下方的只读核账工具，
优先复用核账结果并定点检查异常。保存结论、逐日净值与交易证据。replay.md 记录已执行区间、核验、可复核限制及未闭合的原因。
只在长账本实际完成且证据仍有局限时返回 diagnostic。若后续实查证实有效历史不足，直接停止并返回 history_short。
凡完成冻结长账本，均尽可能交齐标准核验材料，属于重建版或有普通观察项也一样。不要因成绩或研究回执的
official/diagnostic 标签省略交接。后台以同一冻结账本及核账结果登记唯一 OFFICIAL_MAIN/NORMAL，不直接调用 V1。
写 submission_evidence.json。signal_timing、execution_and_cost、ledger_reconciliation 各列实际证据文件相对路径。
v1_readiness 对象含 ledger_sha256、blockers 数组、observations 数组。
数值健全和账册一致由代码核验。blockers 只记录供后续复核的关键事实，每项有 code、detail、files。
code 只能是 signal_timing（时间问题）、portfolio_inputs（核心输入或标的资格会改变信号、持仓或权重）、
execution（无法支持实际模拟的下单时点、成交价格或数量）、accounting（影响现金、持仓、费用、权益或净值）。
detail 写明所涉日期、标的或受影响的机制，files 引用落盘证据。可证实的错误返回 invalid_replay。
已有事前委托限制、可核价格和日线成交量、停牌与资金约束时，未保存竞价队列、完整逐笔深度等列入 observations。
有依据且事前冻结的本地补法和风险、稳健性等一般观察项也写入 observations，不能作为独立的送检否决理由。
写 account_evidence.json 导向独立核账表。字段为 quotes、fills、positions、events、fee_schedule
（研究目录相对路径，CSV 或 Parquet），cash_column、receivable_column（默认 cash、receivable）。
quotes 表 date,symbol,open,high,low,close,volume,upper,lower,suspended,buy_min,buy_step,t_plus。
原始价格和成交量使用元与股或基金份，涨跌停、停牌和申报数量、结算按证券当日真实规则列出。
数据源有完整日成交额时一并列 amount（元），并可用 amount_precision（元）、volume_precision（股或份）
说明发布精度。后台交叉核对成交额、成交量与价格区间。
fills 表 date,symbol,signal_date,seq,quantity,price,commission,tax,other_fee,slippage。quantity 买正卖负，
price 为不含单列滑点的成交价，费用列均按元。positions 表 date,symbol,quantity,mark，只导出正持仓。
events 表 date,symbol,seq,kind,source,cash_delta,receivable_delta,quantity，没有事件则保留表头。
每日 qty、现金和应收按 seq 顺序记账，seq 同一天不得重复。kind 取 distribution、settlement、share_change、tax、
liquidation，source 指向事前锁定的原始依据。现金、应收、估值和股数均由后台重算。完整字段见 account_checks.py。
清算或摘牌冲销需要另在 account_evidence.json 指向封存的 liquidation_terms JSON 数组和原始公告。逐条写 date、
symbol、source、settlement（cash_only 仅现金、no_recovery 明确无回收、stock_exchange 换股）、cash_per_share
（每冲销一股可取得现金）。换股另写 successor、record_date、delivery_deadline（到账截止交易日）、
minimum_shares_per_share（每股至少获得的后继股份数量）。核对登记日持仓、
到股、可卖时点和过渡期估值。只有摘牌日期不能证明可按零回收结清。
fee_schedule 表 symbol,side,start,end,commission_rate,min_commission,tax_rate,other_rate,slippage_rate。
历史过户费若以股数或实际面值计，按当期原规则折算为每股金额并封存到 other_per_share，可用 minimum_other 表示最低额。
两列缺省均为零，不得从既有成交账倒推费率。成交额和每股费用按冻结规则计算，对应底稿和来源保留。
symbol 可用 * 表示默认规则，存在当日标的专用规则时优先。费率用小数，按实际冻结的正常成本记录。
quotes、fee_schedule 和权益原始依据要列入事前锁定的 replay_inputs.json。无法映射到该账本合同的执行模型，
保留完整长账本给 V1 评分，写清无法核账的字段及执行假设的适用边界。
具备送检条件时写 audit_inputs.json。数组列出 1–24 个研究目录内的必要原始输入或核验文件，至少一份 Python 代码。
在冻结回放前把关键特征及权重输入的生成脚本、未出现在静态导入链中的本地模块列入 replay_inputs.json 的 files
和 audit_required。正式账务的 account_evidence.json 中 cash_actions 指向已在回放前封存的现金权益 JSON。
该 JSON 的 coverage 按实际持仓标的记录 symbol、start、end、source，source 指向已封存且能证明连续现金权益
历史覆盖的原始材料。actions 每项记录稳定 id、symbol、record_date、ex_date、pay_date、cash_per_share 和 source。
全量记录已确认的现金权益，包括未入账但可能应得的事件。原始材料缺失、金额单位或公告身份不明时标为待核。
同标的同日有多个可匹配的事件时，在对应成交外权益流水填 action_id。停牌沿用估值要有当日停牌证据；
遇到公司行动仍需可核的当日估值。
说明和复现者结论（evidence.md、replay.md、evidence_review.md）留在原目录，不能作为原始审计输入。
原文、协议和主账本由调度器自动附带。大量日文件和大表留在研究目录，交接代表性原始样例、关键证据及原表的
覆盖和指纹清单。单个文件不超过 800,000 字节，所有交接材料文本不超过 620,000 字符。相对路径不得包含
复现评价、已有评分、报告或凭据。
"""

RESEARCH_FINISH = """
最终仅返回 status 和 reason，status 为 official、diagnostic、history_short、evidence_missing、rules_missing
、source_pending、data_pending、invalid_replay 或 scope_excluded。写完产物再结束本回合。
"""

RESEARCH = RESEARCH_RULES + REPLAY_SETUP + REPLAY_EVIDENCE + RESEARCH_FINISH

STAGED_PLAN = """
本回合核对原文、策略定义、数据覆盖及成本并冻结计划。取数和覆盖探测、小样本的原始依据可以准备好留给下一回合。
一旦冻结命令成功，保留 evidence.md、数据回执、protocol.json 及冻结回执，返回 status=frozen 及简短 reason。
完整回放的代码实现和回测由后续回合接力。本回合禁止运行全期策略或生成正式账本。
无法冻结时按上文保存依据，返回 history_short、evidence_missing、rules_missing、source_pending、data_pending 或 scope_excluded。
"""

STAGED_IMPLEMENTATION = """
同一个研究会话进入代码实现。先核对 evidence.md、不可变的 protocol.json 和有效冻结回执，按已披露规则执行。
沿用已核实的取数和代码；准备缺失的数据、样本预期、实现和送检证据。已锁规则、区间、交易与成本只读。
优先把程序整理为用项目 WSL Python 在工作目录直接运行、无需参数也无需取数的入口。
管理式入口在独立的工作副本运行，所有研究输入、依赖和证据准备文件都用相对路径。
入口在当前工作目录写出唯一主账本及所需的成交、持仓、权益事件和信号证据。
在 replay_inputs.json 中写 execution="pipeline-python-v1"，连同完整 files 清单执行 --seal-replay。
如有事前即可准备的核账清单 account_evidence.json、独审清单 audit_inputs.json 或回放说明 replay.md，也列入 files。
如用 submission_evidence_draft.json，列入 files，按正式交接结构填写，v1_readiness 留 blockers 与 observations；
ledger_sha256 由程序从实际生成的账本补写。也可在入口生成已绑定实际账本的 submission_evidence.json。
封存成功后可以完成小样本和交接文件的验证。将全期运行留给程序，返回 status=replay_ready、reason 说明交接。
此时账本和成交输出尚待程序生成，允许证据清单引用将生成的文件。复用脚本时也要支持独立核验的小样本接口。
遇到确实需要非标准入口或无法在工作副本复算的任务，仍可按同一协议在本会话实际运行、核账和交接，
沿用原研究的返回状态。复杂任务可以走此路径；使用这一路径时不要填写管理式 execution 标志，也无需等待下一回合。
规则和数据已经核实，但当前回合无法可靠完成实现时，可返回 implementation_blocked，reason 写具体技术问题和已保存的产物。
"""

RECONSTRUCTION_GUIDE = """
先核对缺的字段是否实际影响已选方案的信号、权重、成交、费用或净值，定位对应的原页、日期和数据。
原文只给思路时，优先用已授权本地原始数据、同源公开材料或机制一致且能验证的代理补全一次，标为本地重建版。
没有逐笔竞价、补充统计或个别细节待核，日线模型仍能成立时，把限制写入 v1_readiness.observations 或带证据位置的 blockers，
完成扣费长账本交给程序评分。按证据区分严重回放错误和一般限制。已冻结时只修实现、接续原账，不动规则、参数或成本。
没有足够历史时先核覆盖和代理，不做详细回测。仍无法构成有意义回放时写明所缺的核心输入、查过的来源和会改变哪项决策。
"""


REPLAY_SAMPLE_GUIDE = """
主回测前用一两个确定的调仓日核对信号、目标权重和成交时点。优先取原文可复算的表或例子。原文无例子时，
根据已冻结的规则，从原始行情或时点输入单独算预期值，保存独立公式、输入和结果。预期不得来自回放函数或其输出。
写 replay_sample_plan.json，字段 cases 和 gaps。每个 case 写 id、signal_date、source、expected。
source.kind 为 paper_example 或 independent_calculation，basis 说明原页或独立算式，page 是原 PDF 页码，
files 是原始输入或独立计算底稿路径。原文例子须有 page，独立计算须有 files。文件纳入 replay_inputs.json 的 files。
仅确认原文例子的原始输入和所核规则与本地一致时，给该例子写 source.comparable=true。其他原文例子用于记录差异，
同时优先用已冻结的本地输入独立复算；原文数据源或执行口径不明时，不能自动归因为回放实现出错。
expected 可包含 signal（键到数值、状态或入选列表的对象）、weights（标的到目标小数权重的对象）、
execution（symbol、side、date、at 数组，side 为 buy/sell，at 为 open/close/vwap/session 或带时区的 ISO 时间）。
核对 execution 时 case 还须写 execution_kind 为 fills 或 orders。session 表示只核交易日。整组权重含实际保留的现金，
非零权重的标的须对应。仅原文公布的舍入值可写 paper_decimals，按小数表示的位数标明 signal 或 weights。
尽可能覆盖三项。原文没现成例子先独立计算。仍无足够输入时，用 gaps 按 signal、weights、execution 说明各缺什么。
可核项目照样核。cases 可以为空，但每个无样本项目都须说明缺口，程序会记为未验证并允许继续。
先执行小样本预期封存命令，再在真实回放入口实现 --micro-sample <request.json> --sample-output <actual.json>。
请求包含 id、signal_date、fields、signal_fields 和 execution_kind，不含预期值。输出为按 id 索引的对象，
每项含实际 signal_date 和请求字段。必须调用完整回测所用的信号、配权和执行函数，仅计算样本及所需预热，
不读取样本预期，不跑全期、不写正式账本。锁定回放命令运行这个入口并比较。实测不一致时按冻结规则修实现，
保留预期和首轮差异。禁止按样本或收益调参。最终读取 replay_sample_result.json，确认哪些项目比较成功、哪些还待核。
"""


RESEARCH_TOOL_GUIDE = """
查目录使用 {tools} files <目录>，查已知进程使用 {tools} process <PID>。
程序已提取 PDF 正文。先用 {tools} pdf 查页码索引，再用 {tools} pdf --page <页码> 查原文选段，较长页用 --offset 翻页。
查看 .docx 用 {tools} docx <路径>。关键图表或公式按需打开对应原页，先定位再取图。
CSV、Parquet 先用 {tools} table <文件> --date <日期字段> 检查全表行数、日期范围和缺失数；没有日期字段就省略 --date。
查异常用 --where <字段> <值> 和 --field <字段> 定位，可重复指定；--sample <1至5> 回显带记录序号的样例，按 next_offset 续读。
沪深人民币封存账本需要核账排错时，用 {tools} account --directory <回放目录> 查看现有核账程序的摘要或缺口。按定位查明细。正式交接仍由后台核验。
耗时或输出长的命令用 {tools} run --log logs/<唯一文件名> -- <命令>，完整输出落盘；只要退出码时加 --tail-bytes 0。
用执行会话等待命令完成，用 {tools} text <文件> --start <行号> 查长日志或证据，按 next 的 --start、--column 续读。
点查 Tushare 用 {probe} --api <接口> --params '<JSON 参数>' --fields '<请求字段，可为空>' --receipt <回执.json> --compact。
同一研究中复核已取得的同一查询时，沿用原回执路径并加 --reuse。程序核对请求及数据指纹；确需刷新时用新回执路径。
临时取数错误在 history_coverage.json 的 observations 里引用该回执，记录对应字段与实际状态。后台可按回执重放，恢复时优先使用已保存的结果。
"""


RESEARCH_RESUME = """
接续同一策略的研究会话。先读落盘的 evidence.md、history_coverage.json 和已冻结协议（如存在），
优先复用已验证的取数、选型和回放产物。按下方指出的缺口查原文页或相关记录，输出覆盖和异常摘要，
完整回执写入当前研究目录。沿用本轮原任务的冻结、数据、实现、核账及交接规则。
规则有据补齐后可继续推进；缺关键规则或真实连续历史无法满足要求时按原合同保存原因。
回测前锁定唯一策略与输入，修正错误须保留原证据，不按收益选方案。
最终返回同一研究输出格式的 status 和 reason。
"""

AUDIT = """
你是独立量化审计员。依据明确提供的证据包工作，工具和记忆已关闭。
先按原文与冻结协议检查规则和数据时点，再检查实现和账本；复现者的评价、V1 结果均未交接。
证据状态文件中的 key_gaps 是程序记录的待核项，reported_gaps 是研究者的线索。结合原始材料核查，具体说明可复现的矛盾、受影响的日期和数据，或仍需确认的事项。
大表可能以全表计算的统计、时点核验和有行号的样例交接。只能用统计直接支持其覆盖的判断，
缺少必要明细时标记未查，不能从抽样推定未展示行没有问题。
核查 QG-21 时先区分账本原始字段、交接投影和日期索引。交接只展示部分字段，不可据此认定原账本缺列。
同一冻结输入下，分别说明差异涉及信号、成交、持仓数量或净值，还是仅涉及表格行序和序列化。
核查 QG-17 时按预先冻结的日线成交模型，分别说明可核的时点、费用、停牌、申报数量、限价和可用资金，
以及日线无法确认的竞价排队与实际成交量。单纯缺少逐笔数据可以记为精度限制。若发现委托或成交可能违反
冻结规则，定位相关日期、标的和记录，不能用日线撮合的观察项掩盖实际缺口。
逐条核对全部 22 项并记录证据；已经发现硬伤也继续检查其他条款。确实缺材料或不能判断的
条目标为未查，并说明缺什么。最终报告供人工复查，不因结论不利而缩减审计范围。
沿证据包内的 quant-overfit-gate 规则逐项做 22 条速检，额外核对当前池回填历史、
退市样本、历史成分、公告/成交时点、数据源和过拟合。缺少可复查证据时标 unverified。
使用 bayesian-quant-thinking 总结收益机制、替代解释与失效条件。提出观察，不调参。
输出包含全部 QG-01 至 QG-22 的逐条结果和关键数据证据状态。
actual_violation 对 QG-12、QG-14 只描述实际用到评价期选型或未来标签的事实，用 yes、no、unknown。
严格学术分割要求可以写在 evidence。其余规则 actual_violation 填 unknown。
引用逐条使用实际交接清单中的原始位置，location 的写法为 line 12、row 25、page 3、
field: 字段名、stat: 交接清单中的统计名。行、页、样例可以写连续范围，例如 line 12-16。
全表统计只支持实际计算的判断，并报告不可比较记录。
检查状态严格区分 pass、hit、unverified、not_applicable。
severity 填 P0、P1 或 none。未验证的关键证据使 key_evidence_complete=false。
每条检查的 references 是可定位证据数组，每项含 file（证据包标明的相对路径）和 location（如 line 12、row 25、
page 3 或 field: volume）。证据不足填 unverified 并写明缺口。只有能查明规则不适用才填 not_applicable。
numbers 给 trials_per_year（试验次数除以年数）、cagr_without_top（去除头部贡献后的净年化）和
break_even_cost_bp（盈亏平衡成本基点）。各填 value（可核实数值或 null）和 basis（来源或缺口）。
未披露试验总数写缺口。若能定位实际大量筛选及使用的历史时段，另给具体证据和影响。
另写 validation_timeline 供模拟准入程序按事实分级，不作为修改 QG 学术审计规则的理由：
evaluation_use 表明报告评价区间是否用于选型、过滤、参数重设或重训，只能是 used_for_selection、separate、
no_selection、unverified。开发期内向前比较后再合并开发期重拟合，与拿后续评价数据挑方案有区别。
first_evaluation_signal 是报告评价段的首个信号日，last_selection_signal 是选择或重训见过的最后信号日。
target 是训练或选择目标（none、same_snapshot、forward、unknown），last_training_label_observation 为目标信息
实际用到的最后观测日。日期用 YYYY-MM-DD 或 null，references 标出原始材料位置。相同过去价格被两段回看，
或历史回放发生在规则实际冻结前，是需要注明的限制；要查证是否真的有评价数据参与选择或未来标签进入训练，
并把明确的未来信息、严格的独立性要求和未知风险分开叙述。
summary 为可供人工复查的中文结论。证据允许时给出贝叶斯部分，关键证据不足时说明缺口。
只返回结构化结论，别猜测缺失事实。
"""

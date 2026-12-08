"""Program adjudication, deferred approval and replay binding for design v4."""

from datetime import date
from functools import partial
import json
import re

import dual_pilot as pilot
import quant_gate
from execution_profiles import (
    BINDING_FIELDS, EXECUTION_PROFILE_SHA256, GUARD_REGISTRY, PROFILE_ID,
    standard_profile, validate_guard,
)
import review_preflight as market
import source_grounding
from v1_handoff import (
    atomic_text, check_replay_seal, check_research_freeze, digest, inside, read_json,
    proxy_receipts, save_json, seal_research,
)


VERSION = 4
V41 = dict(contract_version='v4.1', adjudication_version=2)
V41_BINDINGS = (*V41, 'prior_resolution_ref', 'arbitration_receipt', 'waivers_sha256', 'waived_findings')
VERSION_FILE = 'design-contract-version.json'
PENDING = 'pending_approval.json'
CALENDAR = f'{market.FOLDER}/formal-sessions.json'
GUARD_EVIDENCE = 'runtime_guard_evidence.json'
APPROVAL = 'approved.json'
BLOCKING = {'paper_conflict','core_unexecutable','verified_trigger'}
FIRST_REVIEW = '''首审一次核查六类：选股范围、信号、调仓时序、分配、成交核账、数据可用性。
按原页和实际输入区分确证硬伤、未证触发和确认未触发。对每项给出适用窗口、具体触发条件与证据来源。
标准底座已冻结；仅报告与原文或底座冲突的问题。未证触发的次生边缘条件只可引用受控守卫，
当前支持 unsupported_split_factor_halt，guard_params 为空对象或含一个 symbol。无守卫时填 null 和空对象。'''
INCREMENTAL_REVIEW = '''仅核查上一轮未关闭编号和 revision_changelog 中改动引入的冲突。
原问题沿用编号，说明新增证据；新问题使用从未出现的编号。勿重审未改段落。
照录沿用的观察项与守卫，使本轮裁决完整签署。只有新证实无需该守卫时才更新证据状态。'''
V41_REVIEW = '''首审核查选股范围、信号、调仓时序、分配、成交核账、数据可用性。复审仅核查给定改动及未关闭项。
填写 rule_id 和 uses_synthetic_only。只有完全构造且无独立触发证据时才填 true。
红线 DATA-LOOKAHEAD、PAPER-FORMULA-CONFLICT、OUTSIDE-DAILY-SCOPE、LEDGER-MISMATCH、HISTORY-UNDER-6Y
及确证冲突、实际触发、核心不可执行始终阻断。其余硬规则 CORE-RULE-MISSING、VERIFIED-DATA-TRIGGER、
UNGROUNDED-AUCTION-GATE；已覆盖权衡可用 DAILY_PROXY_NO_AUCTION、STANDARD_PROFILE_COVERED。
无法归类填 UNCOVERED。守卫仅用 unsupported_split_factor_halt、suspended_same_day_corp_action_halt、
delist_liquidation_unverified_halt；参数为空或仅含 symbol。无对应守卫时填 null 和空对象。
沿用同一问题编号及证据，具体说明新增依据。SOURCE-EXEC-AUCTION 为程序保留编号。'''
ARBITRATION_PROMPT = '''仅裁定给定未归类问题，每个编号恰好一个裁定。只使用所给方案、原文和已核证据。
有可定位证据表明规则不可执行或改变正式回放结果时填 block，否则填 caveat。说明理由。
不得增加问题、修改方案或给出命令。'''


class CoveragePending(pilot.Pending):
    """The signed design can resume from a separate data coverage receipt."""


def enabled(job):
    work = job/'dual-design'
    marker = work/VERSION_FILE
    if marker.is_file():
        return read_json(marker)['version']==VERSION
    return (not any(work.glob('design-*-gemini-*')) and not
            any((work/name).is_file() for name in (APPROVAL,'supplemental-design-repair.json')))


def applies(job, protocol):
    work = job/'dual-design'
    marker = work/VERSION_FILE
    owner = read_json(marker).get('version') if marker.is_file() else None
    if owner==VERSION or protocol.get('design_contract_version')==VERSION or any(
            key in protocol for key in ('execution_profile_sha256','runtime_guards')) or (work/PENDING).is_file():
        return True
    approved = work/APPROVAL
    return approved.is_file() and 'review_phase' in read_json(approved)


def valid_window(window):
    try:
        start,end = (date.fromisoformat(window[key]) for key in ('start','end'))
        return start<=end and window==dict(start=start.isoformat(),end=end.isoformat())
    except (KeyError,ValueError,TypeError):
        return False


def validate_design(design, context):
    schema = pilot.CONTRACT_V4_1_DESIGN if context.get('adjudication_version') == 2 else pilot.CONTRACT_V4_DESIGN
    if not pilot.conforms(design,schema):
        raise pilot.Pending('v4 设计结构无效')
    pilot.validate_design({key:design[key] for key in pilot.DESIGN_WITH_EVIDENCE['properties']},
                          set(context['pages']))
    request = design['market_request']
    symbols = request['symbols']
    if (len(symbols)!=len(set(symbols)) or any(not re.fullmatch(r'\d{6}\.(SH|SZ|BJ)',code) for code in symbols)
            or request['warmup_sessions']<0 or design.get('execution_profile_id',PROFILE_ID)!=PROFILE_ID):
        raise pilot.Pending('v4 执行底座、标的或预热声明无效')
    for key in ('paper_window','common_data_coverage','formal_replay_window'):
        if key in design and not valid_window(design[key]):
            raise pilot.Pending(f'v4 {key} 须为 ISO 日期窗口')
    fields = design.get('required_fields',[])
    if len(fields)!=len(set(fields)) or any(not re.fullmatch(r'[a-z][a-z0-9_]*',name) for name in fields):
        raise pilot.Pending('v4 补充数据字段必须使用唯一字段名')
    capital = design.get('initial_capital',standard_profile()['initial_capital'])
    if not 0<capital<float('inf'):
        raise pilot.Pending('v4 期初本金无效')
    prior = {issue['issue_id'] for issue in context['prior']}
    changes = design.get('revision_changelog',[])
    ids = [item['issue_id'] for item in changes]
    if (prior-set(ids) or len(ids)!=len(set(ids))
            or any(not all(item[key].strip() for key in ('issue_id','change')) for item in changes)):
        raise pilot.Pending('定向返修须逐项声明上一轮未关闭编号的改动')


def issue_identity(issue):
    return [' '.join(issue[key].casefold().split())
            for key in ('field','impact_level','trigger_condition')]


def resolve_review(review, *, pages, seen_ids=None, carry=(), adjudication_version=None,
                   contract_version=None, design=None, auction_blocking_allowed=True,
                   waivers=None, arbitration=None):
    if adjudication_version == 2 or contract_version == 'v4.1':
        if contract_version not in (None, 'v4.1') or adjudication_version not in (None, 2):
            raise pilot.RecoveryHold('量化裁决版本不一致')
        return resolve_v41(review, pages, seen_ids or {}, carry, design or {}, auction_blocking_allowed,
                           waivers if waivers is not None else current_waivers()[0], arbitration)
    if contract_version not in (None, 'v4') or adjudication_version not in (None, 1):
        raise pilot.RecoveryHold('未知量化裁决版本')
    if not pilot.conforms(review,pilot.CONTRACT_V4_REVIEW):
        raise pilot.Pending('v4 评审结构无效')
    seen = dict(seen_ids or {})
    blockers, advisories, guards = [],[],[]
    current = set()
    prior_identities = {tuple(item['identity']):number for number,item in seen.items()}
    for issue in review['findings']:
        number,status = issue['issue_id'],issue['evidence_status']
        identity = issue_identity(issue)
        cited = issue['original_pages']
        window = issue['applicable_window']
        if (number in current or not all(issue[key].strip() for key in
                ('issue_id','field','trigger_condition','evidence_source','evidence','impact','acceptance'))
                or set(cited)-set(pages) or len(cited)!=len(set(cited))
                or status=='paper_conflict' and not cited or window is not None and not valid_window(window)):
            raise pilot.Pending('v4 评审缺有效编号、原页或触发证据')
        old = seen.get(number)
        if ((old is not None and old['identity']!=identity)
                or prior_identities.get(tuple(identity),number)!=number):
            raise pilot.Pending(f'跨轮问题编号复用或改号：{number}')
        evidence = (issue['evidence_source']+' '+issue['evidence']).split()
        if old and evidence==old['evidence']:
            if status!=old['status'] or status in BLOCKING:
                raise pilot.Pending(f'同一证据重复打回或裁决矛盾：{number}')
        current.add(number)
        prior_identities[tuple(identity)] = number
        guard_binding = [issue['guard_id'],issue['guard_params'],window]
        if old and evidence==old['evidence'] and guard_binding!=old['guard_binding']:
            raise pilot.Pending(f'无新增证据却改变守卫：{number}')
        seen[number] = dict(identity=identity,evidence=evidence,status=status,guard_binding=guard_binding)
        if status in BLOCKING:
            blockers.append(issue)
        elif status=='unverified_trigger' and issue['impact_level']=='execution_edge':
            try:
                validate_guard(issue['guard_id'],issue['guard_params'],legacy=True)
            except ValueError as exc:
                raise pilot.Pending(str(exc)) from exc
            guards.append(dict(guard_id=issue['guard_id'],guard_params=issue['guard_params'],
                               issue_id=number,applicable_window=window))
            advisories.append(dict(issue,basis='runtime_guard',verification_action='runtime_guard_halt'))
        else:
            basis = 'implementation_check' if status=='unverified_trigger' else 'caveat'
            advisories.append(dict(issue,basis=basis,verification_action='caveat'))
    if set(carry)-current:
        raise pilot.Pending('增量评审缺沿用的观察项或守卫编号')
    decision = 'RETURN' if blockers else 'APPROVE_WITH_CAVEATS' if advisories else 'APPROVE'
    return dict(decision=decision,blockers=blockers,advisories=advisories,runtime_guards=guards,seen_ids=seen)


def current_waivers():
    try:
        return quant_gate.load_waivers()
    except quant_gate.WaiverError as exc:
        raise pilot.RecoveryHold(str(exc)) from exc


def review_contract(work):
    marker = read_json(inside(work, VERSION_FILE))
    if marker == {'version': VERSION, **V41}:
        return V41
    if marker == {'version': VERSION}:
        return dict(contract_version='v4', adjudication_version=1)
    raise pilot.RecoveryHold('设计合同版本缺失或不一致')


def validate_v41_review(review, pages):
    if not pilot.conforms(review, pilot.CONTRACT_V4_1_REVIEW):
        raise pilot.Pending('v4.1 评审结构无效')
    numbers = {'SOURCE-EXEC-AUCTION'}
    for issue in review['findings']:
        number = issue['issue_id']
        cited = issue['original_pages']
        window = issue['applicable_window']
        if (number in numbers or number != number.strip() or not all(issue[key].strip() for key in
                ('issue_id', 'field', 'rule_id', 'trigger_condition', 'evidence_source',
                 'evidence', 'impact', 'acceptance')) or issue['rule_id'] != issue['rule_id'].strip()
                or set(cited)-set(pages) or len(cited)!=len(set(cited))
                or issue['evidence_status']=='paper_conflict' and not cited
                or window is not None and not valid_window(window)):
            raise pilot.Pending('v4.1 评审缺有效编号、原页或触发证据')
        numbers.add(number)
        if issue['guard_id'] is not None or any(v is not None for v in issue['guard_params'].values()):
            try:
                validate_guard(issue['guard_id'], issue['guard_params'])
            except ValueError as exc:
                raise pilot.Pending(str(exc)) from exc


def auction_finding(design):
    requirement = source_grounding.design_auction_requirement(design)
    if not requirement:
        return None
    return dict(issue_id='SOURCE-EXEC-AUCTION', rule_id='UNGROUNDED-AUCTION-GATE',
                field='rule_contract.execution.auction_requirement', uses_synthetic_only=False,
                evidence_status='verified_trigger', impact_level='execution_edge',
                evidence_source='程序核查草案及竞价原文授权',
                evidence=json.dumps(requirement, ensure_ascii=False, sort_keys=True),
                trigger_condition='草案要求竞价数据且原文或授权无对应硬门槛',
                impact='正式日线回放被阻断', acceptance='移除无原文或授权依据的竞价数据硬门槛',
                original_pages=[], applicable_window=None, verification_action='block_design',
                guard_id=None, guard_params={})


def arbitration_rulings(answer, candidates):
    if not pilot.conforms(answer, pilot.CONTRACT_V4_1_ARBITRATION):
        raise pilot.RecoveryHold('v4.1 仲裁回执结构无效')
    rulings = {row['issue_id']: row for row in answer['rulings']}
    if (len(rulings)!=len(answer['rulings']) or set(rulings)!={row['issue_id'] for row in candidates}
            or any(not row['reason'].strip() for row in rulings.values())):
        raise pilot.RecoveryHold('v4.1 仲裁回执未逐项覆盖待裁决编号')
    return rulings


def resolve_v41(review, pages, seen, carry, design, auction_allowed, waivers, arbitration):
    validate_v41_review(review, pages)
    findings = list(review['findings'])
    if not auction_allowed:
        injected = auction_finding(design)
        if injected and not any(
                row['field'] == injected['field']
                and (quant_gate.redline(row) or row['evidence_status'] in quant_gate.STRONG_EVIDENCE)
                for row in findings):
            findings.append(injected)
    if set(carry)-{issue['issue_id'] for issue in findings}:
        raise pilot.Pending('增量评审缺沿用的观察项或守卫编号')

    profile = design.get('execution_profile_id', PROFILE_ID)
    verdict = quant_gate.evaluate_design_gate([], waivers=waivers)
    verdict['contradiction_filtered'] = []
    seen = dict(seen)
    identities = {}
    for number,row in seen.items():
        identities.setdefault(tuple(row['identity']), set()).add(number)
    for issue in findings:
        number = issue['issue_id']
        identity = issue_identity(issue)
        old = seen.get(number)
        evidence = [' '.join(issue[key].split()) for key in ('evidence_source', 'evidence')]
        evidence.append(sorted(issue['original_pages']))
        redline = quant_gate.redline(issue)
        strong = issue['evidence_status'] in quant_gate.STRONG_EVIDENCE
        routed = quant_gate.evaluate_design_gate([issue], waivers=waivers, execution_profile_id=profile)
        buckets = {key: routed[key] for key in ('blockers', 'waived', 'runtime_guards', 'filtered_noise',
                                               'needs_arbitration', 'advisories') if routed[key]}
        same_evidence = old is not None and old['evidence']==evidence
        escalating = 'blockers' in buckets or 'needs_arbitration' in buckets
        reclassified = (old is not None and old['identity'][::2]==identity[::2]
                        and (redline or strong or same_evidence and escalating))
        if not reclassified and (old is not None and old['identity']!=identity
                or number not in identities.get(tuple(identity), {number})):
            raise pilot.Pending(f'跨轮问题编号复用或改号：{number}')
        if same_evidence:
            prior_buckets = old['buckets']
            if escalating and 'blockers' in prior_buckets:
                raise pilot.RecoveryHold(f'跨轮阻塞项无新增证据：{number}')
            if escalating and not (redline or strong) and 'needs_arbitration' not in prior_buckets:
                verdict['contradiction_filtered'].append(number)
                buckets = prior_buckets
                identity = old['identity']
            elif 'runtime_guards' in prior_buckets and not (redline or strong):
                if prior_buckets['runtime_guards'] != buckets.get('runtime_guards'):
                    raise pilot.Pending(f'无新增证据却改变守卫：{number}')
        identities.setdefault(tuple(identity), set()).add(number)
        seen[number] = dict(identity=identity, evidence=evidence, buckets=buckets)
        for key, rows in buckets.items():
            verdict[key].extend(rows)
        verdict['consistency_violations'].extend(routed['consistency_violations'])

    if arbitration is not None:
        candidates = verdict['needs_arbitration']
        if verdict['blockers'] or not candidates:
            raise pilot.RecoveryHold('v4.1 决议绑定了意外的仲裁回执')
        rulings = arbitration_rulings(arbitration, candidates)
        for issue in candidates:
            number = issue['issue_id']
            ruling = rulings[number]
            row = dict(issue, arbitration_reason=ruling['reason'])
            key = 'blockers' if ruling['decision']=='block' else 'advisories'
            if key == 'advisories':
                row.update(basis='implementation_check', verification_action='caveat')
            verdict[key].append(row)
            seen[number]['buckets'] = {key: [row]}
        verdict['needs_arbitration'] = []
    verdict['seen_ids'] = seen
    verdict['decision'] = quant_gate.decision_for(verdict)
    return verdict


def pages_for(job, context=''):
    path = job/'source.txt'
    text = path.read_text(encoding='utf-8-sig') if path.is_file() else context
    return sorted(set(map(int,re.findall(r'^--- PDF 第 (\d+) 页 ---\s*$',text,re.M))))


def immutable_json(path, value):
    if path.exists():
        if read_json(path)!=value:
            raise pilot.RecoveryHold(f'续接产物与当前裁决不符：{path.name}')
    else:
        save_json(path,value,durable=True)


def signed_review(job, approval, proposed):
    """Reconstruct the accepted Codex answer instead of trusting copies of its guards."""
    work = job/'dual-design'
    versions = review_contract(work)
    if versions == V41:
        try:
            return signed_v41(job, approval, proposed)
        except pilot.RecoveryHold:
            raise
        except (pilot.Pending, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise pilot.RecoveryHold(f'v4.1 裁决签名待核：{exc}') from exc
    if any(approval.get(key, value)!=value for key, value in versions.items()):
        raise ValueError('v4 批准记录的合同或裁决版本不一致')
    binding = [digest(inside(job,'source.pdf')),pilot.token(proposed)]
    phase = approval['review_phase']
    if not re.fullmatch(r'(?:repair-[0-9a-f]{8}-)?review-[0-2]',phase):
        raise ValueError('v4 裁决阶段身份无效')
    review,_ = confirmed_response(job, phase, approval['review_receipt'], approval['review_sha256'],
                                  pilot.CONTRACT_V4_REVIEW, binding)
    resolution = pilot.read_expected(inside(work,approval['resolution_path']),approval['resolution_sha256'])
    actual = resolve_review(review,pages=pages_for(job))
    if (resolution['binding']!=binding or resolution['review_sha256']!=approval['review_sha256']
            or actual['blockers'] or resolution['blockers']
            or any(resolution[key]!=actual[key] for key in ('decision','advisories','runtime_guards'))):
        raise ValueError('签名裁决与批准记录不一致')
    return actual


def confirmed_response(job, phase, receipt_path, sha256, schema, binding):
    work = job/'dual-design'
    receipt = inside(work, receipt_path)
    record = pilot.read_expected(receipt, sha256)
    if not re.fullmatch(r'[0-9a-f]{16}',record['attempt']):
        raise ValueError('v4 裁决尝试身份无效')
    instruction = inside(receipt.parent,f"{record['attempt']}/input.txt").read_bytes().decode('utf-8')
    policy = pilot.run_model_policy(job)
    model,effort = pilot.phase_settings(work,phase,'codex',instruction,schema,binding,(),'high',policy)
    version = policy['protocol_version']
    signature = pilot.token(pilot.request_fields(phase,'codex',model,effort,instruction,schema,binding,(),version))
    review,_ = pilot.verify_dispatch_receipt(receipt,phase,'codex',binding,instruction,schema,
        signature=signature,protocol_version=version,policy=policy,expected_model=model,expected_effort=effort)
    return review,signature


def v41_binding(source, design, prior_ref, waiver_sha, auction_allowed):
    return [source, pilot.token(design), V41, prior_ref, waiver_sha, auction_allowed]


def arbitration_binding(binding, review_sha, candidates):
    return [*binding, review_sha, pilot.token(candidates)]


def v41_validation(pages, design, prior, waivers, auction_allowed):
    carry = [issue['issue_id'] for key in ('advisories', 'waived', 'filtered_noise')
             for issue in prior.get(key, ())]
    return dict(**V41, pages=pages, design=design, seen_ids=prior.get('seen_ids'), carry=carry,
                waivers=waivers, auction_blocking_allowed=auction_allowed)


def reconstruct_v41(job, reference, revision, waivers, waiver_sha):
    work = job/'dual-design'
    path = f'review-resolution-{revision}.json'
    if reference['path']!=path:
        raise pilot.RecoveryHold('v4.1 前轮或本轮决议路径不匹配')
    resolution = pilot.read_expected(inside(work, path), reference['sha256'])
    if (any(resolution[key]!=value for key,value in V41.items())
            or resolution['waivers_sha256']!=waiver_sha):
        raise pilot.RecoveryHold('v4.1 裁决版本或量化豁免指纹改变')
    prior_ref = resolution['prior_resolution_ref']
    if revision:
        _,prior = reconstruct_v41(job, prior_ref, revision-1, waivers, waiver_sha)
        if prior['decision']!='RETURN':
            raise pilot.RecoveryHold('v4.1 前轮缺返修裁决')
    else:
        if prior_ref is not None:
            raise pilot.RecoveryHold('v4.1 首轮不得引用前轮决议')
        prior = {}
    phase = f'review-{revision}'
    proposal = f'proposal-{revision}.json'
    if resolution['review_phase']!=phase or resolution['proposal_path']!=proposal:
        raise pilot.RecoveryHold('v4.1 决议中的评审阶段或方案路径无效')
    design = pilot.read_expected(inside(work, proposal), resolution['proposal_sha256'])
    auction_allowed = resolution['auction_blocking_allowed']
    if type(auction_allowed) is not bool:
        raise pilot.RecoveryHold('v4.1 竞价授权状态无效')
    binding = v41_binding(digest(inside(job, 'source.pdf')), design, prior_ref, waiver_sha, auction_allowed)
    review_sha = resolution['review_sha256']
    review,_ = confirmed_response(job, phase, resolution['review_receipt'], review_sha,
                                  pilot.CONTRACT_V4_1_REVIEW, binding)
    validation = v41_validation(pages_for(job), design, prior, waivers, auction_allowed)
    actual = resolve_review(review, **validation)
    arbitration = resolution['arbitration_receipt']
    if actual['decision']=='NEEDS_ARBITRATION':
        if not arbitration:
            raise pilot.RecoveryHold('v4.1 裁决缺必要仲裁回执')
        arb_binding = arbitration_binding(binding, review_sha, actual['needs_arbitration'])
        answer,signature = confirmed_response(job, f'arbitrate-{revision}', arbitration['path'],
            arbitration['sha256'], pilot.CONTRACT_V4_1_ARBITRATION, arb_binding)
        if arbitration['request_sha256']!=signature or arbitration['answer']!=answer:
            raise pilot.RecoveryHold('v4.1 仲裁请求指纹或裁定答复不一致')
        actual = resolve_review(review, **validation, arbitration=answer)
    elif arbitration is not None:
        raise pilot.RecoveryHold('v4.1 决议绑定了意外的仲裁回执')
    if (resolution['binding']!=binding or resolution['waived_findings']!=actual['waived']
            or any(resolution[key]!=value for key,value in actual.items())):
        raise pilot.RecoveryHold('v4.1 重算裁决与签名记录不一致')
    return resolution,actual


def signed_v41(job, approval, proposed):
    waivers,waiver_sha = current_waivers()
    revision = approval['revisions']
    if type(revision) is not int or revision not in range(3):
        raise pilot.RecoveryHold('v4.1 批准轮次无效')
    resolution,actual = reconstruct_v41(job, dict(path=approval['resolution_path'],
        sha256=approval['resolution_sha256']), revision, waivers, waiver_sha)
    keys = (*V41_BINDINGS, 'review_phase', 'review_receipt', 'review_sha256', 'proposal_path', 'proposal_sha256')
    if (any(approval[key]!=resolution[key] for key in keys)
            or resolution['binding'][1]!=pilot.token(proposed)
            or actual['decision'] not in ('APPROVE', 'APPROVE_WITH_CAVEATS')):
        raise pilot.RecoveryHold('v4.1 批准记录与签名裁决不一致')
    return actual


def approval_evidence(job, approval):
    work = job/'dual-design'
    proposed = pilot.read_expected(inside(work,approval['proposal_path']),approval['proposal_sha256'])
    if (approval['source_sha256']!=digest(inside(job,'source.pdf'))
            or approval['preflight_sha256']!=digest(inside(work,market.FILE))):
        raise ValueError('v4 批准原文或首审核证指纹改变')
    facts = read_json(work/market.FILE)
    for name,fingerprint in {**facts['files'],**approval.get('coverage_files',{})}.items():
        if digest(inside(job,name))!=fingerprint:
            raise ValueError(f'v4 覆盖证据指纹改变：{name}')
    return proposed,signed_review(job,approval,proposed)


def protocol_for(job, design, approval, source_id):
    window = approval['formal_replay_window']
    uses_proxy = any(item['proxy'] is not None for item in design['handoff']['data_inputs'])
    profile = standard_profile()
    plan = dict(planned_start=window['start'],planned_end=window['end'],
                ledger_path='ledger.csv',date_column='date',equity_column='equity',calendar_path=CALENDAR,
                proxy_used=uses_proxy,initial_capital=design.get('initial_capital',profile['initial_capital']),
                cost_profile='NORMAL',ledger_market='CN',currency='CNY')
    protocol = dict(design_contract_version=VERSION,strategy_id=source_id,
        strategy_version=f"v4-{approval['proposal_sha256'][:12]}",source_kind=design['source_kind'],
        source_pages=design['handoff']['original_pages'],screening_scope='official',
        ledger_market='CN',currency='CNY',drawdown_scope=design.get('drawdown_scope','other'),
        rule_contract=design['rule_contract'],v1_preflight=plan,
        approval_review_sha256=approval['review_sha256'],**{key:approval[key] for key in BINDING_FIELDS})
    if approval.get('contract_version')=='v4.1':
        protocol.update(V41)
    if uses_proxy:
        path = job/f'{market.FOLDER}/approved-proxy-evidence.json'
        if not path.is_file():
            raise CoveragePending(f'待补已审批代理的独立取证回执 {path.relative_to(job).as_posix()}')
        proof = read_json(path)
        proxy_receipts(proof,lambda name:inside(job,name),digest)
        protocol['approved_proxy_evidence'] = proof
    return protocol


def finish(job, preflight, source_id, pending):
    work = job/'dual-design'
    if review_contract(work)==V41 and read_json(inside(work, PENDING))!=pending:
        raise pilot.RecoveryHold('v4.1 续办的待批准记录与落盘裁决不一致')
    proposed,verdict = approval_evidence(job,pending)
    try:
        windows = market.formal_windows(job,preflight,proposed,pilot.token(proposed))
    except (OSError,ValueError,KeyError,TypeError,AttributeError) as exc:
        raise CoveragePending(f'独立补证回执待核：{exc}') from exc
    window = windows['formal_replay_window']
    if window is None:
        save_json(work/'coverage_pending.json',dict(windows,preflight_sha256=pending['preflight_sha256'],
                  design_token=pilot.token(proposed),supplement=market.SUPPLEMENT,
                  required=market.coverage_requirements(proposed,preflight)),durable=True)
        missing = '、'.join(item['field']+'/'+item['scope'] for item in windows['missing'])
        raise CoveragePending(f'{windows["reason"]}。{missing}')
    bindings = dict(execution_profile_id=PROFILE_ID,execution_profile_sha256=EXECUTION_PROFILE_SHA256,
                    formal_replay_window=window,runtime_guards=verdict['runtime_guards'])
    approved = dict(pending,**bindings,coverage_files=windows['coverage_files'],
                    common_data_coverage=windows['common_data_coverage'],paper_window=windows['paper_window'])
    design = dict(proposed,**bindings,planned_start=window['start'],planned_end=window['end'],
                  common_data_coverage=windows['common_data_coverage'])
    protocol = protocol_for(job,design,approved,source_id)
    immutable_json(job/CALENDAR,windows['formal_sessions'])
    immutable_json(job/'protocol.json',protocol)
    seal_research(job,source_id,require_calendar=True)
    immutable_json(work/'design_spec.json',design)
    approved['design_sha256'] = digest(work/'design_spec.json')
    approved['protocol_sha256'] = digest(job/'protocol.json')
    approved['formal_calendar_sha256'] = digest(job/CALENDAR)
    atomic_text(work/'design_plan.md','# '+design['title']+'\n\n'+'\n'.join(
        f"- **{key}** {item['rule']}。依据 {item['basis']}" for key,item in design['rule_contract'].items())+
        '\n\n'+'\n'.join(f'- {item}' for item in design['caveats']))
    immutable_json(work/APPROVAL,approved)
    (work/PENDING).unlink(missing_ok=True)
    (work/'coverage_pending.json').unlink(missing_ok=True)
    return design,approved['design_sha256'],verdict['advisories']


def prepare(job, context, call, preflight, source_id, auction_policy):
    work = job/'dual-design'
    if preflight is None or not source_id:
        raise pilot.RecoveryHold('v4 首审核证或候选身份缺失')
    v41 = review_contract(work)==V41
    if (work/APPROVAL).is_file():
        approved = read_json(work/APPROVAL)
        design = pilot.read_expected(work/'design_spec.json',approved['design_sha256'])
        verdict = match(job,check_research_freeze(job,source_id),design)
        if v41 and (work/PENDING).is_file():
            pending = read_json(work/PENDING)
            if any(pending[key]!=approved[key] for key in (*V41_BINDINGS, 'resolution_sha256')):
                raise pilot.RecoveryHold('v4.1 待批准与批准记录的量化裁决绑定不一致')
        (work/PENDING).unlink(missing_ok=True)
        (work/'coverage_pending.json').unlink(missing_ok=True)
        return design,approved['design_sha256'],verdict['advisories']
    if (work/PENDING).is_file():
        return finish(job,preflight,source_id,read_json(work/PENDING))

    source = digest(inside(job,'source.pdf'))
    initial = digest(inside(work,market.FILE))
    pages = pages_for(job,context)
    prior,carry,seen,previous,prefix = [],[],{},None,''
    prior_ref,prior_verdict = None,{}
    if v41:
        waivers,waiver_sha = current_waivers()
    seed_path = work/'supplemental-design-repair.json'
    if seed_path.is_file():
        if v41:
            raise pilot.RecoveryHold('v4.1 增量评审须由已签名的本轮流水线前轮裁决续接')
        seed = read_json(seed_path)
        previous = pilot.read_expected(inside(work,seed['previous_design']),seed['previous_design_sha256'])
        if seed['source_sha256']!=source or not pilot.conforms(previous,pilot.CONTRACT_V4_DESIGN):
            raise pilot.Pending('指定返修的原件或上一版 v4 规格不匹配')
        seed_verdict = resolve_review({'findings':seed['findings']},pages=pages)
        prior,seen = seed_verdict['blockers'],seed_verdict['seen_ids']
        carry = seed_verdict['advisories']
        if not prior:
            raise pilot.Pending('指定返修没有待解决硬伤')
        prefix = f'repair-{digest(seed_path)[:8]}-'
        context += '\n本次定向续办，只修改给定硬伤和直接依赖。独立补证：'+json.dumps(seed['facts'],ensure_ascii=False)
    profile = standard_profile()
    projection = {key:preflight.get(key) for key in ('calendar','market_capabilities','market','last_complete_session')}
    # Keep the complete ETF observations on disk for the program; the model needs only their span and count.
    projection['market'] = {code:{key:value for key,value in info.items() if key!='observation_dates'}
                            for code,info in preflight['market'].items()}
    design_context = ('依据原文给出日线研报独有规则、原页和最小验算。六项规则可直接引用冻结底座。'
        '明确 paper_window（原文无披露则省略）、真正交易的固定标的和所需预热交易观测数。'
        '自动基础字段之外的必要输入以 required_fields 声明。原文披露本金时填写 initial_capital。'
        '按实际资产填写 drawdown_scope。planned 日期只是建议，正式窗口由程序按已核覆盖生成。'
        '禁止全量探测、净值回放和调参。\n'
        + json.dumps(dict(execution_profile_id=PROFILE_ID,profile=profile,preflight=projection),ensure_ascii=False))
    if v41:
        design_context += ('\n若确需竞价数据，明确在 execution 声明对应 required 布尔标志，'
                           '或在 data_dependencies 逐项声明 field 和 required。')
    for revision in range(3):
        phase = f'{prefix}design-{revision}'
        validation = dict(pages=pages,prior=prior)
        if v41:
            validation.update(V41)
        design, draft = call(work,phase,'gemini',context+'\n'+design_context+
            '\n上一版、未关闭硬伤和历史问题编号：'+json.dumps([previous,prior,seen],ensure_ascii=False),
            pilot.CONTRACT_V4_1_DESIGN if v41 else pilot.CONTRACT_V4_DESIGN,
            [source,initial,revision,pilot.token(prior)],allow_write=True,
            validate=partial(pilot.validate_observed_output,'v4_design',validation))
        validate_design(design,validation)
        binding = [source,pilot.token(design)]
        phase = f'{prefix}review-{revision}'
        feedback = FIRST_REVIEW if previous is None else INCREMENTAL_REVIEW
        if v41:
            feedback = V41_REVIEW if previous is None else INCREMENTAL_REVIEW+'\n'+V41_REVIEW
        review_context = context+'\n'+feedback+'\n'+design_context+'\n'
        if not auction_policy['blocking_allowed']:
            review_context += '程序未核证 09:25 竞价硬要求；核查草案是否额外引入该硬门槛。\n'
        changed = sorted(key for key in design.keys() | previous.keys()
                         if design.get(key)!=previous.get(key)) if previous is not None else []
        review_context += json.dumps(dict(design=design,previous=previous,changed=changed,
                                          prior=prior,carry=carry,seen_ids=seen,pages=pages),ensure_ascii=False)
        validation = dict(pages=pages,seen_ids=seen,carry=[issue['issue_id'] for issue in carry])
        schema = pilot.CONTRACT_V4_REVIEW
        review_check = partial(pilot.validate_observed_output,'v4_review',validation)
        if v41:
            schema = pilot.CONTRACT_V4_1_REVIEW
            binding = v41_binding(source, design, prior_ref, waiver_sha, auction_policy['blocking_allowed'])
            validation = v41_validation(pages, design, prior_verdict, waivers, auction_policy['blocking_allowed'])
            review_check = partial(pilot.validate_observed_output,'v4.1_review',dict(pages=pages))
        review,receipt = call(work,phase,'codex',review_context,schema,binding,validate=review_check)
        if read_json(receipt)['binding']!=binding:
            raise pilot.Pending('拒绝错版 v4 方案评审回执')
        verdict = resolve_review(review,**validation)
        if (not v41 and not auction_policy['blocking_allowed'] and source_grounding.legacy_ungrounded_auction_rule(
                design['rule_contract']['execution']['rule'])):
            if not any(issue['field']=='rule_contract.execution.auction_requirement' for issue in verdict['blockers']):
                raise pilot.Pending('需纠正竞价硬门槛，缺少原文执行证据或用户授权')
        resolution = work/f'{prefix}review-resolution-{revision}.json'
        proposal = work/f'{prefix}proposal-{revision}.json'
        review_sha = digest(receipt)
        review_path = receipt.relative_to(work).as_posix()
        bindings = {}
        if v41:
            arbitration = None
            if verdict['decision']=='NEEDS_ARBITRATION':
                arbitration,verdict = arbitrate(job, call, context, phase, design, binding, review_sha,
                                                review, verdict, validation)
            bindings = dict(**V41, prior_resolution_ref=prior_ref, arbitration_receipt=arbitration,
                            waivers_sha256=waiver_sha, waived_findings=verdict['waived'])
            immutable_json(proposal,design)
            immutable_json(resolution,dict(verdict, **bindings, binding=binding, review_sha256=review_sha,
                review_phase=phase, review_receipt=review_path, proposal_path=proposal.name,
                proposal_sha256=digest(proposal), auction_blocking_allowed=auction_policy['blocking_allowed']))
            prior_ref = dict(path=resolution.name, sha256=digest(resolution))
            prior_verdict = verdict
        else:
            immutable_json(resolution,dict(verdict,binding=binding,review_sha256=review_sha))
        if not verdict['blockers']:
            immutable_json(proposal,design)
            pending = dict(source_sha256=source,preflight_sha256=initial,proposal_path=proposal.name,
                proposal_sha256=digest(proposal),review_phase=phase,review_sha256=review_sha,
                review_receipt=review_path,resolution_path=resolution.name,
                resolution_sha256=digest(resolution),design_receipt=draft.relative_to(work).as_posix(),
                revisions=revision,**bindings)
            if not v41:
                approval_evidence(job,pending)
            immutable_json(work/PENDING,pending)
            return finish(job,preflight,source_id,pending)
        previous,prior,carry,seen = design,verdict['blockers'],verdict['advisories'],verdict['seen_ids']
        if v41:
            carry = [*carry, *verdict['waived'], *verdict['filtered_noise']]
    remaining = '、'.join(item['issue_id'] for item in prior)
    raise pilot.Pending(f'三轮方案评审后仍有硬伤（{remaining}），未冻结方案')


def arbitrate(job, call, context, phase, design, binding, review_sha, review, verdict, validation):
    work = job/'dual-design'
    phase = phase.replace('review-', 'arbitrate-', 1)
    candidates = verdict['needs_arbitration']
    arb_binding = arbitration_binding(binding, review_sha, candidates)
    source = job/'source.txt'
    text = source.read_text(encoding='utf-8-sig') if source.is_file() else context
    parts = re.split(r'^--- PDF 第 (\d+) 页 ---\s*$',text,flags=re.M)
    cited = {str(page) for issue in candidates for page in issue['original_pages']}
    excerpts = {page: content.strip() for page,content in zip(parts[1::2],parts[2::2]) if page in cited}
    instruction = ARBITRATION_PROMPT+'\n'+json.dumps(
        dict(design=design, findings=candidates, original_pages=excerpts), ensure_ascii=False)
    schema = pilot.CONTRACT_V4_1_ARBITRATION
    _,receipt = call(work,phase,'codex',instruction,schema,arb_binding)
    path,sha256 = receipt.relative_to(work).as_posix(),digest(receipt)
    answer,signature = confirmed_response(job,phase,path,sha256,schema,arb_binding)
    final = resolve_review(review, **validation, arbitration=answer)
    return dict(path=path, sha256=sha256, request_sha256=signature, answer=answer),final


def match(job, protocol, design=None):
    work = job/'dual-design'
    versions = review_contract(work)
    if protocol.get('design_contract_version')!=VERSION:
        raise ValueError('v4 设计合同版本缺失或不一致')
    approved = read_json(inside(work,APPROVAL))
    if versions==V41 and any(protocol.get(key)!=value for key,value in versions.items()):
        raise pilot.RecoveryHold('v4.1 冻结协议评审版本不一致')
    proposed,verdict = approval_evidence(job,approved)
    final = pilot.read_expected(inside(work,'design_spec.json'),approved['design_sha256'])
    if design is not None and final!=design:
        raise ValueError('v4 最终批准设计不一致')
    window = approved['formal_replay_window']
    plan = protocol['v1_preflight']
    expected = dict(execution_profile_id=PROFILE_ID,execution_profile_sha256=EXECUTION_PROFILE_SHA256,
                    formal_replay_window=window,runtime_guards=verdict['runtime_guards'])
    if (not valid_window(window)
            or any(key not in record or record[key]!=value for record in (protocol,approved,final)
                   for key,value in expected.items())
            or not all(plan.get(f'planned_{key}')==final[f'planned_{key}']==window[key] for key in ('start','end'))
            or protocol.get('rule_contract')!=final['rule_contract'] or final['rule_contract']!=proposed['rule_contract']
            or protocol.get('source_kind')!=final['source_kind'] or final['source_kind']!=proposed['source_kind']
            or protocol.get('approval_review_sha256')!=approved['review_sha256']
            or read_json(inside(job,'protocol.json'))!=protocol
            or digest(job/'protocol.json')!=approved['protocol_sha256']
            or digest(inside(job,CALENDAR))!=approved['formal_calendar_sha256']):
        raise ValueError('v4 执行底座、正式窗口、签名守卫或冻结协议指纹不一致')
    return verdict


def enforce_guards(job, book, protocol):
    from account_checks import AccountMismatch, GuardReplay

    try:
        if not applies(job,protocol):
            return
        verdict = match(job,protocol)
        if read_json(inside(book,'protocol.json'))!=protocol:
            raise ValueError('账本使用的 v4 协议与根候选不一致')
        guards = verdict['runtime_guards']
        if not guards:
            return
        seal = check_replay_seal(book,protocol)['files']
        if GUARD_EVIDENCE not in seal:
            raise ValueError('缺事前封存的运行时守卫核验清单')
        evidence = read_json(inside(book,GUARD_EVIDENCE))
        if set(evidence)!={guard['issue_id'] for guard in guards}:
            raise ValueError('守卫核验清单与签名裁决不一致')
        form = protocol['formal_replay_window']
        replay = None
        for guard in guards:
            guard_id,params = guard['guard_id'],guard['guard_params']
            validate_guard(guard_id,params)
            applies_to = guard['applicable_window'] or form
            window = dict(start=max(form['start'],applies_to['start']),end=min(form['end'],applies_to['end']))
            name = evidence[guard['issue_id']]
            if name==GUARD_EVIDENCE or name not in seal:
                raise ValueError(f'{guard_id} 缺独立且已封存的事件覆盖')
            if window['start']<=window['end']:
                definition = GUARD_REGISTRY[guard_id]
                if definition.needs_replay_account and replay is None:
                    replay = GuardReplay.read(book, protocol, seal)
                definition.verify(read_json(inside(book,name)), window, params, replay=replay)
    except (OSError,ValueError,KeyError,TypeError,AttributeError,pilot.Pending) as exc:
        raise AccountMismatch(f'v4 运行时守卫拦截：{exc}') from exc

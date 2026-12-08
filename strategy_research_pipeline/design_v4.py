"""Program adjudication, deferred approval and replay binding for design v4."""

from datetime import date
from functools import partial
import json
import re

import dual_pilot as pilot
from execution_profiles import (
    BINDING_FIELDS, EXECUTION_PROFILE_SHA256, PROFILE_ID, check_split_evidence,
    standard_profile, validate_guard,
)
import review_preflight as market
import source_grounding
from v1_handoff import (
    atomic_text, check_replay_seal, check_research_freeze, digest, inside, read_json,
    proxy_receipts, save_json, seal_research,
)


VERSION = 4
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
    if not pilot.conforms(design,pilot.CONTRACT_V4_DESIGN):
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


def resolve_review(review, *, pages, seen_ids=None, carry=()):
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
                validate_guard(issue['guard_id'],issue['guard_params'])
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
    binding = [digest(inside(job,'source.pdf')),pilot.token(proposed)]
    phase = approval['review_phase']
    if not re.fullmatch(r'(?:repair-[0-9a-f]{8}-)?review-[0-2]',phase):
        raise ValueError('v4 裁决阶段身份无效')
    receipt = inside(work,approval['review_receipt'])
    record = pilot.read_expected(receipt,approval['review_sha256'])
    if not re.fullmatch(r'[0-9a-f]{16}',record['attempt']):
        raise ValueError('v4 裁决尝试身份无效')
    instruction = inside(receipt.parent,f"{record['attempt']}/input.txt").read_bytes().decode('utf-8')
    policy = pilot.run_model_policy(job)
    schema = pilot.CONTRACT_V4_REVIEW
    model,effort = pilot.phase_settings(work,phase,'codex',instruction,schema,binding,(),'high',policy)
    version = policy['protocol_version']
    signature = pilot.token(pilot.request_fields(phase,'codex',model,effort,instruction,schema,binding,(),version))
    review,_ = pilot.verify_dispatch_receipt(receipt,phase,'codex',binding,instruction,schema,
        signature=signature,protocol_version=version,policy=policy,expected_model=model,expected_effort=effort)
    resolution = pilot.read_expected(inside(work,approval['resolution_path']),approval['resolution_sha256'])
    actual = resolve_review(review,pages=pages_for(job))
    if (resolution['binding']!=binding or resolution['review_sha256']!=approval['review_sha256']
            or actual['blockers'] or resolution['blockers']
            or any(resolution[key]!=actual[key] for key in ('decision','advisories','runtime_guards'))):
        raise ValueError('签名裁决与批准记录不一致')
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
    if (work/APPROVAL).is_file():
        approved = read_json(work/APPROVAL)
        design = pilot.read_expected(work/'design_spec.json',approved['design_sha256'])
        verdict = match(job,check_research_freeze(job,source_id),design)
        (work/PENDING).unlink(missing_ok=True)
        (work/'coverage_pending.json').unlink(missing_ok=True)
        return design,approved['design_sha256'],verdict['advisories']
    if (work/PENDING).is_file():
        return finish(job,preflight,source_id,read_json(work/PENDING))

    source = digest(inside(job,'source.pdf'))
    initial = digest(inside(work,market.FILE))
    pages = pages_for(job,context)
    prior,carry,seen,previous,prefix = [],[],{},None,''
    seed_path = work/'supplemental-design-repair.json'
    if seed_path.is_file():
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
    for revision in range(3):
        phase = f'{prefix}design-{revision}'
        validation = dict(pages=pages,prior=prior)
        design, draft = call(work,phase,'gemini',context+'\n'+design_context+
            '\n上一版、未关闭硬伤和历史问题编号：'+json.dumps([previous,prior,seen],ensure_ascii=False),
            pilot.CONTRACT_V4_DESIGN,[source,initial,revision,pilot.token(prior)],allow_write=True,
            validate=partial(pilot.validate_observed_output,'v4_design',validation))
        validate_design(design,validation)
        binding = [source,pilot.token(design)]
        phase = f'{prefix}review-{revision}'
        feedback = FIRST_REVIEW if previous is None else INCREMENTAL_REVIEW
        review_context = context+'\n'+feedback+'\n'+design_context+'\n'
        if not auction_policy['blocking_allowed']:
            review_context += '程序未核证 09:25 竞价硬要求；核查草案是否额外引入该硬门槛。\n'
        changed = sorted(key for key in design.keys() | previous.keys()
                         if design.get(key)!=previous.get(key)) if previous is not None else []
        review_context += json.dumps(dict(design=design,previous=previous,changed=changed,
                                          prior=prior,carry=carry,seen_ids=seen,pages=pages),ensure_ascii=False)
        validation = dict(pages=pages,seen_ids=seen,carry=[issue['issue_id'] for issue in carry])
        review,receipt = call(work,phase,'codex',review_context,pilot.CONTRACT_V4_REVIEW,binding,
            validate=partial(pilot.validate_observed_output,'v4_review',validation))
        if read_json(receipt)['binding']!=binding:
            raise pilot.Pending('拒绝错版 v4 方案评审回执')
        verdict = resolve_review(review,**validation)
        if (not auction_policy['blocking_allowed'] and source_grounding.ungrounded_auction_rule(
                design['rule_contract']['execution']['rule'])):
            if not any(issue['field']=='rule_contract.execution.auction_requirement' for issue in verdict['blockers']):
                raise pilot.Pending('需纠正竞价硬门槛，缺少原文执行证据或用户授权')
        resolution = work/f'{prefix}review-resolution-{revision}.json'
        immutable_json(resolution,dict(verdict,binding=binding,review_sha256=digest(receipt)))
        if not verdict['blockers']:
            proposal = work/f'{prefix}proposal-{revision}.json'
            immutable_json(proposal,design)
            pending = dict(source_sha256=source,preflight_sha256=initial,proposal_path=proposal.name,
                proposal_sha256=digest(proposal),review_phase=phase,review_sha256=digest(receipt),
                review_receipt=receipt.relative_to(work).as_posix(),resolution_path=resolution.name,
                resolution_sha256=digest(resolution),design_receipt=draft.relative_to(work).as_posix(),
                revisions=revision)
            approval_evidence(job,pending)
            immutable_json(work/PENDING,pending)
            return finish(job,preflight,source_id,pending)
        previous,prior,carry,seen = design,verdict['blockers'],verdict['advisories'],verdict['seen_ids']
    remaining = '、'.join(item['issue_id'] for item in prior)
    raise pilot.Pending(f'三轮方案评审后仍有硬伤（{remaining}），未冻结方案')


def match(job, protocol, design=None):
    work = job/'dual-design'
    if (read_json(inside(work,VERSION_FILE))!={'version':VERSION}
            or protocol.get('design_contract_version')!=VERSION):
        raise ValueError('v4 设计合同版本缺失或不一致')
    approved = read_json(inside(work,APPROVAL))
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
    from account_checks import AccountMismatch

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
        for guard in guards:
            guard_id,params = guard['guard_id'],guard['guard_params']
            validate_guard(guard_id,params)
            applies_to = guard['applicable_window'] or form
            window = dict(start=max(form['start'],applies_to['start']),end=min(form['end'],applies_to['end']))
            name = evidence[guard['issue_id']]
            if name==GUARD_EVIDENCE or name not in seal:
                raise ValueError(f'{guard_id} 缺独立且已封存的事件覆盖')
            if window['start']<=window['end']:
                check_split_evidence(read_json(inside(book,name)),window,params)
    except (OSError,ValueError,KeyError,TypeError,AttributeError,pilot.Pending) as exc:
        raise AccountMismatch(f'v4 运行时守卫拦截：{exc}') from exc

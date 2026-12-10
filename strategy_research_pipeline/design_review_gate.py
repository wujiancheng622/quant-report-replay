"""Stage 2B incremental design-review gate with anti-drift locking and max-3-round freeze.

Rules:
- Round 1 creates a numbered hard-issue checklist from Gemini's strategy design.
  0 hard issues -> immediate freeze.
- Rounds 2-3 ONLY verify whether previously open Round-1 issues were resolved.
  Any brand-new issue IDs injected in Round 2+ are programmatically dropped/ignored
  so review never drifts into infinite re-audits.
- After Round 3 completes, the design unconditionally freezes and hands off to
  Stage 3 coding, attaching any remaining unresolved items as residual notes.
"""

from __future__ import annotations

import json
from pathlib import Path


MAX_ROUNDS = 3
DEFAULT_PROFILE = Path(__file__).with_name('data_source_capability_profile.json')


def load_allowed_domain_menu(profile_path: Path = DEFAULT_PROFILE) -> list[dict]:
    """Load the canonical supported data domain menu from the capability profile."""
    profile = json.loads(Path(profile_path).read_text(encoding='utf-8'))
    menu = []
    for name, info in sorted(profile.get('domains', {}).items()):
        if info.get('status') == 'supported':
            menu.append(dict(
                domain=name,
                primary=info.get('primary', ''),
                key_fields=info.get('key_fields', []),
            ))
    return menu


def validate_brief_domains(brief: dict, profile_path: Path = DEFAULT_PROFILE) -> dict:
    """Validate that brief required_fields strictly use canonical domain IDs or `unsupported:<reason>`."""
    profile = json.loads(Path(profile_path).read_text(encoding='utf-8'))
    domains = profile.get('domains', {})
    allowed = set()
    for name, info in domains.items():
        if info.get('status') == 'supported':
            allowed.add(name)
            for alias in info.get('aliases', []):
                allowed.add(alias)

    fields = list(brief.get('required_domains', [])) + list(brief.get('required_fields', []))
    invalid = []
    unsupported = []
    valid = []
    for field in fields:
        if not isinstance(field, str) or not field.strip():
            invalid.append(str(field))
        elif field.startswith('unsupported:'):
            unsupported.append(field)
        elif field in allowed:
            valid.append(field)
        else:
            invalid.append(field)
    return dict(ok=not invalid, valid=valid, unsupported=unsupported, invalid=invalid)


def build_design_prompt(source_excerpt: str, profile_path: Path = DEFAULT_PROFILE) -> str:
    """Stage 2A prompt for Gemini: enforces canonical domain menu selection (no invented names)."""
    menu = load_allowed_domain_menu(profile_path)
    menu_lines = '\n'.join(f'- {item["domain"]} (主源: {item["primary"]})' for item in menu)
    return (
        '你是阶段 2A 量化策略方案设计师（Gemini）。请基于下方带页码的研报原文输出策略设计方案与 brief.json。\n'
        '【强约束：默认回测资金与成本口径】\n'
        '1. 除非用户明确指定资金参数，否则 `initial_capital` 一律默认为 `300000.0`（30 万人民币）。\n'
        '2. 手续费与滑点默认口径：股票与 ETF 佣金统一万分之 1（`0.0001`）、最低 5 元（无免五）、沪市股票过户费万 0.1、股票卖出印花税千 0.5；滑点按参考实盘略加一档的保守口径（单边 15bp / `0.0015`）。\n'
        '3. 回测时间窗与代理硬门禁：禁止统一机械截短到 2020-01-02！应优先对齐研报原文的回测起点，在真实数据与程序化验过代理允许的前提下尽量往前拉长回测区间（越久越好）；仅当更早历史确实无数据时，才允许将起点往后挪，且最晚不得晚于 `2020-01-02`（`2020-01-02` 仅作底线阀门），终点必须一直回测到最近一个交易日（禁止提前截断）。若标的上市晚于 2020-01-02，候选代理必须通过程序化重叠期验收（重叠 $\\ge 250$ 交易日、相关系数 $\\ge 0.90$、Beta $0.85\\sim 1.15$、年化跟踪误差 $\\le 7\\%$、年化收益差 $\\le 2.5\\%$、最大回撤差 $\\le 4\\%$、防单边漂移 $|\\text{IR}|\\le 0.60$ [超额 $>1\\%$ 触发]、30 万本金单日占比 $\\le 10\\%$），否则直接判 `history_short` 不进入编码。\n'
        '【强约束：数据域命名规范】\n'
        '1. `required_fields` 必须严格从下方标准数据域菜单中选择，禁止自行拼接或发明复合英文名！\n'
        '2. 若研报需要同时用到多个标准域（例如行业分类 + 分红 + 财报利润），请拆分成多条标准域名分别列出。\n'
        '3. 仅当某项核心数据在 QMT 8002、Tushare 5000、FtShare Free 三源中均确实不存在时，'
        '才允许填写 `unsupported:<缺失原因>`（例如 `unsupported:patent_data`）。\n\n'
        f'【标准数据域菜单（共 {len(menu)} 项）】\n{menu_lines}\n\n'
        f'【带页码研报原文】\n{source_excerpt}\n'
    )


def init_state(design_sha256: str) -> dict:
    return dict(
        status='open',
        design_sha256=design_sha256,
        round=0,
        max_rounds=MAX_ROUNDS,
        locked_checklist=[],
        open_issue_ids=[],
        resolved_issue_ids=[],
        residual_notes=[],
        ignored_new_issues=[],
        history=[],
        frozen_at_round=None,
        forced_freeze=False,
    )


def _normalize_issue(item: dict, index: int) -> dict:
    issue_id = str(item.get('id') or f'D{index}').strip()
    severity = str(item.get('severity') or 'P1').strip().upper()
    if severity not in ('P0', 'P1', 'P2'):
        severity = 'P1'
    return dict(
        id=issue_id,
        severity=severity,
        category=str(item.get('category') or 'logic').strip(),
        description=str(item.get('description') or '').strip(),
        evidence=str(item.get('evidence') or '').strip(),
    )


def apply_round(state: dict, review_output: dict) -> dict:
    """Apply one review round and return the updated gate state."""
    if state.get('status') == 'frozen':
        return state

    next_round = int(state.get('round', 0)) + 1
    state = dict(state)
    state['history'] = list(state.get('history', []))
    state['ignored_new_issues'] = list(state.get('ignored_new_issues', []))

    if next_round == 1:
        raw_issues = review_output.get('issues') or []
        checklist = [
            _normalize_issue(item, idx)
            for idx, item in enumerate(raw_issues, 1)
            if isinstance(item, dict) and str(item.get('description') or '').strip()
        ]
        # Deduplicate IDs while preserving order
        seen = set()
        unique = []
        for item in checklist:
            if item['id'] not in seen:
                seen.add(item['id'])
                unique.append(item)
        state['round'] = 1
        state['locked_checklist'] = unique
        state['open_issue_ids'] = [item['id'] for item in unique]
        state['resolved_issue_ids'] = []
        state['history'].append(dict(round=1, opened=list(state['open_issue_ids'])))
        if not state['open_issue_ids']:
            state['status'] = 'frozen'
            state['frozen_at_round'] = 1
            state['forced_freeze'] = False
        return state

    # Round 2 or Round 3: anti-drift delta verification ONLY against locked Round-1 open issues
    open_ids = list(state.get('open_issue_ids', []))
    open_set = set(open_ids)
    verdicts = review_output.get('verdicts') or []
    resolved_now = []
    still_open = set(open_ids)

    for entry in verdicts:
        if not isinstance(entry, dict):
            continue
        issue_id = str(entry.get('id') or '').strip()
        if issue_id not in open_set:
            if issue_id:
                state['ignored_new_issues'].append(dict(round=next_round, id=issue_id, reason='anti_drift_locked'))
            continue
        verdict = str(entry.get('status') or '').strip().lower()
        if verdict in ('resolved', 'fixed', 'closed'):
            still_open.discard(issue_id)
            resolved_now.append(issue_id)

    # Explicitly drop any unrequested new issues in Round 2+
    for extra in review_output.get('issues') or []:
        if isinstance(extra, dict):
            extra_id = str(extra.get('id') or extra.get('description') or 'new_issue')[:60]
            state['ignored_new_issues'].append(dict(round=next_round, id=extra_id, reason='anti_drift_new_issue_dropped'))

    state['round'] = next_round
    state['resolved_issue_ids'] = list(dict.fromkeys([*state.get('resolved_issue_ids', []), *resolved_now]))
    state['open_issue_ids'] = [item_id for item_id in open_ids if item_id in still_open]
    state['history'].append(dict(
        round=next_round,
        resolved=resolved_now,
        remaining=list(state['open_issue_ids']),
    ))

    if not state['open_issue_ids']:
        state['status'] = 'frozen'
        state['frozen_at_round'] = next_round
        state['forced_freeze'] = False
    elif next_round >= int(state.get('max_rounds', MAX_ROUNDS)):
        checklist_by_id = {item['id']: item for item in state.get('locked_checklist', [])}
        state['status'] = 'frozen'
        state['frozen_at_round'] = next_round
        state['forced_freeze'] = True
        state['residual_notes'] = [
            checklist_by_id[item_id]
            for item_id in state['open_issue_ids']
            if item_id in checklist_by_id
        ]
    return state


def build_review_prompt(state: dict, design_text: str, source_excerpt: str = '') -> str:
    """Build a strict Round-1 or anti-drift Round-2/3 review prompt."""
    next_round = int(state.get('round', 0)) + 1
    if next_round == 1:
        return (
            '你是量化策略设计文档第 1 轮审稿人。只指出影响策略正确性、可复现性或未来函数风险的硬伤，'
            '不要对风格或细节吹毛求疵。输出严格 JSON：'
            '{"issues": [{"id": "D1", "severity": "P0|P1", "category": "...", "description": "...", "evidence": "..."}]}。'
            '如无硬伤，返回 {"issues": []}。\n\n'
            f'【Gemini 设计方案】\n{design_text}\n\n'
            + (f'【带页码研报摘要】\n{source_excerpt}\n' if source_excerpt else '')
        )

    open_set = set(state.get('open_issue_ids', []))
    open_items = [item for item in state.get('locked_checklist', []) if item['id'] in open_set]
    return (
        f'你是第 {next_round} 轮增量复核人（最多 {state.get("max_rounds", MAX_ROUNDS)} 轮）。'
        '严禁从头重新审稿，严禁新增任何新问题！'
        '只核验下方待修复清单中的每一项是否已在修改后的设计稿中修复，输出严格 JSON：'
        '{"verdicts": [{"id": "D1", "status": "resolved|unresolved", "note": "..."}]}。\n\n'
        f'【待复核旧清单】\n{json.dumps(open_items, ensure_ascii=False, indent=2)}\n\n'
        f'【修改后的 Gemini 设计方案】\n{design_text}\n'
    )

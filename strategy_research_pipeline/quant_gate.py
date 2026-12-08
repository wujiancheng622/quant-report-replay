"""Deterministic routing for the v4.1 quantitative review contract."""

from hashlib import sha256
import json
from pathlib import Path

from execution_profiles import validate_guard


NON_WAIVABLE_RULES = frozenset({
    'DATA-LOOKAHEAD', 'PAPER-FORMULA-CONFLICT', 'OUTSIDE-DAILY-SCOPE',
    'LEDGER-MISMATCH', 'HISTORY-UNDER-6Y',
})
QUANT_HARD_RULES = NON_WAIVABLE_RULES | {
    'CORE-RULE-MISSING', 'VERIFIED-DATA-TRIGGER', 'UNGROUNDED-AUCTION-GATE',
}
STRONG_EVIDENCE = {'verified_trigger', 'core_unexecutable'}
WAIVERS_PATH = Path(__file__).with_name('pipeline_waivers.json')


class WaiverError(ValueError):
    """The local waiver policy is invalid and must be repaired before approval."""


def load_waivers(path=None):
    try:
        entries = json.loads(Path(path or WAIVERS_PATH).read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise WaiverError(f'量化豁免清单无法读取：{exc}') from exc
    if not isinstance(entries, list):
        raise WaiverError('量化豁免清单必须为数组')
    normalized = []
    keys = set()
    for entry in entries:
        if (not isinstance(entry, dict) or set(entry) != {'rule_id', 'scope', 'reason'}
                or any(not isinstance(value, str) or not value.strip() for value in entry.values())):
            raise WaiverError('量化豁免须提供规则号、作用域和理由')
        rule_id = entry['rule_id'].strip().upper()
        scope = entry['scope'].strip().casefold()
        if rule_id in NON_WAIVABLE_RULES:
            raise WaiverError(f'不可豁免量化红线：{rule_id}')
        key = rule_id, scope
        if key in keys:
            raise WaiverError(f'重复的量化豁免：{rule_id} / {scope}')
        keys.add(key)
        normalized.append(dict(rule_id=rule_id, scope=scope, reason=entry['reason'].strip()))
    normalized.sort(key=lambda entry: (entry['rule_id'], entry['scope']))
    canonical = json.dumps(normalized, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return normalized, sha256(canonical.encode('utf-8')).hexdigest()


def redline(issue):
    if issue['evidence_status'] == 'verified_not_triggered':
        return False
    return issue['rule_id'].upper() in NON_WAIVABLE_RULES or issue['evidence_status'] == 'paper_conflict'


def evaluate_design_gate(findings, *, waivers=(), execution_profile_id=''):
    verdict = {key: [] for key in ('blockers', 'waived', 'runtime_guards', 'filtered_noise',
                                   'needs_arbitration', 'advisories', 'consistency_violations')}
    for issue in findings:
        rule = issue['rule_id'].upper()
        status = issue['evidence_status']
        synthetic = issue['uses_synthetic_only']
        guard = issue['guard_id']
        if guard is not None or any(v is not None for v in issue['guard_params'].values()):
            validate_guard(guard, issue['guard_params'])
        if status in STRONG_EVIDENCE and synthetic:
            verdict['consistency_violations'].append(issue['issue_id'])
        if status == 'verified_not_triggered':
            field = issue['field'].casefold()
            waiver = next((entry for entry in waivers if entry['rule_id'] == rule and (
                field == entry['scope'] or field.startswith(entry['scope'] + '.')
                or execution_profile_id.casefold() == entry['scope'])), None)
            if waiver:
                verdict['waived'].append(dict(issue, waiver=waiver))
            else:
                verdict['advisories'].append(dict(issue, basis='caveat', verification_action='caveat'))
            continue
        if redline(issue) or status in STRONG_EVIDENCE:
            verdict['blockers'].append(issue)
            continue
        field = issue['field'].casefold()
        waiver = next((entry for entry in waivers if entry['rule_id'] == rule and (
            field == entry['scope'] or field.startswith(entry['scope'] + '.')
            or execution_profile_id.casefold() == entry['scope'])), None)
        if waiver:
            verdict['waived'].append(dict(issue, waiver=waiver))
        elif synthetic and rule != 'CORE-RULE-MISSING':
            if guard is None:
                verdict['filtered_noise'].append(issue)
            else:
                verdict['runtime_guards'].append(dict(
                    guard_id=guard, guard_params=issue['guard_params'], issue_id=issue['issue_id'],
                    applicable_window=issue['applicable_window']))
                verdict['advisories'].append(dict(issue, basis='runtime_guard',
                                                 verification_action='runtime_guard_halt'))
        elif rule in QUANT_HARD_RULES:
            if status == 'unverified_trigger' and issue.get('verification_action') == 'caveat':
                verdict['advisories'].append(dict(issue, basis='caveat', verification_action='caveat'))
            else:
                verdict['blockers'].append(issue)
        elif not synthetic and status != 'verified_not_triggered':
            verdict['needs_arbitration'].append(issue)
        else:
            verdict['advisories'].append(dict(issue, basis='caveat', verification_action='caveat'))
    verdict['decision'] = decision_for(verdict)
    return verdict


def decision_for(verdict):
    if verdict['blockers']:
        return 'RETURN'
    if verdict['needs_arbitration']:
        return 'NEEDS_ARBITRATION'
    if any(verdict[key] for key in ('waived', 'runtime_guards', 'filtered_noise', 'advisories')):
        return 'APPROVE_WITH_CAVEATS'
    return 'APPROVE'

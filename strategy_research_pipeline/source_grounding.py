"""Conservative source check for an opening-auction execution dependency."""
from pathlib import Path
import re

from v1_handoff import digest, read_json, save_json


AUCTION = r'(?:0?9\s*[:：]\s*25|(?:开盘)?集合竞价|opening\s+auction)'
ACTION = r'(?:成交|撮合|调仓|买入|卖出|换仓|execut(?:e|ed|ion)|fill(?:ed|s)?|rebalanc\w*)'
DEFINITION = re.compile(r'因子|日内收益率|价格定义|definition|factor', re.I)
NEGATED = re.compile(r'未(?:要求|指定|使用)|不(?:要求|使用|承诺|推断)|无需|not\s+(?:required|used)|no\s+requirement', re.I)
IMPOSED = re.compile(rf'(?:必须|须|仅|只|统一|固定)(?:(?!或|无需|不要求)[^。；;\n]){{0,28}}{AUCTION}|'
                     rf'(?:按|以|采用|使用)\s*(?:经核证的?|当日的?|该日的?|真实的?|未复权的?)?\s*{AUCTION}'
                     rf'[^。；;\n]{{0,24}}{ACTION}',re.I)


def sentences(text):
    text = re.sub(r'[\r\n]+', ' ', text)
    return re.split(r'[。；;！？]|(?<=[.!?])\s+', text)


def auction_anchors(pages, *, legacy=False):
    anchors = []
    for name,text in pages:
        for clause in sentences(text):
            marker = re.search(AUCTION,clause,re.I)
            if marker is None:
                continue
            window = clause[max(0,marker.start()-65):marker.end()+65]
            if not legacy and not DEFINITION.search(window) and MISSING_HALT.search(window) and not NEGATED.search(window):
                anchors.append(dict(page=name, quote=window.strip()))
                continue
            if not legacy and COMPARISON.search(window) and not ungrounded_auction_rule(window):
                continue
            if (re.search(ACTION,window,re.I) and not DEFINITION.search(window)
                    and not NEGATED.search(window) and (IMPOSED.search(window)
                    or re.search(rf'{ACTION}[^。；]{{0,18}}(?:在|at\s+the\s+){AUCTION}',window,re.I))):
                anchors.append(dict(page=name, quote=window.strip()))
    return anchors[:8]


def execution_policy(job, trusted_root, *, legacy=None):
    if legacy is None:
        marker = job/'dual-design'/'design-contract-version.json'
        legacy = not marker.is_file() or read_json(marker).get('contract_version')!='v4.1'
    source = job/'source.pdf'
    source_sha = digest(source)
    bundle = job/'document'
    manifest = read_json(bundle/'manifest.json') if (bundle/'manifest.json').is_file() else {}
    pages = []
    if manifest.get('sha256') == source_sha:
        for item in manifest.get('pages',[]):
            name = f"pages/page-{item['page']:04d}.txt"
            path = bundle/name
            if path.is_file() and digest(path) == manifest.get('artifacts',{}).get(name):
                pages.append(path)
    anchors = auction_anchors(((p.name,p.read_text(encoding='utf-8-sig')) for p in pages), legacy=legacy)
    # An operator-approved study restriction belongs to the isolated root,
    # outside the writable candidate, and binds to the exact source PDF.
    config = Path(trusted_root)/'approved-execution-data.json' if trusted_root else None
    approvals = read_json(config) if config is not None and config.is_file() else {}
    approved = approvals.get(source_sha,{}).get('opening_auction_price')
    override = approved if isinstance(approved,str) and approved.strip() else None
    policy = dict(source_sha256=source_sha, page_text_count=len(pages), opening_auction_price=dict(
        blocking_allowed=bool(anchors or override), source_anchors=anchors, approved_override=override))
    save_json(job/'execution_data_policy.json',policy)
    return policy


def legacy_ungrounded_auction_rule(text):
    return any(IMPOSED.search(clause) and not NEGATED.search(clause) for clause in sentences(text))


AUCTION_REQUIRED_FLAGS = ('opening_auction_required', 'opening_auction_ticks_required',
                          'auction_ticks_required', 'auction_matching_required')
AUCTION_DATA = r'(?:逐笔|撮合|盘口|行情|价格|数据|tick\w*|match\w*|price|data)'
MISSING_HALT = re.compile(
    rf'{AUCTION}[^。；;]{{0,32}}{AUCTION_DATA}[^。；;]{{0,24}}'
    r'(?:缺失|缺少|不可用|missing|unavailable)[^。；;]{0,24}(?:中止|停止|禁止|阻断|拒绝|halt|abort)', re.I)
COMPARISON = re.compile(r'区分|比较|对比|价差|distinguish|compar\w*', re.I)


def ungrounded_auction_rule(rule):
    if isinstance(rule, dict):
        if any(rule.get(key) is True for key in AUCTION_REQUIRED_FLAGS):
            return True
        if (rule.get('required') is True and
                rule.get('field') in ('opening_auction_price', 'opening_auction_ticks', 'auction_matching')):
            return True
        return any(ungrounded_auction_rule(rule[key]) for key in
                   ('rule', 'execution', 'data_dependencies', 'opening_auction_required',
                    'opening_auction', 'opening_auction_ticks', 'auction_matching') if key in rule) or any(
                    isinstance(rule.get(key), dict) and rule[key].get('required') is True
                    for key in ('opening_auction', 'opening_auction_price',
                                'opening_auction_ticks', 'auction_matching'))
    if isinstance(rule, list):
        return any(map(ungrounded_auction_rule, rule))
    if not isinstance(rule, str):
        return False
    for clause in sentences(rule):
        # A comparison can share a sentence with the actual execution rule.
        for part in re.split(r'[，,]', clause):
            if not NEGATED.search(part) and (MISSING_HALT.search(part)
                    or not COMPARISON.search(part) and IMPOSED.search(part)):
                return True
        if MISSING_HALT.search(clause) and not NEGATED.search(clause):
            return True
    return False


def design_auction_requirement(design):
    execution = design.get('rule_contract', {}).get('execution', {})
    return {key: value for key, value in (
        ('rule_contract.execution', execution), ('execution', design.get('execution')),
        ('data_dependencies', design.get('data_dependencies')))
        if ungrounded_auction_rule(value)}

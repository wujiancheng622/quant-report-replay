"""Conservative preflight for historical broker forecasts and ratings."""

import re

from v1_handoff import read_json


PAGE = re.compile(r'^--- PDF 第 (\d+) 页 ---\s*$', re.M)
CONTENTS = re.compile(r'^\s*(\d+(?:\.\d+)*\.?)\s+([^\n.。]{2,100}?)'
                      r'\s*[.．…]{5,}\s*(\d+)\s*$', re.M)
FORECAST = re.compile(r'一致预期|卖方预测|券商.{0,8}预测|分析师.{0,12}(?:预期|预测|评级|目标价)|'
                      r'(?:评级|目标价).{0,8}(?:上调|下调|修订)|(?:净利润|EPS|FY[123]).{0,10}(?:预测|预期)|'
                      r'(?:点时|同财年|逐报告).{0,12}(?:预期|预测)|预期(?:ROE|净利润|变化|调整)', re.I)
DECISION = re.compile(r'选股|择时|持仓|权重|调仓|排序|分组|多头|买入|信号|组合|筛选')
INDEPENDENT = re.compile(r'(?:仅|只)(?:需|需要|用|使用|以|依据|靠).{0,22}'
                         r'(?:历史盈利|历史财|已披露财|日线|历史价格|历史收益)|'
                         r'市场反应独立信号|历史(?:已披露)?财务生成信号|'
                         r'需要可追溯的市场及个股周月回报')
LOCAL_INPUT = re.compile(r'财报|披露|季报|年报|收盘|日收益|周收益|月收益|动量|价格|波动|过去.{0,10}盈利')
ALL_STRATEGIES = re.compile(
    r'(?:本文|本报告|本研究).{0,16}(?:所有|全部|各个).{0,8}(?:策略|组合|方案)'
    r'.{0,12}(?:均|都).{0,8}(?:使用|依赖|采用|需要|基于|必须)')
UNRELATED = re.compile(r'(?:无需|不需|不依赖|不使用|不采用|仅作|仅用于|只用于|不参与|不纳入)')
STYLE_CONSTRAINT = re.compile(
    r'(?:所有|全部|各大类)(?:大类)?风格(?:因子)?[^。；]{0,12}中性(?:控制)?'
    r'(?:为|作为)?约束(?:条件)?[^。；]{0,45}(?:求解|确定|计算)[^。；]{0,18}(?:权重|配权)|'
    r'(?:风控|优化|配权)约束[^。；]{0,26}保持组合在所有大类风格因子[^。；]{0,14}中性')
STYLE_REFERENCE = re.compile(
    r'风格因子[^。；]{0,130}定义[^。；]{0,100}?(?:详见|参见|见)((?:附录|表)\d+)')
DEFINITION_HEADING = re.compile(r'((?:附录|表)\d+)[:：]?(?:大类)?风格因子定义(?:明细)?')
NEXT_DEFINITION = re.compile(r'附录\d+|表\d+[:：]')
FORECAST_FIELD = re.compile(r'一致预期(?:基本)?(?:每股收益|净利润|盈利|EPS)|'
                            r'(?:券商|卖方|分析师)(?:一致)?(?:预期|预测)(?:EPS|每股收益|净利润|盈利)', re.I)
PORTFOLIO_SECTION = re.compile(r'策略设计|(?:策略|组合)(?:构建|实现|回测)|'
                               r'(?:选股|轮动|择时|配置|投资)(?:策略|组合)|'
                               r'独立.{0,8}(?:分支|方案|组合|策略)')
POSSIBLE_ALTERNATIVE = re.compile(
    r'(?:另外|另有|另设|另一个|另一种|备选|独立)[^。；]{0,20}(?:策略|组合|分支|方案)|'
    r'替代(?:策略|组合|分支|方案)|'
    r'(?:只|仅)(?:基于|使用|依据|用)[^。；]{0,16}(?:日线|已披露财报|历史财务)')


def read_pages(path):
    sections = PAGE.split(path.read_text(encoding='utf-8-sig'))
    return {int(sections[index]): sections[index + 1]
            for index in range(1, len(sections), 2)}


def linked_style_definitions(pages):
    """Resolve named style definitions used by a binding portfolio constraint."""
    links = []
    for number, page in pages.items():
        for reference in STYLE_REFERENCE.finditer(page):
            label = reference[1]
            for appendix, body in pages.items():
                if appendix<=number:
                    continue
                heading = next((m for m in DEFINITION_HEADING.finditer(body) if m[1]==label),None)
                if heading is None:
                    continue
                definitions = []
                # The definition table may continue on the following pages.
                for page_no in range(appendix,appendix+3):
                    text = pages.get(page_no,'')
                    if page_no==appendix:
                        text = text[heading.end():]
                        # The appendix heading can repeat as the table caption.
                        text = re.sub(r'^表\d+[:：](?:大类)?风格因子定义(?:明细)?','',text)
                    following = NEXT_DEFINITION.search(text)
                    if following is not None:
                        text = text[:following.start()]
                    if any(not UNRELATED.search(sentence) and FORECAST_FIELD.search(sentence)
                           for sentence in re.split(r'[。；]',text)):
                        definitions.append(page_no)
                    if following is not None:
                        break
                if definitions:
                    links.append(dict(reference_page=number,definition_pages=definitions,reference=label))
                break
    return {number: [link for link in links if number < min(link['definition_pages'])]
            for number,page in pages.items() if any(
                STYLE_CONSTRAINT.search(sentence) and not UNRELATED.search(sentence)
                for sentence in re.split(r'[。；]',page))}


def only_portfolio_section(raw, pages, constraints):
    """Require one identifiable recipe and no visible competing portfolio."""
    if any(INDEPENDENT.search(text) or POSSIBLE_ALTERNATIVE.search(text) for text in pages.values()):
        return None
    entries = [(section.rstrip('.'), title.strip(),int(number)) for text in raw.values()
               if '目录' in text for section,title,number in CONTENTS.findall(text)]
    strategy = [(section,number) for section,title,number in entries if title=='策略设计']
    if len(strategy)!=1 or '.' not in strategy[0][0]:
        return None
    section, first = strategy[0]
    if section+'.策略设计' not in pages.get(first,''):
        return None
    parent = section.rsplit('.',1)[0]
    other = any(PORTFOLIO_SECTION.search(title) and section_id not in (section,parent)
                and not title.endswith('构建思路')
                for section_id,title,_ in entries)
    if other:
        return None
    following = min((number for section_id,_,number in entries if number>first
                     and section_id!=parent and not section_id.startswith(parent+'.')),
                    default=max(pages)+1)
    matches = [(page,links) for page,links in constraints.items() if first<=page<following and links]
    if len(matches)==1 and len(matches[0][1])==1:
        page,links = matches[0]
        return dict(action='forecast_required',source_page=page,portfolio_section=parent,**links[0])
    return None


def nearby_rule(text):
    for match in FORECAST.finditer(text):
        before = text[max(0, match.start()-18):match.start()]
        after = text[match.end():match.end()+24]
        if not UNRELATED.search(before+after[:12]) and DECISION.search(before+after):
            return True
    return False


def classify(job, branches=()):
    """Return source-backed routing. Unclear or incomplete evidence stays eligible."""
    try:
        raw = read_pages(job/'source.txt')
    except (OSError, UnicodeError, ValueError):
        return {'action': 'continue'}
    pages = {number: re.sub(r'\s+', '', body) for number,body in raw.items()}
    constraints = linked_style_definitions(pages)
    relevant = [branch for branch in branches
                if branch['role']=='strategy' and branch['disposition'] in ('selected','pending')]
    required = []
    alternatives = []
    for branch in relevant:
        reason = branch['reason']
        source_pages = [page for page in branch['source_pages'] if page in pages]
        if not source_pages or len(source_pages)!=len(branch['source_pages']):
            continue
        if (branch['disposition']=='pending' and INDEPENDENT.search(reason)
                and any(DECISION.search(pages[page]) and LOCAL_INPUT.search(pages[page])
                        for page in source_pages)):
            alternatives.append(branch['branch_id'])
        elif (FORECAST.search(branch['name']+reason)
              and any(nearby_rule(pages[page]) or any(
                  set(link['definition_pages']).issubset(source_pages)
                  for link in constraints.get(page,())) for page in source_pages)):
            required.append(branch['branch_id'])
    if alternatives:
        return dict(action='alternative', branch_ids=alternatives)
    if relevant and len(required)==len(relevant):
        return dict(action='forecast_required', branch_ids=required)
    if not branches and pages and all(len(page)>=60 and '本页没有可抽取文字' not in page
                                     and not INDEPENDENT.search(page) for page in pages.values()):
        for number,page in pages.items():
            for match in ALL_STRATEGIES.finditer(page):
                sentence = re.split(r'[。；]',page[match.end():],maxsplit=1)[0]
                if nearby_rule(sentence) and not UNRELATED.search(sentence):
                    return dict(action='forecast_required', source_page=number)
        linked = only_portfolio_section(raw,pages,constraints)
        if linked is not None:
            return linked
    return {'action': 'continue'}


def provider_due(path, now):
    if not path.is_file():
        return None
    try:
        due = read_json(path).get('report_rc')
        return due if type(due) in (int,float) and now < due < now+172800 else None
    except (OSError, ValueError, AttributeError):
        return None

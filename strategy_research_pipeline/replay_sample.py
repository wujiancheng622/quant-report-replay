"""Compare a bounded strategy sample against expectations fixed before replay."""

from collections import Counter, defaultdict
from datetime import date, datetime, timezone
import math
import re
from sys import float_info


FIELDS = ('signal', 'weights', 'execution')
POLICY = 'replay-sample-v1'
MAX_BYTES = 256_000


def text(value):
    return isinstance(value, str) and bool(value.strip())


def day(value):
    try:
        return isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def number(value):
    return type(value) in (int, float) and abs(value)<=float_info.max


def signal_value(value):
    return (number(value) or type(value) is bool or text(value)
            or isinstance(value, list) and all(text(item) for item in value)
            and len(set(value)) == len(value))


def trades(rows):
    if not isinstance(rows, list):
        raise ValueError('样本成交或委托必须是数组')
    grouped = defaultdict(Counter)
    for row in rows:
        if (not isinstance(row, dict) or not text(row.get('symbol'))
                or row.get('side') not in ('buy', 'sell') or not day(row.get('date'))):
            raise ValueError('样本交易缺标的、方向或交易日')
        slot = row.get('at')
        if slot not in ('open', 'close', 'vwap', 'session'):
            instant = datetime.fromisoformat(slot) if text(slot) else None
            if instant is None or instant.tzinfo is None or instant.date().isoformat() != row['date']:
                raise ValueError('样本成交时间须注明开盘、收盘、日均价、仅交易日或带时区的时间')
            slot = instant.astimezone(timezone.utc).isoformat()
        grouped[row['symbol'], row['side'], row['date']][slot] += 1
    return grouped


def validate_plan(plan):
    if not isinstance(plan, dict) or not isinstance(plan.get('cases'), list) or len(plan['cases']) > 5:
        raise ValueError('样本计划需要 cases 数组，最多五个小样本')
    gaps = plan.get('gaps', {})
    if not isinstance(gaps, dict) or any(key not in FIELDS or not text(value) for key,value in gaps.items()):
        raise ValueError('样本待核项的 gaps 须写明所缺证据')
    used = set()
    ids = set()
    for case in plan['cases']:
        if (not isinstance(case, dict) or not text(case.get('id'))
                or not re.fullmatch(r'[\w.-]{1,60}', case['id'])
                or case['id'] in ids or not day(case.get('signal_date'))):
            raise ValueError('样本缺唯一编号或有效信号日')
        ids.add(case['id'])
        source, expected = case.get('source'), case.get('expected')
        if (not isinstance(source, dict) or source.get('kind') not in ('paper_example','independent_calculation')
                or not text(source.get('basis'))):
            raise ValueError('样本预期须说明原文例子或独立计算的依据')
        files = source.get('files', [])
        if (not isinstance(files, list) or not all(text(value) for value in files)
                or source['kind'] == 'independent_calculation' and not files):
            raise ValueError('独立计算须引用实际读取的原始输入')
        page = source.get('page')
        if ('page' in source or source['kind'] == 'paper_example') and (type(page) is not int or page < 1):
            raise ValueError('原文例子须给出物理页码')
        if 'comparable' in source and (source['kind']!='paper_example' or type(source['comparable']) is not bool):
            raise ValueError('原文例子可注明是否确认与本次回放的输入及口径相同')
        if not isinstance(expected, dict) or not expected or set(expected) - set(FIELDS):
            raise ValueError('样本预期须含信号、权重或成交中的至少一项')
        used.update(expected)
        if 'signal' in expected:
            values = expected['signal']
            if (not isinstance(values, dict) or not values
                    or any(not text(key) or not signal_value(value) for key,value in values.items())):
                raise ValueError('信号预期须给出数值、状态或明确的入选标的')
        if 'weights' in expected:
            values = expected['weights']
            if not isinstance(values, dict) or any(not text(key) or not number(value) for key,value in values.items()):
                raise ValueError('权重预期须为标的及有限数值，使用小数权重')
        if 'execution' in expected:
            if case.get('execution_kind') not in ('fills', 'orders'):
                raise ValueError('成交时点样本须声明核对成交或委托')
            trades(expected['execution'])
        precision = case.get('paper_decimals', {})
        if (not isinstance(precision, dict) or precision and source['kind'] != 'paper_example'
                or any(field not in ('signal','weights') or field not in expected or type(d) is not int
                       or not 0 <= d <= 12 for field,d in precision.items())):
            raise ValueError('仅原文公布的舍入数字允许声明小数位')
    if set(gaps) != set(FIELDS) - used:
        raise ValueError('没有可核对样本的项目须逐项写明缺口')


def same_value(expected, actual, places):
    if number(expected):
        absolute = 1e-8 if places is None else 0.5 * 10**(-places) + 1e-12
        relative = 1e-9 if places is None else 0.0
        return number(actual) and math.isclose(expected, actual, rel_tol=relative, abs_tol=absolute)
    if isinstance(expected, list):
        return isinstance(actual, list) and signal_value(actual) and sorted(expected) == sorted(actual)
    return type(expected) == type(actual) and expected == actual


def execution_difference(expected, actual, signal_date):
    want, got = trades(expected), trades(actual)
    early = next((key for key in got if key[2] < signal_date), None)
    if early:
        return 'mismatch', f'{early[0]} 成交或下单日 {early[2]} 早于信号日 {signal_date}'
    if ({key: sum(slots.values()) for key,slots in want.items()}
            != {key: sum(slots.values()) for key,slots in got.items()}):
        return 'mismatch', '样本交易的标的、方向、日期或笔数对不上'
    coarse = False
    for key,wanted in want.items():
        missing, extra = wanted-got[key], got[key]-wanted
        exact_missing = sum(count for slot,count in missing.items() if slot != 'session')
        if exact_missing > extra['session']:
            return 'mismatch', f'{key[0]} {key[2]} {key[1]} 的成交或委托时点对不上'
        coarse |= bool(exact_missing)
    if coarse:
        return 'unverified', '实际输出只有交易日，预期要求开盘、收盘或更细的时点'
    return 'match', ''


def compare(plan, actual):
    """Return checked fields, specific mismatches and remaining evidence gaps."""
    validate_plan(plan)
    if not isinstance(actual, dict):
        raise ValueError('回放入口的样本输出须按编号组织')
    if set(actual) != {case['id'] for case in plan['cases']}:
        raise ValueError('回放入口的样本编号与已封存的样本计划不一致')
    results = []
    checked = set()
    comparisons = set()
    pending = dict(plan.get('gaps', {}))
    mismatch = False
    for case in plan['cases']:
        observed = actual[case['id']]
        if not isinstance(observed, dict) or not day(observed.get('signal_date')):
            raise ValueError(f'{case["id"]} 样本输出缺实际信号日')
        errors = {}
        matched = []
        source = case['source']
        comparison_only = source['kind']=='paper_example' and not source.get('comparable',False)
        if observed['signal_date'] != case['signal_date']:
            errors['signal_date'] = f'预期 {case["signal_date"]}，实际 {observed["signal_date"]}'
        for field,expected in case['expected'].items():
            if field not in observed:
                raise ValueError(f'{case["id"]} 回放入口未输出已约定的 {field} 样本')
            value = observed[field]
            if field == 'execution':
                status, detail = execution_difference(expected, value, observed['signal_date'])
                if status == 'mismatch':
                    errors[field] = dict(detail=detail, expected=expected, actual=value)
                elif status == 'unverified' and not comparison_only:
                    pending[field] = detail
                elif status == 'match':
                    matched.append(field)
                continue
            validator = number if field=='weights' else signal_value
            if not isinstance(value, dict) or any(not text(k) or not validator(v) for k,v in value.items()):
                raise ValueError(f'{case["id"]} 的样本 {field} 输出格式无效')
            places = case.get('paper_decimals', {}).get(field)
            if field == 'weights':
                differences = {key: [expected.get(key,0),value.get(key,0)] for key in sorted(expected.keys() | value.keys())
                               if not same_value(expected.get(key,0), value.get(key,0), places)}
            else:
                differences = {key: [target,value.get(key)] for key,target in expected.items()
                               if not same_value(target, value.get(key), places)}
            if differences:
                errors[field] = dict(count=len(differences), differences=dict(list(differences.items())[:12]))
            else:
                matched.append(field)
        if comparison_only:
            comparisons.update(case['expected'])
        else:
            checked.update(matched)
            mismatch |= bool(errors)
        results.append(dict(id=case['id'], signal_date=case['signal_date'], source=source,
                            comparison_only=comparison_only, checked=[] if comparison_only else matched,
                            differences=errors, actual={field:observed[field] for field in case['expected']}))
    for field in comparisons - checked:
        pending.setdefault(field,'原文例子的原始输入或执行口径尚不能与本次回放确认一致')
    return dict(status=('mismatch' if mismatch else 'unverified' if pending else 'verified'),
                checked=[field for field in FIELDS if field in checked], gaps=pending, cases=results)

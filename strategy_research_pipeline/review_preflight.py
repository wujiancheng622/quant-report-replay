"""Local, read-only market evidence and deterministic checks for plan review."""
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
import re
import shutil

import pandas as pd

from market_calendar import mainland_sessions
from tushare_probe import read_probe, request_spec, run_probe
from v1_handoff import digest, inside, read_json, save_json

FILE = 'review-preflight.json'
FOLDER = 'review-preflight'
SSE = 'https://www.sse.com.cn/lawandrules/sselawsrules2025/stocks/exchange/c/c_20260424_10816482.shtml'
SSE_HISTORICAL = 'https://www.sse.com.cn/lawandrules/sselawsrules2025/repeal/rules/c/c_20250612_10824490.shtml'
FUND_510300 = 'https://big5.sse.com.cn/site/cht/www.sse.com.cn/disclosure/fund/announcement/c/new/2026-08-13/510300_20260813_FPSL.pdf'
ETF = re.compile(r'(?<!\d)(?:5[1-8]\d{4}\.SH|15\d{4}\.SZ)(?!\w)',re.I)
FIELDS = {'fund_daily':'ts_code,trade_date,pre_close,open,high,low,close,vol',
          'fund_adj':'ts_code,trade_date,adj_factor'}


def limit_price(reference, rate, side):
    value, change = Decimal(str(reference)),Decimal(str(rate))
    if value<=0 or not 0<change<1 or side not in ('buy','sell'):
        raise ValueError('无效限价输入')
    tick = Decimal('.001')
    level = (value*(1+change if side=='buy' else 1-change)).quantize(tick,rounding=ROUND_HALF_UP)
    if abs(level-value)<tick:
        level = value+tick if side=='buy' else value-tick
    return str(max(tick,level))


def trades(side, price, official_limit, reference, rate):
    if side not in ('buy','sell'):
        raise ValueError('无效成交方向')
    if official_limit is None and reference is None:
        return False
    boundary = Decimal(str(official_limit if official_limit is not None else limit_price(reference,rate,side)))
    price = Decimal(str(price))
    return price<boundary if side=='buy' else price>boundary


def rule_examples():
    # Expected results are independently specified, not generated from replay.
    upper, lower = (limit_price('4.015','0.10',side) for side in ('buy','sell'))
    actual = [trades('buy','4.416',None,'4.015','0.10'),
              trades('buy','4.417',None,'4.015','0.10'),
              trades('buy','4.416','4.417',None,'0.10'),
              trades('sell','3.615','3.614',None,'0.10'),
              trades('sell','3.615',None,None,'0.10')]
    if (upper,lower,actual)!=('4.417','3.614',[True,False,True,True,False]):
        raise ValueError('交易所限价定点小样本自检失败')
    return dict(pre_close='4.015',rate='0.10',up=upper,down=lower,
                affordable_example='价格4.416、官方上限4.417、买入边界成立；等于4.417则挡买',
                missing_example='本方向限价存在时无须另一个方向或前收；本方向和前收均缺则不成交',
                status='checked')


def frame_from(job, receipt, api, symbol):
    frame = pd.read_parquet(inside(job,receipt['data']))
    cols = FIELDS[api].split(',')
    day = frame['trade_date'].astype(str)
    values = frame[cols[2:]].apply(pd.to_numeric,errors='raise')
    if (not frame.ts_code.eq(symbol).all() or not day.str.fullmatch(r'[0-9]{8}').all()
            or not day.is_unique or values.isna().any().any() or not (values.abs()<float('inf')).all().all()):
        raise ValueError('价格或日期行无效')
    # Zero volume is permitted as a non-trading observation.
    if 'vol' in values and (values.pop('vol')<0).any():
        raise ValueError('成交量无效')
    if not (values>0).all().all():
        raise ValueError('价格或因子非正')
    return frame.assign(trade_date=day).set_index('trade_date').sort_index()


def windows(first, end):
    while first<=end:
        last = min(end,date(first.year+3,12,31))
        yield first,last
        first = last+timedelta(days=1)


def coverage(job, symbol, calendar, end, *, first=date(2010,1,1)):
    references, frames = {}, {}
    for api,fields in FIELDS.items():
        pieces = []
        for begin,last in windows(first,end):
            params = dict(ts_code=symbol,start_date=begin.strftime('%Y%m%d'),end_date=last.strftime('%Y%m%d'))
            request = request_spec(api,params,fields)
            rel = f'{FOLDER}/{symbol}-{api}-{begin.year}.json'
            receipt = read_probe(job,rel,request) if (job/rel).is_file() else run_probe(job,rel,request)
            references[rel] = digest(job/rel)
            if receipt['status'] not in ('ok','empty'):
                return dict(status='unverified',reason=f'Tushare {api}: {receipt["status"]}'), references
            references[receipt['data']] = receipt['sha256']
            if receipt['status']=='ok':
                piece = frame_from(job,receipt,api,symbol)
                if not piece.index.to_series().between(params['start_date'],params['end_date']).all():
                    raise ValueError('分页行情日期超出请求范围')
                pieces.append(piece)
        if not pieces:
            return dict(status='unverified',reason=f'Tushare {api} 在所请求区间没有记录'),references
        frames[api] = pd.concat(pieces,verify_integrity=True).sort_index()
    common = frames['fund_daily'].join(frames['fund_adj'][['adj_factor']],how='inner')
    if common.empty:
        return dict(status='unverified',reason='行情与因子无共同日期'),references
    days = mainland_sessions(calendar,pd.Timestamp(common.index[0]),
                             min(pd.Timestamp(end),pd.Timestamp(common.index[-1]))).strftime('%Y%m%d')
    available = set(common.index)
    first = next((index+1 for index in range(len(days)-1,-1,-1) if days[index] not in available),0)
    accepted = days[first:]
    if accepted.empty:
        return dict(status='unverified',reason='请求截止日无共同行情'),references
    window = common.loc[accepted].copy()
    observed = window.index[pd.to_numeric(window.vol).gt(0)]
    return dict(status='verified',daily_dates=len(accepted),observations=len(observed),
                first=str(pd.Timestamp(accepted[0]).date()),last=str(pd.Timestamp(accepted[-1]).date()),
                observation_dates=[str(pd.Timestamp(dt).date()) for dt in observed[:300]],
                fields=['open','high','low','close','pre_close','vol','adj_factor'],
                raw_files=list(references)),references


def prepare(job, calendar, today):
    """Pin evidence once, before the first new design; nothing is silently filled."""
    target = job/'dual-design'/FILE
    source = digest(job/'source.pdf')
    if target.is_file():
        record = read_json(target)
        if record.get('source_sha256')!=source or any(digest(inside(job,p))!=h for p,h in record['files'].items()):
            raise ValueError('首审核证的原件或数据指纹改变')
        return record
    symbols = list(dict.fromkeys(code.upper() for code in ETF.findall(
                   (job/'source.txt').read_text(encoding='utf-8-sig'))))[:5]
    pinned = job/FOLDER/'calendar.json'
    pinned.parent.mkdir(parents=True,exist_ok=True)
    if not pinned.exists():
        shutil.copyfile(calendar,pinned)
    files = {f'{FOLDER}/calendar.json':digest(pinned)}
    # A report may arrive before today's close. Only complete sessions are eligible.
    end = min(today-timedelta(days=1),date.fromisoformat(read_json(pinned)['end']))
    results = {}
    for symbol in symbols:
        try:
            results[symbol],refs = coverage(job,symbol,pinned,end)
            files.update(refs)
        except (ValueError,OSError,RuntimeError,KeyError) as exc:
            results[symbol] = dict(status='unverified',reason=str(exc)[:180])
    record = dict(source_sha256=source,files=files,market=results,
       sources=[SSE_HISTORICAL,SSE,FUND_510300],examples=rule_examples(),
       scope='仅探测原文明确的境内ETF代码的日线、复权及沪深开市日覆盖；不证明其他字段或可成交性，不新增标的。')
    target.parent.mkdir(parents=True,exist_ok=True)
    save_json(target,record,durable=True)
    return record


DESIGN_GUIDANCE = '''
以下为本机程序验证过的证据，不是新的研报策略。仅研究用户指定的原文分支。
对明确披露的标的、信号和窗口保持原义；若主策略依赖分钟或卖空，仅在原文存在可独立复现的日线子策略时做明确标记的本地重构。
行情覆盖只有 market 中 verified 的字段和区间可宣称已证。首次交易前的有效历史须留出预热；实际计划起止日尽量一次确定，不用原文的更早日期填补共同历史。若原文的研究区间和可交易的本地重构区间不同，显式披露。
适用的沪市普通股票 ETF 以未复权成交价格和当日前收盘参考价算限价，除息日用当日参考价。方向限价缺失单独回退，按十进制定点 ROUND_HALF_UP 到 0.001 元，参考价也缺才拒本方向。510300 的买入 100 份整数倍，合法零股一次卖出；余款留现金。其他基金的涨跌幅比例须查产品规则，不一概设 10%。执行使用真实未复权价格和份额，账务不得用复权价做实际股数。企业行为以独立权益和现金账核验。
收盘后可见的数据只生成之后的订单，不得判断同日或次日开盘前尚未可知的量、收盘或全天状态。龙头、风格、范围、信号不为追求结果改动。原文未规定且不改变因子含义的执行默认采用下一开市日可核验价格，明确开盘或收盘；缺有效行情不成交，待执行旧目标用最新已知目标覆盖。
将已确定的规则同步到正文、字段与最小验算。程序已验的取整与方向缺值样例可复用；另给策略特有的独立最小样本。不要提出不同结算选项留给实现自主选，也不要为了补齐样例伪造数据。
'''

REVIEW_GUIDANCE = '''
仅审核能改变本轮信号、持仓、交易、账本结果或信息时点的未定问题。阻断项必须提供 inputs、outcome_a、outcome_b，列出同一可达输入和两个不同结果；若确证策略依赖未来数据或超出日线，给定具体日期/字段、当前结果与不可成立的原因。影响类型 effect 填 strategy、execution 或 timing。能被证据确定、可交实现阶段机械核验、纯格式或本轮数据根本没有触发的假设边界列 implementation_check 或 caveat，effect=none。已证明的公共规则和边界样例不重复打回，除非正文实际与它冲突。首轮尽量一次列清当前可知硬伤。
'''

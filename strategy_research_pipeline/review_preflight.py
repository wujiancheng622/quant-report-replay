"""Local, read-only market evidence and deterministic checks for plan review."""
from bisect import bisect_right
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import urlencode
from urllib.request import urlopen
from uuid import uuid4

import pandas as pd

from market_calendar import mainland_sessions
from tushare_probe import empty_coverage, read_probe, request_spec, run_probe
from v1_handoff import digest, history_problem, inside, read_json, save_json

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


def coverage(job, symbol, calendar, end, *, first=date(2010,1,1), complete=False):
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
                observation_dates=[str(pd.Timestamp(dt).date()) for dt in (observed if complete else observed[:300])],
                fields=['open','high','low','close','pre_close','vol','adj_factor'],
                raw_files=list(references)),references


def prepare(job, calendar, today, *, universal=False):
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
    if universal and not pinned.is_file() and not calendar.is_file():
        record = dict(source_sha256=source,files={},market={
            symbol:dict(status='unverified',reason='缺独立交易日历') for symbol in symbols},
            sources=[SSE_HISTORICAL,SSE,FUND_510300],examples=rule_examples(),
            scope='冻结交易日历待补，市场字段覆盖待核。',
            calendar=None,last_complete_session=None,completed_through=(today-timedelta(days=1)).isoformat())
        if not symbols:
            record['market_capabilities'] = {field:unverified_capability() for field in MARKET_FIELDS}
        target.parent.mkdir(parents=True,exist_ok=True)
        save_json(target,record,durable=True)
        return record
    if not pinned.exists():
        shutil.copyfile(calendar,pinned)
    files = {f'{FOLDER}/calendar.json':digest(pinned)}
    # A report may arrive before today's close. Only complete sessions are eligible.
    end = min(today-timedelta(days=1),date.fromisoformat(read_json(pinned)['end']))
    results = {}
    for symbol in symbols:
        try:
            options = {'complete': True} if universal else {}
            results[symbol],refs = coverage(job,symbol,pinned,end,**options)
            files.update(refs)
        except (ValueError,OSError,RuntimeError,KeyError) as exc:
            results[symbol] = dict(status='unverified',reason=str(exc)[:180])
    record = dict(source_sha256=source,files=files,market=results,
       sources=[SSE_HISTORICAL,SSE,FUND_510300],examples=rule_examples(),
       scope='仅探测原文明确的境内ETF代码的日线、复权及沪深开市日覆盖；不证明其他字段或可成交性，不新增标的。')
    if universal:
        record['calendar'] = calendar_evidence(pinned)
        record['completed_through'] = (today-timedelta(days=1)).isoformat()
        record['last_complete_session'] = next((day for day in reversed(read_json(pinned)['sessions'])
                                                if day<=end.isoformat()),'')
        if not symbols:
            capabilities, references = market_capabilities(job, record['calendar'], end)
            record['market_capabilities'] = capabilities
            files.update(references)
    target.parent.mkdir(parents=True,exist_ok=True)
    save_json(target,record,durable=True)
    return record


MARKET_FIELDS = {
    'calendar': ('trade_date',),
    'a_share_universe': ('ts_code','list_date','delist_date'),
    'a_share_daily_ohlcv': ('open','high','low','close','vol'),
    'a_share_turnover': ('amount',),
    'a_share_suspension': ('suspend_type',),
    'a_share_price_limits': ('up_limit','down_limit'),
    'a_share_corporate_actions': ('record_date','ex_date','pay_date','cash_div','stk_div'),
}
ETF_FIELDS = ('etf_daily_ohlcv','etf_adjustment')
SUPPLEMENT = f'{FOLDER}/coverage-supplement.json'
PROVIDERS = ('QMT 8002','Tushare','FtShare')
TS_SAMPLES = {
    'a_share_universe': ('stock_basic',dict(ts_code='600000.SH')),
    'a_share_daily_ohlcv': ('daily',dict(ts_code='600000.SH')),
    'a_share_turnover': ('daily',dict(ts_code='600000.SH')),
    'a_share_suspension': ('suspend_d',dict(ts_code='600000.SH')),
    'a_share_price_limits': ('stk_limit',dict(ts_code='600000.SH')),
    'a_share_corporate_actions': ('dividend',dict(ts_code='600000.SH')),
}


def calendar_evidence(path):
    raw = read_json(path)
    days = mainland_sessions(path,pd.Timestamp(raw['start']),pd.Timestamp(raw['end']))
    if list(days.strftime('%Y-%m-%d')) != raw['sessions'] or days.empty:
        raise ValueError('冻结日历 sessions 无效或超出其声明范围')
    return dict(first=raw['sessions'][0],last=raw['sessions'][-1],sessions_count=len(days))


def sample_requests(field, day):
    api, params = TS_SAMPLES[field]
    if api not in ('stock_basic','dividend'):
        params = dict(params,trade_date=day)
    yield 'Tushare',request_spec(api,params,','.join(MARKET_FIELDS[field]))
    if field in ('a_share_daily_ohlcv','a_share_turnover','a_share_suspension','a_share_price_limits'):
        yield 'QMT 8002',request_spec('market_data',dict(stock_code='600000.SH',period='1d',
                                       start_time=day,end_time=day,dividend_type='none',
                                       download=False,fill_data=False),','.join(MARKET_FIELDS[field]))
    if field in ('a_share_daily_ohlcv','a_share_turnover'):
        yield 'FtShare',request_spec('daily',dict(kind='stock',symbol='600000.SH',start=day,end=day),
                                    ','.join(MARKET_FIELDS[field]))


def fetch_sample(provider, request):
    params = request['params']
    if provider=='Tushare':
        from tushare_probe import fetch_request
        frame = fetch_request(request)
        return list(frame), json.loads(frame.to_json(orient='records'))
    if provider=='QMT 8002':
        query = urlencode({key:str(value).lower() if type(value) is bool else value
                           for key,value in params.items()})
        with urlopen('http://127.0.0.1:8002/api/v1/market_data?'+query,timeout=8) as response:
            rows = json.load(response)['bars']
    else:
        from market_data_sources import FTSHARE
        result = subprocess.run(['pwsh.exe','-NoProfile','-NonInteractive','-File',str(FTSHARE),'daily',
                                 *[arg for key,value in params.items() for arg in ('--'+key,value)]],
                                check=True,capture_output=True,timeout=20,
                                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        rows = json.loads(result.stdout)['rows']
    if not isinstance(rows,list) or any(not isinstance(row,dict) for row in rows):
        raise ValueError('样本接口未返回记录数组')
    return sorted({column for row in rows for column in row}),rows


def request_identity(provider, request):
    return json.dumps([provider,request],sort_keys=True,ensure_ascii=False,separators=(',',':'))


def sample_receipt(job, provider, request, session, fetch):
    from tushare_probe import failure_status

    key = hashlib.sha256(request_identity(provider,request).encode()).hexdigest()
    folder = job/FOLDER/'samples'/session/key
    for path in sorted(folder.glob('*.json')):
        try:
            data = read_json(path)
            raw = inside(job,data['data'])
            if (request_identity(data['provider'],data['request'])==request_identity(provider,request)
                    and data['session']==session and digest(raw)==data['sha256']
                    and (data['status']=='ok' or data['status']=='empty'
                         and empty_coverage(data,request))):
                return path,data
        except (OSError,ValueError,KeyError,TypeError):
            continue
    folder.mkdir(parents=True,exist_ok=True)
    path = folder/f'{uuid4().hex}.json'
    result = dict(provider=provider,request=request,session=session)
    try:
        columns, rows, *proofs = fetch(provider,request)
        raw = path.with_suffix('.sample')
        save_json(raw,rows)
        result.update(status='ok' if rows else 'empty',columns=columns,
                      data=raw.relative_to(job).as_posix(),sha256=digest(raw))
        if not rows and proofs:
            result['coverage'] = proofs[0]
    except (OSError,ValueError,RuntimeError,KeyError,TypeError,subprocess.SubprocessError) as exc:
        result.update(status=failure_status(exc),columns=[],detail=type(exc).__name__)
    save_json(path,result)
    return path,result


def unverified_capability():
    return dict(source=None,status='unverified',coverage_start=None,coverage_end=None,
                columns=[],sample_receipt=None,sha256=None)


def market_capabilities(job, calendar, end, *, fetch=None):
    fetch = fetch or fetch_sample
    pinned = job/FOLDER/'calendar.json'
    days = [day for day in read_json(pinned)['sessions'] if day<=end.isoformat()]
    references = {}
    capabilities = {'calendar':dict(source=read_json(pinned)['source'],status='verified',
        coverage_start=calendar['first'],coverage_end=calendar['last'],columns=['trade_date'],
        sample_receipt=pinned.relative_to(job).as_posix(),sha256=digest(pinned),**calendar)}
    for field in TS_SAMPLES:
        attempts = []
        for provider,request in (sample_requests(field,days[-1].replace('-','')) if days else ()):
            path, data = sample_receipt(job,provider,request,days[-1],fetch)
            rel = path.relative_to(job).as_posix()
            references[rel] = digest(path)
            if 'data' in data:
                references[data['data']] = data['sha256']
            columns = list(data['columns'])
            aliases = {'vol':('volume',),'amount':('turnover',),
                       'up_limit':('upper_limit',),'down_limit':('lower_limit',)}
            canonical = set(columns) | {name for name,alternatives in aliases.items()
                                        if set(alternatives) & set(columns)}
            status = 'unverified'
            if data['status']=='ok' and set(MARKET_FIELDS[field])-canonical:
                status = 'field_absent'
            if data['status']=='empty' and empty_coverage(data,request):
                status = 'verified_empty'
            # A single-security sample never proves continuous all-market coverage.
            attempts.append(dict(source=provider,status=status,coverage_start=None,coverage_end=None,
                                 columns=columns,sample_status=data['status'],
                                 sample_receipt=rel,sha256=references[rel]))
        ordering = {('unverified','ok'):0,('verified_empty','empty'):1,('field_absent','ok'):2}
        best = (min(attempts,key=lambda item:ordering.get((item['status'],item['sample_status']),3)) if attempts
                else unverified_capability())
        capabilities[field] = dict(best,probes=attempts)
    return capabilities,references


def coverage_requirements(design, preflight):
    symbols = design['market_request']['symbols']
    etf_only = bool(symbols) and set(symbols) <= preflight['market'].keys()
    base = [('calendar','CN')]
    if etf_only:
        base.extend((field, code) for field in ETF_FIELDS for code in symbols)
    else:
        base.extend((field,'all_a_shares') for field in MARKET_FIELDS if field!='calendar')
    scope = ','.join(sorted(symbols)) if etf_only else 'all_a_shares'
    base.extend((field,scope) for field in design.get('required_fields',()) if field not in dict(base))
    return list(dict.fromkeys(base))


def read_supplement(job, initial_sha, design_token):
    """Read a separate receipt index tied to the original preflight and signed design.

    receipts maps candidate-relative provider receipt names to SHA-256 values.
    calendar may supply an independent frozen sessions file as {path, sha256}.
    """
    path = job/SUPPLEMENT
    if not path.is_file():
        return {}
    raw = read_json(inside(job,SUPPLEMENT))
    if raw['preflight_sha256']!=initial_sha or raw['design_token']!=design_token:
        raise ValueError('补证回执与首审核证或已验签设计不匹配')
    return raw


def replay_calendar(job, supplement, preflight):
    name = f'{FOLDER}/calendar.json'
    pinned = read_json(inside(job,name)) if name in preflight['files'] else None
    reference = supplement.get('calendar')
    if reference is None:
        return (pinned['sessions'] if pinned else []),{}
    path = inside(job,reference['path'])
    if digest(path)!=reference['sha256']:
        raise ValueError('补证交易日历指纹改变')
    calendar_evidence(path)
    updated = read_json(path)
    if pinned:
        first,last = max(pinned['start'],updated['start']),min(pinned['end'],updated['end'])
        overlap = lambda days: [day for day in days if first<=day<=last]
        if first>last or overlap(updated['sessions'])!=overlap(pinned['sessions']):
            raise ValueError('补证交易日历与首审日历的重叠交易日不一致')
        days = sorted(set(pinned['sessions']) | set(updated['sessions']))
    else:
        days = updated['sessions']
    return days,{reference['path']:reference['sha256']}


def supplement_days(job, raw, sessions, required):
    if not raw or not sessions:
        return {},{},{}
    evidence, observed = {},{}
    fingerprints = {}
    for name,fingerprint in raw.get('receipts',{}).items():
        receipt_path = inside(job,name)
        if receipt_path==(job/SUPPLEMENT).resolve() or digest(receipt_path)!=fingerprint:
            raise ValueError('补证来源回执的指纹改变')
        item = read_json(receipt_path)
        field = item['field']
        key = (field,item['scope'])
        if key not in required or field=='calendar':
            raise ValueError('补证字段或覆盖范围与批准设计不匹配')
        request = item['request']
        requested = request_spec(request['api'],request['params'],request['fields'])
        params = requested['params']
        symbol_filter = next((params[key] for key in ('ts_code','symbol','stock_code') if key in params),None)
        if symbol_filter and (item['scope']=='all_a_shares' or set(symbol_filter.split(','))!=set(item['scope'].split(','))):
            raise ValueError('定点取数不能证明超出请求证券的覆盖')
        columns = set(item['columns'])
        if item['provider'] not in PROVIDERS:
            raise ValueError('补证来源不在三源范围内')
        if item['status'] not in ('ok','empty'):
            continue
        expected_columns = dict(etf_daily_ohlcv=tuple(FIELDS['fund_daily'].split(',')),
                                etf_adjustment=tuple(FIELDS['fund_adj'].split(',')))
        if (not set(MARKET_FIELDS.get(field,expected_columns.get(field,(field,)))) <= columns
                or not set(requested['fields'].split(',')) <= columns
                or item['status']=='empty' and not empty_coverage(item,requested)):
            raise ValueError('补证缺成功覆盖凭证或所需字段')
        source = inside(job,item['data'])
        if source in (receipt_path,(job/SUPPLEMENT).resolve()) or digest(source)!=item['sha256']:
            raise ValueError('补证原始数据指纹改变')
        first = date.fromisoformat(item['coverage_start']).isoformat()
        last = date.fromisoformat(item['coverage_end']).isoformat()
        days = [day for day in sessions if first<=day<=last]
        if not days or item['sessions']!=days:
            raise ValueError('补证必须列出经核验的完整连续交易日')
        request_start = params.get('trade_date',params.get('start_date',params.get('start_time',params.get('start'))))
        request_end = params.get('trade_date',params.get('end_date',params.get('end_time',params.get('end'))))
        if (request_start and str(request_start).replace('-','')>first.replace('-','')
                or request_end and str(request_end).replace('-','')<last.replace('-','')):
            raise ValueError('补证区间超出源请求')
        if item['status']=='empty' and field not in ('a_share_corporate_actions','a_share_suspension'):
            raise ValueError('逐日必需数据不能以空回执确认覆盖')
        if item['status']=='empty' and (item['coverage']['start'].replace('-','')>first.replace('-','')
                                        or item['coverage']['end'].replace('-','')<last.replace('-','')):
            raise ValueError('空回执声明区间超出覆盖凭证')
        evidence.setdefault(key,set()).update(days)
        if field=='etf_daily_ohlcv':
            obs = item['observation_dates']
            if not isinstance(obs,list) or obs!=sorted(set(obs)) or not set(obs)<=set(days):
                raise ValueError('ETF 补证需列出覆盖期有效成交观测日')
            observed.setdefault(key,set()).update(obs)
        fingerprints.update({name:fingerprint,item['data']:item['sha256']})
    return evidence,observed,fingerprints


def formal_windows(job, preflight, design, design_token):
    raw = read_supplement(job,digest(job/'dual-design'/FILE),design_token)
    sessions,calendar_files = replay_calendar(job,raw,preflight)
    days = [day for day in sessions if day<=preflight['completed_through']]
    required = coverage_requirements(design,preflight)
    supplemental, observed, fingerprints = supplement_days(job,raw,sessions,required)
    common, observations = set(days), set(days)
    missing = []
    for field,scope in required:
        key = (field,scope)
        evidence = supplemental.get(key,set())
        if field=='calendar':
            evidence = set(days)
        if field in ETF_FIELDS:
            etf = preflight['market'][scope]
            if etf['status']=='verified':
                evidence = evidence.union(day for day in days if etf['first']<=day<=etf['last'])
            if field=='etf_daily_ohlcv':
                observations.intersection_update(set(etf.get('observation_dates',())) | observed.get(key,set()))
        if not evidence:
            missing.append(dict(field=field,scope=scope,status='unverified'))
        common.intersection_update(evidence)
    runs = []
    run = []
    for day in days:
        if day in common:
            run.append(day)
        elif run:
            runs.append(run)
            run = []
    if run:
        runs.append(run)
    warmup = design['market_request']['warmup_sessions']
    paper = design.get('paper_window')
    candidates = []
    for run in runs:
        observed = [day for day in run if day in observations]
        offset = (0 if warmup==0 else bisect_right(run,observed[warmup-1])
                  if warmup<=len(observed) else len(run))
        start = run[offset] if offset<len(run) else None
        reason = (history_problem(pd.Timestamp(start),pd.Timestamp(run[-1])) if start
                  else f'扣除 {warmup} 个预热观测后无正式交易日，可用观测 {len(observed)} 个')
        candidates.append((run,start,reason))
    window, formal, reason = None,None,'必需字段无共同连续覆盖'
    if candidates:
        run,start,reason = max(candidates,key=lambda item:(item[2] is None,len(item[0]),item[0][-1]))
        window = dict(start=run[0],end=run[-1])
        if reason is None:
            formal = dict(start=start,end=run[-1])
    return dict(paper_window=paper,common_data_coverage=window,formal_replay_window=formal,
                missing=missing,reason=reason,coverage_files={**calendar_files,**fingerprints},
                formal_sessions=[day for day in days if formal and formal['start']<=day<=formal['end']])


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

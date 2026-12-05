"""Resolve a required market-data field through the configured read-only sources."""
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen
from uuid import uuid4

import pandas as pd

import tushare_probe
import source_grounding
from v1_handoff import digest, read_json, save_json


ORDER = ('QMT', 'Tushare', 'FtShare')
TERMINAL = {'unsupported', 'empty', 'permission_denied'}
FTSHARE = Path('D:/CodexTasks/FtShare/Invoke-FtShare.ps1')
REQUEST = 'market_data_requirement.json'
RECEIPT = 'market_data_sources.json'


def inspect_requirement(job, requirement, adapters):
    need = set(requirement['symbols'])
    remaining = need.copy()
    reports = []
    attempt = job / 'market_source_checks' / uuid4().hex
    attempt.mkdir(parents=True)
    for name in ORDER:
        try:
            report = adapters[name](requirement, sorted(remaining), attempt)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            report = dict(status='pending', detail=type(exc).__name__)
        supplied = remaining.intersection(report.get('covered_symbols', []))
        remaining.difference_update(supplied)
        reports.append(dict(report, source=name, covered_symbols=sorted(supplied)))
        if not remaining:
            break
    status = 'covered' if not remaining else (
        'unavailable' if all(report['status'] in TERMINAL for report in reports) else 'pending')
    result = dict(status=status, request=requirement, sources=reports, missing_symbols=sorted(remaining),
                  checked_at=datetime.now(timezone.utc).isoformat())
    save_json(attempt/'summary.json',result)
    save_json(job/RECEIPT,result)
    return result


def check(job, runner, *, enforce_source=False):
    need = read_json(job/REQUEST)
    symbols = need['symbols']
    day = need['date']
    if (type(symbols) is not list or not 1 <= len(symbols) <= 10000
            or any(not isinstance(code,str) or not re.fullmatch(r'\d{6}\.(SH|SZ|BJ)',code) for code in symbols)
            or not re.fullmatch(r'[0-9]{8}',day)):
        raise ValueError('取数缺口须指定交易日和证券代码')
    datetime.strptime(day,'%Y%m%d')
    if (enforce_source and need['field']=='opening_auction_price' and not source_grounding.execution_policy(
            job,runner.PILOT_DATA)['opening_auction_price']['blocking_allowed']):
        result = dict(status='not_applicable', request=need, sources=[], missing_symbols=[],
                      detail='未核证原文要求竞价成交价，且无外部批准。')
        save_json(job/RECEIPT,result)
        return result
    if need['field'] != 'opening_auction_price':
        return inspect_requirement(job,need,{name: lambda *_: dict(status='pending', detail='该字段尚无自动核验适配')
                                             for name in ORDER})

    def qmt(_, remaining, attempt):
        samples = [next(code for code in remaining if code.endswith(market))
                   for market in sorted({code[-2:] for code in remaining})]
        found = []
        for code in samples:
            for period in ('tick','1m'):
                params = urlencode(dict(stock_code=code, period=period, start_time=day, end_time=day,
                                        download='false', fill_data='false', dividend_type='none'))
                try:
                    with urlopen(f'http://127.0.0.1:8002/api/v1/market_data?{params}',timeout=10) as response:
                        payload = json.load(response)
                except HTTPError as exc:
                    found.append(dict(symbol=code, period=period, http_status=exc.code))
                else:
                    found.append(dict(symbol=code, period=period, rows=len(payload['bars'])))
                    save_json(attempt/f'qmt-{code}-{period}.json',payload)
        return dict(status='pending', samples=found,
                    detail='历史行情探针。分钟条与普通开盘价不能单独证明当日 09:25 有竞价成交；未覆盖的证券保持待核。')

    def tushare(_, remaining, attempt):
        reports = []
        covered = set()
        for api in ('stk_auction_o','stk_auction'):
            request = tushare_probe.request_spec(api,{'trade_date':day},'ts_code,trade_date,open,vol,amount')
            receipt = (attempt/f'{api}.json').relative_to(job).as_posix()
            client = runner.wsl_path(Path('D:/src/new_policy_test/ah_premium_20261106/data_access.py'))
            command = runner.wsl_command(job,'/usr/bin/env',f'QUANT_TUSHARE_CLIENT={client}',runner.WSL_PYTHON,
                                         '-B',runner.wsl_path(runner.HERE/'tushare_probe.py'),
                                         '--api',api,'--params',json.dumps(request['params']),
                                         '--fields='+request['fields'],'--receipt',receipt)
            subprocess.run(command,check=True,capture_output=True,timeout=45,creationflags=subprocess.CREATE_NO_WINDOW)
            checked = tushare_probe.read_probe(job,receipt,request)
            reports.append(dict(api=api, status=checked['status'], receipt=receipt))
            if api == 'stk_auction_o' and checked['status'] == 'ok':
                data = pd.read_parquet(job/checked['data'])
                valid = (data['trade_date'].astype(str) == day) & (pd.to_numeric(data['open'],errors='coerce') > 0)
                covered.update(data.loc[valid,'ts_code'])
                if set(remaining) <= covered:
                    break
        statuses = {report['status'] for report in reports}
        status = ('covered' if set(remaining) <= covered else 'permission_denied' if statuses == {'permission_denied'}
                  else 'empty' if statuses == {'empty'} else 'pending')
        return dict(status=status, covered_symbols=sorted(covered), probes=reports)

    def ftshare(_, remaining, attempt):
        report = subprocess.run(['pwsh.exe','-NoProfile','-NonInteractive','-File',str(FTSHARE),
                                 'daily','--kind','stock','--symbol',remaining[0],'--start',day,'--end',day],
                                capture_output=True,check=True,timeout=35,creationflags=subprocess.CREATE_NO_WINDOW)
        payload = json.loads(report.stdout)
        saved = attempt/'ftshare-daily.json'
        save_json(saved,payload)
        return dict(status='unsupported', daily_rows=len(payload['rows']), receipt=saved.relative_to(job).as_posix(),
                    sha256=digest(saved), detail='当前 FtShare 取数入口只有日线、复权因子和交易日历。')

    return inspect_requirement(job,need,dict(QMT=qmt,Tushare=tushare,FtShare=ftshare))

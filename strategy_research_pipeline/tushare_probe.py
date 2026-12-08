"""Record and replay an exact read-only Tushare request."""

import argparse
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
import importlib.util
import json
import math
import os
from pathlib import Path
import re

from v1_handoff import TEMPORARY_DATA, digest, inside, read_json, save_json


CLIENT = Path(os.environ.get('QUANT_TUSHARE_CLIENT') or
              Path(__file__).resolve().parents[1] / 'ah_premium_20261106' / 'data_access.py')
CHINA_TIME = timezone(timedelta(hours=8))


def request_spec(api, params, fields):
    if isinstance(fields,list) and all(isinstance(name,str) for name in fields):
        fields = ','.join(fields)
    if (not isinstance(api,str) or not re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_]*',api)
            or not isinstance(params,dict)
            or not isinstance(fields,str)
            or not re.fullmatch(r'(?:[\w]+(?:\s*,\s*[\w]+)*)?',fields,re.ASCII)):
        raise ValueError('重放请求须有接口、明确的参数及请求字段')
    for key,value in params.items():
        if (not isinstance(key,str) or not re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_]*',key)
                or re.search(r'token|secret|password|api_key|credential',key,re.I)
                or type(value) not in (str,int,float,bool,type(None))
                or (isinstance(value,float) and not math.isfinite(value))):
            raise ValueError('取数参数须为非凭据的标量')
    return dict(api=api,params=params,fields=fields)


def retry_phase(request):
    identity = json.dumps(request,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()
    return 'data_retry_'+sha256(identity).hexdigest()[:24]


def pending_request(job, skip_reviewed=False):
    """Read recorded request fields only. Older non-replayable evidence stays readable."""
    try:
        coverage = read_json(inside(job,'history_coverage.json'))
        observations,evidence = coverage.get('observations'),coverage.get('files')
    except (OSError,ValueError,AttributeError):
        return None
    if not isinstance(observations,list) or not isinstance(evidence,list):
        return None
    for observation in observations:
        if (not isinstance(observation,dict) or observation.get('status') not in TEMPORARY_DATA
                or observation.get('file') not in evidence
                or not re.match(r'^Tushare\b',str(observation.get('source','')),re.I)):
            continue
        try:
            path = inside(job,observation['file'])
            receipt = read_json(path)
            if receipt.get('status') != observation['status']:
                continue
            if receipt.get('provider') == 'Tushare':
                raw = receipt['request']
                request = request_spec(raw['api'],raw['params'],raw['fields'])
            else:
                source = re.fullmatch(r'Tushare(?: Pro)?\s+(\w+)',receipt.get('source',''),re.I)
                if not source:
                    continue
                fields = receipt.get('fields',receipt.get('requested_columns'))
                request = request_spec(source[1],receipt['params'],fields)
        except (OSError,ValueError,TypeError,KeyError,AttributeError):
            continue
        if skip_reviewed and (job/f'{retry_phase(request)}_decision.json').is_file():
            continue
        return request,path.relative_to(job.resolve()).as_posix()
    return None


def failure_status(error):
    detail = str(error)
    status_code = getattr(error,'http_status',getattr(error,'code',None))
    if type(status_code) is not int:
        status_code = None
    if status_code == 429 or re.search(r'HTTP 429|限流|频率|频次|限频|每天最多|每小时最多|rate limit',detail,re.I):
        return 'rate_limited'
    if status_code in (401,403) or re.search(r'HTTP 40[13]|权限|没有接口|token.*(?:不正确|无效)',detail,re.I):
        return 'permission_denied'
    if re.search(r'timeout|timed out|超时',detail,re.I):
        return 'timeout'
    if (isinstance(error,OSError) or status_code is not None and status_code>=500
            or re.search(r'Connection|gaierror|RemoteDisconnected|URLError|SSLError',detail,re.I)):
        return 'network_error'
    return 'unavailable'


def retry_time(receipt, now, delay):
    if receipt['status'] == 'permission_denied':
        return None
    if receipt['status'] == 'rate_limited':
        header = receipt.get('retry_after')
        if isinstance(header,str):
            try:
                timestamp = now + int(header) if header.isdecimal() else parsedate_to_datetime(header).timestamp()
                return max(timestamp,now+1)
            except (ValueError,OverflowError,TypeError):
                pass
        detail = receipt.get('detail','')
        if re.search(r'每日|每天|每自然日|\d+\s*次\s*[/／]\s*(?:自然日|天|日)|\bdaily\b',detail,re.I):
            tomorrow = datetime.fromtimestamp(now,CHINA_TIME).date() + timedelta(days=1)
            return datetime.combine(tomorrow,datetime.min.time(),CHINA_TIME).timestamp() + 60
        if re.search(r'\d+\s*次\s*[/／]\s*小时|每小时|\bhourly\b',detail,re.I):
            return now + 3600
        if re.search(r'\d+\s*次\s*[/／]\s*分钟|每分钟|\bper minute\b',detail,re.I):
            return now + 60
    return now + delay


def fetch_request(request):
    spec = importlib.util.spec_from_file_location('pipeline_tushare_probe',CLIENT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.OfficialData().query(request['api'],request['params'],request['fields'],attempts=1)


def read_probe(job, relative, request):
    receipt = read_json(inside(job, relative))
    # A typed scalar such as true must not match an integer request parameter.
    if (not isinstance(receipt, dict) or receipt.get('provider') != 'Tushare'
            or json.dumps(receipt.get('request'), sort_keys=True) != json.dumps(request, sort_keys=True)
            or receipt.get('receipt') != relative):
        raise ValueError('取数回执与请求不一致')
    if receipt.get('status') in ('ok', 'empty') and digest(inside(job, receipt['data'])) != receipt['sha256']:
        raise ValueError('取数回执对应的数据指纹已变化')
    return receipt


def empty_coverage(receipt, request):
    proof = receipt.get('coverage')
    params = request['params']
    start = params.get('trade_date',params.get('start_date',params.get('start_time',params.get('start'))))
    end = params.get('trade_date',params.get('end_date',params.get('end_time',params.get('end'))))
    return (isinstance(proof,dict) and proof.get('verified') is True and bool(start and end)
            and proof.get('start')==start and proof.get('end')==end)


def run_probe(job, destination, request, reuse=False):
    receipt_path = (job/destination).resolve()
    if not receipt_path.is_relative_to(job.resolve()):
        raise ValueError('取数回执须保存在当前研究目录')
    receipt_path.parent.mkdir(parents=True,exist_ok=True)
    data_path = receipt_path.with_suffix('.parquet')
    relative = receipt_path.relative_to(job.resolve()).as_posix()
    if reuse and receipt_path.is_file():
        saved = read_probe(job, relative, request)
        nonempty = saved.get('status')=='ok' and type(saved.get('rows')) is int and saved['rows']>0
        proven_empty = (saved.get('status')=='empty' and type(saved.get('rows')) is int
                        and saved['rows']==0 and empty_coverage(saved,request))
        if not (nonempty or proven_empty):
            raise ValueError('只有成功非空或有覆盖凭证的空回执可复用；重查请使用新路径')
        return dict(saved, reused=True)
    if receipt_path.exists() or data_path.exists():
        raise ValueError('此取数回执位置已有记录，请选择新路径')
    result = dict(provider='Tushare',request=request,receipt=relative)
    try:
        frame = fetch_request(request)
    except (OSError,RuntimeError) as exc:
        result.update(status=failure_status(exc), detail=str(exc)[:240],
                      http_status=getattr(exc,'http_status',None),retry_after=getattr(exc,'retry_after',None))
    else:
        data_file = data_path.with_suffix('.parquet.part')
        frame.to_parquet(data_file,index=False)
        data_file.replace(data_path)
        result.update(status='ok' if len(frame) else 'empty', rows=len(frame),
                      columns=list(frame), data=data_path.relative_to(job.resolve()).as_posix(),
                      sha256=digest(data_path))
    result['at'] = datetime.now(timezone.utc).isoformat()
    save_json(receipt_path,result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--api',required=True)
    parser.add_argument('--params',required=True)
    parser.add_argument('--fields',required=True,help='未指定字段时显式传空字符串')
    parser.add_argument('--receipt',type=Path,required=True)
    parser.add_argument('--reuse',action='store_true',help='核验并复用此路径下与同一请求完全匹配的成功回执')
    parser.add_argument('--compact',action='store_true',help='只限制终端字段列表，落盘回执保留全部字段')
    args = parser.parse_args()
    try:
        request = request_spec(args.api,json.loads(args.params),args.fields)
        result = run_probe(Path.cwd(),args.receipt,request,reuse=args.reuse)
    except (OSError,ValueError,TypeError,KeyError,AttributeError) as exc:
        parser.exit(1,f'{exc}\n')
    output = {key:value for key,value in result.items() if key not in ('provider','request')}
    if args.compact and 'columns' in output:
        output['column_count'] = len(output['columns'])
        output['columns'] = output['columns'][:12]
    print(json.dumps(output,ensure_ascii=False))


if __name__ == '__main__':
    main()

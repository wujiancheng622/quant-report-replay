"""Project-scoped stdio MCP for the isolated pilot, without a production write path."""
import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import dual_pilot as pilot


TOOLS = {
    'lookup_candidate': ('查看试点已验证的候选档案',pilot.obj(candidate_id=pilot.STRING)),
    'request_review': ('派只读 Codex 核证任务',pilot.obj(candidate_id=pilot.STRING, question=pilot.STRING)),
    'request_sandbox_experiment': ('仅在用户明确要求实验时派发',pilot.obj(
        candidate_id=pilot.STRING, question=pilot.STRING, authorized={'type':'boolean'})),
    'get_task': ('按编号查询已有回执',pilot.obj(task_id=pilot.STRING)),
}
RESULT = pilot.obj(summary=pilot.STRING, evidence=pilot.STRING, missing=pilot.STRING)


def candidate(root, identity):
    if not re.fullmatch(r's-[0-9a-f]{16}', identity):
        raise ValueError('候选编号无效')
    for item in sorted(root.glob('*/candidate.json')):
        row = pilot.read_json(item)
        if row['candidate_id'] == identity and (item.parent/'facts.json').is_file():
            return item.parent, row
    raise ValueError('候选尚无已提交的双审核证档案')


def task_path(root, identity):
    if not re.fullmatch(r'[a-f0-9]{64}', identity):
        raise ValueError('任务编号无效')
    return root/'manual'/identity[:24]


def request(root, name, data, *, launch=True):
    if name not in TOOLS or not pilot.conforms(data, TOOLS[name][1]):
        raise ValueError('工具或参数不符合约定')
    if name == 'get_task':
        row = pilot.read_json(task_path(root,data['task_id'])/'task.json')
        if row['task_id'] != data['task_id']:
            raise ValueError('任务身份不符')
        return row
    base, row = candidate(root,data['candidate_id'])
    if name == 'lookup_candidate':
        return row
    sandbox = name == 'request_sandbox_experiment'
    if sandbox and data.get('authorized') is not True:
        raise ValueError('须明确授权隔离实验')
    question = data['question'].strip()
    if not 0 < len(question) <= 4000:
        raise ValueError('问题为空或超过试点长度')
    binding = row['binding']
    identity = pilot.token([name,row['candidate_id'],binding,question])
    work = task_path(root,identity)
    work.mkdir(parents=True,exist_ok=True)
    with pilot.lease(work/'create.lock'):
        path = work/'task.json'
        if path.is_file():
            return pilot.read_json(path)
        info = dict(task_id=identity, candidate_id=row['candidate_id'], question=question, binding=binding,
                    kind=name, label=base.name, state='queued', result_tier='SANDBOX' if sandbox else 'READ_ONLY')
        pilot.save_json(path,info)
        if sandbox:
            (work/'study_brief.md').write_text(f'# 隔离研究任务\n\n{question}\n',encoding='utf-8')
    if launch:
        with (work/'worker.log').open('ab') as log:
            subprocess.Popen([sys.executable,'-B','-X','utf8',str(Path(__file__).resolve()),'run',identity],
                             stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,
                             cwd=Path(__file__).resolve().parent,creationflags=subprocess.CREATE_NO_WINDOW)
    return info


def run_task(root, identity):
    work = task_path(root,identity)
    with pilot.lease(work/'run.lock'):
        path = work/'task.json'
        row = pilot.read_json(path)
        if row['task_id'] != identity or row['state']=='completed':
            return
        base, current = candidate(root,row['candidate_id'])
        if current['binding'] != row['binding']:
            raise ValueError('候选证据版本已经变更')
        sandbox = row['result_tier']=='SANDBOX'
        row['state'] = 'running'
        pilot.save_json(path,row)
        try:
            source = (base/'audit_packet.txt').read_text(encoding='utf-8')
            answer, proof = pilot.dispatch(work,'study','codex',
                                           ('写隔离实验脚本时仅可写 design/demo，并在该目录运行。全部结果仅供诊断。'
                                            if sandbox else '仅依据给定证据作只读核证。')
                                           + '\n问题：'+row['question']+'\n'+source,
                                           RESULT,row['binding'],effort='high',allow_write=sandbox,
                                           check_files=('design/demo/result.json',) if sandbox else ())
        except pilot.Pending as exc:
            row.update(state='pending',reason=str(exc))
        else:
            row.update(state='completed',result=answer,receipt=proof.relative_to(work).as_posix())
        pilot.save_json(path,row)


def work_next(root, wait_seconds):
    """Claim one published task from Windows independently of the chat client."""
    deadline = time.monotonic() + wait_seconds
    while True:
        for path in sorted((root/'manual').glob('*/task.json')):
            row = pilot.read_json(path)
            if row['state'] != 'queued':
                continue
            try:
                run_task(root,row['task_id'])
            except pilot.Pending:
                continue
            return row['task_id']
        if time.monotonic() >= deadline:
            return None
        time.sleep(min(1,max(0,deadline-time.monotonic())))


def serve(root):
    for line in sys.stdin:
        try:
            message = json.loads(line)
            method = message['method']
            if 'id' not in message:
                continue
            if method == 'initialize':
                result = dict(protocolVersion=message.get('params',{}).get('protocolVersion','2024-11-05'),
                              serverInfo=dict(name='quant-dual-pilot',version='1'),capabilities={'tools':{}})
            elif method == 'tools/list':
                result = {'tools':[dict(name=name, description=description, inputSchema=schema)
                                   for name,(description,schema) in TOOLS.items()]}
            elif method == 'tools/call':
                params = message['params']
                value = request(root,params['name'],params.get('arguments',{}))
                result = {'content':[dict(type='text',text=json.dumps(value,ensure_ascii=False))]}
            elif method == 'ping':
                result = {}
            else:
                print(json.dumps(dict(jsonrpc='2.0',id=message['id'],
                                      error=dict(code=-32601,message='Method not found'))),flush=True)
                continue
            output = dict(jsonrpc='2.0',id=message['id'],result=result)
        except (OSError,ValueError,KeyError,TypeError,pilot.Pending) as exc:
            output = dict(jsonrpc='2.0',id=message.get('id') if 'message' in locals() else None,
                          error=dict(code=-32602,message=str(exc)))
        print(json.dumps(output,ensure_ascii=False),flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('mode',choices=('mcp','run','worker'))
    parser.add_argument('task_id',nargs='?')
    parser.add_argument('--wait',type=int,default=120)
    args = parser.parse_args()
    root = pilot.pilot_path()
    if args.mode=='mcp':
        serve(root)
    elif args.mode=='worker':
        if not 0 <= args.wait <= 600:
            parser.error('--wait 必须介于 0 与 600 秒之间')
        task_id = work_next(root,args.wait)
        if task_id is None:
            parser.exit(2,'等候期间没有可领取任务\n')
        print(task_id)
    else:
        run_task(root,args.task_id)

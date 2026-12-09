"""Opt-in dual-model research trial. The production runner retains its existing path."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timezone
from email.message import EmailMessage
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import shutil
import subprocess
import sqlite3
import sys
from threading import Thread
import time
import uuid

import audit_coverage
import simulation_gate
import gemini_web
from copy import deepcopy
import model_routing
import source_grounding
import local_model_worker
from v1_handoff import RULE_FIELDS, atomic_text, digest, inside, ledger_rows, read_json, save_json


DEFAULT_ROUTES = model_routing.load(environ={})
CODEX = DEFAULT_ROUTES['legacy_dual']['model']
LEGACY_AUDIT_EFFORT = DEFAULT_ROUTES['legacy_dual']['effort']
NEON = 'gemini-4-neon-high'
HYDROGEN_MEDIUM = 'gemini-4-hydrogen-medium'
GEMINI_MODELS = {NEON, 'gemini-4-hydrogen-high', HYDROGEN_MEDIUM}
MODEL_DEFAULTS = dict(provider='local', gemini_model=NEON, gemini_effort=None,
                      codex_model=DEFAULT_ROUTES['research']['model'],
                      codex_review_effort=DEFAULT_ROUTES['research']['effort'],
                      codex_impl_effort=DEFAULT_ROUTES['coding']['effort'],
                      codex_audit_effort=DEFAULT_ROUTES['audit']['effort'],
                      allowed_gemini_models=sorted(GEMINI_MODELS),
                      allowed_codex_models=sorted({DEFAULT_ROUTES[stage]['model']
                                                   for stage in ('research', 'coding', 'audit')}))
FORMAL_MODEL_POLICY = None


def model_policy_defaults(overrides=None, *, check_path=Path):
    routes = model_routing.load(overrides, check_path=check_path)
    research, coding, audit = (routes[stage] for stage in ('research', 'coding', 'audit'))
    policy = dict(MODEL_DEFAULTS, codex_model=research['model'], codex_review_effort=research['effort'],
                  codex_impl_effort=coding['effort'], codex_audit_effort=audit['effort'],
                  allowed_codex_models=sorted({research['model'], coding['model'], audit['model']}))
    if coding['escalation_effort'] != research['effort']:
        policy['codex_escalation_effort'] = coding['escalation_effort']
    if coding['model'] != research['model']:
        policy['codex_impl_model'] = coding['model']
    if audit['model'] != research['model']:
        policy['codex_audit_model'] = audit['model']
    return policy


def validate_policy(values, *, formal=False, defaults=None):
    base = dict(MODEL_DEFAULTS if defaults is None else defaults)
    if 'codex_model' in values:
        base.pop('codex_impl_model', None)
        base.pop('codex_audit_model', None)
    policy = {**base, **values}
    if policy['provider'] not in ({'local'} if formal else {'local', 'web'}):
        raise Pending('Gemini 执行方式与配置入口不符，未派发')
    for who in ('gemini', 'codex'):
        allowed = policy[f'allowed_{who}_models']
        if (not isinstance(allowed, list) or any(not isinstance(model, str) or not model.strip()
                                                for model in allowed)
                or policy[f'{who}_model'] not in allowed):
            raise Pending(f'指定 {who} 模型不在允许列表，未派发')
    for role in ('impl', 'audit'):
        if policy.get(f'codex_{role}_model', policy['codex_model']) not in policy['allowed_codex_models']:
            raise Pending(f'指定 Codex {role} 模型不在允许列表，未派发')
    for role in ('review', 'impl', 'audit', 'escalation'):
        field = f'codex_{role}_effort'
        if field in policy and (not isinstance(policy[field], str) or policy[field] not in model_routing.EFFORTS):
            raise Pending(f'Codex {role} effort 无效，未派发')
    effort = policy['gemini_effort']
    if effort is not None and effort not in ('low', 'medium', 'high', 'xhigh', 'max'):
        raise Pending('Gemini effort 无效，未派发')
    return policy


def configured_policy():
    if FORMAL_MODEL_POLICY is not None:
        return FORMAL_MODEL_POLICY
    path = os.environ.get('QUANT_PILOT_MODEL_POLICY')
    values = read_json(Path(path)) if path else {}
    overrides = {field: os.environ[key] for field in MODEL_DEFAULTS if not field.startswith('allowed_')
                 if (key := f'QUANT_PILOT_{field.upper()}') in os.environ}
    if 'QUANT_PILOT_GEMINI_PROVIDER' in os.environ:
        overrides['provider'] = os.environ['QUANT_PILOT_GEMINI_PROVIDER']
    return validate_policy({**values, **overrides}, defaults=model_policy_defaults())


def gemini_model():
    policy = configured_policy()
    return gemini_web.MODEL if policy['provider'] == 'web' else policy['gemini_model']


def gemini_provider():
    return configured_policy()['provider']
AGY = os.environ.get('QUANT_AGY_WSL_PATH','/home/wjc/.local/quant-dual-cli/agy')
TRANSPORT = 'binary-wsl-v1'
PROFILE = {
    'id': 'dual-pilot-v1',
    'metrics': {
        'cagr_floor': ['net_cagr', '>=', 0.08], 'cagr_target': ['net_cagr', '>=', 0.12],
        'drawdown_budget': ['full_mdd', '<=', 0.20], 'drawdown_target': ['full_mdd', '<=', 0.12],
    },
}
SKILL_NAMES = ('quant-overfit-gate', 'quant-strategy-healthcheck')
BLOCKING_BASES = {
    'information_unavailable_at_trade': 'timing',
    'required_data_unavailable': 'data',
    'history_under_six_years': 'data',
    'rule_not_executable': 'ambiguity',
    'outside_daily_scope': 'scope',
}
ADVISORY_BASES = {'implementation_check', 'caveat'}
HEALTH_ITEMS = tuple(range(1, 17))
STRING = {'type': 'string'}
ROOT = Path(__file__).resolve().parent


class Pending(RuntimeError):
    """No accepted receipt for this stage yet."""


class Retryable(Pending):
    """A model or transport failure that can be retried without advancing the stage."""

    def __init__(self, phase, reason, *, retry_after=None):
        super().__init__(reason)
        self.phase = phase
        self.retry_after = retry_after


class RecoveryHold(Pending):
    """An existing phase must be repaired or observed without being dispatched again."""


class BrowserWait(RuntimeError):
    """Yield the worker until the existing browser dispatch can resume."""


def obj(**parts):
    return dict(type='object', properties=parts, required=list(parts), additionalProperties=False)


def array(items):
    return dict(type='array', items=items)


def token(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def read_expected(path, expected):
    if not path.is_file() or digest(path) != expected:
        raise Pending(f'指纹不符：{path.name}')
    return read_json(path)


def runner():
    if 'runner' not in sys.modules and Path(getattr(sys.modules['__main__'], '__file__', '')).name == 'runner.py':
        return sys.modules['__main__']
    import runner as implementation
    return implementation


def pilot_path():
    configured = os.environ.get('QUANT_DUAL_ROOT')
    if not configured:
        raise Pending('请显式提供独立的 QUANT_DUAL_ROOT')
    path = Path(configured).resolve()
    if (not (path / 'isolation.json').is_file()
            or read_json(path / 'isolation.json') != {'purpose': 'dual-model-test', 'checkout': str(ROOT)}):
        raise Pending('需要当前独立检出的试点标识')
    return path


@contextmanager
def lease(path):
    import msvcrt
    with path.open('a+b') as stream:
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise runner().CandidateBusy('相同派发正在提交') from exc
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def dispatch_job(parent):
    if parent.name == 'dual-audit':
        work = parent.parent
        return work.parent.parent if work.parent.name == 'audits' else work
    return parent.parent if parent.name == 'dual-design' else parent


def historical_run(job):
    surfaces = [job, job/'dual-design', job/'dual-audit', *job.glob('audits/*/dual-audit')]
    return any(job.glob('*_dispatch.json')) or any(
        any(surface.glob(pattern)) for surface in surfaces for pattern in
        ('.*-gemini-current.json', '*-*-*/receipt.json', '*-*-*/*/dispatch.json'))


def historical_policy(job):
    surfaces = [job, job/'dual-design', job/'dual-audit', *job.glob('audits/*/dual-audit')]
    web = any(any(surface.glob('*-gemini-*/*/cloud.json')) for surface in surfaces)
    models = set()
    for surface in surfaces:
        for path in surface.glob('*-gemini-*/*/dispatch.json'):
            model = read_json(path).get('model')
            if model in GEMINI_MODELS:
                models.add(model)
    return {**MODEL_DEFAULTS, 'protocol_version': 1, 'provider': 'web' if web else 'local',
            'gemini_model': next(iter(models)) if len(models) == 1 else NEON}


def run_model_policy(job, *, freeze=False, parent=None):
    path = job/'run-model-policy.json'

    def stored():
        try:
            policy = read_json(path)
            if type(policy.get('protocol_version')) is not int or policy['protocol_version'] != 2:
                raise ValueError('协议版本无效')
            if not MODEL_DEFAULTS.keys() <= policy.keys():
                raise ValueError('缺少冻结字段')
            return validate_policy(policy)
        except (OSError, ValueError, TypeError, AttributeError, Pending) as exc:
            raise RecoveryHold(f'冻结模型配置待核：{exc}') from exc

    if path.is_file():
        return stored()
    if historical_run(job):
        return historical_policy(job)
    if parent is not None and parent != job and historical_run(parent):
        return historical_policy(parent)
    if not freeze:
        raise RecoveryHold('缺少运行冻结模型配置及历史派发记录')
    policy = {**configured_policy(), 'protocol_version': 2}
    job.mkdir(parents=True, exist_ok=True)
    with lease(job/'.run-model-policy.lock'):
        if path.is_file():
            return stored()
        save_json(path, policy, durable=True)
    return policy


def skill_view(work, skills):
    """Pin the source files used by this attempt and make them discoverable in-role."""
    base = work / '.agents' / 'skills'
    if os.name == 'nt':
        # Keep Win32 path handling local to this copy. WSL still sees the normal work path.
        absolute = str(base.absolute())
        if not absolute.startswith('\\\\?\\'):
            base = Path('\\\\?\\UNC\\' + absolute[2:] if absolute.startswith('\\\\') else '\\\\?\\' + absolute)
    files = {}
    for name in skills:
        source = runner().SKILLS / name
        for path in sorted(source.rglob('*')):
            if not path.is_file() or path.suffix not in ('.md', '.py', '.json'):
                continue
            relative = path.relative_to(source)
            dest = base / name / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dest)
            files[str(Path(name) / relative)] = digest(dest)
        if not (base / name / 'SKILL.md').is_file():
            raise Pending(f'技能缺失：{name}')
    return files


def split_jsonl(raw):
    result = []
    for line in raw.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            result.append(value)
    return result


def check_cli_diagnostics(provider, phase, stream, stderr):
    failures = [stderr, *(json.dumps(event, ensure_ascii=False) for event in stream
                          if (event.get('event') or event.get('type')) in
                          ('error', 'failure', 'turn.failed', 'auth_error', 'warning')
                          or (event.get('event') == 'result' and isinstance(event.get('result'), dict)
                              and event['result'].get('status') != 'SUCCESS'))]
    diagnostic = '\n'.join(failures)
    if re.search(r'\b401\b|unauthorized|authentication (?:required|failed)|login (?:required|expired)|'
                 r'token[_ -]expired|expired (?:access )?token|soft.denied|requires approval|'
                 r'approval required|auto-denied', diagnostic, re.I):
        raise RecoveryHold(f'{provider}/{phase} 登录或工具权限待核')
    if re.search(r'\b429\b|resource.exhausted|quota|rate.limit|too many requests', diagnostic, re.I):
        delays = re.findall(r'retry[-_ ]?after["\s]*[:=]\s*"?([0-9]{1,12})(?:\.([0-9]+))?', diagnostic, re.I)
        retry_after = max([600, *(int(seconds) + bool(fraction.strip('0')) for seconds, fraction in delays)])
        raise Retryable(phase, f'{provider}/{phase} 服务限流', retry_after=retry_after)


def decode(provider, rc, stdout, stderr, required_files=(), *, expected_model=None, phase=None):
    phase = phase or provider
    stream = split_jsonl(stdout)
    check_cli_diagnostics(provider, phase, stream, stderr)
    if provider == 'gemini' and expected_model is not None:
        actual_models = [(entry.get('init') or {}).get('model') if isinstance(entry.get('init'), dict) else None
                         for entry in stream if entry.get('event') == 'init']
        if any(isinstance(model, str) and model.strip() and model != expected_model for model in actual_models):
            raise RecoveryHold('Antigravity CLI 回报的模型与指定模型不一致')
        if actual_models != [expected_model]:
            raise Retryable(phase, 'Gemini 缺唯一匹配指定模型的 init 事件')
    if rc or not all(path.is_file() for path in required_files):
        raise Retryable(phase, '进程失败或缺少约定产物')
    if provider == 'gemini':
        try:
            events = [entry['result'] for entry in stream if entry.get('event')=='result']
            if len(events) != 1:
                raise ValueError('缺唯一结果事件')
            response = events[0]
            payload = response['structured_output']
            session = response['conversation_id']
            if response['status'] != 'SUCCESS':
                raise ValueError('非成功终态')
            if isinstance(payload, str):
                payload = json.loads(payload)
        except (KeyError, TypeError, ValueError) as exc:
            raise Retryable(phase, 'Gemini 缺有效终态或结构化输出') from exc
    else:
        events = stream
        sessions = [e.get('thread_id') for e in events if e.get('type') == 'thread.started']
        finals = [e for e in events if e.get('type') == 'turn.completed']
        messages = [e['item'].get('text') for e in events if e.get('type') == 'item.completed'
                    and isinstance(e.get('item'), dict) and e['item'].get('type') == 'agent_message']
        if len(sessions) != 1 or len(finals) != 1 or not messages or any(
                e.get('type') in ('turn.failed', 'error') for e in events):
            raise Retryable(phase, 'Codex 缺有效会话、完成事件或答案')
        session = sessions[0]
        try:
            payload = json.loads(messages[-1])
        except (TypeError, ValueError) as exc:
            raise Retryable(phase, 'Codex 答案不是结构化 JSON') from exc
    if not isinstance(session, str) or not session or not isinstance(payload, dict):
        raise Retryable(phase, '输出缺会话身份或有效对象')
    return session, payload


def conforms(value, schema):
    kinds = schema.get('type')
    if isinstance(kinds, list):
        return any(conforms(value, {**schema, 'type': kind}) for kind in kinds)
    actual = {'object': type(value) is dict, 'array': type(value) is list, 'string': type(value) is str,
              'boolean': type(value) is bool, 'integer': type(value) is int,
              'number': type(value) in (float, int), 'null': value is None}
    if kinds and not actual.get(kinds, False):
        return False
    if 'enum' in schema and value not in schema['enum']:
        return False
    if kinds == 'array':
        return all(conforms(item, schema['items']) for item in value)
    if kinds == 'object':
        props = schema.get('properties', {})
        return (set(schema.get('required', ())) <= value.keys()
                and (schema.get('additionalProperties', True) or value.keys() <= props.keys())
                and all(conforms(item, props[key]) for key, item in value.items() if key in props))
    return True


def native_command(provider, effort, work, deadline, allow_write, *, model=None):
    r = runner()
    local = r.wsl_path(work)
    if provider == 'gemini':
        args = ['/usr/bin/env', 'DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus',
                 AGY, '--model', model or gemini_model(),
                 '--input-format', 'stream-json', '--output-format', 'stream-json',
                 '--json-schema', f'{local}/schema.json',
                 '--print-timeout', f'{deadline-10}s']
        args += ['--dangerously-skip-permissions'] if allow_write else ['--mode', 'plan']
        if effort is not None:
            args += ['--effort', effort]
    else:
        runtime = '/home/wjc/.codex/packages/standalone/current/bin'
        args = ['/bin/sh', '-c', 'PATH="$1:$PATH"; export PATH; shift; exec "$@"', 'local-codex',
                 runtime, r.WSL_CODEX, 'exec', '--ephemeral', '--ignore-user-config', '--skip-git-repo-check',
                 '--disable', 'apps', '--disable', 'memories',
                 '--disable', 'plugins', '-c', 'mcp_servers={}', '-c', 'web_search="disabled"',
                 '-m', model or CODEX, '-c', f'model_reasoning_effort="{effort}"',
                 '--output-schema', f'{local}/schema.json', '--json', '-C', local]
        if allow_write:
            args += ['--dangerously-bypass-approvals-and-sandbox']
        else:
            args += ['--sandbox', 'read-only', '-c', 'approval_policy="never"', '--disable', 'shell_tool']
        args += ['-']
    return r.wsl_command(work, *args)


@contextmanager
def local_worker(parent, phase, provider, deadline):
    """Keep the WSL lock owned while the controller checks completed attempts."""
    r = runner()
    command = r.wsl_command(parent, r.WSL_PYTHON, '-B', r.wsl_path(ROOT/'local_model_worker.py'),
                            r.wsl_path(parent), phase, provider, str(deadline))
    proc = None
    try:
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                encoding='utf-8', creationflags=subprocess.CREATE_NO_WINDOW)
        initial = Queue()
        Thread(target=lambda: initial.put(proc.stdout.readline()), daemon=True).start()
        state = json.loads(initial.get(timeout=30))
        if state['status'] == 'busy':
            raise r.CandidateBusy(f'{provider}/{phase} 原 WSL 阶段仍在执行', deadline=state['deadline'])
        if state['status'] == 'hold':
            raise RecoveryHold(state['reason'])
        if state['status'] != 'ready':
            raise ValueError('WSL 包装器未确认锁')

        def execute(attempt, command):
            request = dict(attempt=r.wsl_path(attempt), command=command[command.index('--exec')+1:])
            stdout, stderr = proc.communicate(json.dumps(request) + '\n', timeout=deadline+25)
            if proc.returncode:
                raise Retryable(phase, f'{provider}/{phase} WSL 包装器异常退出，退出码 {proc.returncode}')
            status = json.loads(stdout)
            if status['status'] == 'hold':
                raise RecoveryHold(status['reason'])
            if status['status'] == 'launch_error':
                raise Retryable(phase, f'{provider}/{phase} 启动失败：{status["reason"]}')
            if status['status'] != 'finished':
                raise ValueError('WSL 包装器缺终态')
            return status['exit_code']

        yield execute
    except (OSError, Empty, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        raise Retryable(phase, f'{provider}/{phase} WSL 传输失败：{exc}') from exc
    finally:
        if proc is not None:
            if proc.poll() is None:
                try:
                    proc.stdin.close()
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()


def cli_wire(provider, instruction):
    text = (json.dumps(dict(event='user', message=dict(content=instruction)),ensure_ascii=False)+'\n'
            if provider == 'gemini' else instruction)
    return text.encode('utf-8')


def r1_contract(provider, instruction, schema, binding):
    if provider == 'gemini':
        instruction = ('本回合不调用工具。规则正文和取材已完整投影在下文，任何文件或脚本名称只是证据标签。'
                       '缺依据请标 unverified 并写明缺因，仍须按合同输出 22 项。\n' + instruction)
    challenge = token(['evidence-tail', binding])[:20]
    schema = obj(**schema['properties'], evidence_tail=STRING)
    instruction = ('请在最终结果的 evidence_tail 字段抄写本文末尾的证据结束码。'
                   '若末尾不可见，标明证据不全，勿自行编造。\n' + instruction
                   + f'\n证据结束码：{challenge}\n')
    return instruction, schema, challenge


def verify_dispatch_receipt(path, phase, provider, binding, instruction, schema, *,
                            signature, protocol_version, policy, expected_model, expected_effort, staged=False):
    """Reconstruct the accepted answer from the actual input and terminal output."""
    try:
        record = read_json(path)
        recorded = record['request_sha256']
        if (not re.fullmatch(r'[0-9a-f]{64}',recorded) or recorded!=signature
                or path.parent.name != f'{phase}-{provider}-{signature[:20]}'
                or not re.fullmatch(r'[a-f0-9]{16}',record['attempt'])
                or record['provider']!=provider or record['binding']!=binding):
            raise ValueError('阶段回执身份不相符')
        answer_name = '.pending-answer.json' if staged else 'answer.json'
        answer = inside(path.parent, f"{record['attempt']}/{answer_name}")
        attempt = answer.parent
        dispatch_record = read_json(attempt/'dispatch.json')
        require_protocol(record, protocol_version)
        require_protocol(dispatch_record, protocol_version)
        if any(dispatch_record.get(key)!=record.get(key) for key in ('request_sha256','model','effort','binding','skills')):
            raise ValueError('派发记录与回执不一致')
        if record['model'] != expected_model or record['effort'] != expected_effort:
            raise ValueError('派发模型或 effort 与冻结请求不符')
        for relative, fingerprint in record.get('skills', {}).items():
            skill = inside(attempt/'.agents'/'skills', relative)
            if digest(skill) != fingerprint:
                raise ValueError('阶段技能指纹不一致')
        instruction_path, schema_path = attempt/'input.txt',attempt/'schema.json'
        if (instruction_path.read_bytes()!=instruction.encode('utf-8') or read_json(schema_path)!=schema
                or ('schema_sha256' in record and digest(schema_path)!=record['schema_sha256'])):
            raise ValueError('冻结请求正文或合约不一致')
        data = read_expected(answer, record['answer_sha256'])
        if not conforms(data,schema):
            raise ValueError('回执与冻结合约不一致')
        wire, raw, errors = ((attempt/name).read_bytes() for name in ('wire.bin','stdout.txt','stderr.txt'))
        if (sha256(wire).hexdigest()!=record['wire_sha256'] or sha256(raw).hexdigest()!=record['output_sha256']
                or ('stderr_sha256' in record and sha256(errors).hexdigest()!=record['stderr_sha256'])):
            raise ValueError('输入或原始终态指纹不一致')
        model = record['model']
        allowed = set(policy[f'allowed_{provider}_models'])
        if provider == 'gemini':
            allowed.add(gemini_web.MODEL)
        if model not in allowed:
            raise ValueError('阶段模型与职责不符')
        if model==gemini_web.MODEL:
            cloud_path = attempt/'cloud.json'
            cloud = read_json(cloud_path)
            proof = record['cloud']
            if 'cloud_sha256' in record and digest(cloud_path)!=record['cloud_sha256']:
                raise ValueError('网页输入与输出的文档清单发生变化')
            if (record['transport']!=gemini_web.TRANSPORT or cloud['phase']!=phase
                    or cloud['request_sha256']!=recorded or cloud['request_id']!='qrw-'+recorded[:24]
                    or cloud['request_id']!=proof['request_id'] or cloud['output_id']!=proof['document_id']
                    or sha256(wire).hexdigest()!=cloud['wire_sha256']
                    or wire!=gemini_web.input_wire(phase,schema,recorded,instruction)):
                raise ValueError('网页回执与隔离文档或冻结输入不相符')
            if 'input_snapshot' in cloud or proof.get('input_snapshot') is not None:
                if cloud.get('input_snapshot')!=proof.get('input_snapshot'):
                    raise ValueError('网页稿件与远端输入快照不符')
                gemini_web.verify_frozen_input(attempt,cloud)
            if cloud.get('task_url')==gemini_web.BROWSER_FRESH:
                gemini_web.check_browser_receipt(attempt,proof)
            else:
                if proof['task_url']!=cloud['task_url']:
                    raise ValueError('网页收件会话与派发不符')
                expected = (attempt/'gmail.json') if proof.get('gmail_id') else (attempt/'gmail-attempt.json')
                gmail = read_json(expected)
                if (gmail.get('request_sha256')!=recorded or
                        (proof.get('gmail_id') and gmail.get('id')!=proof['gmail_id'])):
                    raise ValueError('网页邮件的发送依据与派发不符')
            repair = proof.get('transport_repair')
            if repair:
                declared = read_json(attempt/'transport-repair.json')
                if (not {'kind','raw_sha256'} <= declared.keys()
                        or any(repair.get(key)!=value for key,value in declared.items())):
                    raise ValueError('网页稿件的受控转换依据不符')
            parsed, corrected = gemini_web.decode_document(raw,cloud,repair)
            if corrected is not None and (attempt/'transport-repaired-output.txt').read_bytes()!=corrected:
                raise ValueError('网页稿件的受控转换文件不符')
            session = cloud['lane']+'/'+cloud['request_id']
        else:
            if record['transport']!=TRANSPORT or wire!=cli_wire(provider,instruction):
                raise ValueError('本地阶段输入与冻结派发正文不符')
            session, parsed = decode(provider, 0, raw.decode('utf-8',errors='replace'),
                                     errors.decode('utf-8',errors='replace'),
                                     expected_model=expected_cli_model(provider, model, protocol_version),
                                     phase=phase)
        if parsed!=data or session!=record['session_id']:
            raise ValueError('不能从原始终态复核已接受答案')
        return data, session
    except (OSError, ValueError, KeyError, TypeError, AttributeError, gemini_web.WebPending, Pending) as exc:
        raise RecoveryHold(f'{provider}/{phase} 原始派发或回执待核：{exc}') from exc


def require_protocol(record, expected):
    if (expected == 1 and 'protocol_version' not in record
            or expected == 2 and type(record.get('protocol_version')) is int
            and record['protocol_version'] == 2):
        return
    raise ValueError('派发或回执的协议版本与冻结预期不符')


def expected_cli_model(provider, model, version):
    return model if provider == 'gemini' and (version == 2 or model == HYDROGEN_MEDIUM) else None


def stage_location(parent, phase, who):
    configured = os.environ.get('QUANT_DUAL_ROOT')
    if who!='gemini' or not configured:
        return None, None
    jobs = (Path(configured)/'runner'/'jobs').resolve()
    target = parent.resolve()
    if not target.is_relative_to(jobs):
        return None, None
    relative = target.relative_to(jobs)
    if not relative.parts or not re.fullmatch(r'[0-9a-f]{64}',relative.parts[0]) or not re.fullmatch(r'[a-z0-9_-]+',phase):
        raise RecoveryHold('Gemini 阶段缺少正式候选和运行身份')
    return parent/f'.{phase}-gemini-current.json', dict(run_path=relative.as_posix(),stage=phase,role=who)


def legacy_stage(parent, phase, fields, is_web, *, draining=False):
    """Migrate original stage evidence without changing the old request hash."""
    by_signature = {}
    for directory in parent.glob(f'{phase}-gemini-*'):
        receipt_path = directory/'receipt.json'
        accepted = receipt_path.is_file()
        for attempt in directory.iterdir():
            if not attempt.is_dir() or not re.fullmatch(r'[0-9a-f]{16}',attempt.name):
                continue
            cloud_path, dispatch_path = attempt/'cloud.json', attempt/'dispatch.json'
            if not cloud_path.is_file() and not dispatch_path.is_file():
                continue
            cloud = read_json(cloud_path) if cloud_path.is_file() else None
            dispatch_record = read_json(dispatch_path) if dispatch_path.is_file() else cloud
            signature = dispatch_record['request_sha256']
            if not re.fullmatch(r'[0-9a-f]{64}',signature) or directory.name!=f'{phase}-gemini-{signature[:20]}':
                raise RecoveryHold('旧 Gemini 阶段派发目录与请求指纹不符')
            old_web = cloud is not None or dispatch_record.get('model')==gemini_web.MODEL
            if cloud:
                if (attempt.name!=signature[:16] or cloud.get('phase')!=phase
                        or cloud.get('request_sha256')!=signature or cloud.get('request_id')!='qrw-'+signature[:24]):
                    raise RecoveryHold('旧网页阶段与已绑定请求不符')
                if cloud['task_url']==gemini_web.BROWSER_FRESH:
                    gemini_web.browser_pointer(attempt,cloud)
                route = (cloud['lane'],cloud['task_url'],*([cloud['lease_id']] if 'lease_id' in cloud else []))
            elif old_web and is_web and not draining:
                route = gemini_web.route(parent,phase)
            else:
                route = None
            matches = old_web==is_web and (not old_web or route is not None) and signature==token(
                [*fields,route] if old_web else fields)
            record = (signature,route,accepted,matches)
            if signature in by_signature and by_signature[signature]!=record:
                raise RecoveryHold('旧 Gemini 阶段记录的派发身份冲突')
            by_signature[signature] = record
    pending = [item for item in by_signature.values() if not item[2]]
    matched = [item for item in by_signature.values() if item[3]]
    if len(pending)>1 or (pending and not pending[0][3]) or (by_signature and len(matched)!=1):
        raise RecoveryHold('旧 Gemini 阶段存在未决请求或版本差异，保留原许可和会话待核')
    return matched[0][:2] if matched else (None,None)


def indexed_request(record, identity, fields, is_web):
    if record.get('identity')!=identity or record.get('fields_sha256')!=token(fields):
        raise RecoveryHold('当前 Gemini 阶段请求已经冻结，输入或执行方式变更，保留原请求待核')
    route = tuple(record['route']) if record['route'] is not None else None
    seed = [*fields,route] if is_web else fields
    expected = token(['phase-request-v1',identity,seed]) if record['version']==1 else token(seed)
    if (record['signature']!=expected or (route is not None)!=is_web or record['version'] not in (0, 1)):
        raise RecoveryHold('当前 Gemini 阶段索引与冻结派发身份不符')
    return expected,route


def stage_request(parent, phase, fields, is_web, stage_file, identity, *, draining):
    if stage_file.is_file():
        return indexed_request(read_json(stage_file), identity, fields, is_web)
    signature,route = legacy_stage(parent,phase,fields,is_web,draining=draining)
    version = 0 if signature else 1
    if not signature:
        if is_web and draining:
            raise Pending('暂停新网页派发，保留已存在任务')
        route = gemini_web.route(parent,phase) if is_web else None
        signature = token(['phase-request-v1',identity,[*fields,route] if is_web else fields])
    save_json(stage_file,dict(version=version,identity=identity,fields_sha256=token(fields),
                              signature=signature,route=route),durable=True)
    return signature,route


def request_fields(phase, provider, model, effort, instruction, schema, binding, skills, version):
    transport = gemini_web.TRANSPORT if model == gemini_web.MODEL else TRANSPORT
    fields = [transport, phase, provider, model, effort, instruction, schema, binding, list(skills)]
    return [*fields, version] if version == 2 else fields


def phase_settings(parent, phase, provider, instruction, schema, binding, skills, effort, policy):
    version = policy['protocol_version']
    if version == 2:
        if provider == 'codex':
            role = 'audit' if phase in ('r1', 'r2', 'health') else 'review'
            return policy.get(f'codex_{role}_model', policy['codex_model']), policy[f'codex_{role}_effort']
        if policy['provider'] == 'web':
            return gemini_web.MODEL, None
        return policy['gemini_model'], policy['gemini_effort']
    if provider == 'codex':
        return CODEX, effort
    stage = parent/f'.{phase}-gemini-current.json'
    if stage.is_file():
        index = read_json(stage)
        matches = []
        for model in sorted(GEMINI_MODELS | {gemini_web.MODEL}):
            is_web = model == gemini_web.MODEL
            candidate_effort = None if is_web else effort
            fields = request_fields(phase, provider, model, candidate_effort, instruction,
                                    schema, binding, skills, version)
            try:
                indexed_request(index, index['identity'], fields, is_web)
            except RecoveryHold:
                continue
            matches.append((model, candidate_effort))
        if len(matches) != 1:
            raise RecoveryHold('旧 Gemini 阶段索引无法唯一匹配原模型及请求')
        return matches[0]
    records = [*parent.glob(f'{phase}-gemini-*/receipt.json'),
               *parent.glob(f'{phase}-gemini-*/*/dispatch.json'),
               *parent.glob(f'{phase}-gemini-*/*/cloud.json')]
    models = {read_json(path).get('model', gemini_web.MODEL) for path in records}
    if len(models) > 1 or not models <= GEMINI_MODELS | {gemini_web.MODEL}:
        raise RecoveryHold('旧 Gemini 阶段记录的模型不唯一或不受支持')
    model = next(iter(models), policy['gemini_model'] if policy['provider'] == 'local' else gemini_web.MODEL)
    return model, None if model == gemini_web.MODEL else effort


def audit_receipt_identity(job, parent, receipt, phase, provider, instruction, schema, binding):
    policy = run_model_policy(job, parent=parent)
    version = policy['protocol_version']
    effort = LEGACY_AUDIT_EFFORT if provider == 'codex' else 'high'
    model, effort = phase_settings(parent, phase, provider, instruction, schema, binding,
                                   ('quant-overfit-gate',), effort, policy)
    fields = request_fields(phase, provider, model, effort, instruction, schema, binding,
                            ('quant-overfit-gate',), version)
    stage = parent/f'.{phase}-gemini-current.json'
    if provider == 'gemini' and stage.is_file():
        index = read_json(stage)
        _, identity = stage_location(parent, phase, provider)
        signature, _ = indexed_request(index, identity or index['identity'], fields, model == gemini_web.MODEL)
    elif model == gemini_web.MODEL:
        clouds = list(receipt.parent.glob('*/cloud.json'))
        if len(clouds) != 1:
            raise RecoveryHold('网页独审缺唯一冻结路由')
        cloud = read_json(clouds[0])
        route = (cloud['lane'], cloud['task_url'], *([cloud['lease_id']] if 'lease_id' in cloud else []))
        signature = token([*fields, route])
    else:
        signature = token(fields)
    return dict(signature=signature, protocol_version=version, policy=policy, expected_model=model,
                expected_effort='medium' if version == 1 and model == HYDROGEN_MEDIUM else effort)


def verify_audit_receipt(job, output, proof, phase, provider, instruction, schema, binding):
    try:
        receipt = runner().inside(output, proof['file'])
        read_expected(receipt, proof['sha256'])
        identity = audit_receipt_identity(job, output, receipt, phase, provider, instruction, schema, binding)
    except RecoveryHold:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError, Pending) as exc:
        raise RecoveryHold(f'{provider}/{phase} 独审回执身份待核：{exc}') from exc
    return verify_dispatch_receipt(receipt, phase, provider, binding, instruction, schema, **identity)


def validate_attempt_output(attempt, phase, provider, model, version, schema, exit_code, *,
                            challenge, check_files, expected_findings, validate, web_result=None):
    required = tuple(attempt/name for name in check_files)
    if web_result is None:
        session, data = decode(provider, exit_code,
                               (attempt/'stdout.txt').read_text(encoding='utf-8', errors='replace'),
                               (attempt/'stderr.txt').read_text(encoding='utf-8', errors='replace'),
                               required, expected_model=expected_cli_model(provider, model, version),
                               phase=phase)
    else:
        session, data = web_result
        if any(not path.is_file() for path in required):
            raise Pending('网页生成需要的本机文件未落盘')
    if not conforms(data, schema):
        raise Pending('结果与本次契约不一致')
    if challenge is not None and data['evidence_tail'] != challenge:
        raise Pending('证据结束码不匹配，疑似传输截断')
    if phase == 'r1' and 'checks' in schema['properties'] and not runner().complete_audit_record(data):
        raise Pending('独审没有提交各出现一次的完整 22 项')
    if expected_findings and sorted(item['finding_id'] for item in data['verdicts']) != sorted(expected_findings):
        raise Pending('质证条目遗漏、重复或越界')
    if schema == HEALTH and sorted(item['id'] for item in data['items']) != list(HEALTH_ITEMS):
        raise Pending('体检没有提交各出现一次的完整 16 项')
    if validate is not None:
        validate(data)
    return session, data


def exit_proof(attempt):
    meta = read_json(attempt/'exit_meta.json')
    if (type(meta['exit_code']) is not int or not local_model_worker.finite_deadline(meta['finished_at'])
            or any(digest(attempt/f'{stream}.txt') != meta[f'{stream}_sha256']
                   for stream in ('stdout', 'stderr'))):
        raise ValueError('WSL 退出证明与日志指纹不一致')
    return meta['exit_code']


def validate_observed_output(kind, context, value):
    """Run the same phase check from a dispatch or its read-only observer."""
    if kind == 'design':
        validate_design({key: item for key, item in value.items() if key != 'market_request'},
                        set(context['pages']))
        if context['grounded']:
            market = value['market_request']
            codes = market['symbols']
            if (len(codes)>10 or len(codes)!=len(set(codes)) or any(
                    not re.fullmatch(r'\d{6}\.(SH|SZ)',code) for code in codes)
                    or not 0<=market['warmup_sessions']<=1000):
                raise Pending('可复算行情声明或预热窗口格式不符')
    elif kind == 'review':
        resolve_review(value, context['prior'], grounded=context['grounded'])
    elif kind in ('v4_design', 'v4_review', 'v4.1_review'):
        import design_v4
        if kind=='v4_design':
            design_v4.validate_design(value,context)
        elif kind=='v4_review':
            design_v4.resolve_review(value,**context)
        else:
            design_v4.validate_v41_review(value,context['pages'])
    elif kind == 'health':
        return summarize_health(value, **context)
    else:
        raise ValueError('未知阶段校验')


def validate_observed_attempt(parent, phase, provider, pointer):
    signature, name = pointer['request_sha256'], pointer['attempt']
    if (not re.fullmatch(r'[0-9a-f]{64}', signature)
            or not re.fullmatch(r'[0-9a-f]{16}', name)):
        raise ValueError('观察指针缺请求或尝试身份')
    root = parent/f'{phase}-{provider}-{signature[:20]}'
    attempt = root/name
    if (root.is_symlink() or attempt.is_symlink() or (root/'receipt.json').exists()
            or (attempt/'failure.json').exists() or exit_proof(attempt) != 0):
        raise ValueError('阶段已有终态或进程未成功退出')
    record = read_json(attempt/'dispatch.json')
    version = pointer['protocol_version']
    require_protocol(record, version)
    if record != pointer['record'] or record['request_sha256'] != signature:
        raise ValueError('观察指针与当前派发不符')
    instruction = (attempt/'input.txt').read_bytes().decode('utf-8')
    schema = read_json(attempt/'schema.json')
    fields = request_fields(phase, provider, record['model'], pointer['effort'], instruction,
                            schema, record['binding'], pointer['skills'], version)
    stage = parent/f'.{phase}-gemini-current.json'
    if provider == 'gemini' and stage.is_file():
        index = read_json(stage)
        _, identity = stage_location(parent, phase, provider)
        expected, _ = indexed_request(index, identity or index['identity'], fields, False)
    else:
        expected = token(fields)
    if signature != expected or (attempt/'wire.bin').read_bytes() != cli_wire(provider, instruction):
        raise ValueError('观察指针指向历史请求或提交内容不符')
    kwargs = dict(pointer['validation'])
    spec = kwargs.pop('validate')
    validate = partial(validate_observed_output, *spec) if spec is not None else None
    validate_attempt_output(attempt, phase, provider, record['model'], version, schema, 0,
                            validate=validate, **kwargs)
    return attempt


def reuse_completed_attempt(root, phase, provider, instruction, schema, dispatch_record,
                            receipt_options, validation):
    version = receipt_options['protocol_version']
    for attempt in sorted(root.iterdir()):
        if not attempt.is_dir() or attempt.is_symlink() or not re.fullmatch(r'[0-9a-f]{16}', attempt.name):
            continue
        try:
            record = read_json(attempt/'dispatch.json')
            require_protocol(record, version)
            if (any(record.get(key) != value or key not in record for key, value in dispatch_record.items())
                    or (attempt/'input.txt').read_bytes() != instruction.encode('utf-8')
                    or (attempt/'wire.bin').read_bytes() != cli_wire(provider, instruction)
                    or (attempt/'schema.json').read_bytes() !=
                       (json.dumps(schema, indent=2, ensure_ascii=False) + '\n')
                       .replace('\n', os.linesep).encode('utf-8')):
                continue
            failure, meta = attempt/'failure.json', attempt/'exit_meta.json'
            old_review = (version == 1 and provider == 'codex' and phase.startswith('review-')
                          and schema == PREFLIGHT_REVIEW and not meta.exists()
                          and failure.is_file() and read_json(failure).get('exit_code') == 0)
            if not old_review and (failure.exists() or exit_proof(attempt) != 0):
                continue
            session, data = validate_attempt_output(attempt, phase, provider, record['model'], version,
                                                    schema, 0, **validation)
        except RecoveryHold:
            raise
        except Retryable as exc:
            if exc.retry_after is not None:
                raise
            continue
        except (OSError, ValueError, KeyError, TypeError, Pending):
            continue
        return attempt, record, session, data
    return None


def commit_attempt(root, attempt, phase, provider, instruction, schema, record, session, data,
                   receipt_options, *, cloud=None):
    receipt = root/'receipt.json'
    binding = record['binding']
    answer = attempt/'answer.json'
    staged_answer, staged_receipt = attempt/'.pending-answer.json', root/'.pending-receipt.json'
    save_json(staged_answer, data, durable=True)
    try:
        save_json(staged_receipt, dict(record, provider=provider, session_id=session, attempt=attempt.name,
                  transport=gemini_web.TRANSPORT if cloud is not None else TRANSPORT, cloud=cloud,
                  wire_sha256=digest(attempt/'wire.bin'), output_sha256=digest(attempt/'stdout.txt'),
                  stderr_sha256=digest(attempt/'stderr.txt'), schema_sha256=digest(attempt/'schema.json'),
                  answer_sha256=digest(staged_answer),
                  **({'cloud_sha256': digest(attempt/'cloud.json')} if cloud is not None else {})), durable=True)
        accepted, _ = verify_dispatch_receipt(staged_receipt, phase, provider, binding, instruction, schema,
                                             staged=True, **receipt_options)
        staged_answer.replace(answer)
        staged_receipt.replace(receipt)
        return accepted, receipt
    finally:
        staged_answer.unlink(missing_ok=True)
        staged_receipt.unlink(missing_ok=True)


def dispatch(parent, phase, provider, instruction, schema, binding, *, effort='high',
             skills=(), allow_write=False, deadline=None, check_files=(), expected_findings=(), validate=None):
    challenge = None
    if phase == 'r1':
        instruction, schema, challenge = r1_contract(provider, instruction, schema, binding)
        if provider == 'gemini' and len(instruction.encode('utf-8')) > 160_000:
            raise Pending('证据超过实测的无截断传输预算，需使用清单化分段或试点轻量投影')
    draining = os.environ.get('QUANT_PILOT_NO_NEW_WEB_DISPATCH') == '1'
    job = dispatch_job(parent)
    if draining and not historical_run(job) and not (job/'run-model-policy.json').is_file():
        if configured_policy()['provider'] == 'web' and provider == 'gemini':
            raise Pending('本次仅观察原网页任务，禁止新派发')
    policy = run_model_policy(job, freeze=True, parent=parent)
    version = policy['protocol_version']
    model, effort = phase_settings(parent, phase, provider, instruction, schema, binding, skills, effort, policy)
    is_web = provider == 'gemini' and model == gemini_web.MODEL
    draining = draining and is_web
    if deadline is None:
        deadline = 3600 if provider == 'codex' and effort == 'max' else 900
    if provider == 'codex' and effort == 'max':
        configured = os.environ.get('QUANT_PILOT_AUDIT_TIMEOUT_SECONDS')
        if configured is not None:
            if not configured.isascii() or not configured.isdecimal() or not 60 <= int(configured) <= 3600:
                raise Pending('Codex Max 超时配置应为 60–3600 秒')
            deadline = int(configured)
    fields = request_fields(phase, provider, model, effort, instruction, schema, binding, skills, version)
    stage_file, identity = stage_location(parent, phase, provider)
    legacy_index = parent/f'.{phase}-gemini-current.json'
    if provider == 'gemini' and stage_file is None and legacy_index.is_file():
        stage_file, identity = legacy_index, read_json(legacy_index)['identity']
    if stage_file and not draining:
        parent.mkdir(parents=True, exist_ok=True)
    try:
        with lease(stage_file.with_suffix('.lock')) if stage_file else nullcontext():
            if stage_file:
                signature, route = stage_request(parent, phase, fields, is_web, stage_file, identity, draining=draining)
            else:
                route = gemini_web.route(parent, phase) if is_web else None
                signature = token([*fields, route] if is_web else fields)
    except (gemini_web.WebPending, KeyError, OSError, ValueError, sqlite3.Error) as exc:
        if isinstance(exc, gemini_web.WebUncertain):
            raise RecoveryHold(str(exc)) from exc
        raise Pending(f'模型阶段身份或网页通道未就绪：{exc}') from exc

    root = parent/f'{phase}-{provider}-{signature[:20]}'
    receipt = root/'receipt.json'
    attempt = root/signature[:16]
    retired = is_web and route in gemini_web.retired_routes(parent, phase)
    if draining and not receipt.is_file() and not (
            (attempt/'cloud.json').is_file() and any((attempt/name).is_file() for name in
            ('browser-click-intent.json', 'browser-start.json', 'gmail-attempt.json', 'gmail.json'))):
        raise Pending('本次仅观察原网页任务，禁止新派发')

    root.mkdir(parents=True, exist_ok=True)
    lock = root/'dispatch.lock'
    validation = dict(challenge=challenge, check_files=check_files,
                      expected_findings=expected_findings, validate=validate)
    wire = cli_wire(provider, instruction)
    recorded_effort = 'medium' if version == 1 and model == HYDROGEN_MEDIUM else effort
    receipt_options = dict(signature=signature, protocol_version=version, policy=policy,
                           expected_model=model, expected_effort=recorded_effort)
    record = dict(request_sha256=signature, model=model, effort=recorded_effort, binding=binding)
    if version == 2:
        record['protocol_version'] = 2

    def accepted():
        data, _ = verify_dispatch_receipt(receipt, phase, provider, binding, instruction, schema,
                                          **receipt_options)
        if is_web and len(route) == 3 and not retired:
            gemini_web.track_request(route[2], signature, finished=True)
        return data, receipt

    def prepare(attempt):
        attempt.mkdir(exist_ok=is_web)
        if allow_write and not is_web:
            (attempt/'design'/'demo').mkdir(parents=True)
        skill_files = skill_view(attempt, skills)
        save_json(attempt/'schema.json', schema)
        (attempt/'input.txt').write_bytes(instruction.encode('utf-8'))
        saved = dict(record, skills=skill_files)
        save_json(attempt/'dispatch.json', saved)
        return saved

    if is_web:
        with lease(lock):
            if receipt.is_file():
                return accepted()
            if retired:
                raise RecoveryHold('已释放网页工位的请求不可重复派发')
            saved = prepare(attempt)
            try:
                arguments = dict(defer_browser=route[1] == gemini_web.BROWSER_FRESH
                                 and os.environ.get('QUANT_PILOT_DEFER_BROWSER') == '1')
                if stage_file:
                    arguments.update(freeze_input=True, require_input=True)
                session, data, cloud = gemini_web.execute(attempt, phase, schema, signature, instruction,
                                                         max(1200, deadline), route, **arguments)
            except gemini_web.BrowserWaiting as exc:
                raise BrowserWait(f'网页 Task/{phase}：{exc}，见 {attempt}') from exc
            except gemini_web.WebUncertain as exc:
                raise RecoveryHold(f'网页 Task/{phase}：{exc}，见 {attempt}') from exc
            except gemini_web.ApiIncomplete as exc:
                raise Retryable(phase, f'网页 Task/{phase}：{exc}') from exc
            except (gemini_web.WebPending, OSError, ValueError, KeyError) as exc:
                raise Pending(f'网页 Task/{phase}：{exc}，见 {attempt}') from exc
            (attempt/'stderr.txt').touch(exist_ok=True)
            try:
                validate_attempt_output(attempt, phase, provider, model, version, schema, None,
                                        web_result=(session, data), **validation)
            except (RecoveryHold, Retryable):
                raise
            except Pending as exc:
                save_json(attempt/'failure.json', dict(reason=str(exc), exit_code=None))
                if (route[1] == gemini_web.BROWSER_FRESH
                        and gemini_web.browser_output_pending(attempt, max(1200, deadline))):
                    raise BrowserWait(f'{provider}/{phase}：{exc}，等待原网页文档更正') from exc
                raise
            result = commit_attempt(root, attempt, phase, provider, instruction, schema, saved,
                                    session, data, receipt_options, cloud=cloud)
            if len(route) == 3:
                gemini_web.track_request(route[2], signature, finished=True)
            return result

    if receipt.is_file():
        return accepted()
    with local_worker(parent, phase, provider, deadline) as execute:
        if receipt.is_file():
            return accepted()
        recovered = reuse_completed_attempt(root, phase, provider, instruction, schema, record,
                                            receipt_options, validation)
        if recovered is None:
            attempt = root/uuid.uuid4().hex[:16]
            saved = prepare(attempt)
            (attempt/'wire.bin').write_bytes(wire)
            # A phase pointer identifies the exact attempt and its full
            # validation contract even if the controller exits before commit.
            pointer = parent/f'.{phase}-{provider}.wsl.request.json'
            if validate is None or (isinstance(validate, partial) and validate.func is validate_observed_output):
                spec = validate.args if validate is not None else None
                save_json(pointer, dict(request_sha256=signature, attempt=attempt.name, record=saved,
                                       protocol_version=version, effort=effort, skills=list(skills), prepared_at=time.time(),
                                       validation=dict(validation, validate=spec)), durable=True)
            else:
                pointer.unlink(missing_ok=True)
            command = native_command(provider, effort if version == 2 or provider == 'codex' else None,
                                     attempt, deadline, allow_write, model=model)
            exit_code = None
            try:
                exit_code = execute(attempt, command)
                if exit_proof(attempt) != exit_code:
                    raise Retryable(phase, 'WSL 退出码与退出证明不一致')
                session, data = validate_attempt_output(attempt, phase, provider, model, version, schema,
                                                        exit_code, **validation)
            except (RecoveryHold, runner().CandidateBusy):
                raise
            except Retryable as exc:
                # A transport error can occur after Linux has finished. Leave such output recoverable.
                if exit_code is not None:
                    save_json(attempt/'failure.json', dict(reason=str(exc), exit_code=exit_code))
                raise
            except (Pending, OSError, ValueError, KeyError, TypeError) as exc:
                save_json(attempt/'failure.json', dict(reason=str(exc), exit_code=exit_code))
                raise Retryable(phase, f'{provider}/{phase}：{exc}，见 {attempt}') from exc
        else:
            attempt, saved, session, data = recovered
        with lease(lock):
            if receipt.is_file():
                return accepted()
            return commit_attempt(root, attempt, phase, provider, instruction, schema, saved,
                                  session, data, receipt_options)


RULE = obj(kind={'type': 'string', 'enum': ['paper', 'assumption', 'mixed']}, rule=STRING, basis=STRING)
DESIGN = obj(title=STRING, source_kind={'type': 'string', 'enum': ['original', 'reconstruction']},
             planned_start=STRING, planned_end=STRING, rule_contract=obj(**dict.fromkeys(RULE_FIELDS, RULE)),
             caveats=array(STRING))
DATA_INPUT = obj(field=STRING, source=STRING, known_at=STRING,
                 status={'type':'string','enum':['verified','unverified','unavailable']},
                 coverage_start={'type':['string','null']}, coverage_end={'type':['string','null']},
                 evidence=STRING, proxy={'type':['string','null']})
DESIGN_WITH_EVIDENCE = obj(**DESIGN['properties'], handoff=obj(
    original_pages=obj(**dict.fromkeys(RULE_FIELDS,array({'type':'integer'}))),
    data_inputs=array(DATA_INPUT),
    sample=obj(rule={'type':'string','enum':list(RULE_FIELDS)}, inputs=STRING, calculation=STRING,
               expected_check=STRING, basis=STRING)))

DESIGN_EVIDENCE_INSTRUCTIONS = '''
交接 handoff 必填。original_pages 为六条规则各自的原文 PDF 页码，只引用输入中确实存在的页。
有原文和重构混合的规则也要标出原页；纯假设无原文时用空数组，并在 basis 明示假设依据。
data_inputs 按实际用到的关键字段逐项给名称、来源、决策时点何时可见、覆盖起止日与核查依据。
只有材料能验证才标 verified 并填写覆盖日期；未知覆盖填 null，不编造预检、覆盖或访问结果。
如有代理，写清取法与与原字段的差异；无代理填 null。
sample 给一个固定的最小验算，列明输入、计算方法、预期应检查的结果和依据。
可写待本机复算的验收条件。没有原文或实际独立计算时，不宣称数值已验证。'''


def validate_design(design, pages):
    if not conforms(design, DESIGN_WITH_EVIDENCE):
        raise Pending('新方案缺结构化执行交接')
    def iso(value):
        try:
            return isinstance(value,str) and date.fromisoformat(value).isoformat() == value
        except ValueError:
            return False

    if (not design['title'].strip() or not all(iso(design[key]) for key in ('planned_start','planned_end'))
            or design['planned_start'] >= design['planned_end']):
        raise Pending('方案标题或计划日期无效')
    data = design['handoff']
    for key, rule in design['rule_contract'].items():
        cited = data['original_pages'][key]
        if (not rule['rule'].strip() or not rule['basis'].strip() or set(cited) - pages
                or len(cited) != len(set(cited)) or (rule['kind'] != 'assumption' and not cited)):
            raise Pending(f'规则 {key} 缺明确口径或有效原文页码')
    fields = set()
    for item in data['data_inputs']:
        field = item['field'].strip().casefold()
        start, end = item['coverage_start'], item['coverage_end']
        if (field in fields or not all(item[key].strip() for key in ('field','source','known_at','evidence'))
                or (item['proxy'] is not None and not item['proxy'].strip())
                or any(value is not None and not iso(value) for value in (start,end))
                or (start and end and start > end)
                or (item['status'] == 'verified' and not (start and end))):
            raise Pending('方案数据项重复或缺来源、时点、覆盖依据')
        fields.add(field)
    if not fields or not all(value.strip() for value in data['sample'].values()):
        raise Pending('方案缺关键数据清单或最小验算')


REVIEW = obj(findings=array(obj(
    issue_id=STRING, category={'type': 'string', 'enum': sorted(set(BLOCKING_BASES.values()))},
    basis={'type': 'string', 'enum': sorted(BLOCKING_BASES.keys() | ADVISORY_BASES)},
    field=STRING, evidence=STRING, impact=STRING, acceptance=STRING)))

PREFLIGHT_DESIGN = obj(**DESIGN_WITH_EVIDENCE['properties'], market_request=obj(
    symbols=array(STRING), warmup_sessions={'type':'integer'}))
PREFLIGHT_REVIEW = obj(findings=array(obj(**REVIEW['properties']['findings']['items']['properties'],
    effect={'type':'string','enum':['strategy','execution','timing','none']},
    inputs=STRING, outcome_a=STRING, outcome_b=STRING)))

WINDOW_V4 = obj(start=STRING,end=STRING)
CONTRACT_V4_DESIGN = obj(**DESIGN_WITH_EVIDENCE['properties'],
    market_request=obj(symbols=array(STRING),warmup_sessions={'type':'integer'}))
CONTRACT_V4_DESIGN['properties'].update(
    execution_profile_id=STRING,paper_window=WINDOW_V4,common_data_coverage=WINDOW_V4,
    formal_replay_window=WINDOW_V4,revision_changelog=array(obj(issue_id=STRING,change=STRING)),
    required_fields=array(STRING),initial_capital={'type':'number'},drawdown_scope={
        'type':'string','enum':['cn_stock_long_only','cn_equity_etf_long_only','other']})
CONTRACT_V4_REVIEW = obj(findings=array(obj(
    issue_id=STRING,field=STRING,evidence=STRING,impact=STRING,acceptance=STRING,
    original_pages=array({'type':'integer'}),trigger_condition=STRING,
    impact_level={'type':'string','enum':['core_strategy','execution_edge','timing']},
    applicable_window={**WINDOW_V4,'type':['object','null']},evidence_source=STRING,
    evidence_status={'type':'string','enum':['paper_conflict','core_unexecutable','verified_trigger',
                                            'unverified_trigger','verified_not_triggered']},
    verification_action={'type':'string','enum':['block_design','runtime_guard_halt','caveat']},
    guard_id={'type':['string','null']},guard_params={
        'type':'object','properties':{'symbol':STRING},'additionalProperties':False})))

CONTRACT_V4_1_REVIEW = obj(findings=array(obj(
    **{**deepcopy(CONTRACT_V4_REVIEW['properties']['findings']['items']['properties']),
       'guard_params': {'type': 'object', 'properties': {'symbol': {'type': ['string', 'null']}},
                        'additionalProperties': False}},
    rule_id=STRING, uses_synthetic_only={'type': 'boolean'})))
CONTRACT_V4_1_DESIGN = deepcopy(CONTRACT_V4_DESIGN)
CONTRACT_V4_1_DESIGN['properties'].update(
    execution=dict(type='object', additionalProperties=False, properties={
        key: {'type': 'boolean'} for key in source_grounding.AUCTION_REQUIRED_FLAGS}),
    data_dependencies=array(obj(field=STRING, required={'type': 'boolean'})))
CONTRACT_V4_1_ARBITRATION = obj(rulings=array(obj(
    issue_id=STRING, decision={'type': 'string', 'enum': ['block', 'caveat']}, reason=STRING)))

REVIEW_RULES = '''审查是否达到事前冻结条件。每个问题须写实际证据、对信号或成交的影响和最小整改；程序按 basis 决定是否打回。
- information_unavailable_at_trade：草案确实依赖交易时点后形成的信息，或将时点未经核定的字段直接用于正式成交，且没有明确的可执行替代规则。
- required_data_unavailable / history_under_six_years：证据表明必要输入无法合法取得或达不到六年，且没有已冻结的合格替代。明确指出缺哪个字段、区间或可追溯来源。仅缺哈希展示、覆盖统计、逐行账例或尚未运行小样本，不足以认定数据不可得。已知输入可用、覆盖待确认的，列入 implementation_check；如果连必要数据来源都未定义，按核心规则不可执行说明为什么。
- rule_not_executable：给定同一输入，核心信号、成交、仓位或核账无法唯一计算。指出具体未定义的变量、循环依赖或两个可得到不同结果的合法解释。已有明确替代口径且不依赖该字段，字段释义可留待查证。能够根据原文写出唯一修法，不代表错误公式已修好。
- outside_daily_scope：指出哪一步必须依赖超出批准范围的频率。日线成交近似、文档表述、普通样本外限制、已披露且不影响执行的风险属 caveat。
能在冻结规则之后用既有小样本、覆盖或核账门禁核实的问题填 implementation_check。一般披露填 caveat。已通过或可明确执行时不要猜测潜在影响来打回。属于同一持续硬伤的沿用问题编号。'''


def resolve_review(review, prior, *, grounded=False):
    findings = review['findings']
    ids = {issue['issue_id'] for issue in findings}
    required = ('issue_id','category','basis','field','evidence','impact','acceptance')
    if len(ids) != len(findings) or any(not all(issue[k].strip() for k in required) for issue in findings):
        raise Pending('首审结论或问题编号无效')
    blockers, advisories = [], []
    for issue in findings:
        basis = issue['basis']
        if grounded and basis in BLOCKING_BASES:
            observed = lambda value: ' '.join(value.casefold().split())
            a,b = (observed(issue[key]) for key in ('outcome_a','outcome_b'))
            if issue['effect']=='none' or a==b or any(v in ('','无','不适用','n/a','none') for v in
                    (a,b,observed(issue['inputs']))):
                advisories.append(dict(issue,basis='implementation_check'))
                continue
        if basis in ADVISORY_BASES:
            advisories.append(issue)
        elif basis in BLOCKING_BASES:
            category = BLOCKING_BASES[basis]
            if issue['category'] != category:
                issue = {**issue, 'category': category, 'reported_category': issue['category']}
            blockers.append(issue)
        else:
            raise Pending('复现方案评审回执的阻断依据无效')
    # One field can have multiple distinct blocking issues. Catch a renamed
    # repeat without rejecting new evidence about the same field.
    def fingerprint(issue):
        return tuple(' '.join(issue[key].split()) for key in ('basis','field','evidence','impact','acceptance'))
    old = {fingerprint(issue):issue['issue_id'] for issue in prior}
    if any(old.get(fingerprint(issue),issue['issue_id'])!=issue['issue_id'] for issue in blockers):
        raise Pending('返修复审没有保留原问题编号')
    return blockers, advisories


def prepare_design(job, context, *, call=dispatch, preflight=None, source_id=None):
    work = job / 'dual-design'
    work.mkdir(exist_ok=True)
    source = digest(job / 'source.pdf')
    grounding_prompt = work/'source-grounding-prompt.json'
    if not grounding_prompt.is_file():
        save_json(grounding_prompt,dict(enabled=not any(work.glob('design-*-gemini-*'))))
    include_grounding = read_json(grounding_prompt)['enabled']
    version_path = work/'design-contract-version.json'
    if not version_path.is_file():
        legacy = ((work/'approved.json').is_file() or (work/'supplemental-design-repair.json').is_file()
                  or any(work.glob('design-*-gemini-*')))
        save_json(version_path, {'version': 1} if legacy else {
            'version': 4, 'contract_version': 'v4.1', 'adjudication_version': 2}, durable=True)
    marker = read_json(version_path)
    version = marker['version']
    auction_policy = source_grounding.execution_policy(job,os.environ.get('QUANT_DUAL_ROOT'),
        legacy=version!=4 or marker.get('adjudication_version')!=2)['opening_auction_price']
    if version==4:
        import design_v4
        try:
            return design_v4.prepare(job,context,call,preflight,source_id,auction_policy)
        except (OSError,ValueError,KeyError,TypeError,AttributeError) as exc:
            raise RecoveryHold(f'v4 设计或冻结产物待核：{exc}') from exc
    if type(version) is not int or version not in (1,2,3):
        raise RecoveryHold('未知设计合同版本，保留原请求')
    grounded = version==3
    if grounded and preflight is None:
        raise RecoveryHold('本轮首审预核证件缺失，保留原请求')
    schema = PREFLIGHT_DESIGN if grounded else DESIGN_WITH_EVIDENCE if version == 2 else DESIGN
    if version in (2,3):
        source_text = job/'source.txt'
        page_text = source_text.read_text(encoding='utf-8') if source_text.is_file() else context
        pages = set(map(int,re.findall(r'^--- PDF 第 (\d+) 页 ---\s*$',page_text,re.M)))
        check_design = partial(validate_observed_output, 'design', dict(pages=sorted(pages), grounded=grounded))
    else:
        check_design = None
    if (work / 'approved.json').is_file():
        approved = read_json(work / 'approved.json')
        route_provider = approved.get('gemini_provider')
        if route_provider is None:
            original_receipt = runner().inside(work, approved['design_receipt'])
            origin = read_json(original_receipt)
            if origin['answer_sha256'] != approved['design_sha256']:
                raise Pending('历史方案稿与批准稿指纹不一致')
            route_provider = 'web' if origin.get('transport') == gemini_web.TRANSPORT else 'local'
        policy = run_model_policy(job, freeze=True) if call is dispatch else configured_policy()
        if approved['source_sha256'] == source and route_provider == policy['provider']:
            design = read_expected(work / 'design_spec.json', approved['design_sha256'])
            review = read_expected(work / approved['review_receipt'], approved['review_sha256'])
            if review.get('binding') == [source, token(design)]:
                if (not auction_policy['blocking_allowed'] and source_grounding.legacy_ungrounded_auction_rule(
                        design['rule_contract']['execution']['rule'])):
                    raise Pending('需纠正已批准稿：09:25 竞价硬门槛缺少原文执行证据或用户授权')
                resolution_sha = approved.get('resolution_sha256')
                checks = []
                if resolution_sha is not None:
                    relative = approved.get('resolution_path',f"review-resolution-{approved['revisions']}.json")
                    resolution = read_expected(runner().inside(work,relative), resolution_sha)
                    if (resolution.get('binding') != review['binding'] or resolution.get('blockers')
                            or resolution.get('review_sha256') != approved['review_sha256']):
                        raise Pending('方案评审判定与批准回执不一致')
                    checks = [item for item in resolution['advisories'] if item['basis'] == 'implementation_check']
                return design, approved['design_sha256'], checks
        raise Pending('批准回执与当前候选或规格不一致')
    prior = []
    previous = None
    repair_seed = work / 'supplemental-design-repair.json'
    phase_prefix = ''
    if repair_seed.is_file():
        seed = read_json(repair_seed)
        previous = read_expected(runner().inside(work, seed['previous_design']), seed['previous_design_sha256'])
        if seed['source_sha256'] != source or not conforms(previous, schema):
            raise Pending('指定返修的原件或上一版规格不匹配')
        phase_prefix = f'repair-{digest(repair_seed)[:8]}-'
        prior, _ = resolve_review({'findings': seed['findings']}, [])
        if not prior:
            raise Pending('指定返修没有待解决硬伤')
        context += '\n本次是对最后一版的定向补充返修，只修改下列已确证硬伤和直接依赖项，沿用其余研究口径。'
        context += '\n已核证的补充事实与修订约束：' + json.dumps(seed['facts'], ensure_ascii=False)
    for revision in range(3):
        evidence_path = work / f'revision-{revision}-verified-evidence.json'
        evidence = ''
        if evidence_path.is_file():
            evidence = ('\n本轮新补、已在本机核验的独立数据投影。仅据下列输入核证，保持候选及参数同一：'
                        + json.dumps(read_json(evidence_path), ensure_ascii=False))
        turn_context = context + evidence
        if grounded:
            import review_preflight
            turn_context += '\n'+review_preflight.DESIGN_GUIDANCE
            turn_context += ('\nmarket_request.symbols 填本方案确实交易的境内基金/股票代码，'
                             'warmup_sessions 填首信号计算至少需要的交易观测数。'
                             '若下方已验证覆盖涵盖所用 ETF，planned_start 须不早于第 warmup_sessions 个观测日。'
                             '下列是程序实际获得的首审证据：\n'+json.dumps(preflight,ensure_ascii=False))
        if include_grounding and not auction_policy['blocking_allowed']:
            turn_context += ('\n程序校验：原文页面中未核证组合必须使用开盘集合竞价成交价，亦无用户批准的额外竞价约束。'
                             '不能把竞价行情设成硬门槛。原文未披露的实际撮合，用原任务允许的日线代理并标注假设。')
        design_contract = DESIGN_EVIDENCE_INSTRUCTIONS if version in (2,3) else ''
        options = {'validate': check_design} if check_design else {}
        design, draft = call(
            work, f'{phase_prefix}design-{revision}', 'gemini',
            '依据原文设计一个日线研报复现。逐条写六项可执行规则、原页依据和明确日期。'
            '只允许轻量探针，禁止生成完整回放或计算全期净值进行选择。'
            + design_contract + turn_context + '\n上一版本及必须回应的问题：'
            + json.dumps([previous, prior], ensure_ascii=False),
            schema, [source, revision, token(prior)], allow_write=True, **options)
        if check_design:
            check_design(design)
        if revision == 0 and (work / 'test_timing_fault.json').is_file():
            # A named pilot fixture, installed before this run in the isolated candidate.
            design = {**design, 'rule_contract': {**design['rule_contract'], 'execution': {
                'kind': 'assumption', 'rule': '周五收盘后才得知信号，仍按该周五同一收盘价成交。',
                'basis': '故障注入：不可执行时点'}}}
        design_token = token(design)
        clarification_path = work / f'review-{revision}-clarification.json'
        clarification = ''
        if clarification_path.is_file():
            clarification = '\n本轮审查回执修复说明：' + json.dumps(read_json(clarification_path),ensure_ascii=False)
        review_options = {}
        review_contract = ''
        if version in (2,3):
            review_contract = '\n逐项核对 handoff 中的原页、数据可知时点、覆盖证据、代理和最小验算。未知覆盖安排本地验证。'
            review_options = {'validate': partial(validate_observed_output, 'review',
                                                  dict(prior=prior, grounded=grounded))}
        if grounded:
            review_contract += '\n'+review_preflight.REVIEW_GUIDANCE
        review, receipt = call(work, f'{phase_prefix}review-{revision}', 'codex',
                               REVIEW_RULES + review_contract + '\n' + turn_context + '\n'
                               + json.dumps([design, prior], ensure_ascii=False) + clarification,
                               PREFLIGHT_REVIEW if grounded else REVIEW, [source, design_token], **review_options)
        if read_json(receipt).get('binding') != [source, design_token]:
            raise Pending('拒绝错版方案评审回执')
        blockers, advisories = resolve_review(review, prior,grounded=grounded)
        if grounded:
            for code in design['market_request']['symbols']:
                window = preflight['market'].get(code,{})
                if window.get('status')!='verified':
                    continue
                days = window['observation_dates']
                count = design['market_request']['warmup_sessions']
                first = days[max(0,count-1)] if count<=len(days) else window['first']
                if design['planned_start']<first or design['planned_end']>window['last']:
                    blockers.append(dict(issue_id=f'PREFLIGHT-WINDOW-{code}',category='data',basis='rule_not_executable',
                        field='planned_start / planned_end',evidence=f'{code} 已核实区间须介于 {first} 与 {window["last"]}（含适用预热）。',
                        impact='当前计划包含无共同可交易行情的时点，无法按同一规则冻结。',
                        acceptance='仅按事前可得行情修正日期，保留信号与参数。'))
        if (not auction_policy['blocking_allowed'] and source_grounding.legacy_ungrounded_auction_rule(
                design['rule_contract']['execution']['rule'])):
            blockers.append(dict(issue_id='SOURCE-EXEC-AUCTION',category='ambiguity',basis='rule_not_executable',
                                 field='rule_contract.execution.auction_requirement',
                                 evidence='程序未核证原文对组合竞价成交的明确规定，且无外部批准记录。',
                                 impact='草案新增竞价门槛会错误阻止日线回放。',
                                 acceptance='删除竞价硬门槛，保留原文执行条款及已批准的日线代理。'))
        source_receipt = job / 'market_data_sources.json'
        requirement = job / 'market_data_requirement.json'
        source_check = read_json(source_receipt) if source_receipt.is_file() else {}
        checked_unavailable = (requirement.is_file() and source_check.get('status') == 'unavailable'
                               and source_check.get('request') == read_json(requirement)
                               and [item['source'] for item in source_check['sources']] == ['QMT', 'Tushare', 'FtShare'])
        if not checked_unavailable:
            advisories.extend(dict(item, basis='implementation_check') for item in blockers
                              if item['basis'] == 'required_data_unavailable')
            blockers = [item for item in blockers if item['basis'] != 'required_data_unavailable']
        resolution = dict(binding=[source, design_token], review_sha256=digest(receipt),
                          approved=not blockers, blockers=blockers, advisories=advisories)
        resolution_path = work / f'{phase_prefix}review-resolution-{revision}.json'
        save_json(resolution_path, resolution)
        if not blockers:
            save_json(work / 'design_spec.json', design)
            (work / 'design_plan.md').write_text(
                '# ' + design['title'] + '\n\n' + '\n'.join(
                    f"- **{key}** {item['rule']}。依据 {item['basis']}"
                    for key, item in design['rule_contract'].items())
                + '\n\n' + '\n'.join(f'- {item}' for item in design['caveats'])
                + '\n\n' + '\n'.join(f"- {item['issue_id']} {item['evidence']}。后续：{item['acceptance']}"
                                        for item in advisories), encoding='utf-8')
            approved = dict(source_sha256=source, design_sha256=digest(work / 'design_spec.json'),
                            review_sha256=digest(receipt), review_receipt=receipt.relative_to(work).as_posix(),
                            resolution_sha256=digest(resolution_path),
                            revisions=revision, design_receipt=draft.relative_to(work).as_posix(),
                            gemini_provider=(run_model_policy(job, freeze=True)['provider']
                                             if call is dispatch else gemini_provider()))
            if phase_prefix:
                approved['resolution_path'] = resolution_path.name
            save_json(work / 'approved.json', approved)
            checks = [item for item in advisories if item['basis'] == 'implementation_check']
            return design, approved['design_sha256'], checks
        previous, prior = design, blockers
    remaining = '、'.join(item['issue_id'] for item in prior)
    raise Pending(f'三轮方案评审后仍有硬伤（{remaining}），未冻结方案')


def match_protocol(job, design):
    protocol = read_json(job / 'protocol.json')
    import design_v4
    if design_v4.applies(job,protocol):
        try:
            design_v4.match(job,protocol,design)
        except (OSError,ValueError,KeyError,TypeError,AttributeError) as exc:
            raise Pending(f'v4 已冻结协议与批准稿不一致：{exc}') from exc
        return
    preflight = protocol['v1_preflight']
    if (protocol.get('rule_contract') != design['rule_contract']
            or protocol.get('source_kind') != design['source_kind']
            or any(preflight.get(key) != design[key] for key in ('planned_start', 'planned_end'))):
        raise Pending('已冻结协议与批准的 Gemini 规格不一致，禁止施工')

def pair(parent, phase, prompt, schema, binding, *, skills=(), call=dispatch, validate=None):
    if call is dispatch:
        run_model_policy(dispatch_job(parent), freeze=True, parent=parent)
    results, failures = {}, {}
    wait_file = parent/f'{phase}-waiting-browser.json'
    identity = token(binding)
    options = {'validate': validate} if validate else {}
    if wait_file.is_file() and read_json(wait_file).get('binding') == identity:
        results['gemini'] = call(parent, phase, 'gemini', prompt, schema, binding,
                                 effort='high', skills=skills, **options)
        wait_file.unlink()
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = {who: pool.submit(call, parent, phase, who, prompt, schema, binding,
                                  effort=LEGACY_AUDIT_EFFORT if who == 'codex' else 'high', skills=skills, **options)
                 for who in ('codex', 'gemini') if who not in results}
        for who, task in tasks.items():
            try:
                results[who] = task.result()
            except (runner().CandidateBusy, BrowserWait, Pending) as exc:
                failures[who] = exc
    if failures:
        details = {who: str(exc) for who, exc in failures.items()}
        save_json(parent / f'{phase}_pending.json', details)
        reason = '独立回执未齐备：' + json.dumps(details, ensure_ascii=False)
        errors = tuple(failures.values())
        for exc in errors:
            if isinstance(exc, RecoveryHold):
                raise exc
        busy = [exc for exc in errors if isinstance(exc, runner().CandidateBusy)]
        if busy:
            latest = max((exc.deadline for exc in busy if local_model_worker.finite_deadline(exc.deadline)),
                         default=None)
            raise runner().CandidateBusy(reason, deadline=latest)
        for exc in errors:
            if isinstance(exc, BrowserWait):
                if len(errors) > 1:
                    save_json(wait_file, {'binding': identity})
                raise exc
        retries = [exc for exc in errors if isinstance(exc, Retryable)]
        if retries:
            delay = max((exc.retry_after for exc in retries if exc.retry_after is not None), default=None)
            raise Retryable(phase, reason, retry_after=delay)
        raise Pending(reason)
    (parent / f'{phase}_pending.json').unlink(missing_ok=True)
    return results


VERDICT = obj(finding_id=STRING, assessment={'type':'string', 'enum':['dismissed','confirmed','unresolved']},
              evidence=STRING, references=array(obj(file=STRING,location=STRING)))
CROSS = obj(verdicts=array(VERDICT), late_p0=array(obj(rule=STRING, evidence=STRING,
                                                     references=array(obj(file=STRING,location=STRING)))))


def disputes(audits):
    left, right = ({item['id']: item for item in audits[who]['checks']} for who in ('codex', 'gemini'))
    critical = simulation_gate.CRITICAL
    items = []
    for rule in sorted(left):
        a, b = left[rule], right[rule]
        fac = ('status', 'actual_violation') if rule in critical else ('actual_violation',)
        if (rule in critical or 'P0' in (a['severity'], b['severity'])) and (
                any(a.get(field) != b.get(field) for field in fac) or a['severity'] != b['severity']):
            items.append(dict(finding_id=rule, codex=a, gemini=b))
    timeline = ('evaluation_use','first_evaluation_signal','last_selection_signal','target',
                'last_training_label_observation')
    a, b = (audits[who]['validation_timeline'] for who in ('codex', 'gemini'))
    if any(a.get(field) != b.get(field) for field in timeline):
        items.append(dict(finding_id='timeline', codex=a, gemini=b))
    if audits['codex']['key_evidence_complete'] != audits['gemini']['key_evidence_complete']:
        items.append(dict(finding_id='coverage', codex=audits['codex']['key_evidence_complete'],
                          gemini=audits['gemini']['key_evidence_complete']))
    return items


def cross_packet(packet, conflicts):
    files = {'protocol.json', 'program_quality.json', 'source.txt'}
    for item in conflicts:
        for who in ('codex', 'gemini'):
            side = item[who]
            if isinstance(side, dict):
                files.update(ref['file'] for ref in side.get('references', ()) if isinstance(ref.get('file'), str))
    pattern = re.compile(r'^--- .*? （文件 (.*?)） ---\r?$', re.M)
    headers = list(pattern.finditer(packet))
    return '\n'.join(packet[match.start():headers[i+1].start() if i+1<len(headers) else len(packet)]
                     for i, match in enumerate(headers) if match.group(1) in files)


def r2_instruction(packet, conflicts, gemini=None):
    prompt = ('只质证以下分歧，不做新的完整审计。仅使用所附同版证据和对方分歧条目。'
              '不要调用任何工具。逐项引用实际文件和位置，新的实证 P0 单列。\n'
              + json.dumps(conflicts,ensure_ascii=False) + '\n' + cross_packet(packet,conflicts))
    return prompt if gemini is None else prompt+'\nGemini R2：'+json.dumps(gemini,ensure_ascii=False)


def verified_cross(result, conflicts, artifacts):
    expected = {item['finding_id'] for item in conflicts}
    items = {item['finding_id']: item for item in result['verdicts']}
    if set(items) != expected or len(result['verdicts']) != len(expected):
        raise Pending('R2 条目缺失、重复或越界')
    return {key: item['assessment'] for key, item in items.items()
            if item['evidence'].strip() and simulation_gate.has_reference(item, artifacts)}


def adjudicate(audits, simulations, conflicts, cross, artifacts):
    hard = [item for s in simulations.values() for item in s['hard']]
    pending = [item for s in simulations.values() for item in s['pending']]
    if any(not a['key_evidence_complete'] for a in audits.values()):
        pending.append(('coverage', '至少一方明确存在关键证据缺口'))
    if cross:
        votes = {who: verified_cross(value, conflicts, artifacts) for who, value in cross.items()}
        agreed = {item['finding_id'] for item in conflicts if all(
            v.get(item['finding_id']) == 'dismissed' for v in votes.values())}
        # R2 resolves discrepancies only. It cannot waive a deterministic or shared blocker.
        pending = [item for item in pending if item[0] not in agreed or sum(
            any(p[0] == item[0] for p in s['pending']) for s in simulations.values()) > 1
            or any(gap.get('code') == item[0] for s in simulations.values() for gap in s.get('program_gaps', ()))
            or item[0] in simulation_gate.TIMELINE_RULES]
        pending.extend((item['finding_id'], '质证后仍需核证') for item in conflicts
                       if item['finding_id'] not in agreed)
        for who, value in cross.items():
            pending.extend((item['rule'], f'{who} 末轮新 P0 未核实：{item["evidence"]}')
                           for item in value['late_p0'] if item['evidence'].strip()
                           and simulation_gate.has_reference(item, artifacts))
    elif conflicts:
        pending.extend((item['finding_id'], '需要 R2') for item in conflicts)
    for who, audit in audits.items():
        for item in audit['checks']:
            if (item['severity'] == 'P0' and item.get('actual_violation') == 'yes'
                    and simulation_gate.has_reference(item, artifacts)
                    and not (cross and all(v.get(item['id']) == 'dismissed' for v in votes.values()))):
                pending.append((item['id'], f'{who} 有实证 P0：{item["evidence"]}'))
    status = 'audit_rejected' if hard else 'audit_hold' if pending else 'passed'
    return dict(status=status, hard=hard, pending=list(dict.fromkeys(tuple(item) for item in pending)),
                caveats=[item for s in simulations.values() for item in s['notes']])


def evidence_backed_p0_disputes(audits, artifacts):
    """Filter R1 mismatches so only evidence-backed P0/critical disputes trigger R2."""
    raw = disputes(audits)
    backed = []
    for item in raw:
        fid = item['finding_id']
        if fid in ('timeline', 'coverage'):
            backed.append(item)
            continue
        has_ev = False
        for who in ('codex', 'gemini'):
            side = item.get(who)
            if (isinstance(side, dict)
                    and (side.get('severity') == 'P0' or fid in simulation_gate.CRITICAL)
                    and side.get('actual_violation') == 'yes'
                    and str(side.get('evidence') or '').strip()
                    and simulation_gate.has_reference(side, artifacts)):
                has_ev = True
                break
        if has_ev:
            backed.append(item)
    return backed


def adjudicate_three_tier(audits, simulations, conflicts, cross, artifacts):
    """Red / Yellow / Green 3-tier adjudication after at most 1 R2 round (no R3).

    - green  (passed): no hard blockers and no residual disputes.
    - red    (audit_rejected): deterministic hard blocker OR confirmed/unrebutted
      evidence-backed P0 violation.
    - yellow (passed_with_dispute_banner): non-fatal opinion/interpretation disputes
      only -> passes with a red-highlighted dispute summary banner for human sign-off.
    """
    base = adjudicate(audits, simulations, conflicts, cross, artifacts)
    if base['hard']:
        return dict(
            tier='red',
            status='audit_rejected',
            hard=base['hard'],
            pending=base['pending'],
            caveats=base['caveats'],
            dispute_banner=None,
        )

    votes = {who: verified_cross(value, conflicts, artifacts) for who, value in (cross or {}).items()}
    evidence_p0 = []
    for who, audit in audits.items():
        for item in audit.get('checks', ()):
            if (item.get('severity') == 'P0'
                    and item.get('actual_violation') == 'yes'
                    and str(item.get('evidence') or '').strip()
                    and simulation_gate.has_reference(item, artifacts)
                    and not (cross and all(v.get(item['id']) == 'dismissed' for v in votes.values()))):
                evidence_p0.append((item['id'], f'{who} 实证 P0：{item["evidence"]}'))
    for who, value in (cross or {}).items():
        for item in value.get('late_p0', ()):
            if str(item.get('evidence') or '').strip() and simulation_gate.has_reference(item, artifacts):
                evidence_p0.append((item['rule'], f'{who} R2 实证 P0：{item["evidence"]}'))

    if evidence_p0:
        return dict(
            tier='red',
            status='audit_rejected',
            hard=list(dict.fromkeys(evidence_p0)),
            pending=base['pending'],
            caveats=base['caveats'],
            dispute_banner=None,
        )

    if base['pending']:
        banner = dict(
            red_highlight=True,
            title='双模型盲审黄灯提示（非致命观点/口径分歧，待人工确认）',
            summary_lines=[f'[{code}] {msg}' for code, msg in base['pending']],
            items=[dict(code=code, detail=msg) for code, msg in base['pending']],
        )
        return dict(
            tier='yellow',
            status='passed_with_dispute_banner',
            hard=[],
            pending=base['pending'],
            caveats=base['caveats'],
            dispute_banner=banner,
        )

    return dict(
        tier='green',
        status='passed',
        hard=[],
        pending=[],
        caveats=base['caveats'],
        dispute_banner=None,
    )


def historical_inputs(job):
    r = runner()
    score = read_json(r.official_score_path(job))
    submission = job / 'official_submission.json'
    ledger = r.inside(job, read_json(submission)['ledger_path'])
    return submission, ledger, score


def frozen_packet(output):
    # Keep any embedded CRLF intact across Windows and WSL retries.
    return (output/'audit_packet.txt').read_bytes().decode('utf-8')


def audit_binding(job, ledger, score, output):
    try:
        coverage = runner().check_audit_coverage(job,ledger,output)
    except (OSError,ValueError,TypeError,KeyError) as exc:
        raise audit_coverage.MissingCoverage(str(exc)) from exc
    packet = frozen_packet(output)
    binding = dict(ledger_sha256=digest(ledger), evidence_sha256=token(packet), score_sha256=token(score))
    if coverage is not None:
        binding['coverage_sha256'] = coverage
    return packet,binding


def verify_facts(job, ledger, score, output, facts):
    r = runner()
    packet,binding = audit_binding(job,ledger,score,output)
    if facts['binding'] != binding or set(facts['r1']) != {'codex','gemini'}:
        raise ValueError('双审快照或评审者不完整')
    artifacts = {item['artifact']: item['coverage'] for item in read_json(output/'audit_packet_receipt.json')}
    reports = {}
    sessions = []
    for who in ('codex','gemini'):
        proof = facts['r1'][who]
        instruction,schema,challenge = r1_contract(who,packet,r.AUDIT_SCHEMA,binding)
        answer,session = verify_audit_receipt(job, output, proof, 'r1', who, instruction, schema, binding)
        if answer.get('evidence_tail')!=challenge or not r.complete_audit_record(answer):
            raise RecoveryHold('原始独审缺该轮完整 22 项或证据结束码')
        reports[who] = answer
        sessions.append(session)
    if len(set(sessions)) != 2:
        raise ValueError('审计会话没有隔离')
    conflicts = disputes(reports)
    if conflicts != facts['conflicts'] or set(facts['r2']) != ({'codex','gemini'} if conflicts else set()):
        raise ValueError('R2 触发或回执不匹配')
    cross = {}
    for who in ('gemini','codex') if conflicts else ():
        proof = facts['r2'][who]
        instruction = r2_instruction(packet,conflicts,cross.get('gemini'))
        cross_binding = [binding, token(conflicts)]
        cross[who],_ = verify_audit_receipt(job, output, proof, 'r2', who, instruction, CROSS, cross_binding)
    computed = adjudicate(reports, {who: r.simulation_from_evidence(job,ledger,score,output,answer,artifacts)
                                    for who, answer in reports.items()}, conflicts, cross, artifacts)
    # Decisions returned in memory and reloaded from JSON must verify identically.
    recorded = json.loads(json.dumps({key: facts[key] for key in computed}))
    if (json.loads(json.dumps(computed)) != recorded
            or facts['score']!={'cagr':score['cagr'],'mdd':score['mdd']}
            or facts['codex_summary']!=reports['codex']['summary']):
        raise RecoveryHold('双审裁决或展示指标与原始证据不相符')
    return computed


def dual_audit(job, submission, ledger, score, output, *, call=dispatch, compact=False):
    r = runner()
    if score['screening_status'] != 'PASS':
        raise Pending('数值未 PASS，禁止独审和体检')
    r.assert_scored_book(job, submission, ledger, score)
    output.mkdir(parents=True, exist_ok=True)
    issued = any(output.glob('r1-*-*')) or any(output.glob('r2-*-*'))
    if not issued and not (output/'audit-coverage.json').is_file():
        try:
            r.extract_audit_packet(job,ledger,output,blind=True,compact=compact)
        except (OSError,ValueError,TypeError,KeyError) as exc:
            raise audit_coverage.MissingCoverage(str(exc)) from exc
    packet,binding = audit_binding(job,ledger,score,output)
    if len(packet.encode('utf-8')) > 158_000:
        raise audit_coverage.MissingCoverage('共享证据超过无截断预算，需明确分段补证')
    artifacts = {item['artifact']: item['coverage'] for item in read_json(output / 'audit_packet_receipt.json')}
    pair_result = pair(output, 'r1', packet, r.AUDIT_SCHEMA, binding,
                       skills=('quant-overfit-gate',), call=call)
    audits = {who: value[0] for who, value in pair_result.items()}
    if not all(r.complete_audit_record(value) for value in audits.values()):
        raise Pending('R1 至少一方缺完整 22 项')
    if len({read_json(value[1])['session_id'] for value in pair_result.values()}) != 2:
        raise Pending('R1 会话并非独立')
    conflicts = disputes(audits)
    cross, cross_receipts = {}, {}
    if conflicts:
        for who in ('gemini','codex'):
            instruction = r2_instruction(packet,conflicts,cross.get('gemini'))
            cross[who], cross_receipts[who] = call(
                output, 'r2', who, instruction, CROSS, [binding, token(conflicts)],
                effort=LEGACY_AUDIT_EFFORT if who == 'codex' else 'high', skills=('quant-overfit-gate',),
                expected_findings=tuple(item['finding_id'] for item in conflicts))
    r.assert_scored_book(job, submission, ledger, score)
    simulations = {who: r.simulation_from_evidence(job,ledger,score,output,value,artifacts)
                   for who, value in audits.items()}
    facts = adjudicate(audits, simulations, conflicts, cross, artifacts)
    facts.update(binding=binding, score=dict(cagr=score['cagr'], mdd=score['mdd']),
                 conflicts=conflicts, codex_summary=audits['codex']['summary'],
                 r1={who: {'file': value[1].relative_to(output).as_posix(), 'sha256': digest(value[1])}
                     for who, value in pair_result.items()},
                 r2={who: {'file': path.relative_to(output).as_posix(), 'sha256': digest(path)}
                     for who, path in cross_receipts.items()})
    save_json(output / 'facts.json', facts)
    return facts


HEALTH = obj(items=array(obj(id={'type':'integer'}, observation=STRING, evidence=STRING)),
             assessments=array(obj(check=STRING, status={'type':'string','enum':['met','unmet','unknown']},
                                   basis=STRING)), summary=STRING)


def summarize_health(report, strategy, version, metrics, reference):
    if sorted(i['id'] for i in report['items']) != list(HEALTH_ITEMS):
        raise Pending('体检缺完整 16 项')
    assessments = {}
    for item in report['assessments']:
        name = item['check']
        if name in assessments or name not in PROFILE['metrics']:
            raise Pending('体检包含重复或未冻结判据')
        metric, compare, limit = PROFILE['metrics'][name]
        amount = metrics.get(metric)
        if amount is None:
            if item['status'] != 'unknown':
                raise Pending('缺关键指标时不能判为已评')
        else:
            expected = 'met' if (amount >= limit if compare == '>=' else amount <= limit) else 'unmet'
            if item['status'] != expected:
                raise Pending('体检判项与冻结指标或阈值不符')
        assessments[name] = dict(status=item['status'], basis=item['basis'])
    if assessments.keys() != PROFILE['metrics'].keys():
        raise Pending('测试预设的体检判项不完整')
    source = dict(rubric_version='1.0', profile_id=PROFILE['id'], profile_reference=reference,
                  strategy_id=strategy, strategy_version=version, assessments=assessments,
                  blocking_findings=[])
    return source


def healthcheck(job, ledger, score, facts, output, *, call=dispatch):
    if facts['status'] != 'passed' or facts['binding']['ledger_sha256'] != digest(ledger):
        raise Pending('未获双审准入或体检账本错版')
    if score.get('screening_status') != 'PASS' or token(score) != facts['binding']['score_sha256']:
        raise Pending('体检评分身份不符')
    try:
        verify_facts(job, ledger, score, output, facts)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise Pending('双审程序验签未通过，禁止体检') from exc
    for item in facts['r1'].values():
        proof = read_expected(runner().inside(output, item['file']), item['sha256'])
        if proof['binding'] != facts['binding']:
            raise Pending('体检的 R1 回执与账本不匹配')
    protocol = read_json(job / 'protocol.json')
    r = runner()
    manifest_path = job / 'official_submission.json'
    manifest = read_json(manifest_path) if manifest_path.is_file() else {
        **score.get('inputs', {}), 'equity_column': 'equity'}
    equity = read_ledger_for_health(ledger, manifest)
    initial = manifest.get('initial_capital', protocol.get('initial_capital'))
    if isinstance(initial, (int, float)) and initial>0:
        equity = r.pd.concat([r.pd.Series([initial]), equity], ignore_index=True)
    metrics = dict(net_cagr=score['cagr'], full_mdd=float((1-equity/equity.cummax()).max()))
    profile = output / 'test-profile.json'
    save_json(profile, PROFILE)
    skills = runner().SKILLS / 'quant-strategy-healthcheck'
    rubric = (skills / 'references' / 'rubric.md').read_text(encoding='utf-8')
    packet = frozen_packet(output)
    prompt = ('使用下方项目只读技能 quant-strategy-healthcheck 的完整口径。程序会调用评分脚本。'
              '本回合只读给出的证据文本，不调用终端或脚本。完成全部 16 项。缺证明确写未知。'
              'assessments 仅写测试配置列出的四条，按提供的可复算指标判定。其他判项由脚本留未知。\n'
              + rubric + '\n' + json.dumps([facts, metrics, PROFILE], ensure_ascii=False) + '\n' + packet)
    profile_digest = digest(profile)
    assessment = partial(validate_observed_output, 'health',
                         dict(strategy=protocol['strategy_id'], version=protocol['strategy_version'],
                              metrics=metrics, reference=profile_digest))

    paired = pair(output,'health',prompt,HEALTH,[facts['binding'],profile_digest],
                  skills=('quant-strategy-healthcheck',),call=call,validate=assessment)
    results = {}
    for who, (value, receipt) in paired.items():
        source = assessment(value)
        path = output / f'{who}_assessment.json'
        save_json(path, source)
        proc = subprocess.run([sys.executable,'-B',str(skills/'scripts'/'summarize.py'),str(path)],
                              encoding='utf-8',capture_output=True,check=True,timeout=45)
        results[who] = dict(receipt=digest(receipt), measurements=value['items'], results=json.loads(proc.stdout))
    save_json(output / 'health-results.json', results)
    return results


def read_ledger_for_health(ledger, manifest):
    try:
        frame, _ = ledger_rows(ledger, manifest)
        return frame[manifest.get('equity_column', 'nav')].astype(float)
    except (OSError, KeyError, ValueError, TypeError) as exc:
        raise Pending('无法按正式 V1 清单核对全期回撤') from exc


def test_mail_draft(path, payload):
    """Materialize an offline MIME draft, using only the signed test event."""
    mail = EmailMessage()
    mail['From'] = 'pipeline-test@localhost'
    mail['To'] = 'offline-recipient@localhost'
    mail['Message-ID'] = f'<{payload["event"]}@quant-pilot.invalid>'
    mail['Subject'] = f'量化研报试点测试结案 · {payload["audited_status"]}'
    mail.set_content(notification_body(payload)+'\n\n隔离试点邮件样稿。')
    atomic_text(path,mail.as_string())


def notification_body(payload):
    scores = payload['score']
    blocks = [f'独审状态为 {payload["audited_status"]}。']
    for key,label in [('cagr','扣费净年化'),('mdd','V1 最大回撤')]:
        if key in scores:
            blocks.append(f'{label} {scores[key]:.2%}。')
    for who, health in (payload.get('health') or {}).items():
        result = health.get('results',health)
        if 'possible_points' in result:
            low,high = result['possible_points']
            blocks.append(f'{who} 体检已得 {result["earned"]:g} 分，可能总分 {low:g}–{high:g}。')
        elif 'points' in result:
            blocks.append(f'{who} 体检 {result["points"]:g} 分。')
    if payload.get('explanation'):
        blocks.extend(['',payload['explanation']])
    return '\n'.join(blocks)


def compose(output, facts, health, *, call=dispatch, fallback=False):
    if facts['status'] != 'audit_rejected' and (facts['status'] != 'passed' or not health):
        raise Pending('待核或双体检未齐，不生成结案邮件')
    binding = [facts['binding'], token(facts), token(health)]
    event = token(binding)
    outbox = output / 'test_outbox'
    outbox.mkdir(exist_ok=True)
    path = outbox / f'{event}.json'
    with lease(outbox / f'{event}.lock'):
        if path.is_file():
            mail_path = path.with_suffix('.eml')
            if not mail_path.is_file():
                test_mail_draft(mail_path,read_json(path))
            return path
        advice = ''
        if not fallback:
            # Keep the verdict and numeric score out of the prose request.
            observations = {who:report.get('measurements',[]) for who,report in (health or {}).items()}
            summary_material = dict(known_evidence_gaps=facts['pending'], documented_issues=facts['hard'],
                                    observations=observations)
            body, _ = call(output,'summary','gemini',
                           '只写两句简短中文，第一句给当前证据缺口，第二句给下一步补证动作。'
                           '不要复述流程、分数、阈值、审计结论、状态或交易资格。'
                           '不要出现阿拉伯数字、百分号以及「已通过」「已准入」「已放行」「可实盘」「解除待核」「保证」等词句。'
                           '指标与状态由程序单独排版。只依据下列材料，只返回 explanation。\n'+
                           json.dumps(summary_material,ensure_ascii=False),
                           obj(explanation=STRING),binding,deadline=120)
            advice = body['explanation']
            if re.search(r'[0-9％%]|已(准入|通过)|可实盘|已放行|解除待核|保证', advice):
                raise Pending('简报新增数字或裁决，保留事实等待重试')
        lead = '程序短版' if fallback else 'Gemini 可读简报'
        save_json(path, dict(event=event, delivery='offline-test', created_at_ns=time.time_ns(), format=lead,
                             audited_status=facts['status'],
                             score=facts['score'], hard=facts['hard'], pending=facts['pending'],
                             health=health, explanation=advice))
        test_mail_draft(path.with_suffix('.eml'),read_json(path))
    return path


def compose_after_retry(output, facts, health, *, now=None, wait_seconds=1800, call=dispatch):
    """Keep mail retries separate from completed audit and health work."""
    if facts['status'] == 'passed' and not health:
        raise Pending('双体检未齐，简报窗口尚未开始')
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    binding = token([facts['binding'], token(facts), token(health)])
    path = output / f'summary-{binding[:20]}.json'
    state = read_json(path) if path.is_file() else {'ready_at': now}
    if not path.is_file():
        save_json(path,state)
    result = compose(output, facts, health, call=call, fallback=now-state['ready_at']>=wait_seconds)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=('preflight','historical'))
    parser.add_argument('--job', type=Path)
    parser.add_argument('--label', default='pilot')
    parser.add_argument('--compact', action='store_true', help='隔离测试：略去超大可选证据，保留缺项清单')
    args = parser.parse_args()
    try:
        root = pilot_path()
        if not re.fullmatch(r'[a-z0-9-]{1,32}', args.label):
            parser.error('试点标签仅允许小写、数字和连字符')
        output = root / args.label
        output.mkdir(exist_ok=True)
        if args.mode == 'preflight':
            pair(output, 'cli', '返回 status 为 READY。不要使用任何工具。', obj(status=STRING),
                 'preflight', skills=SKILL_NAMES)
        else:
            if not args.job:
                parser.error('historical 需要 --job')
            submission, ledger, score = historical_inputs(args.job)
            facts = dual_audit(args.job, submission, ledger, score, output, compact=args.compact)
            source_id = read_json(args.job/'protocol.json')['strategy_id']
            save_json(output/'candidate.json', dict(candidate_id=source_id,
                       strategy_version=read_json(args.job/'protocol.json')['strategy_version'],
                       score=facts['score'], status=facts['status'], binding=facts['binding']))
            if facts['status'] == 'passed':
                scores = healthcheck(args.job, ledger, score, facts, output)
                compose_after_retry(output, facts, scores)
            elif facts['status'] == 'audit_rejected':
                compose_after_retry(output, facts, None)
        print(output)
    except Pending as exc:
        parser.exit(2, str(exc) + '\n')


if __name__ == '__main__':
    main()

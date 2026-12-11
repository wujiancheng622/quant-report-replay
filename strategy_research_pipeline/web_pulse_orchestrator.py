"""Candidate-local v4.1 workflow. Each pulse advances at most one state.

Initialize a PDF under a dedicated --root and pass the native Windows codex.exe
with --codex. Supply independent offline data with --replay-input and bind an
custom read-only helper with --helper-sha256. Each submission is candidate-local.
Web requests live in web-requests/. The design requires its separate reading
JSON. R1, R2 and health accept an envelope containing candidate_id, phase,
contract_version, request_sha256, input_sha256, session_id and answer.
Coverage supplements use the native review-preflight receipt and relative files.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import date
from hashlib import sha256
import importlib
import importlib.machinery
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
from uuid import uuid4


KERNEL = Path(__file__).resolve().parent
REPO = KERNEL.parent
# Pin transitive bare imports as well as the directly imported kernel modules.
KERNEL_FILES = {path.stem: path for path in KERNEL.glob('*.py')
                if not path.name.startswith('test_')}
CRITICAL = (
    'document_extract', 'review_preflight', 'source_grounding', 'design_v4',
    'quant_gate', 'execution_profiles', 'account_checks', 'local_model_worker',
    'dual_pilot', 'managed_replay', 'v1_handoff', 'runner', 'simulation_gate',
)


class LocalKernel:
    def find_spec(self, fullname, path=None, target=None):
        if fullname in KERNEL_FILES:
            spec = importlib.machinery.PathFinder.find_spec(fullname, [str(KERNEL)])
            if spec is None or Path(spec.origin).resolve() != KERNEL_FILES[fullname]:
                raise ImportError(f'内核路径无效: {fullname}')
            return spec
        return None


def verify_kernel_origin():
    for name in KERNEL_FILES.keys() & sys.modules.keys():
        origin = getattr(sys.modules[name], '__file__', None)
        if not origin or Path(origin).resolve() != KERNEL_FILES[name] or KERNEL not in Path(origin).resolve().parents:
            raise ImportError(f'内核来源不匹配: {name}: {origin}')
    for name in CRITICAL:
        if name == 'runner' and name not in sys.modules and (
                os.environ.get('QUANT_DUAL_PILOT') == '1' or os.environ.get('QUANT_PILOT_GEMINI_PROVIDER') == 'web'):
            raise ImportError('短脉冲须使用独立环境，检测到旧双模型入口配置')
        module = importlib.import_module(name)
        if Path(module.__file__).resolve() != KERNEL / f'{name}.py':
            raise ImportError(f'内核来源不匹配: {name}')
    return {name: str(KERNEL_FILES[name]) for name in CRITICAL}


sys.meta_path.insert(0, LocalKernel())
# Reject preloaded aliases before importing anything that could use them.
verify_kernel_origin()

import account_checks
import design_v4 as v4
import document_extract
import dual_pilot as pilot
import execution_profiles
import managed_replay
import quant_gate
import review_preflight as market
import runner
import runtime_placement
import simulation_gate
import source_grounding
import v1_handoff as handoff
from v1_handoff import atomic_text, digest, read_json, save_json


STATE = 'pipeline_state.json'
CONFIG = 'pulse-config.json'
WORK = 'dual-design'
POLICY = 'run-model-policy.json'
RECEIPT = 'receipt.json'
STATE_LIMIT = 25
REVIEW_LIMIT = 3
IMPL_DEADLINE = 1800
MODEL_DEADLINE = 600
STOP = {'DONE', 'RECOVERY_HOLD', 'STOPPED_V1_FAIL', 'STOPPED_AUDIT_FAIL'}
SIDES = ('codex', 'gemini')
FORBIDDEN = tuple(Path(path) for path in (
    'D:/qr-preflight-20261206', 'D:/src/new_policy_test',
    'D:/CodexTasks/quant-formal-antigravity', 'D:/CodexTasks/quant-web-backup-pipeline',
))
DEFAULT_PROTECTED = (
    KERNEL / 'runtime/queue.sqlite3', REPO / 'strategy_catalog/strategies.sqlite3',
    KERNEL / 'run_dual_formal.py', KERNEL / 'pipeline_waivers.json',
)
PORT = re.compile(r'(?i)(?::|--port[ =]+|(?:port|qmt)[_" :\t=]+|\bQMT\s+)(?:8001|8003)\b')
RISK_TEXT = re.compile(r'login (?:expired|required)|authentication|unauthorized|redline|whitelist|'
                       r'白名单|隔离|isolation|sandbox|stale|deadlock|僵持|timed out', re.I)


class Hold(ValueError):
    pass


class InputError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise Hold(message)


def immutable(path, value):
    v4.immutable_json(path, value)


def strict_child(root, name, *, file=False):
    part = Path(name)
    require(not part.is_absolute() and not part.drive and '..' not in part.parts and ':' not in str(part),
            f'需要候选内相对路径: {name}')
    original = root / part
    path = original.resolve()
    require(path != root.resolve() and path.is_relative_to(root.resolve()) and path == original.absolute(),
            f'路径越界或使用链接: {name}')
    require(not file or path.is_file(), f'缺少文件: {name}')
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    init = sub.add_parser('init')
    init.add_argument('--root', type=Path, required=True)
    init.add_argument('--candidate', required=True)
    init.add_argument('--source', type=Path, required=True)
    init.add_argument('--protected', type=Path, action='append', default=[])
    init.add_argument('--helper', type=Path)
    init.add_argument('--helper-sha256')
    init.add_argument('--replay-input', type=Path, action='append', default=[])
    init.add_argument('--codex', type=Path, help='Windows native codex.exe')
    init.add_argument('--max-ticks', type=int, default=STATE_LIMIT)
    init.add_argument('--continue-after-v1-fail', action='store_true')
    pilot.model_routing.add_cli_options(init)
    for action in ('tick', 'status', 'verify-isolation', 'submit-design', 'submit-coverage-supplement',
                   'submit-r1', 'submit-r2', 'submit-health'):
        command = sub.add_parser(action)
        command.add_argument('--job', type=Path, required=True)
        if action.startswith('submit-'):
            command.add_argument('--file', type=Path, required=True,
                                 help='Design JSON, candidate-bound supplement, or web receipt envelope')
        if action == 'submit-design':
            command.add_argument('--reading-audit', type=Path, required=True)
    background = sub.add_parser('_worker', help=argparse.SUPPRESS)
    background.add_argument('job', type=Path)
    background.add_argument('attempt')
    replay = sub.add_parser('_replay', help=argparse.SUPPRESS)
    replay.add_argument('book', type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == '_worker':
            worker(safe_external(args.job), args.attempt)
            return 0
        if args.command == '_replay':
            replay_driver(safe_external(args.book), json.load(sys.stdin))
            return 0
        if args.command == 'init':
            path, state = initialize(args.root, args.candidate, args.source, protected=args.protected,
                                     helper=args.helper, helper_sha=args.helper_sha256, inputs=args.replay_input,
                                     codex=args.codex, override=args.continue_after_v1_fail,
                                     max_ticks=args.max_ticks, routing_overrides=pilot.model_routing.cli_overrides(args))
            output = dict(job=str(path), **state)
        else:
            pulse = Pulse(args.job)
            if args.command == 'status':
                output = read_json(pulse.state_file)
            else:
                files = [getattr(args, 'file', None), getattr(args, 'reading_audit', None)]
                output = pulse.operate(args.command, [path for path in files if path is not None])
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return int(output.get('state') == 'RECOVERY_HOLD'
                   or output.get('last_status') in ('NEED_WEB_DESIGN_FIX', 'NEED_INPUT_FIX'))
    except ERRORS as exc:
        print(json.dumps(dict(status='RECOVERY_HOLD', hold_reason=str(exc)), ensure_ascii=False),
              file=sys.stderr)
        return 1




def finish_approval(job, state):
    pending = pinned_value(job, state['pending'])
    design = pinned_value(job, state['proposal'])
    preflight = read_json(job / WORK / market.FILE)
    try:
        v4.finish(job, preflight, state['candidate'], pending)
    except v4.CoveragePending as exc:
        return dict(coverage_pending=True, preflight_sha256=pending['preflight_sha256'],
                    design_token=pilot.token(design), reason=str(exc), pending=state['pending'])
    return dict(approval=ref_for(job, job / WORK / v4.APPROVAL))


def replay_receipt(job, state, expected):
    book = strict_child(job, state['book'])
    validate_book_tree(book)
    protocol = handoff.check_research_freeze(book, state['candidate'])
    sealed = handoff.check_replay_seal(book, protocol)
    require(all(sealed[key] == value for key, value in expected.items() if key != 'sample_plan_sha256')
            and digest(strict_child(book, 'replay_sample_plan.json', file=True)) == expected['sample_plan_sha256'],
            '施工冻结指纹与回放实际输入不一致')
    spec = read_json(strict_child(book, 'account_evidence.json', file=True))
    names = [protocol['v1_preflight']['ledger_path'], 'account_evidence.json', 'replay_seal.json',
             *(spec[key] for key in ('fills', 'positions', 'events'))]
    path = job / 'replay-handoff.json'
    immutable(path, dict(book=state['book'], outputs=sealed_evidence(book, names)))
    return dict(receipt=ref_for(job, path))



ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, ImportError, pilot.Pending)


class Pulse:
    def __init__(self, job, *, launch=None, clock=time.time):
        self.job = safe_external(job)
        self.state_file = strict_child(self.job, STATE, file=True)
        self.launch = launch if launch is not None else worker_pid
        self.clock = clock

    def commit(self, old_version, owner, state):
        lock = read_json(self.job / 'pulse-lock.json')
        require(lock['owner'] == owner and lock['pid'] == os.getpid(), '状态锁持有者改变')
        require(read_json(self.state_file)['state_version'] == old_version, '状态版本冲突')
        state['state_version'] = old_version + 1
        put(self.state_file, state)

    def operate(self, action, paths=()):
        now = self.clock()
        with state_lease(self.job, now) as owner:
            if owner is None:
                lock_path = self.job / 'pulse-lock.json'
                try:
                    until = read_json(lock_path)['lease_expires_at']
                except FileNotFoundError:
                    until = now + 1
                return dict(status='WAIT_BG', busy_until=until)
            state = read_json(self.state_file)
            if state['state'] == 'OUTCOME_UNKNOWN' or has_unconfirmed_attempts(state):
                return dict(status='OUTCOME_UNKNOWN', active_attempts=state.get('active_attempts', {}))
            version = state['state_version']
            previous_bg = state['background']
            if previous_bg:
                attempt = strict_child(self.job, previous_bg['path'])
                exit_file = strict_child(attempt, 'exit_meta.json')
                if exit_file.is_file():
                    meta = read_json(exit_file)
                    if (meta.get('request_sha256') == previous_bg['request_sha256']
                            and meta.get('confirmed_exited') is False):
                        state.update(state='OUTCOME_UNKNOWN', hold_reason='后台进程树退出尚未确认')
                        self.commit(version, owner, state)
                        return dict(status='OUTCOME_UNKNOWN', active_attempts={})
            try:
                config = read_json(strict_child(self.job, CONFIG, file=True))
                hints(self.job, config, state)
                if action == 'tick':
                    status = self.advance(state, now)
                elif action == 'verify-isolation':
                    result = isolation(self.job, state)
                    immutable(self.job / 'isolation-receipt.json', result)
                    status = 'ISOLATION_VERIFIED'
                else:
                    status = self.submit(state, action, paths)
            except InputError as exc:
                if action == 'tick' and state['state'] != 'S2_WEB_DESIGN':
                    status = 'RECOVERY_HOLD'
                    state.update(state=status, hold_reason=str(exc))
                else:
                    status = ('NEED_WEB_DESIGN_FIX' if action in ('tick', 'submit-design')
                              else 'NEED_INPUT_FIX')
                    state['last_error'] = str(exc)
            except pilot.Retryable as exc:
                if exc.retry_after is None:
                    status = 'RECOVERY_HOLD'
                    state.update(state=status, hold_reason=str(exc))
                else:
                    state.update(resume_state=state['state'], state='COOLDOWN_WAIT', background=None,
                                 earliest_retry_ts=now + exc.retry_after, last_error=str(exc))
                    status = 'WAIT_COOLDOWN'
            except ERRORS as exc:
                state.update(state='RECOVERY_HOLD', hold_reason=str(exc))
                status = 'RECOVERY_HOLD'
            state['last_status'] = status
            self.commit(version, owner, state)
            if state['background'] and previous_bg != state['background'] and status == 'WAIT_BG':
                try:
                    self.launch(self.job, state['background']['path'])
                except (OSError, ValueError) as exc:
                    state.update(state='RECOVERY_HOLD', hold_reason=f'后台启动失败: {exc}',
                                 last_status='RECOVERY_HOLD')
                    self.commit(version + 1, owner, state)
            return state

    def schedule(self, state, phase, binding, instruction, schema, now, *, deadline=MODEL_DEADLINE):
        attempt = strict_child(self.job, f'attempts/{phase}-{uuid4().hex}')
        attempt.mkdir()
        relative = attempt.relative_to(self.job).as_posix()
        workspace = state['book'] if phase == 'replay' else f'{relative}/workspace'
        strict_child(self.job, workspace).mkdir(exist_ok=True)
        request = dict(phase=phase, workspace=workspace, binding=binding, instruction=instruction,
                       schema=schema, deadline=deadline)
        immutable(attempt / 'request.json', request)
        state['background'] = dict(path=relative, request_sha256=digest(attempt / 'request.json'))
        state['busy_until'] = now + deadline + 30
        state.pop('last_error', None)
        return 'WAIT_BG'

    def collect(self, state, now):
        job = self.job
        active = state['background']
        attempt = strict_child(job, active['path'])
        request = pilot.read_expected(strict_child(attempt, 'request.json', file=True), active['request_sha256'])
        exit_file = strict_child(attempt, 'exit_meta.json')
        started = strict_child(attempt, 'started.json')
        if started.exists():
            process = read_json(started)
            require(process['request_sha256'] == active['request_sha256'], '后台进程归属错配')
        else:
            process = None
        if not exit_file.exists():
            require(now <= state['busy_until'], f'{request["phase"]} 后台僵持或缺退出回执')
            if process and not live_pid(process['pid']):
                raise Hold(f'{request["phase"]} 后台异常退出，缺 exit_meta')
            return None
        require(process is not None, '后台回执缺进程身份')
        meta = read_json(exit_file)
        require(meta['request_sha256'] == active['request_sha256'] and meta['phase'] == request['phase']
                and meta['workspace'] == request['workspace'] and type(meta['returncode']) is int,
                '退出回执与冻结后台请求不一致')
        streams = [strict_child(attempt, name, file=True) for name in ('stdout.txt', 'stderr.txt')]
        require(all(path.stat().st_size <= 16 * 1024 * 1024 for path in streams),
                '后台原始流超过短脉冲回收容量')
        raw, errors = [path.read_bytes() for path in streams]
        require(meta['stdout_sha256'] == digest_bytes(raw) and meta['stderr_sha256'] == digest_bytes(errors),
                '后台原始流指纹不符')
        status = diagnostic_status(meta, raw.decode('utf-8', 'replace'), errors.decode('utf-8', 'replace'),
                                   request['phase'])
        state['background'] = None
        if status == 'busy':
            state['background_busy'] = ref_for(job, exit_file)
            state['busy_until'] = now + 5
            return None
        state['isolation_runs'].append(ref_for(job, exit_file))
        return request, attempt, raw, errors, meta

    def advance(self, state, now):
        job = self.job
        stage = state['state']
        if stage in STOP:
            return stage
        if stage == 'COOLDOWN_WAIT':
            if now < state['earliest_retry_ts']:
                return 'WAIT_COOLDOWN'
            state['state'] = state.pop('resume_state')
            state.pop('earliest_retry_ts', None)
            return 'RETRY_READY'
        state['tick_count'] += 1
        require(state['tick_count'] <= state['max_ticks'], '短脉冲 tick_count 超限')
        if state.get('background_busy'):
            if now < state['busy_until']:
                return 'WAIT_BG'
            pinned_value(job, state.pop('background_busy'))
        if state['background']:
            outcome = self.collect(state, now)
            return self.completed(state, *outcome) if outcome else 'WAIT_BG'
        revision = state['revision']
        work = job / WORK
        if stage == 'S1_INIT':
            self.ask_design(state)
            return 'NEED_WEB_DESIGN'
        if stage == 'S2_WEB_DESIGN':
            if not all((job / name).exists() for name in (f'design_{revision}.json',
                                                          f'source_reading_audit_r{revision}.json')):
                return 'NEED_WEB_DESIGN'
            return self.accept_design(state)
        if stage == 'S3_WAIT_REVIEW' and 'pending' not in state:
            design, prior, binding, _ = self.review_context(state)
            previous = self.previous_design(prior)
            changed = sorted(key for key in design.keys() | previous.keys() if design.get(key) != previous.get(key))
            feedback = v4.INCREMENTAL_REVIEW + '\n' if previous else ''
            instruction = (feedback + v4.V41_REVIEW + '\n'
                           + (job / 'source.txt').read_text(encoding='utf-8-sig') + '\n'
                           + json.dumps(dict(design=design, prior=prior, previous=previous, changed=changed),
                                        ensure_ascii=False))
            return self.schedule(state, f'review-{revision}', binding, instruction,
                                 pilot.CONTRACT_V4_1_REVIEW, now)
        if stage == 'S4_WAIT_ARBITRATION':
            seed = pinned_value(job, state['provisional'])
            binding = v4.arbitration_binding(seed['binding'], seed['review_sha256'], seed['needs_arbitration'])
            text = (v4.ARBITRATION_PROMPT + '\n' + (job / 'source.txt').read_text(encoding='utf-8-sig')
                    + '\n' + json.dumps([pinned_value(job, state['proposal']), seed['needs_arbitration']],
                                        ensure_ascii=False))
            return self.schedule(state, f'arbitrate-{revision}', binding, text,
                                 pilot.CONTRACT_V4_1_ARBITRATION, now)
        if stage in ('S3_WAIT_REVIEW', 'S4_DATA_RETRY_HOLD'):
            if stage == 'S4_DATA_RETRY_HOLD':
                if 'supplement' not in state:
                    return 'NEED_COVERAGE_SUPPLEMENT'
                pinned_value(job, state['supplement'])
            return self.schedule(state, 'approve', state['pending'], '', {}, now)
        if stage == 'S5_WAIT_IMPL':
            if 'implementation' not in state:
                return self.schedule(state, 'implement', state['approval'], replay_prompt(job),
                                     IMPLEMENT_SCHEMA, now, deadline=IMPL_DEADLINE)
            inputs = pinned_value(job, state['implementation'])
            return self.schedule(state, 'replay', inputs, '', {}, now, deadline=IMPL_DEADLINE)
        if stage == 'S6_V1_AND_GUARDS':
            return self.schedule(state, 'score', state['replay'], '', {}, now, deadline=IMPL_DEADLINE)
        if stage in ('S7_WAIT_R1', 'S8_WAIT_R2'):
            return self.audit_step(state, now)
        if stage == 'S9_WAIT_HEALTH':
            if 'health' not in state:
                return 'NEED_WEB_HEALTH'
            state['state'] = 'S10_VERIFY_ISOLATION'
            return 'VERIFY_ISOLATION'
        require(stage == 'S10_VERIFY_ISOLATION', f'未知调度状态: {stage}')
        proof = isolation(job, state)
        immutable(job / 'isolation-receipt.json', proof)
        health = pinned_value(job, state['health'])
        audit = pinned_value(job, state['audit_status'])
        immutable(job / 'final_report.json', dict(
            candidate_id=job.name, v1=state['v1'], audit=state['audit_status'],
            r2_verdict=audit['r2_verdict'], late_p0=audit['late_p0'],
            health=state['health'], isolation=ref_for(job, job / 'isolation-receipt.json'),
            conclusion=health['status'], run_role=('OFFICIAL_MAIN' if health['status'] == 'PUBLISHABLE'
                                                   else 'DIAGNOSTIC_ONLY')))
        state['state'] = 'DONE'
        return 'DONE'

    def ask_design(self, state, prior_ref=None):
        job, rev = self.job, state['revision']
        markdown = (job / 'document/document.md').read_text(encoding='utf-8-sig')
        total, sections = reading_sections(markdown)
        binding = dict(document_md_sha256=digest(job / 'document/document.md'),
                       preflight_sha256=digest(job / WORK / market.FILE), prior_resolution_ref=prior_ref)
        prior = pinned_value(job, prior_ref) if prior_ref else {}
        instruction = ('逐行阅读以下完整原文，按 v4.1 合同提交设计与独立阅读凭证。复审需逐项填写 revision_changelog。\n'
                       + json.dumps(dict(total_lines=total, sections_read=sections, prior=prior,
                                         previous=self.previous_design(prior),
                                         preflight=read_json(job / WORK / market.FILE),
                                         execution_profile=execution_profiles.standard_profile(),
                                         data_capabilities=(read_json(KERNEL / 'data_source_capability_profile.json').get('domains') if (KERNEL / 'data_source_capability_profile.json').is_file() else {})),
                                    ensure_ascii=False) + '\n' + markdown)
        state.update(state='S2_WEB_DESIGN', design_request=website_request(
            job, f'design-{rev}', binding, instruction, pilot.CONTRACT_V4_1_DESIGN))

    def previous_design(self, prior):
        if not prior:
            return {}
        return pinned_value(self.job, dict(path=f"{WORK}/{prior['proposal_path']}",
                                           sha256=prior['proposal_sha256']))

    def accept_design(self, state):
        job, rev = self.job, state['revision']
        request = pinned_value(job, state['design_request'])
        try:
            design, proof = read_design_receipt(job, rev, request)
        except pilot.RecoveryHold:
            raise
        except ERRORS as exc:
            raise InputError(str(exc)) from exc
        proposal = job / WORK / f'proposal-{rev}.json'
        immutable(proposal, design)
        receipt = job / WORK / f'design-{rev}-web-receipt.json'
        immutable(receipt, dict(proof, request=state['design_request'],
                                proposal_sha256=digest(proposal)))
        state.update(state='S3_WAIT_REVIEW', proposal=ref_for(job, proposal), draft=ref_for(job, receipt))
        state.pop('last_error', None)
        return 'DESIGN_ACCEPTED'

    def review_context(self, state):
        job = self.job
        design = pinned_value(job, state['proposal'])
        request = pinned_value(job, state['design_request'])
        try:
            _, receipt = read_design_receipt(job, state['revision'], request)
        except ERRORS as exc:
            raise Hold(f'已接收的设计稿无法复核: {exc}') from exc
        stored = pinned_value(job, state['draft'])
        require(all(stored[k] == value for k, value in receipt.items()), '设计稿或阅读凭证已改变')
        prior_file = request['binding']['prior_resolution_ref']
        prior_ref = None
        prior = {}
        if prior_file is not None:
            prior = pinned_value(job, prior_file)
            prior_ref = dict(path=Path(prior_file['path']).name, sha256=prior_file['sha256'])
        waivers, waiver_sha = v4.current_waivers()
        policy = read_json(job / 'execution_data_policy.json')
        auction = policy['opening_auction_price']['blocking_allowed']
        binding = v4.v41_binding(digest(job / 'source.pdf'), design, prior_ref, waiver_sha, auction)
        return design, prior, binding, v4.v41_validation(v4.pages_for(job), design, prior, waivers, auction)


    def completed(self, state, request, attempt, raw, errors, meta):
        job = self.job
        phase = request['phase']
        if phase in ('approve', 'score', 'replay'):
            result = meta['output']
            require(isinstance(result, dict), f'{phase} 缺结构化完成回执')
            if phase == 'approve':
                if result.get('coverage_pending'):
                    state.update(state='S4_DATA_RETRY_HOLD', coverage=result, last_error=result['reason'])
                    state.pop('supplement', None)
                    return 'NEED_COVERAGE_SUPPLEMENT'
                state.update(state='S5_WAIT_IMPL', approval=result['approval'])
                return 'APPROVED'
            if phase == 'replay':
                state.update(state='S6_V1_AND_GUARDS', replay=result['receipt'])
                return 'REPLAY_READY'
            state['v1'] = result
            if result['verdict'] != 'PASS' and not state['workflow_test_override']:
                state['state'] = 'STOPPED_V1_FAIL'
                return state['state']
            state.update(state='S7_WAIT_R1', audits={}, cross={})
            packet = self.packet(state)
            state['audit_binding'] = dict(candidate_id=job.name, packet_sha256=result['packet']['sha256'],
                                          ledger_sha256=result['ledger']['sha256'],
                                          score_sha256=result['score']['sha256'])
            state['r1_request'] = website_request(job, 'r1', state['audit_binding'], packet, runner.AUDIT_SCHEMA)
            return 'NEED_WEB_R1'

        receipt = model_receipt(job, request, attempt, raw, errors)
        answer, signature = confirmed_model_response(job, request, receipt)
        if phase.startswith(('review-', 'arbitrate-')):
            return self.resolve(state, phase, receipt, answer, signature)
        if phase == 'implement':
            require(answer['status'] == 'replay_ready', f'施工待核: {answer["reason"]}')
            prepared = meta['output']
            require(prepared['book'] == request['workspace'], '施工工作区与请求不一致')
            state.update({key: prepared[key] for key in ('book', 'book_inputs', 's5_baseline')})
            book = strict_child(job, state['book'])
            validate_book_tree(book)
            protocol = pinned_value(job, dict(path='protocol.json', sha256=state['book_inputs']['protocol.json']))
            require(not (book / 'ledger.csv').exists(), '施工阶段提前生成正式账本')
            manifest = read_json(strict_child(book, 'replay_inputs.json', file=True))
            for name in [*manifest['files'], manifest['entrypoint']]:
                strict_child(book, name, file=True)
            frozen = handoff.replay_fingerprints(book, protocol)
            frozen['sample_plan_sha256'] = digest(strict_child(book, 'replay_sample_plan.json', file=True))
            path = attempt / 'implementation.json'
            immutable(path, frozen)
            state['implementation'] = ref_for(job, path)
            return 'IMPLEMENTATION_READY'
        require(phase in ('r1', 'r2'), f'未知后台阶段: {phase}')
        self.check_audit_answer(state, phase, answer)
        key = 'audits' if phase == 'r1' else 'cross'
        state[key]['codex'] = dict(
            **ref_for(job, receipt), binding=request['binding'],
            session=read_json(receipt)['session_id'])
        return f'{phase.upper()}_CODEX_ACCEPTED'

    def resolve(self, state, phase, receipt, answer, signature):
        job, revision = self.job, state['revision']
        work = job / WORK
        design, _, binding, validation = self.review_context(state)
        resolution = work / f'review-resolution-{revision}.json'
        proposal = strict_child(job, state['proposal']['path'], file=True)
        arbitration = None
        review_path = receipt.relative_to(work).as_posix()
        review_sha = digest(receipt)
        if phase.startswith('arbitrate-'):
            seed = pinned_value(job, state['provisional'])
            review_path, review_sha = seed['review_receipt'], seed['review_sha256']
            review, _ = v4.confirmed_response(job, f'review-{revision}', review_path, review_sha,
                                              pilot.CONTRACT_V4_1_REVIEW, binding)
            verdict = v4.resolve_review(review, **validation, arbitration=answer)
            arbitration = dict(path=receipt.relative_to(work).as_posix(), sha256=digest(receipt),
                               request_sha256=signature, answer=answer)
        else:
            # The v4.1 resolver runs quant_gate for each finding, then applies
            # source grounding, signed waivers, prior findings and arbitration rules.
            verdict = v4.resolve_review(answer, **validation)
        decision = quant_gate.decision_for(verdict)
        require(verdict['decision'] == decision, '量化门禁和 v4.1 裁决不一致')
        bindings = dict(**v4.V41, prior_resolution_ref=binding[3], arbitration_receipt=arbitration,
                        waivers_sha256=binding[4], waived_findings=verdict['waived'])
        info = dict(binding=binding, review_phase=f'review-{revision}', review_sha256=review_sha,
                    review_receipt=review_path, proposal_path=proposal.name, proposal_sha256=digest(proposal),
                    auction_blocking_allowed=binding[-1])
        record = dict(verdict, **info, **bindings)
        if arbitration is None:
            immutable(resolution, record)
        else:
            require(read_json(resolution) in (seed, record), '仲裁前固定决议已改变')
            put(resolution, record)
            state.pop('provisional')
        resolution_ref = ref_for(job, resolution)
        if verdict['blockers']:
            require(decision == 'RETURN', '有阻断项的设计不能进入仲裁')
            v4.reconstruct_v41(job, dict(path=resolution.name, sha256=resolution_ref['sha256']),
                               revision, validation['waivers'], binding[4])
            require(revision + 1 < REVIEW_LIMIT, '已用尽 3 轮正式设计评审')
            state['revision'] += 1
            self.ask_design(state, resolution_ref)
            return 'NEED_WEB_DESIGN'
        if decision == 'NEEDS_ARBITRATION':
            require(arbitration is None and verdict['needs_arbitration'], '仲裁轮次或范围无效')
            snapshot_path = work / f'review-pre-arbitration-{revision}.json'
            immutable(snapshot_path, record)
            state.update(state='S4_WAIT_ARBITRATION', provisional=ref_for(job, snapshot_path))
            return 'NEED_ARBITRATION'
        require(decision in ('APPROVE', 'APPROVE_WITH_CAVEATS'), '未知评审结论')
        pending = dict(**bindings, source_sha256=binding[0], preflight_sha256=digest(work / market.FILE),
                       design_receipt=Path(state['draft']['path']).name, revisions=revision,
                       resolution_path=resolution.name, resolution_sha256=resolution_ref['sha256'],
                       **{key: info[key] for key in ('review_phase', 'review_sha256', 'review_receipt',
                                                      'proposal_path', 'proposal_sha256')})
        v4.signed_review(job, pending, design)
        path = work / v4.PENDING
        immutable(path, pending)
        state.update(state='S3_WAIT_REVIEW', pending=ref_for(job, path), resolution=resolution_ref)
        return 'SIGNED_APPROVAL_PENDING'

    def packet(self, state):
        path = strict_child(self.job, state['v1']['packet']['path'], file=True)
        require(digest(path) == state['v1']['packet']['sha256'], 'R1 盲审包指纹改变')
        return path.read_bytes().decode('utf-8')

    def artifacts(self, state):
        records = pinned_value(self.job, state['v1']['audit_receipt'])
        return {item['artifact']: item['coverage'] for item in records}

    def check_audit_answer(self, state, phase, answer):
        job = self.job
        artifacts = self.artifacts(state)
        if phase == 'r1':
            check_schema(answer, runner.AUDIT_SCHEMA)
            if not runner.complete_audit_record(answer):
                raise InputError('R1 必须包含 QG-01 至 QG-22 及完整可核数值')
            for row in [*answer['checks'], answer['validation_timeline']]:
                if not simulation_gate.has_reference(row, artifacts):
                    raise InputError('R1 条目或时间线缺盲审包内可定位引用')
        else:
            check_schema(answer, pilot.CROSS)
            conflicts = pinned_value(job, state['disputes'])
            if len(pilot.verified_cross(answer, conflicts, artifacts)) != len(conflicts):
                raise InputError('R2 缺可定位的逐项质证')
            if not all(row['evidence'].strip() and simulation_gate.has_reference(row, artifacts)
                       for row in answer['late_p0']):
                raise InputError('R2 新 P0 缺可定位的已冻结依据')

    def audit_answer(self, state, phase, who):
        job = self.job
        ref = state['audits' if phase == 'r1' else 'cross'][who]
        if who == 'gemini':
            return pinned_value(job, ref)['answer']
        path = strict_child(job, ref['path'], file=True)
        schema = runner.AUDIT_SCHEMA if phase == 'r1' else pilot.CROSS
        return v4.confirmed_response(job, phase, path.relative_to(job / WORK).as_posix(),
                                     ref['sha256'], schema, ref['binding'])[0]

    def audit_step(self, state, now):
        job = self.job
        packet = self.packet(state)
        phase = 'r1' if state['state'] == 'S7_WAIT_R1' else 'r2'
        binding = state['audit_binding']
        if phase == 'r1':
            if 'codex' not in state['audits']:
                return self.schedule(state, 'r1', binding, packet, runner.AUDIT_SCHEMA, now)
            if 'gemini' not in state['audits']:
                return 'NEED_WEB_R1'
            require(state['audits']['codex']['session'] != state['audits']['gemini']['session'],
                    'R1 缺独立会话')
            audits = {side: self.audit_answer(state, 'r1', side) for side in SIDES}
            disputes = pilot.disputes(audits)
            path = job / 'dual-audit/disputes.json'
            immutable(path, disputes)
            state.update(state='S8_WAIT_R2', disputes=ref_for(job, path))
            if disputes:
                state['r2_request'] = website_request(job, 'r2', [binding, pilot.token(disputes)],
                                                      pilot.r2_instruction(packet, disputes), pilot.CROSS)
            return 'R1_ACCEPTED'

        disputes = pinned_value(job, state['disputes'])
        if disputes:
            if 'gemini' not in state['cross']:
                return 'NEED_WEB_R2'
            if 'codex' not in state['cross']:
                gemini = self.audit_answer(state, 'r2', 'gemini')
                return self.schedule(state, 'r2', [binding, pilot.token(disputes)],
                                     pilot.r2_instruction(packet, disputes, gemini), pilot.CROSS, now)
            require(state['cross']['codex']['session'] != state['cross']['gemini']['session'],
                    'R2 缺独立会话')
        score = pinned_value(job, state['v1']['score'])
        ledger = strict_child(job, state['v1']['ledger']['path'], file=True)
        require(digest(ledger) == binding['ledger_sha256'], '审计账本指纹改变')
        artifacts = self.artifacts(state)
        audits = {side: self.audit_answer(state, 'r1', side) for side in SIDES}
        cross = {side: self.audit_answer(state, 'r2', side) for side in SIDES} if disputes else {}
        simulations = {who: runner.simulation_from_evidence(job, ledger, score, job / 'dual-audit',
                                                           answer, artifacts) for who, answer in audits.items()}
        facts = pilot.adjudicate(audits, simulations, disputes, cross, artifacts)
        explicit_fail = any(item.get('verdict') == 'FAIL' for item in state['cross'].values())
        findings = [item for answer in cross.values() for item in answer['late_p0']]
        audit_failed = explicit_fail or bool(findings) or facts['status'] != 'passed'
        facts.update(r2_verdict='FAIL' if audit_failed else 'PASS', late_p0=findings,
                     binding=binding, r1=state['audits'], r2=state['cross'])
        path = job / 'dual-audit/facts.json'
        immutable(path, facts)
        state['audit_status'] = ref_for(job, path)
        if audit_failed and not state['workflow_test_override']:
            state['state'] = 'STOPPED_AUDIT_FAIL'
            immutable(job / 'final_report.json', dict(candidate_id=job.name, v1=state['v1'],
                      audit=state['audit_status'], r2_verdict='FAIL', conclusion='NOT_PUBLISHABLE'))
            return state['state']
        state['state'] = 'S9_WAIT_HEALTH'
        state['health_request'] = website_request(
            job, 'health', dict(audit=state['audit_status'], score=state['v1']['score']),
            '按冻结账本给出 16 项体检。缺独立实测时标 unknown。\n'
            + json.dumps([facts, score, health_groups(), pilot.PROFILE], ensure_ascii=False) + '\n' + packet,
            pilot.HEALTH)
        return 'NEED_WEB_HEALTH'

    def submit(self, state, action, paths):
        job = self.job
        expected = dict(**{'submit-design': 'S2_WEB_DESIGN', 'submit-coverage-supplement': 'S4_DATA_RETRY_HOLD',
                           'submit-r1': 'S7_WAIT_R1', 'submit-r2': 'S8_WAIT_R2', 'submit-health': 'S9_WAIT_HEALTH'})
        if state['state'] != expected[action]:
            raise InputError(f'当前状态 {state["state"]} 不接收 {action}')
        if action == 'submit-coverage-supplement' and state['background']:
            raise InputError('已在核验覆盖补证')
        try:
            if action == 'submit-design':
                revision = state['revision']
                for source, name in zip(paths, (f'design_{revision}.json', f'source_reading_audit_r{revision}.json'),
                                        strict=True):
                    data, _ = read_payload(safe_external(source))
                    text_bytes(strict_child(job, name), data)
                return self.accept_design(state)
            _, supplied = read_payload(safe_external(paths[0]))
            if action == 'submit-coverage-supplement':
                return self.supplement(state, supplied)
            return self.accept_web(state, action.removeprefix('submit-'), supplied)
        except (pilot.RecoveryHold, Hold):
            raise
        except ERRORS as exc:
            raise InputError(str(exc)) from exc

    def supplement(self, state, supplied):
        job = self.job
        current = state['coverage']
        pending = pinned_value(job, state['pending'])
        require(digest(job / WORK / market.FILE) == pending['preflight_sha256'], '补证前首审核证变更')
        for key in ('preflight_sha256', 'design_token'):
            if supplied.get(key) != current[key]:
                raise InputError(f'覆盖补证绑定不一致: {key}')
        design = pinned_value(job, state['proposal'])
        record = read_json(job / WORK / market.FILE)
        sessions, _ = market.replay_calendar(job, supplied, record)
        required = market.coverage_requirements(design, record)
        market.supplement_days(job, supplied, sessions, required)
        path = strict_child(job, market.SUPPLEMENT)
        previous = path.read_bytes() if path.exists() else None
        put(path, supplied)
        try:
            windows = market.formal_windows(job, record, design, current['design_token'])
            if windows['formal_replay_window'] is None:
                raise InputError(windows['reason'])
            v4.protocol_for(job, design, dict(pending, **{
                'formal_replay_window': windows['formal_replay_window'], 'runtime_guards': [],
                'execution_profile_id': execution_profiles.PROFILE_ID,
                'execution_profile_sha256': execution_profiles.EXECUTION_PROFILE_SHA256,
            }), state['candidate'])
        except ERRORS:
            if previous is None:
                path.unlink()
            else:
                text_bytes(path, previous)
            raise
        state['supplement'] = ref_for(job, path)
        return 'COVERAGE_SUPPLEMENT_ACCEPTED'

    def accept_web(self, state, phase, supplied):
        job = self.job
        key = f'{phase}_request'
        if key not in state:
            raise InputError(f'{phase} 没有已冻结请求')
        ref = state[key]
        request = pinned_value(job, ref)
        for name, expected in dict(candidate_id=job.name, phase=phase, request_sha256=ref['sha256'],
                                   input_sha256=request['input_sha256'], contract_version='v4.1').items():
            if supplied.get(name) != expected:
                raise InputError(f'网页回执绑定不一致: {name}')
        session = supplied.get('session_id')
        if not isinstance(session, str) or not session.strip():
            raise InputError('网页回执缺会话身份')
        answer = supplied['answer']
        if phase == 'health':
            facts = pinned_value(job, state['audit_status'])
            publishable = (not state['workflow_test_override'] and state['v1']['verdict'] == 'PASS'
                           and facts['status'] == 'passed' and facts['r2_verdict'] == 'PASS')
            try:
                result = health_result(answer, read_json(job / 'protocol.json'),
                                       pinned_value(job, state['v1']['score']),
                                       state['frozen']['health-profile.json'], publishable)
            except Hold as exc:
                raise InputError(str(exc)) from exc
            receipt = job / 'dual-audit/health-web-receipt.json'
            immutable(receipt, supplied)
            path = job / 'dual-audit/health-results.json'
            immutable(path, dict(result, receipt=ref_for(job, receipt)))
            state['health'] = ref_for(job, path)
            return 'HEALTH_ACCEPTED'
        self.check_audit_answer(state, phase, answer)
        verdict = supplied.get('verdict', 'PASS')
        if verdict not in ('PASS', 'FAIL') or phase == 'r1' and verdict != 'PASS':
            raise InputError('网页判定枚举无效')
        path = job / 'dual-audit' / f'{phase}-web-receipt.json'
        immutable(path, supplied)
        state['audits' if phase == 'r1' else 'cross']['gemini'] = dict(
            **ref_for(job, path), session=session, verdict=verdict)
        return f'{phase.upper()}_WEB_ACCEPTED'




IMPLEMENT_SCHEMA = pilot.obj(status={'type': 'string', 'enum': ['replay_ready', 'blocked']},
                             reason=pilot.STRING)


def worker(job, relative):
    attempt = strict_child(job, relative)
    request_path = strict_child(attempt, 'request.json', file=True)
    request_sha = digest(request_path)
    request = read_json(request_path)
    phase = request['phase']
    immutable(attempt / 'started.json', dict(pid=os.getpid(), request_sha256=request_sha))
    streams = [attempt / 'stdout.txt', attempt / 'stderr.txt']
    for path in streams:
        path.touch(exist_ok=False)
    code, error, output, command = 1, '', None, None
    confirmed_exited = True
    workspace = strict_child(job, request['workspace'])
    try:
        state = read_json(job / STATE)
        config = read_json(job / CONFIG)
        require(state['background'] == dict(path=relative, request_sha256=request_sha), '后台任务与状态不匹配')
        isolation(job, state, closing=False)
        if phase == 'implement':
            require(request['binding'] == state['approval'], '施工请求缺候选的签名批准')
            output = replay_workspace(job, state, config, workspace)
            state.update(output)
        environment = filtered_env(job, workspace)
        if phase == 'approve':
            output = finish_approval(job, state)
            code = 0
        elif phase == 'score':
            output = score_book(job, state)
            code = 0
        else:
            require(os.name == 'nt' and config['codex'], '缺 Windows 原生 Codex 可执行文件或隔离运行时')
            executable = safe_external(config['codex'])
            require(executable.is_file() and executable.suffix.lower() == '.exe',
                    'Codex 隔离运行时须为原生 exe')
            if phase in ('implement', 'replay'):
                require(sealed_evidence(workspace, state['book_inputs']) == state['book_inputs'],
                        'S5 冻结输入被修改')
            if phase == 'replay':
                command = [str(executable), 'sandbox', *sandbox_options(), '-C', str(workspace),
                           '--', sys.executable, '-I', '-B', str(Path(__file__).resolve()), '_replay',
                           str(workspace)]
                wire = json.dumps(request['binding'], ensure_ascii=True)
            else:
                schema = attempt / 'schema.json'
                immutable(schema, strict_codex_schema(request['schema']))
                policy = pilot.run_model_policy(job)
                model, effort = model_role(policy, phase)
                command = model_command(str(executable), workspace, schema, model,
                                        effort, phase == 'implement')
                wire = request['instruction']
            with streams[0].open('wb') as stdout, streams[1].open('wb') as stderr:
                owned = runtime_placement.OwnedProcess(
                    command, lambda pid, created: immutable(
                        attempt / 'process.json', dict(pid=pid, creation_time=created, request_sha256=request_sha)),
                    cwd=workspace, env=environment, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                try:
                    owned.process.communicate(wire.encode(), timeout=request['deadline'])
                    code = owned.process.returncode
                finally:
                    if not owned.cleanup():
                        raise runtime_placement.OutcomeUnknown('后台进程树退出尚未确认')
            if phase == 'replay' and code == 0:
                output = replay_receipt(job, state, request['binding'])
        isolation(job, state, closing=False)
        if phase in ('implement', 'replay'):
            require(sealed_evidence(workspace, state['book_inputs']) == state['book_inputs'],
                    '后台退出后 S5 冻结输入被修改')
    except runtime_placement.OutcomeUnknown as exc:
        confirmed_exited, code, error = False, 1, str(exc)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, pilot.Pending,
            subprocess.SubprocessError) as exc:
        code, error = 1, f'{type(exc).__name__}: {exc}'
    put(attempt / 'exit_meta.json', dict(
        request_sha256=request_sha, phase=phase, returncode=code, reason=error, confirmed_exited=confirmed_exited,
        stdout_sha256=digest(streams[0]), stderr_sha256=digest(streams[1]),
        workspace=request['workspace'], mail='disabled', network='disabled',
        allowlist=[request['workspace']], allowed_data_port=8002, output=output,
        mode=phase_mode(phase), command_sha256=pilot.token(command),
    ))


def health_groups():
    return {
        1: ('cagr_floor', 'cagr_target'), 2: ('drawdown_budget', 'drawdown_target'),
        3: ('calmar_floor', 'calmar_target'), 4: ('sharpe_floor',), 5: ('sortino_floor',),
        6: (), 7: (), 8: (), 9: ('annual_positive', 'annual_concentration'),
        10: ('regime_excess', 'regime_risk'), 11: ('oos_excess', 'oos_retention_risk'),
        12: ('neighbors_return', 'neighbors_risk'), 13: ('stressed_net_return', 'break_even_cost'),
        14: ('turnover_normal', 'turnover_tail'), 15: ('excess_absolute', 'excess_risk_matched'),
        16: ('perturbation_return', 'perturbation_drawdown', 'liquidity_participation', 'capacity_fills'),
    }


def convert_health(items=None, assessments=None):
    """Convert explicit item assessments or project rubric keys onto the 16 observations.

    Rubric-only checks in item 16 belong to the rubric's supplemental evidence.
    Numerical-only observations (PF, win/loss, losing streak) stay narrative.
    """
    groups = health_groups()
    keys = {key for group in groups.values() for key in group}
    require((items is None) != (assessments is None), '提供一种体检投影作为输入')
    if items is not None:
        require(sorted(item['id'] for item in items) == list(groups), '需要完整且唯一的 16 项体检')
        for item in items:
            require(set(item.get('assessments', {})) <= set(groups[item['id']]), '体检判项所在分组不符')
        assessments = {key: value for item in items for key, value in item.get('assessments', {}).items()}
    require(assessments.keys() <= keys, '未知体检判据')
    checks = {key: assessments.get(key, dict(status='unknown', basis='缺独立实测依据')) for key in sorted(keys)}
    for name, check in checks.items():
        require(set(check) == {'status', 'basis'} and check['status'] in ('met', 'unmet', 'unknown')
                and isinstance(check['basis'], str) and bool(check['basis'].strip()), f'{name} 判定或依据无效')
    for low, high in (('cagr_floor', 'cagr_target'), ('drawdown_budget', 'drawdown_target'),
                      ('calmar_floor', 'calmar_target')):
        require(not (checks[low]['status'] == 'unmet' and checks[high]['status'] == 'met'),
                f'体检判项矛盾: {low}, {high}')
    if items is not None:
        return checks
    return [dict(id=number, assessments={key: checks[key] for key in group})
            for number, group in groups.items()]


def health_result(report, protocol, score, profile_ref, publishable):
    check_schema(report, pilot.HEALTH)
    require(sorted(item['id'] for item in report['items']) == list(range(1, 17)) and
            all(item['evidence'].strip() and item['observation'].strip() for item in report['items']),
            '需要带可读观测和证据的完整 16 项体检')
    rows = {row['check']: dict(status=row['status'], basis=row['basis']) for row in report['assessments']}
    require(len(rows) == len(report['assessments']), '体检判据重复')
    # Only pre-frozen, program-measured metrics can carry a judgment.
    proven = pilot.PROFILE['metrics']
    metrics = dict(net_cagr=score.get('cagr'), full_mdd=score.get('mdd'))
    for name, assessment in rows.items():
        if name not in proven:
            require(assessment['status'] == 'unknown', f'{name} 缺独立实测证据')
            continue
        metric, op, threshold = proven[name]
        value = metrics[metric]
        expected = ('unknown' if value is None else
                    'met' if (value >= threshold if op == '>=' else value <= threshold) else 'unmet')
        require(assessment['status'] == expected, f'{name} 与冻结阈值或实测数值不一致')
    checks = convert_health(items=[
        dict(id=number, assessments={key: rows[key] for key in group if key in rows})
        for number, group in health_groups().items()
    ])
    require(rows.keys() <= checks.keys(), '未知体检判据')
    for name, (metric, op, threshold) in proven.items():
        value = metrics[metric]
        if value is not None:
            passed = value >= threshold if op == '>=' else value <= threshold
            checks[name] = dict(status='met' if passed else 'unmet',
                                basis=f'V1-R6 {metric}={value}; {op} {threshold}')
    convert_health(assessments=checks)
    return dict(rubric_version='1.0', profile_id=pilot.PROFILE['id'], profile_reference=profile_ref,
                strategy_id=protocol['strategy_id'], strategy_version=protocol['strategy_version'],
                assessments=checks, blocking_findings=[], measurements=report['items'],
                summary=report['summary'], status='PUBLISHABLE' if publishable else 'NOT_PUBLISHABLE')


def replay_prompt(job):
    protocol = read_json(job / 'protocol.json')
    return (
        'Implement the frozen protocol using only this working directory and the pinned offline data under inputs/ and review-preflight/. The verified S4 coverage index is at review-preflight/coverage-supplement.json (when present) and the frozen cn_daily_standard_v1 execution profile is at execution_profile.json (and verified column/unit manifest at review-preflight/data_schema_manifest.json when present). Do NOT block merely because coverage_pending or runtime_guards is empty—S4 already approved formal_replay_window in protocol.json. The pipeline Python venv with pandas, pyarrow, and numpy is already first on PATH (`python`). Do NOT look for an external sample-sealing CLI in the workspace: simply write the replay Python entrypoint (supporting `--micro-sample REQUEST --sample-output OUTPUT` and main replay without arguments), `replay_inputs.json`, `replay_sample_plan.json`, and independent sample references, then return `status=replay_ready`; the controller runs sample verification and main replay next. '
        'Use relative paths. No network, external tools, provider calls, strategy optimization or email. '
        'Do not run the main replay or write the ledger yet. The controller will seal the code and run it. '
        'Write replay_inputs.json (execution=pipeline-python-v1, entrypoint, files, optional audit_required), '
        'replay_sample_plan.json and source-grounded independent sample references. Use the kernel sample contract '
        'below. The replay entrypoint supports --micro-sample REQUEST --sample-output OUTPUT and runs the main '
        'replay without arguments. Produce ledger.csv (date,equity,cash and position values), trades.csv, '
        'positions.csv, account_evidence.json, independent events and a submission_evidence_draft.json. '
        'Audit evidence must include locatable signal timing, execution and reconciliations. '
        'Do not synthesize missing raw data or guard receipts. Map each signed guard issue to its supplied '
        'guard event receipt in runtime_guard_evidence.json and include these inputs in replay_inputs.json. '
        'You MUST write the complete runnable Python replay entrypoint, replay_inputs.json, replay_sample_plan.json, and independent sample expectation files in this session, test --micro-sample, and return status=replay_ready. NEVER return status=blocked merely because you stopped before writing the code—only return blocked if a specific required raw data file or field is provably missing or corrupt.\n'
        + runner.REPLAY_SAMPLE_GUIDE + '\n'
        + runner.REPLAY_EVIDENCE + '\n'
        + json.dumps(protocol, ensure_ascii=False) + '\n'
        + (job / WORK / 'design_plan.md').read_text(encoding='utf-8')
    )



def safe_external(path):
    absolute = Path(os.path.abspath(path))
    require(not any(absolute == item or absolute.is_relative_to(item) for item in FORBIDDEN),
            f'路径属于禁止访问目录: {absolute}')
    resolved = absolute.resolve()
    require(resolved == absolute, f'配置路径使用了链接: {absolute}')
    return resolved


def snapshot(paths):
    result = {}
    for name in paths:
        path = safe_external(name)
        try:
            before = path.stat()
        except FileNotFoundError:
            result[str(path)] = {'exists': False}
            continue
        # Database fingerprints use ordinary file reads, never open a database connection.
        require(path.is_file(), f'正式保护路径须为文件: {path}')
        fingerprint = digest(path)
        after = path.stat()
        require((before.st_size, before.st_mtime_ns, before.st_ino) ==
                (after.st_size, after.st_mtime_ns, after.st_ino), f'读取基线期间文件改变: {path}')
        result[str(path)] = dict(exists=True, mtime_ns=after.st_mtime_ns, sha256=fingerprint)
    return result


def live_pid(pid):
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x00100000, False, pid)
        if not handle:
            return ctypes.get_last_error() != 87
        try:
            return kernel.WaitForSingleObject(handle, 0) != 0
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


@contextmanager
def state_lease(job, now):
    """The OS lock serializes check/commit, including expired lease recovery."""
    path = strict_child(job, '.pulse.mutex')
    record = strict_child(job, 'pulse-lock.json')
    with path.open('a+b') as stream:
        stream.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield None
            return
        previous = read_json(record) if record.exists() else {}
        if previous.get('lease_expires_at', 0) > now and live_pid(previous.get('pid')):
            yield None
            return
        owner = uuid4().hex
        save_json(record, dict(owner=owner, pid=os.getpid(), acquired_at=now,
                               lease_expires_at=now + 300), durable=True)
        try:
            yield owner
        finally:
            if read_json(record)['owner'] == owner:
                record.unlink()


def has_unconfirmed_attempts(state):
    """Both Pulse entry points must respect outstanding model process ownership."""
    return any(record.get('cleanup_state') != 'confirmed'
               for record in (state.get('active_attempts') or {}).values())


def schema_errors(value, schema, location='$'):
    if isinstance(value, dict) and schema.get('type') == 'object':
        properties = schema.get('properties', {})
        for key in sorted(set(schema.get('required', ())) - value.keys()):
            yield f'{location}.{key} 缺必填字段'
        if schema.get('additionalProperties') is False:
            for key in sorted(value.keys() - properties.keys()):
                yield f'{location}.{key} 不在合同内'
        for key in sorted(value.keys() & properties.keys()):
            yield from schema_errors(value[key], properties[key], f'{location}.{key}')
    elif isinstance(value, list) and schema.get('type') == 'array':
        for index, item in enumerate(value):
            yield from schema_errors(item, schema['items'], f'{location}[{index}]')
    elif not pilot.conforms(value, schema):
        yield f'{location} 类型或枚举不符合合同'


def check_schema(value, schema):
    errors = list(schema_errors(value, schema))
    if errors:
        raise InputError('；'.join(errors))


def read_payload(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise InputError(f'重复 JSON 字段: {key}')
            result[key] = value
        return result

    def reject_constant(value):
        raise InputError(f'无效 JSON 数值: {value}')

    data = path.read_bytes()
    if len(data) > 16 * 1024 * 1024:
        raise InputError(f'提交文件过大: {path.name}')
    return data, json.loads(data.decode('utf-8-sig'), object_pairs_hook=unique,
                            parse_constant=reject_constant)


def digest_bytes(data):
    return sha256(data).hexdigest()


def text_bytes(path, data):
    tmp = path.with_name(f'.{path.name}.tmp')
    tmp.write_bytes(data)
    handoff.replace_file(tmp, path)


def page_source(job):
    bundle = job / 'document'
    source = digest(job / 'source.pdf')
    manifest = document_extract.verify_bundle(bundle, source)
    pieces, index = [], []
    offset = 0
    for page in manifest['pages']:
        name = page['text']
        content = strict_child(bundle, name, file=True).read_bytes()
        number = page['page']
        heading = f'--- PDF 第 {number} 页 ---\n'.encode()
        section = heading + content + b'\n'
        pieces.append(section)
        index.append(dict(page=number, path=name, sha256=digest_bytes(content),
                          byte_start=offset + len(heading), byte_end=offset + len(heading) + len(content)))
        offset += len(section)
    require(index, '原文缺可验真的逐页提取')
    text_bytes(job / 'source.txt', b''.join(pieces))
    immutable(job / 'page_index.json', dict(source_sha256=source, pages=index))
    require(v4.pages_for(job) == [item['page'] for item in index], '原页页头识别不完整')


def reading_sections(markdown):
    # The existing extraction format uses Markdown headings for every retained page.
    lines = markdown.splitlines()
    require(lines, 'document.md 为空')
    starts = [0, *(i for i, line in enumerate(lines[1:], 1) if re.match(r'^#{1,6}\s', line))]
    ends = [*starts[1:], len(lines)]
    return len(lines), [dict(start_line=start + 1, end_line=end) for start, end in zip(starts, ends)]


def config_scan(value, key=''):
    if isinstance(value, dict):
        for name, item in value.items():
            config_scan(item, name)
    elif isinstance(value, list):
        for item in value:
            config_scan(item, key)
    elif ((isinstance(value, str) and PORT.search(value)) or
          (('port' in key.lower() or key.lower() in ('qmt', 'endpoint')) and str(value) in ('8001', '8003'))):
        raise Hold('发现禁止交易端口配置')


def filtered_env(job, allowed):
    names = ('PATH', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT', 'USERPROFILE',
             'APPDATA', 'LOCALAPPDATA', 'HOME', 'LANG', 'LC_ALL', 'CODEX_HOME',
             'QUANT_DATA_LAKE_ROOT')
    environment = {key: os.environ[key] for key in names if key in os.environ}
    venv_bin = str(Path(sys.executable).parent)
    environment['PATH'] = venv_bin + os.pathsep + environment.get('PATH', '')
    temporary = allowed / '.tmp'
    temporary.mkdir(exist_ok=True)
    environment.update(TMP=str(temporary), TEMP=str(temporary), TMPDIR=str(temporary),
                       PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1', QUANT_PULSE_ISOLATED='1',
                       QUANT_ALLOWED_WRITE_ROOT=str(allowed), QUANT_PULSE_CANDIDATE=str(job),
                       QUANT_ALLOWED_DATA_PORT='8002', QUANT_DISABLE_MAIL='1',
                       QUANT_ALLOWLIST=json.dumps([str(allowed)]))
    return environment


def put(path, value):
    save_json(path, value, durable=True)


def sealed_evidence(job, files):
    return {name: digest(strict_child(job, name, file=True)) for name in files}


def pinned_value(job, ref):
    return pilot.read_expected(strict_child(job, ref['path'], file=True), ref['sha256'])


def ref_for(job, path):
    return dict(path=path.relative_to(job).as_posix(), sha256=digest(path))


def initialize(root, candidate, source, *, protected=(), helper=None, helper_sha=None,
               inputs=(), codex=None, override=False, max_ticks=STATE_LIMIT,
               extract=document_extract.build, preflight=None, routing_overrides=None):
    require(bool(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}', candidate)), '候选 ID 无效')
    require(type(max_ticks) is int and max_ticks > 0, 'tick 上限必须为正整数')
    root = safe_external(root)
    require(root != REPO and not REPO.is_relative_to(root), '隔离根不得覆盖仓库或仓库父目录')
    job = strict_child(root, candidate)
    source = safe_external(source)
    require(source.suffix.lower() == '.pdf' and source.is_file(), 'init 需要原始 PDF')
    routes = pilot.model_policy_defaults(routing_overrides, check_path=safe_external)
    paths = dict.fromkeys(safe_external(path) for path in (*DEFAULT_PROTECTED, *protected))
    require(all(not path.is_relative_to(root) for path in paths), '隔离根覆盖正式保护文件')
    baseline = snapshot(paths)
    require((helper is None) == (helper_sha is None), '数据助手需要独立 SHA-256')
    root.mkdir(parents=True, exist_ok=True)
    job.mkdir()
    for name in (WORK, market.FOLDER, 'replay-inputs', 'attempts'):
        (job / name).mkdir()
    executable = safe_external(codex) if codex else shutil.which('codex.exe')
    config = dict(candidate=candidate, root=str(root), protected=list(baseline),
                  codex=str(executable) if executable else None, mail='disabled',
                  allowed_data_port=8002, sandbox='windows-restricted', replay_inputs={})
    origin = safe_external(helper) if helper else KERNEL / 'research_tables.py'
    expected_helper = helper_sha if helper else digest(origin)
    require(digest(origin) == expected_helper, '只读数据助手指纹不符')
    target = job / 'replay-inputs/data_helper.py'
    shutil.copyfile(origin, target)
    target.chmod(stat.S_IREAD)
    require(digest(target) == expected_helper, '数据助手复制期间改变')
    config['replay_inputs'][target.name] = expected_helper
    config['helper'] = target.name
    for supplied in inputs:
        origin = safe_external(supplied)
        dest = strict_child(job / 'replay-inputs', origin.name)
        require(not dest.exists(), f'重复的回放输入文件名: {origin.name}')
        shutil.copyfile(origin, dest)
        config['replay_inputs'][origin.name] = digest(dest)
    config_scan(config)
    immutable(job / CONFIG, config)
    immutable(job / 'isolation-init.json', baseline)
    immutable(job / POLICY, dict(routes, protocol_version=2, provider='web'))
    _, waiver_sha = v4.current_waivers()
    immutable(job / WORK / v4.VERSION_FILE, dict(version=v4.VERSION, **v4.V41))
    shutil.copyfile(source, job / 'source.pdf')
    extract(job / 'source.pdf', job / 'document')
    page_source(job)
    if (root / 'approved-execution-data.json').exists() or (root / 'approved-execution-data.json').is_symlink():
        strict_child(root, 'approved-execution-data.json', file=True)
    policy = source_grounding.execution_policy(job, root, legacy=False)
    # Coverage supplements supply historical data. Init never opens a network connection.
    preflight_file = job / WORK / market.FILE
    if preflight is None:
        record = market.prepare(job, job / 'calendar-not-provided.json', date.today(), universal=True)
    else:
        record = preflight(job)
    require(record['source_sha256'] == digest(job / 'source.pdf'), '首审核证与原文指纹不一致')
    immutable(preflight_file, record)
    immutable(job / market.FOLDER / market.FILE, record)
    immutable(job / 'health-profile.json', pilot.PROFILE)
    frozen = sealed_evidence(job, (
        CONFIG, POLICY, 'isolation-init.json', 'page_index.json', 'source.txt', 'source.pdf',
        'document/manifest.json', 'document/document.md', 'execution_data_policy.json',
        f'{WORK}/{market.FILE}', f'{WORK}/{v4.VERSION_FILE}', 'health-profile.json',
    ))
    require(policy['page_text_count'] == len(v4.pages_for(job)), '原文依据未覆盖全部页面')
    state = dict(state='S1_INIT', state_version=0, tick_count=0, max_ticks=max_ticks,
                 revision=0, candidate=candidate, frozen=frozen, waivers_sha256=waiver_sha,
                 workflow_test_override=override, background=None, isolation_runs=[])
    put(job / STATE, state)
    return job, state


def website_request(job, phase, binding, instruction, schema):
    work = job / 'web-requests'
    work.mkdir(exist_ok=True)
    path = strict_child(work, f'{phase}.json')
    record = dict(candidate_id=read_json(job / CONFIG)['candidate'], contract_version='v4.1',
                  phase=phase, binding=binding, input_sha256=digest_bytes(instruction.encode()),
                  model_policy_sha256=digest(job / POLICY), instruction=instruction, schema=schema)
    immutable(path, record)
    return ref_for(job, path)


def read_design_receipt(job, rev, request):
    design_path = strict_child(job, f'design_{rev}.json', file=True)
    audit_path = strict_child(job, f'source_reading_audit_r{rev}.json', file=True)
    design_bytes, design = read_payload(design_path)
    audit_bytes, audit = read_payload(audit_path)
    check_schema(design, pilot.CONTRACT_V4_1_DESIGN)
    if rev and 'revision_changelog' not in design:
        raise InputError('$.revision_changelog 缺必填字段')
    prior_ref = request['binding']['prior_resolution_ref']
    prior = [] if prior_ref is None else pinned_value(job, prior_ref)['blockers']
    v4.validate_design(design, dict(**v4.V41, pages=v4.pages_for(job), prior=prior))
    markdown = strict_child(job, 'document/document.md', file=True)
    total, sections = reading_sections(markdown.read_text(encoding='utf-8-sig'))
    document_sha = digest(markdown)
    expected = dict(document_md_sha256=document_sha, total_lines=total, read_lines=total,
                    remaining=0, sections_read=sections, design_sha256=digest_bytes(design_bytes))
    if audit != expected or any(type(audit[k]) is not int for k in ('total_lines', 'read_lines', 'remaining')):
        raise InputError('阅读凭证须逐段覆盖 document.md 全部行并绑定原文和 design 原始 SHA-256')
    return design, dict(candidate_id=request['candidate_id'], phase=request['phase'],
                        contract_version='v4.1', input_sha256=request['input_sha256'],
                        model_policy_sha256=request['model_policy_sha256'],
                        output_sha256=expected['design_sha256'], document_md_sha256=document_sha,
                        reading_audit_sha256=digest_bytes(audit_bytes))


def hints(job, config, state):
    verify_kernel_origin()
    require(state['frozen'] and sealed_evidence(job, state['frozen']) == state['frozen'],
            '候选冻结输入指纹改变')
    require(v4.current_waivers()[1] == state['waivers_sha256'], '红线白名单指纹改变')
    require(config['candidate'] == job.name == state['candidate'], '候选身份不一致')
    require(job == strict_child(safe_external(config['root']), config['candidate']),
            '运行目录越出隔离根')
    config_scan(config)
    require(config['mail'] == 'disabled' and config['allowed_data_port'] == 8002
            and config['sandbox'] == 'windows-restricted', '隔离运行策略无效')


def isolation(job, state, *, closing=True):
    config = read_json(strict_child(job, CONFIG, file=True))
    hints(job, config, state)
    baseline = pinned_value(job, dict(path='isolation-init.json', sha256=state['frozen']['isolation-init.json']))
    require(baseline and set(config['protected']) == baseline.keys(), '缺正式路径基线证据')
    require(snapshot(config['protected']) == baseline, '正式保护路径基线发生漂移')
    for name in (POLICY, 'execution_data_policy.json', 'protocol.json'):
        if (job / name).exists():
            config_scan(read_json(strict_child(job, name, file=True)))
    if closing:
        s5 = pinned_value(job, state['s5_baseline'])
        require(s5 == baseline, 'S5 隔离基线与初始化不一致')
        receipts = [pinned_value(job, ref) for ref in state['isolation_runs']]
        phases = {item['phase'] for item in receipts}
        require({'approve', 'implement', 'replay', 'score', 'r1'} <= phases, '缺后台任务隔离回执')
        for item in receipts:
            require(item['mail'] == 'disabled' and item['network'] == 'disabled'
                    and item['allowed_data_port'] == 8002 and item['returncode'] == 0
                    and item['mode'] == phase_mode(item['phase']) and item['allowlist'] == [item['workspace']]
                    and re.fullmatch('[a-f0-9]{64}', item['command_sha256']),
                    '后台隔离或外发邮件证据不完整')
            require(strict_child(job, item['workspace']).is_dir(), '后台隔离工作区证据缺失')
            config_scan(item)
        approved = pinned_value(job, state['approval'])
        require(digest(job / 'protocol.json') == approved['protocol_sha256'], '关闭前批准协议改变')
        replay = pinned_value(job, state['replay'])
        book = strict_child(job, state['book'])
        require(replay['book'] == state['book'] and sealed_evidence(book, replay['outputs']) == replay['outputs'],
                '关闭前回放输出改变')
        validate_book_tree(book)
        handoff.check_replay_seal(book, read_json(job / 'protocol.json'))
        for key in ('score', 'packet', 'audit_receipt', 'ledger'):
            ref = state['v1'][key]
            require(digest(strict_child(job, ref['path'], file=True)) == ref['sha256'], f'关闭前 {key} 改变')
        require(not any(path.exists() or path.is_symlink() for path in (
            job / 'gmail.json', job / 'sent-mail.json', job / 'mail-outbox', job / 'publication.json',
        )), '发现真实外发流程产物')
    return dict(status='verified', protected=baseline, candidate=job.name,
                mail='disabled', runs=state['isolation_runs'])


def replay_workspace(job, state, config, book):
    result = isolation(job, state, closing=False)
    baseline = job / 'isolation-s5.json'
    immutable(baseline, result['protected'])
    approved = pinned_value(job, state['approval'])
    require(digest(job / 'protocol.json') == approved['protocol_sha256'], '施工协议与签名批准不一致')
    paths = ['source.pdf', 'source.txt', 'protocol.json', 'freeze_receipt.json', v4.CALENDAR,
             *([market.SUPPLEMENT] if (job / market.SUPPLEMENT).is_file() else []),
             *read_json(job / 'freeze_receipt.json').get('proxy_files', {}),
             *approved.get('coverage_files', {})]
    frozen = {}
    for name in dict.fromkeys(paths):
        source = strict_child(job, name, file=True)
        target = strict_child(book, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        frozen[name] = digest(source)
    prof_path = strict_child(book, 'execution_profile.json')
    put(prof_path, execution_profiles.standard_profile())
    prof_path.chmod(stat.S_IREAD)
    frozen['execution_profile.json'] = digest(prof_path)
    for name, token in config['replay_inputs'].items():
        original = strict_child(job / 'replay-inputs', name, file=True)
        require(digest(original) == token, f'独立回放输入改变: {name}')
        relative = f'inputs/{name}'
        target = strict_child(book, relative)
        target.parent.mkdir(exist_ok=True)
        shutil.copyfile(original, target)
        target.chmod(stat.S_IREAD)
        frozen[relative] = token
    return dict(book=book.relative_to(job).as_posix(), book_inputs=frozen, s5_baseline=ref_for(job, baseline))


def validate_book_tree(book):
    for path in book.rglob('*'):
        strict_child(book, path.relative_to(book))
        info = path.stat()
        require(path.is_dir() or (path.is_file() and info.st_nlink == 1),
                f'回放工作区包含链接或特殊文件: {path.name}')
        if path.is_file() and path.suffix.lower() in ('.json', '.toml', '.yaml', '.yml', '.ini', '.env', '.py'):
            if path.stat().st_size <= 16 * 1024 * 1024:
                if path.suffix.lower() == '.json':
                    config_scan(read_json(path))
                else:
                    config_scan(path.read_text(encoding='utf-8-sig'))
            else:
                raise Hold(f'配置或代码文件超过隔离扫描预算: {path.name}')


def guard_feeds(job, book, protocol, sealed, inputs):
    if not protocol['runtime_guards']:
        return
    index = read_json(strict_child(book, v4.GUARD_EVIDENCE, file=True))
    guards = {guard['issue_id']: guard for guard in protocol['runtime_guards']}
    require(index.keys() == guards.keys() and len(set(index.values())) == len(guards),
            '各签名守卫须绑定独立事件覆盖回执')
    account = read_json(strict_child(book, 'account_evidence.json', file=True))
    quotes = strict_child(book, account['quotes'], file=True)
    for issue, guard in guards.items():
        require(guard['guard_id'] in execution_profiles.GUARD_REGISTRY, '签名守卫未注册')
        name = index[issue]
        receipt = read_json(strict_child(book, name, file=True))
        feed = receipt.get('event_feed_source')
        require(isinstance(feed, dict) and feed.get('kind') == 'corporate_action_event_feed',
                f'{issue} 缺独立 event_feed_source')
        source = strict_child(book, feed['path'], file=True)
        require(source != quotes and source != strict_child(book, name, file=True)
                and all(sealed.get(item) == inputs.get(item) and item in inputs
                        for item in (name, feed['path']))
                and digest(source) == feed['sha256'] and digest(source) != digest(quotes),
                f'{issue} 事件源及回执须与独立注入和回放封存同时匹配')
        require(isinstance(receipt['events'], list), f'{issue} 事件清单无效')
        if not receipt['events']:
            require(receipt.get('zero_events') is True, f'{issue} 缺零事件证明')


def score_book(job, state):
    book = strict_child(job, state['book'])
    complete = pinned_value(job, state['replay'])
    require(sealed_evidence(book, complete['outputs']) == complete['outputs'], '冻结的回放输出改变')
    validate_book_tree(book)
    protocol = handoff.check_research_freeze(book, state['candidate'])
    request = managed_replay.request_for(book, state['candidate'])
    ledger, _ = managed_replay.validate_ledger(book, request)
    spec = read_json(strict_child(book, 'account_evidence.json', file=True))
    require(spec['fills'] == 'trades.csv' and spec['positions'] == 'positions.csv',
            '原生交接需要 trades.csv 和 positions.csv')
    for key in ('events', 'fills', 'positions', 'quotes', 'fee_schedule'):
        strict_child(book, spec[key], file=True)
    guard_feeds(job, book, protocol, request['files'], state['book_inputs'])
    managed_replay.bind_evidence(book, digest(ledger))
    submission = job / 'official_submission.json'
    manifest = runner.prepare_v1(job, book, protocol, ledger, state['candidate'], None)
    require(read_json(job / 'v1_quality.json')['account_status'] == 'verified', '核账证据未通过，阻止 V1 评分')
    immutable(submission, manifest)
    output = job / 'v1_result.json'
    result = runner.evaluate_verified(job, submission, output)
    require(result['benchmark_revision'].startswith('V1-R6-'), '评分版本与 V1-R6 不匹配')
    verdict = result['screening_status']
    if result.get('evidence_status') != 'clear':
        verdict = 'DIAGNOSTIC_ONLY'
    if verdict != 'PASS' and not state['workflow_test_override']:
        return dict(verdict=verdict, score=ref_for(job, output))
    audit = job / 'dual-audit'
    audit.mkdir(exist_ok=True)
    runner.extract_audit_packet(job, ledger, audit, blind=True, compact=True)
    runner.check_audit_coverage(job, ledger, audit)
    packet = audit / 'r1_blind_packet.txt'
    text_bytes(packet, (audit / 'audit_packet.txt').read_bytes())
    return dict(verdict=verdict, score=ref_for(job, output),
                packet=ref_for(job, packet), audit_receipt=ref_for(job, audit / 'audit_packet_receipt.json'),
                ledger=ref_for(job, ledger))


def sandbox_options(mode='workspace-write'):
    return ['-c', 'windows.sandbox="unelevated"', '-c', f'sandbox_mode="{mode}"',
            '-c', 'sandbox_workspace_write.network_access=false',
            '-c', 'sandbox_workspace_write.writable_roots=[]',
            '-c', 'sandbox_workspace_write.exclude_tmpdir_env_var=true',
            '-c', 'sandbox_workspace_write.exclude_slash_tmp=true']


def strict_codex_schema(node):
    if isinstance(node, list):
        return [strict_codex_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    out = {key: strict_codex_schema(val) for key, val in node.items()}
    if out.get('type') == 'object' and isinstance(out.get('properties'), dict):
        props = out['properties']
        req = set(out.get('required', []))
        for key, spec in props.items():
            if key not in req and isinstance(spec, dict) and 'type' in spec:
                t = spec['type']
                if isinstance(t, str) and t != 'null':
                    spec['type'] = [t, 'null']
                elif isinstance(t, list) and 'null' not in t:
                    spec['type'] = [*t, 'null']
        out['required'] = sorted(props.keys())
    return out


def model_command(executable, workspace, schema, model, effort, writable):
    mode = 'workspace-write' if writable else 'read-only'
    params = ['--sandbox', mode, *sandbox_options(mode)]
    if not writable:
        params += ['--disable', 'shell_tool']
    return [executable, '--ask-for-approval', 'never', 'exec', '--ephemeral', '--ignore-user-config',
            '--ignore-rules', '--skip-git-repo-check', '--disable', 'apps', '--disable', 'memories',
            '--disable', 'plugins', '-c', 'mcp_servers={}', '-c', 'web_search="disabled"',
            *params, '-m', model, '-c', f'model_reasoning_effort="{effort}"',
            '--output-schema', str(schema), '--json', '-C', str(workspace), '-']


def replay_driver(book, expected):
    """Entry point under the Windows restricted token, before model code runs."""
    require(Path.cwd() == book and os.environ.get('QUANT_ALLOWED_WRITE_ROOT') == str(book)
            and os.environ.get('QUANT_PULSE_ISOLATED') == '1', '回放缺少隔离入口')
    protocol = read_json(strict_child(book, 'protocol.json', file=True))
    validate_book_tree(book)
    actual = handoff.replay_fingerprints(book, protocol)
    actual['sample_plan_sha256'] = digest(strict_child(book, 'replay_sample_plan.json', file=True))
    require(actual == expected, '回放前输入发生变化')
    source = protocol['strategy_id']
    handoff.freeze_sample(book, source)
    handoff.seal_replay(book, source)
    request = managed_replay.arm(book, source)
    code = strict_child(book, request['argv'][1], file=True)
    subprocess.run([sys.executable, '-E', '-B', str(code)], cwd=book, check=True,
                   timeout=IMPL_DEADLINE - 75, stdin=subprocess.DEVNULL)
    managed_replay.validate_ledger(book, request)
    handoff.check_replay_seal(book, protocol)


def phase_mode(phase):
    if phase in ('approve', 'score'):
        return 'local-kernel'
    if phase in ('implement', 'replay'):
        return 'workspace-write'
    return 'read-only'


def model_role(policy, phase):
    role = 'impl' if phase == 'implement' else 'audit' if phase in ('r1', 'r2', 'health') else 'review'
    model = policy.get(f'codex_{role}_model') or policy['codex_model']
    require(model in policy['allowed_codex_models'], f'Codex {role} 模型不在允许列表: {model}')
    return model, policy[f'codex_{role}_effort']


def detached_flags():
    if os.name == 'nt':
        return dict(creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
    return dict(start_new_session=True)


def worker_pid(job, relative):
    directory = strict_child(job, relative)
    return subprocess.Popen(
        [sys.executable, '-I', '-B', str(Path(__file__).resolve()), '_worker', str(job), relative],
        cwd=job, env=filtered_env(job, directory), stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **detached_flags(),
    ).pid


def diagnostic_status(meta, stdout, stderr, phase):
    events = pilot.split_jsonl(stdout)
    diagnostic_events = [json.dumps(row) for row in events
                         if (row.get('type') or row.get('event')) in ('error', 'warning', 'turn.failed', 'auth_error')]
    text = '\n'.join((stderr, meta.get('reason', ''), meta.get('status', ''),
                      stdout if meta['returncode'] or not events else '', *diagnostic_events))
    if RISK_TEXT.search(text):
        raise Hold(f'{phase}: {meta.get("reason") or "登录、隔离或进程异常，见原始流"}')
    if meta['returncode'] == 429 or re.search(r'\b429\b|rate.limit|resource.exhausted|too many requests', text, re.I):
        seconds = re.findall(r'retry[-_ ]?after["\s]*[:=]\s*"?(\d+(?:\.\d+)?)', text, re.I)
        explicit = meta.get('retry_after')
        if type(explicit) in (int, float) and 0 < explicit < float('inf'):
            seconds.append(explicit)
        delay = max([float(value) for value in seconds], default=600)
        raise pilot.Retryable(phase, f'{phase} 服务限流', retry_after=max(1, math.ceil(delay)))
    if meta['returncode'] == managed_replay.BUSY:
        return 'busy'
    pilot.check_cli_diagnostics('codex', phase, events, stderr)
    require(meta['returncode'] == 0, f'{phase} 后台退出 {meta["returncode"]}: {meta.get("reason", "")}')
    return 'done'


def model_receipt(job, request, attempt, raw, errors):
    phase, binding, schema = (request[key] for key in ('phase', 'binding', 'schema'))
    instruction = request['instruction']
    policy = pilot.run_model_policy(job)
    model, effort = model_role(policy, phase)
    signature = pilot.token(pilot.request_fields(phase, 'codex', model, effort, instruction, schema, binding, (), 2))
    target = job / WORK / f'{phase}-codex-{signature[:20]}'
    target.mkdir(exist_ok=True)
    path = target / RECEIPT
    if path.is_file():
        confirmed_model_response(job, request, path)
        return path
    staged = target / attempt.name[-16:]
    staged.mkdir(exist_ok=True)
    record = dict(request_sha256=signature, model=model, effort=effort, binding=binding, skills={},
                  protocol_version=2)
    immutable(staged / 'dispatch.json', record)
    text_bytes(staged / 'input.txt', instruction.encode())
    text_bytes(staged / 'wire.bin', pilot.cli_wire('codex', instruction))
    text_bytes(staged / 'stdout.txt', raw)
    text_bytes(staged / 'stderr.txt', errors)
    immutable(staged / 'schema.json', schema)
    session, answer = pilot.decode('codex', 0, raw.decode('utf-8'), errors.decode('utf-8'), phase=phase)
    check_schema(answer, schema)
    pilot.commit_attempt(target, staged, phase, 'codex', instruction, schema, record, session, answer,
                         dict(signature=signature, protocol_version=2, policy=policy,
                              expected_model=model, expected_effort=effort))
    return path


def confirmed_model_response(job, request, path):
    phase, binding, schema = (request[key] for key in ('phase', 'binding', 'schema'))
    if phase != 'implement':
        return v4.confirmed_response(job, phase, path.relative_to(job / WORK).as_posix(),
                                     digest(path), schema, binding)
    policy = pilot.run_model_policy(job)
    model, effort = model_role(policy, phase)
    instruction = request['instruction']
    signature = pilot.token(pilot.request_fields(phase, 'codex', model, effort, instruction, schema, binding, (), 2))
    answer, _ = pilot.verify_dispatch_receipt(path, phase, 'codex', binding, instruction, schema,
                                              signature=signature, protocol_version=2, policy=policy,
                                              expected_model=model, expected_effort=effort)
    return answer, signature


if __name__ == '__main__':
    sys.exit(main())

"""Candidate dispatch, model cooldowns, and read-only batch convergence."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from math import isfinite
from threading import Lock
from time import time


CONTROLLER = ContextVar('batch_dispatch_controller', default=None)
QUEUED = {'QUEUED_QUOTA_WAIT', 'QUEUED_CIRCUIT_OPEN'}
TERMINAL = {'COMPLETED_PUBLISHED', 'STOPPED_V1_FAIL', 'STOPPED_AUDIT_FAIL',
            'STOPPED_HISTORY_SHORT', 'UNSUPPORTED_DATA'}
BLOCKED = {'BLOCKED_S1', 'BLOCKED_S2', 'BLOCKED_S3', 'BLOCKED_S4',
           'BLOCKED_UNKNOWN_DATA', 'BLOCKED_IMPLEMENTATION', 'BLOCKED_AUDIT', 'BLOCKED_ACCOUNT',
           'DATA_PARITY_MISMATCH', 'BLOCKED_WARNING_SENSITIVITY', 'OUTCOME_UNKNOWN', 'ERROR'}
PAUSED = {'QUOTA_PAUSED', 'QUOTA_PAUSED_AUDIT'}


def quota_bucket(route):
    return (route['backend'], route.get('account_profile') or 'default',
            route.get('limit_scope') or route['model'])


class QuotaPaused(RuntimeError):
    def __init__(self, result):
        self.result = result
        super().__init__(result.get('quota_reason') or '模型额度冷却中')


class SharedInfrastructureError(RuntimeError):
    def __init__(self, dependency, message):
        self.dependency = dependency
        super().__init__(message)


class CircuitOpen(RuntimeError):
    pass


class BatchDispatchController:
    def __init__(self, *, clock=time, threshold=3):
        self.clock = clock
        self.threshold = threshold
        self.cooldowns = {}
        self.failures = {}
        self.open_dependencies = set()
        self.lock = Lock()

    @contextmanager
    def bind(self):
        token = CONTROLLER.set(self)
        try:
            yield
        finally:
            CONTROLLER.reset(token)

    def queued_state(self, routes, dependencies):
        with self.lock:
            if self.open_dependencies.intersection(dependencies):
                return 'QUEUED_CIRCUIT_OPEN'
            if any(self.cooldowns.get(quota_bucket(route), 0) > self.clock() for route in routes):
                return 'QUEUED_QUOTA_WAIT'
        return None

    def admit(self, route, dependencies=()):
        bucket = quota_bucket(route)
        with self.lock:
            if self.open_dependencies.intersection(dependencies):
                raise CircuitOpen('共享基础设施熔断')
            reset = self.cooldowns.get(bucket, 0)
            if reset > self.clock():
                raise QuotaPaused(quota_result(route, {'resets_at': reset}))

    def note_quota(self, route, result):
        details = quota_result(route, result, now=self.clock())
        with self.lock:
            bucket = quota_bucket(route)
            self.cooldowns[bucket] = max(self.cooldowns.get(bucket, 0), details['resets_at'])
        return details

    def failure(self, dependency):
        with self.lock:
            self.failures[dependency] = self.failures.get(dependency, 0) + 1
            if self.failures[dependency] >= self.threshold:
                self.open_dependencies.add(dependency)

    def success(self, dependency):
        with self.lock:
            self.failures.pop(dependency, None)
            self.open_dependencies.discard(dependency)

    def summary(self):
        with self.lock:
            return dict(
                cooldowns=[dict(backend=b, account_profile=a, limit_scope=s, resets_at=t)
                           for (b, a, s), t in sorted(self.cooldowns.items()) if t > self.clock()],
                open_dependencies=sorted(self.open_dependencies),
            )


def quota_result(route, result, *, now=None):
    backend, account, scope = quota_bucket(route)
    reset = result.get('resets_at')
    now = time() if now is None else now
    if isinstance(reset, str):
        try:
            stamp = datetime.fromisoformat(reset.replace('Z', '+00:00'))
            reset = stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).timestamp()
        except ValueError:
            reset = None
    if type(reset) not in (int, float) or not isfinite(reset) or reset <= now:
        reset = now + 900
    return dict(quota_limited=True, backend=backend, account_profile=account, limit_scope=scope,
                resets_at=reset, quota_reason=result.get('quota_reason') or '模型额度冷却中')


def model_dependencies(route, host, *, coding=False):
    deps = [f'cli:{host}:{route["backend"]}']
    if host == 'wsl':
        deps.append('wsl')
        if coding:
            deps.append('qmt:8002')
    return deps


def classify(state, *, auto_audit):
    name = state['state']
    if name in TERMINAL or (name == 'NEED_WEB_R1' and not auto_audit):
        return 'done'
    if name in PAUSED | QUEUED or (name == 'FINISHED_UNVERIFIED'
                                 and not state.get('repair_budget_exhausted')
                                 and state.get('repair_turns_used', 0) < 1):
        return 'resumable'
    if name in BLOCKED or name.startswith('BLOCKED_') or name in ('NEED_WEB_R1', 'FINISHED_UNVERIFIED'):
        return 'blocked'
    return 'active'


def summarize(states, queued, *, auto_audit):
    items = {}
    for candidate, state in states.items():
        effective = queued.get(candidate, state['state'])
        items[candidate] = dict(state=state['state'], effective_state=effective,
                                category=classify({**state, 'state': effective}, auto_audit=auto_audit))
    categories = {item['category'] for item in items.values()}
    convergence = ('active' if 'active' in categories else
                   'stuck' if categories & {'blocked', 'resumable'} else 'all_done')
    return dict(convergence=convergence, candidates=items)


def failed_exit(state):
    return (state in BLOCKED | PAUSED | QUEUED or state == 'FINISHED_UNVERIFIED'
            or state.startswith('BLOCKED_'))

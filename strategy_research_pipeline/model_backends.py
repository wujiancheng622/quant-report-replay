"""Model backend adapters: native Codex fast-path + pluggable OpenCode side-adapter.

Stage 2B (design_review), Stage 3 (coding), and Stage 5 (audit, Codex slot)
support pluggable backends while keeping native Codex CLI (`codex_cli`) as the
untouched fast-path whenever Codex is selected. Gemini (`agy_cli`) remains fixed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import batch_orchestrator as batch
import runtime_placement


CODEX_BACKEND = 'codex_cli'
OPENCODE_BACKEND = 'opencode_cli'
AGY_BACKEND = 'agy_cli'
GEMINI_WEB_BACKEND = 'gemini_web'
AGY_NEON_MODEL = 'gemini-4-neon-xhigh'
GEMINI_WEB_MODEL = 'gemini-web-task-neon'
UUID_RE = re.compile(r'[0-9a-f-]{36}')

_QUOTA_PATTERNS = (
    re.compile(r'\b(?:code|status(?:_code)?)["\x27]?\s*[:=]\s*["\x27]?(?:1308|429)\b', re.I),
    re.compile(r'\b(?:rate_limit(?:ed|_exceeded|_error)?|insufficient_quota|resource_exhausted)\b', re.I),
    re.compile(r'1308.*?(?:usage\s+limit|5-hour|rate\s+limit|quota)', re.I | re.S),
    re.compile(r'you\s+have\s+reached\s+the\s+5-hour\s+usage\s+limit', re.I),
    re.compile(r'\b(?:usage\s+limit|rate\s+limit|quota\s+exceeded|too\s+many\s+requests)\b', re.I),
    re.compile(r'\b(?:http|status|error)\s*[:=]?\s*429\b', re.I),
    re.compile(r'额度已用尽|达到.*?(?:上限|限额)|触发.*?(?:限流|频控)', re.I),
)


def detect_quota_error(text: str | None) -> str | None:
    """Return a concise quota/rate-limit reason when model output indicates usage throttling (e.g. GLM 1308)."""
    if not text:
        return None
    sample = str(text)
    for pat in _QUOTA_PATTERNS:
        m = pat.search(sample)
        if m:
            snippet = sample[max(0, m.start() - 40): min(len(sample), m.end() + 120)]
            return ' '.join(snippet.split())[:220]
    return None

# Maximum autonomous permissions for OpenCode headless runs (verified on opencode 1.19.6
# via `opencode debug config`). Injected per-subprocess only; never mutates user config.
OPENCODE_MAX_PERMISSION_JSON = json.dumps({
    '*': 'allow',
    'bash': 'allow',
    'edit': 'allow',
    'write': 'allow',
    'read': 'allow',
    'external_directory': 'allow',
    'doom_loop': 'allow',
}, separators=(',', ':'))
OPENCODE_MAX_CONFIG_JSON = json.dumps({'permission': 'allow'}, separators=(',', ':'))


def opencode_max_permission_env() -> dict[str, str]:
    """Return subprocess env overrides granting OpenCode full autonomous tool permissions."""
    return {
        'OPENCODE_PERMISSION': OPENCODE_MAX_PERMISSION_JSON,
        'OPENCODE_CONFIG_CONTENT': OPENCODE_MAX_CONFIG_JSON,
    }


def opencode_review_env() -> dict[str, str]:
    permissions = {'*': 'deny', 'read': 'allow', 'external_directory': 'deny'}
    return {'OPENCODE_PERMISSION': json.dumps(permissions),
            'OPENCODE_CONFIG_CONTENT': json.dumps({'permission': permissions})}


def quota_fields(errors=(), failure_text=''):
    def inspect(value):
        if isinstance(value, dict):
            if any(str(value.get(key, '')).upper() in ('1308', '429', 'RESOURCE_EXHAUSTED')
                   for key in ('code', 'status', 'status_code', 'statusCode', 'http_status')):
                return json.dumps(value, ensure_ascii=False)
            for key in ('error', 'data', 'details'):
                reason = inspect(value.get(key))
                if reason:
                    return reason
            return detect_quota_error(json.dumps(value, ensure_ascii=False))
        return detect_quota_error(value)

    def reset_of(value):
        if isinstance(value, dict):
            return (value.get('resets_at') or value.get('reset_at') or value.get('resetAt')
                    or next((reset for key in ('error', 'data', 'details')
                             if (reset := reset_of(value.get(key))) is not None), None))
        if isinstance(value, str):
            try:
                return reset_of(json.loads(value)) if value.lstrip().startswith('{') else None
            except ValueError:
                return None
        return None

    for error in (*errors, failure_text):
        if reason := inspect(error):
            return dict(quota_limited=True, quota_reason=reason[:220], resets_at=reset_of(error))
    return dict(quota_limited=False, quota_reason=None, resets_at=None)


def resolve_route(route):
    route = dict(route)
    if route.get('backend') == OPENCODE_BACKEND:
        route['model'] = normalize_opencode_model(route['model'])
        route['effort'] = normalize_opencode_variant(route['model'], route.get('effort'))
    return route


OPENCODE_GLM_MODEL = 'zai-coding-plan/glm-5.4'
OPENCODE_GLM_VARIANT = 'max'


def normalize_opencode_model(model: str) -> str:
    """Force any GLM selection on OpenCode to `zai-coding-plan/glm-5.4`."""
    if 'glm' in model.lower():
        return OPENCODE_GLM_MODEL
    return model


def normalize_opencode_variant(model: str, effort: str | None) -> str | None:
    """Map pipeline effort tiers to valid provider-specific OpenCode `--variant` values.

    Per user requirement, all GLM runs on OpenCode are pinned to the highest
    reasoning effort (`max`).
    """
    if 'glm' in model.lower():
        return OPENCODE_GLM_VARIANT
    if not effort:
        return None
    return effort.strip().lower()


def resolve_opencode_executable(config: dict) -> str:
    explicit = config.get('opencode')
    if explicit:
        path = Path(explicit)
        if path.is_file():
            return str(path)
        raise ValueError(f'指定的 opencode 可执行文件不存在：{explicit}')
    for name in ('opencode.cmd', 'opencode.exe', 'opencode'):
        found = shutil.which(name)
        if found:
            return found
    raise ValueError('未找到本地 opencode 可执行文件，请检查 PATH 或在配置中指定 opencode 路径')


def build_codex_command(
    codex_path: str,
    work: Path,
    model: str,
    effort: str,
    session: str | None = None,
    *, blind=False,
) -> list[str]:
    """Native Codex CLI fast-path preserving all tuned flags without dilution."""
    command = [
        str(codex_path), 'exec',
        *(['--sandbox', 'read-only'] if blind else ['--dangerously-bypass-approvals-and-sandbox']),
        '--skip-git-repo-check',
        '--ignore-user-config', '--ignore-rules',
        '--disable', 'apps', '--disable', 'memories', '--disable', 'plugins',
        '-c', 'web_search="disabled"', '-c', 'mcp_servers={}',
        '-c', 'shell_environment_policy.inherit="all"',
        '-c', 'shell_environment_policy.ignore_default_excludes=true',
        '-C', str(work), '--json',
        '-m', model, '-c', f'model_reasoning_effort="{effort}"',
    ]
    if session:
        command.extend(['resume', session])
    command.append('-')
    return command


def parse_codex_jsonl(stdout: str, stderr: str, exit_code: int | None, session: str | None = None) -> dict:
    errors, events, unstructured, completed, final = [], [], [], False, ''
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            unstructured.append(line)
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get('type')
        if kind is None and exit_code not in (0, None):
            events.append(event)
        if kind == 'thread.started' and UUID_RE.fullmatch(event.get('thread_id', '')):
            session = event['thread_id']
        elif kind in ('error', 'turn.failed'):
            events.append(event)
            errors.append(str(event.get('message') or event.get('error') or ''))
        elif kind == 'turn.completed':
            completed = True
        elif kind == 'item.completed' and event.get('item', {}).get('type') == 'agent_message':
            final = event['item'].get('text', '')
    raw_msg = '\n'.join(filter(None, errors[-2:])) or final or stderr
    quota = quota_fields(events, '\n'.join([stderr, *unstructured]) if exit_code not in (0, None) else '')
    return dict(
        session=session,
        exit_code=exit_code,
        completed=completed,
        raw_message=raw_msg,
        final_text=final,
        **quota,
    )


def build_opencode_command(
    opencode_path: str,
    work: Path,
    model: str,
    effort: str | None = None,
    session: str | None = None,
    *,
    auto_approve: bool = True,
    prompt_arg: str = '',
) -> list[str]:
    """Isolated side-adapter for OpenCode CLI (e.g. zai-coding-plan/glm-5.4)."""
    resolved_model = normalize_opencode_model(model)
    command = [
        str(opencode_path), 'run',
        '--pure',
        '--dir', str(work),
        '-m', resolved_model,
        '--format', 'json',
    ]
    if auto_approve:
        command.append('--auto')
    variant = normalize_opencode_variant(resolved_model, effort)
    if variant:
        command.extend(['--variant', variant])
    if session:
        command.extend(['-s', session])
    if prompt_arg:
        command.append(prompt_arg)
    return command


def parse_opencode_jsonl(stdout: str, stderr: str, exit_code: int | None, session: str | None = None) -> dict:
    errors, events, unstructured, completed, chunks = [], [], [], False, []
    finish_reason = None
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            unstructured.append(line)
            continue
        if not isinstance(event, dict):
            continue
        if isinstance(event.get('sessionID'), str) and event['sessionID']:
            session = event['sessionID']
        if not isinstance(event, dict):
            continue
        kind = event.get('type')
        if kind is None and exit_code not in (0, None):
            events.append(event)
        part = event.get('part') if isinstance(event.get('part'), dict) else {}
        if kind == 'text' and isinstance(part.get('text'), str):
            chunks.append(part['text'])
        elif kind in ('step_finish', 'step-finish'):
            reason = part.get('reason') or event.get('reason')
            finish_reason = reason
            if reason in ('stop', 'end_turn', 'completed', None):
                completed = True
            elif reason == 'length':
                tokens = part.get('tokens') or event.get('tokens') or {}
                errors.append(
                    f"模型输出触发 length 上限截断（reasoning={tokens.get('reasoning')}, output={tokens.get('output')}）"
                )
        elif kind == 'error':
            events.append(event)
            msg = event.get('message') or event.get('error') or str(event)
            errors.append(str(msg))
    final = ''.join(chunks).strip()
    raw_msg = '\n'.join(filter(None, errors[-2:])) or final or stderr
    quota = quota_fields(events, '\n'.join([stderr, *unstructured]) if exit_code not in (0, None) else '')
    return dict(
        session=session,
        exit_code=exit_code,
        completed=finish_reason != 'length' and (completed or (exit_code == 0 and bool(final) and not events)),
        finish_reason=finish_reason,
        raw_message=raw_msg,
        final_text=final,
        **quota,
    )


def _wsl_lake_env() -> dict[str, str]:
    root = os.environ.get('QUANT_DATA_LAKE_ROOT')
    return {'QUANT_DATA_LAKE_ROOT': runtime_placement.win_to_wsl_path(root)} if root else {}


def build_wsl_codex_command(
    work: Path,
    model: str,
    effort: str,
    session: str | None = None,
    *,
    timeout_seconds: int | None = None,
    placement: dict | None = None,
    blind=False,
    run_tag=None,
) -> list[str]:
    """Native Codex fast-path pinned to WSL2 Linux binary (no flag dilution, no Windows fallback)."""
    work_wsl = runtime_placement.win_to_wsl_path(work)
    bin_path = runtime_placement.wsl_binary_for(CODEX_BACKEND, placement)
    inner = build_codex_command(bin_path, Path(work_wsl), model, effort, session=session, blind=blind)
    # Ensure POSIX path string inside WSL command
    inner = [work_wsl if item == str(Path(work_wsl)) else item for item in inner]
    return runtime_placement.build_wsl_command(
        inner, work_wsl=work_wsl, timeout_seconds=timeout_seconds,
        extra_env={} if blind else _wsl_lake_env(), placement=placement, run_tag=run_tag,
        blind_backend=CODEX_BACKEND if blind else None,
    )


def build_wsl_opencode_command(
    work: Path,
    model: str,
    effort: str | None = None,
    session: str | None = None,
    *,
    auto_approve: bool = True,
    prompt_arg: str = '',
    prompt_file_wsl: str | None = None,
    timeout_seconds: int | None = None,
    placement: dict | None = None,
    blind=False,
    run_tag=None,
) -> list[str]:
    """Pluggable OpenCode (GLM-5.4 max) side-adapter pinned to WSL2 native Linux binary."""
    work_wsl = runtime_placement.win_to_wsl_path(work)
    bin_path = runtime_placement.wsl_binary_for(OPENCODE_BACKEND, placement)
    inner = build_opencode_command(
        bin_path, Path(work_wsl), model, effort, session=session,
        auto_approve=auto_approve, prompt_arg=prompt_arg,
    )
    inner = [work_wsl if item == str(Path(work_wsl)) else item for item in inner]
    if prompt_file_wsl:
        inner.extend(['-f', prompt_file_wsl])
    return runtime_placement.build_wsl_command(
        inner, work_wsl=work_wsl, timeout_seconds=timeout_seconds,
        extra_env=opencode_review_env() if blind else {**opencode_max_permission_env(), **_wsl_lake_env()},
        placement=placement, run_tag=run_tag, blind_backend=OPENCODE_BACKEND if blind else None,
    )


def build_wsl_agy_command(
    work: Path,
    model: str = AGY_NEON_MODEL,
    *,
    prompt: str = '',
    conversation_id: str | None = None,
    timeout_seconds: int | None = None,
    placement: dict | None = None,
    blind=False,
    run_tag=None,
) -> list[str]:
    """Antigravity Gemini CLI pinned to WSL2 native Linux binary."""
    work_wsl = runtime_placement.win_to_wsl_path(work)
    bin_path = runtime_placement.wsl_binary_for(AGY_BACKEND, placement)
    inner = [
        bin_path,
        '--model', model,
        '--output-format', 'json',
        *([] if blind else ['--dangerously-skip-permissions']),
        '--add-dir', work_wsl,
    ]
    if conversation_id:
        inner.extend(['--resume', conversation_id])
    inner.append(f'-p={prompt}')
    return runtime_placement.build_wsl_command(
        inner, work_wsl=work_wsl, timeout_seconds=timeout_seconds,
        extra_env={} if blind else _wsl_lake_env(), placement=placement, run_tag=run_tag,
        blind_backend=AGY_BACKEND if blind else None,
    )


def _capture_model(capture_fn, command, job, work, *, timeout, prompt=None, extra_env=None):
    kwargs = dict(timeout=timeout, prompt=prompt)
    if extra_env is not None:
        from inspect import signature
        parameters = signature(capture_fn).parameters
        if 'extra_env' in parameters or any(p.kind == p.VAR_KEYWORD for p in parameters.values()):
            kwargs['extra_env'] = extra_env
    try:
        result = capture_fn(command, job, work, **kwargs)
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout or ''
        if isinstance(stdout, bytes):
            stdout = stdout.decode('utf-8', errors='replace')
        return stdout, f'模型回合超过 {timeout} 秒', None, {}
    metadata = {key: getattr(result, key) for key in ('stalled', 'observation', 'confirmed_exited')
                if hasattr(result, key)}
    return result.stdout, result.stderr, result.returncode, metadata


def _quota_metadata(parsed, config, backend, model):
    route = {'backend': backend, 'model': model, **((config or {}).get('quota_route') or {})}
    _, account, scope = batch.quota_bucket(route)
    return dict(account_profile=account, limit_scope=scope,
                **{key: parsed[key] for key in ('quota_limited', 'quota_reason', 'resets_at')})


def _check_cli_exit(backend, host, code, stderr):
    if code in (0xC0000005, -1073741819, 0xC0000409, -1073740791) or (
            host == 'wsl' and (code in (134, 139) or
                               (code in (126, 127) and stderr.startswith('timeout: failed to run command')))):
        raise batch.SharedInfrastructureError(f'cli:{host}:{backend}', f'模型 CLI 启动或进程崩溃：{backend} rc={code}')


def _preflight(backend, *, coding, preflight_fn):
    controller = batch.CONTROLLER.get()
    (preflight_fn or runtime_placement.preflight_wsl)(backend, check_venv=coding, check_qmt=coding)
    if controller:
        for dependency in batch.model_dependencies({'backend': backend}, 'wsl', coding=coding):
            if dependency != f'cli:wsl:{backend}':
                controller.success(dependency)


def _run_native_turn(
    *, backend, job, work, config, model, effort, prompt, capture_fn, diagnostic_fn,
    plain_file_fn, session, timeout, stage, preflight_fn, blind=False, run_tag=None,
):
    host = config.get('execution_host') or runtime_placement.require_stage_host(stage)
    wsl = host == 'wsl'
    if blind and not wsl and backend == CODEX_BACKEND:
        raise ValueError('Codex R1 需要已配置的 WSL 文件系统隔离')
    if wsl:
        _preflight(backend, coding=stage == 'stage_3_coding', preflight_fn=preflight_fn)
    env, prompt_file = None, None
    if backend == CODEX_BACKEND:
        if wsl:
            command = build_wsl_codex_command(work, model, effort, session=session,
                                              timeout_seconds=timeout, blind=blind, run_tag=run_tag)
        else:
            command = build_codex_command(str(plain_file_fn(config['codex'])), work, model, effort,
                                          session=session, blind=blind)
        stdin = prompt
        parser = parse_codex_jsonl
    elif backend == OPENCODE_BACKEND:
        argument = prompt
        if len(prompt) > 6000:
            from uuid import uuid4
            temp = work / '.tmp'
            temp.mkdir(exist_ok=True)
            prompt_file = temp / f'opencode_prompt_{uuid4().hex}.txt'
            prompt_file.write_text(prompt, encoding='utf-8')
            argument = 'Read and execute all instructions in the attached prompt file.'
        stdin = None
        parser = parse_opencode_jsonl
        if wsl:
            command = build_wsl_opencode_command(
                work, model, effort, session=session, auto_approve=not blind, prompt_arg=argument,
                prompt_file_wsl=runtime_placement.win_to_wsl_path(prompt_file) if prompt_file else None,
                timeout_seconds=timeout, blind=blind, run_tag=run_tag,
            )
        else:
            command = build_opencode_command(resolve_opencode_executable(config), work, model, effort,
                                              session=session, auto_approve=not blind, prompt_arg=argument)
            if prompt_file:
                command.extend(['-f', str(prompt_file)])
            env = opencode_review_env() if blind else opencode_max_permission_env()
    else:
        raise ValueError(f'不支持的模型后端：{backend}')
    try:
        stdout, stderr, code, metadata = _capture_model(
            capture_fn, command, job, work, timeout=timeout + 30 if wsl else timeout,
            prompt=stdin, extra_env=env,
        )
    finally:
        if prompt_file:
            prompt_file.unlink(missing_ok=True)
    parsed = parser(stdout, stderr, code, session=session)
    if not parsed['quota_limited']:
        _check_cli_exit(backend, host, code, stderr)
    return dict(backend=backend, host=host, model=model, effort=effort, session=parsed['session'],
                exit_code=code, completed=code == 0 and parsed['completed'] and not parsed['quota_limited'],
                finish_reason=parsed.get('finish_reason'),
                text=parsed['final_text'], message=diagnostic_fn(parsed['raw_message']),
                **_quota_metadata(parsed, config, backend, model),
                **metadata)


def run_coding_turn(
    *, backend: str, job: Path, work: Path, config: dict, model: str, effort: str, prompt: str,
    capture_fn, diagnostic_fn, plain_file_fn, session=None, timeout=2400, preflight_fn=None, run_tag=None,
) -> dict:
    if backend == AGY_BACKEND:
        result = run_gemini_agy_turn(job=job, work=work, config=config, prompt=prompt,
                                     capture_fn=capture_fn, diagnostic_fn=diagnostic_fn, model=model,
                                     conversation_id=session, timeout=timeout, stage='stage_3_coding',
                                     preflight_fn=preflight_fn, run_tag=run_tag)
        return dict(result, session=result['conversation_id'], effort=effort)
    return _run_native_turn(
        backend=backend, job=job, work=work, config=config, model=model, effort=effort, prompt=prompt,
        capture_fn=capture_fn, diagnostic_fn=diagnostic_fn, plain_file_fn=plain_file_fn,
        session=session, timeout=timeout, stage='stage_3_coding', preflight_fn=preflight_fn,
        run_tag=run_tag,
    )


def run_design_review_turn(
    *, backend: str, job: Path, work: Path, config: dict, model: str, effort: str, prompt: str,
    capture_fn, diagnostic_fn, plain_file_fn, session=None, timeout=900,
    stage='stage_2b_design_review', preflight_fn=None, blind=False, run_tag=None,
) -> dict:
    return _run_native_turn(
        backend=backend, job=job, work=work, config=config, model=model, effort=effort, prompt=prompt,
        capture_fn=capture_fn, diagnostic_fn=diagnostic_fn, plain_file_fn=plain_file_fn,
        session=session, timeout=timeout, stage=stage, preflight_fn=preflight_fn, blind=blind, run_tag=run_tag,
    )


def run_audit_turn(**kwargs) -> dict:
    """Dispatch a Stage 5 audit/healthcheck turn (Codex fast-path default, pluggable OpenCode)."""
    kwargs.setdefault('stage', 'stage_5_dual_audit')
    return run_design_review_turn(**kwargs)


def resolve_agy_executable(config: dict | None = None) -> str:
    config = config or {}
    explicit = config.get('agy')
    if explicit:
        path = Path(explicit)
        if path.is_file():
            return str(path)
        raise ValueError(f'指定的 agy 可执行文件不存在：{explicit}')
    default_win = Path(os.environ.get('LOCALAPPDATA', '')) / 'agy' / 'bin' / 'agy.exe'
    if default_win.is_file():
        return str(default_win)
    found = shutil.which('agy.exe') or shutil.which('agy')
    if found:
        return found
    raise ValueError('未找到本地 Antigravity CLI (agy.exe)，请检查安装路径')


def build_agy_command(
    agy_path: str,
    model: str = AGY_NEON_MODEL,
    *,
    prompt: str = '',
    conversation_id: str | None = None,
    add_dirs: tuple[Path, ...] = (),
    blind=False,
) -> list[str]:
    """Build headless Antigravity CLI command for local Gemini 4 Neon (XHigh)."""
    command = [
        str(agy_path),
        '--model', model,
        '--output-format', 'json',
        *([] if blind else ['--dangerously-skip-permissions']),
    ]
    for directory in add_dirs:
        command.extend(['--add-dir', str(directory)])
    if conversation_id:
        command.extend(['--resume', conversation_id])
    # `-p=...` avoids flag-value parsing ambiguity when `--model` precedes `-p`.
    command.append(f'-p={prompt}')
    return command


def parse_agy_json(stdout: str, stderr: str, exit_code: int | None) -> dict:
    raw = stdout.strip()
    data = {}
    if raw:
        try:
            data = json.loads(raw)
        except ValueError:
            data = {}
    if not isinstance(data, dict):
        data = {}
    status = str(data.get('status') or '').upper()
    response_text = str(data.get('response') or '')
    quota = quota_fields([data] if status != 'SUCCESS' else (),
                         (stderr or raw) if exit_code not in (0, None) else '')
    return dict(
        **quota,
        conversation_id=data.get('conversation_id'),
        exit_code=exit_code,
        completed=(exit_code == 0 and status == 'SUCCESS' and not quota['quota_limited']),
        text=response_text,
        raw_message=response_text or stderr or raw,
        usage=data.get('usage') or {},
    )


def run_gemini_agy_turn(
    *,
    job: Path,
    work: Path,
    config: dict | None,
    prompt: str,
    capture_fn,
    diagnostic_fn,
    model: str = AGY_NEON_MODEL,
    conversation_id: str | None = None,
    timeout: int = 1200,
    stage: str = 'stage_2a_design_draft',
    preflight_fn=None,
    blind=False,
    run_tag=None,
) -> dict:
    """Execute local Gemini on the configured host."""
    host = (config or {}).get('execution_host') or runtime_placement.require_stage_host(stage)
    wsl = host == 'wsl'
    if blind and not wsl:
        raise ValueError('Antigravity R1 需要已配置的 WSL 文件系统隔离')
    if wsl:
        _preflight(AGY_BACKEND, coding=stage == 'stage_3_coding', preflight_fn=preflight_fn)
        command = build_wsl_agy_command(work, model, prompt=prompt, conversation_id=conversation_id,
                                        timeout_seconds=timeout, blind=blind, run_tag=run_tag)
    else:
        command = build_agy_command(resolve_agy_executable(config), model, prompt=prompt,
                                    conversation_id=conversation_id, add_dirs=(work,), blind=blind)
    stdout, stderr, code, metadata = _capture_model(
        capture_fn, command, job, work, timeout=timeout + 30 if wsl else timeout,
    )
    parsed = parse_agy_json(stdout, stderr, code)
    if not parsed['quota_limited']:
        _check_cli_exit(AGY_BACKEND, host, code, stderr)
    parsed['message'] = diagnostic_fn(parsed.pop('raw_message'))
    return dict(parsed, backend=AGY_BACKEND, host=host, model=model,
                **_quota_metadata(parsed, config, AGY_BACKEND, model), **metadata)


def run_gemini_web_turn(
    *,
    job: Path,
    work: Path,
    config: dict | None,
    prompt: str,
    diagnostic_fn,
    model: str = GEMINI_WEB_MODEL,
    timeout: int = 1200,
    phase: str = 'design_draft',
    schema: str = 'freeform-text-v1',
    web_executor=None,
    input_sha256=None,
    web_root=None,
) -> dict:
    """Execute Gemini via the web-side Neon channel (`gemini_web.py`, zero local agy quota)."""
    import hashlib
    import gemini_web

    binding_hash = input_sha256 or hashlib.sha256(f'{phase}\n{prompt}'.encode('utf-8')).hexdigest()
    if not re.fullmatch(r'[A-Za-z0-9_-]+', phase) or not re.fullmatch(r'[a-f0-9]{64}', binding_hash):
        raise ValueError('网页阶段或完整输入指纹无效')
    web_root = (web_root if web_root is not None else work / '.gemini_web') / phase / binding_hash
    web_root.mkdir(parents=True, exist_ok=True)
    try:
        if web_executor is not None:
            raw_text = web_executor(
                root=web_root, phase=phase, schema=schema,
                binding_hash=binding_hash, instruction=prompt, deadline=timeout,
            )
        else:
            routing = gemini_web.route(job, phase)
            if input_sha256 and phase == 'r1':
                gemini_web.require_blind_channel(web_root, routing)
            raw_text = gemini_web.execute(
                web_root, phase, schema, binding_hash, prompt, timeout, routing,
                freeze_input=input_sha256 is not None, require_input=input_sha256 is not None,
            )
        if isinstance(raw_text, tuple):
            _, raw_text, _ = raw_text
        text = raw_text if isinstance(raw_text, str) else json.dumps(raw_text, ensure_ascii=False)
        return dict(
            backend=GEMINI_WEB_BACKEND,
            host='web',
            model=model,
            conversation_id=binding_hash[:16],
            exit_code=0,
            completed=isinstance(raw_text, (str, dict)) and bool(text.strip()),
            text=text,
            message=diagnostic_fn(text[:300]),
            usage=None,
            **_quota_metadata(quota_fields(), config, GEMINI_WEB_BACKEND, model),
        )
    except Exception as exc:
        quota = quota_fields([{'code': getattr(exc, 'code', None), 'message': str(exc),
                               'resets_at': getattr(exc, 'resets_at', None)}])
        return dict(
            backend=GEMINI_WEB_BACKEND,
            host='web',
            model=model,
            conversation_id=binding_hash[:16],
            exit_code=1,
            completed=False,
            text='',
            message=diagnostic_fn(f'网页端 Neon 调用失败（禁止静默回退本地 agy）：{exc}'),
            usage=None,
            **_quota_metadata(quota, config, GEMINI_WEB_BACKEND, model),
        )


def run_gemini_turn(
    *,
    backend: str = AGY_BACKEND,
    job: Path,
    work: Path,
    config: dict | None,
    prompt: str,
    capture_fn,
    diagnostic_fn,
    model: str | None = None,
    conversation_id: str | None = None,
    timeout: int = 1200,
    stage: str = 'stage_2a_design_draft',
    phase: str | None = None,
    preflight_fn=None,
    web_executor=None,
    input_sha256=None,
    web_root=None,
    blind=False,
    run_tag=None,
) -> dict:
    """Strict dispatcher between web-side Neon (`gemini_web`) and local Antigravity CLI (`agy_cli`).

    Never silently falls back between web and local backends.
    """
    if backend == GEMINI_WEB_BACKEND:
        return run_gemini_web_turn(
            job=job,
            work=work,
            config=config,
            prompt=prompt,
            diagnostic_fn=diagnostic_fn,
            model=model or GEMINI_WEB_MODEL,
            timeout=timeout,
            phase=phase or stage,
            web_executor=web_executor,
            input_sha256=input_sha256,
            web_root=web_root,
        )
    if backend == AGY_BACKEND:
        return run_gemini_agy_turn(
            job=job,
            work=work,
            config=config,
            prompt=prompt,
            capture_fn=capture_fn,
            diagnostic_fn=diagnostic_fn,
            model=model or AGY_NEON_MODEL,
            conversation_id=conversation_id,
            timeout=timeout,
            stage=stage,
            preflight_fn=preflight_fn,
            blind=blind,
            run_tag=run_tag,
        )
    raise ValueError(f'不支持的 Gemini 后端：{backend}')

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

import runtime_placement


CODEX_BACKEND = 'codex_cli'
OPENCODE_BACKEND = 'opencode_cli'
AGY_BACKEND = 'agy_cli'
GEMINI_WEB_BACKEND = 'gemini_web'
AGY_NEON_MODEL = 'gemini-4-neon-xhigh'
GEMINI_WEB_MODEL = 'gemini-web-task-neon'
UUID_RE = re.compile(r'[0-9a-f-]{36}')

_QUOTA_PATTERNS = (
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
) -> list[str]:
    """Native Codex CLI fast-path preserving all tuned flags without dilution."""
    command = [
        str(codex_path), 'exec',
        '--dangerously-bypass-approvals-and-sandbox', '--skip-git-repo-check',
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
    errors, completed, final = [], False, ''
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        kind = event.get('type')
        if kind == 'thread.started' and UUID_RE.fullmatch(event.get('thread_id', '')):
            session = event['thread_id']
        elif kind in ('error', 'turn.failed'):
            errors.append(event.get('message') or event.get('error', {}).get('message', ''))
        elif kind == 'turn.completed':
            completed = True
        elif kind == 'item.completed' and event.get('item', {}).get('type') == 'agent_message':
            final = event['item'].get('text', '')
    raw_msg = '\n'.join(filter(None, errors[-2:])) or final or stderr
    quota_reason = detect_quota_error(f'{raw_msg}\n{stderr}\n{stdout[-2000:]}')
    return dict(
        session=session,
        exit_code=exit_code,
        completed=completed,
        raw_message=raw_msg,
        final_text=final,
        quota_limited=bool(quota_reason),
        quota_reason=quota_reason,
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
    errors, completed, chunks = [], False, []
    finish_reason = None
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event.get('sessionID'), str) and event['sessionID']:
            session = event['sessionID']
        kind = event.get('type')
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
            msg = event.get('message') or (event.get('error') or {}).get('message') or str(event)
            errors.append(str(msg))
    final = ''.join(chunks).strip()
    raw_msg = '\n'.join(filter(None, errors[-2:])) or final or stderr
    quota_reason = detect_quota_error(f'{raw_msg}\n{stderr}\n{stdout[-2000:]}')
    return dict(
        session=session,
        exit_code=exit_code,
        completed=completed or (exit_code == 0 and bool(final)),
        finish_reason=finish_reason,
        raw_message=raw_msg,
        final_text=final,
        quota_limited=bool(quota_reason),
        quota_reason=quota_reason,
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
) -> list[str]:
    """Native Codex fast-path pinned to WSL2 Linux binary (no flag dilution, no Windows fallback)."""
    work_wsl = runtime_placement.win_to_wsl_path(work)
    bin_path = runtime_placement.wsl_binary_for(CODEX_BACKEND, placement)
    inner = build_codex_command(bin_path, Path(work_wsl), model, effort, session=session)
    # Ensure POSIX path string inside WSL command
    inner = [work_wsl if item == str(Path(work_wsl)) else item for item in inner]
    return runtime_placement.build_wsl_command(
        inner, work_wsl=work_wsl, timeout_seconds=timeout_seconds,
        extra_env=_wsl_lake_env(), placement=placement,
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
        extra_env={**opencode_max_permission_env(), **_wsl_lake_env()}, placement=placement,
    )


def build_wsl_agy_command(
    work: Path,
    model: str = AGY_NEON_MODEL,
    *,
    prompt: str = '',
    conversation_id: str | None = None,
    timeout_seconds: int | None = None,
    placement: dict | None = None,
) -> list[str]:
    """Antigravity Gemini CLI pinned to WSL2 native Linux binary."""
    work_wsl = runtime_placement.win_to_wsl_path(work)
    bin_path = runtime_placement.wsl_binary_for(AGY_BACKEND, placement)
    inner = [
        bin_path,
        '--model', model,
        '--output-format', 'json',
        '--dangerously-skip-permissions',
        '--add-dir', work_wsl,
    ]
    if conversation_id:
        inner.extend(['--resume', conversation_id])
    inner.append(f'-p={prompt}')
    return runtime_placement.build_wsl_command(
        inner, work_wsl=work_wsl, timeout_seconds=timeout_seconds,
        extra_env=_wsl_lake_env(), placement=placement,
    )


def run_coding_turn(
    *,
    backend: str,
    job: Path,
    work: Path,
    config: dict,
    model: str,
    effort: str,
    prompt: str,
    capture_fn,
    diagnostic_fn,
    plain_file_fn,
    session: str | None = None,
    timeout: int = 2400,
    preflight_fn=None,
) -> dict:
    """Dispatch a Stage 3 coding turn via native Codex or pluggable OpenCode.

    Enforces `runtime_placement.json` (`stage_3_coding` -> `wsl`) unless explicitly
    overridden via `config['execution_host'] = 'windows'` in legacy/unit tests.
    Never silently falls back from WSL2 to Windows.
    """
    host = config.get('execution_host') or runtime_placement.require_stage_host('stage_3_coding')
    if host == 'wsl':
        (preflight_fn or runtime_placement.preflight_wsl)(backend, check_venv=True, check_qmt=True)
        if backend == CODEX_BACKEND:
            command = build_wsl_codex_command(work, model, effort, session=session, timeout_seconds=timeout)
            try:
                result = capture_fn(command, job, work, timeout=timeout + 30, prompt=prompt)
                stdout, stderr, exit_code = result.stdout, result.stderr, result.returncode
            except subprocess.TimeoutExpired as exc:
                stdout = (exc.stdout or b'').decode('utf-8', errors='replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')
                stderr, exit_code = f'WSL Codex 会话超过 {timeout} 秒', None
            parsed = parse_codex_jsonl(stdout, stderr, exit_code, session=session)
            return dict(
                backend=CODEX_BACKEND, host='wsl', model=model, effort=effort,
                session=parsed['session'], exit_code=parsed['exit_code'],
                completed=parsed['completed'], message=diagnostic_fn(parsed['raw_message']),
                quota_limited=parsed.get('quota_limited', False),
                quota_reason=parsed.get('quota_reason'),
            )
        if backend == OPENCODE_BACKEND:
            prompt_file = None
            prompt_file_wsl = None
            if len(prompt) > 6000:
                tmp_dir = work / '.tmp'
                tmp_dir.mkdir(exist_ok=True)
                prompt_file = tmp_dir / 'opencode_prompt.txt'
                prompt_file.write_text(prompt, encoding='utf-8')
                prompt_file_wsl = runtime_placement.win_to_wsl_path(prompt_file)
                command = build_wsl_opencode_command(
                    work, model, effort, session=session, auto_approve=True,
                    prompt_arg='Read and execute all instructions in the attached prompt file.',
                    prompt_file_wsl=prompt_file_wsl, timeout_seconds=timeout,
                )
            else:
                command = build_wsl_opencode_command(
                    work, model, effort, session=session, auto_approve=True,
                    prompt_arg=prompt, timeout_seconds=timeout,
                )
            try:
                result = capture_fn(command, job, work, timeout=timeout + 30, prompt=None)
                stdout, stderr, exit_code = result.stdout, result.stderr, result.returncode
            except subprocess.TimeoutExpired as exc:
                stdout = (exc.stdout or b'').decode('utf-8', errors='replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')
                stderr, exit_code = f'WSL OpenCode 会话超过 {timeout} 秒', None
            finally:
                if prompt_file is not None:
                    try:
                        prompt_file.unlink(missing_ok=True)
                    except OSError:
                        pass
            parsed = parse_opencode_jsonl(stdout, stderr, exit_code, session=session)
            return dict(
                backend=OPENCODE_BACKEND, host='wsl', model=model, effort=effort,
                session=parsed['session'], exit_code=parsed['exit_code'],
                completed=parsed['completed'], message=diagnostic_fn(parsed['raw_message']),
                quota_limited=parsed.get('quota_limited', False),
                quota_reason=parsed.get('quota_reason'),
            )
        raise ValueError(f'不支持的编码后端：{backend}')

    if backend == CODEX_BACKEND:
        codex_path = str(plain_file_fn(config['codex']))
        command = build_codex_command(codex_path, work, model, effort, session=session)
        try:
            result = capture_fn(command, job, work, timeout=timeout, prompt=prompt)
            stdout, stderr, exit_code = result.stdout, result.stderr, result.returncode
        except subprocess.TimeoutExpired as exc:
            stdout = (exc.stdout or b'').decode('utf-8', errors='replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')
            stderr, exit_code = f'Codex 会话超过 {timeout} 秒', None
        parsed = parse_codex_jsonl(stdout, stderr, exit_code, session=session)
        return dict(
            backend=CODEX_BACKEND,
            model=model,
            effort=effort,
            session=parsed['session'],
            exit_code=parsed['exit_code'],
            completed=parsed['completed'],
            message=diagnostic_fn(parsed['raw_message']),
        )

    if backend == OPENCODE_BACKEND:
        opencode_path = resolve_opencode_executable(config)
        # Pass long prompt via a temporary file inside work/.tmp or stdin to avoid Windows argv length limits.
        use_file = len(prompt) > 6000
        prompt_file = None
        if use_file:
            tmp_dir = work / '.tmp'
            tmp_dir.mkdir(exist_ok=True)
            prompt_file = tmp_dir / 'opencode_prompt.txt'
            prompt_file.write_text(prompt, encoding='utf-8')
            command = build_opencode_command(
                opencode_path, work, model, effort, session=session,
                auto_approve=True,
                prompt_arg='Read and execute all instructions in the attached prompt file.',
            )
            command.extend(['-f', str(prompt_file)])
            stdin_payload = None
        else:
            command = build_opencode_command(
                opencode_path, work, model, effort, session=session,
                auto_approve=True, prompt_arg=prompt,
            )
            stdin_payload = None
        try:
            try:
                result = capture_fn(
                    command, job, work, timeout=timeout, prompt=stdin_payload,
                    extra_env=opencode_max_permission_env(),
                )
            except TypeError:
                result = capture_fn(command, job, work, timeout=timeout, prompt=stdin_payload)
            stdout, stderr, exit_code = result.stdout, result.stderr, result.returncode
        except subprocess.TimeoutExpired as exc:
            stdout = (exc.stdout or b'').decode('utf-8', errors='replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')
            stderr, exit_code = f'OpenCode 会话超过 {timeout} 秒', None
        finally:
            if prompt_file is not None:
                try:
                    prompt_file.unlink(missing_ok=True)
                except OSError:
                    pass
        parsed = parse_opencode_jsonl(stdout, stderr, exit_code, session=session)
        return dict(
            backend=OPENCODE_BACKEND,
            model=model,
            effort=effort,
            session=parsed['session'],
            exit_code=parsed['exit_code'],
            completed=parsed['completed'],
            message=diagnostic_fn(parsed['raw_message']),
            quota_limited=parsed.get('quota_limited', False),
            quota_reason=parsed.get('quota_reason'),
        )

    raise ValueError(f'不支持的编码后端：{backend}')


def run_design_review_turn(
    *,
    backend: str,
    job: Path,
    work: Path,
    config: dict,
    model: str,
    effort: str,
    prompt: str,
    capture_fn,
    diagnostic_fn,
    plain_file_fn,
    session: str | None = None,
    timeout: int = 900,
    stage: str = 'stage_2b_design_review',
    preflight_fn=None,
) -> dict:
    """Dispatch a Stage 2B design-review or Stage 5 audit turn via native Codex or pluggable OpenCode."""
    host = (config or {}).get('execution_host') or runtime_placement.require_stage_host(stage)
    if host == 'wsl':
        (preflight_fn or runtime_placement.preflight_wsl)(backend, check_venv=False, check_qmt=False)
        if backend == CODEX_BACKEND:
            command = build_wsl_codex_command(work, model, effort, session=session, timeout_seconds=timeout)
            try:
                result = capture_fn(command, job, work, timeout=timeout + 30, prompt=prompt)
                stdout, stderr, exit_code = result.stdout, result.stderr, result.returncode
            except subprocess.TimeoutExpired as exc:
                stdout = (exc.stdout or b'').decode('utf-8', errors='replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')
                stderr, exit_code = f'WSL Codex 评审会话超过 {timeout} 秒', None
            parsed = parse_codex_jsonl(stdout, stderr, exit_code, session=session)
        elif backend == OPENCODE_BACKEND:
            prompt_file = None
            if len(prompt) > 6000:
                tmp_dir = work / '.tmp'
                tmp_dir.mkdir(exist_ok=True)
                prompt_file = tmp_dir / 'opencode_review_prompt.txt'
                prompt_file.write_text(prompt, encoding='utf-8')
                command = build_wsl_opencode_command(
                    work, model, effort, session=session, auto_approve=True,
                    prompt_arg='Read and execute all instructions in the attached prompt file.',
                    prompt_file_wsl=runtime_placement.win_to_wsl_path(prompt_file),
                    timeout_seconds=timeout,
                )
            else:
                command = build_wsl_opencode_command(
                    work, model, effort, session=session, auto_approve=True,
                    prompt_arg=prompt, timeout_seconds=timeout,
                )
            try:
                result = capture_fn(command, job, work, timeout=timeout + 30, prompt=None)
                stdout, stderr, exit_code = result.stdout, result.stderr, result.returncode
            except subprocess.TimeoutExpired as exc:
                stdout = (exc.stdout or b'').decode('utf-8', errors='replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')
                stderr, exit_code = f'WSL OpenCode 评审会话超过 {timeout} 秒', None
            finally:
                if prompt_file is not None:
                    try:
                        prompt_file.unlink(missing_ok=True)
                    except OSError:
                        pass
            parsed = parse_opencode_jsonl(stdout, stderr, exit_code, session=session)
        else:
            raise ValueError(f'不支持的评审后端：{backend}')
        return dict(
            backend=backend,
            host='wsl',
            model=model,
            effort=effort,
            session=parsed['session'],
            exit_code=parsed['exit_code'],
            completed=parsed['completed'],
            text=parsed['final_text'],
            message=diagnostic_fn(parsed['raw_message']),
        )

    if backend == CODEX_BACKEND:
        codex_path = str(plain_file_fn(config['codex']))
        command = build_codex_command(codex_path, work, model, effort, session=session)
        try:
            result = capture_fn(command, job, work, timeout=timeout, prompt=prompt)
            stdout, stderr, exit_code = result.stdout, result.stderr, result.returncode
        except subprocess.TimeoutExpired as exc:
            stdout = (exc.stdout or b'').decode('utf-8', errors='replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')
            stderr, exit_code = f'Codex 会话超过 {timeout} 秒', None
        parsed = parse_codex_jsonl(stdout, stderr, exit_code, session=session)
    elif backend == OPENCODE_BACKEND:
        opencode_path = resolve_opencode_executable(config)
        use_file = len(prompt) > 6000
        prompt_file = None
        if use_file:
            tmp_dir = work / '.tmp'
            tmp_dir.mkdir(exist_ok=True)
            prompt_file = tmp_dir / 'opencode_review_prompt.txt'
            prompt_file.write_text(prompt, encoding='utf-8')
            command = build_opencode_command(
                opencode_path, work, model, effort, session=session,
                auto_approve=True,
                prompt_arg='Read and execute all instructions in the attached prompt file.',
            )
            command.extend(['-f', str(prompt_file)])
        else:
            command = build_opencode_command(
                opencode_path, work, model, effort, session=session,
                auto_approve=True, prompt_arg=prompt,
            )
        try:
            try:
                result = capture_fn(
                    command, job, work, timeout=timeout, prompt=None,
                    extra_env=opencode_max_permission_env(),
                )
            except TypeError:
                result = capture_fn(command, job, work, timeout=timeout, prompt=None)
            stdout, stderr, exit_code = result.stdout, result.stderr, result.returncode
        except subprocess.TimeoutExpired as exc:
            stdout = (exc.stdout or b'').decode('utf-8', errors='replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')
            stderr, exit_code = f'OpenCode 会话超过 {timeout} 秒', None
        finally:
            if prompt_file is not None:
                try:
                    prompt_file.unlink(missing_ok=True)
                except OSError:
                    pass
        parsed = parse_opencode_jsonl(stdout, stderr, exit_code, session=session)
    else:
        raise ValueError(f'不支持的评审后端：{backend}')
    return dict(
        backend=backend,
        model=model,
        effort=effort,
        session=parsed['session'],
        exit_code=parsed['exit_code'],
        completed=parsed['completed'],
        text=parsed['final_text'],
        message=diagnostic_fn(parsed['raw_message']),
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
) -> list[str]:
    """Build headless Antigravity CLI command for local Gemini 4 Neon (XHigh)."""
    command = [
        str(agy_path),
        '--model', model,
        '--output-format', 'json',
        '--dangerously-skip-permissions',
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
    status = str(data.get('status') or '').upper()
    response_text = str(data.get('response') or '')
    return dict(
        conversation_id=data.get('conversation_id'),
        exit_code=exit_code,
        completed=(exit_code == 0 and status == 'SUCCESS'),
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
) -> dict:
    """Execute local Gemini (Stage 2A design or Stage 5 audit) via Antigravity CLI Neon."""
    host = (config or {}).get('execution_host') or runtime_placement.require_stage_host(stage)
    if host == 'wsl':
        (preflight_fn or runtime_placement.preflight_wsl)(AGY_BACKEND, check_venv=False, check_qmt=False)
        command = build_wsl_agy_command(
            work, model, prompt=prompt, conversation_id=conversation_id, timeout_seconds=timeout,
        )
        try:
            result = capture_fn(command, job, work, timeout=timeout + 30, prompt=None)
            stdout, stderr, exit_code = result.stdout, result.stderr, result.returncode
        except subprocess.TimeoutExpired as exc:
            stdout = (exc.stdout or b'').decode('utf-8', errors='replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')
            stderr, exit_code = f'WSL Antigravity CLI 会话超过 {timeout} 秒', None
        parsed = parse_agy_json(stdout, stderr, exit_code)
        return dict(
            backend=AGY_BACKEND,
            host='wsl',
            model=model,
            conversation_id=parsed['conversation_id'],
            exit_code=parsed['exit_code'],
            completed=parsed['completed'],
            text=parsed['text'],
            message=diagnostic_fn(parsed['raw_message']),
            usage=parsed['usage'],
        )

    agy_path = resolve_agy_executable(config)
    command = build_agy_command(
        agy_path, model, prompt=prompt, conversation_id=conversation_id, add_dirs=(work,),
    )
    try:
        result = capture_fn(command, job, work, timeout=timeout, prompt=None)
        stdout, stderr, exit_code = result.stdout, result.stderr, result.returncode
    except subprocess.TimeoutExpired as exc:
        stdout = (exc.stdout or b'').decode('utf-8', errors='replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')
        stderr, exit_code = f'Antigravity CLI 会话超过 {timeout} 秒', None
    parsed = parse_agy_json(stdout, stderr, exit_code)
    return dict(
        backend=AGY_BACKEND,
        model=model,
        conversation_id=parsed['conversation_id'],
        exit_code=parsed['exit_code'],
        completed=parsed['completed'],
        text=parsed['text'],
        message=diagnostic_fn(parsed['raw_message']),
        usage=parsed['usage'],
    )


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
) -> dict:
    """Execute Gemini via the web-side Neon channel (`gemini_web.py`, zero local agy quota)."""
    import hashlib
    import gemini_web

    web_root = work / '.gemini_web' / phase
    web_root.mkdir(parents=True, exist_ok=True)
    binding_hash = hashlib.sha256(f'{phase}\n{prompt}'.encode('utf-8')).hexdigest()
    try:
        if web_executor is not None:
            raw_text = web_executor(
                root=web_root, phase=phase, schema=schema,
                binding_hash=binding_hash, instruction=prompt, deadline=timeout,
            )
        else:
            pilot_root = Path((config or {}).get('gemini_web_pilot_root') or job.parent)
            routing = gemini_web.route(pilot_root, phase)
            raw_text = gemini_web.execute(
                web_root, phase, schema, binding_hash, prompt, timeout, routing,
            )
        text = raw_text if isinstance(raw_text, str) else json.dumps(raw_text, ensure_ascii=False)
        return dict(
            backend=GEMINI_WEB_BACKEND,
            host='web',
            model=model,
            conversation_id=binding_hash[:16],
            exit_code=0,
            completed=bool(text.strip()),
            text=text,
            message=diagnostic_fn(text[:300]),
            usage=None,
        )
    except Exception as exc:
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
        )
    raise ValueError(f'不支持的 Gemini 后端：{backend}')

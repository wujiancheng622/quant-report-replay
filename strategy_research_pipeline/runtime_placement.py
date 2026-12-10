"""Hard-coded Scheme B runtime placement (Windows vs WSL2 Linux) with fail-fast checks.

Prevents any LLM or runtime caller from silently switching execution hosts.
If a stage is pinned to WSL2 and WSL2 / native Linux binary / venv / QMT is unavailable,
execution halts immediately with RuntimeError (never silently falls back to Windows).
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
from time import monotonic
import uuid


DEFAULT_PLACEMENT = Path(__file__).with_name('runtime_placement.json')
VALID_HOSTS = {'windows', 'wsl'}
REQUIRED_STAGES = (
    'qmt_market_gateway',
    'stage_0_pdf_extract',
    'stage_1_capability_gate',
    'stage_2a_design_draft',
    'stage_2b_design_review',
    'stage_3_coding',
    'stage_4_managed_replay_and_v1',
    'stage_5_dual_audit',
    'stage_6_final_adjudication',
)
WIN_DRIVE_RE = re.compile(r'^([A-Za-z]):[\\/](.*)$')


def load_placement(path: Path | str = DEFAULT_PLACEMENT) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as exc:
        raise ValueError(f'无法读取环境固化配置 {path}：{exc}') from None
    if not isinstance(data, dict) or data.get('fail_fast_no_fallback') is not True:
        raise ValueError('环境固化配置必须显式启用 fail_fast_no_fallback=true，禁止静默降级')
    stages = data.get('stages')
    if not isinstance(stages, dict):
        raise ValueError('环境固化配置缺少 stages 映射')
    missing = [s for s in REQUIRED_STAGES if s not in stages]
    if missing:
        raise ValueError(f'环境固化配置缺少必需阶段：{", ".join(missing)}')
    for stage, host in stages.items():
        if host not in VALID_HOSTS:
            raise ValueError(f'阶段 {stage} 绑定了非法执行环境：{host}')
    wsl = data.get('wsl')
    if not isinstance(wsl, dict):
        raise ValueError('环境固化配置缺少 wsl 区块')
    binaries = wsl.get('binaries') or {}
    for backend, bin_path in binaries.items():
        if not isinstance(bin_path, str) or not bin_path.startswith('/') or bin_path.startswith('/mnt/'):
            raise ValueError(f'WSL 二进制 {backend} 必须为原生 Linux 路径且禁止指向 /mnt/：{bin_path}')
    return data


def require_stage_host(stage: str, *, expected_host: str | None = None, placement: dict | None = None) -> str:
    cfg = placement if placement is not None else load_placement()
    stages = cfg['stages']
    if stage not in stages:
        raise RuntimeError(f'未登记的执行阶段，禁止自由选择环境：{stage}')
    host = stages[stage]
    if expected_host is not None and host != expected_host:
        raise RuntimeError(f'阶段 {stage} 已硬性固定在 {host}，禁止在 {expected_host} 执行')
    return host


def wsl_binary_for(backend: str, placement: dict | None = None) -> str:
    cfg = placement if placement is not None else load_placement()
    binaries = cfg['wsl']['binaries']
    if backend not in binaries:
        raise RuntimeError(f'WSL 环境未登记该后端：{backend}')
    bin_path = binaries[backend]
    if not bin_path.startswith('/') or bin_path.startswith('/mnt/'):
        raise RuntimeError(f'拒绝非原生 Linux 路径：{bin_path}')
    return bin_path


def win_to_wsl_path(path: Path | str) -> str:
    raw = str(path).strip()
    if raw.startswith('/'):
        return raw
    match = WIN_DRIVE_RE.match(raw)
    if not match:
        raise ValueError(f'无法转换为 WSL 路径（需要绝对盘符路径）：{raw}')
    drive = match.group(1).lower()
    rest = match.group(2).replace('\\', '/')
    return f'/mnt/{drive}/{rest}'


def build_wsl_command(
    inner_argv: list[str],
    *,
    work_wsl: str,
    timeout_seconds: int | None = None,
    extra_env: dict[str, str] | None = None,
    placement: dict | None = None,
) -> list[str]:
    """Wrap a native Linux command for deterministic, isolated WSL2 execution with orphan cleanup."""
    cfg = placement if placement is not None else load_placement()
    wsl = cfg['wsl']
    run_tag = f'qwl_{uuid.uuid4().hex}'
    env_pairs = {
        'HOME': wsl['home'],
        'USER': wsl['user'],
        'PATH': wsl['clean_path'],
        'LANG': 'C.UTF-8',
        'LC_ALL': 'C.UTF-8',
        'QUANT_WSL_RUN_TAG': run_tag,
    }
    if extra_env:
        if 'QUANT_WSL_RUN_TAG' in extra_env:
            raise ValueError('QUANT_WSL_RUN_TAG 由启动器保留')
        for k, v in extra_env.items():
            if isinstance(k, str) and isinstance(v, str):
                env_pairs[k] = v
    env_cmd = ['env', '-i', *(f'{k}={v}' for k, v in env_pairs.items())]
    return [
        sys.executable, '-B', str(Path(__file__).resolve()), '--wsl-lease', run_tag,
        wsl['distro'], wsl['user'], '--exec', '/usr/bin/python3', '-B',
        win_to_wsl_path(Path(__file__).with_name('wsl_run_guard.py').resolve()),
        'run' if wsl.get('systemd_scope', True) else 'run-session',
        run_tag, str(max(0, int(timeout_seconds or 0))), work_wsl, *env_cmd, *inner_argv,
    ]


def _run_with_windows_lease(tag, distro, user, *command):
    wsl = ['wsl.exe', '-d', distro, '-u', user]
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    worker = subprocess.Popen([*wsl, *command], stdin=sys.stdin, creationflags=flags)
    refresh = [*wsl, '--exec', '/usr/bin/touch', '-c', f'/tmp/qwl_hb_{tag}']
    next_refresh = monotonic() + 5
    try:
        while True:
            try:
                return worker.wait(timeout=max(0, next_refresh - monotonic()))
            except subprocess.TimeoutExpired:
                pass
            next_refresh += 5
            try:
                subprocess.run(refresh, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=2, creationflags=flags)
            except (OSError, subprocess.TimeoutExpired):
                # Linux independently expires the lease when renewals stop.
                pass
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait()


def preflight_wsl(
    backend: str,
    *,
    check_venv: bool = False,
    check_qmt: bool = False,
    runner=subprocess.run,
    placement: dict | None = None,
) -> dict:
    """Fail-fast preflight verifying WSL2, native Linux binary, and optional venv/QMT."""
    cfg = placement if placement is not None else load_placement()
    wsl = cfg['wsl']
    bin_path = wsl_binary_for(backend, cfg)
    checks = [
        f'test -x {shlex.quote(bin_path)} || {{ echo "MISSING_BIN:{bin_path}"; exit 11; }}',
    ]
    if check_venv:
        venv_py = wsl['python_venv']
        checks.append(f'test -x {shlex.quote(venv_py)} || {{ echo "MISSING_VENV:{venv_py}"; exit 12; }}')
    if check_qmt:
        qmt_url = wsl['qmt_health_url']
        checks.append(f'curl -fsS -m 3 {shlex.quote(qmt_url)} >/dev/null || {{ echo "QMT_UNREACHABLE:{qmt_url}"; exit 13; }}')
    checks.append('echo PREFLIGHT_OK')
    cmd = build_wsl_command(
        ['bash', '-lc', ' && '.join(checks)],
        work_wsl=wsl['home'],
        timeout_seconds=15,
        placement=cfg,
    )
    res = runner(
        cmd, capture_output=True, text=True, encoding='utf-8', errors='replace',
        timeout=20, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    if res.returncode != 0 or 'PREFLIGHT_OK' not in (res.stdout or ''):
        detail = ((res.stdout or '') + '\n' + (res.stderr or '')).strip()[:300]
        raise RuntimeError(
            f'WSL2 环境硬校验失败（禁止降级回 Windows）：backend={backend} rc={res.returncode} detail={detail}'
        )
    return dict(
        ok=True,
        distro=wsl['distro'],
        user=wsl['user'],
        backend=backend,
        binary=bin_path,
        python_venv=wsl['python_venv'] if check_venv else None,
    )


if __name__ == '__main__' and len(sys.argv) > 1 and sys.argv[1] == '--wsl-lease':
    sys.exit(_run_with_windows_lease(*sys.argv[2:]))

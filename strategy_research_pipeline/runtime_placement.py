"""Hard-coded Scheme B runtime placement (Windows vs WSL2 Linux) with fail-fast checks.

Prevents any LLM or runtime caller from silently switching execution hosts.
If a stage is pinned to WSL2 and WSL2 / native Linux binary / venv / QMT is unavailable,
execution halts immediately with RuntimeError (never silently falls back to Windows).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from time import monotonic, sleep
import uuid

from batch_orchestrator import SharedInfrastructureError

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


class OutcomeUnknown(RuntimeError):
    """The owner has not confirmed that all processes exited."""


def new_run_tag():
    return f'qwl_{uuid.uuid4().hex}'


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
    run_tag: str | None = None,
    blind_backend: str | None = None,
) -> list[str]:
    """Wrap a native Linux command for deterministic, isolated WSL2 execution with orphan cleanup."""
    cfg = placement if placement is not None else load_placement()
    wsl = cfg['wsl']
    run_tag = run_tag or new_run_tag()
    if not re.fullmatch(r'qwl_[0-9a-f]{32}', run_tag):
        raise ValueError('invalid worker tag')
    guard = win_to_wsl_path(Path(__file__).with_name('wsl_run_guard.py').resolve())
    if blind_backend:
        inner_argv = ['/usr/bin/python3', '-B', guard, 'isolate', run_tag, '0',
                      work_wsl, blind_backend, wsl['home'], *inner_argv]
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
        guard,
        'run' if wsl.get('systemd_scope', True) else 'run-session',
        run_tag, str(max(0, int(timeout_seconds or 0))), work_wsl, *env_cmd, *inner_argv,
    ]


def cleanup_wsl(tag):
    if not tag or not re.fullmatch(r'qwl_[0-9a-f]{32}', tag):
        return False
    wsl = load_placement()['wsl']
    guard = win_to_wsl_path(Path(__file__).with_name('wsl_run_guard.py').resolve())
    command = ['wsl.exe', '-d', wsl['distro'], '-u', wsl['user'], '--exec',
               '/usr/bin/python3', '-B', guard, 'cleanup', tag, '0']
    try:
        res = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             timeout=12, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return res.returncode == 0 and json.loads(res.stdout).get('confirmed_exited') is True
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return False


class OwnedProcess:
    """Keep one process tree attributable until its exit is confirmed."""

    def __init__(self, command, on_started, **kwargs):
        self.job = None
        self.process = None
        if os.name == 'nt':
            self._start_windows(command, on_started, kwargs)
        else:
            self.process = subprocess.Popen(command, start_new_session=True, **kwargs)
            try:
                from research_turn import process_identity
                identity = process_identity(self.process.pid)
                on_started(self.process.pid, identity['start'] if identity else None)
            except BaseException:
                if not self.cleanup():
                    raise OutcomeUnknown('无法确认回合进程退出')
                raise

    def _start_windows(self, command, on_started, kwargs):
        import ctypes as c
        from ctypes import wintypes as w

        api = self.api = c.WinDLL('kernel32', use_last_error=True)
        for name, result, arguments in (
            ('CreateJobObjectW', w.HANDLE, (c.c_void_p, w.LPCWSTR)),
            ('SetInformationJobObject', w.BOOL, (w.HANDLE, c.c_int, c.c_void_p, w.DWORD)),
            ('AssignProcessToJobObject', w.BOOL, (w.HANDLE, w.HANDLE)),
            ('QueryInformationJobObject', w.BOOL, (w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.c_void_p)),
            ('TerminateJobObject', w.BOOL, (w.HANDLE, w.UINT)),
            ('GetProcessTimes', w.BOOL, (w.HANDLE, *(c.POINTER(w.FILETIME),) * 4)),
            ('CloseHandle', w.BOOL, (w.HANDLE,)),
        ):
            fn = getattr(api, name)
            fn.restype, fn.argtypes = result, arguments

        class BasicLimits(c.Structure):
            _fields_ = [('process_time', c.c_longlong), ('job_time', c.c_longlong), ('flags', w.DWORD),
                        ('min_working_set', c.c_size_t), ('max_working_set', c.c_size_t),
                        ('active_limit', w.DWORD), ('affinity', c.c_size_t), ('priority', w.DWORD),
                        ('scheduling', w.DWORD)]

        class Limits(c.Structure):
            _fields_ = [('basic', BasicLimits), ('io', c.c_ulonglong * 6),
                        ('memory', c.c_size_t * 4)]

        self.job = api.CreateJobObjectW(None, None)
        assigned = False
        try:
            limits = Limits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not self.job or not api.SetInformationJobObject(self.job, 9, c.byref(limits), c.sizeof(limits)):
                raise c.WinError(c.get_last_error())
            flags = kwargs.pop('creationflags', 0) | 0x00000004  # CREATE_SUSPENDED
            self.process = subprocess.Popen(command, creationflags=flags, **kwargs)
            handle = w.HANDLE(int(self.process._handle))
            assigned = bool(api.AssignProcessToJobObject(self.job, handle))
            stamps = [w.FILETIME() for _ in range(4)]
            if not assigned or not api.GetProcessTimes(handle, *(c.byref(stamp) for stamp in stamps)):
                raise c.WinError(c.get_last_error())
            born = (stamps[0].dwHighDateTime << 32) | stamps[0].dwLowDateTime
            on_started(self.process.pid, born)
            resume = c.WinDLL('ntdll').NtResumeProcess
            resume.argtypes, resume.restype = (w.HANDLE,), c.c_long
            if resume(handle) != 0:
                raise OSError('无法启动已登记的 Windows 进程')
        except BaseException:
            if assigned:
                confirmed = self.cleanup()
            else:
                try:
                    if self.process is not None:
                        self.process.kill()
                        self.process.wait(timeout=5)
                    confirmed = True
                except (OSError, subprocess.TimeoutExpired):
                    confirmed = False
                finally:
                    if self.job:
                        api.CloseHandle(self.job)
            if not confirmed:
                raise OutcomeUnknown('无法确认 Windows 启动失败后的进程退出')
            raise

    def cleanup(self):
        if self.job:
            import ctypes as c

            class Accounting(c.Structure):
                _fields_ = [('times', c.c_longlong * 4), ('page_faults', c.c_ulong),
                            ('total', c.c_ulong), ('active', c.c_ulong), ('terminated', c.c_ulong)]

            accounting = Accounting()
            deadline = monotonic() + 5
            try:
                self.api.TerminateJobObject(self.job, 1)
                while monotonic() < deadline:
                    if (self.api.QueryInformationJobObject(self.job, 1, c.byref(accounting),
                                                           c.sizeof(accounting), None)
                            and accounting.active == 0):
                        self.process.wait(timeout=1)
                        return True
                    sleep(0.05)
                return False
            except (OSError, subprocess.TimeoutExpired):
                return False
            finally:
                self.api.CloseHandle(self.job)
                self.job = None
        import signal
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            return False
        deadline = monotonic() + 5
        while monotonic() < deadline:
            self.process.poll()
            try:
                os.killpg(self.process.pid, 0)
            except ProcessLookupError:
                return True
            except OSError:
                return False
            sleep(0.05)
        return False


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
    try:
        res = runner(
            cmd, capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=20, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SharedInfrastructureError('wsl', f'WSL2 预检启动失败：{exc}') from exc
    if res.returncode != 0 or 'PREFLIGHT_OK' not in (res.stdout or ''):
        detail = ((res.stdout or '') + '\n' + (res.stderr or '')).strip()[:300]
        dependency = {11: f'cli:wsl:{backend}', 13: 'qmt:8002'}.get(res.returncode, 'wsl')
        raise SharedInfrastructureError(
            dependency,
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

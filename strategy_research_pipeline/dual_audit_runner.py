"""End-to-end dual-model R1 blind audit, conditional R2 cross-exam, and 16-item healthcheck.

Connects `web_pulse_v42_smooth.py`'s `NEED_WEB_R1` handoff all the way to
`final_report.json` (`COMPLETED_PUBLISHED` or `STOPPED_AUDIT_FAIL`) using
isolated local Codex CLI + Antigravity Gemini CLI sessions.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import batch_orchestrator as batch
import live_parity_gate
import runtime_placement

import model_backends
import v1_handoff as handoff

HEALTH_ITEM_NAMES = (
    '策略逻辑清晰度',
    '样本外与跨周期稳健性',
    '收益风险比（年化/回撤）',
    '最大回撤与修复周期',
    '换手率与交易成本敏感度',
    '滑点与冲击成本承受度',
    '资金容量与30万实盘适配度',
    '数据可得性与PIT防未来函数',
    '退市与停牌涨跌停处理',
    '分红配股与除权复权核对',
    '代理标的合理性与防漂移',
    '行业/市值/风格集中度风险',
    '单票与单日极端风险暴露',
    '账本复核与核账一致性',
    '执行时点与实盘可复制性',
    '整体实盘上线就绪度',
)


def _strict_json(raw):
    def unique(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError('审稿 JSON 含重复字段')
        return data

    def reject_constant(value):
        raise ValueError(f'审稿 JSON 数值无效：{value}')

    return json.loads(raw, object_pairs_hook=unique, parse_constant=reject_constant)


def extract_json_object(text: str) -> dict:
    """Parse a JSON object from raw model output or a fenced ```json block."""
    raw = (text or '').strip()
    if not raw:
        raise ValueError('模型返回空内容，无法解析 JSON')
    try:
        obj = _strict_json(raw)
    except ValueError:
        pass
    else:
        if isinstance(obj, dict):
            return obj
        raise ValueError('审稿结果须为单个 JSON 对象')
    for match in re.finditer(r'```(?:json)?\s*(\{.*?\})\s*```', raw, re.S | re.I):
        try:
            obj = _strict_json(match.group(1))
            if isinstance(obj, dict):
                return obj
        except ValueError:
            continue
    start = raw.find('{')
    end = raw.rfind('}')
    if start != -1 and end > start:
        try:
            obj = _strict_json(raw[start:end + 1])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    raise ValueError(f'无法从模型输出中提取合法 JSON：{raw[:240]}')


def _r1_prompt(packet_path: Path, side: str) -> str:
    return (
        f'你是独立双模型盲审 R1 评审员（{side}）。请读取冻结盲审包文件：{packet_path}\n'
        '严格核查是否存在未来函数/前视偏差、幸存者偏差、成本/滑点失真、代理漂移、账本不一致或执行不可行问题。\n'
        '禁止修改任何文件，禁止联网。只输出一个合法 JSON 对象（不要输出多余解释）：\n'
        '{\n'
        '  "verdict": "PASS" | "HOLD" | "FAIL",\n'
        '  "key_evidence_complete": true | false,\n'
        '  "findings": [\n'
        '    {"id": "F1", "severity": "P0" | "P1" | "P2", "actual_violation": "yes" | "no",\n'
        '     "evidence": "具体依据", "reference": "文件名或位置"}\n'
        '  ],\n'
        '  "summary": "一句简明中文总结"\n'
        '}\n'
    )


def _r2_prompt(packet_path: Path, side: str, r1_codex: dict, r1_gemini: dict, disputes: list[dict], peer_r2: dict | None = None) -> str:
    extra = f'\n对方 R2 质证意见：{json.dumps(peer_r2, ensure_ascii=False)}' if peer_r2 else ''
    return (
        f'你是 R2 交叉质证评审员（{side}）。请对照冻结盲审包 {packet_path}，仅针对下方 R1 分歧条目逐项质证。'
        '禁止修改文件。每个 (source_reviewer, finding_id) 必须恰好有一条质证记录。只输出一个合法 JSON 对象：\n'
        f'分歧条目：{json.dumps(disputes, ensure_ascii=False)}\n'
        f'R1 Codex 摘要：{json.dumps(r1_codex, ensure_ascii=False)}\n'
        f'R1 Gemini 摘要：{json.dumps(r1_gemini, ensure_ascii=False)}{extra}\n'
        '输出格式：\n'
        '{\n'
        '  "verdict": "PASS" | "HOLD" | "FAIL",\n'
        '  "resolutions": [{"source_reviewer": "对应条目来源", "finding_id": "对应分歧ID", "assessment": "dismissed" | "confirmed" | "unresolved", "evidence": "依据"}],\n'
        '  "late_p0": [{"id": "新P0", "evidence": "依据", "reference": "位置"}],\n'
        '  "summary": "一句简明中文总结"\n'
        '}\n'
    )


def _health_prompt(packet_path: Path, side: str, v1_score: dict, r1_summary: dict) -> str:
    items_spec = [{'id': i + 1, 'name': name} for i, name in enumerate(HEALTH_ITEM_NAMES)]
    return (
        f'你是策略 16 项实盘体检评审员（{side}）。请读取冻结盲审包 {packet_path}，结合下方 V1 指标完成全部 16 项体检。\n'
        f'V1 指标：{json.dumps(v1_score, ensure_ascii=False)}\n'
        f'双审摘要：{json.dumps(r1_summary, ensure_ascii=False)}\n'
        f'固定 16 项清单：{json.dumps(items_spec, ensure_ascii=False)}\n'
        '禁止修改文件。缺独立证据的项写 status="unknown"。只输出一个合法 JSON 对象：\n'
        '{\n'
        '  "items": [{"id": 1, "name": "策略逻辑清晰度", "status": "pass" | "warn" | "fail" | "unknown", "observation": "简短结论", "evidence": "依据"}],\n'
        '  "overall_score": 0 到 100 的整数,\n'
        '  "summary": "两句以内中文实盘建议"\n'
        '}\n'
    )


def detect_r1_disputes(r1_codex: dict, r1_gemini: dict) -> list[dict]:
    disputes: list[dict] = []
    v_c = str(r1_codex.get('verdict', '')).upper()
    v_g = str(r1_gemini.get('verdict', '')).upper()
    if v_c != v_g:
        disputes.append({'source_reviewer': 'joint', 'finding_id': 'VERDICT_DIFF', 'codex': v_c, 'gemini': v_g})
    for side, data in (('codex', r1_codex), ('gemini', r1_gemini)):
        for item in data.get('findings') or []:
            if (str(item.get('severity', '')).upper() == 'P0'
                    and str(item.get('actual_violation', '')).lower() == 'yes'):
                disputes.append({
                    'finding_id': item['id'],
                    'source_reviewer': side,
                    'severity': 'P0',
                    'evidence': item.get('evidence', ''),
                    'reference': item.get('reference', ''),
                })
    return disputes


def adjudicate_audit(r1_codex: dict, r1_gemini: dict, disputes: list[dict],
                     r2_codex: dict | None = None, r2_gemini: dict | None = None) -> dict:
    """Three-tier adjudication: green (PUBLISHABLE), yellow (PUBLISHABLE_WITH_BANNER), red (NOT_PUBLISHABLE)."""
    v_c = str(r1_codex.get('verdict', '')).upper()
    v_g = str(r1_gemini.get('verdict', '')).upper()
    p0_disputes = [d for d in disputes if d.get('severity') == 'P0']

    if not disputes:
        if v_c == 'PASS' and v_g == 'PASS':
            return dict(tier='green', status='passed', conclusion='PUBLISHABLE',
                        reasons=['Codex 与 Gemini R1 双盲审一致 PASS，无 P0 违规'])
        if v_c == 'FAIL' or v_g == 'FAIL':
            return dict(tier='red', status='audit_rejected', conclusion='NOT_PUBLISHABLE',
                        reasons=['双盲审结论为 FAIL'])
        return dict(tier='yellow', status='passed_with_dispute_banner', conclusion='PUBLISHABLE_WITH_BANNER',
                    reasons=['双盲审一致 HOLD，无 P0 违规，附带关注提示放行'])

    # R2 ran
    r2_vc = str((r2_codex or {}).get('verdict', '')).upper()
    r2_vg = str((r2_gemini or {}).get('verdict', '')).upper()
    late_p0 = [*(r2_codex or {}).get('late_p0', []), *(r2_gemini or {}).get('late_p0', [])]
    confirmed_p0 = []
    res_c = _resolution_index(r2_codex or {})
    res_g = _resolution_index(r2_gemini or {})
    for dispute in p0_disputes:
        key = _dispute_key(dispute)
        if not (res_c.get(key) == 'dismissed' and res_g.get(key) == 'dismissed'):
            confirmed_p0.append(':'.join(key))

    if r2_vc == 'FAIL' or r2_vg == 'FAIL' or confirmed_p0 or late_p0:
        reasons = []
        if confirmed_p0:
            reasons.append(f'R2 存在未驳回的 P0 违规：{", ".join(confirmed_p0)}')
        if late_p0:
            reasons.append(f'R2 新增 {len(late_p0)} 条 P0 违规')
        if r2_vc == 'FAIL' or r2_vg == 'FAIL':
            reasons.append(f'R2 质证裁决包含 FAIL（codex={r2_vc}, gemini={r2_vg}）')
        return dict(tier='red', status='audit_rejected', conclusion='NOT_PUBLISHABLE', reasons=reasons)

    all_dismissed = all(res_c.get(key) == res_g.get(key) == 'dismissed'
                        for key in map(_dispute_key, disputes))
    if r2_vc == 'PASS' and r2_vg == 'PASS' and all_dismissed:
        return dict(tier='green', status='passed', conclusion='PUBLISHABLE',
                    reasons=['R2 交叉质证后双方达成一致 PASS'])

    return dict(tier='yellow', status='passed_with_dispute_banner', conclusion='PUBLISHABLE_WITH_BANNER',
                reasons=[f'R2 消除全部 P0 违规，保留非致命分歧提示（codex={r2_vc}, gemini={r2_vg}）'])


SCHEMA_VERSION = 1
PACKET_NAME = 'r1_blind_packet.txt'


class AuditQuotaPausedError(batch.QuotaPaused):
    pass


def _dispute_key(row):
    return row['source_reviewer'], row['finding_id']


def _resolution_index(result):
    return {_dispute_key(row): row['assessment'] for row in result.get('resolutions', [])}


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _finding(item, *, r1):
    return (isinstance(item, dict) and all(_text(item.get(key)) for key in ('id', 'evidence', 'reference'))
            and (not r1 or (item.get('severity') in ('P0', 'P1', 'P2')
                            and item.get('actual_violation') in ('yes', 'no'))))


def validate_step(step, result, disputes):
    if not isinstance(result, dict):
        raise ValueError(f'{step} 返回须为 JSON 对象')
    phase = step.split('_')[0]
    if phase == 'health':
        items = result.get('items')
        score = result.get('overall_score')
        if (not isinstance(items, list) or len(items) != len(HEALTH_ITEM_NAMES)
                or type(score) is not int or not 0 <= score <= 100):
            raise ValueError(f'{step} 须包含 16 项体检和 0..100 整数分数')
        seen = set()
        for item in items:
            number = item.get('id') if isinstance(item, dict) else None
            if (type(number) is not int or not 1 <= number <= len(HEALTH_ITEM_NAMES) or number in seen
                    or item.get('name') != HEALTH_ITEM_NAMES[number - 1]
                    or item.get('status') not in ('pass', 'warn', 'fail', 'unknown')
                    or not all(_text(item.get(field)) for field in ('evidence', 'observation'))):
                raise ValueError(f'{step} 体检项字段不合规：{number}')
            seen.add(number)
        return result
    if result.get('verdict') not in ('PASS', 'HOLD', 'FAIL'):
        raise ValueError(f'{step} verdict 无效')
    if phase == 'r1':
        findings = result.get('findings')
        if (type(result.get('key_evidence_complete')) is not bool or not isinstance(findings, list)
                or not all(_finding(item, r1=True) for item in findings)
                or len({item['id'] for item in findings}) != len(findings)):
            raise ValueError(f'{step} 证据完整性或 findings 字段无效')
        if result['verdict'] == 'PASS' and not result['key_evidence_complete']:
            raise ValueError(f'{step} 证据不完整，禁止判 PASS')
        return result
    resolutions, late = result.get('resolutions'), result.get('late_p0')
    if (not isinstance(resolutions, list) or not isinstance(late, list)
            or not all(_finding(item, r1=False) for item in late)
            or not all(isinstance(row, dict)
                       and all(_text(row.get(key)) for key in ('source_reviewer', 'finding_id', 'evidence'))
                       and row.get('assessment') in ('dismissed', 'confirmed', 'unresolved') for row in resolutions)):
        raise ValueError(f'{step} 质证字段不合规')
    if (len(resolutions) != len(disputes)
            or _resolution_index(result).keys() != set(map(_dispute_key, disputes))):
        raise ValueError(f'{step} 必须对每个复合分歧键独立质证')
    return result


def _hash_json(data):
    return sha256(json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def resolved_routes(audit_route, config, gemini_model=model_backends.AGY_NEON_MODEL):
    codex = model_backends.resolve_route({'backend': model_backends.CODEX_BACKEND, **audit_route})
    gemini = dict(config.get('gemini_route') or {})
    gemini.setdefault('backend', config.get('gemini_backend') or model_backends.AGY_BACKEND)
    gemini.setdefault('model', model_backends.GEMINI_WEB_MODEL
                      if gemini['backend'] == model_backends.GEMINI_WEB_BACKEND else gemini_model)
    effort = gemini['model'].rsplit('-', 1)[-1]
    gemini.setdefault('effort', effort if gemini['backend'] == model_backends.AGY_BACKEND
                      and effort in ('medium', 'high', 'xhigh') else None)
    return dict(codex=codex, gemini=gemini)


def run_dual_audit_and_health(
    job: Path, config: dict, state: dict, *, audit_route: dict, capture_fn, diagnostic_fn,
    plain_file_fn, codex_runner=None, gemini_runner=None,
    gemini_model: str = model_backends.AGY_NEON_MODEL, invoke=None,
) -> dict:
    """Run the frozen audit and publish only strictly validated steps."""
    audit_dir = job / 'dual-audit'
    controller_dir = job / '.audit-controller'
    packet_path = job / ((state.get('r1') or {}).get('path') or 'dual-audit/r1_blind_packet.txt')
    live_parity_gate.validate_live_parity_receipt(job, state)
    v1_path = job / state['v1']['path']
    parity_path = job / state['live_parity']['path']
    coverage_path = audit_dir / 'audit-coverage.json'
    copies = {'v1_result.json': v1_path, 'v1_quality.json': job / 'v1_quality.json',
              'live_parity_report.json': parity_path}

    def checked(path):
        if (path.resolve() != path.absolute() or not path.is_file()
                or path.stat().st_nlink != 1):
            raise ValueError(f'盲审证据须为普通文件：{path.name}')
        return plain_file_fn(path)

    def frozen_inputs():
        live_parity_gate.validate_live_parity_receipt(job, state)
        packet_sha = handoff.digest(checked(packet_path))
        if packet_sha != state['r1'].get('sha256'):
            raise ValueError('盲审包指纹变动，禁止审核')
        main = {}
        for name, path in copies.items():
            copy = audit_dir / name
            if path.exists() or copy.exists() or copy.is_symlink():
                main[name] = handoff.digest(checked(path))
                if (copy.exists() or copy.is_symlink()) and handoff.digest(checked(copy)) != main[name]:
                    raise ValueError(f'Stage 5 工作目录副本指纹失配：{name}')
        coverage = handoff.digest(checked(coverage_path))
        if state['r1'].get('coverage_sha256', coverage) != coverage:
            raise ValueError('盲审 coverage 回执指纹失配')
        evidence = {coverage_path.name: coverage}
        for name in ('audit_packet_receipt.json',):
            path = audit_dir / name
            if path.exists() or path.is_symlink():
                evidence[name] = handoff.digest(checked(path))
        return dict(packet=packet_sha, coverage=coverage, v1=main['v1_result.json'],
                    parity=main['live_parity_report.json'], extras={**evidence, **main})

    frozen = frozen_inputs()
    v1_score = handoff.read_json(v1_path)
    routes = resolved_routes(audit_route, config, gemini_model)
    audit_host = config.get('execution_host') or runtime_placement.require_stage_host('stage_5_dual_audit')
    if controller_dir.resolve() != controller_dir.absolute():
        raise ValueError('盲审控制器目录须为候选内普通目录')
    controller_dir.mkdir(exist_ok=True)

    def assert_frozen():
        if frozen_inputs() != frozen:
            raise ValueError('盲审输入在执行期间发生变动')

    def turn(step, work, prompt, binding):
        phase, side = step.split('_')
        route = routes[side]
        host = 'web' if route['backend'] == model_backends.GEMINI_WEB_BACKEND else audit_host
        mock = codex_runner if side == 'codex' else gemini_runner

        def call(capture, tag):
            if mock is not None:
                return mock(prompt, route if side == 'codex' else route['model'])
            common = dict(backend=route['backend'], job=job, work=work,
                          config={**config, 'quota_route': route}, model=route['model'],
                          prompt=prompt, capture_fn=capture, diagnostic_fn=diagnostic_fn,
                          timeout=900, blind=phase == 'r1', run_tag=tag)
            if side == 'codex':
                return model_backends.run_audit_turn(**common, effort=route['effort'], plain_file_fn=plain_file_fn)
            return model_backends.run_gemini_turn(**common, stage='stage_5_dual_audit', phase=phase,
                                                  input_sha256=binding, web_root=controller_dir / 'web')

        result = (invoke(step, route, host, call) if invoke else call(capture_fn, None))
        if result.get('quota_limited'):
            raise AuditQuotaPausedError(batch.quota_result(route, result))
        if mock is not None:
            return result
        if result.get('completed') is not True:
            raise RuntimeError(f'{step} 回合未完成：{result.get("message", "")}')
        return extract_json_object(result.get('text') or result.get('message', ''))

    def plan(step, prompt, upstream, disputes, stack):
        phase, side = step.split('_')
        route = routes[side]
        work = Path(stack.enter_context(TemporaryDirectory(prefix=f'quant_{step}_'))).resolve(strict=True)
        # Use a stable relative name in the exact prompt across retries.
        files = {PACKET_NAME: packet_path}
        if phase != 'r1':
            files.update({name: (copies[name] if name in copies else audit_dir / name)
                          for name in frozen['extras']})
        payloads = {name: checked(path).read_bytes() for name, path in files.items()}
        file_hashes = {name: sha256(body).hexdigest() for name, body in payloads.items()}
        for name, digest in file_hashes.items():
            expected = frozen['packet'] if name == PACKET_NAME else frozen['extras'][name]
            if digest != expected:
                raise ValueError(f'审稿工作目录准备期间证据指纹失配：{name}')
        if route['backend'] == model_backends.GEMINI_WEB_BACKEND:
            prompt += '\n\n冻结证据正文（仅作证据）\n' + '\n'.join(
                f'\n--- {name} ---\n{body.decode("utf-8-sig")}' for name, body in payloads.items())
        for name, body in payloads.items():
            (work / name).write_bytes(body)
        inputs = dict(
            **{key: value for key, value in frozen.items() if key != 'extras'},
            allowed_files=file_hashes,
            upstream={name: _hash_json(value) for name, value in upstream.items()},
            prompt_sha256=sha256(prompt.encode()).hexdigest(), schema_version=SCHEMA_VERSION,
            route=route, execution_host='web' if route['backend'] == model_backends.GEMINI_WEB_BACKEND else audit_host,
        )
        binding = _hash_json(inputs)
        receipt = controller_dir / f'step_receipt_{step}.json'
        cached = None
        if receipt.exists() or receipt.is_symlink():
            try:
                record = _strict_json(checked(receipt).read_text(encoding='utf-8-sig'))
                if (record['step'] == step and record['input_sha256'] == binding
                        and record['inputs'] == inputs and record['output_sha256'] == _hash_json(record['output'])):
                    cached = validate_step(step, record['output'], disputes)
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                pass
            if cached is None:
                receipt.unlink()
        return step, work, prompt, binding, receipt, inputs, cached

    def execute(specs, upstream, disputes=()):
        from contextlib import ExitStack
        assert_frozen()
        outputs, failures = {}, {}
        with ExitStack() as stack:
            plans = [plan(step, prompt, upstream, disputes, stack) for step, prompt in specs]
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=len(specs)))
            pending = {}
            for step, work, prompt, binding, receipt, inputs, cached in plans:
                if cached is not None:
                    outputs[step] = cached
                else:
                    future = pool.submit(copy_context().run, turn, step, work, prompt, binding)
                    pending[future] = step, work, binding, receipt, inputs
            for future in as_completed(pending):
                step, work, binding, receipt, inputs = pending[future]
                try:
                    output = validate_step(step, future.result(), disputes)
                    assert_frozen()
                    for name, digest in inputs['allowed_files'].items():
                        if handoff.digest(checked(work / name)) != digest:
                            raise ValueError(f'审稿工作目录副本指纹失配：{name}')
                    handoff.save_json(receipt, dict(step=step, input_sha256=binding, inputs=inputs,
                                                    output_sha256=_hash_json(output), output=output), durable=True)
                    outputs[step] = output
                except Exception as exc:
                    failures[step] = exc
        if failures:
            assert_frozen()
            unknown = next((exc for exc in failures.values() if isinstance(exc, runtime_placement.OutcomeUnknown)), None)
            if unknown:
                raise unknown
            for exc in failures.values():
                if isinstance(exc, batch.QuotaPaused):
                    raise AuditQuotaPausedError(exc.result) from exc
            raise next(iter(failures.values()))
        return outputs

    packet = Path(PACKET_NAME)
    r1 = execute([(f'r1_{side}', _r1_prompt(packet, side.title())) for side in routes], {})
    r1_codex, r1_gemini = r1['r1_codex'], r1['r1_gemini']
    for step, output in r1.items():
        handoff.save_json(audit_dir / f'{step}.json', output, durable=True)

    disputes = detect_r1_disputes(r1_codex, r1_gemini)
    r2_codex, r2_gemini = None, None
    upstream = dict(r1)
    if disputes:
        for side in ('gemini', 'codex'):
            step = f'r2_{side}'
            prompt = _r2_prompt(packet, side.title(), r1_codex, r1_gemini, disputes, peer_r2=r2_gemini)
            output = execute([(step, prompt)], upstream, disputes)[step]
            upstream[step] = output
            handoff.save_json(audit_dir / f'{step}.json', output, durable=True)
            if side == 'gemini':
                r2_gemini = output
            else:
                r2_codex = output

    adjudication = adjudicate_audit(r1_codex, r1_gemini, disputes, r2_codex, r2_gemini)
    handoff.save_json(audit_dir / 'adjudication.json', adjudication, durable=True)
    upstream['adjudication'] = adjudication

    health_summary = None
    if adjudication['tier'] in ('green', 'yellow'):
        v1_compact = {key: v1_score.get(key) for key in (
            'name', 'benchmark_revision', 'start', 'end', 'years',
            'cagr', 'mdd', 'volatility', 'screening_status', 'bucket',
        )}
        health = execute([(f'health_{side}', _health_prompt(packet, side.title(), v1_compact, adjudication))
                          for side in routes], upstream)
        for step, output in health.items():
            handoff.save_json(audit_dir / f'{step}.json', output, durable=True)
        health_codex, health_gemini = health['health_codex'], health['health_gemini']
        health_summary = dict(
            codex_score=health_codex['overall_score'], gemini_score=health_gemini['overall_score'],
            codex_summary=health_codex.get('summary', ''), gemini_summary=health_gemini.get('summary', ''),
            items_count=16,
        )
        handoff.save_json(audit_dir / 'health_summary.json', health_summary, durable=True)

    final_state = 'COMPLETED_PUBLISHED' if adjudication['tier'] in ('green', 'yellow') else 'STOPPED_AUDIT_FAIL'
    report = dict(
        candidate=job.name,
        final_state=final_state,
        conclusion=adjudication['conclusion'],
        adjudication_tier=adjudication['tier'],
        adjudication_reasons=adjudication['reasons'],
        v1=dict(cagr=v1_score.get('cagr'), mdd=v1_score.get('mdd'),
                screening_status=v1_score.get('screening_status'),
                benchmark_revision=v1_score.get('benchmark_revision')),
        r1=dict(codex_verdict=r1_codex.get('verdict'), gemini_verdict=r1_gemini.get('verdict'),
                disputes_count=len(disputes)),
        r2=dict(triggered=bool(disputes),
                codex_verdict=(r2_codex or {}).get('verdict'),
                gemini_verdict=(r2_gemini or {}).get('verdict')),
        health=health_summary,
        models=dict(codex_audit=routes['codex'], gemini_audit=routes['gemini']),
        completed_at=datetime.now(timezone.utc).isoformat(),
    )
    assert_frozen()
    handoff.save_json(job / 'final_report.json', report, durable=True)
    return report

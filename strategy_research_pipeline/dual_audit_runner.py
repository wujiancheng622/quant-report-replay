"""End-to-end dual-model R1 blind audit, conditional R2 cross-exam, and 16-item healthcheck.

Connects `web_pulse_v42_smooth.py`'s `NEED_WEB_R1` handoff all the way to
`final_report.json` (`COMPLETED_PUBLISHED` or `STOPPED_AUDIT_FAIL`) using
isolated local Codex CLI + Antigravity Gemini CLI sessions.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import re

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


def extract_json_object(text: str) -> dict:
    """Parse a JSON object from raw model output or a fenced ```json block."""
    raw = (text or '').strip()
    if not raw:
        raise ValueError('模型返回空内容，无法解析 JSON')
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    for match in re.finditer(r'```(?:json)?\s*(\{.*?\})\s*```', raw, re.S | re.I):
        try:
            obj = json.loads(match.group(1))
            if isinstance(obj, dict):
                return obj
        except ValueError:
            continue
    start = raw.find('{')
    end = raw.rfind('}')
    if start != -1 and end > start:
        try:
            obj = json.loads(raw[start:end + 1])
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
        '禁止修改文件。只输出一个合法 JSON 对象：\n'
        f'分歧条目：{json.dumps(disputes, ensure_ascii=False)}\n'
        f'R1 Codex 摘要：{json.dumps(r1_codex, ensure_ascii=False)}\n'
        f'R1 Gemini 摘要：{json.dumps(r1_gemini, ensure_ascii=False)}{extra}\n'
        '输出格式：\n'
        '{\n'
        '  "verdict": "PASS" | "HOLD" | "FAIL",\n'
        '  "resolutions": [{"id": "分歧ID", "assessment": "dismissed" | "confirmed" | "unresolved", "evidence": "依据"}],\n'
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
        disputes.append({'id': 'VERDICT_DIFF', 'codex': v_c, 'gemini': v_g})
    for side, data in (('codex', r1_codex), ('gemini', r1_gemini)):
        for item in data.get('findings') or []:
            if (str(item.get('severity', '')).upper() == 'P0'
                    and str(item.get('actual_violation', '')).lower() == 'yes'):
                disputes.append({
                    'id': str(item.get('id') or f'{side}_P0'),
                    'raised_by': side,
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
    for d in p0_disputes:
        did = d['id']
        res_c = {r.get('id'): str(r.get('assessment', '')).lower() for r in (r2_codex or {}).get('resolutions', [])}
        res_g = {r.get('id'): str(r.get('assessment', '')).lower() for r in (r2_gemini or {}).get('resolutions', [])}
        if not (res_c.get(did) == 'dismissed' and res_g.get(did) == 'dismissed'):
            confirmed_p0.append(did)

    if r2_vc == 'FAIL' or r2_vg == 'FAIL' or confirmed_p0 or late_p0:
        reasons = []
        if confirmed_p0:
            reasons.append(f'R2 存在未驳回的 P0 违规：{", ".join(confirmed_p0)}')
        if late_p0:
            reasons.append(f'R2 新增 {len(late_p0)} 条 P0 违规')
        if r2_vc == 'FAIL' or r2_vg == 'FAIL':
            reasons.append(f'R2 质证裁决包含 FAIL（codex={r2_vc}, gemini={r2_vg}）')
        return dict(tier='red', status='audit_rejected', conclusion='NOT_PUBLISHABLE', reasons=reasons)

    if r2_vc == 'PASS' and r2_vg == 'PASS':
        return dict(tier='green', status='passed', conclusion='PUBLISHABLE',
                    reasons=['R2 交叉质证后双方达成一致 PASS'])

    return dict(tier='yellow', status='passed_with_dispute_banner', conclusion='PUBLISHABLE_WITH_BANNER',
                reasons=[f'R2 消除全部 P0 违规，保留非致命分歧提示（codex={r2_vc}, gemini={r2_vg}）'])


def _validate_health_report(report: dict, side: str) -> dict:
    items = report.get('items')
    if not isinstance(items, list) or len(items) != 16:
        raise ValueError(f'{side} 体检项数量不为 16（实际 {len(items) if isinstance(items, list) else "非列表"}）')
    ids = sorted(int(item.get('id', -1)) for item in items)
    if ids != list(range(1, 17)):
        raise ValueError(f'{side} 体检项编号不是完整的 1..16')
    return report


def run_dual_audit_and_health(
    job: Path,
    config: dict,
    state: dict,
    *,
    audit_route: dict,
    capture_fn,
    diagnostic_fn,
    plain_file_fn,
    codex_runner=None,
    gemini_runner=None,
    gemini_model: str = model_backends.AGY_NEON_MODEL,
) -> dict:
    """Execute R1 blind audit -> conditional R2 -> 16-item healthcheck -> final_report.json."""
    audit_dir = job / 'dual-audit'
    packet_rel = (state.get('r1') or {}).get('path') or 'dual-audit/r1_blind_packet.txt'
    packet_path = job / packet_rel
    if not packet_path.is_file():
        raise FileNotFoundError(f'缺少盲审包：{packet_path}')
    expected_sha = (state.get('r1') or {}).get('sha256')
    if expected_sha and handoff.digest(packet_path) != expected_sha:
        raise ValueError('盲审包指纹变动，禁止审核')

    import live_parity_gate
    live_parity_gate.validate_live_parity_receipt(job, state)

    v1_path = job / state['v1']['path']
    v1_score = handoff.read_json(v1_path)
    if v1_score.get('screening_status') != 'PASS':
        raise ValueError('V1 未 PASS，禁止进入双模型盲审与体检')

    import runtime_placement
    audit_backend = audit_route.get('backend', model_backends.CODEX_BACKEND)
    audit_host = (config or {}).get('execution_host') or runtime_placement.require_stage_host('stage_5_dual_audit')
    prompt_packet_str = runtime_placement.win_to_wsl_path(packet_path) if audit_host == 'wsl' else str(packet_path)

    def _call_codex(prompt: str) -> dict:
        if codex_runner is not None:
            return codex_runner(prompt, audit_route)
        res = model_backends.run_audit_turn(
            backend=audit_backend,
            job=job,
            work=audit_dir,
            config=config,
            model=audit_route['model'],
            effort=audit_route['effort'],
            prompt=prompt,
            capture_fn=capture_fn,
            diagnostic_fn=diagnostic_fn,
            plain_file_fn=plain_file_fn,
            timeout=900,
        )
        if not res.get('completed'):
            raise RuntimeError(f'独立评审回合({audit_backend})未完成：{res.get("message", "")}')
        data = extract_json_object(res.get('text') or res.get('message', ''))
        data['_meta'] = {'backend': audit_backend, 'model': audit_route['model'],
                         'effort': audit_route['effort'], 'session': res.get('session')}
        return data

    def _call_gemini(prompt: str) -> dict:
        gemini_route = (config or {}).get('gemini_route') or {}
        g_backend = gemini_route.get('backend') or (config or {}).get('gemini_backend') or model_backends.AGY_BACKEND
        g_model = gemini_route.get('model') or gemini_model
        if gemini_runner is not None:
            return gemini_runner(prompt, g_model)
        res = model_backends.run_gemini_turn(
            backend=g_backend,
            job=job,
            work=audit_dir,
            config=config,
            prompt=prompt,
            capture_fn=capture_fn,
            diagnostic_fn=diagnostic_fn,
            model=g_model,
            timeout=900,
            stage='stage_5_dual_audit',
        )
        if not res.get('completed'):
            raise RuntimeError(f'Gemini 审核回合({g_backend})未完成：{res.get("message", "")}')
        data = extract_json_object(res.get('text') or res.get('message', ''))
        data['_meta'] = {'backend': g_backend, 'model': g_model,
                         'conversation_id': res.get('conversation_id')}
        return data

    # 1. R1 Independent Parallel Blind Audit
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_c = pool.submit(_call_codex, _r1_prompt(prompt_packet_str, 'Codex'))
        f_g = pool.submit(_call_gemini, _r1_prompt(prompt_packet_str, 'Gemini'))
        r1_codex = f_c.result()
        r1_gemini = f_g.result()

    handoff.save_json(audit_dir / 'r1_codex.json', r1_codex, durable=True)
    handoff.save_json(audit_dir / 'r1_gemini.json', r1_gemini, durable=True)

    # 2. Dispute Detection & Conditional R2 Cross-Examination
    disputes = detect_r1_disputes(r1_codex, r1_gemini)
    r2_codex, r2_gemini = None, None
    if disputes:
        r2_gemini = _call_gemini(_r2_prompt(prompt_packet_str, 'Gemini', r1_codex, r1_gemini, disputes))
        handoff.save_json(audit_dir / 'r2_gemini.json', r2_gemini, durable=True)
        r2_codex = _call_codex(_r2_prompt(prompt_packet_str, 'Codex', r1_codex, r1_gemini, disputes, peer_r2=r2_gemini))
        handoff.save_json(audit_dir / 'r2_codex.json', r2_codex, durable=True)

    adjudication = adjudicate_audit(r1_codex, r1_gemini, disputes, r2_codex, r2_gemini)
    handoff.save_json(audit_dir / 'adjudication.json', adjudication, durable=True)

    # 3. 16-Item Healthcheck (only when green/yellow)
    health_summary = None
    if adjudication['tier'] in ('green', 'yellow'):
        v1_compact = {k: v1_score.get(k) for k in (
            'name', 'benchmark_revision', 'start', 'end', 'years',
            'cagr', 'mdd', 'volatility', 'screening_status', 'bucket',
        )}
        with ThreadPoolExecutor(max_workers=2) as pool:
            fh_c = pool.submit(_call_codex, _health_prompt(prompt_packet_str, 'Codex', v1_compact, adjudication))
            fh_g = pool.submit(_call_gemini, _health_prompt(prompt_packet_str, 'Gemini', v1_compact, adjudication))
            health_codex = _validate_health_report(fh_c.result(), 'Codex')
            health_gemini = _validate_health_report(fh_g.result(), 'Gemini')
        handoff.save_json(audit_dir / 'health_codex.json', health_codex, durable=True)
        handoff.save_json(audit_dir / 'health_gemini.json', health_gemini, durable=True)
        health_summary = dict(
            codex_score=health_codex.get('overall_score'),
            gemini_score=health_gemini.get('overall_score'),
            codex_summary=health_codex.get('summary', ''),
            gemini_summary=health_gemini.get('summary', ''),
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
        models=dict(codex_audit=audit_route, gemini_audit=gemini_model),
        completed_at=datetime.now(timezone.utc).isoformat(),
    )
    live_parity_gate.validate_live_parity_receipt(job, state)
    handoff.save_json(job / 'final_report.json', report, durable=True)
    return report

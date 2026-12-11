"""Tests for upgraded 6-stage pipeline components and pluggable model backends."""

from __future__ import annotations

import json
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

import design_review_gate
import dual_pilot
import model_backends
import model_routing
import warning_sensitivity
import web_pulse_v42_smooth as smooth


def test_model_routing_defaults_and_pluggable_scope():
    routes = model_routing.load()
    assert model_routing.backend_for(routes['design_review']) == 'codex_cli'
    assert model_routing.backend_for(routes['coding']) == 'codex_cli'
    assert model_routing.backend_for(routes['audit']) == 'codex_cli'

    overridden = model_routing.load({
        'design_review_backend': 'opencode_cli',
        'design_review_model': 'zai-coding-plan/glm-5.4',
        'coding_backend': 'opencode_cli',
        'coding_model': 'zai-coding-plan/glm-5.4',
        'audit_backend': 'opencode_cli',
        'audit_model': 'zai-coding-plan/glm-5.4',
        'audit_effort': 'max',
    })
    assert overridden['design_review']['backend'] == 'opencode_cli'
    assert overridden['design_review']['model'] == 'zai-coding-plan/glm-5.4'
    assert overridden['coding']['backend'] == 'opencode_cli'
    assert overridden['coding']['model'] == 'zai-coding-plan/glm-5.4'
    assert overridden['audit']['backend'] == 'opencode_cli'
    assert overridden['audit']['model'] == 'zai-coding-plan/glm-5.4'
    assert overridden['audit']['effort'] == 'max'


def test_model_routing_glm54_temp_profile_and_invalid_audit_backend(tmp_path):
    glm_profile = Path(model_routing.__file__).with_name('model_routing_glm54_temp.json')
    routes = model_routing.load({'model_config': str(glm_profile)})
    assert routes['design_review'] == model_routing.read_config(model_routing.DEFAULT_CONFIG)['design_review']
    expected_efforts = {'coding': 'high', 'audit': 'max'}
    for stage, expected_effort in expected_efforts.items():
        assert routes[stage]['backend'] == 'opencode_cli'
        assert routes[stage]['model'] == 'zai-coding-plan/glm-5.4'
        assert routes[stage]['effort'] == expected_effort

    bad = tmp_path / 'bad.json'
    bad.write_text(json.dumps({'audit': {'backend': 'invalid_cli', 'model': 'x', 'effort': 'high'}}), encoding='utf-8')
    with pytest.raises(ValueError, match='audit.backend 无效'):
        model_routing.load({'model_config': str(bad)})


def test_run_audit_turn_codex_fastpath_vs_opencode_pluggable(tmp_path):
    fake_codex = tmp_path / 'codex.exe'
    fake_codex.write_text('', encoding='utf-8')
    fake_opencode = tmp_path / 'opencode.cmd'
    fake_opencode.write_text('', encoding='utf-8')
    seen_codex, seen_opencode = {}, {}

    def fake_capture_codex(command, job, work, *, timeout, prompt=None):
        seen_codex['command'] = command
        seen_codex['prompt'] = prompt
        out = '\n'.join([
            json.dumps({'type': 'thread.started', 'thread_id': '11111111-2222-3333-4444-555555555555'}),
            json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': '{"verdict":"PASS"}'}}),
            json.dumps({'type': 'turn.completed'}),
        ])
        return SimpleNamespace(stdout=out, stderr='', returncode=0)

    res_c = model_backends.run_audit_turn(
        backend=model_backends.CODEX_BACKEND,
        job=tmp_path, work=tmp_path, config={'codex': str(fake_codex), 'execution_host': 'windows'},
        model='gpt-6.2-sol', effort='high', prompt='audit prompt',
        capture_fn=fake_capture_codex, diagnostic_fn=lambda x: x, plain_file_fn=Path,
    )
    assert res_c['completed'] is True and res_c['backend'] == 'codex_cli'
    assert '--dangerously-bypass-approvals-and-sandbox' in seen_codex['command']
    assert 'model_reasoning_effort="high"' in seen_codex['command']

    def fake_capture_opencode(command, job, work, *, timeout, prompt=None, extra_env=None):
        seen_opencode['command'] = command
        seen_opencode['extra_env'] = extra_env
        out = '\n'.join([
            json.dumps({'type': 'text', 'sessionID': 'ses_audit1', 'part': {'type': 'text', 'text': '{"verdict":"PASS"}'}}),
            json.dumps({'type': 'step_finish', 'sessionID': 'ses_audit1', 'part': {'reason': 'stop'}}),
        ])
        return SimpleNamespace(stdout=out, stderr='', returncode=0)

    res_o = model_backends.run_audit_turn(
        backend=model_backends.OPENCODE_BACKEND,
        job=tmp_path, work=tmp_path, config={'opencode': str(fake_opencode), 'execution_host': 'windows'},
        model='zai-coding-plan/glm-5.4', effort='max', prompt='X' * 7000,
        capture_fn=fake_capture_opencode, diagnostic_fn=lambda x: x, plain_file_fn=Path,
    )
    assert res_o['completed'] is True and res_o['backend'] == 'opencode_cli'
    assert '-m' in seen_opencode['command'] and 'zai-coding-plan/glm-5.4' in seen_opencode['command']
    assert '--variant' in seen_opencode['command'] and 'max' in seen_opencode['command']
    assert '-f' in seen_opencode['command']
    assert not (tmp_path / '.tmp' / 'opencode_review_prompt.txt').exists()


def test_codex_native_command_preserves_all_tuned_flags(tmp_path):
    cmd = model_backends.build_codex_command(
        'C:/codex.exe', tmp_path, 'gpt-6.2-sol', 'medium', session='11111111-2222-3333-4444-555555555555'
    )
    assert '--dangerously-bypass-approvals-and-sandbox' in cmd
    assert '--ignore-user-config' in cmd
    assert '--ignore-rules' in cmd
    assert 'web_search="disabled"' in cmd
    assert 'mcp_servers={}' in cmd
    assert 'model_reasoning_effort="medium"' in cmd
    assert 'resume' in cmd and '11111111-2222-3333-4444-555555555555' in cmd


def test_opencode_command_and_jsonl_parser(tmp_path):
    cmd = model_backends.build_opencode_command(
        'opencode.cmd', tmp_path, 'zai-coding-plan/glm-5.4', 'high', session='ses_abc123', prompt_arg='hello'
    )
    assert cmd[:4] == ['opencode.cmd', 'run', '--pure', '--dir']
    assert '--auto' in cmd
    assert '-m' in cmd and 'zai-coding-plan/glm-5.4' in cmd
    assert '--variant' in cmd and 'max' in cmd
    assert '-s' in cmd and 'ses_abc123' in cmd
    assert model_backends.normalize_opencode_model('zai-coding-plan/glm-5.3-flash') == 'zai-coding-plan/glm-5.4'
    assert model_backends.normalize_opencode_model('glm-5.4') == 'zai-coding-plan/glm-5.4'
    assert model_backends.normalize_opencode_variant('zai-coding-plan/glm-5.4', 'low') == 'max'
    assert model_backends.normalize_opencode_variant('zai-coding-plan/glm-5.4', 'medium') == 'max'
    assert model_backends.normalize_opencode_variant('zai-coding-plan/glm-5.4', 'high') == 'max'
    assert model_backends.normalize_opencode_variant('zai-coding-plan/glm-5.4', None) == 'max'
    perm_env = model_backends.opencode_max_permission_env()
    assert json.loads(perm_env['OPENCODE_PERMISSION'])['*'] == 'allow'
    assert json.loads(perm_env['OPENCODE_PERMISSION'])['bash'] == 'allow'
    assert json.loads(perm_env['OPENCODE_CONFIG_CONTENT'])['permission'] == 'allow'

    stdout = '\n'.join([
        json.dumps({'type': 'step_start', 'sessionID': 'ses_xyz999', 'part': {'type': 'step-start'}}),
        json.dumps({'type': 'text', 'sessionID': 'ses_xyz999', 'part': {'type': 'text', 'text': 'OK'}}),
        json.dumps({'type': 'step_finish', 'sessionID': 'ses_xyz999', 'part': {'reason': 'stop'}}),
    ])
    parsed = model_backends.parse_opencode_jsonl(stdout, '', 0)
    assert parsed['session'] == 'ses_xyz999'
    assert parsed['completed'] is True
    assert parsed['final_text'] == 'OK'


def test_run_coding_turn_opencode_dispatch(tmp_path):
    fake_opencode = tmp_path / 'opencode.cmd'
    fake_opencode.write_text('', encoding='utf-8')
    seen = {}

    def fake_capture(command, job, work, *, timeout, prompt=None, extra_env=None):
        seen['command'] = command
        seen['extra_env'] = extra_env
        out = '\n'.join([
            json.dumps({'type': 'text', 'sessionID': 'ses_live1', 'part': {'type': 'text', 'text': 'done'}}),
            json.dumps({'type': 'step_finish', 'sessionID': 'ses_live1', 'part': {'reason': 'stop'}}),
        ])
        return SimpleNamespace(stdout=out, stderr='', returncode=0)

    res = model_backends.run_coding_turn(
        backend='opencode_cli',
        job=tmp_path,
        work=tmp_path,
        config={'opencode': str(fake_opencode), 'execution_host': 'windows'},
        model='zai-coding-plan/glm-5.4',
        effort='medium',
        prompt='implement strategy',
        capture_fn=fake_capture,
        diagnostic_fn=str,
        plain_file_fn=Path,
    )
    assert res['backend'] == 'opencode_cli'
    assert res['session'] == 'ses_live1'
    assert res['completed'] is True
    assert 'zai-coding-plan/glm-5.4' in seen['command']
    assert '--auto' in seen['command']
    assert seen['extra_env'] == model_backends.opencode_max_permission_env()


def test_scheme_b_runtime_placement_hard_locks_wsl_and_forbids_fallback(tmp_path):
    import runtime_placement

    cfg = runtime_placement.load_placement()
    assert cfg['fail_fast_no_fallback'] is True
    for s in ('stage_2a_design_draft', 'stage_2b_design_review', 'stage_3_coding', 'stage_5_dual_audit'):
        assert runtime_placement.require_stage_host(s, placement=cfg) == 'wsl'
    for s in ('qmt_market_gateway', 'stage_0_pdf_extract', 'stage_1_capability_gate',
              'stage_4_managed_replay_and_v1', 'stage_6_final_adjudication'):
        assert runtime_placement.require_stage_host(s, placement=cfg) == 'windows'

    with pytest.raises(RuntimeError, match='禁止在 windows 执行'):
        runtime_placement.require_stage_host('stage_3_coding', expected_host='windows', placement=cfg)

    # Reject /mnt/ binary paths
    bad_cfg = json.loads(json.dumps(cfg))
    bad_cfg['wsl']['binaries']['opencode_cli'] = '/mnt/c/Users/Administrator/AppData/Roaming/npm/opencode'
    bad_file = tmp_path / 'bad_placement.json'
    bad_file.write_text(json.dumps(bad_cfg), encoding='utf-8')
    with pytest.raises(ValueError, match='禁止指向 /mnt/'):
        runtime_placement.load_placement(bad_file)

    # Fail-fast when WSL preflight fails (never silently falls back to Windows)
    def broken_runner(*args, **kwargs):
        return SimpleNamespace(returncode=11, stdout='MISSING_BIN:/home/wjc/.opencode/bin/opencode', stderr='')

    with pytest.raises(RuntimeError, match='禁止降级回 Windows'):
        runtime_placement.preflight_wsl('opencode_cli', runner=broken_runner, placement=cfg)

    # Default run_coding_turn (no execution_host override) MUST route to WSL2 with native Linux binary & timeout
    seen = {}
    def fake_capture_wsl(command, job, work, *, timeout, prompt=None):
        seen['command'] = command
        out = '\n'.join([
            json.dumps({'type': 'text', 'sessionID': 'ses_wsl1', 'part': {'type': 'text', 'text': 'done'}}),
            json.dumps({'type': 'step_finish', 'sessionID': 'ses_wsl1', 'part': {'reason': 'stop'}}),
        ])
        return SimpleNamespace(stdout=out, stderr='', returncode=0)

    res = model_backends.run_coding_turn(
        backend='opencode_cli',
        job=tmp_path,
        work=tmp_path,
        config={},
        model='zai-coding-plan/glm-5.4',
        effort='max',
        prompt='implement strategy',
        capture_fn=fake_capture_wsl,
        diagnostic_fn=str,
        plain_file_fn=Path,
        preflight_fn=lambda backend, **kw: {'ok': True},
    )
    assert res['host'] == 'wsl' and res['completed'] is True
    assert seen['command'][3] == '--wsl-lease'
    assert re.fullmatch(r'qwl_[0-9a-f]{32}', seen['command'][4])
    assert seen['command'][5:10] == ['Ubuntu-24.04', 'wjc', '--exec', '/usr/bin/python3', '-B']
    joined = ' '.join(seen['command'])
    assert '/home/wjc/.opencode/bin/opencode' in joined
    assert f'run {seen["command"][4]} 2400' in joined
    assert 'env -i' in joined
    assert '/mnt/c/' not in cfg['wsl']['clean_path']
    assert 'PATH=/home/wjc/.venvs/quant-wsl/bin:' in joined


def test_design_review_gate_zero_issues_immediate_freeze():
    st = design_review_gate.init_state('abc123')
    st = design_review_gate.apply_round(st, {'issues': []})
    assert st['status'] == 'frozen'
    assert st['frozen_at_round'] == 1
    assert st['forced_freeze'] is False


def test_design_review_gate_anti_drift_and_round3_unconditional_freeze():
    st = design_review_gate.init_state('abc123')
    st = design_review_gate.apply_round(st, {
        'issues': [
            {'id': 'D1', 'severity': 'P0', 'description': '缺少停牌处理'},
            {'id': 'D2', 'severity': 'P1', 'description': '费率口径未写明'},
        ]
    })
    assert st['status'] == 'open'
    assert st['open_issue_ids'] == ['D1', 'D2']

    # Round 2 resolves D1, leaves D2 open, and attempts to smuggle a new issue D99
    st = design_review_gate.apply_round(st, {
        'verdicts': [
            {'id': 'D1', 'status': 'resolved'},
            {'id': 'D2', 'status': 'unresolved'},
            {'id': 'D99', 'status': 'unresolved'},
        ],
        'issues': [{'id': 'D100', 'description': '新挑的风格毛病'}],
    })
    assert st['status'] == 'open'
    assert st['open_issue_ids'] == ['D2']
    assert len(st['ignored_new_issues']) == 2

    # Round 3 still leaves D2 unresolved -> unconditional forced freeze with residual note
    st = design_review_gate.apply_round(st, {'verdicts': [{'id': 'D2', 'status': 'unresolved'}]})
    assert st['status'] == 'frozen'
    assert st['frozen_at_round'] == 3
    assert st['forced_freeze'] is True
    assert [n['id'] for n in st['residual_notes']] == ['D2']


def test_warning_sensitivity_pass_and_red_flags():
    ok = warning_sensitivity.evaluate_warnings([
        {'symbol': '600000.SH', 'date': '2024-01-02', 'position_weight': 0.01, 'estimated_nav_impact': 0.0005},
        {'symbol': '600519.SH', 'date': '2024-01-03', 'position_weight': 0.02, 'estimated_nav_impact': 0.0010},
    ])
    assert ok['status'] == 'pass'
    assert ok['warning_count'] == 2

    big_pos = warning_sensitivity.evaluate_warnings([
        {'symbol': '600000.SH', 'date': '2024-01-02', 'position_weight': 0.25, 'estimated_nav_impact': 0.001},
    ])
    assert big_pos['status'] == 'red_flag'
    assert big_pos['flagged_positions'][0]['symbol'] == '600000.SH'

    big_nav = warning_sensitivity.evaluate_warnings([
        {'symbol': f'00000{i}.SZ', 'date': '2024-01-02', 'position_weight': 0.05, 'estimated_nav_impact': 0.015}
        for i in range(4)
    ])
    assert big_nav['status'] == 'red_flag'


def test_dual_pilot_three_tier_adjudication_green_yellow_red():
    artifacts = {'replay_strategy.py': {'lines': 20}}
    clean_check = {
        'id': 'S1', 'status': 'pass', 'severity': 'none', 'actual_violation': 'no',
        'evidence': 'ok', 'references': [{'file': 'replay_strategy.py', 'location': 'line 1'}],
    }
    timeline = {
        'evaluation_use': 'test', 'first_evaluation_signal': '2020-01-02',
        'last_selection_signal': '2019-12-31', 'target': 'ret',
        'last_training_label_observation': '2019-12-31',
    }
    audits = {
        who: {'checks': [clean_check], 'validation_timeline': timeline, 'key_evidence_complete': True}
        for who in ('codex', 'gemini')
    }
    sims = {who: {'hard': [], 'pending': [], 'notes': [], 'program_gaps': []} for who in ('codex', 'gemini')}

    # Green
    g = dual_pilot.adjudicate_three_tier(audits, sims, [], None, artifacts)
    assert g['tier'] == 'green' and g['status'] == 'passed'

    # Yellow: non-P0 / opinion pending item without evidence-backed P0
    sims_y = {
        'codex': {'hard': [], 'pending': [('S2', '两家对基准口径看法略有不同')], 'notes': [], 'program_gaps': []},
        'gemini': {'hard': [], 'pending': [], 'notes': [], 'program_gaps': []},
    }
    y = dual_pilot.adjudicate_three_tier(audits, sims_y, [], None, artifacts)
    assert y['tier'] == 'yellow'
    assert y['status'] == 'passed_with_dispute_banner'
    assert y['dispute_banner']['red_highlight'] is True

    # Red: evidence-backed P0 violation
    p0_audits = {
        'codex': {
            'checks': [{
                'id': 'S1', 'status': 'fail', 'severity': 'P0', 'actual_violation': 'yes',
                'evidence': 'line 1 使用了未来收盘价',
                'references': [{'file': 'replay_strategy.py', 'location': 'line 1'}],
            }],
            'validation_timeline': timeline,
            'key_evidence_complete': True,
        },
        'gemini': audits['gemini'],
    }
    ev_conflicts = dual_pilot.evidence_backed_p0_disputes(p0_audits, artifacts)
    assert len(ev_conflicts) == 1
    r = dual_pilot.adjudicate_three_tier(p0_audits, sims, ev_conflicts, None, artifacts)
    assert r['tier'] == 'red' and r['status'] == 'audit_rejected'


def test_stage0_ensure_document_bundle_real_pdf(tmp_path):
    import pymupdf

    pdf_path = tmp_path / 'sample.pdf'
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), 'Quantitative strategy test report page 1 with enough native characters to skip OCR.')
    doc.save(pdf_path)
    doc.close()

    job = tmp_path / 'job'
    job.mkdir()
    info = smooth.ensure_document_bundle(job, {'source_pdf': str(pdf_path)})
    assert info is not None
    assert info['page_count'] == 1
    assert (job / 'document' / 'manifest.json').is_file()
    assert (job / 'document' / 'pages' / 'page-0001.md').is_file()
    assert (job / 'document' / 'pages' / 'page-0001.png').is_file()


def test_canonical_domain_menu_and_brief_validator():
    menu = design_review_gate.load_allowed_domain_menu()
    assert len(menu) >= 15
    prompt = design_review_gate.build_design_prompt('--- PDF 第 1 页 ---\n测试研报')
    assert '标准数据域菜单' in prompt
    assert 'unsupported:' in prompt

    ok = design_review_gate.validate_brief_domains({
        'required_fields': ['cn_trading_calendar', 'a_share_daily_ohlcv_and_adj', 'unsupported:patent_data']
    })
    assert ok['ok'] is True
    assert ok['unsupported'] == ['unsupported:patent_data']

    bad = design_review_gate.validate_brief_domains({
        'required_fields': ['cn_trading_calendar', 'dividend_history_4y_and_net_profit_4y']
    })
    assert bad['ok'] is False
    assert bad['invalid'] == ['dividend_history_4y_and_net_profit_4y']

    resolved = smooth.resolve_domains(
        {'cn_trading_calendar': {'status': 'supported'}},
        ['cn_trading_calendar', 'unsupported:patent_data'],
    )
    assert resolved['unsupported:patent_data']['status'] == 'unsupported'
    assert resolved['unsupported:patent_data']['reason'] == 'patent_data'


def test_agy_cli_local_neon_and_parallel_batch(tmp_path, monkeypatch):
    fake_agy = tmp_path / 'agy.exe'
    fake_agy.write_text('', encoding='utf-8')
    cmd = model_backends.build_agy_command(
        str(fake_agy), 'gemini-4-neon-xhigh', prompt='review', conversation_id='conv-1', add_dirs=(tmp_path,)
    )
    assert '--model' in cmd and 'gemini-4-neon-xhigh' in cmd
    assert '--dangerously-skip-permissions' in cmd
    assert '--resume' in cmd and 'conv-1' in cmd
    assert '-p=review' in cmd

    def fake_capture(command, job, work, *, timeout, prompt=None):
        return SimpleNamespace(
            stdout=json.dumps({
                'conversation_id': 'conv-2',
                'status': 'SUCCESS',
                'response': '{"ok": true}',
                'usage': {'total_tokens': 123},
            }),
            stderr='',
            returncode=0,
        )

    res = model_backends.run_gemini_agy_turn(
        job=tmp_path,
        work=tmp_path,
        config={'agy': str(fake_agy)},
        prompt='design',
        capture_fn=fake_capture,
        diagnostic_fn=str,
    )
    assert res['backend'] == 'agy_cli'
    assert res['model'] == 'gemini-4-neon-xhigh'
    assert res['completed'] is True
    assert res['conversation_id'] == 'conv-2'

    seen = []
    def fake_run(root, candidate, *, retry_blocked=False, routing_overrides=None):
        seen.append(candidate)
        return {'candidate': candidate, 'state': 'S4_DUAL_AUDIT_READY'}

    monkeypatch.setattr(smooth, 'run_candidate_to_v1', fake_run)
    out = smooth.run_parallel(tmp_path, ['c1', 'c2', 'c3'], workers=3)
    assert set(seen) == {'c1', 'c2', 'c3'}
    assert list(out.keys()) == ['c1', 'c2', 'c3']
    assert all(v['state'] == 'S4_DUAL_AUDIT_READY' for v in out.values())


def test_proxy_and_window_gate_4metric_validation_and_hard_halt():
    import numpy as np
    import pandas as pd
    import proxy_and_window_gate as gate

    rng = np.random.default_rng(42)
    dates = pd.bdate_range('2020-01-02', periods=400).strftime('%Y-%m-%d')
    base_ret = rng.normal(0.0003, 0.012, size=len(dates))
    target_close = 100.0 * np.cumprod(1.0 + base_ret)
    proxy_good_close = 100.0 * np.cumprod(1.0 + base_ret + rng.normal(0.0, 0.0005, size=len(dates)))

    target_df = pd.DataFrame({'date': dates, 'close': target_close})
    proxy_good_df = pd.DataFrame({'date': dates, 'close': proxy_good_close, 'amount': 50_000_000.0})

    ok_res = gate.validate_proxy_series(
        target_df, proxy_good_df, target_symbol='510000.SH', proxy_symbol='510300.SH',
    )
    assert ok_res['status'] == 'approved'
    assert ok_res['overlap_days'] == 400
    assert ok_res['metrics']['correlation'] >= 0.95

    # Reject short overlap (< 250 days)
    short_res = gate.validate_proxy_series(
        target_df.iloc[-120:], proxy_good_df.iloc[-120:],
        target_symbol='510000.SH', proxy_symbol='510300.SH',
    )
    assert short_res['status'] == 'rejected'
    assert any('重叠交易日不足' in r for r in short_res['reasons'])

    # Reject inflated proxy & illiquid proxy
    proxy_bad_close = 100.0 * np.cumprod(1.0 + base_ret + 0.0006)
    proxy_bad_df = pd.DataFrame({'date': dates, 'close': proxy_bad_close, 'amount': 500_000.0})
    bad_res = gate.validate_proxy_series(
        target_df, proxy_bad_df, target_symbol='510000.SH', proxy_symbol='519999.SH',
    )
    assert bad_res['status'] == 'rejected'
    assert any('代理收益虚高' in r for r in bad_res['reasons'])
    assert any('流动性不足' in r for r in bad_res['reasons'])

    # Pre-coding window gate: 2020-01-02 -> latest trading day
    pass_win = gate.evaluate_window_gate(
        {'510000.SH': {'start': '2020-01-02', 'end': '2026-12-08', 'proxy_symbol': '510300.SH'}},
        latest_trading_day='2026-12-08',
        proxy_validations=[ok_res],
    )
    assert pass_win['status'] == 'ok' and pass_win['allow_coding'] is True

    # Late start -> hard history_short before coding
    late_win = gate.evaluate_window_gate(
        {'510000.SH': ('2022-03-01', '2026-12-08')},
        latest_trading_day='2026-12-08',
    )
    assert late_win['status'] == 'history_short' and late_win['allow_coding'] is False

    # Premature end -> window_not_latest
    stale_win = gate.evaluate_window_gate(
        {'510000.SH': ('2020-01-02', '2025-12-31')},
        latest_trading_day='2026-12-08',
    )
    assert stale_win['status'] == 'window_not_latest' and stale_win['allow_coding'] is False

    # Protocol window check
    assert gate.verify_protocol_window('2020-01-02', '2026-12-08', latest_trading_day='2026-12-08')['ok'] is True
    assert gate.verify_protocol_window('2021-01-04', '2026-12-08', latest_trading_day='2026-12-08')['ok'] is False
    assert gate.verify_protocol_window('2020-01-02', '2025-12-31', latest_trading_day='2026-12-08')['ok'] is False
    # Prefer report's earlier start date; 2020-01-02 is only the latest-allowed fallback valve
    resolved = gate.resolve_target_start_date('2015-01-05', '2016-01-04')
    assert resolved['ok'] is True and resolved['target_start'] == '2016-01-04'
    assert gate.verify_protocol_window(
        '2016-01-04', '2026-12-08', latest_trading_day='2026-12-08',
        report_start='2015-01-05', earliest_available_start='2016-01-04',
    )['ok'] is True
    truncated = gate.verify_protocol_window(
        '2020-01-02', '2026-12-08', latest_trading_day='2026-12-08',
        report_start='2015-01-05', earliest_available_start='2016-01-04',
    )
    assert truncated['ok'] is False and any('禁止人为截短' in r for r in truncated['reasons'])
    assert gate.verify_protocol_window(
        '2020-01-02', '2026-12-08', latest_trading_day='2026-12-08',
        report_start='2015-01-05', earliest_available_start='2020-01-02',
    )['ok'] is True


def test_proxy_zero_mean_oscillation_passes_and_one_sided_drift_rejected():
    import numpy as np
    import pandas as pd
    import proxy_and_window_gate as gate

    rng = np.random.default_rng(123)
    dates = pd.bdate_range('2020-01-02', periods=500).strftime('%Y-%m-%d')
    base_ret = rng.normal(0.0003, 0.015, size=len(dates))
    target_close = 100.0 * np.cumprod(1.0 + base_ret)
    target_df = pd.DataFrame({'date': dates, 'close': target_close})

    # 1) Zero-mean oscillation around target curve (TE ~4.8% <= 7%, |IR| ~0 <= 0.60) -> APPROVED
    osc_noise = rng.normal(0.0, 0.003, size=len(dates))
    osc_noise = osc_noise - np.mean(osc_noise)
    proxy_osc_close = 100.0 * np.cumprod(1.0 + base_ret + osc_noise)
    proxy_osc_df = pd.DataFrame({'date': dates, 'close': proxy_osc_close, 'amount': 50_000_000.0})
    osc_res = gate.validate_proxy_series(
        target_df, proxy_osc_df, target_symbol='563300.SH', proxy_symbol='159531.SZ',
    )
    assert osc_res['status'] == 'approved', osc_res
    assert 0.03 < osc_res['metrics']['tracking_error'] <= 0.07
    assert osc_res['metrics']['drift_ir'] <= 0.60

    # 2) Persistent one-sided drift: small CAGR diff (~2.0% <= 2.5%) & small TE (~1.4% <= 7%),
    #    but |IR| > 0.60 -> REJECTED for systematic one-sided drift
    drift_noise = rng.normal(0.0, 0.0009, size=len(dates))
    drift_noise = drift_noise - np.mean(drift_noise) + 0.00008
    proxy_drift_close = 100.0 * np.cumprod(1.0 + base_ret + drift_noise)
    proxy_drift_df = pd.DataFrame({'date': dates, 'close': proxy_drift_close, 'amount': 50_000_000.0})
    drift_res = gate.validate_proxy_series(
        target_df, proxy_drift_df, target_symbol='563300.SH', proxy_symbol='519998.SH',
    )
    assert drift_res['status'] == 'rejected', drift_res
    assert drift_res['metrics']['tracking_error'] <= 0.07
    assert drift_res['metrics']['cagr_diff'] <= 0.025
    assert drift_res['metrics']['drift_ir'] > 0.60
    assert any('单边漂移' in r for r in drift_res['reasons'])


def write_stage45_fixture(job, *, stage='NEED_WEB_R1'):
    """Create an internally bound Stage 4.5 receipt for audit-focused tests."""
    import v1_handoff as handoff

    audit = job / 'dual-audit'
    live = job / 'live_parity'
    workspace = live / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    score = job / 'v1_result.json'
    packet = audit / 'r1_blind_packet.txt'
    if not score.exists():
        handoff.save_json(score, {'screening_status': 'PASS', 'evidence_status': 'clear'})
    handoff.save_json(job / 'v1_quality.json', {'account_status': 'verified'})
    handoff.save_json(job / 'implementation.json', {'fixture': job.name})
    handoff.save_json(audit / 'audit-coverage.json', {'fixture': 'frozen audit coverage'})
    (job / 'ledger.csv').write_text('date,equity\n2026-12-01,300000\n', encoding='utf-8')
    (workspace / 'ledger.csv').write_bytes((job / 'ledger.csv').read_bytes())
    (live / 'v1_result.json').write_bytes(score.read_bytes())
    provenance = workspace / 'live_data_provenance.json'
    handoff.save_json(provenance, {'fixture': 'isolated stage 45'})
    bindings = dict(
        request_sha256=handoff.digest(job / 'implementation.json'),
        cache_ledger_sha256=handoff.digest(job / 'ledger.csv'),
        cache_v1_sha256=handoff.digest(score),
        live_ledger_sha256=handoff.digest(workspace / 'ledger.csv'),
        live_v1_sha256=handoff.digest(live / 'v1_result.json'),
        live_data_provenance=dict(sources=['mock'], input_hashes={'fixture': 'hash'},
                                  consumed_hashes={'fixture': 'hash'},
                                  provenance_sha256=handoff.digest(provenance)),
    )
    parity = job / 'live_parity_report.json'
    handoff.save_json(parity, dict(status='PARITY_PASS', passed=True, bindings=bindings,
                                  metrics=dict(live_v1_status='PASS', live_account_checks_ok=True,
                                               live_evidence_status='clear')))
    for name in ('v1_result.json', 'v1_quality.json', 'live_parity_report.json'):
        (audit / name).write_bytes((job / name).read_bytes())
    state = dict(version='4.2', candidate=job.name, state=stage, history=[],
                 ledger=dict(path='ledger.csv', sha256=bindings['cache_ledger_sha256']),
                 v1=dict(path=score.name, sha256=bindings['cache_v1_sha256'],
                         screening_status='PASS', evidence_status='clear'),
                 r1=dict(path='dual-audit/r1_blind_packet.txt', sha256=handoff.digest(packet),
                         score_sha256=bindings['cache_v1_sha256'],
                         coverage_sha256=handoff.digest(audit / 'audit-coverage.json')),
                 live_parity=dict(status='PARITY_PASS', passed=True, path=parity.name, sha256=handoff.digest(parity),
                                  **{key: bindings[key] for key in (
                                      'request_sha256', 'live_ledger_sha256', 'live_v1_sha256')}))
    handoff.save_json(job / 'pipeline_state.json', state)
    return state


def test_post_v1_dual_audit_r1_r2_health_end_to_end(tmp_path):
    import dual_audit_runner
    import v1_handoff as handoff

    def make_health_items():
        return [
            {'id': i + 1, 'name': name, 'status': 'pass', 'observation': 'ok', 'evidence': 'ledger.csv'}
            for i, name in enumerate(dual_audit_runner.HEALTH_ITEM_NAMES)
        ]

    # Case 1: Green path (R1 both PASS -> skip R2 -> 16-item healthcheck -> COMPLETED_PUBLISHED)
    job = tmp_path / 'sim_pass_green'
    audit_dir = job / 'dual-audit'
    audit_dir.mkdir(parents=True)
    packet = audit_dir / 'r1_blind_packet.txt'
    packet.write_text('--- frozen blind packet ---\nstrategy=sim_pass_green\n', encoding='utf-8')
    v1_path = job / 'v1_result.json'
    handoff.save_json(v1_path, {
        'name': 'sim_pass_green', 'benchmark_revision': 'V1-R6-20261125',
        'screening_status': 'PASS', 'evidence_status': 'clear',
        'start': '2020-01-02', 'end': '2026-12-09', 'years': 6.9,
        'cagr': 0.18, 'mdd': 0.15, 'volatility': 0.14, 'bucket': '平衡',
    })
    handoff.save_json(job / 'config.json', {'codex': 'codex.exe', 'model_overrides': {}})
    write_stage45_fixture(job)

    calls = []

    def fake_codex(prompt, route):
        calls.append(('codex', route['effort']))
        if '16 项' in prompt:
            return {'items': make_health_items(), 'overall_score': 88, 'summary': '实盘就绪'}
        return {'verdict': 'PASS', 'key_evidence_complete': True, 'findings': [], 'summary': '无违规'}

    def fake_gemini(prompt, model):
        calls.append(('gemini', model))
        if '16 项' in prompt:
            return {'items': make_health_items(), 'overall_score': 86, 'summary': '稳健可上'}
        return {'verdict': 'PASS', 'key_evidence_complete': True, 'findings': [], 'summary': '逻辑清晰'}

    st = smooth.run_post_v1_audit(
        job,
        routing_overrides={'audit_effort': 'medium'},
        codex_runner=fake_codex,
        gemini_runner=fake_gemini,
    )
    assert st['state'] == 'COMPLETED_PUBLISHED'
    assert st['final_report']['conclusion'] == 'PUBLISHABLE'
    assert st['final_report']['adjudication_tier'] == 'green'
    assert ('codex', 'medium') in calls
    final = handoff.read_json(job / 'final_report.json')
    assert final['r2']['triggered'] is False
    assert final['health']['items_count'] == 16

    # Case 2: Red path (R1 P0 dispute -> R2 triggered -> P0 confirmed -> STOPPED_AUDIT_FAIL)
    job_red = tmp_path / 'sim_pass_red'
    (job_red / 'dual-audit').mkdir(parents=True)
    p2 = job_red / 'dual-audit' / 'r1_blind_packet.txt'
    p2.write_text('packet red', encoding='utf-8')
    handoff.save_json(job_red / 'v1_result.json',
                      {'screening_status': 'PASS', 'evidence_status': 'clear', 'cagr': 0.25, 'mdd': 0.10})
    handoff.save_json(job_red / 'config.json', {'codex': 'codex.exe', 'model_overrides': {}})
    write_stage45_fixture(job_red)

    def confirmed(evidence):
        return {'verdict': 'FAIL', 'resolutions': [
            {'source_reviewer': 'joint', 'finding_id': 'VERDICT_DIFF', 'assessment': 'confirmed',
             'evidence': evidence},
            {'source_reviewer': 'codex', 'finding_id': 'F1', 'assessment': 'confirmed',
             'evidence': evidence},
        ], 'late_p0': [], 'summary': '确认 P0'}

    def fake_codex_red(prompt, route):
        if 'R2 交叉质证' in prompt:
            return confirmed('确认未来函数')
        return {'verdict': 'FAIL', 'key_evidence_complete': True,
                'findings': [{'id': 'F1', 'severity': 'P0', 'actual_violation': 'yes', 'evidence': '使用收盘价信号同日成交', 'reference': 'replay_strategy.py'}],
                'summary': '发现P0'}

    def fake_gemini_red(prompt, model):
        if 'R2 交叉质证' in prompt:
            return confirmed('复核属实')
        return {'verdict': 'PASS', 'key_evidence_complete': True, 'findings': [], 'summary': '初看通过'}

    st_red = smooth.run_post_v1_audit(job_red, codex_runner=fake_codex_red, gemini_runner=fake_gemini_red)
    assert st_red['state'] == 'STOPPED_AUDIT_FAIL'
    final_red = handoff.read_json(job_red / 'final_report.json')
    assert final_red['r2']['triggered'] is True
    assert final_red['conclusion'] == 'NOT_PUBLISHABLE'



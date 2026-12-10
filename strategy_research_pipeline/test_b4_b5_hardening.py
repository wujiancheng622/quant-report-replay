from pathlib import Path

import model_backends
import model_routing
import proxy_and_window_gate
import web_pulse_v42_smooth as pulse


def test_cross_day_freeze_grace_window():
    # Strict without frozen_at: still rejects stale end
    strict = proxy_and_window_gate.verify_protocol_window(
        '2020-01-02', '2026-12-09', latest_trading_day='2026-12-10',
    )
    assert not strict['ok']
    assert not strict['cross_day_grace_applied']

    # Cross-day resume with frozen_at='2026-12-09': allowed within 3-day grace
    grace = proxy_and_window_gate.verify_protocol_window(
        '2020-01-02', '2026-12-09', latest_trading_day='2026-12-10',
        frozen_at='2026-12-09T18:00:00Z',
    )
    assert grace['ok']
    assert grace['cross_day_grace_applied']

    # Excessive lag (>3 days) still rejected even with frozen_at
    too_old = proxy_and_window_gate.verify_protocol_window(
        '2020-01-02', '2026-12-01', latest_trading_day='2026-12-10',
        frozen_at='2026-12-01',
    )
    assert not too_old['ok']


def test_glm_1308_quota_detection():
    err = '{"error":{"code":"1308","message":"You have reached the 5-hour usage limit. You can continue later."}}'
    assert model_backends.detect_quota_error(err) is not None
    parsed = model_backends.parse_opencode_jsonl('', err, 1)
    assert parsed['quota_limited'] is True
    assert '1308' in parsed['quota_reason'] or '5-hour' in parsed['quota_reason']


def test_opencode_length_truncation_surfaced():
    stdout = '{"type":"step_finish","sessionID":"ses_1","part":{"reason":"length","tokens":{"reasoning":31999,"output":1}}}\n'
    parsed = model_backends.parse_opencode_jsonl(stdout, '', 0)
    assert parsed['completed'] is False
    assert parsed['finish_reason'] == 'length'
    assert 'length' in parsed['raw_message']
    assert '31999' in parsed['raw_message']


def test_glm54_temp_profile_routes_gemini_to_web_no_fallback(tmp_path):
    cfg = Path(__file__).with_name('model_routing_glm54_temp.json')
    routes = model_routing.load({'model_config': cfg})
    assert model_routing.gemini_backend_for(routes) == 'gemini_web'
    assert routes['gemini']['model'] == 'gemini-web-task-neon'

    called = {}
    def fake_web(**kwargs):
        called['phase'] = kwargs['phase']
        return '{"ok": true}'

    res = model_backends.run_gemini_turn(
        backend='gemini_web',
        job=tmp_path / 'cand',
        work=tmp_path,
        config={},
        prompt='test prompt',
        capture_fn=None,
        diagnostic_fn=str,
        web_executor=fake_web,
    )
    assert res['backend'] == 'gemini_web'
    assert res['host'] == 'web'
    assert res['completed'] is True
    assert called['phase'] == 'stage_2a_design_draft'

    # Failure in gemini_web MUST NOT fall back to agy_cli
    def failing_web(**kwargs):
        raise RuntimeError('web offline')

    fail = model_backends.run_gemini_turn(
        backend='gemini_web',
        job=tmp_path / 'cand',
        work=tmp_path,
        config={},
        prompt='test prompt',
        capture_fn=None,
        diagnostic_fn=str,
        web_executor=failing_web,
    )
    assert fail['backend'] == 'gemini_web'
    assert fail['completed'] is False
    assert '禁止静默回退本地 agy' in fail['message']


def test_session_prompt_contains_bj_and_cross_day_rules(tmp_path):
    job = tmp_path / 'cand'
    work = job / 'workspace'
    work.mkdir(parents=True)
    prompt = pulse.session_prompt(job, work)
    assert '.BJ' in prompt
    assert 'cross-day/overnight grace' in prompt


def test_glm_default_effort_rule():
    # 1. Temp GLM profile file enforces high / high / max
    cfg = Path(__file__).with_name('model_routing_glm54_temp.json')
    routes = model_routing.load({'model_config': cfg})
    assert routes['design_review']['effort'] == 'high'
    assert routes['coding']['effort'] == 'high'
    assert routes['coding']['escalation_effort'] == 'high'
    assert routes['audit']['effort'] == 'max'

    # 2. Setting GLM model via CLI override alone automatically enforces high / high / max
    auto = model_routing.load({
        'design_review_backend': 'opencode_cli',
        'design_review_model': 'zai-coding-plan/glm-5.4',
        'coding_backend': 'opencode_cli',
        'coding_model': 'zai-coding-plan/glm-5.4',
        'audit_backend': 'opencode_cli',
        'audit_model': 'zai-coding-plan/glm-5.4',
    })
    assert auto['design_review']['effort'] == 'high'
    assert auto['coding']['effort'] == 'high'
    assert auto['coding']['escalation_effort'] == 'high'
    assert auto['audit']['effort'] == 'max'

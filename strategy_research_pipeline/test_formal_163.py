from contextlib import closing
import sqlite3

import pytest

import dual_pilot
import runner
from v1_handoff import read_json, save_json


@pytest.mark.parametrize('created, expected_calls', [(None, 0), (99, 0), (100, 1), (101, 1)])
def test_relay_sends_only_new_drafts_once(tmp_path, monkeypatch, created, expected_calls):
    runtime = tmp_path / 'runner'
    jobs = runtime / 'jobs'
    job = jobs / 'candidate'
    audit = job / 'dual-audit'
    audit.mkdir(parents=True)
    (job / 'audit.md').write_text('审计附件', encoding='utf-8')
    save_json(audit / 'facts.json', {'status': 'audit_rejected'})
    score = {'screening_status': 'PASS', 'cagr': .1, 'mdd': .2}
    payload = {'audited_status': 'audit_rejected', 'score': score, 'explanation': '补充原文证据。'}
    if created is not None:
        payload['created_at_ns'] = created
    draft = audit / 'draft.json'
    save_json(draft, payload)
    sent = []
    monkeypatch.setattr(runner, 'DUAL_PILOT', True)
    monkeypatch.setattr(runner, 'FORMAL_MAIL_SINCE_NS', 100)
    monkeypatch.setattr(runner, 'JOBS', jobs)
    monkeypatch.setattr(runner, 'RUNTIME', runtime)
    monkeypatch.setattr(runner, 'dual_pilot', dual_pilot, raising=False)
    monkeypatch.setattr(dual_pilot, 'compose_after_retry', lambda *_: draft)
    monkeypatch.setattr(runner.pipeline_mail, 'send', lambda _, message: sent.append(message))
    record = {'id': 'candidate', 'title': '新研报', 'url': 'source.pdf'}
    protocol = {'strategy_version': 'v1', 'source_kind': 'original'}
    expected = 'SMTP_ACCEPTED' if expected_calls else 'PILOT_OFFLINE_OUTBOX'
    assert runner.relay(record, score, protocol, job, '初审拒绝') == expected
    assert runner.relay(record, score, protocol, job, '初审拒绝') == expected
    assert len(sent) == expected_calls
    if sent:
        assert '补充原文证据' in sent[0].get_body().get_content()
        assert len(list(sent[0].iter_attachments())) == 1


def test_recovery_ignores_historical_outbox(tmp_path, monkeypatch):
    queue = tmp_path / 'mail_outbox'
    queue.mkdir()
    old = queue / 'old.json'
    record = {'status': 'READY', 'job': str(tmp_path)}
    save_json(old, record)
    monkeypatch.setattr(runner, 'DUAL_PILOT', True)
    monkeypatch.setattr(runner, 'FORMAL_MAIL_SINCE_NS', 100)
    monkeypatch.setattr(runner, 'RUNTIME', tmp_path)
    monkeypatch.setattr(runner, 'send_notification', lambda _: pytest.fail('historical event selected'))
    with closing(sqlite3.connect(':memory:')) as db:
        runner.recover_notifications(db)
    assert read_json(old) == record

from hashlib import sha256
from types import SimpleNamespace

import market_data_sources
import source_grounding as grounding
from v1_handoff import save_json


def test_auction_requires_execution_context(tmp_path):
    (tmp_path/'source.pdf').write_bytes(b'original')
    pages = tmp_path/'document/pages'
    pages.mkdir(parents=True)
    page = pages/'page-0010.txt'
    manifest = tmp_path/'document/manifest.json'
    page.write_text('日内收益率因子使用当日开盘价。集合竞价是早盘价格发现的一部分。',encoding='utf-8')
    save_json(manifest,dict(sha256=sha256(b'original').hexdigest(),pages=[dict(page=10)],
                            artifacts={'pages/page-0010.txt':sha256(page.read_bytes()).hexdigest()}))
    assert not grounding.execution_policy(tmp_path,None)['opening_auction_price']['blocking_allowed']
    page.write_text('组合月末形成信号。次日调仓必须使用09:25集合竞价成交价。',encoding='utf-8')
    assert not grounding.execution_policy(tmp_path,None)['opening_auction_price']['blocking_allowed']
    save_json(manifest,dict(sha256=sha256(b'original').hexdigest(),pages=[dict(page=10)],
                            artifacts={'pages/page-0010.txt':sha256(page.read_bytes()).hexdigest()}))
    anchored = grounding.execution_policy(tmp_path,None)['opening_auction_price']
    assert anchored['blocking_allowed'] and anchored['source_anchors'][0]['page'] == page.name


def test_only_external_fingerprint_bound_override_is_accepted(tmp_path):
    job = tmp_path/'job'
    job.mkdir()
    (job/'source.pdf').write_bytes(b'original')
    rule = {sha256(b'original').hexdigest():{'opening_auction_price':'用户批准的交易微观结构专项'}}
    save_json(job/'approved-execution-data.json',rule)
    assert not grounding.execution_policy(job,tmp_path)['opening_auction_price']['blocking_allowed']
    save_json(tmp_path/'approved-execution-data.json',rule)
    assert grounding.execution_policy(job,tmp_path)['opening_auction_price']['blocking_allowed']


def test_disclosure_and_imposed_auction_are_distinguished():
    assert not grounding.ungrounded_auction_rule('采用日线开盘价作为成交代理，不承诺09:25竞价成交。')
    assert grounding.ungrounded_auction_rule('开盘成交必须使用真实的09:25集合竞价成交价。')


def test_auction_missing_data_halt_and_open_price_comparison():
    halt = '09:25集合竞价逐笔数据缺失则中止正式回放'
    compare = '必须区分日线开盘价与09:25集合竞价价差，成交使用日线开盘价'
    assert grounding.ungrounded_auction_rule(halt)
    assert grounding.auction_anchors([('page',halt)])
    assert not grounding.ungrounded_auction_rule(compare)
    assert not grounding.auction_anchors([('page',compare)])


def test_structured_auction_requirements():
    assert grounding.ungrounded_auction_rule({'execution':{'auction_matching_required':True}})
    assert grounding.ungrounded_auction_rule({
        'data_dependencies':[{'field':'opening_auction_ticks','required':True}]})
    assert not grounding.ungrounded_auction_rule({
        'execution':{'opening_auction_required':False},
        'data_dependencies':[{'field':'opening_auction_ticks','required':False},
                             {'field':'open','required':True}]})


def test_auction_absent_from_source_is_not_a_missing_data_probe(tmp_path):
    (tmp_path/'source.pdf').write_bytes(b'original')
    save_json(tmp_path/market_data_sources.REQUEST,
              dict(field='opening_auction_price',date='20130201',symbols=['600482.SH']))
    result = market_data_sources.check(tmp_path,SimpleNamespace(PILOT_DATA=tmp_path.parent),enforce_source=True)
    assert result['status'] == 'not_applicable'
    assert not result['sources'] and not result['missing_symbols']

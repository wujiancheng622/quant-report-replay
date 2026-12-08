import json
from collections import Counter
from datetime import datetime
from pathlib import Path

import pytest


@pytest.fixture(scope='module')
def profile():
    path = Path(__file__).with_name('data_source_capability_profile.json')
    return json.loads(path.read_text(encoding='utf-8'))


def test_domain_contract(profile):
    assert profile['schema_version'] == 'data_source_capability_profile_v2'
    assert profile['source_priority']['order'] == ['qmt_8002', 'tushare_5000', 'ftshare_free']
    assert profile['caching_policy']['mode'] == 'live_first_strict_immutable_only'
    domains = profile['domains']
    assert 'patent_data' not in domains
    aliases = set()
    for domain in domains.values():
        assert {'status', 'primary', 'backup', 'aliases', 'key_fields', 'caveat'} <= domain.keys()
        for alias in domain['aliases']:
            assert domain['status'] == 'supported'
            assert alias not in aliases and alias not in domains
            aliases.add(alias)
    assert 'patent_data' not in aliases


@pytest.mark.parametrize(
    'source,minimum',
    [('qmt_8002', 14), ('tushare_5000', 77), ('ftshare_free', 168)],
)
def test_interface_contract_and_summary(profile, source, minimum):
    entries = profile['interfaces'][source]
    summary = profile['summary_stats'][source]
    assert len(entries) >= minimum
    assert len({entry['name'] for entry in entries}) == len(entries) == summary['total_tested']
    assert Counter(entry['status'] for entry in entries) == summary['status_counts']
    for entry in entries:
        assert entry['method'] in ('GET', 'POST')
        assert entry['path']
        assert isinstance(entry['input_params'], list)
        for parameter in entry['input_params']:
            assert {'name', 'required'} <= parameter.keys()
            assert 'type' in parameter or 'anyOf' in parameter
            assert parameter['required'] in (True, False, None)
        fields = entry['output_fields']
        assert isinstance(fields, list) and all(isinstance(name, str) and name for name in fields)
        assert len(fields) == len(set(fields))
        assert entry['sample_rows'] is None or (
            type(entry['sample_rows']) is int and entry['sample_rows'] >= 0
        )
        assert isinstance(entry['pagination_limit'], dict)
        assert entry['pit_semantics']
        assert 'sample_request' in entry['coverage']
        assert isinstance(entry['caveats'], list)
        assert datetime.fromisoformat(entry['verified_at']).utcoffset() is not None


def test_observed_market_and_financial_shapes(profile):
    interfaces = profile['interfaces']
    qmt = {entry['name']: entry for entry in interfaces['qmt_8002']}
    assert {'time', 'preClose', 'suspendFlag'} <= set(qmt['market_data']['output_fields'])
    assert qmt['market_data_batch']['pagination_limit']['max_symbols'] == 20
    assert 'up_limit' not in qmt['instrument']['output_fields']
    assert 'UpStopPrice' in qmt['instrument']['output_fields']
    tables = profile['qmt_financial_tables']
    assert len(tables) == 8
    assert sum(table['sample_rows'] for table in tables) == qmt['financial_query']['sample_rows']
    for table in tables:
        assert table['coverage']['sample_request']['versions'] == 'all'
        assert table['coverage']['sample_request']['tables'] == [table['name']]
        assert table['output_fields'][:6] == [
            'code', 'period', 'announce', 'version', 'n_versions', 'first_announce'
        ]

    tushare = {entry['name']: entry for entry in interfaces['tushare_5000']}
    assert {'ann_date', 'f_ann_date', 'end_date'} <= set(tushare['income']['output_fields'])
    assert tushare['stock_basic_P']['sample_rows'] == 0
    assert tushare['stock_basic_P']['output_fields']
    assert tushare['cb_price_chg']['api_code'] == 40203
    assert tushare['cb_price_chg']['output_fields'] == []

    ftshare = {entry['path'].rsplit('/', 1)[-1]: entry for entry in interfaces['ftshare_free']}
    factor = ftshare['stock-adjust-factor']
    assert factor['output_fields'] == ['symbol', 'trade_date', 'adj_factor', 'ex_adj_factor']
    assert factor['response_fields_by_path']['data.records[]'] == factor['output_fields']
    assert ftshare['periodic-reports']['http_status'] == 403

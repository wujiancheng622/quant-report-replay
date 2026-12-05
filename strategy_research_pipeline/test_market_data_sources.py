import pytest

import market_data_sources as sources


@pytest.mark.parametrize('statuses, expected, called', [
    (('covered', 'pending', 'pending'), 'covered', ('QMT',)),
    (('empty', 'permission_denied', 'covered'), 'covered', sources.ORDER),
    (('unsupported', 'permission_denied', 'empty'), 'unavailable', sources.ORDER),
    (('pending', 'permission_denied', 'unsupported'), 'pending', sources.ORDER),
])
def test_source_resolution(tmp_path,statuses,expected,called):
    observed = []

    def adapter(name,status):
        def probe(requirement, remaining, attempt):
            observed.append(name)
            return dict(status=status,covered_symbols=remaining if status == 'covered' else [])
        return probe

    requirement = dict(field='opening_auction_price',date='20130201',symbols=['000012.SZ','600008.SH'])
    result = sources.inspect_requirement(tmp_path,requirement,{name:adapter(name,status)
                                                               for name,status in zip(sources.ORDER,statuses)})
    assert result['status'] == expected
    assert tuple(observed) == called
    assert result['missing_symbols'] == ([] if expected == 'covered' else requirement['symbols'])

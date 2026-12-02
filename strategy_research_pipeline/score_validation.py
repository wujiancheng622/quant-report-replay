"""Verify a saved official grade against its ledger using its own V1 revision."""

from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
import math

import pandas as pd

from v1_handoff import digest, inside, ledger_rows, read_json


def normalized_ledger(frame, dates, manifest):
    return pd.DataFrame({'date': dates.strftime('%Y-%m-%d'),
                         'nav': frame[manifest.get('equity_column','nav')].to_numpy()}).to_csv(index=False)


def verify_values(benchmark, manifest, ledger, score):
    rules_path = benchmark.with_name('benchmark_v1.json')
    rules = read_json(rules_path)
    revision = score.get('benchmark_revision')
    if revision != rules['revision']:
        registered = rules.get('historical_scoring_fingerprints',{}).get(revision)
        if not registered:
            raise ValueError('正式成绩的 V1 版本没有对应的评分依据')
        archive = benchmark.parent/'history'/revision
        benchmark = inside(archive,'evaluate.py')
        rules_path = inside(archive,'benchmark_v1.json')
        if (digest(benchmark)!=registered['evaluator_sha256'] or digest(rules_path)!=registered['rules_sha256']
                or read_json(rules_path)['revision']!=revision):
            raise ValueError('历史 V1 评分器或规则与登记的指纹不一致')

    identity = {'name':manifest['strategy_id'], 'benchmark':rules['version'],
                'strategy_version':manifest['strategy_version'], 'strategy_type':manifest['strategy_type'],
                'cost_profile':manifest['cost_profile'], 'run_role':'OFFICIAL_MAIN', 'cost_scenario':'NORMAL'}
    if (any(score.get(key)!=value for key,value in identity.items())
            or manifest.get('run_role')!='OFFICIAL_MAIN' or manifest.get('cost_scenario')!='NORMAL'):
        raise ValueError('正式成绩与送检候选、版本或成本身份不匹配')

    # Use the same CSV number parsing as the original scoring subprocess.
    # assess() is read-only and does not create another official result.
    frame, dates = ledger_rows(ledger,manifest)
    nav = pd.read_csv(StringIO(normalized_ledger(frame,dates,manifest)))['nav'].to_numpy()
    spec = spec_from_file_location('recorded_v1_evaluator',benchmark)
    evaluator = module_from_spec(spec)
    spec.loader.exec_module(evaluator)
    settings = {}
    if 'drawdown_policy' in evaluator.RULES:
        settings['drawdown_scope'] = manifest.get('drawdown_scope')
        if score.get('drawdown_scope') != settings['drawdown_scope']:
            raise ValueError('正式成绩与冻结的回撤适用范围不匹配')
    seed = manifest.get('initial_date')
    if seed is not None:
        seed = pd.Timestamp(str(seed)).date().isoformat()
    expected = evaluator.assess(dates,nav,manifest['initial_capital'],seed,**settings)
    for key in ('cagr','mdd','required_cagr','scoring_mdd'):
        if key not in expected:
            continue
        value = score.get(key)
        if key not in score or (expected[key] is None and value is not None) or (
                expected[key] is not None and (type(value) not in (int,float) or not math.isfinite(value)
                or not math.isclose(value,expected[key],rel_tol=1e-12,abs_tol=1e-12))):
            raise ValueError(f'正式成绩的 {key} 与原版本评分器复核不符')
    grade = 'PASS' if expected['numeric_v1_pass'] else 'FAIL'
    if (score.get('screening_status')!=grade or score.get('numeric_v1_pass') is not expected['numeric_v1_pass']
            or score.get('return_drawdown_pass') is not expected['return_drawdown_pass']
            or any(score.get(k)!=expected[k] for k in ('start','end','failure_reason') if k in expected)):
        raise ValueError('正式 PASS/FAIL、区间或判分依据与原版本评分器复核不符')

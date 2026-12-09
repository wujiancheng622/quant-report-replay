"""Frozen execution defaults and the controlled runtime guard registry."""

from bisect import bisect_left, bisect_right
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import json
import math
import re
from types import MappingProxyType


PROFILE_ID = 'cn_daily_standard_v1'
_PROFILE = '''{
  "initial_capital": 300000.00,
  "cost_defaults": {
    "commission_rate": 0.0001,
    "etf_commission_rate": 0.0001,
    "min_commission": 5.00,
    "transfer_rate": 0.00001,
    "stamp_duty_rate": 0.0005,
    "slippage_rate": 0.0015,
    "cost_profile": "默认30万本金；股票与ETF佣金统一万1（最低5元，无免五），沪市股票过户费万0.1，股票卖出印花税千0.5，单边15bp保守滑点"
  },
  "target": "信号收盘后一次折算未复权价格下的目标整数股数，成交日不重算。原文约定优先。",
  "orders": "默认下一开市日以可验证价格成交。先卖后买；按冻结优先序分配确认可用资金，同优先级按证券代码排序。不足时向下取合法手数。",
  "carry": "仅顺延受阻未成交股数；新目标形成后覆盖旧剩余股数。",
  "lots": "按证券当日适用规则冻结最小申报数和步长。普通沪深A股及境内ETF通常买入100股或份整数倍；科创板最低200股、北交所最低100股，达到门槛后可逐股递增。全部清仓时合法零股一次卖出，送转后部分减仓按当日规则重整手。",
  "limits": "按方向依次查官方限价、当日有效前收参考价及历史适用板块规则计算的限价、拒绝该方向成交。按证券最小报价单位十进制四舍五入，等于方向限价时不成交。",
  "accounts": ["available_cash", "receivable", "shares", "equity"],
  "cash_availability": {
    "payment_flag": "pay_available_before_open",
    "liquidation_flag": "release_available_before_open",
    "default": "next_open_session"
  },
  "valuation": "停牌沿用最近可核原价，除权除息按独立权益证据更新，缺估值依据显式待核。",
  "corporate_action_key": ["symbol", "ex_date", "record_date"],
  "split_guard": "unsupported_split_factor_halt"
}'''
EXECUTION_PROFILE_SHA256 = sha256(_PROFILE.encode('utf-8')).hexdigest()
BINDING_FIELDS = ('execution_profile_id', 'execution_profile_sha256', 'formal_replay_window', 'runtime_guards')
SPLIT_GUARD = 'unsupported_split_factor_halt'
SUSPENDED_ACTION_GUARD = 'suspended_same_day_corp_action_halt'
DELIST_GUARD = 'delist_liquidation_unverified_halt'


def standard_profile():
    return json.loads(_PROFILE)


def cash_release_session(sessions, day, available_before_open):
    offset = (bisect_left if available_before_open is True else bisect_right)(sessions, day)
    return sessions[offset] if offset < len(sessions) else None


def validate_symbol_params(guard_id, params):
    if (not isinstance(params, dict) or set(params) - {'symbol'}
            or params.get('symbol') is not None and (not isinstance(params['symbol'], str)
                                                     or not re.fullmatch(r'\d{6}\.(SH|SZ|BJ)', params['symbol']))):
        raise ValueError(f'{guard_id} 的参数无效')


def validate_guard(guard_id, params, *, legacy=False):
    if guard_id not in GUARD_REGISTRY or legacy and guard_id != SPLIT_GUARD:
        raise ValueError(f'未知运行时守卫 {guard_id}')
    GUARD_REGISTRY[guard_id].validate_params(guard_id, params)


def covered_events(evidence, window, params, guard_id):
    symbol = params.get('symbol')
    if (evidence['status'] != 'verified' or evidence['scope'] != (symbol or 'all_replay_symbols')
            or date.fromisoformat(evidence['coverage_start']) > date.fromisoformat(window['start'])
            or date.fromisoformat(evidence['coverage_end']) < date.fromisoformat(window['end'])
            or not isinstance(evidence['events'], list)):
        raise ValueError(f'{guard_id} 缺完整适用范围的事件证据')
    return evidence['events']


def check_split_evidence(evidence, window, params, *, replay=None):
    """Require a continuous pre-replay data receipt for the scope of this guard."""
    symbol = params.get('symbol')
    for row in covered_events(evidence, window, params, SPLIT_GUARD):
        day = date.fromisoformat(row['ex_date']).isoformat()
        code, factor = row['symbol'], row['split_factor']
        if (not re.fullmatch(r'\d{6}\.(SH|SZ|BJ)', code) or symbol and code != symbol
                or type(factor) not in (int, float) or not math.isfinite(factor) or factor <= 0):
            raise ValueError(f'{SPLIT_GUARD} 拆并股数据无效')
        if window['start'] <= day <= window['end'] and factor != 1:
            raise ValueError(f'{SPLIT_GUARD} 命中 {code} {day} split_factor={factor}')


def check_suspended_actions(evidence, window, params, *, replay):
    from account_checks import verify_suspended_guard
    verify_suspended_guard(replay, covered_events(evidence, window, params, SUSPENDED_ACTION_GUARD), window, params)


def check_delist_events(evidence, window, params, *, replay):
    from account_checks import verify_delist_guard
    verify_delist_guard(replay, covered_events(evidence, window, params, DELIST_GUARD), window, params)


@dataclass(frozen=True)
class RuntimeGuard:
    validate_params: Callable
    verify: Callable
    needs_replay_account: bool = False


GUARD_REGISTRY = MappingProxyType({
    SPLIT_GUARD: RuntimeGuard(validate_symbol_params, check_split_evidence),
    SUSPENDED_ACTION_GUARD: RuntimeGuard(validate_symbol_params, check_suspended_actions, True),
    DELIST_GUARD: RuntimeGuard(validate_symbol_params, check_delist_events, True),
})


NON_FATAL_EDGE_POLICIES = MappingProxyType({
    'policy_version': 'cn_a_share_non_fatal_edges_v1',
    'principle': '仅对硬红线（未来函数/前视泄露、资金持仓错账、核心行情整段缺失）硬中止；以下常见A股极小边界一律按确定性交易所规则自动处理并写入 non_fatal_edge_warnings.json 留痕，绝不中断主回测与V1筛选。',
    'suspended_same_day_corp_action': '停牌且同日除权除息时，优先用当日官方涨跌停中值 (upper+lower)/2，否则按 (最近有效收盘价 - 每股现金分红) / (1 + 送转比例) 估算除权参考价作为当日盯市估值，留痕放行。',
    'suspended_or_unpriced_held_mark': '持仓股停牌或个别交易日缺收盘价时，沿用最近有效估值（若发生除权则用除权参考价），留痕放行。',
    'fractional_stock_distribution': '送转股出现小数零股时按整数向下取整 (ROUND_DOWN) 入账，余数留痕放行。',
    'delisting_without_sealed_recovery': '持仓退市缺清算回执时，按最后有效收盘价（或保守0回收告警）平仓结算并留痕放行。',
    'non_material_gap_on_held': '单只持仓个别非关键辅助字段缺失时记录告警并继续，不中断整组回测。',
})


def non_fatal_edge_policies():
    return dict(NON_FATAL_EDGE_POLICIES)

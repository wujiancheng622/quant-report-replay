"""Frozen execution defaults and the controlled runtime guard registry."""

from bisect import bisect_left, bisect_right
from datetime import date
from hashlib import sha256
import json
import math
import re


PROFILE_ID = 'cn_daily_standard_v1'
_PROFILE = '''{
  "initial_capital": 10000000.00,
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


def standard_profile():
    return json.loads(_PROFILE)


def cash_release_session(sessions, day, available_before_open):
    offset = (bisect_left if available_before_open is True else bisect_right)(sessions, day)
    return sessions[offset] if offset < len(sessions) else None


def validate_guard(guard_id, params):
    if guard_id != SPLIT_GUARD:
        raise ValueError(f'未知运行时守卫 {guard_id}')
    if (not isinstance(params, dict) or set(params) - {'symbol'}
            or 'symbol' in params and (not isinstance(params['symbol'], str)
                                       or not re.fullmatch(r'\d{6}\.(SH|SZ|BJ)', params['symbol']))):
        raise ValueError(f'{guard_id} 的参数无效')


def check_split_evidence(evidence, window, params):
    """Require a continuous pre-replay data receipt for the scope of this guard."""
    symbol = params.get('symbol')
    if (evidence['status'] != 'verified' or evidence['scope'] != (symbol or 'all_replay_symbols')
            or date.fromisoformat(evidence['coverage_start']) > date.fromisoformat(window['start'])
            or date.fromisoformat(evidence['coverage_end']) < date.fromisoformat(window['end'])
            or not isinstance(evidence['events'], list)):
        raise ValueError(f'{SPLIT_GUARD} 缺完整适用范围的拆并股证据')
    for row in evidence['events']:
        day = date.fromisoformat(row['ex_date']).isoformat()
        code, factor = row['symbol'], row['split_factor']
        if (not re.fullmatch(r'\d{6}\.(SH|SZ|BJ)', code) or symbol and code != symbol
                or type(factor) not in (int, float) or not math.isfinite(factor) or factor <= 0):
            raise ValueError(f'{SPLIT_GUARD} 拆并股数据无效')
        if window['start'] <= day <= window['end'] and factor != 1:
            raise ValueError(f'{SPLIT_GUARD} 命中 {code} {day} split_factor={factor}')

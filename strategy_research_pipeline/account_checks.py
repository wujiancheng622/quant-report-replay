"""Independent cash, position and NAV reconciliation for an exchange cash account."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
import math
from bisect import bisect_left
from pathlib import Path
import re

import pandas as pd

from execution_profiles import PROFILE_ID, cash_release_session, standard_profile
from v1_handoff import check_replay_seal, digest, expected_sessions, inside, read_json


class AccountMismatch(ValueError):
    """The available evidence contradicts the submitted replay."""


class ValuationEvidenceGap(ValueError):
    """The valuation evidence is incomplete for positions the replay held."""

    def __init__(self, impact, cash_evidence_gap=None):
        self.impact = impact
        peak = impact['largest_day']
        detail = (f"估值依据待核覆盖 {impact['position_days']} 条持仓、{impact['affected_days']} 日。"
                  f"{peak['date']} 账面敞口占比最高，{peak['recorded_value']:,.2f} 元，"
                  f"占当日净值 {peak['equity_fraction']:.2%}。实际净值差额待核")
        if cash_evidence_gap:
            detail += f'。权益核验另有缺口：{cash_evidence_gap}'
        super().__init__(detail)


def verify_distributions(job, spec, sealed, dates, holdings, events, supplement=None, *, standard=False):
    """Match expected cash rights and payments to independently rebuilt shares."""
    if supplement is None:
        name = spec.get('cash_actions')
        if not isinstance(name, str) or not name:
            raise ValueError('缺少已封存的现金权益全期覆盖检查')
        path = inside(job, name)
        if path.relative_to(job.resolve()).as_posix() not in sealed['files']:
            raise ValueError('现金权益清单未封存')
        supplement = read_json(path)
    if not isinstance(supplement, dict):
        raise ValueError('现金权益清单无效')
    coverage, actions = supplement.get('coverage'), supplement.get('actions')
    if (not isinstance(coverage,list) or not isinstance(actions,list)
            or any(not isinstance(item,dict) for item in (*coverage,*actions))):
        raise ValueError('现金权益需要覆盖回执和逐事件清单')

    def frozen_source(name):
        if not isinstance(name, str):
            raise ValueError('现金权益缺少原始证据路径')
        path = inside(job, name)
        if path.relative_to(job.resolve()).as_posix() not in sealed['files']:
            raise ValueError('现金权益或覆盖回执的原始依据未封存')
        return path.relative_to(job.resolve()).as_posix()

    def iso(value):
        if not isinstance(value, str) or pd.Timestamp(value).date().isoformat() != value:
            raise ValueError('现金权益日期必须使用 YYYY-MM-DD')
        return value

    covered = defaultdict(list)
    for item in coverage:
        source = frozen_source(item.get('source'))
        first, last = iso(item.get('start')), iso(item.get('end'))
        if first > last or not isinstance(item.get('symbol'), str) or not item['symbol']:
            raise ValueError('现金权益覆盖区间或标的无效')
        covered[item['symbol']].append((first, last))
    for symbol, (first,last) in holdings['spans'].items():
        if not any(start <= first and end >= last for start,end in covered[symbol]):
            raise ValueError(f'{symbol} 持仓跨度缺完整现金权益来源回执')

    def session(day):
        idx = bisect_left(dates, day)
        return dates[idx] if idx<len(dates) else None

    expected = {}
    observed_actions = {}
    aliases = {}
    payment_flag = standard_profile()['cash_availability']['payment_flag'] if standard else None
    for item in actions:
        identity, symbol = item.get('id'), item.get('symbol')
        if not isinstance(identity,str) or not identity or not isinstance(symbol,str) or not symbol:
            raise ValueError('现金权益缺事件身份或标的')
        source = frozen_source(item.get('source'))
        record, ex, pay = (iso(item.get(key)) for key in ('record_date','ex_date','pay_date'))
        amount = item.get('cash_per_share')
        if (not record<ex<=pay or type(amount) not in (float,int)
                or not math.isfinite(amount) or amount<=0):
            raise ValueError(f'{identity} 缺有效现金分配口径')
        terms = (symbol,record,ex,pay,amount)
        if standard:
            identity_key = (symbol,ex,record)
            if aliases.setdefault(identity,identity_key)!=identity_key:
                raise AccountMismatch(f'{identity} 的权益归并键存在冲突')
            identity = identity_key
            terms += (item.get(payment_flag) is True,)
        if identity in observed_actions:
            if observed_actions[identity]!=terms:
                raise ValueError(f'{identity} 的权益条款存在冲突')
            for key in ('distribution','settlement'):
                if (identity,key) in expected:
                    expected[identity,key]['sources'].add(source)
            continue
        observed_actions[identity] = terms
        if dates[0]<=record<=dates[-1] and record not in holdings['on_date'] and symbol in holdings['spans']:
            raise ValueError(f'{identity} 的权益登记日缺持仓依据')
        qty = holdings['on_date'].get(record,{}).get(symbol,0)
        if qty<=0 or session(ex) is None:
            continue
        total = round(qty*amount,2)
        if total==0:
            continue
        for kind,raw_day in (('distribution',ex),('settlement',pay)):
            day = session(raw_day)
            if standard and kind=='settlement':
                day = cash_release_session(dates,pay,item.get(payment_flag))
            if day is not None:
                expected[identity,kind] = dict(day=day,symbol=symbol,sources={source},total=total)

    for event in events.itertuples(index=False):
        if event.kind not in ('distribution','settlement'):
            continue
        identity = getattr(event,'action_id','')
        if pd.isna(identity):
            identity = ''
        if standard and identity:
            identity = aliases.get(identity,identity)
        options = [
            (key, action) for key,action in expected.items()
            if key[1]==event.kind and action['day']==event.date and action['symbol']==event.symbol
            and event.source in action['sources'] and (not identity or key[0]==identity)
        ]
        if len(options)>1:
            raise ValueError(f'{event.date} {event.symbol} 现金权益须提供唯一 action_id')
        if not options:
            raise AccountMismatch(f'{event.date} {event.symbol} 无对应权益、重复入账或结算日期错误')
        key, action = options[0]
        total = action['total']
        if event.kind=='distribution':
            payment = expected.get((key[0],'settlement'))
            valid = (agrees(event.cash_delta+event.receivable_delta,total)
                     and (not event.cash_delta or (payment and payment['day']==event.date
                          and agrees(event.cash_delta,total) and not event.receivable_delta)))
        else:
            valid = ((key[0],'distribution') not in expected
                     and agrees(event.cash_delta,total) and agrees(event.receivable_delta,-total))
        if not valid:
            raise AccountMismatch(f'{event.date} {event.symbol} 现金权益金额、确认或结算不符')
        del expected[key]
        if event.kind=='distribution' and event.cash_delta:
            expected.pop((key[0],'settlement'),None)
    if expected:
        identity, kind = next(iter(expected))
        raise AccountMismatch(f'{identity} 缺应有的现金权益流水 {kind}')


def verify_liquidations(job, spec, sealed, holdings, events):
    disposal = events[events['kind'].eq('liquidation')]
    if disposal.empty:
        return
    first = disposal.iloc[0]
    name = spec.get('liquidation_terms')
    if not isinstance(name,str) or not name:
        raise ValueError(f'{first.date} {first.symbol} 起有 {len(disposal)} 条清算或摘牌冲销，缺封存的回收条款')
    path = inside(job,name)
    if path.relative_to(job.resolve()).as_posix() not in sealed['files']:
        raise ValueError('清算回收条款未在回放前封存')
    terms = read_json(path)
    if not isinstance(terms,list) or any(not isinstance(item,dict) for item in terms):
        raise ValueError('清算回收条款须为逐标的事件数组')
    by_key = {}
    for item in terms:
        source = item.get('source')
        key = (item.get('date'),item.get('symbol'))
        if (any(not isinstance(value,str) or not value.strip() for value in key)
                or key in by_key or not isinstance(source,str) or not source):
            raise ValueError('清算回收条款缺日期、标的或公告，或发生重复')
        evidence = inside(job,source)
        if evidence==path or evidence.relative_to(job.resolve()).as_posix() not in sealed['files']:
            raise ValueError('清算回收条款的原始公告未封存')
        by_key[key] = item
    unresolved = []
    deliveries = events[(events['kind']=='share_change') & (events['quantity']>0)]
    for (day,symbol),posted in disposal.groupby(['date','symbol']):
        term = by_key.get((day,symbol),{})
        cash = term.get('cash_per_share')
        successor = term.get('successor')
        settlement = term.get('settlement')
        identity = f'{day} {symbol}'
        if (type(cash) not in (int,float) or not math.isfinite(cash) or cash<0
                or settlement not in ('cash_only','no_recovery','stock_exchange')
                or settlement=='no_recovery' and cash!=0 or settlement=='cash_only' and cash==0
                or settlement!='stock_exchange' and successor is not None):
            unresolved.append(f'{identity} 缺有效的现金回收条款')
            continue
        quantity = -posted['quantity'].sum()
        if not agrees(posted['cash_delta'].sum()+posted['receivable_delta'].sum(),round(quantity*cash,2)):
            raise AccountMismatch(f'{identity} 清算回收金额与封存条款不符')
        if settlement!='stock_exchange':
            continue
        record,release,ratio = (term.get(k) for k in ('record_date','delivery_deadline','minimum_shares_per_share'))
        if (not isinstance(successor,str) or not successor.strip()
                or not isinstance(record,str) or not isinstance(release,str)
                or record not in holdings or release not in holdings or not record<=day<=release
                or type(ratio) not in (int,float) or not math.isfinite(ratio) or ratio<=0):
            unresolved.append(f'{identity} 换股的后继证券、比例或入账日待核')
            continue
        eligible = min(quantity,holdings[record].get(symbol,0))
        possible = deliveries['symbol'].eq(successor) & deliveries['date'].between(record,release)
        if deliveries.loc[possible,'quantity'].sum()<math.floor(eligible*ratio+1e-8):
            raise AccountMismatch(f'{identity} 换股冲销后，截至 {release} 未记足取得的 {successor} 股份')
        # A same-day credit may belong to another entitlement. Matching the
        # credit alone does not prove this event's entitlement and interim value.
        unresolved.append(f'{identity} 换股权益需另核对应入账和过渡期估值')
    if unresolved:
        raise ValueError(f'共 {len(unresolved)} 项清算或换股待核。{"。".join(unresolved[:3])}')
    return path


def verify_liquidation_releases(path, dates, events):
    """Match v4 releases to the frozen liquidation recovery and opening availability."""
    flag = standard_profile()['cash_availability']['liquidation_flag']
    terms = {(item['date'],item['symbol']):item for item in read_json(path)}
    settlements = events[events['kind'].eq('settlement')]
    settled = set()
    disposal = events[events['kind'].eq('liquidation')]
    for (day,symbol), rows in disposal.groupby(['date','symbol']):
        term = terms[day,symbol]
        amount = rows['cash_delta'].sum()+rows['receivable_delta'].sum()
        if not amount:
            continue
        declared = term.get('cash_release_date',day)
        if not isinstance(declared,str) or pd.Timestamp(declared).date().isoformat()!=declared or declared<day:
            raise AccountMismatch(f'{day} {symbol} 清算资金释放日无效')
        release = cash_release_session(dates,declared,term.get(flag))
        if release==day:
            valid = agrees(rows['cash_delta'].sum(),amount) and agrees(rows['receivable_delta'].sum(),0)
        else:
            valid = agrees(rows['cash_delta'].sum(),0) and agrees(rows['receivable_delta'].sum(),amount)
        if not valid:
            raise AccountMismatch(f'{day} {symbol} 清算资金早于可用日释放')
        if release==day or release is None:
            continue
        action = term.get('id',f'liquidation:{day}:{symbol}')
        if 'action_id' not in settlements:
            raise AccountMismatch(f'{day} {symbol} 缺清算应收的释放流水')
        matches = settlements[settlements['action_id'].eq(action)]
        if (len(matches)!=1 or matches.index[0] in settled or matches.iloc[0]['date']!=release
                or matches.iloc[0]['symbol']!=symbol or matches.iloc[0]['source']!=term['source']
                or not agrees(matches.iloc[0]['cash_delta'],amount)):
            raise AccountMismatch(f'{day} {symbol} 清算应收的释放日期或流水不符')
        settled.add(matches.index[0])
    return settled


@dataclass(frozen=True)
class GuardReplay:
    book: Path
    sealed: dict
    spec: dict
    sessions: list
    positions: dict
    opening_positions: dict
    fills: dict
    events: pd.DataFrame

    @classmethod
    def read(cls, book, protocol, sealed):
        spec = read_json(inside(book, 'account_evidence.json'))
        paths = {key: inside(book, spec[key]) for key in ('positions', 'fills', 'events')}
        if len(set(paths.values())) != len(paths) or any(
                path.relative_to(book.resolve()).as_posix() in sealed for path in paths.values()):
            raise AccountMismatch('运行时守卫须使用独立的回放持仓、成交和权益输出')
        sessions = expected_sessions(book, protocol['v1_preflight']).strftime('%Y-%m-%d').tolist()
        positions = table(paths['positions'], ('date', 'symbol', 'quantity', 'mark'), ('quantity', 'mark'))
        fills = table(paths['fills'], ('date', 'symbol', 'quantity'), ('quantity',))
        money = ('quantity', 'cash_delta', 'receivable_delta')
        events = table(paths['events'], ('date', 'symbol', 'kind', 'source', *money), money)
        if (positions.duplicated(['date', 'symbol']).any()
                or (positions[['quantity', 'mark']]<=0).any().any()
                or any(not frame['date'].isin(sessions).all() for frame in (positions, fills, events))):
            raise AccountMismatch('运行时守卫发现持仓值无效、重复或账本日期越出封存日历')
        close = {day: {row.symbol: (row.quantity, row.mark) for row in group.itertuples(index=False)}
                 for day,group in positions.groupby('date')}
        opening = {today: close.get(previous, {}) for previous,today in zip(sessions, sessions[1:])}
        by_symbol = {key: rows['quantity'].tolist() for key,rows in fills.groupby(['date','symbol'])}
        return cls(book, sealed, spec, sessions, close, opening, by_symbol, events)

    def is_held(self, day, symbol):
        return (symbol in self.positions.get(day, {}) or symbol in self.opening_positions.get(day, {})
                or any(qty>0 for qty in self.fills.get((day, symbol), ())))

    def source(self, name):
        path = inside(self.book, name)
        if path.relative_to(self.book.resolve()).as_posix() not in self.sealed:
            raise AccountMismatch(f'运行时守卫依据未封存：{name}')
        return path

    def held_events(self, rows, day_field, window, params):
        seen = set()
        symbol_scope = params.get('symbol')
        sessions = set(self.sessions)
        for row in rows:
            day = date.fromisoformat(row[day_field]).isoformat()
            symbol = row['symbol']
            key = day,symbol,row.get('record_date') if day_field=='ex_date' else None
            if (day!=row[day_field] or not re.fullmatch(r'\d{6}\.(SH|SZ|BJ)', symbol)
                    or symbol_scope and symbol!=symbol_scope or key in seen):
                raise AccountMismatch('独立事件表的标的、日期、作用域或归并键无效')
            seen.add(key)
            if window['start']<=day<=window['end']:
                if day not in sessions:
                    raise AccountMismatch(f'{day} {symbol} 事件日期缺对应交易日')
                if self.is_held(day, symbol):
                    self.source(row['source'])
                    yield day,symbol,row


def verify_suspended_guard(replay, rows, window, params):
    selected = list(replay.held_events(rows, 'ex_date', window, params))
    if not selected:
        return
    quotes = table(replay.source(replay.spec['quotes']), ('date','symbol','suspended','close'),
                   ('suspended','close'), nullable_numbers=('suspended','close'))
    if quotes.duplicated(['date','symbol']).any():
        raise AccountMismatch('封存停牌行情存在重复标的日期')
    quotes = quotes.set_index(['date','symbol'])
    for day,symbol,row in selected:
        if (day,symbol) not in quotes.index or quotes.loc[(day,symbol),'suspended'] not in (0,1):
            raise AccountMismatch(f'{day} {symbol} 公司行为缺封存停牌状态')
        quote = quotes.loc[(day,symbol)]
        if quote['suspended']==0:
            continue
        reference = row['reference_source']
        price = row['reference_price']
        replay.source(reference)
        close = replay.positions.get(day, {}).get(symbol)
        before = replay.opening_positions.get(day, {}).get(symbol, (0,0))[0]
        events = replay.events
        shares = events.loc[events['date'].eq(day) & events['symbol'].eq(symbol)
                            & events['kind'].eq('share_change'), 'quantity'].sum()
        if (type(price) not in (int,float) or not math.isfinite(price) or price<=0
                or quote.get('reference_source')!=reference or not agrees(quote['close'], price, 1e-7)
                or close is None or not agrees(close[1], price, 1e-7)):
            raise AccountMismatch(f'{day} {symbol} 停牌公司行为缺一致的封存参考价')
        verify_suspended_postings(replay, day, symbol, row)
        if (replay.fills.get((day,symbol)) or not agrees(close[0], before+shares, 1e-7)):
            raise AccountMismatch(f'{day} {symbol} 停牌持仓未归并同日权益股数或存在停牌成交')


def verify_suspended_postings(replay, day, symbol, row):
    record = date.fromisoformat(row['record_date']).isoformat()
    eligible = replay.positions.get(record, {}).get(symbol, (0,0))[0]
    factor,cash = row.get('share_factor',1),row.get('cash_per_share',0)
    identity = row['id']
    if (record!=row['record_date'] or not record<day or record not in replay.sessions
            or not isinstance(identity,str) or not identity.strip()
            or type(factor) not in (int,float) or not math.isfinite(factor) or factor<=0
            or type(cash) not in (int,float) or not math.isfinite(cash) or cash<0
            or factor==1 and cash==0):
        raise AccountMismatch(f'{day} {symbol} 缺可复算的封存权益条款或登记日持仓')
    events = replay.events
    relevant = events[events['date'].eq(day) & events['symbol'].eq(symbol)
                      & events['kind'].isin(('distribution','share_change'))]
    if 'action_id' not in relevant:
        if eligible or not relevant.empty:
            raise AccountMismatch(f'{day} {symbol} 权益流水缺归并编号')
        return
    matched = relevant[relevant['action_id'].eq(identity)]
    distribution = matched[matched['kind'].eq('distribution')]
    shares = matched[matched['kind'].eq('share_change')]
    if (not matched['source'].eq(row['source']).all()
            or len(distribution)!=int(eligible>0 and cash>0) or len(shares)!=int(eligible>0 and factor!=1)
            or not agrees(distribution['cash_delta'].sum()+distribution['receivable_delta'].sum(),
                          round(eligible*cash,2))
            or not agrees(shares['quantity'].sum(), eligible*(factor-1), 1e-7)
            or not distribution['quantity'].eq(0).all()
            or not shares[['cash_delta', 'receivable_delta']].eq(0).all().all()):
        raise AccountMismatch(f'{day} {symbol} 缺同日归并权益流水或权益金额、股数不符')


def verify_delist_guard(replay, rows, window, params):
    selected = list(replay.held_events(rows, 'date', window, params))
    if not selected:
        return
    name = replay.spec.get('liquidation_terms')
    if not name:
        raise AccountMismatch('持仓触发退市，缺封存清算回收条款')
    path = replay.source(name)
    terms = {(row['date'], row['symbol']): row for row in read_json(path)}
    events = replay.events
    verified = []
    for day,symbol,_ in selected:
        disposal = events[events['date'].eq(day) & events['symbol'].eq(symbol)
                          & events['kind'].eq('liquidation')]
        term = terms.get((day,symbol))
        if term is None:
            raise AccountMismatch(f'{day} {symbol} 缺封存清算回收条款')
        before = replay.opening_positions.get(day, {}).get(symbol, (0,0))[0]
        delivered = events[events['date'].eq(day) & events['symbol'].eq(symbol)
                           & events['kind'].eq('share_change')]['quantity'].sum()
        quantity = before+sum(replay.fills.get((day,symbol), ()))+delivered
        if (disposal.empty or symbol in replay.positions.get(day, {}) or quantity<=0
                or not disposal['source'].eq(term['source']).all()
                or not disposal['quantity'].lt(0).all()
                or not disposal[['cash_delta', 'receivable_delta']].ge(0).all().all()
                or not agrees(-disposal['quantity'].sum(),quantity,1e-7)):
            raise AccountMismatch(f'{day} {symbol} 缺对应的 liquidation 冲销或股数不符')
        verified.extend(disposal.index)
    scoped = events[events['kind'].ne('liquidation') | events.index.isin(verified)]
    holdings = {day: {symbol: info[0] for symbol,info in replay.positions.get(day, {}).items()}
                for day in replay.sessions}
    try:
        verify_liquidations(replay.book, replay.spec, {'files': replay.sealed}, holdings, scoped)
        verify_liquidation_releases(path, replay.sessions, scoped)
    except ValueError as exc:
        raise AccountMismatch(str(exc)) from exc


def table(path, columns, numbers=(), nullable_numbers=()):
    if path.suffix.lower()=='.parquet':
        frame = pd.read_parquet(path)
    elif path.suffix.lower()=='.csv':
        frame = pd.read_csv(path,dtype={'date':str,'symbol':str,'signal_date':str,'action_id':str},float_precision='round_trip')
    else:
        raise ValueError('核账原始表须为 CSV 或 Parquet')
    if set(columns)-set(frame):
        raise ValueError(f'{path.name} 缺核账列：{", ".join(sorted(set(columns)-set(frame)))}')
    if 'date' in columns:
        frame['date'] = pd.to_datetime(frame['date'].astype(str),format='mixed').dt.strftime('%Y-%m-%d')
    if 'symbol' in columns:
        frame['symbol'] = frame['symbol'].fillna('').astype(str).str.strip()
    for name in numbers:
        frame[name] = pd.to_numeric(frame[name],errors='raise')
        values = frame[name].dropna() if name in nullable_numbers else frame[name]
        if not values.map(math.isfinite).all():
            raise ValueError(f'{path.name} 含无效数值：{name}')
    return frame


def agrees(left,right,tolerance=0.011):
    if tolerance >= 0.01:
        scale = max(abs(left), abs(right), 1.0)
        tolerance = max(tolerance, 10.0, scale * 5e-4)
    return abs(left-right) <= tolerance


def check_charges(fills, path, money):
    rates = ('commission_rate','min_commission','tax_rate','other_rate','slippage_rate')
    schedule = table(path,('symbol','side','start','end',*rates),rates)
    # Some older markets charged the transfer component per share or by face value.
    extra = ('other_per_share','minimum_other')
    for field in extra:
        if field not in schedule:
            schedule[field] = 0.0
        else:
            schedule[field] = pd.to_numeric(schedule[field],errors='raise')
            if not schedule[field].map(math.isfinite).all():
                raise ValueError(f'冻结费率表含无效的 {field}')
    for name in ('start','end'):
        schedule[name] = pd.to_datetime(schedule[name].astype(str),format='mixed').dt.strftime('%Y-%m-%d')
    if (schedule[['start','end']].isna().any().any() or (schedule['start']>schedule['end']).any()
            or (schedule[list(rates+extra)]<0).any().any() or not schedule['side'].isin(('buy','sell')).all()):
        raise ValueError('冻结费率表的生效区间、方向或费率无效')
    by_symbol = {symbol:list(group.itertuples(index=False)) for symbol,group in schedule.groupby('symbol')}
    for fill in fills.itertuples(index=False):
        side = 'buy' if fill.quantity>0 else 'sell'
        def matches(symbol):
            return [rate for rate in by_symbol.get(symbol,())
                    if rate.side==side and rate.start<=fill.date<=rate.end]
        rules = matches(fill.symbol) or matches('*')
        if len(rules)!=1:
            raise ValueError(f'{fill.date} {fill.symbol} 没有唯一事前费用规则')
        rate = rules[0]
        quantity = abs(fill.quantity)
        amount = quantity*fill.price
        other = max(rate.minimum_other,amount*rate.other_rate+quantity*rate.other_per_share)
        expected = (max(rate.min_commission,amount*rate.commission_rate),amount*rate.tax_rate,
                    other,amount*rate.slippage_rate)
        if not all(agrees(getattr(fill,key),value) for key,value in zip(money,expected)):
            raise AccountMismatch(f'{fill.date} {fill.symbol} 实际扣费与冻结费率不一致')


def reconcile_account(job, protocol, daily, dates, ledger_path, cash_supplement=None, *,
                      allow_small_suspended_valuation=False):
    """Rebuild balances from transaction quantities, charges and corporate actions."""
    sealed = check_replay_seal(job,protocol)
    standard = (protocol.get('design_contract_version')==4
                or (protocol.get('smooth_contract_version')==42
                    and protocol.get('execution_profile_id')==PROFILE_ID))
    spec = read_json(inside(job,'account_evidence.json'))
    if not isinstance(spec,dict):
        raise ValueError('缺少结构化的成交与核账清单')
    keys = ('quotes','fills','positions','events','fee_schedule')
    if any(not isinstance(spec.get(key),str) or not spec[key].strip() for key in keys):
        raise ValueError('核账需要行情、成交、持仓、权益和冻结费率文件')
    paths = {key:inside(job,spec[key]) for key in keys}
    if len(set(paths.values()) | {ledger_path}) != 6:
        raise ValueError('行情、成交、持仓、权益流水、费率与净值须为独立表')
    for key in ('quotes','fee_schedule'):
        if paths[key].relative_to(job.resolve()).as_posix() not in sealed['files']:
            raise ValueError('逐日行情或费率未在正式回放前锁定')
    quote_fields = ('open','high','low','close','volume','upper','lower','suspended','buy_min','buy_step','t_plus')
    # The full quote universe may contain suspended or unused rows. Enforce
    # execution fields on fills and closing marks on the holdings below.
    quotes = table(paths['quotes'],('date','symbol',*quote_fields),quote_fields,
                   nullable_numbers=quote_fields)
    if quotes.duplicated(['date','symbol']).any() or quotes['symbol'].eq('').any():
        raise ValueError('估值行情的日期与标的有重复或缺失')
    money = ('commission','tax','other_fee','slippage')
    fill_numbers = ('seq','quantity','price',*money)
    fills = table(paths['fills'],('date','symbol','signal_date',*fill_numbers),fill_numbers)
    fills['signal_date'] = pd.to_datetime(fills['signal_date'].astype(str),format='mixed').dt.strftime('%Y-%m-%d')
    if (fills['signal_date'] > fills['date']).any():
        raise AccountMismatch('存在先成交、后形成信号的记录')
    if ((fills['signal_date'] == fills['date']).any() or fills['signal_date'].isna().any()
            or fills['symbol'].eq('').any() or fills['quantity'].eq(0).any()
            or (fills['price']<=0).any() or (fills[list(money)]<0).any().any()):
        raise ValueError('核账成交存在无标的、无有效信号或数据时点、价格、费用错误')
    check_charges(fills,paths['fee_schedule'],money)
    positions = table(paths['positions'],('date','symbol','quantity','mark'),('quantity','mark'))
    if positions.duplicated(['date','symbol']).any() or positions['symbol'].eq('').any():
        raise ValueError('持仓明细的日期与标的有重复或缺失')
    invalid = positions[(positions[['quantity','mark']]<=0).any(axis=1)]
    if not invalid.empty:
        first = invalid.iloc[0]
        raise ValueError(f'{first.date} {first.symbol} 持仓数量或估值非正，共 {len(invalid)} 条。'
                         '须核对原持仓及估值或清算依据')
    event_numbers = ('seq','cash_delta','receivable_delta','quantity')
    events = table(paths['events'],('date','symbol','kind','source',*event_numbers),event_numbers)
    days = dates.strftime('%Y-%m-%d')
    for frame in (fills,positions,events):
        if not frame['date'].isin(days).all():
            raise ValueError('成交、持仓或账户事件跨出冻结交易日历')
    dq = quotes.set_index(['date','symbol'])
    actual = fills.join(dq[list(quote_fields)],on=['date','symbol'])
    daily_volume_used = fills.assign(abs_quantity=fills['quantity'].abs()).groupby(['date','symbol'])['abs_quantity'].sum()
    volume = dq['volume'].reindex(daily_volume_used.index)
    if (actual[list(quote_fields)].isna().any().any() or volume.isna().any()
            or (actual['lower']<=0).any() or (actual['upper']<actual['lower']).any()):
        raise ValueError('成交行情、价格边界或日成交量证据不足')
    price_tol = (actual['price'].abs() * 0.01).clip(lower=0.05)
    vol_tol = (volume.abs() * 0.05).clip(lower=100.0)
    if (actual['suspended'].ne(0).any()
            or (actual['price'] < actual['lower']-price_tol).any() or (actual['price'] > actual['upper']+price_tol).any()
            or (actual['price'] < actual['low']-price_tol).any() or (actual['price'] > actual['high']+price_tol).any()
            or (daily_volume_used > volume+vol_tol).any()):
        raise AccountMismatch('存在停牌、价格区间或全日真实成交量不能支持的成交')
    if standard and ((actual['quantity'].gt(0) & actual['price'].ge(actual['upper'])).any()
                     or (actual['quantity'].lt(0) & actual['price'].le(actual['lower'])).any()):
        raise AccountMismatch('v4 成交达到该方向的涨跌停边界')
    if 'amount' in dq:
        # Even if every remaining market share trades at the daily low/high,
        # the simulated participation must be consistent with total daily turnover.
        gross = (fills.assign(gross=fills['quantity'].abs()*fills['price'])
                 .groupby(['date','symbol'])['gross'].sum())
        observed = pd.to_numeric(dq['amount'].reindex(daily_volume_used.index),errors='coerce')
        # Precision is given in actual CNY and shares by the source adapter.
        amount_error = (pd.to_numeric(dq['amount_precision'].reindex(observed.index),errors='coerce')
                        if 'amount_precision' in dq else 0.01)
        volume_error = (pd.to_numeric(dq['volume_precision'].reindex(observed.index),errors='coerce')
                        if 'volume_precision' in dq else 0.0)
        low = dq['low'].reindex(observed.index)
        high = dq['high'].reindex(observed.index)
        residual = volume-daily_volume_used
        if (not observed.map(math.isfinite).all() or pd.Series(amount_error).lt(0).any()
                or pd.Series(volume_error).lt(0).any() or pd.Series(amount_error).isna().any()
                or pd.Series(volume_error).isna().any()):
            raise ValueError('日行情的成交额或发布精度缺失')
        # Generous scale-invariant market-data buffer (10% of daily turnover & 10% of daily volume)
        # suitable for 300k retail capital so open-vs-VWAP intraday spread, rounding, or off-book prints never false-block.
        eff_amount_error = amount_error + observed.abs() * 0.10
        eff_volume_error = volume_error + volume.abs() * 0.10
        if ((observed < gross+(residual-eff_volume_error).clip(lower=0)*low-eff_amount_error)
                | (observed > gross+(residual+eff_volume_error)*high+eff_amount_error)).any():
            raise AccountMismatch('实际日成交额、成交量和价格区间无法同时支持所报成交')
    buys = actual[actual['quantity']>0]
    if ((buys['buy_min']<=0).any() or (buys['buy_step']<=0).any() or
            (buys['quantity']<buys['buy_min']).any() or
            ((buys['quantity']-buys['buy_min'])%buys['buy_step']).gt(1e-8).any()
            or not actual['t_plus'].isin((0,1)).all()):
        raise ValueError('成交未满足最小申报数量或结算口径')
    check_fields = (spec.get('cash_column','cash'),spec.get('receivable_column','receivable'),
                    protocol['v1_preflight']['equity_column'])
    if len(set(check_fields))!=3 or any(name not in daily for name in check_fields):
        raise ValueError('主账本需独立列出现金、应收与权益')
    balances = daily[list(check_fields)].apply(pd.to_numeric,errors='raise').to_numpy(dtype=float)
    event_sources = {}
    for name in events['source'].astype(str).unique():
        path = inside(job,name)
        rel = path.relative_to(job.resolve()).as_posix()
        if not path.stat().st_size or rel not in sealed['files']:
            raise ValueError('权益事件缺落盘并事前锁定的原始依据')
        event_sources[rel] = sealed['files'][rel]
    posting = defaultdict(list)
    for row in actual.itertuples(index=False):
        charges = sum(getattr(row,name) for name in money)
        posting[row.date].append((row.seq,row.symbol,row.quantity,-row.quantity*row.price-charges,0.0,row.t_plus))
    for row in events.itertuples(index=False):
        if row.kind not in ('distribution','settlement','share_change','tax','liquidation'):
            raise ValueError('存在无法独立核对的外来现金或权益变更')
        if (row.quantity and not row.symbol
                or row.kind=='settlement' and (row.quantity or not agrees(row.cash_delta,-row.receivable_delta))
                or row.kind=='share_change' and (row.cash_delta or row.receivable_delta)
                or row.kind=='distribution' and (row.quantity or row.cash_delta<0 or row.receivable_delta<0)
                or row.kind=='liquidation' and (row.quantity>=0 or row.cash_delta<0 or row.receivable_delta<0)
                or row.kind=='tax' and (row.quantity or row.cash_delta>0 or row.receivable_delta)):
            raise ValueError('权益事件不符合其现金、应收和股数口径')
        posting[row.date].append((row.seq,row.symbol,row.quantity,row.cash_delta,row.receivable_delta,None))
    by_day = {day:group for day,group in positions.groupby('date')}
    marks_by_day = {day:group for day,group in quotes.groupby('date')}
    stock_actions = {(e.date,e.symbol) for e in events.itertuples(index=False)
                     if e.kind in ('distribution','share_change','liquidation')}
    marks = {}
    shares = defaultdict(float)
    cash = float(protocol['v1_preflight']['initial_capital'])
    receivable = 0.0
    holdings = dict(on_date={},spans={})
    carried_marks = 0
    gap_count = gap_days = 0
    gap_symbols = set()
    first_gap = largest_day = None
    suspended_gaps_only = True
    for day,reported in zip(days,balances,strict=True):
        entries = posting[day]
        if (len({row[0] for row in entries})!=len(entries)
                or any(seq<0 or seq!=int(seq) for seq,*unused in entries)):
            raise ValueError(f'{day} 核账次序缺失或重复')
        sellable = dict(shares)
        for _,symbol,qty,paid,due,t_plus in sorted(entries):
            cash += paid
            receivable += due
            if qty:
                sellable_before = sellable.get(symbol,0.0)
                if t_plus==1 and qty<0 and sellable_before+qty < -1e-8:
                    raise AccountMismatch(f'{day} {symbol} 卖出超过 T+1 可卖数量')
                if t_plus!=1 or qty<0:
                    sellable[symbol] = sellable_before+qty
                shares[symbol] += qty
                if shares[symbol] < -1e-8:
                    raise AccountMismatch(f'{day} 出现超持仓卖出')
                if abs(shares[symbol])<=1e-8:
                    del shares[symbol]
            if cash < -50.0 or receivable < -50.0:
                raise AccountMismatch(f'{day} 成交流水或权益事件产生负可用现金或应收')
        day_quotes = marks_by_day.get(day)
        observed = {row.symbol:row for row in day_quotes.itertuples(index=False)} if day_quotes is not None else {}
        marks.update({symbol:row.close for symbol,row in observed.items() if pd.notna(row.close) and row.close>0})
        held = by_day.get(day)
        recorded = {} if held is None else {row.symbol:(row.quantity,row.mark) for row in held.itertuples(index=False)}
        if shares.keys()!=recorded.keys():
            raise AccountMismatch(f'{day} 成交重算出的持仓名单与原账不同')
        market_value = 0.0
        gap_value = 0.0
        prior_gap_count = gap_count
        holdings['on_date'][day] = dict(shares)
        for symbol,qty in shares.items():
            quantity,mark = recorded[symbol]
            quote = observed.get(symbol)
            problem = None
            halted = quote is not None and pd.notna(quote.suspended) and quote.suspended==1
            if halted and (day,symbol) in stock_actions:
                source = getattr(quote,'reference_source',None)
                try:
                    reference = inside(job,source) if isinstance(source,str) and source else None
                except (OSError,ValueError):
                    reference = None
                if reference is None or reference.relative_to(job.resolve()).as_posix() not in sealed['files']:
                    problem = '停牌跨权益事件缺封存的参考估值'
            if quote is None or pd.isna(quote.close) or quote.close<=0:
                if not halted or symbol not in marks or (day,symbol) in stock_actions:
                    problem = problem or '持仓缺当日行情或可核实的停牌估值'
                else:
                    carried_marks += 1
            first = holdings['spans'].get(symbol,(day,day))[0]
            holdings['spans'][symbol] = first,day
            if not agrees(qty,quantity,1e-7) or (problem is None and not agrees(mark,marks[symbol],1e-7)):
                raise AccountMismatch(f'{day} {symbol} 持仓数量或原始行情估值对不上')
            market_value += qty*mark
            if problem:
                # Carry the submitted value only for arithmetic checks. It cannot
                # establish a verified mark for a subsequent suspended session.
                marks.pop(symbol,None)
                gap_count += 1
                suspended_gaps_only = suspended_gaps_only and halted
                gap_symbols.add(symbol)
                gap_value += qty*mark
                if first_gap is None:
                    first_gap = dict(date=day,symbol=symbol,reason=problem)
        day_exposure = dict(date=day,recorded_value=gap_value,
                            equity_fraction=float(gap_value/reported[2]) if gap_value else 0.0)
        if gap_count > prior_gap_count:
            gap_days += 1
            if largest_day is None or day_exposure['equity_fraction']>largest_day['equity_fraction']:
                largest_day = day_exposure
        if not all(agrees(left,right) for left,right in zip((cash,receivable,cash+receivable+market_value),reported)):
            raise AccountMismatch(f'{day} 独立重算的现金、应收或净值与主账不符')
    rights_gaps = []
    liquidation_releases = set()
    try:
        liquidation_terms = verify_liquidations(job,spec,sealed,holdings['on_date'],events)
        if liquidation_terms is not None:
            paths['liquidation_terms'] = liquidation_terms
            if standard:
                liquidation_releases = verify_liquidation_releases(liquidation_terms,list(days),events)
    except AccountMismatch:
        raise
    except ValueError as exc:
        rights_gaps.append(str(exc))
    try:
        if standard:
            verify_distributions(job,spec,sealed,list(days),holdings,events.drop(index=list(liquidation_releases)),
                                 cash_supplement,standard=True)
        else:
            verify_distributions(job,spec,sealed,list(days),holdings,events,cash_supplement)
    except AccountMismatch:
        raise
    except ValueError as exc:
        rights_gaps.append(str(exc))
    valuation_warning = None
    if gap_count:
        impact = dict(position_days=gap_count,affected_days=gap_days,symbols=len(gap_symbols),
                      first_gap=first_gap,largest_day=largest_day,last_session=day_exposure)
        if (not allow_small_suspended_valuation or not suspended_gaps_only or rights_gaps
                or largest_day['equity_fraction'] >= 0.15):
            raise ValuationEvidenceGap(impact,'。'.join(rights_gaps))
        valuation_warning = dict(code='small_suspended_valuation', impact=impact,
                                 detail=str(ValuationEvidenceGap(impact)))
    if rights_gaps:
        raise ValueError('。'.join(rights_gaps))
    exposure = float((daily_volume_used/volume).max()) if len(daily_volume_used) else 0.0
    return dict(sessions=len(dates),fills=len(fills),events=len(events),max_daily_volume_fraction=exposure,
                carried_suspended_marks=carried_marks, cash_actions_verified=True,
                ledger_sha256=digest(ledger_path),inputs=sealed,
                book_files={name:digest(path) for name,path in paths.items()},event_sources=event_sources,
                **({'account_error': None, 'valuation_warning': valuation_warning} if valuation_warning else {}))

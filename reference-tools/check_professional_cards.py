"""Compare sourced price-level and order-flow ideas on matched Bybit observations."""

from argparse import ArgumentParser
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import mean
import gzip
import hashlib
import json
import math

MINUTE = 60_000
STEP = 5 * MINUTE
NOMINAL = 1000.0
COMMISSION = .00055
SLIPPAGE = .0001
LATENCY = 6000
SYMBOLS = ('BTCUSDT', 'ETHUSDT')
EVALUATION = (('construction', date(2026, 11, 10), date(2026, 11, 14)),
              ('later', date(2026, 11, 14), date(2026, 11, 21)))


def read(path):
    if path.suffix == '.gz':
        with gzip.open(path, 'rt', encoding='utf-8') as stream:
            return json.load(stream)
    return json.loads(path.read_text())


def day_ms(day):
    return int(datetime.combine(day, datetime.min.time(), timezone.utc).timestamp() * 1000)


def bars(candles):
    minutes = {r[0]: r for r in candles}
    closed = {}
    for start in sorted(t for t in minutes if t % STEP == 0):
        batch = [minutes.get(start + delta) for delta in range(0, STEP, MINUTE)]
        if all(batch):
            closed[start + STEP] = (max(row[2] for row in batch), min(row[3] for row in batch), batch[-1][4])
    return closed


def direction(times, boundary):
    trail = [times.get(t) for t in range(boundary - 12 * STEP, boundary, STEP)]
    if boundary not in times or any(item is None for item in trail):
        return 0
    last = times[boundary][2]
    if last > max(row[0] for row in trail):
        return 1
    return -1 if last < min(row[1] for row in trail) else 0


def executable(entry, exit_quote, side):
    price_in = entry[2 if side > 0 else 1] * (1 + side * SLIPPAGE)
    price_out = exit_quote[1 if side > 0 else 2] * (1 - side * SLIPPAGE)
    available_in = entry[4 if side > 0 else 3]
    available_out = exit_quote[3 if side > 0 else 4]
    quantity = NOMINAL / price_in
    if min(available_in, available_out) < quantity:
        return None
    return (side * (price_out - price_in) - COMMISSION * (price_out + price_in)) * quantity


def summarize(trials):
    buckets = defaultdict(list)
    for case in trials:
        pnl = case['net']
        buckets['all'].append(pnl)
        for label in ('taker_agrees', 'queue_agrees'):
            buckets[label if case[label] else label.replace('agrees', 'other')].append(pnl)
        if case['taker_agrees'] and case['queue_agrees']:
            buckets['both_agree'].append(pnl)
    return {k: {'count': len(v), 'positive': sum(x > 0 for x in v), 'mean_net_usdt': round(mean(v), 6),
                'net_usdt': round(sum(v), 6)} for k, v in sorted(buckets.items())}


def study(feed, historical, period, symbol, bar_data):
    name, start, stop = period
    samples = []
    missing_days = []
    counts = defaultdict(int)
    for index in range((stop - start).days):
        day = start + timedelta(days=index)
        path = feed / f'{day}_{symbol}-trade-minutes.json.gz'
        if not path.is_file():
            missing_days.append(day.isoformat())
            continue
        trade_minutes = {row[0]: row[1:] for row in read(path)['rows']}
        quotes = read(historical / f'{day}_{symbol}-bbo.json.gz')['samples']
        times = [row[0] for row in quotes]
        begin = day_ms(day)
        fund_times = {t for t, _ in read(historical / f'{symbol}-funding.json')
                      if begin <= t < begin + 86_400_000}
        for boundary in range(begin + STEP, begin + 86_400_000 - STEP, STEP):
            if not (side := direction(bar_data, boundary)):
                continue
            counts['price_breakout'] += 1
            trades = trade_minutes.get(boundary - MINUTE)
            observed = bisect_right(times, boundary) - 1
            entry = bisect_left(times, boundary + LATENCY + 500)
            if not trades or observed < 0 or times[observed] < boundary - 4000 or entry >= len(times):
                counts['missing_input'] += 1
                continue
            quote = quotes[observed]
            buyers, sellers, buy_count, sell_count = trades
            queue_agrees = side * (quote[3] - quote[4]) > 0
            taker_agrees = side * (buyers - sellers) > 0
            for horizon in (35_000, STEP):
                target = times[entry] + horizon
                end = bisect_left(times, target)
                if (end >= len(times) or times[entry] > boundary + LATENCY + 4000 or times[end] > target + 4000
                        or any(times[entry] < funding <= times[end] for funding in fund_times)):
                    counts['gap_or_funding'] += 1
                    continue
                net = executable(quotes[entry], quotes[end], side)
                if net is None:
                    counts['insufficient_depth'] += 1
                    continue
                samples.append({'signal_ms': boundary, 'flow_window_end_ms': boundary,
                                'quote_observed_ms': times[observed], 'entry_ms': times[entry], 'exit_ms': times[end],
                                'horizon_s': horizon // 1000, 'symbol': symbol, 'side': side,
                                'flow_count': buy_count + sell_count, 'queue_agrees': queue_agrees,
                                'taker_agrees': taker_agrees, 'net': round(net, 8)})
    return {'period': name, 'symbol': symbol, 'missing_days': missing_days, 'counts': dict(counts),
            'summary': {str(h): summarize(x for x in samples if x['horizon_s'] == h) for h in (35, 300)},
            'samples': samples}


def audit(feed, historical):
    files = []
    for path in sorted(feed.glob('*.json.gz')):
        raw = read(path)
        rows = raw['rows']
        audit_notes = {}
        if 'input_trades' in raw:
            expected = 1440
            day = date.fromisoformat(path.name.split('_')[0])
            first, step = day_ms(day), MINUTE
            if (sum(row[3] + row[4] for row in rows) != raw['input_trades']
                    or any(not all(math.isfinite(n) and n >= 0 for n in r[1:]) for r in rows)):
                raise ValueError(f'Invalid trade counts or sizes in {path.name}')
        else:
            expected = raw['expected_grid_points']
            first, step = raw['start_ms'], STEP
            if len(raw['unit']) == 5:
                if any(not r[3] <= r[4] <= r[2] for r in rows):
                    raise ValueError(f'Invalid candle HLC in {path.name}')
                open_outside = sum(not r[3] <= r[1] <= r[2] for r in rows)
                if 'premium-index-price-kline' in path.name:
                    audit_notes['open_outside_reported_high_low'] = open_outside
                    audit_notes['open_equals_prior_close'] = sum(a[4] == b[1] for a, b in zip(rows, rows[1:]))
                elif open_outside:
                    raise ValueError(f'Invalid candle open in {path.name}')
            if len(raw['unit']) == 2 and any(r[1] < 0 for r in rows):
                raise ValueError(f'Invalid open interest in {path.name}')
        if [r[0] for r in rows] != list(range(first, first + expected * step, step)):
            raise ValueError(f'Incomplete or disordered grid in {path.name}')
        with path.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        files.append({'file': path.name, 'source': raw['source'], 'count': len(rows),
                      'input_trades': raw.get('input_trades'), 'duplicates': raw.get('duplicates'),
                      'sha256': digest, **audit_notes})
    expected_derivatives = {f'{s}-{endpoint}.json.gz' for s in SYMBOLS for endpoint in
                            ('mark-price-kline', 'index-price-kline', 'premium-index-price-kline', 'open-interest')}
    expected_trades = {f'{start + timedelta(days=index)}_{s}-trade-minutes.json.gz' for _, start, stop in EVALUATION
                       for index in range((stop - start).days) for s in SYMBOLS}
    missing = (expected_derivatives | expected_trades) - {item['file'] for item in files}
    if missing:
        raise ValueError('Missing dataset files: ' + ', '.join(sorted(missing)))
    prior = read(historical / 'data-audit.json')
    report = {'files': files, 'trade_aggregate_rows': sum(x['count'] for x in files if x['input_trades'] is not None),
              'source_trades': sum(x['input_trades'] or 0 for x in files),
              'derivative_rows': sum(x['count'] for x in files if x['input_trades'] is None),
              'prior_quote_samples': prior['quote_samples'], 'prior_archive': f'../{historical.name}/data-audit.json'}
    (feed / 'data-audit.json').write_text(json.dumps(report, indent=2, allow_nan=False) + '\n')


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('new_data', type=Path)
    parser.add_argument('historical', type=Path)
    args = parser.parse_args()
    audit(args.new_data, args.historical)
    markets = {symbol: bars(read(args.historical / f'{symbol}-klines.json')) for symbol in SYMBOLS}
    experiments = [study(args.new_data, args.historical, period, symbol, markets[symbol])
                   for period in EVALUATION for symbol in SYMBOLS]
    report = {'notional_usdt': NOMINAL, 'fee_per_side': COMMISSION, 'slippage_per_side': SLIPPAGE,
              'latency_ms': LATENCY, 'records_may_overlap': True,
              'experiments': experiments}
    (args.new_data / 'card-diagnostic.json').write_text(json.dumps(report, indent=2, allow_nan=False) + '\n')
    for row in experiments:
        print(row['period'], row['symbol'], row['missing_days'], row['summary'], flush=True)


if __name__ == '__main__':
    main()

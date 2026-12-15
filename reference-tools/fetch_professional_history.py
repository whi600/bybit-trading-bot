"""Collect public Bybit derivatives and trade data for the research cards."""

from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import csv
import gzip
import io
import json
import math
import time

DAY = 86_400_000
MINUTE = 60_000
GRID = 5 * MINUTE
SYMBOLS = ('BTCUSDT', 'ETHUSDT')
BASE = 'https://api.bybit.com/v5/market/'
TRADES = 'https://public.bybit.com/trading/'
CANDLES = ('mark-price-kline', 'index-price-kline', 'premium-index-price-kline')


def stamp(day):
    return int(datetime.combine(day, datetime.min.time(), timezone.utc).timestamp()) * 1000


def get(url, reader):
    for attempt in range(4):
        try:
            with urlopen(Request(url, headers={'User-Agent': 'TradingTerminal/Research'}), timeout=40) as response:
                return reader(response)
        except (OSError, ValueError, EOFError, HTTPException) as exc:
            if attempt == 3:
                raise RuntimeError(f'{url}: {exc}') from exc
            time.sleep(1.5 ** attempt)


def api(endpoint, symbol, **query):
    def decode(response):
        payload = json.load(response)
        if payload['retCode'] != 0:
            raise ValueError(f"Bybit {payload['retCode']}: {payload.get('retMsg')}")
        return payload['result']['list']

    return get(BASE + endpoint + '?' + urlencode({'category': 'linear', 'symbol': symbol, **query}), decode)


def candle_row(row):
    return [int(row[0]), *map(float, row[1:5])]


def derivatives(endpoint, symbol, start, stop):
    if endpoint in CANDLES:
        limit = 1000

        def fetch(lo, hi):
            return map(candle_row, api(endpoint, symbol, interval=5, limit=limit, start=lo, end=hi - 1))
    else:
        limit = 200

        def fetch(lo, hi):
            return ([int(row['timestamp']), float(row['openInterest'])] for row in api(
                endpoint, symbol, intervalTime='5min', limit=limit, startTime=lo, endTime=hi - 1))

    grid = range(start, stop, GRID)
    unique = {}
    for first in range(start, stop, GRID * limit):
        end = min(first + GRID * limit, stop)
        for row in fetch(first, end):
            if row[0] in grid and all(math.isfinite(x) for x in row[1:]):
                if row[0] in unique and row != unique[row[0]]:
                    raise ValueError(f'{endpoint} has conflicting observations at {row[0]}')
                unique[row[0]] = row
        time.sleep(.12)
    if not unique:
        raise ValueError(f'{endpoint} returned no usable observations for {symbol}')
    return [unique[t] for t in sorted(unique)]


def trade_minutes(symbol, day):
    begin = stamp(day)
    minutes = {}

    def read(response):
        with gzip.GzipFile(fileobj=response) as packed, io.TextIOWrapper(packed, encoding='utf-8-sig') as text:
            reader = csv.DictReader(text)
            if not {'timestamp', 'symbol', 'side', 'size', 'price', 'trdMatchID'} <= set(reader.fieldnames or ()):
                raise ValueError('Unexpected trade CSV schema')
            duplicates = 0
            seen = set()
            rows = 0
            for row in reader:
                ms = int(row['timestamp'].partition('.')[0]) * 1000
                size, price = float(row['size']), float(row['price'])
                if (row['symbol'] != symbol or not begin <= ms < begin + DAY or row['side'] not in ('Buy', 'Sell')
                        or not all(math.isfinite(v) and v > 0 for v in (size, price)) or not row['trdMatchID']):
                    raise ValueError('Invalid trade observation')
                if row['trdMatchID'] in seen:
                    duplicates += 1
                    continue
                seen.add(row['trdMatchID'])
                rows += 1
                tick = ms // MINUTE * MINUTE
                bucket = minutes.setdefault(tick, [0., 0., 0, 0])
                ix = int(row['side'] == 'Sell')
                bucket[ix] += size
                bucket[ix + 2] += 1
        return {'rows': [[t, *minutes[t]] for t in sorted(minutes)], 'input_trades': rows,
                'duplicates': duplicates, 'available_at': 'start_ms + 60000'}

    # A retry must start the aggregation again from scratch.
    def fresh_read(response):
        minutes.clear()
        return read(response)

    return get(f'{TRADES}{symbol}/{symbol}{day}.csv.gz', fresh_read)


def store(path, value):
    scratch = path.with_suffix('.part')
    with gzip.open(scratch, 'wt', encoding='utf-8') as stream:
        json.dump(value, stream, separators=(',', ':'), allow_nan=False)
    scratch.replace(path)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--start', type=date.fromisoformat, default=date(2026, 10, 13))
    parser.add_argument('--end', type=date.fromisoformat, default=date(2026, 11, 21))
    parser.add_argument('--trade-start', type=date.fromisoformat, default=date(2026, 11, 10))
    args = parser.parse_args()
    if args.start >= args.end or not args.start <= args.trade_start <= args.end:
        parser.error('Expected --start <= --trade-start <= --end, with a nonempty derivatives period')
    args.output.mkdir(parents=True, exist_ok=True)
    start, end = stamp(args.start), stamp(args.end)

    def series(job):
        endpoint, symbol = job
        path = args.output / f'{symbol}-{endpoint}.json.gz'
        if path.exists():
            with gzip.open(path, 'rt', encoding='utf-8') as stream:
                prior = json.load(stream)
            if prior['start_ms'] == start and prior['end_ms'] == end:
                return path.name
        rows = derivatives(endpoint, symbol, start, end)
        labels = ['start_ms', 'open', 'high', 'low', 'close'] if endpoint in CANDLES else ['timestamp_ms', 'open_interest']
        store(path, {'source': BASE + endpoint, 'start_ms': start, 'end_ms': end, 'unit': labels, 'rows': rows,
                     'expected_grid_points': (end - start) // GRID})
        print(path.name, len(rows), flush=True)
        return path.name

    def trades(job):
        symbol, day = job
        path = args.output / f'{day}_{symbol}-trade-minutes.json.gz'
        if not path.exists():
            result = trade_minutes(symbol, day)
            store(path, {'source': f'{TRADES}{symbol}/{symbol}{day}.csv.gz', **result,
                         'unit': ['start_ms', 'buy_qty', 'sell_qty', 'buy_trades', 'sell_trades']})
            print(path.name, len(result['rows']), result['input_trades'], flush=True)
        return path.name

    days = [args.trade_start + timedelta(days=i) for i in range((args.end - args.trade_start).days)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(series, (e, s)): f'{s}/{e}' for e in (*CANDLES, 'open-interest') for s in SYMBOLS}
        futures.update({pool.submit(trades, (s, d)): f'{s}/{d}' for d in days for s in SYMBOLS})
        failures = []
        for job, name in futures.items():
            try:
                job.result()
            except (RuntimeError, ValueError, OSError) as exc:
                failures.append(f'{name}: {exc}')
        if failures:
            raise SystemExit('\n'.join(failures))


if __name__ == '__main__':
    main()

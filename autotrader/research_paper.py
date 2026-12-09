"""Forward-test ten research strategies in independent local paper portfolios."""
from __future__ import annotations
import argparse
import fcntl
import json
import time
from pathlib import Path
from autotrader.backtest import precompute_indicators
from autotrader.local_market_data import Book, MarketData
from autotrader.local_paper import (
    PortfolioBook,
    accrue_funding,
    atomic_text,
    check_circuit_breaker,
    close_trade,
    open_trade,
    portfolio_equity,
    utc,
)
from autotrader.local_strategies import Signal
from autotrader.research_candidates import EXTRA_STRATEGIES

COINS = ('BTC', 'ETH', 'SOL', 'HYPE', 'DOGE')
INTERVAL = 900
SIGNAL_WINDOW_SECONDS = 90


def read_market(feed: MarketData) -> None:
    meta, contexts = feed._hyper(type='metaAndAssetCtxs')
    rows = {coin['name']: ctx for coin, ctx in zip(meta['universe'], contexts)}
    feed.marks = {coin: float(rows[coin]['markPx']) for coin in COINS}
    raw = feed._hyper(type='l2Book', coin='BTC')
    bid, ask = raw['levels']
    stamp = int(raw['time'])
    if not 0 <= int(time.time() * 1000) - stamp <= 5000:
        raise ValueError('Stale BTC quote')
    feed.book = Book(stamp, float(bid[0]['px']), float(ask[0]['px']), 0)
    feed.marks['BTC'] = feed.book.mid


def closed_candles(feed: MarketData, now: int) -> dict[str, list[dict]]:
    end = now // INTERVAL * INTERVAL
    result = {}
    for coin in COINS:
        raw = feed._hyper(type='candleSnapshot', req={
            'coin': coin, 'interval': '15m', 'startTime': (end - 300 * INTERVAL) * 1000,
            'endTime': now * 1000,
        })
        bars = [row for row in raw if int(row['T']) < now * 1000]
        if len(bars) < 220 or int(bars[-1]['t']) != (end - INTERVAL) * 1000:
            raise ValueError(f'Closed 15m candles unavailable for {coin}')
        result[coin] = [{key: float(row[key]) for key in ('o','h','l','c','v')} |
                        {'t': int(row['t'])} for row in bars]
    return result


def candle_freshness(candles: dict | None, now: int) -> dict | None:
    if not candles:
        return None
    bars = {}
    for coin, history in candles.items():
        if not history:
            continue
        last_closed = int(history[-1]['t']) // 1000 + INTERVAL
        bars[coin] = {
            'last_closed_utc': utc(last_closed),
            'age_seconds_at_receipt': now - last_closed,
        }
    if not bars:
        return None
    oldest_age = max(item['age_seconds_at_receipt'] for item in bars.values())
    stale_coins = [coin for coin, item in bars.items()
                   if item['age_seconds_at_receipt'] > SIGNAL_WINDOW_SECONDS]
    return {
        'status': 'stale' if stale_coins else 'fresh',
        'observed_at_utc': utc(now),
        'expected_last_closed_utc': utc(now // INTERVAL * INTERVAL),
        'oldest_age_seconds_at_receipt': oldest_age,
        'signal_window_seconds': SIGNAL_WINDOW_SECONDS,
        'stale_coins': stale_coins,
        'bars': bars,
    }


def run_once(book: PortfolioBook, feed: MarketData, now: int, candles: dict | None,
             *, health_freshness: dict | None = None) -> dict:
    status = {}
    indicators = {coin: precompute_indicators(bars) for coin, bars in candles.items()} if candles else {}
    freshness = (health_freshness if health_freshness is not None
                 else candle_freshness(candles, now))
    for name, (entry_rule, exit_rule) in EXTRA_STRATEGIES.items():
        state = book.load(name)
        active = state['active']
        events = []
        label = 'processed'
        if active:
            leg = active['legs'][0]
            coin = leg['symbol']
            if coin in feed.marks:
                accrue_funding(active, state, feed, now, events)
                mark = feed.book.bid if coin == 'BTC' and leg['side'] == 1 else (
                    feed.book.ask if coin == 'BTC' else feed.marks[coin])
                stop, target = active['data']['stop'], active['data']['target']
                hit_stop = leg['side'] * (mark - stop) <= 0
                hit_target = leg['side'] * (mark - target) >= 0
                if hit_stop or hit_target:
                    close_trade(state, feed, now, events, 'Paper stop' if hit_stop else 'Paper target')
            else:
                label = 'waiting for active quote'
        halt = check_circuit_breaker(state, portfolio_equity(state, feed.marks), now)
        if candles:
            current = candles[COINS[0]][-1]['t']
            if state.get('last_key') != current and freshness['status'] == 'fresh':
                if state['active']:
                    leg = state['active']['legs'][0]
                    if exit_rule(indicators[leg['symbol']], -1, 'long' if leg['side'] == 1 else 'short'):
                        close_trade(state, feed, now, events, 'Signal exit')
                if not state['active'] and not halt:
                    for coin in COINS:
                        side, stop_pct, target_pct = entry_rule(indicators[coin], -1)
                        if side not in ('long','short'):
                            continue
                        direction = 1 if side == 'long' else -1
                        signal = Signal(current, ((coin, direction, 1),), f'{name} 15m signal')
                        open_trade(state, signal, feed, now, events)
                        leg = state['active']['legs'][0]
                        leg['funding_after'] = now * 1000
                        entry = leg['entry']
                        state['active']['data'] = {'stop': entry * (1 - direction * stop_pct/100),
                                                   'target': entry * (1 + direction * target_pct/100)}
                        break
                state['last_key'] = current
        if halt and not state['active']:
            label = f'halted: {halt}'
        if freshness and freshness['status'] == 'stale':
            stale_label = (f"waiting: stale 15m candles "
                           f"(age at receipt {freshness['oldest_age_seconds_at_receipt']}s; "
                           f"signal window {SIGNAL_WINDOW_SECONDS}s)")
            label = stale_label if label == 'processed' else f'{stale_label}; {label}'
        if events or state != book.load(name):
            book.save(name, state, events)
            book.export(name)
        legs = state['active']['legs'] if state['active'] else []
        unrealized = sum((feed.marks[leg['symbol']] - leg['entry']) * leg['side'] * leg['qty']
                         for leg in legs if leg['symbol'] in feed.marks)
        status[name] = {'status': label, 'equity_usd': round(state['balance'] + unrealized, 4),
                        'positions': legs, 'events_this_cycle': len(events)}
        if freshness:
            status[name]['candle_freshness'] = freshness
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path('logs/research_paper'))
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with (args.output / '.runner.lock').open('a') as lock:
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: parser.error('Research Paper runner already active')
        book = PortfolioBook(args.output, strategies=tuple(EXTRA_STRATEGIES))
        for name in EXTRA_STRATEGIES: book.export(name)
        feed = MarketData()
        last_bar = None
        last_freshness = None
        while True:
            now = int(time.time())
            error = None
            candles = None
            try:
                read_market(feed)
                slot = now // INTERVAL
                if slot != last_bar:
                    candles = closed_candles(feed, now)
                    last_freshness = candle_freshness(candles, int(time.time()))
                    last_bar = slot
                status = run_once(book, feed, now, candles, health_freshness=last_freshness)
            except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
                error = type(exc).__name__ + ': ' + str(exc)[:120]
                status = {name: {'status': 'waiting for market data', 'equity_usd': None,
                                 'positions': (book.load(name)['active'] or {}).get('legs', [])}
                          for name in EXTRA_STRATEGIES}
            with atomic_text(args.output / 'health.json') as output:
                json.dump({'updated_utc': utc(now), 'market_error': error, 'strategies': status}, output, indent=2)
            print(f'{utc(now)} research paper scan {"ok" if error is None else error}',flush=True)
            if args.once: return 0 if error is None else 1
            time.sleep(max(1, 30 - (time.time() % 30)))

if __name__ == '__main__':
    raise SystemExit(main())
